"""Company-scoped human handoff roster and availability."""

from __future__ import annotations

import re
from typing import Any

from app.db import execute_returning, fetch_all, fetch_one
from app.errors import NotFoundError, ValidationError

_PHONE = re.compile(r"^\+[1-9][0-9]{7,14}$")


async def list_agents(*, company_id: str) -> list[dict[str, Any]]:
    return await fetch_all(
        """SELECT id, company_id, name, phone, email, availability, updated_at
           FROM human_agents WHERE company_id=:company_id
           ORDER BY name, id""",
        company_id=company_id,
    )


async def add_agent(
    *, company_id: str, name: str, phone: str, email: str | None = None
) -> dict[str, Any]:
    normalized_name = name.strip()
    normalized_phone = re.sub(r"[ ()-]", "", phone.strip())
    normalized_email = (email or "").strip() or None
    if not normalized_name or len(normalized_name) > 120:
        raise ValidationError("Staff name is required and must be at most 120 characters")
    if not _PHONE.fullmatch(normalized_phone):
        raise ValidationError(
            "Enter an E.164 phone number with country code, for example +14155550123"
        )
    if normalized_email and (len(normalized_email) > 320 or "@" not in normalized_email):
        raise ValidationError("Enter a valid staff email address")
    rows = await execute_returning(
        """INSERT INTO human_agents (company_id, name, phone, email)
           VALUES (:company_id, :name, :phone, :email)
           RETURNING id, company_id, name, phone, email, availability, updated_at""",
        company_id=company_id,
        name=normalized_name,
        phone=normalized_phone,
        email=normalized_email,
    )
    return rows[0]


async def set_availability(
    *, company_id: str, agent_id: int, availability: str
) -> dict[str, Any]:
    if availability not in {"available", "busy", "offline"}:
        raise ValidationError("Availability must be available, busy, or offline")
    rows = await execute_returning(
        """UPDATE human_agents SET availability=:availability, updated_at=now()
           WHERE id=:agent_id AND company_id=:company_id
           RETURNING id, company_id, name, phone, email, availability, updated_at""",
        company_id=company_id,
        agent_id=agent_id,
        availability=availability,
    )
    if not rows:
        raise NotFoundError("Human agent not found", agent_id=agent_id)
    return rows[0]


async def remove_agent(*, company_id: str, agent_id: int) -> bool:
    rows = await execute_returning(
        "DELETE FROM human_agents WHERE id=:agent_id AND company_id=:company_id RETURNING id",
        company_id=company_id,
        agent_id=agent_id,
    )
    return bool(rows)


async def next_available(*, company_id: str) -> dict[str, Any] | None:
    return await fetch_one(
        """SELECT id, name, phone, email
           FROM human_agents
           WHERE company_id=:company_id AND availability='available'
           ORDER BY updated_at ASC, id ASC
           LIMIT 1""",
        company_id=company_id,
    )


async def claim_agent(*, company_id: str, agent_id: int) -> dict[str, Any] | None:
    rows = await execute_returning(
        """UPDATE human_agents SET availability='busy', updated_at=now()
           WHERE id=:agent_id AND company_id=:company_id AND availability='available'
           RETURNING id, name, phone, email""",
        company_id=company_id,
        agent_id=agent_id,
    )
    return rows[0] if rows else None


async def release_claim(*, company_id: str, agent_id: int) -> None:
    await execute_returning(
        """UPDATE human_agents SET availability='available', updated_at=now()
           WHERE id=:agent_id AND company_id=:company_id AND availability='busy'
           RETURNING id""",
        company_id=company_id,
        agent_id=agent_id,
    )
