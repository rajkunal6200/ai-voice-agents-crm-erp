from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
import respx

from app.config import settings
from app.db import execute, fetch_one
from app.services import channels


@pytest.mark.parametrize(
    ("channel", "setting_name", "endpoint"),
    [
        ("email", "notification_email_api_url", "https://mail.example.test/send"),
        ("sms", "notification_sms_api_url", "https://sms.example.test/send"),
    ],
)
@respx.mock
async def test_bridge_delivery_records_provider_status(
    monkeypatch: pytest.MonkeyPatch,
    channel: str,
    setting_name: str,
    endpoint: str,
) -> None:
    monkeypatch.setattr(settings, setting_name, endpoint)
    route = respx.post(endpoint).mock(
        return_value=httpx.Response(202, headers={"x-message-id": "provider-42"})
    )
    notification_id = await channels.queue_notification(
        channel=channel,
        recipient="recipient@example.test" if channel == "email" else "+14155550123",
        subject="Test notification",
        body="Hello from a local test",
        company_id="default",
    )
    try:
        assert await channels.dispatch_notification(notification_id) == "sent"
        row = await fetch_one(
            "SELECT status, provider_id, sent_at FROM notifications WHERE id=:id",
            id=notification_id,
        )
        assert row is not None
        assert row["status"] == "sent"
        assert row["provider_id"] == "provider-42"
        assert row["sent_at"] is not None
        assert route.calls[0].request.read() is not None
    finally:
        await execute("DELETE FROM notifications WHERE id=:id", id=notification_id)


@respx.mock
async def test_failed_bridge_delivery_can_be_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_endpoint = "https://mail-fail.example.test/send"
    retry_endpoint = "https://mail-retry.example.test/send"
    monkeypatch.setattr(settings, "notification_email_api_url", first_endpoint)
    respx.post(first_endpoint).mock(return_value=httpx.Response(503, text="unavailable"))
    notification_id = await channels.queue_notification(
        channel="email",
        recipient="recipient@example.test",
        subject="Retry test",
        body="Retry safely",
        company_id="default",
    )
    try:
        assert await channels.dispatch_notification(notification_id) == "failed"
        failed = await fetch_one(
            "SELECT status, error FROM notifications WHERE id=:id", id=notification_id
        )
        assert failed is not None and failed["status"] == "failed"
        assert failed["error"]

        monkeypatch.setattr(settings, "notification_email_api_url", retry_endpoint)
        retry_route = respx.post(retry_endpoint).mock(
            return_value=httpx.Response(202, headers={"x-message-id": "retry-1"})
        )
        assert await channels.retry_notification(
            company_id="default", notification_id=notification_id
        ) == "sent"
        assert retry_route.called
    finally:
        await execute("DELETE FROM notifications WHERE id=:id", id=notification_id)


@pytest.mark.parametrize("channel", ["email", "sms"])
async def test_unconfigured_bridge_leaves_notification_queued(
    monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    monkeypatch.setattr(settings, "notification_email_api_url", "")
    monkeypatch.setattr(settings, "notification_sms_api_url", "")
    monkeypatch.setattr(settings, "gmail_smtp_user", "")
    monkeypatch.setattr(settings, "gmail_app_password", "")
    notification_id = await channels.queue_notification(
        channel=channel,
        recipient="recipient@example.test",
        body="No provider configured",
        company_id="default",
    )
    try:
        assert await channels.dispatch_notification(notification_id) == "queued"
        row = await fetch_one(
            "SELECT status FROM notifications WHERE id=:id", id=notification_id
        )
        assert row == {"status": "queued"}
    finally:
        await execute("DELETE FROM notifications WHERE id=:id", id=notification_id)


@respx.mock
async def test_whatsapp_queue_uses_configured_default_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender_id = "test-sender-id"
    monkeypatch.setattr(settings, "whatsapp_access_token", "test-access-token")
    monkeypatch.setattr(settings, "whatsapp_phone_number_id", sender_id)
    monkeypatch.setattr(
        settings, "whatsapp_api_base_url", "https://graph.facebook.com/v27.0"
    )
    route = respx.post(
        f"https://graph.facebook.com/v27.0/{sender_id}/messages"
    ).mock(return_value=httpx.Response(200, json={"messages": [{"id": "wamid.test"}]}))
    notification_id = await channels.queue_notification(
        channel="whatsapp",
        recipient="14155550123",
        body="Test reply",
        company_id="default",
    )
    try:
        assert await channels.dispatch_notification(notification_id) == "sent"
        request = route.calls[0].request
        assert request.headers["Authorization"] == "Bearer test-access-token"
        assert b"Test reply" in request.content
        row = await fetch_one(
            "SELECT status, provider_id FROM notifications WHERE id=:id",
            id=notification_id,
        )
        assert row == {"status": "sent", "provider_id": "wamid.test"}
    finally:
        await execute("DELETE FROM notifications WHERE id=:id", id=notification_id)


async def test_idempotency_key_returns_the_original_notification() -> None:
    key = f"booking-{uuid4().hex}"
    first = await channels.queue_notification(
        channel="email",
        recipient="one@example.test",
        body="First body",
        company_id="default",
        idempotency_key=key,
    )
    second = await channels.queue_notification(
        channel="email",
        recipient="two@example.test",
        body="Second body",
        company_id="default",
        idempotency_key=key,
    )
    try:
        assert second == first
        rows = await fetch_one(
            "SELECT count(*) AS count, min(body) AS body FROM notifications "
            "WHERE idempotency_key=:key",
            key=key,
        )
        assert rows == {"count": 1, "body": "First body"}
    finally:
        await execute(
            "DELETE FROM notifications WHERE idempotency_key=:key", key=key
        )
