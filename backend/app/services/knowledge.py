"""Retrieval over company policy documents.
The ERP answers "is it in stock"; this answers "what's your returns policy" —
questions whose answers live in prose rather than in a table.
Two choices are driven by this being a *voice* agent:
*Embeddings run locally.* fastembed is a small ONNX model on the CPU, so
embedding the caller's question costs a few milliseconds and no network round
trip. A hosted embedding API would add a hop to the latency budget before the
LLM has even started, and the budget is already tight.
*Passages are short and few.* Retrieved text is read aloud. Returning three
paragraph-sized passages and asking the model to summarise gives a one-sentence
answer; returning ten long chunks gives a monologue the caller cannot follow.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from app.db import execute, execute_returning, fetch_all
from app.errors import IntegrationError
from app.observability.logging import get_logger

if TYPE_CHECKING:
    from fastembed import TextEmbedding
log = get_logger(__name__)
EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384
DEFAULT_TOP_K = 3
MAX_DISTANCE = 0.5
@dataclass(frozen=True)
class Passage:
    title: str
    body: str
    distance: float
@lru_cache(maxsize=1)
def _model() -> TextEmbedding:
    """Load the embedding model once per process.
    The first call downloads ~130MB and takes a few seconds, which is why the
    worker warms it at startup rather than paying that cost mid-call.
    """
    from fastembed import TextEmbedding
    log.info("loading_embedding_model", model=EMBED_MODEL)
    return TextEmbedding(model_name=EMBED_MODEL)
def _embed_sync(texts: list[str]) -> list[list[float]]:
    return [vector.tolist() for vector in _model().embed(texts)]
async def embed(texts: list[str]) -> list[list[float]]:
    """Embed off the event loop — fastembed is synchronous and CPU-bound."""
    try:
        return await asyncio.to_thread(_embed_sync, texts)
    except Exception as exc:
        raise IntegrationError(
            f"embedding failed: {exc}",
            caller_message=(
                "I can't look that up right now, but I can put you through to "
                "someone who can help."
            ),
        ) from exc
def load_model() -> None:
    """Load the embedding model synchronously.
    For the worker's prewarm hook, which runs before the process takes work
    and is not a coroutine.
    """
    _model()
async def warm_up() -> None:
    """Load the model ahead of the first call. Never raises."""
    try:
        await embed(["warm up"])
        log.info("embedding_model_ready")
    except Exception as exc:
        log.warning("embedding_warmup_failed", error=str(exc))
async def index_document(
    *, title: str, body: str, company_id: str = "default"
) -> None:
    """Add or replace one passage in the knowledge base."""
    if not title.strip() or not body.strip():
        raise ValueError("A document title and body are required")
    vector = (await embed([body]))[0]
    await execute(
        """
        INSERT INTO documents (company_id, title, body, embedding)
        VALUES (:company_id, :title, :body, CAST(:embedding AS vector))
        ON CONFLICT (company_id, title) DO UPDATE
        SET body = EXCLUDED.body, embedding = EXCLUDED.embedding
        """,
        company_id=company_id,
        title=title,
        body=body,
        embedding=str(vector),
    )
    log.info("document_indexed", title=title)
async def search(
    question: str,
    *,
    top_k: int = DEFAULT_TOP_K,
    company_id: str = "default",
) -> list[Passage]:
    """Passages most similar to the question, closest first.
    An empty list means "nothing relevant", which the agent should report as
    not knowing rather than filling in from its own assumptions.
    """
    vector = (await embed([question]))[0]
    rows: list[dict[str, Any]] = await fetch_all(
        """
        SELECT title, body, embedding <=> CAST(:embedding AS vector) AS distance
        FROM documents
        WHERE embedding IS NOT NULL AND company_id = :company_id
        ORDER BY distance
        LIMIT :top_k
        """,
        embedding=str(vector),
        top_k=top_k,
        company_id=company_id,
    )
    passages = [
        Passage(title=row["title"], body=row["body"], distance=float(row["distance"]))
        for row in rows
        if float(row["distance"]) <= MAX_DISTANCE
    ]
    log.info(
        "knowledge_search",
        question=question[:80],
        candidates=len(rows),
        kept=len(passages),
        best=round(passages[0].distance, 3) if passages else None,
    )
    return passages
async def list_documents(*, company_id: str) -> list[dict[str, Any]]:
    """Return document metadata for one company's knowledge base."""
    return await fetch_all(
        """SELECT id, title, body, indexed_at
           FROM documents WHERE company_id = :company_id
           ORDER BY indexed_at DESC, title""",
        company_id=company_id,
    )
async def delete_document(*, company_id: str, document_id: int) -> bool:
    """Delete a document only inside the requested company boundary."""
    rows = await execute_returning(
        """DELETE FROM documents
           WHERE id = :document_id AND company_id = :company_id
           RETURNING id""",
        document_id=document_id,
        company_id=company_id,
    )
    return bool(rows)
async def flag_unanswered_question(
    *,
    company_id: str,
    question: str,
    source: str,
    call_id: str | None = None,
    conversation_id: str | None = None,
) -> int | None:
    normalized = question.strip()[:2000]
    if not normalized:
        return None
    if source not in {"phone", "whatsapp"}:
        raise ValueError("Unsupported unanswered-question source")
    rows = await execute_returning(
        """INSERT INTO unanswered_questions
           (company_id, call_id, conversation_id, source, question)
           VALUES (:company_id, :call_id, :conversation_id, :source, :question)
           RETURNING id""",
        company_id=company_id,
        call_id=call_id,
        conversation_id=conversation_id,
        source=source,
        question=normalized,
    )
    return int(rows[0]["id"])
async def list_unanswered_questions(
    *, company_id: str, limit: int = 100
) -> list[dict[str, Any]]:
    return await fetch_all(
        """SELECT id, call_id, conversation_id, source, question, status,
                  created_at, resolved_at
           FROM unanswered_questions
           WHERE company_id=:company_id
           ORDER BY (status='open') DESC, created_at DESC
           LIMIT :limit""",
        company_id=company_id,
        limit=max(1, min(limit, 500)),
    )
async def resolve_unanswered_question(
    *, company_id: str, question_id: int
) -> bool:
    rows = await execute_returning(
        """UPDATE unanswered_questions
           SET status='resolved', resolved_at=now()
           WHERE id=:question_id AND company_id=:company_id AND status='open'
           RETURNING id""",
        company_id=company_id,
        question_id=question_id,
    )
    return bool(rows)
