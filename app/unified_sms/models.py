"""Shared per-contact memory records for voice and SMS."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ContactRole = Literal["customer", "owner"]
EventKind = Literal["message", "call", "request", "event"]
RequestStatus = Literal[
    "pending_staff_review", "confirmed", "declined", "cancelled", "done", "hidden"
]
OutboundStatus = Literal[
    "draft",
    "confirmed_not_sent_local",
    "dry_run",
    "accepted",
    "failed",
    "unknown",
    "held_budget",
    "held_configuration",
    "held_configuration_changed",
    "held_storage",
    "opted_out",
    "disabled",
]


def utc_now() -> datetime:
    return datetime.now(UTC)


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    phone: str
    role: ContactRole = "customer"
    facts: dict[str, str] = Field(default_factory=dict)
    opted_out: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class MemoryEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=128)
    tenant_id: str
    phone: str
    kind: EventKind
    channel: Literal["sms", "voice", "system"]
    payload: dict[str, Any] = Field(default_factory=dict)
    occurred_at: datetime = Field(default_factory=utc_now)


class StaffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=8, max_length=64)
    ref: str = Field(min_length=4, max_length=12)
    tenant_id: str
    phone: str
    description: str = Field(min_length=1, max_length=1000)
    urgency: Literal["emergency", "urgent", "routine"] = "routine"
    status: RequestStatus = "pending_staff_review"
    source: Literal["sms", "voice", "owner"] = "sms"
    external_id: str | None = Field(default=None, max_length=128)
    # Set only when a job is actually booked. A request with no booked time is
    # a request, never an appointment, and the owner answer says so per job.
    booked_for: datetime | None = None
    booked_until: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class OutboundDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    code: str = Field(min_length=4, max_length=12)
    to_number: str
    body: str = Field(min_length=1, max_length=1000)
    status: OutboundStatus = "draft"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
