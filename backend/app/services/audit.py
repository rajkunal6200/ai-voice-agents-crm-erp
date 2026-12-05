"""Dashboard mutation audit trail, without storing request bodies or secrets."""
from __future__ import annotations

from typing import Any

from app.db import execute, fetch_all
from app.observability.logging import get_logger

log = get_logger(__name__)
async def record_mutation(
    *,
    company_id: str | None,
    actor_user_id: int,
    actor_email: str,
    action: str,
    http_method: str,
    path: str,
    status_code: int,
) -> None:
    try:
        await execute(
            """INSERT INTO audit_events
               (company_id, actor_user_id, actor_email, action, http_method, path, status_code)
               VALUES (:company_id, :actor_user_id, :actor_email, :action,
                       :http_method, :path, :status_code)""",
            company_id=company_id,
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            action=action,
            http_method=http_method,
            path=path,
            status_code=status_code,
        )
    except Exception as exc:
        log.warning("audit_event_write_failed", action=action, error=str(exc))
async def list_events(*, company_id: str, limit: int = 100) -> list[dict[str, Any]]:
    return await fetch_all(
        """SELECT id, company_id, actor_email, action, http_method, path,
                  status_code, created_at
           FROM audit_events
           WHERE company_id=:company_id
           ORDER BY id DESC LIMIT :limit""",
        company_id=company_id,
        limit=max(1, min(limit, 500)),
    )
