from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

import app.agent.agent  # noqa: F401
from app.agent.intake import AppointmentSlot
from app.agent.tools.receptionist import (
    book_appointment_slot,
    list_appointment_slots,
    request_appointment,
)
from app.core.booking import BookingRules
from app.scheduling.google_calendar import GoogleWorkCalendar
from app.scheduling.slots import candidate_slots
from tests.test_call_state import ctx
from tests.test_google_calendar import FakeResponse
from tests.test_receptionist import make_deps
from tests.test_scheduling import make_request

START = datetime(2030, 1, 2, 13, tzinfo=UTC)  # 8AM New York
END = START + timedelta(hours=3)
NOW = START - timedelta(days=1)


class CalendarSession:
    def __init__(self, items=None):
        self.items = items or []
        self.events = {}
        self.posts = []

    def get(self, url, *, params=None, timeout=None):
        if params is not None:
            return FakeResponse({"items": self.items + list(self.events.values())})
        identity = url.rsplit("/", 1)[-1]
        return (
            FakeResponse(self.events[identity])
            if identity in self.events
            else FakeResponse({}, 404)
        )

    def post(self, url, *, json, timeout):
        self.posts.append(json)
        self.events[json["id"]] = json
        return FakeResponse(json)


def calendar(session):
    return GoogleWorkCalendar(
        "shop", None, "America/New_York", session=session, booking_rules=BookingRules(enabled=True)
    )


def test_rules_offsets_lead_time_and_dst():
    rules = BookingRules()
    assert len(candidate_slots(START, END, "America/New_York", rules, now=NOW)) == 3
    assert (
        len(candidate_slots(START, END, "America/New_York", rules, now=START - timedelta(hours=1)))
        == 2
    )
    with pytest.raises(ValueError):
        candidate_slots(START.replace(tzinfo=None), END, "America/New_York", rules)
    with pytest.raises(ValueError):
        candidate_slots(START, START + timedelta(days=8), "UTC", rules)
    # Spring forward and fall back local 1-3AM have invalid/ambiguous endpoints.
    for day in [(2030, 3, 10), (2030, 11, 3)]:
        begin = datetime(*day, tzinfo=UTC)
        slots = candidate_slots(
            begin,
            begin + timedelta(days=1),
            "America/New_York",
            BookingRules(start_hour=1, end_hour=3),
            now=NOW,
        )
        assert all(s.start.hour != (2 if day[1] == 3 else 1) for s in slots)


async def test_all_day_and_opaque_conflicts():
    session = CalendarSession([{"start": {"date": "2030-01-02"}, "end": {"date": "2030-01-03"}}])
    assert await calendar(session).available_slots(START, END, now=NOW) == []
    session.items = [
        {
            "start": {"dateTime": START.isoformat()},
            "end": {"dateTime": (START + timedelta(hours=1)).isoformat()},
        }
    ]
    assert len(await calendar(session).available_slots(START, END, now=NOW)) == 2
    session.items[0]["transparency"] = "transparent"
    assert len(await calendar(session).available_slots(START, END, now=NOW)) == 3


async def test_reservation_is_idempotent_and_rechecks_conflict():
    session = CalendarSession()
    service = calendar(session)
    slot = AppointmentSlot(start=START, end=START + timedelta(hours=1))
    ref = await service.book_slot(make_request(), slot)
    assert ref
    assert await service.book_slot(make_request(), slot) == ref
    assert len(session.posts) == 1
    assert await service.book_slot(make_request(call_id="other"), slot) is None


async def test_changed_availability_and_failure_are_truthful():
    deps = make_deps()
    for name in ("caller_name", "callback_phone", "service_address", "issue_summary"):
        setattr(deps.intake, name, "given")
    deps.calendar.submit_request = AsyncMock(side_effect=OSError)
    result = await request_appointment(ctx(deps), "tomorrow")
    assert result.startswith("Not confirmed")
    assert deps.intake.appointment.status == "unknown"
    assert "unknown" in await request_appointment(ctx(deps), "different day")
    deps.intake.appointment = None
    deps.calendar.submit_request = AsyncMock(return_value=None)
    assert "Not submitted" in await request_appointment(ctx(deps), "tomorrow")
    assert deps.intake.appointment.status == "not_submitted"
    assert "disabled" in await list_appointment_slots(ctx(deps), START, END)


async def test_only_previously_offered_slot_can_be_reserved():
    deps = make_deps()
    for name in ("caller_name", "callback_phone", "service_address", "issue_summary"):
        setattr(deps.intake, name, "given")
    deps.calendar = calendar(CalendarSession())
    assert "first check" in await book_appointment_slot(ctx(deps), START, END)
    one_hour = START + timedelta(hours=1)
    await list_appointment_slots(ctx(deps), START, one_hour)
    deps.calendar.book_slot = AsyncMock(side_effect=TimeoutError)
    assert "not confirmed" in await book_appointment_slot(ctx(deps), START, one_hour)
    assert deps.intake.appointment.status == "unknown"
    deps.calendar.book_slot = AsyncMock(return_value="verified-id")
    assert "confirmed" in await book_appointment_slot(ctx(deps), START, one_hour)
    assert deps.intake.appointment.status == "confirmed"


async def test_unknown_reservation_blocks_a_different_slot():
    deps = make_deps()
    for name in ("caller_name", "callback_phone", "service_address", "issue_summary"):
        setattr(deps.intake, name, "given")
    deps.calendar = calendar(CalendarSession())
    await list_appointment_slots(ctx(deps), START, END)
    offered = list(deps.intake.offered_slots)
    deps.calendar.book_slot = AsyncMock(side_effect=TimeoutError)
    await book_appointment_slot(ctx(deps), offered[0].start, offered[0].end)
    result = await book_appointment_slot(ctx(deps), offered[1].start, offered[1].end)
    assert "earlier outcome unknown" in result
    assert deps.calendar.book_slot.await_count == 1


async def test_no_calendar_effect_when_booking_intent_cannot_be_saved(monkeypatch):
    from pydantic import SecretStr

    from app.agent.state import PostgresCallStateStore

    deps = make_deps()
    for name in ("caller_name", "callback_phone", "service_address", "issue_summary"):
        setattr(deps.intake, name, "given")
    deps.settings.call_state_database_url = SecretStr("postgresql://fake")
    deps.calendar.submit_request = AsyncMock(return_value="must-not-send")
    monkeypatch.setattr(PostgresCallStateStore, "save", AsyncMock(side_effect=OSError))
    assert "safe booking state unavailable" in await request_appointment(ctx(deps), "tomorrow")
    deps.calendar.submit_request.assert_not_awaited()


async def test_a_full_first_day_does_not_hide_the_rest_of_the_week():
    """The list used to be cut to its first twelve, so a free Monday filled it
    and a caller asking about Thursday heard nothing."""
    begin = datetime(2030, 1, 7, 13, tzinfo=UTC)  # Monday 8AM New York
    end = begin + timedelta(days=7)
    rules = BookingRules(enabled=True, start_hour=8, end_hour=18, visit_minutes=60)
    service = GoogleWorkCalendar(
        "shop", None, "America/New_York", session=CalendarSession([]), booking_rules=rules
    )
    slots = await service.available_slots(begin, end, now=begin - timedelta(days=1))
    days = {slot.start.date() for slot in slots}
    assert len(days) == 7, sorted(str(day) for day in days)
    assert len(slots) > 12
    # Every day keeps a share, not just the first one.
    per_day = {}
    for slot in slots:
        per_day[slot.start.date()] = per_day.get(slot.start.date(), 0) + 1
    assert min(per_day.values()) >= 1
