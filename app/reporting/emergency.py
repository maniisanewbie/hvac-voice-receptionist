"""Immediate, opt-in owner SMS with a durable at-most-one attempt per call.

No sends in defaults. Production requires both the global live gates and an
explicit shop route, plus durable storage and a separate messaging credential.
Provider acceptance is not delivery/read confirmation. Never auto-retry.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

from httpx import AsyncClient

from app.agent.state import PostgresCallStateStore, state_key
from app.core.phone import normalize_e164
from app.core.sms_switch import sms_sending_allowed
from app.reporting.sms_text import call_reference, sms_text

logger = logging.getLogger(__name__)
SMS_URL = "https://api.telnyx.com/v2/messages"
SCHEMA = """CREATE TABLE IF NOT EXISTS emergency_alerts (
 tenant TEXT NOT NULL, call_id TEXT NOT NULL, destination_hash TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'sending', provider_id TEXT,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY (tenant, call_id))"""


class EmergencyAlertStore(PostgresCallStateStore):
    async def initialize(self):
        async with await self._connection() as conn:
            await conn.execute(SCHEMA)

    async def claim(self, tenant: str, call_id: str, destination: str) -> bool:
        digest = hashlib.sha256(destination.encode()).hexdigest()
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO emergency_alerts (tenant,call_id,destination_hash) VALUES (%s,%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING call_id",
                (tenant, call_id, digest),
            )
            return await cursor.fetchone() is not None

    async def status(self, tenant: str, call_id: str) -> str:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT status FROM emergency_alerts WHERE tenant=%s AND call_id=%s",
                (tenant, call_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else "unknown"

    async def finish(self, tenant: str, call_id: str, status: str, provider_id: str | None):
        async with await self._connection() as conn:
            await conn.execute(
                "UPDATE emergency_alerts SET status=%s,provider_id=%s "
                "WHERE tenant=%s AND call_id=%s",
                (status, provider_id, tenant, call_id),
            )


def alert_outcome_text(status: str) -> str:
    """What is known about the owner alert, in words that claim no delivery.

    Every recorded status gets its own sentence: an alert that was switched off,
    held for configuration or storage, rejected, still in flight or never
    requested must not read like one that went out.
    """
    return {
        "accepted": (
            "The carrier accepted the owner alert. That is not proof it was delivered."
        ),
        "failed": "The carrier rejected the owner alert. It was not sent.",
        "unknown": (
            "The owner alert outcome is unknown. Check the carrier's message log "
            "before assuming it arrived."
        ),
        "sending": (
            "An owner alert was being sent when the record stopped. The outcome "
            "was not recorded; check the carrier's message log."
        ),
        "disabled": "Owner alerts are switched off, so nobody was texted.",
        "dry_run": "Test mode: the owner alert was not sent.",
        "held_configuration": (
            "The owner alert was not sent: no recipient or sending credential is configured."
        ),
        "held_storage": (
            "The owner alert was not sent: safe alert tracking is unavailable, so the "
            "attempt was held."
        ),
        "not_requested": "No owner alert was requested for this call.",
        "not_recorded": (
            "This report has no saved owner-alert outcome, so whether the owner was "
            "alerted is not recorded."
        ),
    }.get(status, "The owner alert outcome is not recognised. Check the carrier's message log.")


def recorded_alert_status(intake: Any) -> str:
    """The saved alert outcome, or 'not_recorded' when the report predates the field.

    An older saved report has no alert outcome in it at all. That is not the same
    as "no alert was requested", and must not read as if it were.
    """
    status = getattr(intake, "emergency_alert_status", None) or ""
    if not status:
        return "not_recorded"
    if status == "not_requested" and not getattr(intake, "alert_outcome_recorded", False):
        # Written before this build tracked outcomes: the value is a serialized
        # default, not a decision.
        return "not_recorded"
    return status


def with_recorded_alert(intake: Any) -> Any:
    """Fill in the one alert outcome a finished call can honestly state.

    A call with no emergency never asked for an alert, so the record can say so.
    A hazard or emergency call with nothing recorded stays unknown: an attempt
    that failed before writing its outcome must not be reported as unrequested.
    """
    if intake.emergency_alert_status is None and not (
        intake.urgency == "emergency" or intake.safety_hazard
    ):
        return intake.model_copy(
            update={
                "emergency_alert_status": "not_requested",
                "alert_outcome_recorded": True,
            }
        )
    return intake


def alert_short_text(status: str) -> str:
    """A two-or-three word form for a table cell, never a delivery claim."""
    return {
        "accepted": "accepted, delivery unconfirmed",
        "failed": "rejected",
        "unknown": "unknown",
        "sending": "in flight, unrecorded",
        "disabled": "switched off",
        "dry_run": "test mode",
        "held_configuration": "held, not configured",
        "held_storage": "held, no storage",
        "not_requested": "not requested",
        "not_recorded": "not recorded",
    }.get(status, "unrecognised")


def alert_confirmed_sent(status: str) -> bool:
    """True only when the carrier accepted the alert, which still is not delivery."""
    return status == "accepted"


def message_body(deps) -> str:
    intake = deps.intake
    reason = (intake.safety_hazard or intake.urgency_reason or "Emergency reported").replace(
        "_", " "
    )
    callback = intake.callback_phone or deps.call.caller_number or "unknown"
    name = sms_text(deps.business.name, 35)
    reference = call_reference(deps.call.call_id)
    head = f"URGENT {name}. "
    tail = f" Callback {sms_text(callback, 22)} (unverified). Ref {reference}."
    # Leave room for punctuation, and keep the truncation marker when shortened.
    budget = 159 - len(head) - len(tail)
    reason = sms_text(reason, max(budget, len(reason) * 5))
    if len(reason) > budget:
        prefix = reason[: budget - 3]
        if not reason[budget - 3].isspace() and " " in prefix:
            prefix = prefix.rsplit(" ", 1)[0]
        reason = prefix.rstrip(" .,:;") + "..."
    elif not reason.endswith((".", "!", "?")):
        reason += "."
    return head + reason + tail


async def notify_emergency(deps) -> str:
    settings = deps.settings
    routing = deps.emergency_routing
    def record(status: str) -> str:
        """Write the outcome and mark it as deliberately recorded."""
        deps.intake.emergency_alert_status = status
        deps.intake.alert_outcome_recorded = True
        return status

    if not sms_sending_allowed(settings):
        # The master switch is off: nobody is texted, and the report says so
        # rather than looking as if the alert simply never fired.
        return record("disabled")
    if not settings.emergency_sms_enabled or not routing.enabled:
        return record("disabled")
    recipient = routing.recipient(deps.intake.custom_answers)
    if settings.emergency_sms_dry_run:
        return record("dry_run")
    if (
        not recipient
        or not settings.emergency_sms_api_key
        or not settings.emergency_sms_from
        or normalize_e164(settings.emergency_sms_from) != settings.emergency_sms_from
    ):
        return record("held_configuration")
    if settings.call_state_database_url is None:
        return record("held_storage")
    store = EmergencyAlertStore(settings.call_state_database_url.get_secret_value())
    tenant = deps.call.tenant_id or ""
    identity = state_key(deps.call)
    try:
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            if not await store.claim(tenant, identity, recipient):
                return record(await store.status(tenant, identity))
    except Exception as exc:
        logger.warning("Emergency alert budget unavailable (%s)", type(exc).__name__)
        return record("held_storage")
    record("sending")
    status, provider_id = "unknown", None
    payload = {
        "from": settings.emergency_sms_from,
        "to": recipient,
        "text": message_body(deps),
        "type": "SMS",
    }
    if settings.emergency_sms_messaging_profile_id:
        payload["messaging_profile_id"] = settings.emergency_sms_messaging_profile_id
    idempotency = hashlib.sha256(f"{tenant}:{identity}".encode()).hexdigest()
    try:
        async with asyncio.timeout(3):
            async with AsyncClient(timeout=3, follow_redirects=False) as client:
                response = await client.post(
                    SMS_URL,
                    json=payload,
                    headers={
                        "Authorization": "Bearer "
                        + settings.emergency_sms_api_key.get_secret_value(),
                        "Idempotency-Key": idempotency,
                    },
                )
                if 200 <= response.status_code < 300:
                    candidate = response.json().get("data", {}).get("id")
                    if isinstance(candidate, str) and 0 < len(candidate) <= 128:
                        provider_id, status = candidate, "accepted"
                elif 400 <= response.status_code < 500 and response.status_code != 408:
                    status = "failed"
    except Exception as exc:
        logger.warning("Emergency SMS outcome uncertain (%s)", type(exc).__name__)
    try:
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            await store.finish(tenant, identity, status, provider_id)
    except Exception as exc:
        logger.warning("Emergency SMS outcome save failed (%s)", type(exc).__name__)
    return record(status)
