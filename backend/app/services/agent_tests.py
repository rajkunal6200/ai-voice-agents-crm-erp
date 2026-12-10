"""Isolated browser test calls and the per-workspace free allowance."""
from __future__ import annotations

import json
import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import text

from app.db import fetch_one, session_factory
from app.services.companies import Company

FREE_TEST_SECONDS = 5 * 60
MIN_TEST_SESSION_SECONDS = 15
_PENDING_SESSION_TIMEOUT = timedelta(minutes=2)


class AgentTestError(Exception):
    """Base for errors the dashboard can show directly."""


class AgentTestAlreadyRunning(AgentTestError):
    pass


class AgentTestLimitReached(AgentTestError):
    pass


def _seconds_since(started_at: datetime | None, now: datetime) -> int:
    if started_at is None:
        return 0
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    return max(0, math.ceil((now - started_at).total_seconds()))


async def reconcile_active_session(*, company_id: str) -> None:
    """Finalize a test whose worker exited without updating the quota row."""
    row = await fetch_one(
        """SELECT s.id, s.status, s.allocated_seconds, s.created_at, s.started_at
           FROM agent_test_workspaces w
           JOIN agent_test_sessions s ON s.id=w.active_session_id
           WHERE w.company_id=:company_id""",
        company_id=company_id,
    )
    if not row:
        return
    now = datetime.now(UTC)
    if row["status"] == "starting" and now - row["created_at"] > _PENDING_SESSION_TIMEOUT:
        await finish_test_session(session_id=str(row["id"]), status="failed")
    elif (
        row["status"] == "active"
        and _seconds_since(row["started_at"], now) >= int(row["allocated_seconds"])
    ):
        await finish_test_session(session_id=str(row["id"]), status="expired")


