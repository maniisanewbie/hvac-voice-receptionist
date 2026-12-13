"""Google Calendar work-calendar adapter.

A `GoogleWorkCalendar` turns each pending appointment request into an event on
the contractor's own Google Calendar. Booking stays a *request*: events are
created as **tentative**, titled ``PENDING:``, and carry the full intake so
staff confirm the exact time with the caller. The receptionist never promises
a slot, and a failed insert raises so the request stays in the intake and the
end-of-call report.

Auth is a Google **service account** (free): the contractor shares their
calendar with the service-account email with "Make changes to events". No
OAuth consent screen and no per-shop sign-in flow. The Calendar API itself is
free at this volume.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from app.agent.intake import AppointmentSlot
from app.core.booking import BookingRules
from app.scheduling.calendar import PendingAppointmentRequest
from app.scheduling.slots import candidate_slots

if TYPE_CHECKING:
    from google.oauth2.service_account import Credentials

logger = logging.getLogger(__name__)

CALENDAR_EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"
MAX_SLOTS = 60
REQUEST_TIMEOUT_SECONDS = 10.0

# Spoken day parts mapped to business-hours blocks in the shop's timezone.
_DAY_PARTS: dict[str, tuple[time, time]] = {
    "morning": (time(8, 0), time(12, 0)),
    "afternoon": (time(12, 0), time(17, 0)),
    "evening": (time(17, 0), time(20, 0)),
}
_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

_SUMMARY_LIMIT = 120
_BOOKING_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


@dataclass(frozen=True)
class ResolvedWindow:
    """A caller's free-text preferred window pinned to the shop's local clock.

    `start_time`/`end_time` are None when only a day was said (all-day event).
    `unscheduled` marks windows that named no day at all: the event lands as an
    all-day entry today so staff see it immediately and set the real time.
    """

    day: date
    start_time: time | None
    end_time: time | None
    unscheduled: bool


def resolve_preferred_window(
    window: str, timezone: str, *, now: datetime | None = None
) -> ResolvedWindow:
    """Map 'tomorrow morning', 'friday afternoon', ... onto shop-local dates.

    Deliberately small and deterministic: it recognizes today/tomorrow/tonight,
    weekday names (nearest future occurrence, today included) and the day parts
    in `_DAY_PARTS`. Anything else becomes an unscheduled all-day entry today —
    the free text always stays in the event description, so nothing is lost.
    """
    local_now = (now or datetime.now(UTC)).astimezone(ZoneInfo(timezone))
    text = window.lower()
    words = set(re.findall(r"[a-z]+", text))

    day: date | None = None
    if "today" in words:
        day = local_now.date()
    elif "tomorrow" in words:
        day = local_now.date() + timedelta(days=1)
    else:
        for name, weekday in _WEEKDAYS.items():
            if name in words:
                delta = (weekday - local_now.weekday()) % 7
                if "next" in words and delta == 0:
                    delta = 7
                day = local_now.date() + timedelta(days=delta)
                break

    start: time | None = None
    end: time | None = None
    for part, (part_start, part_end) in _DAY_PARTS.items():
        if part in words:
            start, end = part_start, part_end
            break
    if "tonight" in words:
        day = day or local_now.date()
        start, end = _DAY_PARTS["evening"]

    if day is None:
        return ResolvedWindow(local_now.date(), None, None, unscheduled=True)
    return ResolvedWindow(day, start, end, unscheduled=False)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_event_body(
    request: PendingAppointmentRequest, timezone: str, *, now: datetime | None = None
) -> dict[str, Any]:
    """The Google Calendar event for one pending appointment request.

    Tentative, titled ``PENDING:`` (``UNSCHEDULED`` when no day was named),
    with the machine-readable linkage in private extended properties.
    """
    resolved = resolve_preferred_window(request.preferred_window, timezone, now=now)

    caller = request.caller_name or "Caller"
    issue = request.issue_summary or "service request"
    prefix = "PENDING (UNSCHEDULED TIME): " if resolved.unscheduled else "PENDING: "
    summary = _truncate(f"{prefix}{caller} — {issue}", _SUMMARY_LIMIT)

    description_lines = [
        "Status: PENDING staff confirmation — this is a request, not a booked slot.",
        "Confirm with the customer, then set the final time on this event.",
        "",
        f"Caller: {request.caller_name or 'not given'}",
        f"Callback: {request.callback_phone or 'not given'}",
        f"Service address: {request.service_address or 'not given'}",
        f"System: {request.system_type or 'not given'}",
        f"Issue: {request.issue_summary or 'not given'}",
        f"Urgency: {request.urgency or 'not classified'}",
        f"Preferred window: {request.preferred_window}",
        f"Business: {request.business_name}",
        f"Call ID: {request.call_id}",
        f"Request ID: {request.request_id}",
    ]

    body: dict[str, Any] = {
        "summary": summary,
        "description": "\n".join(description_lines),
        "status": "tentative",
        "extendedProperties": {
            "private": {
                "type": "pending_appointment",
                "appointmentStatus": "pending_confirmation",
                "requestId": request.request_id,
                "callId": request.call_id,
                "tenantId": request.tenant_id or "",
            }
        },
    }
    if resolved.start_time is not None and resolved.end_time is not None:
        start_dt = datetime.combine(resolved.day, resolved.start_time)
        end_dt = datetime.combine(resolved.day, resolved.end_time)
        body["start"] = {"dateTime": start_dt.isoformat(), "timeZone": timezone}
        body["end"] = {"dateTime": end_dt.isoformat(), "timeZone": timezone}
    else:
        body["start"] = {"date": resolved.day.isoformat()}
        body["end"] = {"date": (resolved.day + timedelta(days=1)).isoformat()}
    return body


class GoogleWorkCalendar:
    """Submits pending appointment requests as events on a Google Calendar."""

    def __init__(
        self,
        calendar_id: str,
        credentials: Credentials,
        timezone: str,
        *,
        session: Any | None = None,
        booking_rules: BookingRules | None = None,
        test_mode: bool = False,
    ) -> None:
        if session is None:
            from google.auth.transport.requests import AuthorizedSession

            session = AuthorizedSession(credentials)
        self._rules = booking_rules or BookingRules()
        self.booking_enabled = self._rules.enabled and not test_mode
        self._calendar_id = quote(calendar_id, safe="")
        self._timezone = timezone
        self._session = session
        self._test_mode = test_mode

    async def submit_request(self, request: PendingAppointmentRequest) -> str | None:
        """Create the tentative pending event; returns its Google event id."""
        body = build_event_body(request, self._timezone)
        if self._test_mode:
            body["summary"] = _truncate("[TEST] " + body["summary"], _SUMMARY_LIMIT)
            body["description"] = (
                "TEST EVENT. No real service is scheduled.\n\n" + body["description"]
            )
            body["transparency"] = "transparent"
            body["extendedProperties"]["private"]["testEvent"] = "true"

        def _post() -> dict[str, Any]:
            response = self._session.post(
                EVENTS_URL.format(calendar_id=self._calendar_id),
                json=body,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            return response.json()

        event = await asyncio.to_thread(_post)
        event_id = event.get("id")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("Google Calendar response did not include an event id")
        logger.info("Created pending Google Calendar event %s on %s", event_id, self._calendar_id)
        return event_id

    async def available_slots(
        self, start: datetime, end: datetime, *, now: datetime | None = None
    ) -> list[AppointmentSlot]:
        if not self.booking_enabled:
            raise ValueError("Booking rules are not enabled")
        candidates = candidate_slots(start, end, self._timezone, self._rules, now=now)

        def _read():
            # events.list uses the existing calendar.events scope. Never ignore
            # pagination, all-day blockers or malformed opaque events.
            busy = []
            token = None
            for _ in range(20):
                params = {
                    "timeMin": start.isoformat(),
                    "timeMax": end.isoformat(),
                    "singleEvents": True,
                    "maxResults": 2500,
                }
                if token:
                    params["pageToken"] = token
                response = self._session.get(
                    EVENTS_URL.format(calendar_id=self._calendar_id),
                    params=params,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                data = response.json()
                for event in data.get("items", []):
                    if (
                        event.get("status") == "cancelled"
                        or event.get("transparency") == "transparent"
                    ):
                        continue

                    def parse(value):
                        if "dateTime" in value:
                            dt = datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
                            if dt.utcoffset() is None:
                                dt = dt.replace(
                                    tzinfo=ZoneInfo(value.get("timeZone", self._timezone))
                                )
                            return dt
                        return datetime.combine(
                            date.fromisoformat(value["date"]), time(), ZoneInfo(self._timezone)
                        )

                    busy.append((parse(event["start"]), parse(event["end"])))
                token = data.get("nextPageToken")
                if not token:
                    return busy
            raise ValueError("Calendar result exceeds pagination bound")

        busy = await asyncio.to_thread(_read)
        free = [
            slot
            for slot in candidates
            if not any(slot.start < finish and slot.end > begin for begin, finish in busy)
        ]
        # Every day in the window keeps a share. A flat first-twelve cut filled
        # the list from a busy-then-empty first day and never offered day two,
        # so a caller asking about Friday heard nothing when Monday was free.
        per_day = max(1, MAX_SLOTS // max(1, len({slot.start.date() for slot in free})))
        kept: list[AppointmentSlot] = []
        used: dict[Any, int] = {}
        for slot in free:
            day = slot.start.date()
            if used.get(day, 0) >= per_day:
                continue
            used[day] = used.get(day, 0) + 1
            kept.append(slot)
            if len(kept) >= MAX_SLOTS:
                break
        return kept

    async def book_slot(
        self, request: PendingAppointmentRequest, slot: AppointmentSlot
    ) -> str | None:
        if not self.booking_enabled:
            raise ValueError("Slot booking disabled")
        # Stable event IDs recover an insert whose response was lost. Google
        # accepts hexadecimal event IDs. Do not create a different reservation.
        raw = f"{self._calendar_id}:{request.tenant_id}:{request.call_id}:{slot.start.isoformat()}"
        event_id = hashlib.sha256(raw.encode()).hexdigest()
        event_url = EVENTS_URL.format(calendar_id=self._calendar_id) + "/" + event_id

        def _existing():
            response = self._session.get(event_url, timeout=REQUEST_TIMEOUT_SECONDS)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            event = response.json()
            if (
                event.get("status") != "confirmed"
                or event.get("extendedProperties", {}).get("private", {}).get("callId")
                != request.call_id
            ):
                raise ValueError("Existing reservation does not match")
            return event_id

        # Shared across adapter instances in this process. External calendar
        # editors still race free/busy+insert; this is not a distributed lock.
        key = (id(asyncio.get_running_loop()), self._calendar_id)
        lock = _BOOKING_LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            if reference := await asyncio.to_thread(_existing):
                return reference
            if slot not in await self.available_slots(slot.start, slot.end):
                return None
            body = build_event_body(request, self._timezone)
            body.update(
                {
                    "id": event_id,
                    "status": "confirmed",
                    "summary": _truncate(f"Service: {request.caller_name}", _SUMMARY_LIMIT),
                    "description": "Calendar reservation. " + request.model_dump_json(),
                    "start": {"dateTime": slot.start.isoformat(), "timeZone": self._timezone},
                    "end": {"dateTime": slot.end.isoformat(), "timeZone": self._timezone},
                }
            )
            body["extendedProperties"]["private"]["appointmentStatus"] = "confirmed"

            def _insert():
                response = self._session.post(
                    EVENTS_URL.format(calendar_id=self._calendar_id),
                    json=body,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                if response.json().get("id") != event_id:
                    raise ValueError("Unexpected reservation ID")
                return event_id

            return await asyncio.to_thread(_insert)


def google_work_calendar(
    *,
    calendar_id: str,
    timezone: str,
    service_account_json: str | None = None,
    service_account_file: Path | None = None,
    booking_rules: BookingRules | None = None,
    test_mode: bool = False,
) -> GoogleWorkCalendar:
    """Build a calendar from one service-account credential source.

    Exactly one of `service_account_json` (the key file's contents) or
    `service_account_file` (a path to it) is required; anything else raises
    `ValueError` so a half-configured deployment fails at startup, not mid-call.
    """
    from google.oauth2 import service_account

    if (service_account_json is None) == (service_account_file is None):
        raise ValueError("Google Calendar needs exactly one of a service-account JSON blob or file")
    if service_account_file is not None:
        try:
            service_account_json = service_account_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(
                f"Google service-account file is not readable: {service_account_file}"
            ) from exc
    assert service_account_json is not None
    try:
        info = json.loads(service_account_json)
    except json.JSONDecodeError as exc:
        raise ValueError("Google service-account credential is not valid JSON") from exc
    try:
        credentials = service_account.Credentials.from_service_account_info(
            info, scopes=[CALENDAR_EVENTS_SCOPE]
        )
    except (ValueError, KeyError) as exc:
        raise ValueError(f"Google service-account credential is incomplete: {exc}") from exc
    return GoogleWorkCalendar(
        calendar_id, credentials, timezone, booking_rules=booking_rules, test_mode=test_mode
    )
