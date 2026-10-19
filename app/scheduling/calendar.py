"""Work-calendar boundary for appointment requests.

Booking is always a *request*, never a confirmed slot: the agent hands a
`PendingAppointmentRequest` to the tenant's work calendar and staff confirm
the exact time with the caller. `LocalWorkCalendar` appends requests to a
JSONL queue — it exercises the whole flow without an external account. A
Google Calendar adapter (free/busy lookup plus real pending events) plugs
into the same `WorkCalendar` protocol later without touching the agent or
call layers.
"""

from __future__ import annotations

import asyncio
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
    """Resolve the tenant's work calendar, falling back to the platform setting."""
    config = tenant.calendar if tenant is not None else None
    if config is not None:
        return _calendar_from_config(config)
    if settings.work_calendar_path is not None:
        return LocalWorkCalendar(settings.work_calendar_path)
    return NoWorkCalendar()


def _calendar_from_config(config: CalendarConfig) -> WorkCalendar:
    if config.type == "local":
        return LocalWorkCalendar(config.path)
    raise ValueError(f"Unsupported calendar type: {config.type}")
