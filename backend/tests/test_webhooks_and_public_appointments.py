from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import httpx
from httpx import ASGITransport

from app.config import settings
from app.db import fetch_one
from app.main import app
from app.services import appointment_links, scheduling


def _anonymous_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_public_appointment_link_can_be_viewed_and_cancelled(monkeypatch) -> None:
    monkeypatch.setattr(settings, "appointment_link_secret", "public-link-secret-" + "x" * 32)
    appointment = await scheduling.book(
        starts_at=datetime.now(UTC) + timedelta(days=10),
        company_id="default",
        customer_name="Test Customer",
        customer_phone="+14155550123",
        timezone="Asia/Kolkata",
    )
    token = appointment_links.create_management_token(appointment.id, "default")
    assert token is not None

    async with _anonymous_client() as client:
        page = await client.get(f"/api/public/appointments/{token}")
        assert page.status_code == 200
        assert "Manage your appointment" in page.text
        cancelled = await client.post(f"/api/public/appointments/{token}/cancel")

    assert cancelled.status_code == 200
    assert "Appointment cancelled" in cancelled.text
    row = await fetch_one(
        "SELECT status FROM appointments WHERE id=:id", id=appointment.id
    )
    assert row == {"status": "cancelled"}


async def test_public_appointment_link_rejects_bad_token(monkeypatch) -> None:
    monkeypatch.setattr(settings, "appointment_link_secret", "public-link-secret-" + "x" * 32)

    async with _anonymous_client() as client:
        response = await client.get("/api/public/appointments/not-a-valid-token")

    assert response.status_code == 404
    assert "Appointment unavailable" in response.text


async def test_whatsapp_webhook_signature_and_audio_deduplication(
    monkeypatch,
) -> None:
    secret = "whatsapp-test-app-secret"
    sender_id = "local-test-sender"
    monkeypatch.setattr(settings, "whatsapp_app_secret", secret)
    monkeypatch.setattr(settings, "whatsapp_verify_token", "verify-test-token")
    monkeypatch.setattr(settings, "whatsapp_phone_number_id", sender_id)

    payload = {
        "entry": [{
            "changes": [{
                "value": {
                    "metadata": {"phone_number_id": sender_id},
                    "contacts": [{"profile": {"name": "Test Caller"}}],
                    "messages": [{
                        "from": "14155550123",
                        "id": "wamid-local-audio-1",
                        "type": "audio",
                        "audio": {"id": "media-local-1", "mime_type": "audio/ogg"},
                    }],
                }
            }]
        }]
    }
    raw = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()

    async with _anonymous_client() as client:
        rejected = await client.post(
            "/api/whatsapp/webhook",
            content=raw,
            headers={"x-hub-signature-256": "sha256=bad"},
        )
        accepted = await client.post(
            "/api/whatsapp/webhook",
            content=raw,
            headers={"x-hub-signature-256": signature},
        )
        duplicate = await client.post(
            "/api/whatsapp/webhook",
            content=raw,
            headers={"x-hub-signature-256": signature},
        )

    assert rejected.status_code == 403
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "media_queued"
    assert duplicate.status_code == 200
    assert duplicate.json()["status"] == "duplicate"
    job = await fetch_one(
        "SELECT media_id, media_type, status FROM whatsapp_media_jobs "
        "WHERE message_id=:message_id",
        message_id="wamid-local-audio-1",
    )
    assert job == {"media_id": "media-local-1", "media_type": "audio", "status": "queued"}


async def test_whatsapp_webhook_get_verification_uses_verify_token(monkeypatch) -> None:
    monkeypatch.setattr(settings, "whatsapp_verify_token", "verify-test-token")

    async with _anonymous_client() as client:
        valid = await client.get(
            "/api/whatsapp/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "verify-test-token",
                "hub.challenge": "challenge-123",
            },
        )
        invalid = await client.get(
            "/api/whatsapp/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong-token",
                "hub.challenge": "challenge-123",
            },
        )

    assert valid.status_code == 200
    assert valid.text == "challenge-123"
    assert invalid.status_code == 403