async def reserve_test_session(*, company: Company) -> dict[str, Any]:
    """Refresh the private agent-data copy and reserve the remaining allowance."""
    await reconcile_active_session(company_id=company.id)
    session_id = uuid.uuid4()
    candidate_sandbox_id = f"agent_test_{uuid.uuid4().hex}"
    room_name = f"agent-test-{session_id.hex}"
    now = datetime.now(UTC)
    async with session_factory() as db:
        async with db.begin():
            await db.execute(
                text(
                    """INSERT INTO agent_test_workspaces (company_id, sandbox_company_id)
                       VALUES (:company_id, :sandbox_id)
                       ON CONFLICT (company_id) DO NOTHING"""
                ),
                {"company_id": company.id, "sandbox_id": candidate_sandbox_id},
            )
            workspace_result = await db.execute(
                text(
                    """SELECT company_id, sandbox_company_id, used_seconds,
                              active_session_id
                       FROM agent_test_workspaces
                       WHERE company_id=:company_id
                       FOR UPDATE"""
                ),
                {"company_id": company.id},
            )
            workspace = dict(workspace_result.mappings().one())
            sandbox_id = str(workspace["sandbox_company_id"])
            used_seconds = int(workspace["used_seconds"])

            active_id = workspace.get("active_session_id")
            if active_id:
                active_result = await db.execute(
                    text(
                        """SELECT id, status, created_at, started_at,
                                  allocated_seconds
                           FROM agent_test_sessions
                           WHERE id=:session_id
                           FOR UPDATE"""
                    ),
                    {"session_id": active_id},
                )
                active = active_result.mappings().first()
                if active and active["status"] in {"starting", "active"}:
                    raise AgentTestAlreadyRunning("A test call is already in progress.")
                elif active:
                    await db.execute(
                        text(
                            """UPDATE agent_test_workspaces SET active_session_id=NULL,
                                      updated_at=:now WHERE company_id=:company_id"""
                        ),
                        {"company_id": company.id, "now": now},
                    )

            if used_seconds >= FREE_TEST_SECONDS:
                raise AgentTestLimitReached("The 5-minute free test-call allowance is used up.")
            allocated_seconds = FREE_TEST_SECONDS - used_seconds

            # The agent receives a clean copy of business configuration,
            # products, knowledge, and appointment hours. Real calendar IDs,
            # contact records, routing, and notification addresses are omitted.
            await db.execute(
                text(
                    """INSERT INTO companies
                       (id, name, slug, industry, phone_number, whatsapp_number,
                        whatsapp_phone_number_id, google_calendar_id, google_calendars,
                        appointment_location, meeting_url, timezone, languages,
                        greeting, instructions, escalation_phone, escalation_email, active)
                       VALUES (:id, :name, :slug, :industry, NULL, NULL, NULL, NULL,
                               CAST(:calendars AS jsonb), :location, :meeting_url, :timezone,
                               CAST(:languages AS jsonb), :greeting, :instructions,
                               NULL, NULL, true)
                       ON CONFLICT (id) DO UPDATE SET
                         name=EXCLUDED.name, industry=EXCLUDED.industry,
                         phone_number=NULL, whatsapp_number=NULL,
                         whatsapp_phone_number_id=NULL, google_calendar_id=NULL,
                         google_calendars=EXCLUDED.google_calendars,
                         appointment_location=EXCLUDED.appointment_location,
                         meeting_url=EXCLUDED.meeting_url,
                         timezone=EXCLUDED.timezone, languages=EXCLUDED.languages,
                         greeting=EXCLUDED.greeting, instructions=EXCLUDED.instructions,
                         escalation_phone=NULL, escalation_email=NULL, active=true"""
                ),
                {
                    "id": sandbox_id,
                    "name": f"{company.name} (Test)",
                    "slug": f"{sandbox_id}",
                    "industry": company.industry,
                    "location": company.appointment_location,
                    "meeting_url": company.meeting_url,
                    "timezone": company.timezone,
                    "languages": json.dumps(company.languages),
                    "greeting": company.greeting,
                    "instructions": (
                        f"{company.instructions}\n\n"
                        "This is a sandbox browser test. Any booking, order, or ticket "
                        "is a test record. Never claim that a live calendar changed or "
                        "that a real customer notification was sent."
                    ),
                    "calendars": json.dumps([
                        {
                            "name": item["name"],
                            "calendar_id": f"test-calendar-{index + 1}",
                            "working_days": item.get("working_days", [0, 1, 2, 3, 4]),
                            "start_time": item.get("start_time", "09:00"),
                            "end_time": item.get("end_time", "17:00"),
                        }
                        for index, item in enumerate(company.google_calendars)
                    ]),
                },
            )

            for statement in (
                "DELETE FROM notifications WHERE company_id=:sandbox_id",
                "DELETE FROM escalations WHERE company_id=:sandbox_id",
                "DELETE FROM customer_feedback WHERE company_id=:sandbox_id",
                "DELETE FROM unanswered_questions WHERE company_id=:sandbox_id",
                "DELETE FROM appointments WHERE company_id=:sandbox_id",
                """DELETE FROM call_events
                   WHERE call_id IN (
                       SELECT call_id FROM calls WHERE company_id=:sandbox_id
                   )""",
                "DELETE FROM calls WHERE company_id=:sandbox_id",
                "DELETE FROM conversations WHERE company_id=:sandbox_id",
                "DELETE FROM orders WHERE company_id=:sandbox_id",
                "DELETE FROM human_agents WHERE company_id=:sandbox_id",
                "DELETE FROM products WHERE company_id=:sandbox_id",
                "DELETE FROM documents WHERE company_id=:sandbox_id",
            ):
                await db.execute(text(statement), {"sandbox_id": sandbox_id})
            await db.execute(
                text(
                    """INSERT INTO products (company_id, sku, name, price_cents, stock_qty)
                       SELECT :sandbox_id, sku, name, price_cents, stock_qty
                       FROM products WHERE company_id=:company_id"""
                ),
                {"sandbox_id": sandbox_id, "company_id": company.id},
            )
            await db.execute(
                text(
                    """INSERT INTO documents (company_id, title, body, embedding)
                       SELECT :sandbox_id, title, body, embedding
                       FROM documents WHERE company_id=:company_id"""
                ),
                {"sandbox_id": sandbox_id, "company_id": company.id},
            )

            await db.execute(
                text(
                    """INSERT INTO agent_test_sessions
                       (id, company_id, sandbox_company_id, room_name,
                        allocated_seconds, status, created_at)
                       VALUES (:id, :company_id, :sandbox_id, :room_name,
                               :allocated_seconds, 'starting', :now)"""
                ),
                {
                    "id": session_id,
                    "company_id": company.id,
                    "sandbox_id": sandbox_id,
                    "room_name": room_name,
                    "allocated_seconds": allocated_seconds,
                    "now": now,
                },
            )
            await db.execute(
                text(
                    """UPDATE agent_test_workspaces
                       SET active_session_id=:session_id,
                           latest_session_id=:session_id, updated_at=:now
                       WHERE company_id=:company_id"""
                ),
                {"session_id": session_id, "company_id": company.id, "now": now},
            )
        return {
            "session_id": session_id,
            "sandbox_company_id": sandbox_id,
            "room_name": room_name,
            "allocated_seconds": allocated_seconds,
        }


