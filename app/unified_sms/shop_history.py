"""What the shop's own records already say, in front of the assistant.

A caller should not hear "and what's the address?" when the shop took that
address yesterday, and an open request should be visible to the line instead of
being recorded a second time. This reads the shop's stored requests and recent
activity and renders a short block for the per-turn instructions.

Three rules hold it together:

- Per shop. Every read is filtered by `tenant_id`, so one shop's history can
  never surface on another shop's line.
- Bounded. A fixed number of requests and events, each shortened, with a hard
  character cap, so a busy shop cannot push the call's own context out of the
  prompt.
- Honest. Every line comes from a stored record. Nothing is inferred, nothing
  is invented, and an empty shop renders nothing at all rather than a heading
  with no content.

Another caller's name, number and address stay out of this block: the model
does not need them to answer this call, and the open request's issue, urgency
and reference are enough to recognise a repeat job. The current caller's own
history arrives separately, from their contact record.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from app.unified_sms.models import MemoryEvent, StaffRequest
from app.unified_sms.store import ContactMemoryStore

_REQUEST_LIMIT = 5
_EVENT_LIMIT = 6
_LINE_LIMIT = 180
_MAX_CHARS = 1200
_RECENT = timedelta(hours=24)
_OPEN_STATUSES = ("pending_staff_review", "confirmed")
_WHITESPACE = re.compile(r"\s+")


def _clean(value: Any, *, limit: int = _LINE_LIMIT) -> str:
    text = _WHITESPACE.sub(" ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _when(moment: datetime, now: datetime) -> str:
    """A short, honest age: exact minutes only while that is still useful."""
    seconds = (now - moment).total_seconds()
    if seconds < 0:
        return "just now"
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} min ago"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} d ago"


def _request_line(request: StaffRequest, now: datetime) -> str:
    parts = [f"- Open request {request.ref}: {_clean(request.description)}"]
    if request.urgency != "routine":
        parts.append(f"({request.urgency})")
    if request.booked_for is not None:
        parts.append(f"time held for {request.booked_for:%a %d %b %H:%M} — not confirmed")
    parts.append(f"recorded {_when(request.created_at, now)}")
    return " ".join(parts)


def _flagged_line(event: MemoryEvent, now: datetime) -> str:
    payload = event.payload
    summary = _clean(payload.get("summary") or payload.get("description") or "call flagged")
    return f"- Flagged for the owner {_when(event.occurred_at, now)}: {summary}"


def render_shop_history(
    requests: list[StaffRequest],
    events: list[MemoryEvent],
    *,
    now: datetime | None = None,
) -> str:
    """Render the bounded block, or an empty string when the shop has nothing."""
    moment = now or datetime.now(UTC)
    open_requests = [item for item in requests if item.status in _OPEN_STATUSES]
    lines: list[str] = []

    if open_requests:
        lines.append(
            "Open requests at this shop, oldest first. Do not record one of these "
            "again: if this caller is following up on it, say it is with the shop."
        )
        for request in open_requests[-_REQUEST_LIMIT:]:
            lines.append(_request_line(request, moment))

    flagged = [
        event
        for event in events
        if event.kind in ("call", "event")
        and moment - event.occurred_at <= _RECENT
        and str(event.payload.get("urgency") or event.payload.get("status") or "")
        in ("emergency", "urgent", "flagged")
    ]
    if flagged:
        lines.append("Flagged for the owner in the last day, most recent first:")
        for event in flagged[:_EVENT_LIMIT]:
            lines.append(_flagged_line(event, moment))

    if not lines:
        return ""
    text = "\n".join(lines)
    if len(text) > _MAX_CHARS:
        text = text[: _MAX_CHARS - 1].rstrip() + "…"
    return text


async def apply_shop_history(
    store: ContactMemoryStore,
    tenant_id: str,
    *,
    now: datetime | None = None,
) -> str:
    """This shop's history for one call, or "" when the store has nothing."""
    try:
        requests = await store.requests(tenant_id, limit=_REQUEST_LIMIT * 4)
    except Exception:
        return ""
    try:
        events = await store.recent_events(tenant_id, limit=_EVENT_LIMIT * 4)
    except Exception:
        return ""
    return render_shop_history(requests, events, now=now)
