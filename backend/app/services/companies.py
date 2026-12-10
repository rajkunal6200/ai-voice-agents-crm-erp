"""Multi-company configuration and tenant lookup."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import time
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import settings
from app.db import execute, fetch_all, fetch_one
from app.errors import NotFoundError, ValidationError


@dataclass(frozen=True)
class Company:
    id: str
    name: str
    slug: str
    industry: str
    phone_number: str | None
    whatsapp_number: str | None
    whatsapp_phone_number_id: str | None
    google_calendar_id: str | None
    google_calendars: list[dict[str, Any]]
    appointment_location: str | None
    meeting_url: str | None
    timezone: str
    languages: list[str]
    greeting: str | None
    instructions: str
    escalation_phone: str | None
    escalation_email: str | None
    active: bool
def _company(row: dict[str, Any]) -> Company:
    languages = row.get("languages") or ["en", "hi"]
    if isinstance(languages, str):
        languages = [part.strip() for part in languages.split(",") if part.strip()]
    calendar_rows = row.get("google_calendars") or []
    if isinstance(calendar_rows, str):
        try:
            calendar_rows = json.loads(calendar_rows)
        except json.JSONDecodeError:
            calendar_rows = []
    calendars = [
        {
            "name": str(item.get("name") or item.get("calendar_id") or "Team"),
            "calendar_id": str(item.get("calendar_id") or ""),
            "working_days": item.get("working_days", [0, 1, 2, 3, 4]),
            "start_time": str(item.get("start_time") or "09:00"),
            "end_time": str(item.get("end_time") or "17:00"),
        }
        for item in calendar_rows
        if isinstance(item, dict) and item.get("calendar_id")
    ]
    legacy_calendar_id = row.get("google_calendar_id")
    if not calendars and legacy_calendar_id:
        calendars = [{
            "name": "Team",
            "calendar_id": str(legacy_calendar_id),
            "working_days": [0, 1, 2, 3, 4],
            "start_time": "09:00",
            "end_time": "17:00",
        }]
    return Company(
        id=row["id"],
        name=row["name"],
        slug=row["slug"],
        industry=row["industry"],
        phone_number=row.get("phone_number"),
        whatsapp_number=row.get("whatsapp_number"),
        whatsapp_phone_number_id=row.get("whatsapp_phone_number_id"),
        google_calendar_id=str(legacy_calendar_id) if legacy_calendar_id else None,
        google_calendars=calendars,
        appointment_location=row.get("appointment_location"),
        meeting_url=row.get("meeting_url"),
        timezone=row["timezone"],
        languages=list(languages),
        greeting=row.get("greeting"),
        instructions=row["instructions"],
        escalation_phone=row.get("escalation_phone"),
        escalation_email=row.get("escalation_email"),
        active=bool(row["active"]),
    )
async def list_companies() -> list[Company]:
    rows = await fetch_all(
        """SELECT id, name, slug, industry, phone_number, whatsapp_number,
                  whatsapp_phone_number_id, google_calendar_id, google_calendars,
                  appointment_location, meeting_url,
                  timezone, languages, greeting, instructions,
                  escalation_phone, escalation_email, active
           FROM companies
           WHERE id NOT IN (SELECT sandbox_company_id FROM agent_test_workspaces)
           ORDER BY name"""
    )
    return [_company(row) for row in rows]
async def get_company(company_id: str) -> Company:
    row = await fetch_one(
        """SELECT id, name, slug, industry, phone_number, whatsapp_number,
                  whatsapp_phone_number_id, google_calendar_id, google_calendars,
                  appointment_location, meeting_url,
                  timezone, languages, greeting, instructions,
                  escalation_phone, escalation_email, active
           FROM companies WHERE id = :company_id""",
        company_id=company_id,
    )
    if not row:
        raise NotFoundError("Company not found", company_id=company_id)
    return _company(row)
async def get_company_by_slug(slug: str) -> Company:
    row = await fetch_one(
        """SELECT id, name, slug, industry, phone_number, whatsapp_number,
                  whatsapp_phone_number_id, google_calendar_id, google_calendars,
                  appointment_location, meeting_url,
                  timezone, languages, greeting, instructions,
                  escalation_phone, escalation_email, active
           FROM companies WHERE slug = :slug""",
        slug=slug,
    )
    if not row:
        raise NotFoundError("Company not found", slug=slug)
    return _company(row)
async def get_company_by_whatsapp_phone_number_id(phone_number_id: str) -> Company:
    row = await fetch_one(
        """SELECT id, name, slug, industry, phone_number, whatsapp_number,
                  whatsapp_phone_number_id, google_calendar_id, google_calendars,
                  appointment_location,
                  meeting_url, timezone, languages, greeting,
                  instructions, escalation_phone, escalation_email, active
           FROM companies
           WHERE whatsapp_phone_number_id = :phone_number_id AND active = true""",
        phone_number_id=phone_number_id,
    )
    if (
        not row
        and phone_number_id
        and phone_number_id == settings.whatsapp_phone_number_id
    ):
        row = await fetch_one(
            """SELECT id, name, slug, industry, phone_number, whatsapp_number,
                      whatsapp_phone_number_id, google_calendar_id, google_calendars,
                      appointment_location, meeting_url, timezone, languages,
                      greeting, instructions, escalation_phone, escalation_email,
                      active
               FROM companies
               WHERE id='default' AND active = true
                 AND whatsapp_phone_number_id IS NULL"""
        )
    if not row:
        raise NotFoundError("No active company is configured for this WhatsApp number")
    return _company(row)
async def get_company_by_phone_number(phone_number: str) -> Company:
    row = await fetch_one(
        """SELECT id, name, slug, industry, phone_number, whatsapp_number,
                  whatsapp_phone_number_id, google_calendar_id, google_calendars,
                  appointment_location,
                  meeting_url, timezone, languages, greeting,
                  instructions, escalation_phone, escalation_email, active
           FROM companies
           WHERE regexp_replace(phone_number, '\\D', '', 'g') =
                 regexp_replace(:phone_number, '\\D', '', 'g')
             AND active = true""",
        phone_number=phone_number,
    )
    if not row:
        raise NotFoundError("No active company is configured for this phone number")
    return _company(row)
async def create_company(
    *,
    id: str,
    name: str,
    slug: str,
    industry: str = "general",
    phone_number: str | None = None,
    whatsapp_number: str | None = None,
    whatsapp_phone_number_id: str | None = None,
    google_calendar_id: str | None = None,
    google_calendars: list[dict[str, Any]] | None = None,
    appointment_location: str | None = None,
    meeting_url: str | None = None,
    timezone: str = "Asia/Kolkata",
    languages: list[str] | None = None,
    greeting: str | None = None,
    instructions: str = "",
    escalation_phone: str | None = None,
    escalation_email: str | None = None,
) -> Company:
    if not name.strip() or not slug.strip():
        raise ValidationError("Name and slug are required")
    if not id.strip():
        raise ValidationError("Company ID is required")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValidationError("Unknown timezone", timezone=timezone) from exc
    id = id.strip()
    configured_languages = [language.strip() for language in (languages or ["en", "hi"])]
    if not configured_languages or any(not language for language in configured_languages):
        raise ValidationError("At least one supported language is required")
    if google_calendars is not None and not isinstance(google_calendars, list):
        raise ValidationError("Staff calendars must be a list")
    calendar_options: list[dict[str, Any]] = []
    seen_calendar_ids: set[str] = set()
    for item in google_calendars or []:
        if not isinstance(item, dict):
            raise ValidationError("Each staff calendar must include a name and Calendar ID")
        calendar_id = str(item.get("calendar_id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not calendar_id:
            raise ValidationError("Each staff calendar needs a Google Calendar ID")
        if calendar_id in seen_calendar_ids:
            raise ValidationError("Google Calendar IDs must be unique within a company")
        seen_calendar_ids.add(calendar_id)
        try:
            working_days = sorted({int(day) for day in item.get("working_days", [0, 1, 2, 3, 4])})
        except (TypeError, ValueError) as exc:
            raise ValidationError("Staff working days must be weekday numbers from 0 to 6") from exc
        if not working_days or any(day < 0 or day > 6 for day in working_days):
            raise ValidationError("Staff working days must be weekday numbers from 0 to 6")
        start_time = str(item.get("start_time") or "09:00")
        end_time = str(item.get("end_time") or "17:00")
        try:
            parsed_start = time.fromisoformat(start_time)
            parsed_end = time.fromisoformat(end_time)
        except ValueError as exc:
            raise ValidationError("Staff calendar hours must use 24-hour HH:MM times") from exc
        if parsed_start >= parsed_end:
            raise ValidationError("Staff calendar end time must be later than its start time")
        calendar_options.append({
            "name": name or calendar_id,
            "calendar_id": calendar_id,
            "working_days": working_days,
            "start_time": parsed_start.strftime("%H:%M"),
            "end_time": parsed_end.strftime("%H:%M"),
        })
    if not calendar_options and google_calendar_id and google_calendar_id.strip():
        calendar_options = [{
            "name": "Team",
            "calendar_id": google_calendar_id.strip(),
            "working_days": [0, 1, 2, 3, 4],
            "start_time": "09:00",
            "end_time": "17:00",
        }]
    normalized_meeting_url = meeting_url.strip() if meeting_url else ""
    if normalized_meeting_url:
        parsed_meeting_url = urlparse(normalized_meeting_url)
        if parsed_meeting_url.scheme not in {"http", "https"} or not parsed_meeting_url.netloc:
            raise ValidationError("Meeting link must start with http:// or https://")
    primary_calendar_id = (
        calendar_options[0]["calendar_id"]
        if calendar_options
        else (google_calendar_id.strip() or None) if google_calendar_id else None
    )
    slug = slug.strip().lower()
    existing_slug = await fetch_one(
        "SELECT id FROM companies WHERE slug = :slug", slug=slug
    )
    if existing_slug and existing_slug["id"] != id:
        raise ValidationError("That company slug is already in use", slug=slug)
    assigned_rows = await fetch_all(
        """SELECT DISTINCT google_calendar_id FROM appointments
           WHERE status='confirmed' AND starts_at > now()
             AND google_calendar_id IS NOT NULL
             AND (company_id=:company_id
                  OR (:company_id='default' AND company_id IS NULL))""",
        company_id=id,
    )
    retained_calendar_ids = {item["calendar_id"] for item in calendar_options}
    removed_with_bookings = {
        str(row["google_calendar_id"])
        for row in assigned_rows
        if str(row["google_calendar_id"]) not in retained_calendar_ids
    }
    if removed_with_bookings:
        raise ValidationError(
            "Reschedule or cancel upcoming appointments before removing their staff calendar",
            calendar_ids=sorted(removed_with_bookings),
        )
    await execute(
        """INSERT INTO companies
           (id, name, slug, industry, phone_number, whatsapp_number,
            whatsapp_phone_number_id, google_calendar_id, google_calendars,
            appointment_location, meeting_url, timezone,
            languages, greeting, instructions, escalation_phone, escalation_email)
           VALUES (:id, :name, :slug, :industry, :phone_number, :whatsapp_number,
                   :whatsapp_phone_number_id, :google_calendar_id, CAST(:google_calendars AS jsonb),
                   :appointment_location, :meeting_url, :timezone,
                   CAST(:languages AS jsonb), :greeting, :instructions,
                   :escalation_phone, :escalation_email)
           ON CONFLICT (id) DO UPDATE SET
             name=EXCLUDED.name, slug=EXCLUDED.slug, industry=EXCLUDED.industry,
             phone_number=EXCLUDED.phone_number,
             whatsapp_number=EXCLUDED.whatsapp_number,
             whatsapp_phone_number_id=EXCLUDED.whatsapp_phone_number_id,
             google_calendar_id=EXCLUDED.google_calendar_id,
             google_calendars=EXCLUDED.google_calendars,
             appointment_location=EXCLUDED.appointment_location,
             meeting_url=EXCLUDED.meeting_url,
             timezone=EXCLUDED.timezone, languages=EXCLUDED.languages,
             greeting=EXCLUDED.greeting, instructions=EXCLUDED.instructions,
             escalation_phone=EXCLUDED.escalation_phone,
             escalation_email=EXCLUDED.escalation_email,
             active=true""",
        id=id,
        name=name.strip(),
        slug=slug,
        industry=industry,
        phone_number=(phone_number.strip() or None) if phone_number else None,
        whatsapp_number=(whatsapp_number.strip() or None) if whatsapp_number else None,
        whatsapp_phone_number_id=(whatsapp_phone_number_id.strip() or None)
        if whatsapp_phone_number_id
        else None,
        google_calendar_id=primary_calendar_id,
        google_calendars=json.dumps(calendar_options),
        appointment_location=(appointment_location.strip() or None)
        if appointment_location
        else None,
        meeting_url=normalized_meeting_url or None,
        timezone=timezone,
        languages=json.dumps(configured_languages),
        greeting=greeting,
        instructions=instructions,
        escalation_phone=(escalation_phone.strip() or None) if escalation_phone else None,
        escalation_email=(escalation_email.strip() or None) if escalation_email else None,
    )
    if calendar_options:
        await execute(
            """UPDATE appointments SET google_calendar_id=:calendar_id,
                      calendar_name=:calendar_name
               WHERE (company_id=:company_id
                      OR (:company_id='default' AND company_id IS NULL))
                 AND google_calendar_id IS NULL AND status='confirmed'""",
            calendar_id=calendar_options[0]["calendar_id"],
            calendar_name=calendar_options[0]["name"],
            company_id=id,
        )
    return await get_company(id)
