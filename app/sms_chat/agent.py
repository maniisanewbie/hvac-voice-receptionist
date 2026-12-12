"""Conversational SMS agent for shop owners, over shared per-sender memory.

Order of work for every inbound text:

1. Record the inbound event (idempotent on the Telnyx event id). A replay
   stops here and never sends a second reply.
2. STOP/START keywords, before any model call and before the opt-out filter.
3. Opt-out and shop-pause filters.
4. Per-sender lock, then build context, call the model, cap the reply.
5. Send (or hold) and record the outbound event.

Nothing here promises a booking, dispatch or purchase, and no model output is
sent without passing the reply cap.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from app.core.phone import normalize_e164
from app.sms_chat.context import build_chat_context
from app.sms_chat.model import MAX_REPLY_CHARS, OfflineChatModel, chat_reply_text
from app.sms_chat.models import ChatResult
from app.sms_chat.send import message_key, send_chat_sms
from app.tenants.models import Tenant

logger = logging.getLogger(__name__)

STOP_WORDS = frozenset(
    {
        "STOP",
        "STOPALL",
        "STOP ALL",
        "UNSUBSCRIBE",
        "CANCEL",
        "END",
        "QUIT",
        "REVOKE",
        "OPT OUT",
        "OPTOUT",
        "OPT-OUT",
    }
)
START_WORDS = frozenset({"START", "UNSTOP"})
STOP_REPLY = "You are opted out of ServiceRing texts for this shop. Reply START to resume."
START_REPLY = "Texts resumed for this shop. Reply STOP to opt out."
HELP_REPLY = (
    "ServiceRing texts for your shop: job updates and answers from the shop. "
    "Reply STOP to opt out. Msg and data rates may apply."
)
FALLBACK_REPLY = (
    "I have your message and saved it to your thread. I cannot answer that from the "
    "shop record, so the shop will confirm."
)

ESCALATION_RE = re.compile(
    r"\b(complaint|complain|refund|lawyer|legal|sue|charged twice|overcharged|"
    r"gas smell|smell gas|carbon monoxide|smoke|burning|sparking|fire|injur)\w*",
    re.IGNORECASE,
)
ESCALATION_REPLY = (
    "I have saved this to the shop's messages so they can pick it up. If it is "
    "urgent or unsafe, please call the shop now. Reply STOP to opt out."
)
RATE_LIMIT_PER_HOUR = 12
KEYWORD_NOISE_RE = re.compile(r"[^A-Z0-9 ]+")


def normalise_keyword(body: str) -> str:
    """Fold "Stop!", "stop." and " STOP " to the same keyword as "STOP".

    Carriers and people both add punctuation. A compliance keyword that only
    matches the bare word is a compliance bug, so strip everything that is not
    a letter, digit or space and collapse the gaps.
    """
    return " ".join(KEYWORD_NOISE_RE.sub(" ", (body or "").upper()).split())

NAME_RE = re.compile(
    r"\b(?:my name is|name is|this is)\s+([a-z][a-z' -]{0,58}?)"
    r"(?=\s+(?:and|but|my|i)\b|[.,;!?\n]|$)",
    re.IGNORECASE,
)
ADDRESS_RE = re.compile(
    r"\b(?:service address is|my address is|address is)\s+([0-9][^.\n]{3,179})",
    re.IGNORECASE,
)

SendFn = Callable[[Tenant, str, str, str], Awaitable[str]]


class MemoryStore(Protocol):
    async def contact(self, tenant_id: str, phone: str) -> Any: ...
    async def upsert_contact(self, tenant_id: str, phone: str, role: str) -> Any: ...
    async def update_facts(self, tenant_id: str, phone: str, facts: dict[str, str]) -> Any: ...
    async def set_opted_out(self, tenant_id: str, phone: str, opted_out: bool) -> None: ...
    async def add_event(
        self,
        tenant_id: str,
        phone: str,
        event_id: str,
        kind: str,
        channel: str,
        payload: dict[str, Any],
        occurred_at: datetime | None = None,
    ) -> bool: ...
    async def timeline(self, tenant_id: str, phone: str, limit: int = 100) -> list[Any]: ...
    async def requests(self, tenant_id: str, **kwargs: Any) -> list[Any]: ...
    async def is_paused(self, tenant_id: str) -> bool: ...


def extract_facts(text: str) -> dict[str, str]:
    facts: dict[str, str] = {}
    name = NAME_RE.search(text)
    if name:
        facts["name"] = " ".join(name.group(1).split()).strip(" .")
    address = ADDRESS_RE.search(text)
    if address:
        facts["service_address"] = " ".join(address.group(1).split()).strip(" .")
    return {key: value for key, value in facts.items() if value}


def _outbound_event_id(event_id: str) -> str:
    return "out:" + hashlib.sha256(event_id.encode()).hexdigest()[:32]


def _reported(no_reply_status: str, reply: str, delivered: str) -> str:
    """Say what actually happened to the reply, not what was attempted."""
    if not reply:
        return no_reply_status
    return "replied" if delivered == "accepted" else delivered


class SmsChatAgent:
    def __init__(
        self,
        settings: Any,
        store: MemoryStore,
        *,
        model: Any = None,
        send: SendFn | None = None,
        memory_admin: Any = None,
        consent: Any = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.model = model or OfflineChatModel()
        self.send = send
        self.memory_admin = memory_admin
        self.consent = consent
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    # -- settings -----------------------------------------------------------
    @property
    def auto_reply(self) -> bool:
        return bool(getattr(self.settings, "sms_chat_auto_reply", False))

    @property
    def dry_run(self) -> bool:
        return bool(getattr(self.settings, "sms_chat_dry_run", True))

    @property
    def timeout(self) -> float:
        return float(getattr(self.settings, "sms_chat_timeout_seconds", 8.0))

    @property
    def max_reply(self) -> int:
        return int(getattr(self.settings, "sms_chat_max_reply_chars", MAX_REPLY_CHARS))

    @property
    def max_context(self) -> int:
        return int(getattr(self.settings, "sms_chat_context_max_chars", 4000))

    # -- concurrency --------------------------------------------------------
    def _lock(self, tenant_id: str, phone: str) -> asyncio.Lock:
        key = (tenant_id, phone)
        lock = self._locks.get(key)
        if lock is None:
            if len(self._locks) > 512:
                for existing, candidate in list(self._locks.items()):
                    if not candidate.locked():
                        self._locks.pop(existing, None)
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    # -- main entry point ---------------------------------------------------
    async def handle(
        self,
        tenant: Tenant,
        *,
        sender: str,
        text: str,
        event_id: str,
        occurred_at: datetime | None = None,
        channel: str = "sms",
    ) -> ChatResult:
        phone = normalize_e164(sender, allow_missing_plus=True)
        body = (text or "").strip()
        if phone is None or not body:
            return ChatResult(status="ignored")
        if not 0 < len(event_id) <= 128:
            raise ValueError("Event id must be 1-128 characters")

        async with self._lock(tenant.id, phone):
            first = await self.store.add_event(
                tenant.id,
                phone,
                event_id,
                "message",
                channel,
                {
                    "direction": "inbound",
                    "from": phone,
                    "to": tenant.owner_sms.sms_number,
                    "text": body,
                },
                occurred_at or datetime.now(UTC),
            )
            if not first:
                return ChatResult(status="duplicate", duplicate=True)
            return await self._process(tenant, phone, body, event_id)

    async def process(
        self,
        tenant: Tenant,
        *,
        sender: str,
        text: str,
        event_id: str,
        occurred_at: datetime | None = None,
    ) -> ChatResult:
        """Answer an inbound text whose row is already stored (webhook path)."""
        phone = normalize_e164(sender, allow_missing_plus=True)
        body = (text or "").strip()
        if phone is None or not body:
            return ChatResult(status="ignored")
        async with self._lock(tenant.id, phone):
            return await self._process(tenant, phone, body, event_id)

    async def _process(self, tenant: Tenant, phone: str, body: str, event_id: str) -> ChatResult:
        keyword = normalise_keyword(body)
        if keyword in STOP_WORDS:
            contact = await self.store.contact(tenant.id, phone)
            already = bool(contact and contact.opted_out)
            await self.store.set_opted_out(tenant.id, phone, True)
            await self._consent(tenant.id, phone, "stop")
            reply = "" if already else STOP_REPLY
            delivered = ""
            if reply:
                delivered = await self._deliver(tenant, phone, reply, event_id)
            return ChatResult(
                reply=reply,
                status=_reported("opted_out", reply, delivered),
                opted_out=True,
            )
        if keyword in START_WORDS:
            await self.store.set_opted_out(tenant.id, phone, False)
            await self._consent(tenant.id, phone, "start")
            delivered = await self._deliver(tenant, phone, START_REPLY, event_id)
            return ChatResult(
                reply=START_REPLY,
                status=_reported("ignored", START_REPLY, delivered),
                opted_out=False,
            )

        contact = await self.store.contact(tenant.id, phone)
        if contact is not None and contact.opted_out:
            return ChatResult(status="opted_out", opted_out=True)
        if await self.store.is_paused(tenant.id):
            return ChatResult(status="ignored")

        if keyword in {"HELP", "INFO"}:
            await self._consent(tenant.id, phone, "help")
            status = await self._deliver(tenant, phone, HELP_REPLY, event_id)
            return ChatResult(
                reply=HELP_REPLY, status="replied" if status == "accepted" else status
            )

        if await self._over_rate_limit(tenant, phone):
            return ChatResult(status="ignored")

        await self._remember(tenant, phone, body)
        if ESCALATION_RE.search(body):
            status = await self._deliver(tenant, phone, ESCALATION_REPLY, event_id)
            return ChatResult(
                reply=ESCALATION_REPLY,
                status="replied" if status == "accepted" else status,
            )
        reply = await self._reply(tenant, phone, body)
        status = await self._deliver(tenant, phone, reply, event_id)
        return ChatResult(
            reply=reply,
            status="replied" if status == "accepted" else status,
            model=getattr(self.model, "name", "offline"),
        )

    # -- steps --------------------------------------------------------------
    async def _consent(self, tenant_id: str, phone: str, event: str) -> None:
        if self.consent is None:
            return
        try:
            await self.consent.record(tenant_id, phone, event)
        except Exception as exc:  # consent bookkeeping must not block the reply
            logger.warning("Consent ledger write failed (%s)", type(exc).__name__)

    async def _over_rate_limit(self, tenant: Tenant, phone: str) -> bool:
        events = await self.store.timeline(tenant.id, phone, limit=200)
        cutoff = datetime.now(UTC) - timedelta(hours=1)
        recent = [
            event
            for event in events
            if event.kind == "message"
            and event.payload.get("direction") == "inbound"
            and event.occurred_at >= cutoff
        ]
        return len(recent) > RATE_LIMIT_PER_HOUR

    async def _remember(self, tenant: Tenant, phone: str, body: str) -> None:
        # The shop owner texting their own number is not a customer. Labelling them
        # one here would show up in the admin page and in any owner-only decision
        # that reads the stored role.
        owner = normalize_e164(tenant.owner_sms.owner_number or "", allow_missing_plus=True)
        await self.store.upsert_contact(
            tenant.id, phone, "owner" if owner and owner == phone else "customer"
        )
        facts = extract_facts(body)
        if facts:
            try:
                await self.store.update_facts(tenant.id, phone, facts)
            except Exception as exc:  # memory enrichment never blocks a reply
                logger.warning("SMS fact store failed (%s)", type(exc).__name__)

    async def _reply(self, tenant: Tenant, phone: str, body: str) -> str:
        overrides: dict[str, str] = {}
        if self.memory_admin is not None:
            try:
                memory = await self.memory_admin.shop_memory(tenant.id)
                overrides = dict(memory.fields)
            except Exception as exc:
                logger.warning("Shop memory unavailable (%s)", type(exc).__name__)
        contact = await self.store.contact(tenant.id, phone)
        events = await self.store.timeline(tenant.id, phone, limit=40)
        all_requests = await self.store.requests(tenant.id, limit=50)
        requests = [item for item in all_requests if item.phone == phone]
        context = build_chat_context(
            tenant,
            sender=phone,
            shop=overrides,
            contact=contact,
            events=events,
            requests=requests,
            max_chars=self.max_context,
        )
        try:
            async with asyncio.timeout(self.timeout):
                answer = (await self.model.reply(context, body)).strip()
        except Exception as exc:
            logger.warning("SMS chat model failed (%s)", type(exc).__name__)
            return FALLBACK_REPLY
        if not answer:
            return FALLBACK_REPLY
        return chat_reply_text(answer, self.max_reply, missing=FALLBACK_REPLY)

    async def _deliver(self, tenant: Tenant, phone: str, reply: str, event_id: str) -> str:
        status = "dry_run"
        key = message_key(_outbound_event_id(event_id))
        provider_id = ""
        if self.auto_reply and not self.dry_run and self.send is None:
            status, provider_id = await send_chat_sms(self.settings, tenant, phone, reply, key)
        elif self.auto_reply and not self.dry_run:
            try:
                status = await self.send(tenant, phone, reply, key)
            except Exception as exc:
                logger.warning("SMS chat send failed (%s)", type(exc).__name__)
                status = "failed"
        await self.store.add_event(
            tenant.id,
            phone,
            _outbound_event_id(event_id),
            "message",
            "sms",
            {
                "direction": "outbound",
                "from": tenant.owner_sms.sms_number,
                "to": phone,
                "text": reply,
                "status": status,
                "provider_id": provider_id,
            },
        )
        # A second attempt reuses the same outbound row, so add_event reports a
        # duplicate and leaves the old status in place. Record what this attempt
        # actually did, or the page keeps showing "failed" for a reply that went
        # out.
        setter = getattr(self.store, "set_event_status", None)
        if setter is not None:
            try:
                await setter(tenant.id, _outbound_event_id(event_id), status)
            except Exception as exc:  # the reply matters more than the label
                logger.warning("Outbound status update failed (%s)", type(exc).__name__)
        return status
