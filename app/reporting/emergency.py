"""Immediate, opt-in owner SMS with a durable at-most-one attempt per call.

No sends in defaults. Production requires both the global live gates and an
explicit shop route, plus durable storage and a separate messaging credential.
Provider acceptance is not delivery/read confirmation. Never auto-retry.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging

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
    if not sms_sending_allowed(settings):
        # The master switch is off: nobody is texted, and the report says so
        # rather than looking as if the alert simply never fired.
        deps.intake.emergency_alert_status = "disabled"
        return "disabled"
    if not settings.emergency_sms_enabled or not routing.enabled:
        deps.intake.emergency_alert_status = "disabled"
        return "disabled"
    recipient = routing.recipient(deps.intake.custom_answers)
    if settings.emergency_sms_dry_run:
        deps.intake.emergency_alert_status = "dry_run"
        return "dry_run"
    if (
        not recipient
        or not settings.emergency_sms_api_key
        or not settings.emergency_sms_from
        or normalize_e164(settings.emergency_sms_from) != settings.emergency_sms_from
    ):
        deps.intake.emergency_alert_status = "held_configuration"
        return "held_configuration"
    if settings.call_state_database_url is None:
        deps.intake.emergency_alert_status = "held_storage"
        return "held_storage"
    store = EmergencyAlertStore(settings.call_state_database_url.get_secret_value())
    tenant = deps.call.tenant_id or ""
    identity = state_key(deps.call)
    try:
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            if not await store.claim(tenant, identity, recipient):
                status = await store.status(tenant, identity)
                deps.intake.emergency_alert_status = status
                return status
    except Exception as exc:
        logger.warning("Emergency alert budget unavailable (%s)", type(exc).__name__)
        deps.intake.emergency_alert_status = "held_storage"
        return "held_storage"
    deps.intake.emergency_alert_status = "sending"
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
    deps.intake.emergency_alert_status = status
    return status
