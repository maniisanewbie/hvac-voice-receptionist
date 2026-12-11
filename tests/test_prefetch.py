"""Availability prefetch: warm cache at call start, serve fresh ranges from it."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.agent.agent import create_agent
from app.agent.dependencies import AgentDependencies
from app.agent.intake import AppointmentSlot
from app.agent.tools.receptionist import (
    PREFETCH_MAX_AGE_SECONDS,
    list_appointment_slots,
    prefetch_availability,
)
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.scheduling.calendar import NoWorkCalendar


class FakeCalendar:
    booking_enabled = True

    def __init__(self, slots: list[AppointmentSlot]) -> None:
        self.slots = slots
        self.calls: list[tuple[datetime, datetime]] = []

    async def available_slots(self, start: datetime, end: datetime) -> list[AppointmentSlot]:
        self.calls.append((start, end))
        return self.slots


class FailingCalendar:
    booking_enabled = True

    async def available_slots(self, start: datetime, end: datetime) -> list[AppointmentSlot]:
        raise RuntimeError("calendar down")


def make_deps(calendar) -> AgentDependencies:
    settings = Settings(
        realtime_voice_api_key="test",
        business_name="Polar Bear Heating",
        business_assistant_name="Riley",
    )
    return AgentDependencies(
        settings=settings,
        agent=create_agent(settings),
        business=BusinessProfile.from_settings(settings),
        calendar=calendar,
    )


def future_slot(days: int = 1, hour: int = 9) -> AppointmentSlot:
    start = (datetime.now(UTC) + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )
    return AppointmentSlot(start=start, end=start + timedelta(hours=1))


async def test_prefetch_fills_cache() -> None:
    slot = future_slot()
    deps = make_deps(FakeCalendar([slot]))

    await prefetch_availability(deps)

    cache = deps.conversation.availability_cache
    assert cache is not None and cache.slots == [slot]
    assert len(deps.calendar.calls) == 1


async def test_prefetch_skips_when_booking_disabled() -> None:
    deps = make_deps(NoWorkCalendar())

    await prefetch_availability(deps)

    assert deps.conversation.availability_cache is None


async def test_prefetch_swallows_calendar_errors() -> None:
    deps = make_deps(FailingCalendar())

    await prefetch_availability(deps)

    assert deps.conversation.availability_cache is None


async def test_list_slots_serves_fresh_cache_without_refetch() -> None:
    slot = future_slot()
    deps = make_deps(FakeCalendar([slot]))
    await prefetch_availability(deps)
    ctx = SimpleNamespace(deps=deps)

    result = await list_appointment_slots(
        ctx, slot.start - timedelta(hours=2), slot.end + timedelta(hours=2)
    )

    assert "Available, not reserved" in result
    assert slot.start.isoformat() in result
    assert len(deps.calendar.calls) == 1


async def test_list_slots_cache_range_miss_fetches_live() -> None:
    slot = future_slot()
    deps = make_deps(FakeCalendar([slot]))
    await prefetch_availability(deps)
    ctx = SimpleNamespace(deps=deps)

    await list_appointment_slots(
        ctx, datetime.now(UTC) + timedelta(days=8), datetime.now(UTC) + timedelta(days=9)
    )

    assert len(deps.calendar.calls) == 2


async def test_list_slots_stale_cache_fetches_live() -> None:
    slot = future_slot()
    deps = make_deps(FakeCalendar([slot]))
    await prefetch_availability(deps)
    cache = deps.conversation.availability_cache
    cache.fetched_monotonic -= PREFETCH_MAX_AGE_SECONDS + 1
    ctx = SimpleNamespace(deps=deps)

    await list_appointment_slots(
        ctx, slot.start - timedelta(hours=2), slot.end + timedelta(hours=2)
    )

    assert len(deps.calendar.calls) == 2
