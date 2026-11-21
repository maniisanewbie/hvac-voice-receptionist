"""HVAC receptionist tools.

Tools update the per-call `CallIntake` and dispatch appointment requests to
the tenant's work calendar (a no-op when none is configured). Their return
values tell the model what actually happened so it never claims a booking or
transfer that did not occur.
"""

from __future__ import annotations

import logging
from typing import Literal

from pydantic_ai import RunContext, Tool

from app.agent.dependencies import AgentDependencies
from app.agent.intake import AppointmentRequest, IntakeField, SafetyHazard, Urgency
from app.scheduling.calendar import PendingAppointmentRequest

logger = logging.getLogger(__name__)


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
    return (
        "Emergency flagged. Tell the caller to leave the building now and, once outside, "
        "call 911 or their gas utility. Do not give repair steps. Then collect their name, "
        "callback number, and address so the team can follow up."
    )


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
    intake.appointment = AppointmentRequest(preferred_window=window)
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
        # The request still lives in the intake and end-of-call report.
        logger.warning("Calendar submission failed (%s)", type(exc).__name__)
    else:
        intake.appointment.calendar_ref = reference
    return (
        "Appointment request submitted and pending confirmation. Tell the caller the team "
        "will call them back to confirm the exact arrival window; do not promise a time."
    )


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


RECEPTIONIST_TOOLS: list[Tool[AgentDependencies]] = [
    Tool(update_call_intake),
    Tool(defer_call_intake_fields),
    Tool(set_urgency),
    Tool(flag_safety_emergency),
    Tool(request_appointment),
    Tool(request_human_transfer),
    Tool(leave_message_for_staff),
]

