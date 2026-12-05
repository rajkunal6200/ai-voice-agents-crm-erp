from __future__ import annotations

import time
from datetime import UTC, datetime
from urllib.parse import unquote

import httpx
import pytest
import respx

from app.config import settings
from app.errors import IntegrationError
from app.services import google_calendar


@pytest.fixture(autouse=True)
def calendar_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_calendar_client_id", "test-client")
    monkeypatch.setattr(settings, "google_calendar_client_secret", "test-secret")
    monkeypatch.setattr(settings, "google_calendar_refresh_token", "test-refresh")
    monkeypatch.setattr(google_calendar, "_cached_token", None)
    monkeypatch.setattr(google_calendar, "_token_expiry", 0.0)


@respx.mock
async def test_access_token_refresh_is_cached() -> None:
    token_route = respx.post(google_calendar.TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "access-1", "expires_in": 3600})
    )

    first = await google_calendar._access_token()
    second = await google_calendar._access_token()

    assert first == second == "access-1"
    assert token_route.call_count == 1
    assert "grant_type=refresh_token" in token_route.calls[0].request.content.decode()


@respx.mock
async def test_freebusy_deduplicates_calendars_and_parses_intervals() -> None:
    google_calendar._cached_token = "cached-token"
    google_calendar._token_expiry = time.monotonic() + 3600
    route = respx.post(f"{google_calendar.API_ROOT}/freeBusy").mock(
        return_value=httpx.Response(
            200,
            json={
                "calendars": {
                    "team@example.test": {
                        "busy": [{
                            "start": "2026-12-07T09:00:00+05:30",
                            "end": "2026-12-07T09:30:00+05:30",
                        }]
                    }
                }
            },
        )
    )

    result = await google_calendar.busy_intervals_by_calendar(
        calendar_ids=[" team@example.test ", "team@example.test", ""],
        starts_at=datetime(2026, 12, 7, 0, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 8, 0, 0, tzinfo=UTC),
        timezone="Asia/Kolkata",
    )

    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer cached-token"
    assert request.content.decode().count("team@example.test") == 1
    assert result["team@example.test"] == [
        (
            datetime(2026, 12, 7, 3, 30, tzinfo=UTC),
            datetime(2026, 12, 7, 4, 0, tzinfo=UTC),
        )
    ]


@respx.mock
async def test_freebusy_provider_and_calendar_errors_are_mapped() -> None:
    google_calendar._cached_token = "cached-token"
    google_calendar._token_expiry = time.monotonic() + 3600
    respx.post(f"{google_calendar.API_ROOT}/freeBusy").mock(
        return_value=httpx.Response(
            200,
            json={"calendars": {"team": {"errors": [{"reason": "notFound"}]}}},
        )
    )

    with pytest.raises(IntegrationError, match="could not read calendar"):
        await google_calendar.busy_intervals(
            calendar_id="team",
            starts_at=datetime(2026, 12, 7, tzinfo=UTC),
            ends_at=datetime(2026, 12, 8, tzinfo=UTC),
            timezone="UTC",
        )


@respx.mock
async def test_create_update_and_delete_calendar_events() -> None:
    google_calendar._cached_token = "cached-token"
    google_calendar._token_expiry = time.monotonic() + 3600
    event_route = respx.post(
        f"{google_calendar.API_ROOT}/calendars/team%2Fwest%40example.test/events"
    ).mock(return_value=httpx.Response(200, json={"id": "event-1"}))
    update_route = respx.patch(
        f"{google_calendar.API_ROOT}/calendars/team%2Fwest%40example.test/events/event-1"
    ).mock(return_value=httpx.Response(200, json={"id": "event-1"}))
    delete_route = respx.delete(
        f"{google_calendar.API_ROOT}/calendars/team%2Fwest%40example.test/events/event-1"
    ).mock(return_value=httpx.Response(204))
    starts_at = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    ends_at = datetime(2026, 12, 7, 9, 30, tzinfo=UTC)

    created = await google_calendar.create_event(
        calendar_id="team/west@example.test",
        starts_at=starts_at,
        ends_at=ends_at,
        timezone="UTC",
        summary="Appointment",
        description="Customer booking",
        location="Office",
    )
    await google_calendar.update_event(
        calendar_id="team/west@example.test",
        event_id="event-1",
        starts_at=starts_at,
        ends_at=ends_at,
        timezone="UTC",
    )
    await google_calendar.delete_event(
        calendar_id="team/west@example.test", event_id="event-1"
    )

    assert created == {"id": "event-1"}
    assert event_route.called and update_route.called and delete_route.called
    assert "Office" in event_route.calls[0].request.content.decode()
    assert unquote(event_route.calls[0].request.url.path).endswith(
        "/calendars/team/west@example.test/events"
    )


@respx.mock
async def test_missing_credentials_and_http_errors_are_safe() -> None:
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(settings, "google_calendar_client_id", "")
    monkeypatch.setattr(settings, "google_calendar_client_secret", "")
    monkeypatch.setattr(settings, "google_calendar_refresh_token", "")
    with pytest.raises(IntegrationError, match="not configured"):
        await google_calendar._access_token()
    monkeypatch.undo()

    respx.post(google_calendar.TOKEN_URL).mock(
        return_value=httpx.Response(401, json={"error": "invalid_grant"})
    )
    with pytest.raises(IntegrationError, match=r"token refresh failed \(401\)"):
        await google_calendar._access_token()
