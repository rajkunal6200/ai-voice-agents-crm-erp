"""Signed, company-scoped customer links for managing one appointment."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

from app.config import settings


def create_management_token(appointment_id: int, company_id: str) -> str | None:
    secret = settings.appointment_link_secret
    if len(secret) < 32:
        return None
    payload = json.dumps(
        {"appointment_id": appointment_id, "company_id": company_id},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    signature = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def verify_management_token(token: str) -> tuple[int, str] | None:
    secret = settings.appointment_link_secret
    if len(secret) < 32:
        return None
    try:
        encoded, signature = token.split(".", 1)
        payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        values = json.loads(payload)
        appointment_id = int(values["appointment_id"])
        company_id = str(values["company_id"])
        if appointment_id <= 0 or not company_id:
            return None
        return appointment_id, company_id
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def management_url(appointment_id: int, company_id: str) -> str | None:
    token = create_management_token(appointment_id, company_id)
    base_url = settings.public_api_base_url.strip().rstrip("/")
    if not token or not base_url:
        return None
    return f"{base_url}/api/public/appointments/{token}"
