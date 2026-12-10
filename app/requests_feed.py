"""One job list for the admin page and the owner's text reply.

A job reaches the shop through three doors: a client text, a call, or the owner
texting a request and confirming it with a code. The three used to be read from
two different places, so the page and the text reply disagreed about how many
jobs there were and an owner-created job never appeared on the page at all.

This module is the single reader for both. Call-booking rows are taken from the
call reports only (the unified store already carries them with source "voice"),
and owner-texted rows only from `owner_sms_requests`, so nothing is counted
twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

DEFAULT_LIMIT = 50
SOURCE_LABELS = {
    "owner_text": "owner text",
    "owner": "owner text",
    "sms": "client text",
    "text": "client text",
    "voice": "call",
}


@dataclass(frozen=True)
class JobRow:
    """One job as both the page and the text reply show it."""

    ref: str
    source: str
    client: str
    description: str
    when: datetime | None
    status: str = ""

    @property
    def origin(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source or "job")

    # The admin template reads these names off a StaffRequest; keep them working.
    @property
    def phone(self) -> str:
        return self.client

    @property
    def created_at(self) -> datetime | None:
        return self.when

    @property
    def urgency(self) -> str:
        return ""


def _unified_row(request: Any) -> JobRow:
    return JobRow(
        ref=str(getattr(request, "ref", "") or getattr(request, "request_id", "")),
        source=str(getattr(request, "source", "") or "text"),
        client=str(getattr(request, "phone", "") or ""),
        description=str(getattr(request, "description", "") or ""),
        when=getattr(request, "created_at", None),
        status=str(getattr(request, "status", "") or ""),
    )


def _owner_row(row: Any) -> JobRow:
    identity, details, status, created_at = row
    details = details or {}
    return JobRow(
        ref=str(identity),
        source="owner_text",
        client=str(details.get("contact_name") or details.get("callback_phone") or ""),
        description=str(details.get("description") or ""),
        when=created_at,
        status=str(status or ""),
    )


async def board_reply(
    tenant: Any,
    unified_store: Any,
    owner_store: Any,
    *,
    start: datetime,
    end: datetime,
    stats: bool = False,
    limit: int = DEFAULT_LIMIT,
    sms_text: Any = None,
) -> str:
    """The owner's text answer about the board, counted from the same feed as the page."""
    board = [
        item
        for item in await feed(tenant, unified_store, owner_store, limit=limit)
        if item.when is None or start <= item.when < end
    ]
    count = len(board)
    if stats:
        return (
            f"{count} jobs on this shop's board in the requested period. "
            "Client texts, calls and your own saved requests together, "
            "not proof of completed jobs or purchases."
        )
    if not board:
        return "No matching jobs on this shop's board in the requested period."
    trim = sms_text or (lambda text, limit: (text or "")[:limit])
    parts = [f"{count} jobs on the board. Most recent:"]
    tail = " Stored request states, not live availability or proof of purchase."
    for item in board:
        line = f"{item.ref[:8]} {item.origin}: {trim(item.description, 30)} ({item.status})."
        if len(" ".join(parts)) + len(line) + len(tail) + 1 > 306:
            break
        parts.append(line)
    return " ".join(parts) + tail


async def feed(
    tenant: Any,
    unified_store: Any,
    owner_store: Any = None,
    *,
    limit: int = DEFAULT_LIMIT,
) -> list[JobRow]:
    """Every job for one shop, newest first, each labelled with where it came from."""
    rows: list[JobRow] = []
    if unified_store is not None:
        for request in await unified_store.requests(tenant.id, limit=limit):
            rows.append(_unified_row(request))
    if owner_store is not None:
        for row in await owner_store.owner_requests(tenant, limit=limit):
            rows.append(_owner_row(row))
    seen: set[tuple[str, str]] = set()
    unique: list[JobRow] = []
    for row in rows:
        key = (row.source, row.ref)
        if key in seen:
            continue
        # The same call can arrive as a unified voice request and as a call-report
        # booking; keep the first, which is the one the page can edit.
        twin = (row.client, row.description)
        if row.source in {"voice", "owner", "owner_text"} and any(
            (item.client, item.description) == twin
            and item.source in {"voice", "owner", "owner_text"}
            for item in unique
        ):
            continue
        seen.add(key)
        unique.append(row)
    unique.sort(key=lambda item: item.when or datetime.min, reverse=True)
    return unique[:limit]
