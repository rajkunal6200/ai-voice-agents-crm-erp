"""Small Google Calendar REST adapter using an OAuth refresh token."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote

import httpx

from app.config import settings
from app.errors import IntegrationError

TOKEN_URL = "https://oauth2.googleapis.com/token"
API_ROOT = "https://www.googleapis.com/calendar/v3"
_cached_token: str | None = None
_token_expiry = 0.0
_token_lock = asyncio.Lock()


def configured() -> bool:
    return bool(
        settings.google_calendar_client_id
        and settings.google_calendar_client_secret
        and settings.google_calendar_refresh_token
    )


async def _access_token() -> str:
    global _cached_token, _token_expiry
    if not configured():
        raise IntegrationError("Google Calendar OAuth is not configured")
    async with _token_lock:
        if _cached_token and _token_expiry > time.monotonic() + 60:
            return _cached_token
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                TOKEN_URL,
                data={
                    "client_id": settings.google_calendar_client_id,
                    "client_secret": settings.google_calendar_client_secret,
                    "refresh_token": settings.google_calendar_refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        if response.status_code >= 400:
            raise IntegrationError(
                f"Google Calendar token refresh failed ({response.status_code})"
            )
        payload = response.json()
        _cached_token = str(payload["access_token"])
        _token_expiry = time.monotonic() + int(payload.get("expires_in", 3600))
        return _cached_token


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC)


async def busy_intervals(
    *, calendar_id: str, starts_at: datetime, ends_at: datetime, timezone: str
) -> list[tuple[datetime, datetime]]:
    result = await busy_intervals_by_calendar(
        calendar_ids=[calendar_id],
        starts_at=starts_at,
        ends_at=ends_at,
        timezone=timezone,
    )
    return result.get(calendar_id, [])


async def busy_intervals_by_calendar(
    *, calendar_ids: list[str], starts_at: datetime, ends_at: datetime, timezone: str
) -> dict[str, list[tuple[datetime, datetime]]]:
    unique_ids = list(dict.fromkeys(item.strip() for item in calendar_ids if item.strip()))
    if not unique_ids:
        return {}
    token = await _access_token()
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{API_ROOT}/freeBusy",
            headers=_headers(token),
            json={
                "timeMin": starts_at.astimezone(UTC).isoformat(),
                "timeMax": ends_at.astimezone(UTC).isoformat(),
                "timeZone": timezone,
                "items": [{"id": item} for item in unique_ids],
            },
        )
    if response.status_code >= 400:
        raise IntegrationError(
            f"Google Calendar free/busy request failed ({response.status_code})"
        )
    calendars = response.json().get("calendars", {})
    result: dict[str, list[tuple[datetime, datetime]]] = {}
    for calendar_id in unique_ids:
        calendar = calendars.get(calendar_id) or {}
        if calendar.get("errors"):
            raise IntegrationError(
                f"Google Calendar could not read calendar {calendar_id}"
            )
        result[calendar_id] = [
            (_parse_datetime(item["start"]), _parse_datetime(item["end"]))
            for item in calendar.get("busy", [])
        ]
    return result


async def create_event(
    *,
    calendar_id: str,
    starts_at: datetime,
    ends_at: datetime,
    timezone: str,
    summary: str,
    description: str,
    location: str | None = None,
) -> dict[str, Any]:
    token = await _access_token()
    encoded_calendar = quote(calendar_id, safe="")
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{API_ROOT}/calendars/{encoded_calendar}/events",
            headers=_headers(token),
            json={
                "summary": summary,
                "description": description,
                **({"location": location} if location else {}),
                "start": {"dateTime": starts_at.isoformat(), "timeZone": timezone},
                "end": {"dateTime": ends_at.isoformat(), "timeZone": timezone},
            },
        )
    if response.status_code >= 400:
        raise IntegrationError(
            f"Google Calendar event creation failed ({response.status_code})"
        )
    return cast(dict[str, Any], response.json())


async def delete_event(*, calendar_id: str, event_id: str) -> None:
    token = await _access_token()
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.delete(
            f"{API_ROOT}/calendars/{quote(calendar_id, safe='')}/events/{quote(event_id, safe='')}",
            headers=_headers(token),
        )
    if response.status_code not in {200, 204, 404, 410}:
        raise IntegrationError(
            f"Google Calendar event deletion failed ({response.status_code})"
        )


async def update_event(
    *,
    calendar_id: str,
    event_id: str,
    starts_at: datetime,
    ends_at: datetime,
    timezone: str,
) -> None:
    token = await _access_token()
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.patch(
            f"{API_ROOT}/calendars/{quote(calendar_id, safe='')}/events/{quote(event_id, safe='')}",
            headers=_headers(token),
            json={
                "start": {"dateTime": starts_at.isoformat(), "timeZone": timezone},
                "end": {"dateTime": ends_at.isoformat(), "timeZone": timezone},
            },
        )
    if response.status_code >= 400:
        raise IntegrationError(
            f"Google Calendar event update failed ({response.status_code})"
        )
