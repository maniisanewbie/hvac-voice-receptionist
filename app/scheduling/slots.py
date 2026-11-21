"""Conservative slot rules. Defaults are pilot placeholders, booking stays OFF."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.agent.intake import AppointmentSlot
from app.core.booking import BookingRules


def candidate_slots(
    start: datetime,
    end: datetime,
    timezone: str,
    rules: BookingRules,
    *,
    now: datetime | None = None,
) -> list[AppointmentSlot]:
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Explicit timezone offsets required")
    if not start < end or end - start > timedelta(days=7):
        raise ValueError("Range must be positive and at most seven days")
    zone = ZoneInfo(timezone)
    earliest = (now or datetime.now(UTC)) + timedelta(minutes=rules.notice_minutes)
    day = start.astimezone(zone).date()
    slots = []
    while day <= end.astimezone(zone).date():
        cursor = datetime.combine(day, time(rules.start_hour), zone)
        close = datetime.combine(
            day + timedelta(days=rules.end_hour // 24), time(rules.end_hour % 24), zone
        )
        while cursor + timedelta(minutes=rules.visit_minutes) <= close:
            finish = cursor + timedelta(minutes=rules.visit_minutes)
            # Reject nonexistent/ambiguous wall-clock hours at DST boundaries.
            valid = all(
                dt.astimezone(UTC).astimezone(zone).replace(fold=0) == dt
                and dt.replace(fold=0).utcoffset() == dt.replace(fold=1).utcoffset()
                for dt in (cursor, finish)
            )
            if valid and cursor >= start and finish <= end and cursor >= earliest:
                slots.append(AppointmentSlot(start=cursor, end=finish))
            cursor = finish
        day += timedelta(days=1)
    return slots
