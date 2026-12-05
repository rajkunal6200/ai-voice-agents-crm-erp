"""Dashboard accounts, password hashes, and revocable cookie sessions."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
from typing import Any

from app.config import settings
from app.db import execute, execute_returning, fetch_all, fetch_one
from app.errors import ValidationError

PASSWORD_ITERATIONS = 310_000
ROLES = {"owner", "manager", "support", "auditor"}


def _password_hash(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), PASSWORD_ITERATIONS
    ).hex()
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt}${digest}"


def _password_matches(password: str, encoded: str) -> bool:
    try:
        scheme, iterations, salt, expected = encoded.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt), int(iterations)
        ).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def bootstrap_owner() -> None:
    """Create the first global owner from environment configuration once."""
    email = settings.dashboard_bootstrap_email.strip().lower()
    password = settings.dashboard_bootstrap_password
    if not email and not password:
        return
    if not email or len(password) < 12:
        raise ValidationError(
            "Dashboard bootstrap needs an email and a password of at least 12 characters"
        )
    existing = await fetch_one("SELECT id FROM dashboard_users LIMIT 1")
    if existing:
        return
    encoded = await asyncio.to_thread(_password_hash, password)
    await execute(
        """INSERT INTO dashboard_users (email, password_hash, role, company_id)
           VALUES (:email, :password_hash, 'owner', NULL)
           ON CONFLICT DO NOTHING""",
        email=email,
        password_hash=encoded,
    )


async def authenticate(email: str, password: str) -> dict[str, Any] | None:
    row = await fetch_one(
        """SELECT id, email, password_hash, role, company_id
           FROM dashboard_users WHERE email=lower(:email) AND active=true""",
        email=email.strip(),
    )
    if not row or not await asyncio.to_thread(
        _password_matches, password, str(row["password_hash"])
    ):
        return None
    return {
        "id": int(row["id"]),
        "email": str(row["email"]),
        "role": str(row["role"]),
        "company_id": row["company_id"],
    }


async def change_password(
    *, user_id: int, current_password: str, new_password: str
) -> bool:
    if len(new_password) < 12:
        raise ValidationError("Password must be at least 12 characters")
    row = await fetch_one(
        "SELECT password_hash FROM dashboard_users WHERE id=:user_id AND active=true",
        user_id=user_id,
    )
    if not row or not await asyncio.to_thread(
        _password_matches, current_password, str(row["password_hash"])
    ):
        return False
    password_hash = await asyncio.to_thread(_password_hash, new_password)
    changed = await execute_returning(
        """WITH updated AS (
               UPDATE dashboard_users SET password_hash=:password_hash
               WHERE id=:user_id AND password_hash=:old_password_hash
               RETURNING id
           ), revoked AS (
               DELETE FROM dashboard_sessions
               WHERE user_id IN (SELECT id FROM updated)
               RETURNING user_id
           )
           SELECT updated.id
           FROM updated CROSS JOIN (SELECT count(*) FROM revoked) AS cleanup""",
        password_hash=password_hash,
        old_password_hash=row["password_hash"],
        user_id=user_id,
    )
    return bool(changed)


async def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    await execute(
        """INSERT INTO dashboard_sessions (token_hash, user_id, expires_at)
           VALUES (:token_hash, :user_id,
                   now() + CAST(:hours AS integer) * interval '1 hour')""",
        token_hash=_token_hash(token),
        user_id=user_id,
        hours=max(1, min(settings.dashboard_session_hours, 168)),
    )
    return token


async def session_user(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    row = await fetch_one(
        """SELECT u.id, u.email, u.role, u.company_id
           FROM dashboard_sessions s
           JOIN dashboard_users u ON u.id=s.user_id
           WHERE s.token_hash=:token_hash AND s.expires_at > now() AND u.active=true""",
        token_hash=_token_hash(token),
    )
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "email": str(row["email"]),
        "role": str(row["role"]),
        "company_id": row["company_id"],
    }


async def revoke_session(token: str | None) -> None:
    if token:
        await execute(
            "DELETE FROM dashboard_sessions WHERE token_hash=:token_hash",
            token_hash=_token_hash(token),
        )


async def create_user(
    *, email: str, password: str, role: str, company_id: str | None
) -> dict[str, Any]:
    normalized_email = email.strip().lower()
    if "@" not in normalized_email or len(normalized_email) > 254:
        raise ValidationError("Enter a valid email address")
    if len(password) < 12:
        raise ValidationError("Password must be at least 12 characters")
    if role not in ROLES - {"owner"}:
        raise ValidationError("New users can be managers, support staff, or auditors")
    if role == "manager" and not company_id:
        raise ValidationError("Managers must belong to a company")
    if not company_id:
        raise ValidationError("Users must belong to a company")
    password_hash = await asyncio.to_thread(_password_hash, password)
    rows = await execute_returning(
        """INSERT INTO dashboard_users (email, password_hash, role, company_id)
           VALUES (:email, :password_hash, :role, :company_id)
           RETURNING id, email, role, company_id, active, created_at""",
        email=normalized_email,
        password_hash=password_hash,
        role=role,
        company_id=company_id,
    )
    return rows[0]


async def list_users(*, company_id: str | None = None) -> list[dict[str, Any]]:
    if company_id:
        return await fetch_all(
            """SELECT id, email, role, company_id, active, created_at
               FROM dashboard_users WHERE company_id=:company_id
               ORDER BY created_at""",
            company_id=company_id,
        )
    return await fetch_all(
        """SELECT id, email, role, company_id, active, created_at
           FROM dashboard_users ORDER BY created_at"""
    )


async def set_user_active(
    *, user_id: int, active: bool, company_id: str | None, actor_role: str
) -> bool:
    rows = await execute_returning(
        """UPDATE dashboard_users SET active=:active
           WHERE id=:user_id AND role <> 'owner'
             AND (:actor_role = 'owner' OR role <> 'manager')
             AND (CAST(:company_id AS TEXT) IS NULL OR company_id=CAST(:company_id AS TEXT))
           RETURNING id""",
        user_id=user_id,
        active=active,
        company_id=company_id,
        actor_role=actor_role,
    )
    if not rows:
        return False
    if not active:
        await execute("DELETE FROM dashboard_sessions WHERE user_id=:user_id", user_id=user_id)
    return True
