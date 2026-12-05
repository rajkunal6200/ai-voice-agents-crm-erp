"""Company-scoped callback and human follow-up queue."""

from __future__ import annotations

from typing import Any

from app.db import execute_returning, fetch_all


async def create_escalation(
    *,
    call_id: str | None = None,
    conversation_id: str | None = None,
    company_id: str,
    reason: str,
    urgent: bool,
    caller_name: str | None,
    caller_phone: str | None,
) -> int:
    rows = await execute_returning(
        """INSERT INTO escalations
           (call_id, conversation_id, company_id, reason, urgent, caller_name, caller_phone)
           VALUES (:call_id, :conversation_id, :company_id, :reason, :urgent,
                   :caller_name, :caller_phone)
           RETURNING id""",
        call_id=call_id,
        conversation_id=conversation_id,
        company_id=company_id,
        reason=reason,
        urgent=urgent,
        caller_name=caller_name,
        caller_phone=caller_phone,
    )
    return int(rows[0]["id"])


async def list_escalations(
    *, company_id: str, limit: int = 100
) -> list[dict[str, Any]]:
    return await fetch_all(
        """SELECT id, call_id, conversation_id, caller_name, caller_phone, reason, urgent,
                  status, created_at, resolved_at
           FROM escalations WHERE company_id = :company_id
           ORDER BY urgent DESC, created_at DESC LIMIT :limit""",
        company_id=company_id,
        limit=limit,
    )


async def set_escalation_status(
    *, company_id: str, escalation_id: int, status: str
) -> bool:
    rows = await execute_returning(
        """UPDATE escalations
           SET status=:status, resolved_at=CASE WHEN :status='resolved' THEN now() ELSE NULL END
           WHERE id=:escalation_id AND company_id=:company_id
           RETURNING id""",
        company_id=company_id,
        escalation_id=escalation_id,
        status=status,
    )
    return bool(rows)
