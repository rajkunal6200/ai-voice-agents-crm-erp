from __future__ import annotations

from uuid import uuid4

import pytest

from app.db import execute
from app.errors import NotFoundError, ValidationError
from app.services import calls, companies, escalations, human_agents


@pytest.fixture
async def company_id() -> str:
    value = f"roster-{uuid4().hex}"
    await companies.create_company(id=value, name="Roster Test", slug=value)
    try:
        yield value
    finally:
        await execute("DELETE FROM companies WHERE id=:id", id=value)


async def test_staff_phone_normalization_and_company_scoping(company_id: str) -> None:
    other_id = f"roster-{uuid4().hex}"
    await companies.create_company(id=other_id, name="Other Roster", slug=other_id)
    agent = await human_agents.add_agent(
        company_id=company_id,
        name="  Ada Lovelace  ",
        phone="+1 (415) 555-0123",
        email=" ada@example.test ",
    )
    try:
        assert agent["name"] == "Ada Lovelace"
        assert agent["phone"] == "+14155550123"
        assert agent["email"] == "ada@example.test"
        assert [row["id"] for row in await human_agents.list_agents(company_id=company_id)] == [
            agent["id"]
        ]
        assert await human_agents.list_agents(company_id=other_id) == []
        with pytest.raises(NotFoundError):
            await human_agents.set_availability(
                company_id=other_id,
                agent_id=int(agent["id"]),
                availability="available",
            )
    finally:
        await execute("DELETE FROM companies WHERE id=:id", id=other_id)


@pytest.mark.parametrize(
    ("name", "phone", "email"),
    [
        ("", "+14155550123", None),
        ("Staff", "4155550123", None),
        ("Staff", "+14155550123", "not-an-email"),
    ],
)
async def test_invalid_staff_record_is_rejected(
    company_id: str, name: str, phone: str, email: str | None
) -> None:
    with pytest.raises(ValidationError):
        await human_agents.add_agent(
            company_id=company_id, name=name, phone=phone, email=email
        )


async def test_staff_claim_is_atomic_and_can_be_released(company_id: str) -> None:
    agent = await human_agents.add_agent(
        company_id=company_id, name="Ada", phone="+14155550123"
    )
    agent_id = int(agent["id"])
    await human_agents.set_availability(
        company_id=company_id, agent_id=agent_id, availability="available"
    )

    first_claim = await human_agents.claim_agent(company_id=company_id, agent_id=agent_id)
    second_claim = await human_agents.claim_agent(company_id=company_id, agent_id=agent_id)
    assert first_claim is not None
    assert second_claim is None
    assert await human_agents.next_available(company_id=company_id) is None

    await human_agents.release_claim(company_id=company_id, agent_id=agent_id)
    next_agent = await human_agents.next_available(company_id=company_id)
    assert next_agent is not None
    assert next_agent["id"] == agent_id


async def test_escalation_status_and_tenant_scope(company_id: str) -> None:
    other_id = f"escalation-{uuid4().hex}"
    await companies.create_company(id=other_id, name="Other Company", slug=other_id)
    call_id = f"escalation-call-{uuid4().hex}"
    await calls.start_call(call_id=call_id, direction="inbound", company_id=company_id)
    escalation_id = await escalations.create_escalation(
        call_id=call_id,
        company_id=company_id,
        reason="Customer requested a callback",
        urgent=True,
        caller_name="Ada",
        caller_phone="+14155550123",
    )
    try:
        rows = await escalations.list_escalations(company_id=company_id)
        assert len(rows) == 1
        assert rows[0]["urgent"] is True
        assert await escalations.list_escalations(company_id=other_id) == []
        assert not await escalations.set_escalation_status(
            company_id=other_id, escalation_id=escalation_id, status="resolved"
        )
        assert await escalations.set_escalation_status(
            company_id=company_id, escalation_id=escalation_id, status="resolved"
        )
        row = (await escalations.list_escalations(company_id=company_id))[0]
        assert row["status"] == "resolved"
        assert row["resolved_at"] is not None
    finally:
        await execute("DELETE FROM companies WHERE id=:id", id=company_id)
        await execute("DELETE FROM companies WHERE id=:id", id=other_id)
