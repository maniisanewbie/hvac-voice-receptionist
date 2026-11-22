from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.config import (
    DEFAULT_ASSISTANT_NAME,
    DEFAULT_BUSINESS_HOURS,
    DEFAULT_TIMEZONE,
    IanaTimezone,
    Settings,
)
from app.core.workflow import IntakeQuestion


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
    services: tuple[str, ...] = Field(default=(), max_length=30)
    tone: str = Field(default="Warm, calm and concise", max_length=300)
    custom_script: str = Field(default="", max_length=4000)
    intake_questions: tuple[IntakeQuestion, ...] = Field(default=(), max_length=30)

    @field_validator("services")
    @classmethod
    def bounded_services(cls, services):
        if any(not value.strip() or len(value) > 200 for value in services):
            raise ValueError("Services must be nonempty and at most 200 characters")
        return services

    @field_validator("intake_questions")
    @classmethod
    def distinct_question_keys(cls, questions):
        if len({question.key for question in questions}) != len(questions):
            raise ValueError("Shop intake question keys must be unique")
        return questions

    @classmethod
    def from_settings(cls, settings: Settings) -> BusinessProfile:
        return cls(
            name=settings.business_name,
            assistant_name=settings.business_assistant_name,
            service_area=settings.business_service_area,
            hours=settings.business_hours,
            timezone=settings.business_timezone,
            services=settings.business_services,
            tone=settings.business_tone,
            custom_script=settings.business_custom_script,
            intake_questions=settings.business_intake_questions,
        )

    def local_now(self) -> datetime:
        return datetime.now(ZoneInfo(self.timezone))
