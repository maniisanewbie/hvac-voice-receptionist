from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from app.core.config import (
    DEFAULT_ASSISTANT_NAME,
    DEFAULT_BUSINESS_HOURS,
    DEFAULT_TIMEZONE,
    IanaTimezone,
    Settings,
)


class BusinessProfile(BaseModel):
    """The HVAC company the receptionist answers calls for.

    Shared by the voice layer (persona, greeting) and the reasoning agent
    (hours, service area, local time). Contains no business logic.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    assistant_name: str = DEFAULT_ASSISTANT_NAME
    service_area: str = ""
    hours: str = DEFAULT_BUSINESS_HOURS
    timezone: IanaTimezone = DEFAULT_TIMEZONE

    @classmethod
    def from_settings(cls, settings: Settings) -> BusinessProfile:
        return cls(
            name=settings.business_name,
            assistant_name=settings.business_assistant_name,
            service_area=settings.business_service_area,
            hours=settings.business_hours,
            timezone=settings.business_timezone,
        )

    def local_now(self) -> datetime:
        return datetime.now(ZoneInfo(self.timezone))

