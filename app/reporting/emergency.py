"""Immediate, opt-in owner SMS with one durable alert per call.

No sends in defaults. Production requires both the global live gates and an
explicit shop route, plus durable storage and a separate messaging credential.
Provider acceptance is not delivery/read confirmation.

A send that failed for a reason that can pass (a timeout, a 5xx, a process that
died mid-send) is retried a bounded number of times with backoff, using the same
Idempotency-Key so the carrier cannot deliver it twice. The number and the text
are kept sealed in the row for exactly as long as a retry could still need them,
and cleared the moment the alert reaches a final state or expires.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient

from app.agent.state import PostgresCallStateStore, state_key
from app.core.phone import normalize_e164
from app.core.secrets_at_rest import open_sealed, seal
from app.core.sms_switch import sms_sending_allowed
from app.reporting.sms_text import call_reference, sms_text

logger = logging.getLogger(__name__)
SMS_URL = "https://api.telnyx.com/v2/messages"
SCHEMA = """CREATE TABLE IF NOT EXISTS emergency_alerts (
 tenant TEXT NOT NULL, call_id TEXT NOT NULL, destination_hash TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'sending', provider_id TEXT,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY (tenant, call_id));
ALTER TABLE emergency_alerts ADD COLUMN IF NOT EXISTS destination_enc BYTEA;
ALTER TABLE emergency_alerts ADD COLUMN IF NOT EXISTS body_enc BYTEA;
ALTER TABLE emergency_alerts ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 0;
ALTER TABLE emergency_alerts ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ;
ALTER TABLE emergency_alerts ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ"""

# Statuses that are still worth another attempt. Everything else is final.
RETRYABLE_STATUSES = ("sending", "unknown", "failed")
# Five attempts: about 30s, 1m, 2m and 4m after the first, then stop.
MAX_ATTEMPTS = 5
BASE_BACKOFF_SECONDS = 30
MAX_BACKOFF_SECONDS = 600
# A row older than this is never retried again and its secrets are dropped.
RETRY_HORIZON_SECONDS = 6 * 3600


def _now() -> datetime:
    return datetime.now(UTC)


def should_retry(status: str, attempts: int) -> bool:
    """Whether this outcome is worth another attempt."""
    return status in RETRYABLE_STATUSES and attempts < MAX_ATTEMPTS


def backoff_seconds(attempts: int) -> int:
    """Seconds to wait before the attempt that follows `attempts`."""
    delay = BASE_BACKOFF_SECONDS * (2 ** max(0, attempts - 1))
    return int(min(delay, MAX_BACKOFF_SECONDS))


class EmergencyAlertStore(PostgresCallStateStore):
    async def initialize(self):
        async with await self._connection() as conn:
            await conn.execute(SCHEMA)

    async def claim(
        self, tenant: str, call_id: str, destination: str, *, body: str, secret: str
    ) -> bool:
        """One alert per call. The number and text are kept sealed for a retry."""
        digest = hashlib.sha256(destination.encode()).hexdigest()
        sealed_to = seal(secret, destination, purpose="emergency-destination")
        sealed_body = seal(secret, body, purpose="emergency-body")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO emergency_alerts (tenant,call_id,destination_hash,"
                "destination_enc,body_enc,attempts,next_attempt_at) "
                "VALUES (%s,%s,%s,%s,%s,1,%s) "
                "ON CONFLICT DO NOTHING RETURNING call_id",
                (
                    tenant,
                    call_id,
                    digest,
                    sealed_to,
                    sealed_body,
                    _now() + timedelta(seconds=backoff_seconds(1)),
                ),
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

    async def finish(
        self,
        tenant: str,
        call_id: str,
        status: str,
        provider_id: str | None,
        *,
        attempts: int = 1,
    ) -> str:
        """Record the outcome, and keep or drop the sealed values accordingly.

        A final outcome drops the number and the text at once: they exist for a
        retry and nothing else. A retryable one schedules the next attempt, and
        stops scheduling once the cap or the horizon is reached.
        """
        retry = should_retry(status, attempts)
        next_at = _now() + timedelta(seconds=backoff_seconds(attempts)) if retry else None
        async with await self._connection() as conn:
            if retry:
                await conn.execute(
                    "UPDATE emergency_alerts SET status=%s,provider_id=%s,attempts=%s,"
                    "next_attempt_at=%s WHERE tenant=%s AND call_id=%s",
                    (status, provider_id, attempts, next_at, tenant, call_id),
                )
            else:
                await conn.execute(
                    "UPDATE emergency_alerts SET status=%s,provider_id=%s,attempts=%s,"
                    "destination_enc=NULL,body_enc=NULL,next_attempt_at=NULL,resolved_at=%s "
                    "WHERE tenant=%s AND call_id=%s",
                    (status, provider_id, attempts, _now(), tenant, call_id),
                )
        return status

    async def due(self, *, now: datetime, limit: int = 20) -> list[dict[str, Any]]:
        """Alerts whose next attempt is due and which are not resolved."""
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT tenant,call_id,destination_enc,body_enc,attempts FROM emergency_alerts "
                "WHERE resolved_at IS NULL AND status = ANY(%s) AND attempts < %s "
                "AND next_attempt_at IS NOT NULL AND next_attempt_at <= %s "
                "AND created_at > %s ORDER BY next_attempt_at LIMIT %s",
                (
                    list(RETRYABLE_STATUSES),
                    MAX_ATTEMPTS,
                    now,
                    now - timedelta(seconds=RETRY_HORIZON_SECONDS),
                    limit,
                ),
            )
            rows = await cursor.fetchall()
        return [
            {
                "tenant": row[0],
                "call_id": row[1],
                "destination_enc": row[2],
                "body_enc": row[3],
                "attempts": row[4],
            }
            for row in rows
        ]

    async def resolve(self, tenant: str, call_id: str) -> None:
        """Drop the sealed values without changing what the report says."""
        async with await self._connection() as conn:
            await conn.execute(
                "UPDATE emergency_alerts SET destination_enc=NULL,body_enc=NULL,"
                "next_attempt_at=NULL,resolved_at=COALESCE(resolved_at,CURRENT_TIMESTAMP) "
                "WHERE tenant=%s AND call_id=%s",
                (tenant, call_id),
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



async def post_alert(
    settings: Any, *, payload: dict[str, Any], idempotency: str
) -> tuple[str, str | None]:
    """Send one alert. Returns (status, provider id); never raises.

    2xx is accepted, a 4xx other than 408 is a rejection that will not change by
    repeating it, and anything else (timeout, 5xx, a dropped connection) is
    unknown, which is the only case worth another attempt.
    """
    status: str = "unknown"
    provider_id: str | None = None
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
    return status, provider_id


async def retry_due_alerts(
    settings: Any, store: EmergencyAlertStore, *, now: datetime | None = None
) -> dict[str, int]:
    """One pass over alerts whose next attempt is due.

    Each attempt uses the same Idempotency-Key as the first, so a carrier that
    already has the message cannot deliver it twice. A row whose sealed values
    cannot be opened is resolved instead of retried: a retry that cannot prove
    it is the same alert must not send anything.
    """
    counts = {"due": 0, "accepted": 0, "still_failing": 0, "dropped": 0}
    if settings.emergency_sms_api_key is None or not settings.emergency_sms_from:
        return counts
    secret = settings.emergency_sms_api_key.get_secret_value()
    payload_base = {
        "from": settings.emergency_sms_from,
        "type": "SMS",
    }
    if settings.emergency_sms_messaging_profile_id:
        payload_base["messaging_profile_id"] = settings.emergency_sms_messaging_profile_id
    for row in await store.due(now=now or _now()):
        counts["due"] += 1
        try:
            destination = open_sealed(
                secret, row["destination_enc"], purpose="emergency-destination"
            )
            body = open_sealed(secret, row["body_enc"], purpose="emergency-body")
        except Exception as exc:
            logger.warning("Emergency alert sealed values unreadable (%s)", type(exc).__name__)
            destination, body = None, None
        if not destination or not body:
            await store.resolve(row["tenant"], row["call_id"])
            counts["dropped"] += 1
            continue
        attempts = int(row["attempts"]) + 1
        idempotency = hashlib.sha256(
            f"{row['tenant']}:{row['call_id']}".encode()
        ).hexdigest()
        status, provider_id = await post_alert(
            settings,
            payload={**payload_base, "to": destination, "text": body},
            idempotency=idempotency,
        )
        await store.finish(
            row["tenant"], row["call_id"], status, provider_id, attempts=attempts
        )
        logger.warning(
            "Emergency alert retry %s for %s ended %s", attempts, row["call_id"], status
        )
        counts["accepted" if status == "accepted" else "still_failing"] += 1
    return counts


class EmergencyRetrySweep:
    """Background pass that retries due alerts; one alert is one text."""

    def __init__(self, settings: Any, store: EmergencyAlertStore, *, interval: float = 60.0):
        self._settings = settings
        self._store = store
        self._interval = interval

    async def run(self) -> None:
        while True:
            try:
                await retry_due_alerts(self._settings, self._store)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Emergency retry sweep failed")
            await asyncio.sleep(self._interval)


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
            body = message_body(deps)
            secret = settings.emergency_sms_api_key.get_secret_value()
            if not await store.claim(
                tenant, identity, recipient, body=body, secret=secret
            ):
                return record(await store.status(tenant, identity))
    except Exception as exc:
        logger.warning("Emergency alert budget unavailable (%s)", type(exc).__name__)
        return record("held_storage")
    record("sending")
    status, provider_id = "unknown", None
    payload = {
        "from": settings.emergency_sms_from,
        "to": recipient,
        "text": body,
        "type": "SMS",
    }
    if settings.emergency_sms_messaging_profile_id:
        payload["messaging_profile_id"] = settings.emergency_sms_messaging_profile_id
    idempotency = hashlib.sha256(f"{tenant}:{identity}".encode()).hexdigest()
    status, provider_id = await post_alert(
        settings, payload=payload, idempotency=idempotency
    )
    try:
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            await store.finish(tenant, identity, status, provider_id, attempts=1)
    except Exception as exc:
        logger.warning("Emergency SMS outcome save failed (%s)", type(exc).__name__)
    return record(status)
