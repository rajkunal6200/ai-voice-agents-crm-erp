"""Dashboard accounts, password hashes, and revocable cookie sessions."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

import httpx
from sqlalchemy import text

from app.config import settings
from app.db import execute, execute_returning, fetch_all, fetch_one, transaction
from app.errors import ValidationError
from app.observability.logging import get_logger

PASSWORD_ITERATIONS = 310_000
ROLES = {"owner", "manager", "support", "auditor"}
SIGNUP_OTP_MAX_ATTEMPTS = 5
log = get_logger(__name__)


class SignupUnavailableError(RuntimeError):
    """Raised when email verification is not configured for this deployment."""


def _normalize_email(email: str) -> str:
    normalized = email.strip().lower()
    if (
        len(normalized) > 254
        or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", normalized)
    ):
        raise ValidationError("Enter a valid email address")
    return normalized


def _otp_hash(email: str, code: str) -> str:
    secret = settings.dashboard_otp_secret.encode()
    return hmac.new(secret, f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def _send_signup_otp_sync(recipient: str, code: str) -> None:
    message = EmailMessage()
    message["From"] = settings.gmail_smtp_user
    message["To"] = recipient
    message["Subject"] = "Your Agent Operations verification code"
    message.set_content(
        f"Your verification code is {code}. It expires in 10 minutes. "
        "If you did not request this code, you can ignore this email."
    )
    with smtplib.SMTP(
        settings.gmail_smtp_host, settings.gmail_smtp_port, timeout=20
    ) as client:
        client.starttls(context=ssl.create_default_context())
        client.login(settings.gmail_smtp_user, settings.gmail_app_password)
        client.send_message(message)


async def _send_signup_otp(recipient: str, code: str) -> None:
    subject = "Your Agent Operations verification code"
    body = (
        f"Your verification code is {code}. It expires in 10 minutes. "
        "If you did not request this code, you can ignore this email."
    )
    if settings.notification_email_api_url.strip():
        bridge_payload: dict[str, str] = {
            "company_id": "signup",
            "to": recipient,
            "subject": subject,
            "body": body,
        }
        if settings.notification_email_api_token.strip():
            bridge_payload["bridge_token"] = settings.notification_email_api_token.strip()
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            response = await client.post(
                settings.notification_email_api_url,
                json=bridge_payload,
            )
            response.raise_for_status()
            if settings.notification_email_api_token.strip():
                result = response.json()
                if not isinstance(result, dict) or result.get("accepted") is not True:
                    raise RuntimeError("Email bridge did not accept the message")
        return
    if settings.resend_api_key.strip() and settings.resend_from_email.strip():
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {settings.resend_api_key.strip()}"
                },
                json={
                    "from": settings.resend_from_email.strip(),
                    "to": [recipient],
                    "subject": subject,
                    "text": body,
                },
            )
            response.raise_for_status()
        return
    await asyncio.to_thread(_send_signup_otp_sync, recipient, code)


async def _signup_rate_allowed(bucket: str, limit: int) -> bool:
    bucket_hash = hmac.new(
        settings.dashboard_otp_secret.encode(), bucket.encode(), hashlib.sha256
    ).hexdigest()
    rows = await execute_returning(
        """INSERT INTO dashboard_signup_rate_limits
               (bucket_hash, window_started_at, attempts)
           VALUES (:bucket_hash, now(), 1)
           ON CONFLICT (bucket_hash) DO UPDATE SET
               attempts = CASE
                   WHEN dashboard_signup_rate_limits.window_started_at <
                        now() - interval '1 hour' THEN 1
                   ELSE dashboard_signup_rate_limits.attempts + 1
               END,
               window_started_at = CASE
                   WHEN dashboard_signup_rate_limits.window_started_at <
                        now() - interval '1 hour' THEN now()
                   ELSE dashboard_signup_rate_limits.window_started_at
               END
           RETURNING attempts""",
        bucket_hash=bucket_hash,
    )
    return bool(rows and int(rows[0]["attempts"]) <= limit)


async def request_signup_otp(*, email: str, client_ip: str) -> str:
    """Send a verification code, returning a generic accepted/throttled state."""
    normalized_email = _normalize_email(email)
    http_email_configured = bool(settings.notification_email_api_url.strip()) or bool(
        settings.resend_api_key.strip() and settings.resend_from_email.strip()
    )
    gmail_configured = bool(
        settings.gmail_smtp_user.strip() and settings.gmail_app_password.strip()
    )
    if len(settings.dashboard_otp_secret) < 32 or (
        not http_email_configured and not gmail_configured
    ):
        raise SignupUnavailableError(
            "Email sign-up is not configured. Set DASHBOARD_OTP_SECRET, "
            "NOTIFICATION_EMAIL_API_URL, RESEND_API_KEY and RESEND_FROM_EMAIL, "
            "or Gmail SMTP credentials."
        )

    # Keep only a digest of the client address in the rate-limit table.
    ip_digest = hashlib.sha256((client_ip or "unknown").encode()).hexdigest()
    email_ok = await _signup_rate_allowed(f"email:{normalized_email}", 3)
    ip_ok = await _signup_rate_allowed(f"ip:{ip_digest}", 10)
    if not email_ok or not ip_ok:
        return "throttled"

    await execute(
        "DELETE FROM dashboard_signup_rate_limits "
        "WHERE window_started_at < now() - interval '2 days'"
    )
    await execute(
        "DELETE FROM dashboard_signup_otps WHERE expires_at < now() - interval '1 day'"
    )
    existing_user = await fetch_one(
        "SELECT id FROM dashboard_users WHERE email=:email", email=normalized_email
    )
    if existing_user:
        # Avoid account enumeration: registered and unregistered emails receive
        # the same response, but no OTP is sent to an existing account.
        return "accepted"

    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = _otp_hash(normalized_email, code)
    delivery_provider = (
        "email_bridge"
        if settings.notification_email_api_url.strip()
        else "resend"
        if settings.resend_api_key.strip() and settings.resend_from_email.strip()
        else "smtp"
    )
    rows = await execute_returning(
        """INSERT INTO dashboard_signup_otps
               (email, code_hash, attempts, expires_at, last_sent_at)
           VALUES (:email, :code_hash, 0,
                   now() + interval '10 minutes', now())
           ON CONFLICT (email) DO UPDATE SET
               code_hash=EXCLUDED.code_hash,
               attempts=0,
               expires_at=EXCLUDED.expires_at,
               last_sent_at=EXCLUDED.last_sent_at
           WHERE dashboard_signup_otps.last_sent_at <
                 now() - interval '60 seconds'
           RETURNING email""",
        email=normalized_email,
        code_hash=code_hash,
    )
    if not rows:
        return "accepted"
    try:
        await _send_signup_otp(normalized_email, code)
    except Exception as exc:
        log.error(
            "signup_otp_delivery_failed",
            provider=delivery_provider,
            error_type=type(exc).__name__,
            status_code=(
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            ),
        )
        await execute(
            "DELETE FROM dashboard_signup_otps WHERE email=:email AND code_hash=:code_hash",
            email=normalized_email,
            code_hash=code_hash,
        )
        raise SignupUnavailableError(
            "Verification email could not be delivered."
        ) from exc
    return "accepted"


async def complete_signup(
    *, email: str, code: str, password: str, workspace_name: str
) -> dict[str, Any] | None:
    """Consume one valid OTP and atomically create its isolated workspace and user."""
    normalized_email = _normalize_email(email)
    if not re.fullmatch(r"\d{6}", code.strip()):
        return None
    if len(password) < 12 or len(password) > 128:
        raise ValidationError("Password must be between 12 and 128 characters")
    clean_workspace_name = workspace_name.strip()
    if not clean_workspace_name or len(clean_workspace_name) > 120:
        raise ValidationError("Workspace name must be between 1 and 120 characters")

    supplied_hash = _otp_hash(normalized_email, code.strip())
    preflight = await fetch_one(
        """SELECT code_hash, attempts, expires_at > now() AS unexpired
           FROM dashboard_signup_otps WHERE email=:email""",
        email=normalized_email,
    )
    if (
        not preflight
        or not bool(preflight["unexpired"])
        or int(preflight["attempts"]) >= SIGNUP_OTP_MAX_ATTEMPTS
    ):
        return None
    if not hmac.compare_digest(str(preflight["code_hash"]), supplied_hash):
        await execute(
            """UPDATE dashboard_signup_otps SET attempts=attempts+1
               WHERE email=:email AND attempts < :max_attempts
                 AND expires_at > now()""",
            email=normalized_email,
            max_attempts=SIGNUP_OTP_MAX_ATTEMPTS,
        )
        return None

    # Avoid the intentionally expensive password hash for invalid OTP guesses.
    password_hash = await asyncio.to_thread(_password_hash, password)
    company_id = f"workspace-{secrets.token_hex(12)}"
    result: dict[str, Any] | None = None
    async with transaction() as session:
        challenge_result = await session.execute(
            text("""SELECT code_hash, attempts, expires_at > now() AS unexpired
                    FROM dashboard_signup_otps
                    WHERE email=:email FOR UPDATE"""),
            {"email": normalized_email},
        )
        challenge = challenge_result.mappings().first()
        if not challenge:
            return None
        if (
            not bool(challenge["unexpired"])
            or int(challenge["attempts"]) >= SIGNUP_OTP_MAX_ATTEMPTS
        ):
            await session.execute(
                text("DELETE FROM dashboard_signup_otps WHERE email=:email"),
                {"email": normalized_email},
            )
            return None
        if not hmac.compare_digest(str(challenge["code_hash"]), supplied_hash):
            await session.execute(
                text(
                    "UPDATE dashboard_signup_otps SET attempts=attempts+1 "
                    "WHERE email=:email"
                ),
                {"email": normalized_email},
            )
            return None
        account_result = await session.execute(
            text("SELECT id FROM dashboard_users WHERE email=:email"),
            {"email": normalized_email},
        )
        if account_result.first():
            await session.execute(
                text("DELETE FROM dashboard_signup_otps WHERE email=:email"),
                {"email": normalized_email},
            )
            return None
        await session.execute(
            text("""INSERT INTO companies (id, name, slug, industry)
                    VALUES (:id, :name, :slug, 'general')"""),
            {"id": company_id, "name": clean_workspace_name, "slug": company_id},
        )
        user_result = await session.execute(
            text("""INSERT INTO dashboard_users (email, password_hash, role, company_id)
                    VALUES (:email, :password_hash, 'manager', :company_id)
                    RETURNING id, email, role, company_id"""),
            {
                "email": normalized_email,
                "password_hash": password_hash,
                "company_id": company_id,
            },
        )
        user = user_result.mappings().one()
        await session.execute(
            text("DELETE FROM dashboard_signup_otps WHERE email=:email"),
            {"email": normalized_email},
        )
        result = {
            "id": int(user["id"]),
            "email": str(user["email"]),
            "role": str(user["role"]),
            "company_id": str(user["company_id"]),
        }
    return result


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
