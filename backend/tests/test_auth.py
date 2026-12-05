from __future__ import annotations

from uuid import uuid4

import pytest

from app.db import execute
from app.errors import ValidationError
from app.services import auth, companies


async def test_password_hash_and_authentication_are_case_insensitive() -> None:
    company_id = f"auth-{uuid4().hex}"
    email = f"test-{uuid4().hex}@example.test"
    await companies.create_company(
        id=company_id, name="Auth Test", slug=company_id
    )
    user = await auth.create_user(
        email=email, password="correct-horse-battery", role="support", company_id=company_id
    )
    try:
        authenticated = await auth.authenticate(email.upper(), "correct-horse-battery")

        assert authenticated is not None
        assert authenticated["email"] == email
        assert authenticated["role"] == "support"
        assert "password_hash" not in authenticated
    finally:
        await execute("DELETE FROM dashboard_users WHERE id=:id", id=user["id"])
        await execute("DELETE FROM companies WHERE id=:id", id=company_id)


async def test_password_change_revokes_existing_sessions() -> None:
    company_id = f"auth-{uuid4().hex}"
    email = f"test-{uuid4().hex}@example.test"
    await companies.create_company(
        id=company_id, name="Auth Test", slug=company_id
    )
    user = await auth.create_user(
        email=email, password="old-password-123", role="support", company_id=company_id
    )
    token = await auth.create_session(int(user["id"]))
    try:
        assert await auth.session_user(token) is not None
        assert await auth.change_password(
            user_id=int(user["id"]),
            current_password="old-password-123",
            new_password="new-password-456",
        )
        assert await auth.session_user(token) is None
        assert await auth.authenticate(email, "old-password-123") is None
        assert await auth.authenticate(email, "new-password-456") is not None
    finally:
        await auth.revoke_session(token)
        await execute("DELETE FROM dashboard_users WHERE id=:id", id=user["id"])
        await execute("DELETE FROM companies WHERE id=:id", id=company_id)


@pytest.mark.parametrize(
    ("email", "password", "role", "company_id"),
    [
        ("invalid", "long-enough-password", "support", "default"),
        ("user@example.test", "short", "support", "default"),
        ("user@example.test", "long-enough-password", "owner", "default"),
        ("user@example.test", "long-enough-password", "manager", None),
    ],
)
async def test_invalid_user_creation_is_rejected(
    email: str, password: str, role: str, company_id: str | None
) -> None:
    with pytest.raises(ValidationError):
        await auth.create_user(
            email=email, password=password, role=role, company_id=company_id
        )
