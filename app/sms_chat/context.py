"""Build the one context object the chat model is allowed to use.

Nothing else reaches the model: not the tenant object, not credentials, not
other senders' memory. The render is capped so a chatty client cannot grow the
prompt (and the bill) without bound.
"""

from __future__ import annotations

from app.sms_chat.models import ChatContext, JobLine
from app.tenants.models import Tenant
from app.unified_sms.models import Contact, MemoryEvent, StaffRequest

DEFAULT_CONTEXT_CHARS = 4000
DEFAULT_HISTORY_TURNS = 12
DEFAULT_JOBS = 8
OPEN_JOB_STATUS = "pending_staff_review"


def shop_fields(tenant: Tenant, overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Admin-edited fields win; the tenant profile fills anything unset."""
    fields: dict[str, str] = {
        "name": tenant.business.name,
        "hours": tenant.business.hours,
        "service_area": tenant.business.service_area,
        "services": ", ".join(tenant.business.services),
        "tone": tenant.business.tone,
        "timezone": str(tenant.business.timezone),
    }
    if tenant.owner_sms.owner_number:
        fields["owner_number"] = tenant.owner_sms.owner_number
    for key, value in (overrides or {}).items():
        if value and value.strip():
            fields[key] = value.strip()
        else:
            fields.pop(key, None)
    return fields


def _job_line(request: StaffRequest) -> JobLine:
    return JobLine(
        ref=request.ref,
        description=request.description,
        urgency=request.urgency,
        status=request.status,
        source=request.source,
        when=request.created_at,
    )


def _history_line(event: MemoryEvent) -> str:
    payload = event.payload
    direction = str(payload.get("direction") or ("outbound" if payload.get("to") else "inbound"))
    speaker = "shop" if direction == "outbound" else "them"
    text = str(payload.get("text") or payload.get("summary") or "").strip()
    if not text:
        text = f"[{event.kind}]"
    return f"{speaker}: {text}"


def build_chat_context(
    tenant: Tenant,
    *,
    sender: str,
    shop: dict[str, str] | None = None,
    contact: Contact | None = None,
    events: list[MemoryEvent] | None = None,
    requests: list[StaffRequest] | None = None,
    max_chars: int = DEFAULT_CONTEXT_CHARS,
    history_turns: int = DEFAULT_HISTORY_TURNS,
) -> ChatContext:
    fields = shop_fields(tenant, shop)
    # Only a job still waiting for the shop counts as open. A hidden job is not
    # open: the admin page tells the owner that hiding takes it out of the AI's
    # open jobs, so anything else here would make that promise false.
    jobs = [
        _job_line(item) for item in (requests or []) if item.status == OPEN_JOB_STATUS
    ][:DEFAULT_JOBS]
    ordered = sorted(events or [], key=lambda item: item.occurred_at)
    history = [_history_line(item) for item in ordered[-history_turns:]]
    older = max(0, len(ordered) - len(history))
    context = ChatContext(
        tenant_id=tenant.id,
        shop=fields,
        sender_phone=sender,
        sender_facts=dict(contact.facts) if contact else {},
        open_jobs=jobs,
        recent_history=history,
        older_count=older,
    )
    context.rendered, context.truncated = _render(context, max_chars)
    return context


def _render(context: ChatContext, max_chars: int) -> tuple[str, bool]:
    lines = ["SHOP"]
    for key in ("name", "hours", "service_area", "services", "tone", "notes"):
        value = context.field(key)
        if value:
            lines.append(f"{key}: {value}")
    for key in sorted(context.shop):
        if key in {"name", "hours", "service_area", "services", "tone", "notes", "timezone"}:
            continue
        lines.append(f"{key}: {context.field(key)}")
    if context.sender_facts:
        lines.append("SENDER FACTS")
        for key in sorted(context.sender_facts):
            lines.append(f"{key}: {context.sender_facts[key]}")
    if context.open_jobs:
        lines.append("OPEN JOBS")
        for job in context.open_jobs:
            when = job.when.date().isoformat() if job.when else "unknown date"
            ref = f" ref {job.ref}" if job.ref else ""
            lines.append(f"{when} {job.urgency} {job.status}{ref}: {job.description}")
    if context.recent_history:
        lines.append("RECENT MESSAGES")
        lines.extend(context.recent_history)
    if context.older_count:
        lines.append(f"{context.older_count} earlier messages not shown")
    text = "\n".join(lines)
    truncated = False
    while len(text) > max_chars and len(lines) > 1:
        truncated = True
        # Drop the oldest history line first, then jobs, then extras.
        index = next(
            (i for i, line in enumerate(lines) if line.startswith(("them:", "shop:"))),
            None,
        )
        if index is None:
            index = next(
                (i for i, line in enumerate(lines) if line[0].isdigit() or " ref " in line),
                None,
            )
        if index is None:
            index = len(lines) - 1
        lines.pop(index)
        text = "\n".join(lines)
    if truncated:
        text = f"{text}\n(context shortened to fit)"
    return text, truncated
