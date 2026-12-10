"""Structured record of what the receptionist has learned on a call.

This is in-memory, per-call state. Nothing here is sent to a CRM, scheduler, or
dispatch system yet; an appointment is only ever a *request* pending staff
confirmation.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Urgency = Literal["emergency", "urgent", "routine"]
SafetyHazard = Literal[
    "gas_smell",
    "carbon_monoxide",
    "smoke_or_burning",
    "electrical_sparking",
    "other",
]
IntakeField = Literal[
    "caller_name",
    "callback_phone",
    "service_address",
    "system_type",
    "issue_summary",
]

REQUIRED_FOR_BOOKING: tuple[IntakeField, ...] = (
    "caller_name",
    "callback_phone",
    "service_address",
    "issue_summary",
)


class AppointmentSlot(BaseModel):
    start: datetime
    end: datetime


class AppointmentRequest(BaseModel):
    preferred_window: str
    status: Literal[
        "not_submitted", "submission_failed", "pending_confirmation", "confirmed", "unknown"
    ] = "not_submitted"
    slot: AppointmentSlot | None = None
    requested_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # Reference returned by the work calendar when the request was dispatched.
    calendar_ref: str | None = None


class CallIntake(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    caller_name: str | None = None
    callback_phone: str | None = None
    service_address: str | None = None
    system_type: str | None = None
    issue_summary: str | None = None
    urgency: Urgency | None = None
    urgency_reason: str | None = None
    safety_hazard: SafetyHazard | None = None
    appointment: AppointmentRequest | None = None
    custom_answers: dict[str, str] = Field(default_factory=dict, max_length=30)
    custom_deferred: dict[str, Literal["later", "declined"]] = Field(
        default_factory=dict, max_length=30
    )
    # None means this record never carried an alert outcome at all, which is not
    # the same as an alert that was deliberately not requested. Serialization
    # keeps the two apart: None survives a save/reload, and an explicit
    # "not_requested" is only ever written by a build that decided it.
    emergency_alert_status: str | None = None
    # Set only when a build that tracks alert outcomes wrote this record. An
    # older record serialized its default, so a stored "not_requested" on its
    # own proves nothing and must not be read as a decision.
    alert_outcome_recorded: bool = False
    offered_slots: list[AppointmentSlot] = Field(default_factory=list)
    transfer_requested: bool = False
    message_for_staff: str | None = None
    # A missing value is different from a caller who cannot or will not give it.
    deferred_fields: dict[IntakeField, Literal["later", "declined"]] = Field(default_factory=dict)

    def next_fields(self) -> list[IntakeField]:
        return [name for name in self.missing_for_booking() if name not in self.deferred_fields]

    def missing_for_booking(self) -> list[IntakeField]:
        return [name for name in REQUIRED_FOR_BOOKING if not getattr(self, name)]

    def describe(self) -> str:
        """Compact plain-text view of the intake for the agent's instructions."""
        known = {
            "caller name": self.caller_name,
            "callback phone": self.callback_phone,
            "service address": self.service_address,
            "system": self.system_type,
            "issue": self.issue_summary,
            "urgency": self.urgency,
            "safety hazard": self.safety_hazard,
            "appointment request": (
                f"{self.appointment.preferred_window} ({self.appointment.status})"
            )
            if self.appointment
            else None,
            "message for staff": self.message_for_staff,
        }
        lines = [f"- {label}: {value}" for label, value in known.items() if value]
        if self.transfer_requested:
            lines.append("- caller asked for a person")
        for name, status in self.deferred_fields.items():
            if not getattr(self, name):
                lines.append(f"- {name}: {status}; do not ask again unless caller reopens it")
        for key, value in self.custom_answers.items():
            lines.append(f"- shop answer {key}: {value}")
        for key, status in self.custom_deferred.items():
            if key not in self.custom_answers:
                lines.append(f"- shop question {key}: {status}; do not ask again")
        lines.append(
            f"- emergency owner alert: {self.emergency_alert_status or 'not recorded'}"
        )
        next_fields = ", ".join(self.next_fields()) or "none; offer staff follow-up"
        lines.append(f"- next eligible fields to ask: {next_fields}")
        missing = ", ".join(self.missing_for_booking()) or "none"
        lines.append(f"- still needed before booking: {missing}")
        return "\n".join(lines)
