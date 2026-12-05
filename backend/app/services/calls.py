"""Call history — the observable record of what the agent did.
HubSpot records the business outcome (a note on the contact, a booked meeting).
This records the *conversation*: every utterance, every tool invocation and its
latency, every error. That is what the dashboard reads and what makes a failed
call debuggable after the caller has hung up.
Writes here must never break a call in progress. ``record_event`` swallows its
own failures for that reason — losing a timeline row is regrettable, dropping
the call because the timeline write failed is not acceptable.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from app.db import execute, execute_returning, fetch_all, fetch_one
from app.errors import NotFoundError, ValidationError
from app.observability.logging import get_logger

log = get_logger(__name__)
EventKind = Literal["user_speech", "agent_speech", "tool_call", "tool_result", "error"]
CallStatus = Literal["in_progress", "completed", "failed"]
@dataclass(frozen=True)
class CallSummary:
    call_id: str
    direction: str
    from_number: str | None
    to_number: str | None
    hubspot_contact_id: str | None
    caller_name: str | None
    company_id: str | None
    channel: str | None
    status: str
    summary: str | None
    started_at: datetime
    ended_at: datetime | None
async def start_call(
    *,
    call_id: str,
    direction: Literal["inbound", "outbound"],
    from_number: str | None = None,
    to_number: str | None = None,
    company_id: str | None = None,
    channel: str = "phone",
) -> None:
    await execute(
        """
        INSERT INTO calls (call_id, direction, from_number, to_number, company_id, channel)
        VALUES (:call_id, :direction, :from_number, :to_number, :company_id, :channel)
        ON CONFLICT (call_id) DO NOTHING
        """,
        call_id=call_id,
        direction=direction,
        from_number=from_number,
        to_number=to_number,
        company_id=company_id,
        channel=channel,
    )
    log.info("call_started", direction=direction, from_number=from_number)
async def attach_contact(
    *, call_id: str, hubspot_contact_id: str, caller_name: str | None = None
) -> None:
    """Record who the caller turned out to be.
    The name is stored, not looked up later. It is a snapshot of who they were
    on this call — resolving it live would cost a CRM round trip per dashboard
    row, and would rewrite history every time somebody edits a contact.
    """
    await execute(
        "UPDATE calls SET hubspot_contact_id = :contact_id, "
        "caller_name = COALESCE(:caller_name, caller_name) WHERE call_id = :call_id",
        call_id=call_id,
        contact_id=hubspot_contact_id,
        caller_name=caller_name,
    )
async def record_event(
    *,
    call_id: str,
    kind: EventKind,
    name: str | None = None,
    payload: dict[str, Any] | None = None,
    latency_ms: int | None = None,
) -> None:
    """Append to the call timeline. Never raises."""
    try:
        await execute(
            """
            INSERT INTO call_events (call_id, kind, name, payload, latency_ms)
            VALUES (:call_id, :kind, :name, CAST(:payload AS jsonb), :latency_ms)
            """,
            call_id=call_id,
            kind=kind,
            name=name,
            payload=json.dumps(payload or {}, default=str),
            latency_ms=latency_ms,
        )
    except Exception as exc:
        log.warning("call_event_write_failed", kind=kind, name=name, error=str(exc))
async def end_call(
    *,
    call_id: str,
    status: CallStatus = "completed",
    summary: str | None = None,
) -> None:
    await execute(
        """
        UPDATE calls
        SET status = :status, summary = :summary, ended_at = :ended_at
        WHERE call_id = :call_id
        """,
        call_id=call_id,
        status=status,
        summary=summary,
        ended_at=datetime.now(UTC),
    )
    log.info("call_ended", status=status)
async def list_calls(
    *, limit: int = 50, offset: int = 0, company_id: str | None = None
) -> list[CallSummary]:
    rows = await fetch_all(
        """
        SELECT call_id, direction, from_number, to_number, hubspot_contact_id,
               caller_name, company_id, channel, status, summary, started_at, ended_at
        FROM calls
        WHERE (
            CAST(:company_id AS TEXT) IS NULL
            OR COALESCE(company_id, 'default') = CAST(:company_id AS TEXT)
        )
        ORDER BY started_at DESC
        LIMIT :limit OFFSET :offset
        """,
        limit=limit,
        offset=offset,
        company_id=company_id,
    )
    return [CallSummary(**row) for row in rows]
async def get_call(
    call_id: str, *, company_id: str | None = None
) -> CallSummary:
    row = await fetch_one(
        """
        SELECT call_id, direction, from_number, to_number, hubspot_contact_id,
               caller_name, company_id, channel, status, summary, started_at, ended_at
        FROM calls WHERE call_id = :call_id
          AND (
              CAST(:company_id AS TEXT) IS NULL
              OR COALESCE(company_id, 'default') = CAST(:company_id AS TEXT)
          )
        """,
        call_id=call_id,
        company_id=company_id,
    )
    if row is None:
        raise NotFoundError(f"no call {call_id!r}", call_id=call_id)
    return CallSummary(**row)
async def get_events(call_id: str, *, company_id: str | None = None) -> list[dict[str, Any]]:
    return await fetch_all(
        """
        SELECT e.id, e.kind, e.name, e.payload, e.latency_ms, e.created_at
        FROM call_events e
        JOIN calls c ON c.call_id = e.call_id
        WHERE e.call_id = :call_id
          AND (
              CAST(:company_id AS TEXT) IS NULL
              OR COALESCE(c.company_id, 'default') = CAST(:company_id AS TEXT)
          )
        ORDER BY e.id
        """,
        call_id=call_id,
        company_id=company_id,
    )
async def recent_errors(
    *, limit: int = 50, company_id: str | None = None
) -> list[dict[str, Any]]:
    """Error feed for the dashboard, newest first."""
    return await fetch_all(
        """
        SELECT e.id, e.call_id, e.name, e.payload, e.created_at
        FROM call_events e
        JOIN calls c ON c.call_id = e.call_id
        WHERE e.kind = 'error'
          AND (
              CAST(:company_id AS TEXT) IS NULL
              OR COALESCE(c.company_id, 'default') = CAST(:company_id AS TEXT)
          )
        ORDER BY e.id DESC
        LIMIT :limit
        """,
        limit=limit,
        company_id=company_id,
    )
async def stats(*, company_id: str | None = None) -> dict[str, Any]:
    """Headline numbers for the dashboard."""
    row = await fetch_one(
        """
        SELECT
            COUNT(*)                                              AS total_calls,
            COUNT(*) FILTER (WHERE status = 'in_progress')        AS active_calls,
            COUNT(*) FILTER (WHERE status = 'failed')             AS failed_calls,
            COUNT(*) FILTER (WHERE started_at > now() - interval '24 hours')
                                                                  AS calls_24h,
            COUNT(*) FILTER (WHERE started_at > now() - interval '30 days')
                                                                  AS calls_30d
        FROM calls
        WHERE (
            CAST(:company_id AS TEXT) IS NULL
            OR COALESCE(company_id, 'default') = CAST(:company_id AS TEXT)
        )
        """,
        company_id=company_id,
    )
    errors = await fetch_one(
        """
        SELECT COUNT(*) AS errors_24h
        FROM call_events e JOIN calls c ON c.call_id = e.call_id
        WHERE e.kind = 'error' AND e.created_at > now() - interval '24 hours'
          AND (
              CAST(:company_id AS TEXT) IS NULL
              OR COALESCE(c.company_id, 'default') = CAST(:company_id AS TEXT)
          )
        """,
        company_id=company_id,
    )
    turn_latency = await fetch_one(
        """
        SELECT
            COALESCE(ROUND(AVG(latency_ms))::int, 0) AS avg_turn_latency_ms,
            COALESCE(
                percentile_disc(0.95) WITHIN GROUP (ORDER BY latency_ms), 0
            )::int AS p95_turn_latency_ms
        FROM call_events e JOIN calls c ON c.call_id = e.call_id
        WHERE e.kind = 'agent_speech' AND e.latency_ms IS NOT NULL
          AND e.created_at > now() - interval '24 hours'
          AND (
              CAST(:company_id AS TEXT) IS NULL
              OR COALESCE(c.company_id, 'default') = CAST(:company_id AS TEXT)
          )
        """,
        company_id=company_id,
    )
    tool_latency = await fetch_one(
        """
        SELECT
            COALESCE(ROUND(AVG(latency_ms))::int, 0) AS avg_tool_latency_ms,
            COALESCE(
                percentile_disc(0.95) WITHIN GROUP (ORDER BY latency_ms), 0
            )::int AS p95_tool_latency_ms
        FROM call_events e JOIN calls c ON c.call_id = e.call_id
        WHERE e.kind = 'tool_result' AND e.latency_ms IS NOT NULL
          AND e.created_at > now() - interval '24 hours'
          AND (
              CAST(:company_id AS TEXT) IS NULL
              OR COALESCE(c.company_id, 'default') = CAST(:company_id AS TEXT)
          )
        """,
        company_id=company_id,
    )
    operations = await fetch_one(
        """
        SELECT
            (SELECT COUNT(*) FROM appointments a
             WHERE (COALESCE(a.company_id, 'default')=:company_id)
               AND a.created_at > now() - interval '30 days') AS bookings_30d,
            (SELECT COUNT(*) FROM appointments a
             WHERE COALESCE(a.company_id, 'default')=:company_id
               AND a.status='confirmed' AND a.starts_at > now()) AS upcoming_appointments,
            (SELECT COUNT(*) FROM appointments a
             WHERE COALESCE(a.company_id, 'default')=:company_id
               AND a.status='no_show' AND a.starts_at > now() - interval '30 days') AS no_shows_30d,
            (SELECT COUNT(*) FROM orders o
             WHERE COALESCE(o.company_id, 'default')=:company_id
               AND o.placed_at > now() - interval '30 days') AS orders_30d,
            (SELECT COALESCE(SUM(o.total_cents), 0) FROM orders o
             WHERE COALESCE(o.company_id, 'default')=:company_id
               AND o.placed_at > now() - interval '30 days') AS sales_cents_30d,
            (SELECT COUNT(*) FROM escalations e
             WHERE e.company_id=:company_id AND e.status <> 'resolved') AS open_escalations,
            (SELECT COUNT(*) FROM conversations c
             WHERE c.company_id=:company_id AND c.status IN ('open','waiting','escalated'))
               AS unresolved_conversations,
            (SELECT COUNT(*) FROM unanswered_questions q
             WHERE q.company_id=:company_id AND q.status='open')
               AS unanswered_questions_open,
            (SELECT COUNT(*) FROM customer_feedback f
             WHERE f.company_id=:company_id AND f.created_at > now() - interval '30 days')
               AS feedback_30d,
            (SELECT COALESCE(AVG(f.rating), 0)::float FROM customer_feedback f
             WHERE f.company_id=:company_id AND f.created_at > now() - interval '30 days')
               AS average_satisfaction_30d
        """,
        company_id=company_id or "default",
    )
    return {
        **(row or {}),
        **(errors or {}),
        **(turn_latency or {}),
        **(tool_latency or {}),
        **(operations or {}),
    }
async def record_customer_feedback(
    *, company_id: str, call_id: str, rating: int, comment: str | None = None
) -> dict[str, Any]:
    if isinstance(rating, bool) or rating < 1 or rating > 5:
        raise ValidationError("Customer rating must be a whole number from 1 to 5")
    normalized_comment = (comment or "").strip()[:1000] or None
    rows = await execute_returning(
        """INSERT INTO customer_feedback (company_id, call_id, rating, comment)
           SELECT :company_id, c.call_id, :rating, :comment
           FROM calls c
           WHERE c.call_id=:call_id
             AND COALESCE(c.company_id, 'default')=:company_id
           ON CONFLICT (call_id) DO UPDATE
             SET rating=EXCLUDED.rating, comment=EXCLUDED.comment
           RETURNING id, company_id, call_id, rating, comment, created_at""",
        company_id=company_id,
        call_id=call_id,
        rating=rating,
        comment=normalized_comment,
    )
    if not rows:
        raise NotFoundError("Call not found for this company", call_id=call_id)
    return rows[0]
async def list_customer_feedback(
    *, company_id: str, limit: int = 100
) -> list[dict[str, Any]]:
    return await fetch_all(
        """SELECT f.id, f.call_id, f.rating, f.comment, f.created_at,
                  c.caller_name, c.from_number
           FROM customer_feedback f
           JOIN calls c ON c.call_id=f.call_id
           WHERE f.company_id=:company_id
           ORDER BY f.created_at DESC LIMIT :limit""",
        company_id=company_id,
        limit=max(1, min(limit, 500)),
    )
async def outcomes(call_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """What each call produced — orders placed, opportunities opened, bookings.
    The dashboard showed how a call *went* (status, duration) but never what it
    was *for*. A call that ends "completed" having placed a £600 order and one
    that ends "completed" having answered a question about opening hours are
    not the same event, and the timeline already knows the difference.
    """
    if not call_ids:
        return {}
    rows = await fetch_all(
        """
        SELECT call_id, name, payload
        FROM call_events
        WHERE kind = 'tool_result'
          AND name IN ('order_placed', 'purchase_interest', 'appointment_booked')
          AND call_id = ANY(:call_ids)
        ORDER BY id
        """,
        call_ids=call_ids,
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        grouped.setdefault(row["call_id"], []).append(
            {"kind": row["name"], **(payload or {})}
        )
    return grouped
