"""Customer-facing status texts: one segment each, gated before they send.

Every body here is built to the format research (files.instinct.com, "How the
texts should read"): shop name first, plain sentences, no emoji, no degree
sign, GSM-safe ASCII, one segment. Nothing says booked until the shop has
actually put the job on its calendar.

The gates live in `notify` and run in one order: shop enabled, opt-out, quiet
hours for texts the shop starts, the per-shop daily cap, the reply switch, dry
run, then the send. Every attempt, refused or sent, is written against the
customer record and the job, with the reason.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from httpx import AsyncClient

from app.core.sms_switch import sms_sending_allowed
from app.reporting.sms_text import sms_text
from app.tenants.models import Tenant
from app.unified_sms.models import Contact, StaffRequest
from app.unified_sms.store import ContactMemoryStore

logger = logging.getLogger(__name__)
SMS_URL = "https://api.telnyx.com/v2/messages"

ONE_SEGMENT = 160
DAILY_CUSTOMER_TEXTS = 20
QUIET_START_HOUR = 8
QUIET_END_HOUR = 21
# GSM-7 extended table: these cost two slots each.
_EXTENDED = set("^{}\\[~]|€")
_REPLACEMENTS = {
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2013": "-",
    "\u2014": "-",
    "\u2026": "...",
    "\u00b0": "",
    "\u00a0": " ",
    "\u2192": "->",
}


def sender_for(settings: Any, tenant: Tenant) -> tuple[str | None, str | None]:
    """The number and messaging profile this shop's texts go out on.

    The deployment's shared pair wins when it is complete, for the reason the
    owner alert uses it (`app/reporting/sms.py`): the carriers approved that
    line, and a shop's own record cannot carry a shared profile, because two
    shops may not share one and a profile only accepts senders it owns. Without
    a complete pair the shop's own texting number is used, which falls back to
    the number its phone rings on. A half-configured pair never sends.
    """
    number = getattr(settings, "sms_shared_number", None)
    profile = getattr(settings, "sms_shared_profile_id", None)
    if number and profile:
        return number, profile
    return tenant.owner_sms.sms_number, tenant.owner_sms.messaging_profile_id


def gsm_safe(value: str, limit: int | None = None) -> str:
    """Straight ASCII that a single GSM-7 segment can carry."""
    text = value or ""
    for bad, good in _REPLACEMENTS.items():
        text = text.replace(bad, good)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = "".join(char for char in text if char.isprintable() or char == " ")
    text = " ".join(text.split())
    if limit is not None and len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text


def slots(text: str) -> int:
    """GSM-7 slots: extended characters cost two."""
    return sum(2 if char in _EXTENDED else 1 for char in text)


def segments(text: str) -> int:
    count = slots(text)
    if count <= ONE_SEGMENT:
        return 1
    return 1 + -(-(count - ONE_SEGMENT) // 153)


def fits_one_segment(text: str) -> bool:
    return slots(text) <= ONE_SEGMENT


def _shop(tenant: Tenant, limit: int = 24) -> str:
    return gsm_safe(tenant.business.name, limit)


def _first_name(contact: Contact | None) -> str:
    name = (contact.facts.get("name") if contact else "") or ""
    return gsm_safe(name.split()[0], 18) if name.strip() else ""


def window_text(
    value: datetime | None,
    tenant: Tenant,
    until: datetime | None = None,
) -> str:
    """Arrival window, 12-hour, am/pm, shop-local: '9-11am'."""
    if value is None:
        return ""
    local = value.astimezone(ZoneInfo(tenant.business.timezone))
    end = (until or value + timedelta(hours=2)).astimezone(ZoneInfo(tenant.business.timezone))
    def stamp(moment):
        hour = moment.hour % 12 or 12
        return f"{hour}{moment.strftime('%M') if moment.minute else ''}"
    suffix = "am" if local.hour < 12 else "pm"
    end_suffix = "am" if end.hour < 12 else "pm"
    if suffix == end_suffix:
        return f"{stamp(local)}-{stamp(end)}{suffix}"
    return f"{stamp(local)}{suffix}-{stamp(end)}{end_suffix}"


def day_text(value: datetime | None, tenant: Tenant) -> str:
    if value is None:
        return ""
    local = value.astimezone(ZoneInfo(tenant.business.timezone))
    return local.strftime("%a %b ") + str(local.day)


def _street(address: str | None) -> str:
    """Street only: the first comma-separated part."""
    value = gsm_safe(address or "", 40)
    return value.split(",")[0].strip()


def _call_number(tenant: Tenant) -> str:
    number = tenant.owner_sms.number or ""
    digits = re.sub(r"\D", "", number)
    if len(digits) == 11 and digits.startswith("1"):
        return f"({digits[1:4]}) {digits[4:7]}-{digits[7:]}"
    return number or "the shop"


def request_received(
    tenant: Tenant, contact: Contact | None, request: StaffRequest, *, what: str = ""
) -> str:
    """What the customer hears the moment the shop has their request.

    It says request, never booked: the shop has not scheduled anything yet.
    """
    name = _first_name(contact)
    greeting = f"Hi {name}, " if name else ""
    issue = next(
        (
            value.strip()
            for value in (
                what,
                contact.facts.get("issue") if contact else "",
                getattr(request, "description", ""),
            )
            if value and value.strip()
        ),
        "",
    )
    issue = re.sub(r"^(?:my|our|the)\s+", "", issue, flags=re.IGNORECASE).rstrip(".!?")
    window = window_text(request.booked_for, tenant, request.booked_until)
    # A time the caller asked for is named as asked for: listing it beside the
    # request reads as an appointment the shop has not made yet.
    asked = f"you asked for {day_text(request.booked_for, tenant)}, {window}" if window else ""
    street = _street(contact.facts.get("service_address") if contact else "")
    for issue_width, street_width in ((40, 30), (28, 22), (18, 0), (12, 0)):
        parts = [gsm_safe(issue, issue_width)] if issue else []
        if asked:
            parts.append(asked)
        if street and street_width:
            parts.append(gsm_safe(street, street_width))
        detail = ": " + ", ".join(parts) if parts else ""
        body = (
            f"{greeting}{_shop(tenant)}. Request received{detail}. "
            "A tech will text before arriving. Reply to change."
        )
        text = gsm_safe(body)
        if fits_one_segment(text):
            return text
    return gsm_safe(body, 159)


def confirmed(tenant: Tenant, contact: Contact | None, request: StaffRequest) -> str:
    """Only after the shop accepted the job. This one may say booked."""
    window = window_text(request.booked_for, tenant, request.booked_until)
    street = _street(contact.facts.get("service_address") if contact else "")
    if window:
        when = f"you're booked for {day_text(request.booked_for, tenant)}, {window}"
        arrival = "The tech will text before arriving. "
    else:
        # Without a window the next text carries the arrival window, so the
        # "tech will text" line would say the same thing twice.
        when = "you're booked. We will text your arrival window"
        arrival = ""
    where = f" at {street}" if street else ""
    body = (
        f"{_shop(tenant)}: {when}{where}. {arrival}"
        f"To change it, reply here or call {_call_number(tenant)}."
    )
    return _fit(body, tenant, contact, request)


def accepted_no_time(tenant: Tenant, contact: Contact | None, request: StaffRequest) -> str:
    """Accepted, but the shop has not set a time yet. No window is promised."""
    street = _street(contact.facts.get("service_address") if contact else "")
    where = f" at {street}" if street else ""
    body = (
        f"{_shop(tenant)}: we have your job{where} in the schedule. "
        f"We will text your arrival window shortly. Reply to change."
    )
    return _fit(body, tenant, contact, request)


def declined(tenant: Tenant, contact: Contact | None, request: StaffRequest) -> str:
    street = _street(contact.facts.get("service_address") if contact else "")
    where = f" at {street}" if street else ""
    body = (
        f"{_shop(tenant)}: sorry, we cannot take that job{where} right now. "
        f"Call us on {_call_number(tenant)} and we will find another slot."
    )
    return _fit(body, tenant, contact, request)


def cancelled(tenant: Tenant, contact: Contact | None, request: StaffRequest) -> str:
    street = _street(contact.facts.get("service_address") if contact else "")
    where = f" at {street}" if street else ""
    body = (
        f"{_shop(tenant)}: your request{where} has been cancelled. "
        f"Call {_call_number(tenant)} if you want to rebook."
    )
    return _fit(body, tenant, contact, request)


def _fit(body: str, tenant: Tenant, contact: Contact | None, request: StaffRequest) -> str:
    """Trim optional detail until the body is one GSM-7 segment."""
    text = gsm_safe(body)
    if fits_one_segment(text):
        return text
    text = gsm_safe(confirmed(tenant, None, request) if "booked" in body else body)
    if fits_one_segment(text):
        return text
    return gsm_safe(text, 159)


def quiet_hours(tenant: Tenant, now: datetime) -> bool:
    local = now.astimezone(ZoneInfo(tenant.business.timezone))
    return not QUIET_START_HOUR <= local.hour < QUIET_END_HOUR


async def send_sms(
    settings: Any,
    tenant: Tenant,
    store: ContactMemoryStore,
    to_number: str,
    text: str,
    *,
    message_key: str,
    allow_paused: bool = False,
) -> tuple[str, str | None]:
    """Post one SMS through the shop's own credentials. No gate logic here."""
    from app.unified_sms.store import InMemoryContactMemoryStore

    if not sms_sending_allowed(settings):
        return "disabled", None
    route = tenant.owner_sms
    if not settings.unified_sms_enabled or not tenant.enabled or not route.enabled:
        return "disabled", None
    if settings.unified_sms_dry_run:
        return "dry_run", None
    number, profile = sender_for(settings, tenant)
    if not settings.unified_sms_api_key or not number:
        return "held_configuration", None
    if isinstance(store, InMemoryContactMemoryStore) and not (
        settings.unified_sms_allow_ephemeral and settings.unified_sms_dry_run
    ):
        return "held_storage", None
    if not allow_paused and await store.is_paused(tenant.id):
        return "disabled", None
    contact = await store.contact(tenant.id, to_number)
    if contact is not None and contact.opted_out:
        return "opted_out", None
    body = sms_text(text, 306)
    parts = 1 if len(body) <= 160 else 2
    claimed = await store.claim_outbound(tenant.id, message_key, to_number, body, parts)
    if claimed != "claimed":
        return claimed, None
    # The texting line, never the number the shop's phone rings on: a shop with
    # a toll-free text number and a local voice number must not text its
    # customers from the voice line.
    payload: dict[str, Any] = {
        "from": number,
        "to": to_number,
        "text": body,
        "type": "SMS",
    }
    if profile:
        payload["messaging_profile_id"] = profile
    status, provider_id = "unknown", None
    try:
        async with asyncio.timeout(3):
            async with AsyncClient(timeout=3, follow_redirects=False) as client:
                response = await client.post(
                    SMS_URL,
                    json=payload,
                    headers={
                        "Authorization": "Bearer "
                        + settings.unified_sms_api_key.get_secret_value(),
                        "Idempotency-Key": hashlib.sha256(
                            f"{tenant.id}:{message_key}".encode()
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
        logger.warning("Customer SMS outcome uncertain (%s)", type(exc).__name__)
    await store.finish_outbound(tenant.id, message_key, status, provider_id)
    return status, provider_id


async def notify(
    settings: Any,
    tenant: Tenant,
    store: ContactMemoryStore,
    request: StaffRequest,
    contact: Contact | None,
    kind: str,
    *,
    now: datetime,
    body: str,
    inbound_reply: bool = False,
) -> str:
    """Send one status text to a customer, or record why it did not go."""
    reason = ""
    if not sms_sending_allowed(settings):
        reason = "sms_off"
    elif not settings.unified_sms_enabled or not tenant.enabled or not tenant.owner_sms.enabled:
        reason = "shop_disabled"
    elif contact is not None and contact.opted_out:
        reason = "opted_out"
    elif not inbound_reply and quiet_hours(tenant, now):
        reason = "held_quiet_hours"
    elif await store.customer_texts_since(tenant.id, now - timedelta(days=1)) >= (
        DAILY_CUSTOMER_TEXTS
    ):
        reason = "held_daily_cap"
    elif not settings.unified_sms_auto_reply:
        reason = "reply_switch_off"
    elif settings.unified_sms_dry_run:
        reason = "dry_run"
    status, _provider_id = ("dry_run" if reason == "dry_run" else "held", None)
    if not reason:
        status, _provider_id = await send_sms(
            settings,
            tenant,
            store,
            request.phone,
            body,
            message_key=f"customer:{kind}:{request.request_id}",
        )
        if status not in {"accepted", "dry_run"}:
            reason = status
    await store.add_event(
        tenant.id,
        request.phone,
        f"customer-text:{kind}:{request.request_id}:{now.timestamp():.0f}",
        "message",
        "sms",
        {
            "direction": "outbound",
            "from": sender_for(settings, tenant)[0],
            "to": request.phone,
            "text": body,
            "status": status,
            "reason": reason or None,
            "kind": kind,
            "request_id": request.request_id,
            "ref": request.ref,
        },
        now,
    )
    return reason or status


def outcome_text(outcome: str) -> str:
    """What is known about the customer notification, separate from the job."""
    return {
        "accepted": "The customer text was submitted. Delivery is not confirmed.",
        "failed": "The carrier rejected the customer text. It was not sent.",
        "dry_run": "Test mode, not sent.",
        "held_quiet_hours": "Not sent during quiet hours. It was not scheduled to retry.",
        "reply_switch_off": "Customer texts are switched off. No text was sent.",
        "shop_disabled": "Texting is off for this shop. No text was sent.",
        "disabled": "Texting is disabled or paused. No text was sent.",
        "held_daily_cap": "Daily customer text cap reached. No text was sent.",
        "held_budget": "Texting budget reached. No text was sent.",
        "sms_off": "Texting is switched off. No text was sent.",
        "opted_out": "The customer opted out. No text was sent.",
        "held_configuration": "Texting is not configured. No text was sent.",
        "held_storage": "Safe text tracking is unavailable. No text was sent.",
        "held_configuration_changed": (
            "Duplicate protection blocked a new text. Check the earlier attempt."
        ),
        "duplicate": "Duplicate protection blocked a new text. Check the earlier attempt.",
    }.get(outcome, "Customer text outcome unknown. Check the message log before retrying.")


def body_for(kind: str, tenant: Tenant, contact: Contact | None, request: StaffRequest) -> str:
    if kind == "received":
        return request_received(tenant, contact, request)
    if kind == "confirmed":
        if request.booked_for is None:
            return accepted_no_time(tenant, contact, request)
        return confirmed(tenant, contact, request)
    if kind == "declined":
        return declined(tenant, contact, request)
    if kind == "cancelled":
        return cancelled(tenant, contact, request)
    raise ValueError(f"Unknown customer text kind: {kind}")


def is_quiet(tenant: Tenant, now: datetime) -> bool:
    return quiet_hours(tenant, now)


def utc_now() -> datetime:
    return datetime.now(UTC)
