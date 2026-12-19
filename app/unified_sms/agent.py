"""Deterministic unified SMS agent over shared per-contact memory.

The agent never promises a booking, dispatch, purchase, or live send. It turns
voice/SMS intake into staff-review requests and keeps owner controls separate
from customer messages.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from app.calls.trial import tenant_trial_usage_seconds
from app.core.phone import normalize_e164
from app.reporting.report import CallReport
from app.reporting.sms_text import sms_text
from app.sms_chat.agent import normalise_keyword
from app.tenants.models import Tenant
from app.unified_sms import customer_texts, owner_chat
from app.unified_sms.models import Contact, StaffRequest, utc_now
from app.unified_sms.store import ContactMemoryStore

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
OWNER_COMMAND_RE = re.compile(
    r"^(?:pause|resume|pending|summary\b|done\b|draft\b|confirm\b|help$)", re.IGNORECASE
)
EMERGENCY_RE = re.compile(
    r"\b(?:gas smell|smell gas|carbon monoxide|smoke|burning|sparking|fire)\b", re.IGNORECASE
)
NAME_RE = re.compile(
    r"\b(?:my name is|name is|this is|i am|i'm)\s+([a-z][a-z' -]{0,58})",
    re.IGNORECASE,
)
ADDRESS_RE = re.compile(
    r"\b(?:address is|service address is|address|located at|at)\s+"
    r"([0-9][^.\n]{3,179}?)"
    r"(?=\s*,?\s*(?:callback|call me|reach me|time|available|preferred|"
    r"tomorrow|today|tonight|morning|afternoon|evening)\b|[.]|$)",
    re.IGNORECASE,
)
# A number the sender offers as where to call them back. This is the customer
# path: it must survive being said in a sentence ("call me back at ...", "my
# number is ..."), not only as a command.
CALLBACK_RE = re.compile(
    r"\b(?:callback(?:\s+number)?(?:\s+is)?|call\s+me(?:\s+back)?(?:\s+at|\s+on)?|"
    r"reach\s+me(?:\s+at|\s+on)?|my\s+(?:number|callback)\s+is)\s*"
    r"(\+?\(?[0-9][0-9 ()-]{6,24}[0-9])",
    re.IGNORECASE,
)
DRAFT_RE = re.compile(
    r"^draft\s+text\s+(\+?[0-9][0-9 ()-]{6,24})\s*:\s*(.+)$", re.IGNORECASE | re.DOTALL
)
CONFIRM_RE = re.compile(r"^confirm\s+([A-Za-z0-9]{4,12})$", re.IGNORECASE)
DONE_RE = re.compile(r"^done\s+(?:REQ-)?([A-Za-z0-9-]{4,64})$", re.IGNORECASE)
NOTE_RE = re.compile(
    r"^note\s+(?:for\s+|on\s+)?([^:]{2,60}):\s*(.{1,500})$", re.IGNORECASE | re.DOTALL
)
# The owner command "callback <who or number>" is a different shape; it must not
# shadow the customer extractor above.
OWNER_CALLBACK_RE = re.compile(r"^(?:call\s*back|callback)\s+(.{2,60})$", re.IGNORECASE)
STATUS_RE = re.compile(
    r"^(accept|approve|ok|yes|decline|reject|no|cancel)\s+(?:REQ-?)?([A-Za-z0-9-]{2,64})$",
    re.IGNORECASE,
)
STATUS_WORDS = {
    "accept": "confirmed",
    "approve": "confirmed",
    "ok": "confirmed",
    "yes": "confirmed",
    "decline": "declined",
    "reject": "declined",
    "no": "declined",
    "cancel": "cancelled",
}
HVAC_WORDS = frozenset(
    {
        "ac",
        "air",
        "furnace",
        "heat",
        "heater",
        "cooling",
        "hvac",
        "thermostat",
        "boiler",
        "pump",
        "filter",
        "duct",
        "refrigerant",
        "compressor",
    }
)


class UnifiedSmsResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str
    reply: str | None = None
    request_id: str | None = None
    request_ref: str | None = None
    duplicate: bool = False
    skipped: str | None = None
    send_status: str | None = None


class OwnerQuestionModel(Protocol):
    async def answer(self, question: str, context: str) -> str: ...


def short_who(request: StaffRequest, contact: Contact | None = None) -> str:
    """First name for an owner reply line, or the number."""
    name = (contact.facts.get("name") if contact else "") or ""
    if name.strip():
        return name.split()[0][:18]
    return request.phone


def _title_name(value: str) -> str:
    words = re.split(r"\s+", value.strip())[:4]
    return " ".join(word[:1].upper() + word[1:] for word in words if word)[:80]


def _extract_name(text: str, *, expect_name: bool) -> str | None:
    match = NAME_RE.search(text)
    if match:
        value = match.group(1)
        value = re.split(
            r"\s+(?:and|but|because|at|on|for|my|the)\s+", value, maxsplit=1, flags=re.IGNORECASE
        )[0]
        return _title_name(value)
    stripped = text.strip()
    words = stripped.split()
    if (
        expect_name
        and 1 <= len(words) <= 4
        and len(stripped) <= 60
        and not any(word.casefold().strip(".,") in HVAC_WORDS for word in words)
        and not re.search(r"[0-9?]", stripped)
    ):
        return _title_name(stripped)
    return None


def _extract_address(text: str, *, expect_address: bool) -> str | None:
    match = ADDRESS_RE.search(text)
    if match:
        return match.group(1).strip().rstrip(",")[:200]
    stripped = text.strip()
    if expect_address and 5 <= len(stripped) <= 200 and re.search(r"[0-9]", stripped):
        return stripped
    return None


def _extract_callback(text: str, *, country_prefix: str | None = None) -> str | None:
    """The number the sender asks to be called on, if they gave one.

    A US sender writes a ten-digit number ("(555) 010-7788") and normalize_e164
    only accepts a bare number at eleven digits or more, so a ten-digit number
    from a +1 line takes that line's country code.
    """
    match = CALLBACK_RE.search(text)
    if not match:
        return None
    raw = match.group(1)
    number = normalize_e164(raw, allow_missing_plus=True)
    if number:
        return number
    digits = re.sub(r"\D", "", raw)
    if country_prefix and len(digits) == 10:
        return normalize_e164(f"{country_prefix}{digits}")
    return None


def _request_description(contact: Contact, fallback: str) -> str:
    facts = contact.facts
    parts = [
        f"Name: {facts['name']}" if facts.get("name") else "Name: not given",
        f"Callback: {facts.get('callback_phone') or contact.phone} (unverified)",
        f"Address: {facts['service_address']}"
        if facts.get("service_address")
        else "Address: not given",
        f"Issue: {facts.get('issue') or fallback}",
    ]
    if facts.get("system_type"):
        parts.append(f"System: {facts['system_type']}")
    return "; ".join(parts)


def _request_line(request: StaffRequest) -> str:
    return f"Ref {request.ref}: {sms_text(request.description, 90)} ({request.status})"


def _today_window(tenant: Tenant, now: datetime) -> tuple[datetime, datetime]:
    local = now.astimezone(ZoneInfo(tenant.business.timezone))
    start = datetime.combine(local.date(), datetime.min.time(), tzinfo=local.tzinfo)
    end = start + timedelta(days=1)
    return start.astimezone(UTC), end.astimezone(UTC)


class UnifiedSmsAgent:
    def __init__(
        self,
        settings,
        store: ContactMemoryStore,
        *,
        model_client: OwnerQuestionModel | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.model_client = model_client

    async def handle_message(
        self,
        tenant: Tenant,
        *,
        source: str,
        destination: str,
        text: str,
        external_id: str,
        occurred_at: datetime | None = None,
        channel: str = "sms",
    ) -> UnifiedSmsResult:
        source = normalize_e164(source, allow_missing_plus=True) or source.strip()
        destination = normalize_e164(destination, allow_missing_plus=True) or destination.strip()
        if not text.strip():
            return UnifiedSmsResult(role="customer", skipped="empty")
        text = text.strip()[:1600]
        role = (
            "owner"
            if tenant.owner_sms.owner_number and source == tenant.owner_sms.owner_number
            else "customer"
        )
        contact = await self.store.upsert_contact(tenant.id, source, role)
        added = await self.store.add_event(
            tenant.id,
            source,
            external_id,
            "message",
            channel,
            {
                "direction": "inbound",
                "from": source,
                "to": destination,
                "text": text,
                "role": role,
            },
            occurred_at,
        )
        if not added:
            return UnifiedSmsResult(role=role, duplicate=True, skipped="duplicate")
        if role == "owner":
            result = await self._handle_owner(tenant, contact, text, external_id, occurred_at)
        else:
            result = await self._handle_customer(tenant, contact, text, external_id, occurred_at)
        if result.reply is not None:
            result.send_status = await self._deliver_reply(
                tenant,
                contact,
                result.reply,
                message_key=f"reply:{external_id}",
                event_id=f"reply:{external_id}",
                request=(
                    await self.store.request_by_ref(tenant.id, result.request_ref)
                    if result.request_ref
                    else None
                ),
                kind="received" if result.request_ref else None,
            )
        return result

    async def _handle_customer(
        self,
        tenant: Tenant,
        contact: Contact,
        text: str,
        external_id: str,
        occurred_at: datetime | None,
    ) -> UnifiedSmsResult:
        keyword = normalise_keyword(text)
        if keyword in STOP_WORDS:
            await self.store.set_opted_out(tenant.id, contact.phone, True)
            return UnifiedSmsResult(role="customer", skipped="opted_out")
        if keyword in START_WORDS:
            await self.store.set_opted_out(tenant.id, contact.phone, False)
            return UnifiedSmsResult(role="customer", reply="Messages resumed for this test shop.")
        if OWNER_COMMAND_RE.match(text.strip()):
            return UnifiedSmsResult(
                role="customer", reply="Only the shop owner can use that control."
            )
        if contact.opted_out:
            return UnifiedSmsResult(role="customer", skipped="opted_out")

        if await self.store.is_paused(tenant.id):
            request, _ = await self.store.ensure_request(
                tenant.id,
                contact.phone,
                _request_description(contact, text),
                urgency="urgent" if EMERGENCY_RE.search(text) else "routine",
                source="sms",
                external_id=f"paused:{external_id}",
            )
            return UnifiedSmsResult(
                role="customer",
                reply="Customer auto-replies are paused for staff review. Your message is saved.",
                request_id=request.request_id,
                request_ref=request.ref,
            )

        emergency = bool(EMERGENCY_RE.search(text))
        expect_name = not contact.facts.get("name")
        expect_address = not contact.facts.get("service_address")
        # The sender's own line is the callback only until they name another
        # one; a number given in an earlier message must survive the next.
        facts: dict[str, str] = {}
        if not contact.facts.get("callback_phone"):
            facts["callback_phone"] = contact.phone
        name = _extract_name(text, expect_name=expect_name)
        if name:
            facts["name"] = name
        address = _extract_address(text, expect_address=expect_address)
        if address:
            facts["service_address"] = address
        callback = _extract_callback(
            text, country_prefix="+1" if contact.phone.startswith("+1") else None
        )
        if callback:
            facts["callback_phone"] = callback
        if emergency:
            facts["urgency"] = "emergency"
            facts["issue"] = text
        elif not contact.facts.get("issue"):
            words = {word.strip(".,!?").casefold() for word in text.split()}
            if words & HVAC_WORDS or not (name or address):
                facts["issue"] = text
        await self.store.update_facts(tenant.id, contact.phone, facts)
        contact = await self.store.contact(tenant.id, contact.phone) or contact.model_copy(
            update={"facts": {**contact.facts, **facts}}
        )

        missing = []
        if not contact.facts.get("issue"):
            missing.append("issue")
        if not contact.facts.get("name"):
            missing.append("name")
        if not contact.facts.get("service_address"):
            missing.append("service_address")
        if emergency:
            missing = []
        if missing:
            question = {
                "issue": "What HVAC problem can I help with?",
                "name": "What is your name?",
                "service_address": "What is the service address?",
            }[missing[0]]
            return UnifiedSmsResult(role="customer", reply=question)

        urgency = (
            "emergency" if emergency or contact.facts.get("urgency") == "emergency" else "routine"
        )
        request, status = await self.store.ensure_request(
            tenant.id,
            contact.phone,
            _request_description(contact, text),
            urgency=urgency,
            source="sms",
            external_id=f"contact:{contact.phone}",
        )
        if status in {"created", "reused"}:
            await self.store.add_event(
                tenant.id,
                contact.phone,
                f"request:{request.request_id}",
                "request",
                "system",
                {
                    "request_id": request.request_id,
                    "ref": request.ref,
                    "status": request.status,
                    "source": "sms",
                    "reused": status == "reused",
                },
                occurred_at,
            )
        if emergency:
            reply = (
                f"{customer_texts.gsm_safe(tenant.business.name, 24)}: got your no-heat "
                "message. Leave the building now and call 911 from outside. I marked this "
                "urgent for staff review and they will call you."
            )
        else:
            reply = customer_texts.body_for("received", tenant, contact, request)
        return UnifiedSmsResult(
            role="customer",
            reply=reply,
            request_id=request.request_id,
            request_ref=request.ref,
        )

    async def _handle_owner(
        self,
        tenant: Tenant,
        contact: Contact,
        text: str,
        external_id: str,
        occurred_at: datetime | None,
    ) -> UnifiedSmsResult:
        command = text.strip()
        lower = command.casefold()
        # An owner can opt out like anyone else, and it has to work whether or
        # not the shop is paused: STOP is a consent instruction, not a command
        # for the assistant to interpret. Nothing is sent to them after this.
        keyword = normalise_keyword(command)
        if keyword in STOP_WORDS:
            await self.store.set_opted_out(tenant.id, contact.phone, True)
            return UnifiedSmsResult(
                role="owner",
                reply="You will not get further texts from this shop. Reply START to resume.",
            )
        if keyword in START_WORDS:
            await self.store.set_opted_out(tenant.id, contact.phone, False)
            return UnifiedSmsResult(role="owner", reply="Texts resumed for this shop.")
        if contact.opted_out:
            return UnifiedSmsResult(role="owner", skipped="opted_out")
        if lower == "pause":
            await self.store.set_paused(tenant.id, True)
            return UnifiedSmsResult(role="owner", reply="Customer auto-replies paused.")
        if lower == "resume":
            await self.store.set_paused(tenant.id, False)
            return UnifiedSmsResult(role="owner", reply="Customer auto-replies resumed.")
        if lower.startswith("summary"):
            start, end = _today_window(tenant, occurred_at or utc_now())
            counts = await self.store.summary(tenant.id, start, end)
            return UnifiedSmsResult(
                role="owner",
                reply=(
                    f"Today: {counts['calls']} calls, {counts['sms']} SMS, "
                    f"{counts['requests']} new requests."
                ),
            )
        if lower in {"pending", "show pending", "requests"}:
            rows = await self.store.requests(tenant.id, status="pending_staff_review", limit=5)
            if not rows:
                reply = "No pending staff-review requests."
            else:
                reply = " ".join(_request_line(row) for row in rows)
            return UnifiedSmsResult(role="owner", reply=reply)
        done = DONE_RE.fullmatch(command)
        if done:
            request = await self.store.mark_request_done(tenant.id, done.group(1))
            if request is None:
                return UnifiedSmsResult(role="owner", reply="No pending request matched that Ref.")
            now = occurred_at or utc_now()
            await self.store.add_event(
                tenant.id,
                request.phone,
                f"owner-done-{uuid4().hex}",
                "event",
                "system",
                {"action": "request_done", "by": "owner", "ref": request.ref},
                now,
            )
            return UnifiedSmsResult(
                role="owner",
                reply=f"Ref {request.ref} marked done.",
                request_id=request.request_id,
                request_ref=request.ref,
            )
        draft_match = DRAFT_RE.fullmatch(command)
        if draft_match:
            to_number = normalize_e164(draft_match.group(1), allow_missing_plus=True)
            if to_number is None:
                return UnifiedSmsResult(
                    role="owner", reply="That draft needs a valid E.164 number."
                )
            draft = await self.store.create_draft(
                tenant.id, to_number, draft_match.group(2).strip()
            )
            return UnifiedSmsResult(
                role="owner",
                reply=f"Draft ready. Reply CONFIRM {draft.code} within 10 minutes to approve it.",
            )
        confirm = CONFIRM_RE.fullmatch(command)
        if confirm:
            code = confirm.group(1).upper()
            draft = await self.store.draft(tenant.id, code)
            if draft is None or draft.status != "draft":
                return UnifiedSmsResult(role="owner", reply="That confirmation is not valid.")
            if self.settings.unified_sms_dry_run:
                updated = await self.store.finish_draft(tenant.id, code, "confirmed_not_sent_local")
                return UnifiedSmsResult(
                    role="owner",
                    reply=(
                        "Confirmed. Live SMS is not enabled in this test build, "
                        "so nothing was sent."
                    ),
                    send_status=updated.status if updated else "confirmed_not_sent_local",
                )
            status, _ = await self._send_customer_sms(
                tenant,
                draft.to_number,
                draft.body,
                message_key=f"owner-draft:{code}",
                allow_paused=True,
            )
            updated = await self.store.finish_draft(tenant.id, code, status)
            return UnifiedSmsResult(
                role="owner",
                reply=f"Draft send status: {status}.",
                send_status=updated.status if updated else status,
            )
        status_change = STATUS_RE.fullmatch(command)
        if status_change:
            return await self._owner_status_change(
                tenant,
                STATUS_WORDS[status_change.group(1).casefold()],
                status_change.group(2),
                occurred_at,
            )
        note = NOTE_RE.fullmatch(command)
        if note:
            return await self._owner_action(
                tenant, "note", note.group(1), note.group(2).strip(), occurred_at
            )
        callback = OWNER_CALLBACK_RE.fullmatch(command)
        if callback:
            return await self._owner_action(
                tenant, "callback", callback.group(1), "", occurred_at
            )
        if lower in {"help", "?"}:
            return UnifiedSmsResult(
                role="owner",
                reply=(
                    "Ask me in your own words: what came in today, what is booked tomorrow, "
                    "who is this number, what did <name> need, trial time left. "
                    "Commands: summary, pending, done REF, note <name>: text, "
                    "callback <name>, pause, resume, draft text +1555...: message then "
                    "confirm CODE. Requests stay pending for staff review."
                ),
            )

        return UnifiedSmsResult(
            role="owner", reply=await self._owner_answer(tenant, command, occurred_at)
        )

    async def change_status(
        self, tenant: Tenant, status: str, ref: str, now: datetime
    ) -> tuple[StaffRequest | None, str, Contact | None]:
        """Accept, decline or cancel one job and tell the customer once.

        Returns the updated request (or None when nothing matched), the outcome
        of the customer text (accepted, dry_run, held_quiet_hours, ...) and the
        customer record, so callers can name them.
        """
        wanted = ref.strip().removeprefix("REQ-").casefold()
        request = await self.store.request_by_ref(tenant.id, ref)
        if request is None:
            matches = [
                item
                for item in await self.store.requests(tenant.id, limit=100)
                if item.ref.casefold().startswith(wanted)
            ]
            request = matches[0] if len(matches) == 1 else None
        contact = await self.store.contact(tenant.id, request.phone) if request else None
        if request is None:
            return None, "no_match", None
        if status == "confirmed" and request.status in {"declined", "cancelled"}:
            return request, "already_closed", contact
        updated = await self.store.set_request_status(tenant.id, request.ref, status)
        if updated is None:
            return None, "no_match", contact
        try:
            await self.store.add_event(
                tenant.id,
                request.phone,
                f"owner-{status}-{uuid4().hex}",
                "event",
                "system",
                {"action": f"job_{status}", "by": "owner", "ref": request.ref},
                now,
            )
            outcome = await customer_texts.notify(
                self.settings,
                tenant,
                self.store,
                updated,
                contact,
                status,
                now=now,
                body=customer_texts.body_for(status, tenant, contact, updated),
                inbound_reply=False,
            )
        except Exception as exc:
            logger.warning("Customer notification outcome unknown after saved job (%s)",
                           type(exc).__name__)
            outcome = "unknown"
        return updated, outcome, contact

    async def _owner_status_change(
        self, tenant: Tenant, status: str, ref: str, occurred_at: datetime | None
    ) -> UnifiedSmsResult:
        now = occurred_at or utc_now()
        updated, outcome, contact = await self.change_status(tenant, status, ref, now)
        if outcome == "no_match":
            return UnifiedSmsResult(role="owner", reply="No job matched that code.")
        if outcome == "already_closed":
            return UnifiedSmsResult(
                role="owner",
                reply=f"{short_who(updated, contact)} was already closed. Nothing changed.",
            )
        verb = {"confirmed": "accepted", "declined": "declined", "cancelled": "cancelled"}[status]
        lines = [f"{short_who(updated, contact)} {verb}.", customer_texts.outcome_text(outcome)]
        return UnifiedSmsResult(
            role="owner",
            reply="\n".join(lines),
            request_id=updated.request_id,
            request_ref=updated.ref,
            send_status=outcome,
        )

    async def _owner_answer(
        self, tenant: Tenant, question: str, occurred_at: datetime | None
    ) -> str:
        """Answer an owner question from this shop's records, never from guesswork."""
        now = occurred_at or utc_now()
        focus = await owner_chat.resolve_focus(self.store, tenant.id, question)
        trial = None
        if tenant.trial is not None:
            used: float | None = None
            try:
                async with asyncio.timeout(3):
                    used = await tenant_trial_usage_seconds(
                        self.settings, tenant.id, tenant.trial.started_at
                    )
            except Exception as exc:
                logger.warning("Trial usage unreadable (%s)", type(exc).__name__)
            trial = owner_chat.trial_line(tenant, used)
        context = await owner_chat.build_owner_context(
            tenant, self.store, now=now, focus=focus, trial=trial
        )
        return await owner_chat.answer(tenant, question, context, self.model_client)

    async def _owner_action(
        self,
        tenant: Tenant,
        action: str,
        who: str,
        text: str,
        occurred_at: datetime | None,
    ) -> UnifiedSmsResult:
        """Log an owner action against a client. Nothing is sent to the client."""
        now = occurred_at or utc_now()
        contact = await self.store.find_contact_by_name(tenant.id, who.strip())
        if contact is None:
            phone = normalize_e164(who.strip(), allow_missing_plus=True)
            contact = await self.store.contact(tenant.id, phone) if phone else None
        if contact is None:
            return UnifiedSmsResult(
                role="owner",
                reply=(
                    f"I do not have {sms_text(who.strip(), 40)} on file in this shop. "
                    "Send the name as it appears on their record, or their number."
                ),
            )
        name = contact.facts.get("name") or contact.phone
        await self.store.add_event(
            tenant.id,
            contact.phone,
            f"owner-{action}-{uuid4().hex}",
            "event",
            "system",
            {"action": action, "by": "owner", "text": text, "logged_at": now.isoformat()},
            now,
        )
        short_name = name.split()[0][:18] if name.strip() else contact.phone
        if action == "note":
            # A gate, lockbox or alarm code is confirmed as saved, never echoed:
            # a lock screen is visible to whoever is standing nearby.
            if re.search(r"\b(code|gate|lockbox|alarm|keypad|pin)\b", text, re.IGNORECASE):
                return UnifiedSmsResult(
                    role="owner", reply=f"Saved on {short_name}. Nothing sent."
                )
            return UnifiedSmsResult(
                role="owner",
                reply=f"Saved on {short_name}. Nothing sent.\n{sms_text(text, 90)}",
            )
        return UnifiedSmsResult(
            role="owner", reply=f"Callback logged for {short_name}. Nothing sent."
        )

    async def _deliver_reply(
        self,
        tenant: Tenant,
        contact: Contact,
        reply: str,
        *,
        message_key: str,
        event_id: str,
        request: StaffRequest | None = None,
        kind: str | None = None,
    ) -> str:
        status = "local_only"
        if self.settings.unified_sms_auto_reply:
            status, _ = await self._send_customer_sms(
                tenant, contact.phone, reply, message_key=message_key
            )
        payload = {
            "direction": "outbound",
            "from": tenant.owner_sms.sms_number,
            "to": contact.phone,
            "text": reply,
            "status": status,
        }
        if request is not None:
            payload["request_id"] = request.request_id
            payload["ref"] = request.ref
        if kind:
            payload["kind"] = kind
        await self.store.add_event(
            tenant.id,
            contact.phone,
            event_id,
            "message",
            "sms",
            payload,
        )
        return status

    async def _send_customer_sms(
        self,
        tenant: Tenant,
        to_number: str,
        text: str,
        *,
        message_key: str,
        allow_paused: bool = False,
    ) -> tuple[str, str | None]:
        return await customer_texts.send_sms(
            self.settings,
            tenant,
            self.store,
            to_number,
            text,
            message_key=message_key,
            allow_paused=allow_paused,
        )

    async def record_call(
        self, tenant_id: str, report: CallReport, *, tenant: Tenant | None = None
    ) -> StaffRequest | None:
        """Merge a finished voice/browser call into the same contact timeline."""
        phone = normalize_e164(report.caller_number or "", allow_missing_plus=True)
        if phone is None:
            return None
        known = await self.store.contact(tenant_id, phone)
        report.caller_is_new = known is None
        await self.store.upsert_contact(tenant_id, phone, "customer")
        facts: dict[str, str] = {"callback_phone": report.intake.callback_phone or phone}
        if report.intake.caller_name:
            facts["name"] = report.intake.caller_name
        if report.intake.service_address:
            facts["service_address"] = report.intake.service_address
        if report.intake.issue_summary:
            facts["issue"] = report.intake.issue_summary
        if report.intake.system_type:
            facts["system_type"] = report.intake.system_type
        if report.intake.urgency:
            facts["urgency"] = report.intake.urgency
        await self.store.update_facts(tenant_id, phone, facts)
        added = await self.store.add_event(
            tenant_id,
            phone,
            f"call:{report.call_id}",
            "call",
            "voice",
            {
                "call_id": report.call_id,
                "ended_at": report.ended_at.isoformat(),
                "end_reason": report.end_reason,
                "summary": report.summary,
                "state_source": report.state_source,
            },
            report.ended_at,
        )
        intake = report.intake
        if not any(
            (
                intake.issue_summary,
                intake.appointment
                and intake.appointment.status in {"pending_confirmation", "confirmed"},
                intake.message_for_staff,
                intake.urgency == "emergency",
            )
        ):
            return None
        contact = await self.store.contact(tenant_id, phone)
        if contact is None:
            return None
        request, status = await self.store.ensure_request(
            tenant_id,
            phone,
            _request_description(contact, intake.issue_summary or "Voice follow-up requested."),
            urgency="emergency" if intake.urgency == "emergency" else "routine",
            source="voice",
            external_id=f"call:{report.call_id}",
        )
        appointment = intake.appointment
        if (
            appointment is not None
            and appointment.status == "confirmed"
            and appointment.slot is not None
        ):
            booked = appointment.slot.start
            if booked.tzinfo is None:
                booked = booked.replace(tzinfo=UTC)
            request = await self.store.set_booked_for(
                tenant_id, request.ref, booked.astimezone(UTC)
            ) or request
        await self.store.add_event(
            tenant_id,
            phone,
            (
                f"request:{request.request_id}"
                if status == "created"
                else f"request-reuse:{report.call_id}"
            ),
            "request",
            "system",
            {
                "request_id": request.request_id,
                "ref": request.ref,
                "status": request.status,
                "source": "voice",
                "reused": status == "reused",
                "no_duplicate_request": status in {"reused", "duplicate"},
            },
            report.ended_at,
        )
        if status == "created" and tenant is not None:
            # The caller did not text us, so this is a text the shop starts.
            after = await self.store.contact(tenant_id, phone)
            await customer_texts.notify(
                self.settings,
                tenant,
                self.store,
                request,
                after,
                "received",
                now=report.ended_at,
                body=customer_texts.body_for("received", tenant, after, request),
                inbound_reply=False,
            )
        if not added:
            return request
        return request
