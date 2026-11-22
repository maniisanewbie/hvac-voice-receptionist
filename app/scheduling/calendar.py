"""Work-calendar boundary for appointment requests.

Booking is always a *request*, never a confirmed slot: the agent hands a
`PendingAppointmentRequest` to the tenant's work calendar and staff confirm
the exact time with the caller. `LocalWorkCalendar` appends requests to a
JSONL queue — it exercises the whole flow without an external account.
`GoogleWorkCalendar` (app/scheduling/google_calendar.py) plugs into the same
`WorkCalendar` protocol and creates tentative pending events on the
contractor's own Google Calendar; neither touches the agent or call layers.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.agent.intake import Urgency
from app.core.jsonl import append_jsonl
from app.tenants.models import CalendarConfig, Tenant

if TYPE_CHECKING:
    from app.core.config import Settings

logger = logging.getLogger(__name__)


class PendingAppointmentRequest(BaseModel):
    """A caller's appointment request awaiting staff confirmation."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["pending_appointment"] = "pending_appointment"
    status: Literal["pending_confirmation"] = "pending_confirmation"
    request_id: str = Field(default_factory=lambda: uuid4().hex)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    tenant_id: str | None
    call_id: str
    business_name: str
    caller_name: str | None
    callback_phone: str | None
    service_address: str | None
    system_type: str | None
    issue_summary: str | None
    urgency: Urgency | None
    preferred_window: str


class WorkCalendar(Protocol):
    """Where appointment requests land for staff confirmation."""

    async def submit_request(self, request: PendingAppointmentRequest) -> str | None:
        """Record a pending request; returns its reference, or None when unconfigured."""
        ...


class NoWorkCalendar:
    """No calendar configured: requests stay in the call intake and report."""

    async def submit_request(self, request: PendingAppointmentRequest) -> str | None:
        return None


class LocalWorkCalendar:
    """JSONL queue of pending appointment requests — the local stand-in until a
    real calendar provider is wired."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def submit_request(self, request: PendingAppointmentRequest) -> str | None:
        await asyncio.to_thread(append_jsonl, self._path, request.model_dump_json())
        return request.request_id


def calendar_for(tenant: Tenant | None, settings: Settings) -> WorkCalendar:
    """Resolve the tenant's work calendar, falling back to the platform setting.

    A broken Google credential logs and falls back instead of raising: calls
    must keep answering, and the intake + call report still capture every
    appointment request. `app.preflight --env` is the loud surface that flags
    the misconfiguration before deployment.
    """
    config = tenant.calendar if tenant is not None else None
    if config is not None and tenant is not None:
        calendar = _calendar_from_config(config, tenant)
        if calendar is not None:
            return calendar
    google = _google_calendar_from_settings(settings)
    if google is not None:
        return google
    if settings.work_calendar_path is not None:
        return LocalWorkCalendar(settings.work_calendar_path)
    return NoWorkCalendar()


def _calendar_from_config(config: CalendarConfig, tenant: Tenant) -> WorkCalendar | None:
    if config.type == "local":
        return LocalWorkCalendar(config.path)
    if config.type == "google":
        from app.scheduling.google_calendar import google_work_calendar

        try:
            return google_work_calendar(
                calendar_id=config.calendar_id,
                booking_rules=config.booking_rules,
                timezone=tenant.business.timezone,
                service_account_json=(
                    config.service_account_json.get_secret_value()
                    if config.service_account_json is not None
                    else None
                ),
                service_account_file=config.service_account_file,
            )
        except ValueError:
            logger.exception("Tenant %s Google calendar is misconfigured; falling back", tenant.id)
            return None
    raise ValueError(f"Unsupported calendar type: {config.type}")


def _google_calendar_from_settings(settings: Settings) -> WorkCalendar | None:
    """Platform-level Google Calendar; None when unconfigured or misconfigured."""
    if settings.google_calendar_id is None:
        return None
    from app.core.booking import BookingRules
    from app.scheduling.google_calendar import google_work_calendar

    try:
        return google_work_calendar(
            calendar_id=settings.google_calendar_id,
            booking_rules=BookingRules(enabled=settings.calendar_slot_booking_enabled),
            timezone=settings.business_timezone,
            service_account_json=(
                settings.google_service_account_json.get_secret_value()
                if settings.google_service_account_json is not None
                else None
            ),
            service_account_file=settings.google_service_account_file,
            test_mode=settings.calendar_test_mode,
        )
    except ValueError:
        logger.exception("Platform Google calendar is misconfigured; falling back")
        return None
