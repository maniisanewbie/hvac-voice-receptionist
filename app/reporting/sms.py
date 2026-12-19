"""Disabled-by-default, bounded owner-summary/reply delivery with no retries."""

import asyncio
import hashlib
import logging
from datetime import timedelta
from weakref import WeakValueDictionary

from httpx import AsyncClient

from app.core.sms_switch import sms_sending_allowed
from app.owner_sms_store import OwnerSmsStore, binding_for
from app.reporting.recordings import get_index, index_for
from app.reporting.sms_text import (
    SUMMARY_SMS_LIMIT,
    alert_sms,
    sms_text,
    summary_sms,
    wants_recording_link,
)

logger = logging.getLogger(__name__)
SMS_URL = "https://api.telnyx.com/v2/messages"


_intro_locks = WeakValueDictionary()


def introduction(tenant):
    name = sms_text(tenant.business.name, 70)
    if name == "see full report":
        name = "Your Shop"
    return (
        f"Hi, your shop assistant here. Save this contact as {name} Assistant, "
        "or any name you prefer. Reply HELP for options. STOP opts out."
    )


async def send_owner_sms(settings, tenant, key, text):
    """First attempted text introduces the contact, without choosing its saved name."""
    if not sms_sending_allowed(settings):
        return "disabled"
    if (
        not settings.owner_sms_enabled
        or settings.owner_sms_dry_run
        or not tenant.enabled
        or not tenant.owner_sms.enabled
        or not settings.owner_sms_api_key
        or not settings.call_state_database_url
    ):
        return await _send_owner_sms(settings, tenant, key, text)
    dsn = settings.call_state_database_url.get_secret_value()
    identity = (hashlib.sha256(dsn.encode()).hexdigest(), binding_for(tenant))
    lock = _intro_locks.setdefault(identity, asyncio.Lock())
    async with lock:
        store = OwnerSmsStore(dsn)
        intro_key = "intro:" + binding_for(tenant)
        try:
            async with asyncio.timeout(settings.call_state_timeout_seconds):
                frozen = await store.outbound_body(tenant, intro_key)
        except Exception as exc:
            logger.warning("Owner introduction unavailable (%s)", type(exc).__name__)
            return "held_storage"
        status = await _send_owner_sms(settings, tenant, intro_key, frozen or introduction(tenant))
        if status != "accepted":
            # The introduction is a courtesy; the summary is the alert. Losing
            # the summary because the hello failed loses the whole call.
            logger.warning(
                "Owner introduction not sent (%s); sending the call summary anyway",
                status,
            )
        return await _send_owner_sms(settings, tenant, key, text)


def alert_sender(settings, route) -> tuple[str | None, str | None]:
    """The number and messaging profile one owner alert leaves from.

    Every shop's alert goes out on the deployment's shared texting line when one
    is configured, because that is the line the carriers have approved and a
    shop's own record cannot carry it: two shops may not share a messaging
    profile, and a profile only accepts senders it owns. A shop that has its own
    number and profile still works when no shared pair is set. The pair is
    all-or-nothing, so a half-configured deployment never sends from a number
    with another profile's identity.
    """
    number = getattr(settings, "sms_shared_number", None)
    profile = getattr(settings, "sms_shared_profile_id", None)
    if number and profile:
        return number, profile
    return route.number, route.messaging_profile_id


