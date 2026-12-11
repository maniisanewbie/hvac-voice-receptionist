"""HVAC receptionist tools.

Tools update the per-call `CallIntake` and dispatch appointment requests to
the tenant's work calendar (a no-op when none is configured). Their return
values tell the model what actually happened so it never claims a booking or
transfer that did not occur.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic_ai import RunContext, Tool

from app.agent.dependencies import AgentDependencies, AvailabilityCache
from app.agent.intake import AppointmentRequest, AppointmentSlot, IntakeField, SafetyHazard, Urgency
from app.scheduling.calendar import PendingAppointmentRequest

logger = logging.getLogger(__name__)


PREFETCH_DAYS = 7
PREFETCH_MAX_AGE_SECONDS = 60.0


async def prefetch_availability(deps: AgentDependencies, days: int = PREFETCH_DAYS) -> None:
    """Warm the availability cache at call start so the first slot lookup is local.

    Failure is silent: `list_appointment_slots` falls back to a live fetch.
    """
    calendar = deps.calendar
    if not getattr(calendar, "booking_enabled", False):
        return
    start = datetime.now(UTC)
    end = start + timedelta(days=days)
    try:
        slots = await calendar.available_slots(start, end)
    except Exception as exc:
        logger.warning("Availability prefetch failed (%s)", type(exc).__name__)
        return
    deps.conversation.availability_cache = AvailabilityCache(
        start=start, end=end, slots=slots, fetched_monotonic=time.monotonic()
    )


def _cached_slots(deps: AgentDependencies, start: datetime, end: datetime) -> list | None:
    """Serve slots from a fresh prefetch covering the requested range, else None."""
    cache = deps.conversation.availability_cache
    if cache is None or time.monotonic() - cache.fetched_monotonic > PREFETCH_MAX_AGE_SECONDS:
        return None
    try:
        if start < cache.start or end > cache.end:
            return None
        return [slot for slot in cache.slots if slot.start >= start and slot.end <= end]
    except TypeError:
        return None


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


async def update_call_intake(
    ctx: RunContext[AgentDependencies],
    caller_name: str | None = None,
    callback_phone: str | None = None,
    service_address: str | None = None,
    system_type: str | None = None,
    issue_summary: str | None = None,
) -> str:
    """Record caller details as soon as they are heard. Pass only fields you learned.

    Args:
        caller_name: The caller's name.
        callback_phone: Best number to reach the caller, as they said it.
        service_address: Full street address where service is needed.
        system_type: Equipment involved, e.g. furnace, central AC, heat pump, boiler.
        issue_summary: Short description of the problem and how long it has been happening.
    """
    intake = ctx.deps.intake
    updates = {
        "caller_name": caller_name,
        "callback_phone": callback_phone,
        "service_address": service_address,
        "system_type": system_type,
        "issue_summary": issue_summary,
    }
    for name, value in updates.items():
        if (cleaned := _clean(value)) is not None:
            setattr(intake, name, cleaned)
            intake.deferred_fields.pop(name, None)
    missing = intake.missing_for_booking()
    return f"Recorded. Still needed before booking: {', '.join(missing) or 'nothing'}."


async def defer_call_intake_fields(
    ctx: RunContext[AgentDependencies],
    fields: list[IntakeField],
    status: Literal["later", "declined"],
) -> str:
    """Record an explicit refusal or request to give a detail later.

    Only use when the caller said they cannot give a field now or declined it.
    Never erase an existing value. Do not repeatedly ask a deferred question;
    move to another field or offer staff follow-up. The value remains required
    for booking, and this action does not confirm any appointment.
    """
    intake = ctx.deps.intake
    for name in fields:
        if not getattr(intake, name):
            intake.deferred_fields[name] = status
    eligible = ", ".join(intake.next_fields()) or "none; offer staff follow-up"
    return f"Caller preference recorded. Do not ask deferred fields again. Next: {eligible}."


async def set_urgency(ctx: RunContext[AgentDependencies], urgency: Urgency, reason: str) -> str:
    """Classify how urgent the service request is.

    Args:
        urgency: 'emergency' for safety hazards or dangerous no-heat/no-cooling conditions,
            'urgent' when a system is down or leaking, 'routine' for maintenance and quotes.
        reason: One short sentence explaining the classification.
    """
    ctx.deps.intake.urgency = urgency
    ctx.deps.intake.urgency_reason = _clean(reason)
    if urgency == "emergency":
        from app.reporting.emergency import notify_emergency

        await notify_emergency(ctx.deps)
    return f"Urgency set to {urgency}."


async def flag_safety_emergency(ctx: RunContext[AgentDependencies], hazard: SafetyHazard) -> str:
    """Flag a life-safety hazard such as a gas smell or carbon monoxide alarm.

    Args:
        hazard: The hazard the caller described.
    """
    intake = ctx.deps.intake
    intake.safety_hazard = hazard
    intake.urgency = "emergency"
    intake.urgency_reason = f"Safety hazard reported: {hazard.replace('_', ' ')}"
    from app.reporting.emergency import notify_emergency

    await notify_emergency(ctx.deps)
    return (
        "Emergency flagged. Tell the caller to leave the building now and, once outside, "
        "call 911 or their gas utility. Do not give repair steps. Then collect their name, "
        "callback number, and address so the team can follow up."
    )


async def _save_booking_intent(ctx: RunContext[AgentDependencies]) -> bool:
    """Write-ahead unknown outcome, before a calendar effect can occur."""
    dsn = ctx.deps.settings.call_state_database_url
    if dsn is None:
        return True
    from app.agent.state import PostgresCallStateStore, state_key

    try:
        async with asyncio.timeout(ctx.deps.settings.call_state_timeout_seconds):
            await PostgresCallStateStore(dsn.get_secret_value()).save(
                ctx.deps.call.tenant_id, state_key(ctx.deps.call), ctx.deps.intake
            )
        return True
    except Exception as exc:
        logger.warning("Booking intent persistence failed (%s)", type(exc).__name__)
        return False


async def request_appointment(ctx: RunContext[AgentDependencies], preferred_window: str) -> str:
    """Submit a service appointment request for staff to confirm.

    Call only after the caller's name, callback number, service address, and issue
    are recorded. The request lands on the tenant's work calendar (when one is
    configured) as pending; this does not reserve a time slot.

    Args:
        preferred_window: When the caller would like service, e.g. 'tomorrow morning'.
    """
    intake = ctx.deps.intake
    if missing := intake.missing_for_booking():
        return f"Not submitted. First collect: {', '.join(missing)}."
    window = _clean(preferred_window)
    if window is None:
        return "Not submitted. Ask the caller when they would like service."
    if intake.appointment and intake.appointment.calendar_ref:
        return (
            "A calendar entry already exists. Do not create another; offer staff help for changes."
        )
    if intake.appointment and intake.appointment.status == "unknown":
        return (
            "Submission outcome unknown. Staff must check the calendar before retrying "
            "or changing the request. Do not claim a booking."
        )
    intake.appointment = AppointmentRequest(preferred_window=window, status="unknown")
    if not await _save_booking_intent(ctx):
        intake.appointment.status = "not_submitted"
        return "Not submitted: safe booking state unavailable. Staff must follow up."
    call = ctx.deps.call
    try:
        reference = await ctx.deps.calendar.submit_request(
            PendingAppointmentRequest(
                tenant_id=call.tenant_id,
                call_id=call.call_id,
                business_name=ctx.deps.business.name,
                caller_name=intake.caller_name,
                callback_phone=intake.callback_phone,
                service_address=intake.service_address,
                system_type=intake.system_type,
                issue_summary=intake.issue_summary,
                urgency=intake.urgency,
                preferred_window=window,
            )
        )
    except Exception as exc:
        intake.appointment.status = "unknown"
        logger.warning("Calendar submission failed (%s)", type(exc).__name__)
        return (
            "Not confirmed: calendar submission outcome unknown. Staff must check the "
            "calendar before retrying. Do not claim a booking or a successful submission."
        )
    if not reference:
        intake.appointment.status = "not_submitted"
        return "Not submitted: no work calendar configured. Details remain in this call only."
    intake.appointment.calendar_ref = reference
    intake.appointment.status = "pending_confirmation"
    return (
        "Appointment request submitted and pending confirmation. Tell the caller the team "
        "will call them back to confirm the exact arrival window; do not promise a time."
    )


def _appointment_payload(ctx, window: str) -> PendingAppointmentRequest:
    intake = ctx.deps.intake
    return PendingAppointmentRequest(
        tenant_id=ctx.deps.call.tenant_id,
        call_id=ctx.deps.call.call_id,
        business_name=ctx.deps.business.name,
        caller_name=intake.caller_name,
        callback_phone=intake.callback_phone,
        service_address=intake.service_address,
        system_type=intake.system_type,
        issue_summary=intake.issue_summary,
        urgency=intake.urgency,
        preferred_window=window,
    )


async def list_appointment_slots(
    ctx: RunContext[AgentDependencies],
    start: datetime,
    end: datetime,
) -> str:
    """Check availability in an explicit date range with timezone offsets.

    Ask the caller to choose a returned slot. Never invent or promise a slot.
    """
    intake = ctx.deps.intake
    intake.offered_slots = []
    calendar = ctx.deps.calendar
    if not getattr(calendar, "booking_enabled", False):
        return "Real slot booking is disabled. Offer a pending staff-confirmed request instead."
    cached = _cached_slots(ctx.deps, start, end)
    if cached is not None:
        intake.offered_slots = cached
    else:
        try:
            with ctx.deps.conversation.timings.measure("calendar_availability"):
                intake.offered_slots = await calendar.available_slots(start, end)
        except Exception as exc:
            logger.warning("Calendar availability failed (%s)", type(exc).__name__)
            return "Availability could not be verified. Do not offer or promise any slots."
    if not intake.offered_slots:
        return "No available slots in that range. Ask for another day."
    return "Available, not reserved; ask caller to choose: " + "; ".join(
        f"{slot.start.isoformat()} to {slot.end.isoformat()}" for slot in intake.offered_slots
    )


async def book_appointment_slot(
    ctx: RunContext[AgentDependencies],
    start: datetime,
    end: datetime,
) -> str:
    """Reserve a previously offered slot only after the caller chooses it.

    Must not be called merely because an available slot was found. Missing
    intake, changed availability, or uncertain writes must never claim success.
    """
    intake = ctx.deps.intake
    if intake.missing_for_booking():
        return "Not booked: required contact details are missing."
    if intake.appointment and intake.appointment.status == "confirmed":
        return "Already booked. Do not make another reservation; staff must handle changes."
    slot = AppointmentSlot(start=start, end=end)
    if (
        intake.appointment
        and intake.appointment.status == "unknown"
        and intake.appointment.slot != slot
    ):
        return "Not booked: earlier outcome unknown. Staff must check before another slot."
    if slot not in intake.offered_slots:
        return "Not booked: first check availability and have the caller choose a returned slot."
    calendar = ctx.deps.calendar
    if not getattr(calendar, "booking_enabled", False):
        return "Not booked: real slot booking is disabled."
    window = f"{start.isoformat()} to {end.isoformat()}"
    intake.appointment = AppointmentRequest(preferred_window=window, slot=slot, status="unknown")
    if not await _save_booking_intent(ctx):
        intake.appointment.status = "not_submitted"
        return "Not booked: safe booking state unavailable. Staff must follow up."
    try:
        with ctx.deps.conversation.timings.measure("calendar_reservation"):
            reference = await calendar.book_slot(_appointment_payload(ctx, window), slot)
    except Exception as exc:
        logger.warning("Slot booking not confirmed (%s)", type(exc).__name__)
        return (
            "Booking not confirmed. Do not retry a different slot; staff must check the calendar."
        )
    if not reference:
        intake.appointment.status = "not_submitted"
        intake.offered_slots = []
        return "Not booked: that slot is no longer available. Check again."
    intake.appointment.calendar_ref = reference
    intake.appointment.status = "confirmed"
    return f"Calendar reservation confirmed for {window}. Do not promise a technician arrival time."


async def request_human_transfer(ctx: RunContext[AgentDependencies], reason: str) -> str:
    """Handle a caller asking to speak with a person.

    Args:
        reason: Why the caller wants a person.
    """
    intake = ctx.deps.intake
    intake.transfer_requested = True
    if ctx.deps.call_control.can_transfer:
        await ctx.deps.call_control.transfer_to_staff()
        return "Transfer started. Tell the caller you are connecting them now."
    intake.message_for_staff = _clean(reason)
    return (
        "Live transfer is not available. Offer to take a message: make sure the caller's "
        "name and callback number are recorded, and tell them a team member will call back."
    )


async def leave_message_for_staff(ctx: RunContext[AgentDependencies], message: str) -> str:
    """Record a message for the office staff.

    Args:
        message: The caller's message, summarized in one or two sentences.
    """
    ctx.deps.intake.message_for_staff = _clean(message)
    return "Message recorded for the team."


async def record_shop_intake(
    ctx: RunContext[AgentDependencies],
    key: str,
    answer: str,
) -> str:
    """Save an answer to an explicitly configured shop question, never invent a field."""
    question = next((item for item in ctx.deps.business.intake_questions if item.key == key), None)
    answer = answer.strip()
    if question is None:
        return "Not recorded: that question is not configured for this shop."
    if not answer or len(answer) > 1000:
        return "Not recorded: provide a nonempty answer of at most 1000 characters."
    if question.choices and answer not in question.choices:
        return "Not recorded: ask the caller to choose one configured option."
    ctx.deps.intake.custom_answers[key] = answer
    ctx.deps.intake.custom_deferred.pop(key, None)
    return "Shop intake answer recorded."


async def defer_shop_question(
    ctx: RunContext[AgentDependencies],
    key: str,
    status: Literal["later", "declined"],
) -> str:
    """Remember an explicit refusal/later for a configured shop intake question."""
    if not any(item.key == key for item in ctx.deps.business.intake_questions):
        return "Not recorded: that question is not configured for this shop."
    if key not in ctx.deps.intake.custom_answers:
        ctx.deps.intake.custom_deferred[key] = status
    return "Preference recorded. Do not ask this shop question again unless the caller reopens it."


RECEPTIONIST_TOOLS: list[Tool[AgentDependencies]] = [
    Tool(record_shop_intake),
    Tool(defer_shop_question),
    Tool(update_call_intake),
    Tool(defer_call_intake_fields),
    Tool(set_urgency),
    Tool(flag_safety_emergency),
    Tool(request_appointment),
    Tool(list_appointment_slots),
    Tool(book_appointment_slot),
    Tool(request_human_transfer),
    Tool(leave_message_for_staff),
]