async def mark_test_session_started(
    *, session_id: str, call_id: str, conversation_id: str
) -> int | None:
    rows = await _execute_returning(
        """UPDATE agent_test_sessions
           SET status='active', call_id=:call_id, conversation_id=:conversation_id,
               started_at=COALESCE(started_at, :now)
           WHERE id=:session_id AND status='starting'
           RETURNING allocated_seconds""",
        session_id=uuid.UUID(session_id),
        call_id=call_id,
        conversation_id=conversation_id,
        now=datetime.now(UTC),
    )
    if not rows:
        return None
    return int(rows[0]["allocated_seconds"])


async def finish_test_session(
    *, session_id: str, status: Literal["completed", "expired", "failed"] = "completed"
) -> None:
    parsed_id = uuid.UUID(session_id)
    now = datetime.now(UTC)
    async with session_factory() as db:
        async with db.begin():
            result = await db.execute(
                text(
                    """SELECT company_id, status, allocated_seconds, started_at
                       FROM agent_test_sessions WHERE id=:session_id FOR UPDATE"""
                ),
                {"session_id": parsed_id},
            )
            row = result.mappings().first()
            if not row or row["status"] not in {"starting", "active"}:
                return
            allocated = int(row["allocated_seconds"])
            if status == "expired":
                consumed = allocated
            elif status == "failed":
                consumed = 0
            else:
                elapsed = _seconds_since(row["started_at"], now)
                consumed = min(
                    allocated,
                    max(MIN_TEST_SESSION_SECONDS, elapsed) if row["started_at"] else 0,
                )
            await db.execute(
                text(
                    """UPDATE agent_test_sessions
                       SET status=:status, consumed_seconds=:consumed, ended_at=:now
                       WHERE id=:session_id"""
                ),
                {"status": status, "consumed": consumed, "now": now, "session_id": parsed_id},
            )
            await db.execute(
                text(
                    """UPDATE agent_test_workspaces
                       SET used_seconds=LEAST(:limit, used_seconds + :consumed),
                           active_session_id=NULL, updated_at=:now
                       WHERE company_id=:company_id AND active_session_id=:session_id"""
                ),
                {
                    "limit": FREE_TEST_SECONDS,
                    "consumed": consumed,
                    "now": now,
                    "company_id": row["company_id"],
                    "session_id": parsed_id,
                },
            )


async def test_session_for_stop(*, company_id: str) -> dict[str, Any] | None:
    async with session_factory() as db:
        result = await db.execute(
            text(
                """SELECT s.id, s.room_name, s.status
                   FROM agent_test_workspaces w
                   JOIN agent_test_sessions s ON s.id=w.active_session_id
                   WHERE w.company_id=:company_id"""
            ),
            {"company_id": company_id},
        )
        row = result.mappings().first()
        return dict(row) if row else None


