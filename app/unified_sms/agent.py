"""Deterministic unified SMS agent over shared per-contact memory.

The agent never promises a booking, dispatch, purchase, or live send. It turns
voice/SMS intake into staff-review requests and keeps owner controls separate
from customer messages.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx import AsyncClient
from pydantic import BaseModel, ConfigDict

from app.calls.trial import tenant_trial_usage_seconds
from app.core.phone import normalize_e164
from app.reporting.report import CallReport
from app.reporting.sms_text import sms_text
from app.tenants.models import Tenant
from app.unified_sms import owner_chat
from app.unified_sms.models import Contact, StaffRequest, utc_now
from app.unified_sms.store import ContactMemoryStore, InMemoryContactMemoryStore

logger = logging.getLogger(__name__)
SMS_URL = "https://api.telnyx.com/v2/messages"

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
CALLBACK_RE = re.compile(
    r"\b(?:callback(?: number)?(?: is)?|call me back at|reach me at)\s*"
    r"(\+?[0-9][0-9 ()-]{6,24}[0-9])",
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
CALLBACK_RE = re.compile(r"^(?:call\s*back|callback)\s+(.{2,60})$", re.IGNORECASE)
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


def _extract_callback(text: str) -> str | None:
    match = CALLBACK_RE.search(text)
    if not match:
        return None
    return normalize_e164(match.group(1), allow_missing_plus=True)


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
        command = text.strip().upper()
        if command in STOP_WORDS:
            await self.store.set_opted_out(tenant.id, contact.phone, True)
            return UnifiedSmsResult(role="customer", skipped="opted_out")
        if command in START_WORDS:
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
        facts: dict[str, str] = {"callback_phone": contact.phone}
        name = _extract_name(text, expect_name=expect_name)
        if name:
            facts["name"] = name
        address = _extract_address(text, expect_address=expect_address)
        if address:
            facts["service_address"] = address
        callback = _extract_callback(text)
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
                "Leave the building now and call 911 from outside. Do not use switches "
                "or appliances. I marked this urgent for staff review."
            )
        else:
            reply = f"Your request is pending for staff review. Ref {request.ref}."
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
        note = NOTE_RE.fullmatch(command)
        if note:
            return await self._owner_action(
                tenant, "note", note.group(1), note.group(2).strip(), occurred_at
            )
        callback = CALLBACK_RE.fullmatch(command)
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
        stamp = now.astimezone(ZoneInfo(tenant.business.timezone)).strftime("%I:%M %p").lstrip("0")
        await self.store.add_event(
            tenant.id,
            contact.phone,
            f"owner-{action}-{uuid4().hex}",
            "event",
            "system",
            {"action": action, "by": "owner", "text": text, "logged_at": now.isoformat()},
            now,
        )
        if action == "note":
            noted = sms_text(text, 120)
            return UnifiedSmsResult(
                role="owner",
                reply=f"Noted on {name} at {stamp}: {noted}. Nothing was sent to them.",
            )
        return UnifiedSmsResult(
            role="owner",
            reply=f"Callback for {name} logged at {stamp}. Nothing was sent to them.",
        )

    async def _deliver_reply(
        self,
        tenant: Tenant,
        contact: Contact,
        reply: str,
        *,
        message_key: str,
        event_id: str,
    ) -> str:
        status = "local_only"
        if self.settings.unified_sms_auto_reply:
            status, _ = await self._send_customer_sms(
                tenant, contact.phone, reply, message_key=message_key
            )
        await self.store.add_event(
            tenant.id,
            contact.phone,
            event_id,
            "message",
            "sms",
            {
                "direction": "outbound",
                "from": tenant.owner_sms.number,
                "to": contact.phone,
                "text": reply,
                "status": status,
            },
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
        route = tenant.owner_sms
        if not self.settings.unified_sms_enabled or not tenant.enabled or not route.enabled:
            return "disabled", None
        if self.settings.unified_sms_dry_run:
            return "dry_run", None
        if not self.settings.unified_sms_api_key or not route.number:
            return "held_configuration", None
        if isinstance(self.store, InMemoryContactMemoryStore) and not (
            self.settings.unified_sms_allow_ephemeral and self.settings.unified_sms_dry_run
        ):
            return "held_storage", None
        if not allow_paused and await self.store.is_paused(tenant.id):
            return "disabled", None
        contact = await self.store.contact(tenant.id, to_number)
        if contact is not None and contact.opted_out:
            return "opted_out", None
        body = sms_text(text, 306)
        parts = 1 if len(body) <= 160 else 2
        claimed = await self.store.claim_outbound(tenant.id, message_key, to_number, body, parts)
        if claimed != "claimed":
            return claimed, None
        payload: dict[str, Any] = {
            "from": route.number,
            "to": to_number,
            "text": body,
            "type": "SMS",
        }
        if route.messaging_profile_id:
            payload["messaging_profile_id"] = route.messaging_profile_id
        status, provider_id = "unknown", None
        try:
            async with asyncio.timeout(3):
                async with AsyncClient(timeout=3, follow_redirects=False) as client:
                    response = await client.post(
                        SMS_URL,
                        json=payload,
                        headers={
                            "Authorization": "Bearer "
                            + self.settings.unified_sms_api_key.get_secret_value(),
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
            logger.warning("Unified customer SMS outcome uncertain (%s)", type(exc).__name__)
        await self.store.finish_outbound(tenant.id, message_key, status, provider_id)
        return status, provider_id

    async def record_call(self, tenant_id: str, report: CallReport) -> StaffRequest | None:
        """Merge a finished voice/browser call into the same contact timeline."""
        phone = normalize_e164(report.caller_number or "", allow_missing_plus=True)
        if phone is None:
            return None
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
        if not added:
            return request
        return request
