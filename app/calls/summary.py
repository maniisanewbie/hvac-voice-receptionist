"""Call outcome logging shared by the browser and phone channels."""

from __future__ import annotations

import logging

from app.agent.dependencies import AgentDependencies

logger = logging.getLogger(__name__)


def log_call_summary(deps: AgentDependencies) -> None:
    """Log the call outcome without caller details (no names, numbers, or addresses)."""
    intake = deps.intake
    logger.info(
        "Call %s ended: channel=%s tenant=%s urgency=%s hazard=%s "
        "appointment_requested=%s transfer_requested=%s missing=%s",
        deps.call.call_id,
        deps.call.channel,
        deps.call.tenant_id,
        intake.urgency,
        intake.safety_hazard,
        intake.appointment is not None,
        intake.transfer_requested,
        ",".join(intake.missing_for_booking()) or "none",
    )