async def get_test_snapshot(*, company_id: str) -> dict[str, Any]:
    await reconcile_active_session(company_id=company_id)
    now = datetime.now(UTC)
    async with session_factory() as db:
        workspace_result = await db.execute(
            text(
                """SELECT company_id, used_seconds, active_session_id, latest_session_id
                   FROM agent_test_workspaces WHERE company_id=:company_id"""
            ),
            {"company_id": company_id},
        )
        workspace = workspace_result.mappings().first()
        if not workspace:
            return {
                "limit_seconds": FREE_TEST_SECONDS,
                "used_seconds": 0,
                "remaining_seconds": FREE_TEST_SECONDS,
                "active": False,
                "session": None,
            }
        session_result = await db.execute(
            text(
                """SELECT id, room_name, call_id, conversation_id, status,
                          allocated_seconds, consumed_seconds, created_at,
                          started_at, ended_at, sandbox_company_id
                   FROM agent_test_sessions WHERE id=:session_id"""
            ),
            {"session_id": workspace["latest_session_id"]},
        )
        session = session_result.mappings().first()
        used = int(workspace["used_seconds"])
        active = bool(
            session
            and workspace["active_session_id"] == session["id"]
            and session["status"] in {"starting", "active"}
        )
        accrued = 0
        remaining_call_seconds = 0
        if active and session:
            allocated = int(session["allocated_seconds"])
            accrued = min(allocated, _seconds_since(session["started_at"], now))
            remaining_call_seconds = max(0, allocated - accrued)
            used = min(FREE_TEST_SECONDS, used + accrued)
        events: list[dict[str, Any]] = []
        appointments: list[dict[str, Any]] = []
        escalations: list[dict[str, Any]] = []
        if session and session["call_id"]:
            event_result = await db.execute(
                text(
                    """SELECT e.id, e.kind, e.name, e.payload, e.latency_ms, e.created_at
                       FROM call_events e JOIN calls c ON c.call_id=e.call_id
                       WHERE e.call_id=:call_id AND c.company_id=:sandbox_id
                       ORDER BY e.id"""
                ),
                {"call_id": session["call_id"], "sandbox_id": session["sandbox_company_id"]},
            )
            events = [dict(row) for row in event_result.mappings()]
            appointments_result = await db.execute(
                text(
                    """SELECT id, starts_at, duration_minutes, calendar_name, timezone, status
                       FROM appointments WHERE company_id=:sandbox_id AND call_id=:call_id
                       ORDER BY created_at DESC"""
                ),
                {"sandbox_id": session["sandbox_company_id"], "call_id": session["call_id"]},
            )
            appointments = [dict(row) for row in appointments_result.mappings()]
            escalations_result = await db.execute(
                text(
                    """SELECT id, reason, urgent, status, created_at
                       FROM escalations WHERE company_id=:sandbox_id AND call_id=:call_id
                       ORDER BY created_at DESC"""
                ),
                {"sandbox_id": session["sandbox_company_id"], "call_id": session["call_id"]},
            )
            escalations = [dict(row) for row in escalations_result.mappings()]
    return {
        "limit_seconds": FREE_TEST_SECONDS,
        "used_seconds": used,
        "remaining_seconds": max(0, FREE_TEST_SECONDS - used),
        "active": active,
        "session": (
            {
                "id": str(session["id"]),
                "room_name": session["room_name"],
                "status": session["status"],
                "created_at": session["created_at"],
                "started_at": session["started_at"],
                "ended_at": session["ended_at"],
                "remaining_seconds": remaining_call_seconds,
                "events": events,
                "appointments": appointments,
                "escalations": escalations,
            }
            if session
            else None
        ),
    }


async def _execute_returning(sql: str, **params: Any) -> list[dict[str, Any]]:
    async with session_factory() as db:
        result = await db.execute(text(sql), params)
        rows = [dict(row) for row in result.mappings()]
        await db.commit()
        return rows
