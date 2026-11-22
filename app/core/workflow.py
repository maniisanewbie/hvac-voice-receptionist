"""Shop-specific intake and admission rules. No calendar behavior lives here."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
QuestionKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]


class IntakeQuestion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    key: QuestionKey
    question: ShortText
    required: bool = True
    choices: tuple[ShortText, ...] = Field(default=(), max_length=20)

    @model_validator(mode="after")
    def unique_choices(self):
        if len(set(self.choices)) != len(self.choices):
            raise ValueError("Question choices must be unique")
        return self


class HoursWindow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    start: time
    end: time

    @model_validator(mode="after")
    def local_times(self):
        if self.start.tzinfo or self.end.tzinfo or self.start == self.end:
            raise ValueError("Use distinct local start/end times without UTC offsets")
        return self


class CoveragePolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    mode: Literal["always", "after_hours", "disabled"] = "always"
    # Monday=0. End earlier than start means an overnight business shift.
    business_hours: dict[int, tuple[HoursWindow, ...]] = Field(default_factory=dict)
    closed_dates: tuple[date, ...] = ()
    rejection_code: Literal[480, 486] = 480

    @model_validator(mode="after")
    def explicit_schedule(self):
        if any(day not in range(7) for day in self.business_hours):
            raise ValueError("Business weekdays must be integers 0 through 6")
        if self.mode == "after_hours" and not any(self.business_hours.values()):
            raise ValueError("After-hours mode requires explicit business hours")
        if sum(map(len, self.business_hours.values())) > 28:
            raise ValueError("Too many business-hours windows")
        return self

    def covers(self, timezone: str, *, now: datetime | None = None) -> bool:
        if self.mode != "after_hours":
            return self.mode == "always"
        now = now or datetime.now(UTC)
        if now.tzinfo is None:
            raise ValueError("Coverage evaluation needs an aware datetime")
        local = now.astimezone(ZoneInfo(timezone))
        today = local.date()
        if today in self.closed_dates:
            return True
        clock = local.time().replace(tzinfo=None)
        for window in self.business_hours.get(local.weekday(), ()):
            if window.start < window.end:
                if window.start <= clock < window.end:
                    return False
            elif clock >= window.start:
                return False
        previous = today - timedelta(days=1)
        if previous not in self.closed_dates:
            for window in self.business_hours.get(previous.weekday(), ()):
                if window.start > window.end and clock < window.end:
                    return False
        return True