async def _send_owner_sms(settings, tenant, key, text):
    if not sms_sending_allowed(settings):
        return "disabled"
    route = tenant.owner_sms
    if not settings.owner_sms_enabled or not tenant.enabled or not route.enabled:
        return "disabled"
    body = sms_text(text, SUMMARY_SMS_LIMIT)
    if settings.owner_sms_dry_run:
        return "dry_run"
    from_number, profile = alert_sender(settings, route)
    if not settings.owner_sms_api_key or not (from_number and route.owner_number):
        return "held_configuration"
    if not settings.call_state_database_url:
        return "held_storage"
    if settings.tenants_file:
        try:
            from app.tenants.registry import load_tenant_registry

            current = await load_tenant_registry(settings).get(tenant.id)
            if not current or not current.enabled or current.owner_sms != route:
                return "held_configuration_changed"
        except Exception:
            return "held_configuration"
    store = OwnerSmsStore(settings.call_state_database_url.get_secret_value())
    parts = 1 if len(body) <= 160 else 2
    try:
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            claimed = await store.claim_outbound(tenant, key, body, parts)
        if claimed != "claimed":
            return claimed
    except Exception as exc:
        logger.warning("Owner SMS budget unavailable (%s)", type(exc).__name__)
        return "held_storage"
    payload = {"from": from_number, "to": route.owner_number, "text": body, "type": "SMS"}
    if profile:
        payload["messaging_profile_id"] = profile
    status, provider_id = "unknown", None
    try:
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            subscribed, _ = await store.contact(tenant)
        if not subscribed:
            await store.finish_outbound(tenant, key, "opted_out")
            return "opted_out"
        async with asyncio.timeout(3):
            async with AsyncClient(timeout=3, follow_redirects=False) as client:
                response = await client.post(
                    SMS_URL,
                    json=payload,
                    headers={
                        "Authorization": "Bearer " + settings.owner_sms_api_key.get_secret_value(),
                        "Idempotency-Key": hashlib.sha256(
                            f"{tenant.id}:{key}".encode()
                        ).hexdigest(),
                    },
                )
                if 200 <= response.status_code < 300:
                    candidate = response.json().get("data", {}).get("id")
                    if isinstance(candidate, str) and 0 < len(candidate) <= 128:
                        status, provider_id = "accepted", candidate
                elif 400 <= response.status_code < 500 and response.status_code != 408:
                    status = "failed"
    except Exception as exc:
        logger.warning("Owner SMS outcome uncertain (%s)", type(exc).__name__)
    try:
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            await store.finish_outbound(tenant, key, status, provider_id)
    except Exception as exc:
        logger.warning("Owner SMS outcome save failed (%s)", type(exc).__name__)
    return status


class SmsCallReporter:
    def __init__(self, tenant, settings):
        self.tenant, self.settings = tenant, settings
        # Included in the existing immutable report-audience fingerprint.
        self._to = tenant.owner_sms.owner_number
        self._sender = tenant.owner_sms.sms_number
        self._dry_run = settings.owner_sms_dry_run

    async def _recording_link(self, report) -> str | None:
        """A one-segment link to the call recording, when this call earns one.

        Nothing is created or sent while recording is switched off, so the
        owner never receives a link to audio that does not exist.
        """
        if not self.settings.recording_enabled or not wants_recording_link(report):
            return None
        base = (self.settings.public_base_url or "").rstrip("/")
        index = get_index() or index_for(self.settings)
        if not base or index is None:
            logger.info("Recording link skipped: no public base URL or store configured")
            return None
        ended = report.ended_at
        started = ended - timedelta(seconds=(report.billed_seconds or 0) + 5)
        try:
            async with asyncio.timeout(self.settings.call_state_timeout_seconds):
                link = await index.ensure_link(
                    self.tenant.id,
                    report.call_id,
                    from_number=report.caller_number,
                    to_number=report.called_number,
                    sip_call_id=getattr(report, "sip_call_id", None),
                    started_at=started,
                    ended_at=ended + timedelta(seconds=30),
                    ttl_seconds=self.settings.recording_link_ttl_seconds,
                )
        except Exception as exc:
            logger.warning("Recording link unavailable (%s)", type(exc).__name__)
            return None
        return f"{base}/r/{link.code}"

    async def report(self, report):
        if report.tenant_id != self.tenant.id:
            return "held_tenant"
        if not self.tenant.owner_sms.summaries:
            return "disabled"
        link = await self._recording_link(report)
        text = alert_sms(report, link) if link else summary_sms(report)
        status = await send_owner_sms(
            self.settings, self.tenant, "summary:" + report.call_id, text
        )
        report.delivery_status["sms"] = status
        if status == "accepted":
            try:
                async with asyncio.timeout(self.settings.call_state_timeout_seconds):
                    store = OwnerSmsStore(self.settings.call_state_database_url.get_secret_value())
                    await store.remember(self.tenant, report.call_id)
            except Exception as exc:
                logger.warning("Owner SMS context save failed (%s)", type(exc).__name__)
        return status
