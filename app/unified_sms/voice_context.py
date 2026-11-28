"""Shared contact-memory context for an incoming voice call."""

from __future__ import annotations

import re
from typing import Any

from app.agent.intake import CallIntake
from app.core.phone import normalize_e164
from app.unified_sms.models import Contact, MemoryEvent
from app.unified_sms.store import ContactMemoryStore

_EVENT_LIMIT = 8
_TEXT_LIMIT = 180
_WHITESPACE = re.compile(r"\s+")
_URGENCY_VALUES = {"emergency", "urgent", "routine"}


def _clean(value: Any, *, limit: int = _TEXT_LIMIT) -> str:
    text = _WHITESPACE.sub(" ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def hydrate_intake_from_contact(contact: Contact, intake: CallIntake) -> None:
    """Fill only still-missing call intake fields from shared contact facts."""
    facts = contact.facts
    if not intake.caller_name and facts.get("name"):
        intake.caller_name = facts["name"]
    if not intake.callback_phone and facts.get("callback_phone"):
        intake.callback_phone = facts["callback_phone"]
    if not intake.service_address and facts.get("service_address"):
        intake.service_address = facts["service_address"]
    if not intake.system_type and facts.get("system_type"):
        intake.system_type = facts["system_type"]
    if not intake.issue_summary and facts.get("issue"):
        intake.issue_summary = facts["issue"]
    urgency = facts.get("urgency")
    if not intake.urgency and urgency in _URGENCY_VALUES:
        intake.urgency = urgency  # type: ignore[assignment]


def render_shared_memory(contact: Contact, events: list[MemoryEvent]) -> str:
    """Render bounded, prompt-safe facts and recent timeline entries."""
    lines: list[str] = []
    fact_labels = (
        ("name", "name"),
        ("callback_phone", "callback phone"),
        ("service_address", "service address"),
        ("system_type", "system"),
        ("issue", "issue"),
        ("urgency", "urgency"),
    )
    for key, label in fact_labels:
        value = contact.facts.get(key)
        if value:
            lines.append(f"- {label}: {_clean(value, limit=240)}")
    if contact.opted_out:
        lines.append("- SMS opt-out: customer has opted out; do not offer text updates")

    if events:
        lines.append("Recent shared timeline, most recent first:")
        for event in events:
            payload = event.payload
            if event.kind == "message":
                direction = payload.get("direction", "message")
                text = _clean(payload.get("text"))
                if text:
                    lines.append(f"- SMS {direction}: {text}")
            elif event.kind == "call":
                summary = _clean(payload.get("summary") or "call completed")
                lines.append(f"- Call: {summary}")
            elif event.kind == "request":
                ref = _clean(payload.get("ref") or payload.get("request_id"), limit=32)
                status = _clean(payload.get("status") or "recorded", limit=40)
                lines.append(f"- Staff request {ref}: {status}")

    return "\n".join(lines)


async def apply_shared_memory(
    store: ContactMemoryStore,
    tenant_id: str,
    caller_number: str | None,
    intake: CallIntake,
) -> str:
    """Hydrate a fresh call from the caller's shared SMS/voice memory.

    The caller's current words still win during the call: this only fills fields
    that are empty at call start and returns a bounded context block for the
    per-turn instructions. Unknown or invalid caller numbers get no memory.
    """
    phone = normalize_e164(caller_number or "", allow_missing_plus=True)
    if phone is None:
        return ""
    contact = await store.contact(tenant_id, phone)
    if contact is None:
        return ""
    hydrate_intake_from_contact(contact, intake)
    events = await store.timeline(tenant_id, phone, limit=_EVENT_LIMIT)
    return render_shared_memory(contact, events)
