"""Appointment booking.
The interesting constraint is concurrency. Two callers can be on the line at
the same time, both offered the same 2pm slot, and both accept. A
read-then-write ("is 2pm free? yes -> insert") double-books under that race.
So the free/busy read is advisory only, and the booking itself relies on a
company-and-calendar-scoped database exclusion constraint over each
appointment's full time range. The second overlapping INSERT on that calendar
loses, and that loss is reported to the caller as "just gone" rather than
silently producing two bookings. Keep that shape — don't replace it with a
SELECT.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.db import execute_returning, fetch_all, fetch_one, session_factory
from app.errors import IntegrationError, UserFacingError, ValidationError
from app.observability.logging import get_logger
from app.services.appointment_links import create_management_token, management_url

log = get_logger(__name__)
SLOT_MINUTES = 30
BUSINESS_HOURS = range(9, 17)
LOOKAHEAD_DAYS = 5
@dataclass(frozen=True)
class Slot:
    starts_at: datetime
    calendar_id: str | None = None
    calendar_name: str | None = None
    @property
    def spoken(self) -> str:
        """A form that sounds natural read aloud, not an ISO timestamp."""
        value = self.starts_at.strftime("%A %-d %B at %-I:%M %p")
        return f"{value} with {self.calendar_name}" if self.calendar_name else value
@dataclass(frozen=True)
class Appointment:
    id: int
    starts_at: datetime
    duration_minutes: int
    calendar_id: str | None = None
    calendar_name: str | None = None
    management_token: str | None = None
def _calendar_options(
    google_calendars: list[dict[str, Any]] | None,
    google_calendar_id: str | None,
) -> list[dict[str, Any]]:
    options = [
        {
            "name": str(item.get("name") or item.get("calendar_id") or "Team"),
            "calendar_id": str(item.get("calendar_id") or "").strip(),
            "working_days": item.get("working_days", [0, 1, 2, 3, 4]),
            "start_time": str(item.get("start_time") or "09:00"),
            "end_time": str(item.get("end_time") or "17:00"),
        }
        for item in google_calendars or []
        if item.get("calendar_id")
    ]
    options = [item for item in options if item["calendar_id"]]
    if not options and google_calendar_id:
        options = [{
            "name": "Team",
            "calendar_id": google_calendar_id.strip(),
            "working_days": [0, 1, 2, 3, 4],
            "start_time": "09:00",
            "end_time": "17:00",
        }]
    return options
async def available_slots(
    *,
    limit: int = 4,
    company_id: str | None = None,
    on_or_after: datetime | None = None,
    timezone: str = "UTC",
    google_calendar_id: str | None = None,
    google_calendars: list[dict[str, Any]] | None = None,
    staff_calendar_id: str | None = None,
    check_calendar_provider: bool = True,
) -> list[Slot]:
    """Next few free slots in the company's timezone.
    Availability is advisory; the company-and-calendar-scoped exclusion
    constraint reserves the whole appointment interval under concurrent requests.
    """
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValidationError("Unknown timezone", timezone=timezone) from exc
    current = datetime.now(zone)
    local_start = on_or_after or current
    if local_start.tzinfo is None:
        local_start = local_start.replace(tzinfo=zone)
    else:
        local_start = local_start.astimezone(zone)
    cursor = local_start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    horizon = cursor + timedelta(days=LOOKAHEAD_DAYS)
    company_filter = (
        """AND (company_id = :company_id
                           OR (:company_id = 'default' AND company_id IS NULL))"""
        if company_id
        else ""
    )
    params: dict[str, Any] = {
        "start": cursor.astimezone(UTC),
        "end": horizon.astimezone(UTC),
    }
    if company_id:
        params["company_id"] = company_id
    taken_rows = await fetch_all(
        f"""SELECT starts_at,
                   starts_at + duration_minutes * interval '1 minute' AS ends_at,
                   google_calendar_id, calendar_name
            FROM appointments
            WHERE status = 'confirmed'
              AND starts_at < :end
              AND starts_at + duration_minutes * interval '1 minute' > :start
              {company_filter}""",
        **params,
    )
    calendar_options = _calendar_options(google_calendars, google_calendar_id)
    if staff_calendar_id:
        calendar_options = [
            item for item in calendar_options
            if item["calendar_id"] == staff_calendar_id
        ]
        if not calendar_options:
            return []
    busy_by_calendar: dict[str, list[tuple[datetime, datetime]]] = {}
    if calendar_options and check_calendar_provider:
        from app.services import google_calendar
        busy_by_calendar = await google_calendar.busy_intervals_by_calendar(
                calendar_ids=[item["calendar_id"] for item in calendar_options],
                starts_at=cursor,
                ends_at=horizon,
                timezone=timezone,
            )
    def utc(value: datetime) -> datetime:
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    local_rows: list[tuple[datetime, datetime, str | None]] = []
    for row in taken_rows:
        starts_at = row.get("starts_at")
        ends_at = row.get("ends_at")
        if not isinstance(starts_at, datetime) or not isinstance(ends_at, datetime):
            continue
        raw_calendar_id = row.get("google_calendar_id")
        local_rows.append(
            (
                utc(starts_at),
                utc(ends_at),
                str(raw_calendar_id) if raw_calendar_id is not None else None,
            )
        )
    calendar_load = {
        item["calendar_id"]: sum(
            1
            for _, _, row_calendar_id in local_rows
            if row_calendar_id in {None, item["calendar_id"]}
        )
        for item in calendar_options
    }
    slots: list[Slot] = []
    while cursor < horizon and len(slots) < limit:
        utc_cursor = cursor.astimezone(UTC)
        candidate_end = utc_cursor + timedelta(minutes=SLOT_MINUTES)
        is_future_slot = cursor > current
        if is_future_slot and calendar_options:
            available_calendars: list[tuple[int, int, dict[str, Any]]] = []
            for index, item in enumerate(calendar_options):
                calendar_id = item["calendar_id"]
                staff_hours = (
                    cursor.weekday() in item["working_days"]
                    and cursor.time() >= time.fromisoformat(item["start_time"])
                    and (cursor + timedelta(minutes=SLOT_MINUTES)).time()
                    <= time.fromisoformat(item["end_time"])
                )
                if not staff_hours:
                    continue
                locally_busy = any(
                    utc_cursor < ends_at
                    and candidate_end > starts_at
                    and row_calendar_id in {None, calendar_id}
                    for starts_at, ends_at, row_calendar_id in local_rows
                )
                remotely_busy = any(
                    utc_cursor < busy_end and candidate_end > busy_start
                    for busy_start, busy_end in busy_by_calendar.get(calendar_id, [])
                )
                if not locally_busy and not remotely_busy:
                    available_calendars.append((calendar_load[calendar_id], index, item))
            if available_calendars:
                _, _, chosen = min(
                    available_calendars,
                    key=lambda candidate: (candidate[0], candidate[1]),
                )
                slots.append(
                    Slot(
                        starts_at=cursor,
                        calendar_id=chosen["calendar_id"],
                        calendar_name=chosen["name"],
                    )
                )
                calendar_load[chosen["calendar_id"]] += 1
        elif (
            is_future_slot
            and cursor.weekday() < 5
            and cursor.hour in BUSINESS_HOURS
            and not any(
                utc_cursor < ends_at and candidate_end > starts_at
                for starts_at, ends_at, _ in local_rows
            )
        ):
            slots.append(Slot(starts_at=cursor))
        cursor += timedelta(minutes=SLOT_MINUTES)
    log.info("slots_offered", count=len(slots))
    return slots
async def book(
    *,
    starts_at: datetime,
    call_id: str | None = None,
    hubspot_contact_id: str | None = None,
    notes: str | None = None,
    company_id: str | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    customer_email: str | None = None,
    timezone: str | None = None,
    calendar_id: str | None = None,
    calendar_name: str | None = None,
    is_test: bool = False,
) -> Appointment:
    """Reserve a slot, or raise if someone else took it first."""
    if starts_at.tzinfo is None:
        raise ValidationError(
            "starts_at must be timezone-aware",
            caller_message="I didn't catch the time — could you say it again?",
        )
    if starts_at <= datetime.now(UTC):
        raise ValidationError(
            "cannot book in the past",
            caller_message="That time has already passed. Could you pick another?",
            starts_at=starts_at.isoformat(),
        )
    company = None
    selected_calendar_id = calendar_id
    selected_calendar_name = calendar_name
    if company_id:
        from app.services import companies
        company = await companies.get_company(company_id)
        options = _calendar_options(company.google_calendars, company.google_calendar_id)
        if selected_calendar_id:
            selected = next(
                (item for item in options if item["calendar_id"] == selected_calendar_id),
                None,
            )
            if selected is None:
                raise ValidationError(
                    "The selected staff calendar is not configured for this company"
                )
            selected_calendar_name = selected["name"]
        elif options:
            selected_calendar_id = options[0]["calendar_id"]
            selected_calendar_name = options[0]["name"]
        if not selected_calendar_id and company.google_calendar_id:
            selected_calendar_id = company.google_calendar_id
    ends_at = starts_at + timedelta(minutes=SLOT_MINUTES)
    if selected_calendar_id and not is_test:
        from app.services import google_calendar
        busy = await google_calendar.busy_intervals(
            calendar_id=selected_calendar_id,
            starts_at=starts_at,
            ends_at=ends_at,
            timezone=timezone or (company.timezone if company else "UTC"),
        )
        if any(
            starts_at.astimezone(UTC) < end and ends_at.astimezone(UTC) > start
            for start, end in busy
        ):
            raise UserFacingError(
                "Google Calendar slot is no longer available",
                caller_message="That time is no longer free. Let me offer another.",
            )
    try:
        async with session_factory() as session:
            result = await session.execute(
                text(
                    """
                    INSERT INTO appointments
                        (call_id, hubspot_contact_id, starts_at, duration_minutes, notes,
                         company_id, customer_name, customer_phone, customer_email, timezone,
                         google_calendar_id, calendar_name)
                    VALUES
                        (:call_id, :contact_id, :starts_at, :duration, :notes,
                         :company_id, :customer_name, :customer_phone, :customer_email, :timezone,
                         :calendar_id, :calendar_name)
                    RETURNING id, starts_at, duration_minutes
                    """
                ),
                {
                    "call_id": call_id,
                    "contact_id": hubspot_contact_id,
                    "starts_at": starts_at,
                    "duration": SLOT_MINUTES,
                    "notes": notes,
                    "company_id": company_id,
                    "customer_name": customer_name,
                    "customer_phone": customer_phone,
                    "customer_email": customer_email,
                    "timezone": timezone,
                    "calendar_id": selected_calendar_id,
                    "calendar_name": selected_calendar_name,
                },
            )
            row = result.mappings().one()
            await session.commit()
    except IntegrityError:
        log.info("slot_already_taken", starts_at=starts_at.isoformat())
        raise UserFacingError(
            f"slot {starts_at.isoformat()} already booked",
            caller_message=(
                "Sorry, that slot was just taken. Let me offer you another time."
            ),
            starts_at=starts_at.isoformat(),
        ) from None
    appointment = Appointment(
        id=row["id"],
        starts_at=row["starts_at"],
        duration_minutes=row["duration_minutes"],
        calendar_id=selected_calendar_id,
        calendar_name=selected_calendar_name,
        management_token=create_management_token(
            int(row["id"]), str(company_id or "default")
        ),
    )
    if selected_calendar_id and company and not is_test:
        from app.services import google_calendar
        event_id: str | None = None
        try:
            event = await google_calendar.create_event(
                calendar_id=selected_calendar_id,
                starts_at=appointment.starts_at,
                ends_at=appointment.starts_at + timedelta(minutes=appointment.duration_minutes),
                timezone=timezone or company.timezone,
                summary=f"Appointment with {company.name}",
                description="\n".join(
                    part for part in (
                        f"Customer: {customer_name}" if customer_name else "",
                        f"Notes: {notes}" if notes else "",
                        f"Meeting link: {company.meeting_url}" if company.meeting_url else "",
                    ) if part
                ),
                location=company.appointment_location,
            )
            event_id = str(event.get("id") or "") or None
            if not event_id:
                raise IntegrationError("Google Calendar returned no event ID")
            await execute_returning(
                """UPDATE appointments SET google_event_id=:event_id
                   WHERE id=:appointment_id AND company_id=:company_id RETURNING id""",
                event_id=event_id,
                appointment_id=appointment.id,
                company_id=company_id,
            )
        except Exception as exc:
            if event_id:
                try:
                    await google_calendar.delete_event(
                        calendar_id=selected_calendar_id, event_id=event_id
                    )
                except Exception as rollback_exc:
                    log.error(
                        "google_calendar_event_rollback_failed",
                        appointment_id=appointment.id,
                        error=str(rollback_exc),
                    )
            await execute_returning(
                """UPDATE appointments SET status='cancelled'
                   WHERE id=:appointment_id RETURNING id""",
                appointment_id=appointment.id,
            )
            if isinstance(exc, UserFacingError):
                raise
            raise IntegrationError(
                "Google Calendar could not create the appointment",
                caller_message=(
                    "I couldn't confirm that appointment in the company calendar. "
                    "Let me arrange a callback instead."
                ),
            ) from exc
    log.info(
        "appointment_booked",
        appointment_id=appointment.id,
        starts_at=appointment.starts_at.isoformat(),
        contact_id=hubspot_contact_id,
    )
    return appointment
async def cancel(*, appointment_id: int, company_id: str) -> bool:
    """Cancel a booking and remove its linked Google Calendar event."""
    from app.services import google_calendar
    row = await fetch_one(
        """SELECT id, google_calendar_id, google_event_id
           FROM appointments
           WHERE id=:appointment_id AND status='confirmed'
             AND (company_id=:company_id
                  OR (:company_id='default' AND company_id IS NULL))""",
        appointment_id=appointment_id,
        company_id=company_id,
    )
    if not row:
        return False
    if row["google_calendar_id"] and row["google_event_id"]:
        await google_calendar.delete_event(
            calendar_id=str(row["google_calendar_id"]),
            event_id=str(row["google_event_id"]),
        )
    updated = await execute_returning(
        """UPDATE appointments SET status='cancelled'
           WHERE id=:appointment_id AND status='confirmed'
             AND (company_id=:company_id
                  OR (:company_id='default' AND company_id IS NULL))
           RETURNING id""",
        appointment_id=appointment_id,
        company_id=company_id,
    )
    return bool(updated)
async def mark_no_show(*, appointment_id: int, company_id: str) -> bool:
    updated = await execute_returning(
        """UPDATE appointments SET status='no_show'
           WHERE id=:appointment_id AND status='confirmed' AND starts_at < now()
             AND (company_id=:company_id
                  OR (:company_id='default' AND company_id IS NULL))
           RETURNING id""",
        appointment_id=appointment_id,
        company_id=company_id,
    )
    return bool(updated)
async def get_appointment(
    *, appointment_id: int, company_id: str
) -> dict[str, Any] | None:
    return await fetch_one(
        """SELECT id, starts_at, duration_minutes, customer_name, customer_phone,
                  customer_email, timezone, notes, status, calendar_name
           FROM appointments
           WHERE id=:appointment_id AND status='confirmed'
             AND (company_id=:company_id
                  OR (:company_id='default' AND company_id IS NULL))""",
        appointment_id=appointment_id,
        company_id=company_id,
    )
async def upcoming_for_customer(
    *, customer_phone: str, company_id: str, limit: int = 10
) -> list[dict[str, Any]]:
    """Find this caller's future confirmed bookings within one company.
    Phone formatting varies between booking channels, so compare digits only.
    The caller's own verified caller ID is supplied by the voice agent; callers
    cannot search arbitrary phone numbers through this function.
    """
    phone_digits = "".join(char for char in customer_phone if char.isdigit())
    if not phone_digits:
        return []
    return await fetch_all(
        """SELECT id, starts_at, duration_minutes, customer_name, customer_phone,
                  customer_email, timezone, notes, status, calendar_name
           FROM appointments
           WHERE status='confirmed' AND starts_at >= now()
             AND regexp_replace(COALESCE(customer_phone, ''), '\\D', '', 'g')=:phone_digits
             AND (company_id=:company_id
                  OR (:company_id='default' AND company_id IS NULL))
           ORDER BY starts_at ASC
           LIMIT :limit""",
        phone_digits=phone_digits,
        company_id=company_id,
        limit=max(1, min(limit, 25)),
    )
async def reschedule(
    *,
    appointment_id: int,
    company_id: str,
    starts_at: datetime,
    calendar_id: str | None = None,
    calendar_name: str | None = None,
) -> Appointment | None:
    """Move a confirmed booking, compensating Google if the DB reservation loses."""
    if starts_at.tzinfo is None:
        raise ValidationError("starts_at must be timezone-aware")
    starts_at = starts_at.astimezone(UTC)
    if starts_at <= datetime.now(UTC):
        raise ValidationError("cannot reschedule into the past")
    row = await fetch_one(
        """SELECT id, starts_at, duration_minutes, notes, customer_name,
                  customer_phone, customer_email, timezone,
                  google_calendar_id, google_event_id, calendar_name
           FROM appointments
           WHERE id=:appointment_id AND status='confirmed'
             AND (company_id=:company_id
                  OR (:company_id='default' AND company_id IS NULL))""",
        appointment_id=appointment_id,
        company_id=company_id,
    )
    if not row:
        return None
    from app.services import companies
    company = await companies.get_company(company_id)
    zone_name = str(row["timezone"] or company.timezone)
    duration = int(row["duration_minutes"])
    ends_at = starts_at + timedelta(minutes=duration)
    old_starts_at = row["starts_at"].astimezone(UTC)
    old_ends_at = old_starts_at + timedelta(minutes=duration)
    options = _calendar_options(company.google_calendars, company.google_calendar_id)
    old_calendar_id = str(row["google_calendar_id"] or "") or None
    old_event_id = str(row["google_event_id"] or "") or None
    target_calendar_id = calendar_id or old_calendar_id
    target_calendar_name = calendar_name or str(row["calendar_name"] or "") or None
    if calendar_id:
        selected = next(
            (item for item in options if item["calendar_id"] == calendar_id),
            None,
        )
        if selected is None:
            raise ValidationError("The selected staff calendar is not configured for this company")
        target_calendar_name = selected["name"]
    elif not target_calendar_id and options:
        target_calendar_id = options[0]["calendar_id"]
        target_calendar_name = options[0]["name"]
    local_conflict = await fetch_one(
        """SELECT id FROM appointments
           WHERE id <> :appointment_id AND status='confirmed'
             AND (company_id=:company_id
                  OR (:company_id='default' AND company_id IS NULL))
             AND COALESCE(google_calendar_id, '__company__') =
                 COALESCE(:calendar_id, '__company__')
             AND starts_at < :ends_at
             AND starts_at + duration_minutes * interval '1 minute' > :starts_at
           LIMIT 1""",
        appointment_id=appointment_id,
        company_id=company_id,
        starts_at=starts_at,
        ends_at=ends_at,
        calendar_id=target_calendar_id,
    )
    if local_conflict:
        raise UserFacingError(
            "reschedule slot is already occupied",
            caller_message="That time is already booked. Please choose another slot.",
        )
    if target_calendar_id:
        from app.services import google_calendar
        busy = await google_calendar.busy_intervals(
            calendar_id=target_calendar_id,
            starts_at=starts_at,
            ends_at=ends_at,
            timezone=zone_name,
        )
        if busy:
            raise UserFacingError(
                "Google Calendar reschedule slot is occupied",
                caller_message="That time is busy in the company calendar. Please choose another.",
            )
    created_event_id: str | None = None
    if target_calendar_id and old_event_id and target_calendar_id == old_calendar_id:
        from app.services import google_calendar
        await google_calendar.update_event(
            calendar_id=target_calendar_id,
            event_id=old_event_id,
            starts_at=starts_at,
            ends_at=ends_at,
            timezone=zone_name,
        )
    elif target_calendar_id:
        from app.services import google_calendar
        event = await google_calendar.create_event(
            calendar_id=target_calendar_id,
            starts_at=starts_at,
            ends_at=ends_at,
            timezone=zone_name,
            summary=f"Appointment with {company.name}",
            description="\n".join(
                part for part in (
                    f"Customer: {row['customer_name']}" if row["customer_name"] else "",
                    f"Notes: {row['notes']}" if row["notes"] else "",
                    f"Meeting link: {company.meeting_url}" if company.meeting_url else "",
                ) if part
            ),
            location=company.appointment_location,
        )
        created_event_id = str(event.get("id") or "") or None
        if not created_event_id:
            raise IntegrationError("Google Calendar returned no event ID")
    try:
        updated = await execute_returning(
            """WITH moved AS (
                   UPDATE appointments
               SET starts_at=:starts_at, timezone=:timezone,
                   google_calendar_id=:calendar_id,
                   google_event_id=:event_id,
                   calendar_name=:calendar_name
               WHERE id=:appointment_id AND status='confirmed'
                 AND (company_id=:company_id
                      OR (:company_id='default' AND company_id IS NULL))
                   RETURNING id, starts_at, duration_minutes
               ), cleared_reminders AS (
                   DELETE FROM appointment_reminders
                   WHERE appointment_id IN (SELECT id FROM moved)
                   RETURNING appointment_id
               )
               SELECT moved.id, moved.starts_at, moved.duration_minutes
               FROM moved CROSS JOIN (SELECT count(*) FROM cleared_reminders) AS cleanup""",
            starts_at=starts_at,
            timezone=zone_name,
            calendar_id=target_calendar_id,
            event_id=(created_event_id or old_event_id)
            if target_calendar_id == old_calendar_id
            else created_event_id,
            calendar_name=target_calendar_name,
            appointment_id=appointment_id,
            company_id=company_id,
        )
        if not updated:
            raise UserFacingError("appointment is no longer active")
    except Exception as exc:
        if target_calendar_id:
            from app.services import google_calendar
            try:
                if created_event_id:
                    await google_calendar.delete_event(
                        calendar_id=target_calendar_id, event_id=created_event_id
                    )
                elif old_event_id and target_calendar_id == old_calendar_id:
                    await google_calendar.update_event(
                        calendar_id=target_calendar_id,
                        event_id=old_event_id,
                        starts_at=old_starts_at,
                        ends_at=old_ends_at,
                        timezone=zone_name,
                    )
            except Exception as rollback_exc:
                log.error(
                    "google_calendar_reschedule_rollback_failed",
                    appointment_id=appointment_id,
                    error=str(rollback_exc),
                )
        if isinstance(exc, UserFacingError):
            raise
        if isinstance(exc, IntegrityError):
            raise UserFacingError(
                "reschedule slot was just taken",
                caller_message="That time was just booked. Please choose another.",
            ) from None
        raise
    if old_calendar_id and old_event_id and old_calendar_id != target_calendar_id:
        from app.services import google_calendar
        try:
            await google_calendar.delete_event(
                calendar_id=old_calendar_id, event_id=old_event_id
            )
        except Exception as cleanup_exc:
            log.error(
                "google_calendar_old_event_cleanup_failed",
                appointment_id=appointment_id,
                error=str(cleanup_exc),
            )
    return Appointment(
        id=int(updated[0]["id"]),
        starts_at=updated[0]["starts_at"],
        duration_minutes=int(updated[0]["duration_minutes"]),
        calendar_id=target_calendar_id,
        calendar_name=target_calendar_name,
    )
async def send_due_reminders(*, now: datetime | None = None) -> int:
    """Queue and dispatch the 24-hour and 1-hour appointment reminders."""
    from app.services import channels, companies
    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        raise ValidationError("Reminder clock must be timezone-aware")
    reference = reference.astimezone(UTC)
    sent_count = 0
    for reminder_hours in (24, 1):
        center = reference + timedelta(hours=reminder_hours)
        rows = await fetch_all(
            """SELECT id, company_id, starts_at, customer_name, customer_phone,
                      customer_email, timezone, calendar_name
               FROM appointments
               WHERE status='confirmed'
                 AND starts_at BETWEEN :window_start AND :window_end
                 AND NOT EXISTS (
                     SELECT 1 FROM agent_test_workspaces test_workspace
                     WHERE test_workspace.sandbox_company_id=appointments.company_id
                 )""",
            window_start=center - timedelta(minutes=2),
            window_end=center + timedelta(minutes=2),
        )
        for appointment in rows:
            claimed = await execute_returning(
                """INSERT INTO appointment_reminders (appointment_id, reminder_hours)
                   VALUES (:appointment_id, :reminder_hours)
                   ON CONFLICT (appointment_id, reminder_hours) DO NOTHING
                   RETURNING id""",
                appointment_id=appointment["id"],
                reminder_hours=reminder_hours,
            )
            if not claimed:
                continue
            company_id = str(appointment["company_id"] or "default")
            company = await companies.get_company(company_id)
            timezone = appointment["timezone"] or company.timezone
            local_time = appointment["starts_at"].astimezone(ZoneInfo(timezone))
            staff = (
                f" with {appointment['calendar_name']}"
                if appointment.get("calendar_name")
                else ""
            )
            appointment_details = "\n".join(
                line for line in (
                    f"Location: {company.appointment_location}"
                    if company.appointment_location
                    else "",
                    f"Meeting link: {company.meeting_url}" if company.meeting_url else "",
                ) if line
            )
            details_block = f"\n{appointment_details}" if appointment_details else ""
            body = (
                f"Reminder: your appointment with {company.name}{staff} is in "
                f"{reminder_hours} hour{'s' if reminder_hours != 1 else ''}, "
                f"on {local_time.strftime('%A, %d %B at %-I:%M %p %Z')}.{details_block}"
            )
            manage_link = management_url(int(appointment["id"]), company_id)
            if manage_link:
                body += f"\nCancel or reschedule: {manage_link}"
            notification_ids: list[int] = []
            if appointment["customer_email"]:
                notification_ids.append(await channels.queue_notification(
                    channel="email",
                    recipient=appointment["customer_email"],
                    subject=f"Appointment reminder — {company.name}",
                    body=body,
                    company_id=company_id,
                    appointment_id=int(appointment["id"]),
                ))
            if appointment["customer_phone"]:
                notification_ids.append(await channels.queue_notification(
                    channel="sms",
                    recipient=appointment["customer_phone"],
                    body=body,
                    company_id=company_id,
                    appointment_id=int(appointment["id"]),
                ))
                if company.whatsapp_phone_number_id or (
                    company.id == "default" and settings.whatsapp_phone_number_id
                ):
                    notification_ids.append(await channels.queue_notification(
                        channel="whatsapp",
                        recipient=appointment["customer_phone"],
                        body=body,
                        company_id=company_id,
                        appointment_id=int(appointment["id"]),
                    ))
            for notification_id in notification_ids:
                await channels.dispatch_notification(notification_id)
            sent_count += len(notification_ids)
    return sent_count
