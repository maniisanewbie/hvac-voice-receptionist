"""Storage for unified SMS/voice contact memory.

The in-memory backend is for tests and explicitly ephemeral preview deploys.
Production sends require the Postgres backend; it owns retention and the
claim-before-send boundary for outbound SMS.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from typing import Any, Protocol
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from app.unified_sms.admin_ops import AdminMemoryOpsMixin, PostgresAdminMemoryOpsMixin
from app.unified_sms.models import Contact, MemoryEvent, OutboundDraft, StaffRequest, utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS unified_contacts (
    tenant TEXT NOT NULL,
    phone TEXT NOT NULL,
    role TEXT NOT NULL,
    facts JSONB NOT NULL DEFAULT '{}'::jsonb,
    opted_out BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, phone)
);
CREATE TABLE IF NOT EXISTS unified_events (
    tenant TEXT NOT NULL,
    event_id TEXT NOT NULL,
    phone TEXT NOT NULL,
    kind TEXT NOT NULL,
    channel TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, event_id)
);
CREATE INDEX IF NOT EXISTS unified_events_contact
    ON unified_events (tenant, phone, occurred_at DESC);
CREATE TABLE IF NOT EXISTS unified_requests (
    tenant TEXT NOT NULL,
    request_id TEXT NOT NULL,
    ref TEXT NOT NULL,
    phone TEXT NOT NULL,
    description TEXT NOT NULL,
    urgency TEXT NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT,
    booked_for TIMESTAMPTZ,
    booked_until TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, request_id),
    UNIQUE (tenant, source, external_id)
);
CREATE INDEX IF NOT EXISTS unified_requests_contact
    ON unified_requests (tenant, phone, status, updated_at DESC);
ALTER TABLE unified_requests ADD COLUMN IF NOT EXISTS booked_for TIMESTAMPTZ;
ALTER TABLE unified_requests ADD COLUMN IF NOT EXISTS booked_until TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS unified_shop_state (
    tenant TEXT PRIMARY KEY,
    agent_paused BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS unified_outbound_drafts (
    tenant TEXT NOT NULL,
    code TEXT NOT NULL,
    to_number TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, code)
);
CREATE TABLE IF NOT EXISTS unified_outbound (
    tenant TEXT NOT NULL,
    message_key TEXT NOT NULL,
    to_number TEXT NOT NULL,
    body TEXT NOT NULL,
    parts INTEGER NOT NULL,
    status TEXT NOT NULL,
    provider_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, message_key)
);
CREATE INDEX IF NOT EXISTS unified_outbound_budget_recent
    ON unified_outbound (tenant, created_at);
"""


def _request_ref() -> str:
    return token_hex(4)


def _draft_code() -> str:
    return token_hex(2).upper()


def _wanted_ref(ref: str) -> str:
    """What the owner typed, without the "REQ" label they were shown.

    The list they read says "REQ 52a0", the done command takes the code, and a
    full ref has to work the same way, so both spellings reduce to the code.
    """
    wanted = ref.strip().casefold()
    if wanted.startswith("req"):
        wanted = wanted[3:].lstrip("- ")
    return wanted.strip()


def _still_upcoming(value: datetime | None, now: datetime) -> bool:
    """True for a booking that has not happened yet, so retention must keep it."""
    if value is None:
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value >= now


def _request_from_row(row: tuple) -> StaffRequest:
    """Column order: ... external_id, booked_for, booked_until, created_at, updated_at.

    Rows from a database that has not run the booking migration yet are shorter,
    so the tail is read by width rather than assumed.
    """
    booked_for = booked_until = None
    if len(row) >= 13:
        booked_for, booked_until = row[9], row[10]
        created_at, updated_at = row[11], row[12]
    elif len(row) == 12:
        booked_for = row[9]
        created_at, updated_at = row[10], row[11]
    else:
        created_at, updated_at = row[9], row[10]
    return StaffRequest(
        request_id=row[0],
        ref=row[1],
        tenant_id=row[2],
        phone=row[3],
        description=row[4],
        urgency=row[5],
        status=row[6],
        source=row[7],
        external_id=row[8],
        booked_for=booked_for,
        booked_until=booked_until,
        created_at=created_at,
        updated_at=updated_at,
    )


def _contact_from_row(row: tuple) -> Contact:
    return Contact(
        tenant_id=row[0],
        phone=row[1],
        role=row[2],
        facts=dict(row[3] or {}),
        opted_out=row[4],
        created_at=row[5],
        updated_at=row[6],
    )


def _event_from_row(row: tuple) -> MemoryEvent:
    return MemoryEvent(
        event_id=row[0],
        tenant_id=row[1],
        phone=row[2],
        kind=row[3],
        channel=row[4],
        payload=dict(row[5] or {}),
        occurred_at=row[6],
    )


def _draft_from_row(row: tuple) -> OutboundDraft:
    return OutboundDraft(
        tenant_id=row[0],
        code=row[1],
        to_number=row[2],
        body=row[3],
        status=row[4],
        created_at=row[5],
        updated_at=row[6],
    )


class ContactMemoryStore(Protocol):
    async def initialize(self) -> None: ...

    async def upsert_contact(self, tenant_id: str, phone: str, role: str) -> Contact: ...

    async def contact(self, tenant_id: str, phone: str) -> Contact | None: ...

    async def find_contact_by_name(self, tenant_id: str, name: str) -> Contact | None: ...

    async def contacts(self, tenant_id: str, limit: int = 50) -> list[Contact]: ...

    async def update_facts(self, tenant_id: str, phone: str, facts: dict[str, str]) -> Contact: ...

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

    async def timeline(self, tenant_id: str, phone: str, limit: int = 100) -> list[MemoryEvent]: ...

    async def recent_events(self, tenant_id: str, limit: int = 100) -> list[MemoryEvent]: ...

    async def count_inbound_messages(
        self, tenant_id: str, start: datetime, end: datetime
    ) -> int: ...

    async def ensure_request(
        self,
        tenant_id: str,
        phone: str,
        description: str,
        *,
        urgency: str = "routine",
        source: str,
        external_id: str | None = None,
    ) -> tuple[StaffRequest, str]: ...

    async def requests(
        self, tenant_id: str, *, status: str | None = None, limit: int = 50
    ) -> list[StaffRequest]: ...

    async def booked_between(
        self, tenant_id: str, start: datetime, end: datetime
    ) -> list[StaffRequest]: ...

    async def set_booked_for(
        self, tenant_id: str, ref: str, when: datetime | None, until: datetime | None = None
    ) -> StaffRequest | None: ...

    async def mark_request_done(self, tenant_id: str, ref: str) -> StaffRequest | None: ...

    async def request_by_ref(self, tenant_id: str, ref: str) -> StaffRequest | None: ...

    async def set_request_status(
        self, tenant_id: str, ref: str, status: str
    ) -> StaffRequest | None: ...

    async def event_by_id(self, tenant_id: str, event_id: str) -> MemoryEvent | None: ...

    async def summary(self, tenant_id: str, start: datetime, end: datetime) -> dict[str, int]: ...

    async def set_paused(self, tenant_id: str, paused: bool) -> None: ...

    async def is_paused(self, tenant_id: str) -> bool: ...

    async def create_draft(self, tenant_id: str, to_number: str, body: str) -> OutboundDraft: ...

    async def draft(self, tenant_id: str, code: str) -> OutboundDraft | None: ...

    async def finish_draft(
        self, tenant_id: str, code: str, status: str
    ) -> OutboundDraft | None: ...

    async def customer_texts_since(self, tenant_id: str, since: datetime) -> int: ...

    async def claim_outbound(
        self, tenant_id: str, message_key: str, to_number: str, body: str, parts: int
    ) -> str: ...

    async def finish_outbound(
        self, tenant_id: str, message_key: str, status: str, provider_id: str | None = None
    ) -> None: ...

    async def delete_older_than(self, days: int) -> None: ...


class InMemoryContactMemoryStore(AdminMemoryOpsMixin):
    """Process-local store for tests and the explicitly ephemeral test page."""

    def __init__(self) -> None:
        self._contacts: dict[tuple[str, str], Contact] = {}
        self._events: dict[tuple[str, str], MemoryEvent] = {}
        self._requests: dict[tuple[str, str], StaffRequest] = {}
        self._paused: dict[str, bool] = defaultdict(bool)
        self._drafts: dict[tuple[str, str], OutboundDraft] = {}
        self._outbound: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        return None

    async def upsert_contact(self, tenant_id: str, phone: str, role: str) -> Contact:
        async with self._lock:
            key = (tenant_id, phone)
            now = utc_now()
            existing = self._contacts.get(key)
            if existing is None:
                existing = Contact(tenant_id=tenant_id, phone=phone, role=role)  # type: ignore[arg-type]
            elif existing.role != role:
                existing = existing.model_copy(update={"role": role, "updated_at": now})
            self._contacts[key] = existing
            return existing

    async def contact(self, tenant_id: str, phone: str) -> Contact | None:
        async with self._lock:
            return self._contacts.get((tenant_id, phone))

    async def find_contact_by_name(self, tenant_id: str, name: str) -> Contact | None:
        wanted = name.strip().casefold()
        if not wanted:
            return None
        async with self._lock:
            matches = [
                contact
                for (tenant, _), contact in self._contacts.items()
                if tenant == tenant_id and contact.facts.get("name", "").casefold() == wanted
            ]
        return (
            sorted(matches, key=lambda item: item.updated_at, reverse=True)[0] if matches else None
        )

    async def contacts(self, tenant_id: str, limit: int = 50) -> list[Contact]:
        if not 1 <= limit <= 100:
            raise ValueError("Contact limit must be between 1 and 100")
        async with self._lock:
            rows = [
                contact for (tenant, _), contact in self._contacts.items() if tenant == tenant_id
            ]
        return sorted(rows, key=lambda item: item.updated_at, reverse=True)[:limit]

    async def update_facts(self, tenant_id: str, phone: str, facts: dict[str, str]) -> Contact:
        clean = {
            key: value for key, value in facts.items() if isinstance(value, str) and value.strip()
        }
        async with self._lock:
            contact = self._contacts.get((tenant_id, phone)) or Contact(
                tenant_id=tenant_id, phone=phone
            )
            merged = dict(contact.facts)
            merged.update({key: value.strip() for key, value in clean.items()})
            contact = contact.model_copy(update={"facts": merged, "updated_at": utc_now()})
            self._contacts[(tenant_id, phone)] = contact
            return contact

    async def set_opted_out(self, tenant_id: str, phone: str, opted_out: bool) -> None:
        async with self._lock:
            contact = self._contacts.get((tenant_id, phone)) or Contact(
                tenant_id=tenant_id, phone=phone
            )
            self._contacts[(tenant_id, phone)] = contact.model_copy(
                update={"opted_out": opted_out, "updated_at": utc_now()}
            )

    async def add_event(
        self,
        tenant_id: str,
        phone: str,
        event_id: str,
        kind: str,
        channel: str,
        payload: dict[str, Any],
        occurred_at: datetime | None = None,
    ) -> bool:
        async with self._lock:
            key = (tenant_id, event_id)
            if key in self._events:
                return False
            self._events[key] = MemoryEvent(
                event_id=event_id,
                tenant_id=tenant_id,
                phone=phone,
                kind=kind,  # type: ignore[arg-type]
                channel=channel,  # type: ignore[arg-type]
                payload=payload,
                occurred_at=occurred_at or utc_now(),
            )
            return True

    async def timeline(self, tenant_id: str, phone: str, limit: int = 100) -> list[MemoryEvent]:
        if not 1 <= limit <= 500:
            raise ValueError("Timeline limit must be between 1 and 500")
        async with self._lock:
            events = [
                event
                for (tenant, _), event in self._events.items()
                if tenant == tenant_id and event.phone == phone
            ]
        return sorted(events, key=lambda item: item.occurred_at, reverse=True)[:limit]

    async def recent_events(self, tenant_id: str, limit: int = 100) -> list[MemoryEvent]:
        if not 1 <= limit <= 500:
            raise ValueError("Event limit must be between 1 and 500")
        async with self._lock:
            events = [event for (tenant, _), event in self._events.items() if tenant == tenant_id]
        return sorted(events, key=lambda item: item.occurred_at, reverse=True)[:limit]

    async def count_inbound_messages(
        self, tenant_id: str, start: datetime, end: datetime
    ) -> int:
        async with self._lock:
            return sum(
                1
                for (tenant, _), event in self._events.items()
                if tenant == tenant_id
                and event.kind == "message"
                and start <= event.occurred_at < end
                and event.payload.get("direction") != "outbound"
                and event.payload.get("role") != "owner"
            )

    async def ensure_request(
        self,
        tenant_id: str,
        phone: str,
        description: str,
        *,
        urgency: str = "routine",
        source: str,
        external_id: str | None = None,
    ) -> tuple[StaffRequest, str]:
        async with self._lock:
            if external_id:
                for request in self._requests.values():
                    if (
                        request.tenant_id == tenant_id
                        and request.source == source
                        and request.external_id == external_id
                    ):
                        return request, "duplicate"
            pending = [
                request
                for request in self._requests.values()
                if request.tenant_id == tenant_id
                and request.phone == phone
                and request.status == "pending_staff_review"
            ]
            if pending:
                request = sorted(pending, key=lambda item: item.created_at)[0]
                request = request.model_copy(update={"updated_at": utc_now()})
                self._requests[(tenant_id, request.request_id)] = request
                return request, "reused"
            request_id = uuid4().hex
            request = StaffRequest(
                request_id=request_id,
                ref=_request_ref(),
                tenant_id=tenant_id,
                phone=phone,
                description=description.strip()[:1000] or "Staff review requested.",
                urgency=urgency,  # type: ignore[arg-type]
                source=source,  # type: ignore[arg-type]
                external_id=external_id,
            )
            self._requests[(tenant_id, request_id)] = request
            return request, "created"

    async def requests(
        self, tenant_id: str, *, status: str | None = None, limit: int = 50
    ) -> list[StaffRequest]:
        if not 1 <= limit <= 100:
            raise ValueError("Request limit must be between 1 and 100")
        async with self._lock:
            rows = [
                request
                for request in self._requests.values()
                if request.tenant_id == tenant_id and (status is None or request.status == status)
            ]
        return sorted(rows, key=lambda item: item.created_at, reverse=True)[:limit]

    async def booked_between(
        self, tenant_id: str, start: datetime, end: datetime
    ) -> list[StaffRequest]:
        async with self._lock:
            rows = [
                request
                for request in self._requests.values()
                if request.tenant_id == tenant_id
                and request.booked_for is not None
                and start <= request.booked_for < end
                and request.status != "hidden"
            ]
        return sorted(rows, key=lambda item: item.booked_for or start)

    async def set_booked_for(
        self, tenant_id: str, ref: str, when: datetime | None, until: datetime | None = None
    ) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        if not wanted:
            return None
        async with self._lock:
            for key, request in self._requests.items():
                if request.tenant_id != tenant_id:
                    continue
                if request.ref.casefold() != wanted and not request.request_id.startswith(wanted):
                    continue
                updated = request.model_copy(
                    update={"booked_for": when, "booked_until": until, "updated_at": utc_now()}
                )
                self._requests[key] = updated
                return updated
        return None

    async def mark_request_done(self, tenant_id: str, ref: str) -> StaffRequest | None:
        wanted = _wanted_ref(ref)
        if not wanted:
            return None
        async with self._lock:
            matches = [
                request
                for request in self._requests.values()
                if request.tenant_id == tenant_id
                and (
                    request.ref.casefold().startswith(wanted)
                    or request.request_id.startswith(wanted)
                )
            ]
            # The owner is shown four characters of the ref, so a prefix is the
            # normal input. When it fits no job, or more than one, close nothing
            # rather than guess which job they meant.
            if len(matches) != 1:
                return None
            request = matches[0]
            if request.status == "done":
                return request
            updated = request.model_copy(update={"status": "done", "updated_at": utc_now()})
            self._requests[(tenant_id, request.request_id)] = updated
            return updated

    async def request_by_ref(self, tenant_id: str, ref: str) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        if not wanted:
            return None
        async with self._lock:
            for (tenant, _request_id), request in self._requests.items():
                if tenant == tenant_id and request.ref.casefold() == wanted:
                    return request
        return None

    async def set_request_status(
        self, tenant_id: str, ref: str, status: str
    ) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        if not wanted:
            return None
        async with self._lock:
            for key, request in self._requests.items():
                if request.tenant_id == tenant_id and request.ref.casefold() == wanted:
                    updated = request.model_copy(update={"status": status, "updated_at": utc_now()})
                    self._requests[key] = updated
                    return updated
        return None

    async def event_by_id(self, tenant_id: str, event_id: str) -> MemoryEvent | None:
        async with self._lock:
            return self._events.get((tenant_id, event_id))

    async def summary(self, tenant_id: str, start: datetime, end: datetime) -> dict[str, int]:
        async with self._lock:
            events = [
                event
                for (tenant, _), event in self._events.items()
                if tenant == tenant_id and start <= event.occurred_at <= end
            ]
            requests = [
                request
                for request in self._requests.values()
                if request.tenant_id == tenant_id and start <= request.created_at <= end
            ]
        return {
            "calls": sum(1 for event in events if event.kind == "call"),
            "sms": sum(1 for event in events if event.kind == "message"),
            "requests": len(requests),
        }

    async def set_paused(self, tenant_id: str, paused: bool) -> None:
        async with self._lock:
            self._paused[tenant_id] = paused

    async def is_paused(self, tenant_id: str) -> bool:
        async with self._lock:
            return self._paused[tenant_id]

    async def create_draft(self, tenant_id: str, to_number: str, body: str) -> OutboundDraft:
        async with self._lock:
            for _ in range(20):
                code = _draft_code()
                if (tenant_id, code) not in self._drafts:
                    break
            else:
                raise RuntimeError("Could not allocate a draft confirmation code")
            draft = OutboundDraft(tenant_id=tenant_id, code=code, to_number=to_number, body=body)
            self._drafts[(tenant_id, code)] = draft
            return draft

    async def draft(self, tenant_id: str, code: str) -> OutboundDraft | None:
        async with self._lock:
            return self._drafts.get((tenant_id, code.strip().upper()))

    async def finish_draft(self, tenant_id: str, code: str, status: str) -> OutboundDraft | None:
        async with self._lock:
            key = (tenant_id, code.strip().upper())
            draft = self._drafts.get(key)
            if draft is None:
                return None
            updated = draft.model_copy(update={"status": status, "updated_at": utc_now()})  # type: ignore[arg-type]
            self._drafts[key] = updated
            return updated

    async def customer_texts_since(self, tenant_id: str, since: datetime) -> int:
        async with self._lock:
            return sum(
                1
                for (tenant, key), item in self._outbound.items()
                if tenant == tenant_id
                and key.startswith("customer:")
                and item["created_at"] >= since
            )

    async def claim_outbound(
        self, tenant_id: str, message_key: str, to_number: str, body: str, parts: int
    ) -> str:
        async with self._lock:
            key = (tenant_id, message_key)
            existing = self._outbound.get(key)
            if existing is not None:
                if existing["to_number"] != to_number or existing["body"] != body:
                    return "held_configuration_changed"
                return existing["status"] if existing["status"] != "claimed" else "unknown"
            used = sum(
                int(item["parts"])
                for (tenant, _), item in self._outbound.items()
                if tenant == tenant_id
                and item["created_at"] >= datetime.now(UTC) - timedelta(days=1)
            )
            if used + parts > 40:
                return "held_budget"
            self._outbound[key] = {
                "to_number": to_number,
                "body": body,
                "parts": parts,
                "status": "claimed",
                "provider_id": None,
                "created_at": utc_now(),
            }
            return "claimed"

    async def finish_outbound(
        self, tenant_id: str, message_key: str, status: str, provider_id: str | None = None
    ) -> None:
        async with self._lock:
            item = self._outbound.get((tenant_id, message_key))
            if item is not None:
                item["status"] = status
                item["provider_id"] = provider_id

    async def delete_older_than(self, days: int) -> None:
        if days < 1:
            raise ValueError("Retention must be at least one day")
        now = datetime.now(UTC)
        cutoff = now - timedelta(days=days)
        async with self._lock:
            self._contacts = {
                key: value
                for key, value in self._contacts.items()
                # An opt-out is the customer's instruction, not history: it
                # outlives retention, or a forgotten STOP means texting them
                # again.
                if value.updated_at >= cutoff or value.opted_out
            }
            self._events = {
                key: value for key, value in self._events.items() if value.occurred_at >= cutoff
            }
            self._requests = {
                key: value
                for key, value in self._requests.items()
                # A booking still ahead of us is not history: deleting the row
                # drops it from the shop's schedule before the customer arrives.
                if value.updated_at >= cutoff
                or _still_upcoming(value.booked_for, now)
                or _still_upcoming(value.booked_until, now)
            }
            self._drafts = {
                key: value for key, value in self._drafts.items() if value.updated_at >= cutoff
            }
            self._outbound = {
                key: value for key, value in self._outbound.items() if value["created_at"] >= cutoff
            }


class PostgresContactMemoryStore(PostgresAdminMemoryOpsMixin):
    """Durable tenant-scoped memory with retention and one-attempt sends."""

    def __init__(self, dsn: str, *, connect: Any = None) -> None:
        self._dsn = dsn
        self._connect = connect or psycopg.AsyncConnection.connect

    async def _connection(self):
        return await self._connect(
            self._dsn,
            connect_timeout=2,
            options="-c statement_timeout=1500 -c lock_timeout=1000",
        )

    async def initialize(self) -> None:
        async with await self._connection() as conn:
            await conn.execute(SCHEMA)

    async def upsert_contact(self, tenant_id: str, phone: str, role: str) -> Contact:
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO unified_contacts (tenant,phone,role) VALUES (%s,%s,%s) "
                "ON CONFLICT (tenant,phone) DO UPDATE SET role=EXCLUDED.role,"
                "updated_at=CURRENT_TIMESTAMP",
                (tenant_id, phone, role),
            )
            cursor = await conn.execute(
                "SELECT tenant,phone,role,facts,opted_out,created_at,updated_at "
                "FROM unified_contacts WHERE tenant=%s AND phone=%s",
                (tenant_id, phone),
            )
            row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Unified contact missing after upsert")
        return _contact_from_row(row)

    async def contact(self, tenant_id: str, phone: str) -> Contact | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT tenant,phone,role,facts,opted_out,created_at,updated_at "
                "FROM unified_contacts WHERE tenant=%s AND phone=%s",
                (tenant_id, phone),
            )
            row = await cursor.fetchone()
        return _contact_from_row(row) if row else None

    async def find_contact_by_name(self, tenant_id: str, name: str) -> Contact | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT tenant,phone,role,facts,opted_out,created_at,updated_at "
                "FROM unified_contacts WHERE tenant=%s AND lower(facts->>'name')=lower(%s) "
                "ORDER BY updated_at DESC LIMIT 1",
                (tenant_id, name.strip()),
            )
            row = await cursor.fetchone()
        return _contact_from_row(row) if row else None

    async def contacts(self, tenant_id: str, limit: int = 50) -> list[Contact]:
        if not 1 <= limit <= 100:
            raise ValueError("Contact limit must be between 1 and 100")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT tenant,phone,role,facts,opted_out,created_at,updated_at "
                "FROM unified_contacts WHERE tenant=%s ORDER BY updated_at DESC LIMIT %s",
                (tenant_id, limit),
            )
            rows = await cursor.fetchall()
        return [_contact_from_row(row) for row in rows]

    async def update_facts(self, tenant_id: str, phone: str, facts: dict[str, str]) -> Contact:
        clean = {key: value.strip() for key, value in facts.items() if value.strip()}
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO unified_contacts (tenant,phone,role,facts) VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (tenant,phone) DO UPDATE SET "
                "facts=unified_contacts.facts || EXCLUDED.facts,updated_at=CURRENT_TIMESTAMP",
                (tenant_id, phone, "customer", Jsonb(clean)),
            )
            cursor = await conn.execute(
                "SELECT tenant,phone,role,facts,opted_out,created_at,updated_at "
                "FROM unified_contacts WHERE tenant=%s AND phone=%s",
                (tenant_id, phone),
            )
            row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Unified contact missing after fact update")
        return _contact_from_row(row)

    async def set_opted_out(self, tenant_id: str, phone: str, opted_out: bool) -> None:
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO unified_contacts (tenant,phone,role,opted_out) VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (tenant,phone) DO UPDATE SET opted_out=EXCLUDED.opted_out,"
                "updated_at=CURRENT_TIMESTAMP",
                (tenant_id, phone, "customer", opted_out),
            )

    async def add_event(
        self,
        tenant_id: str,
        phone: str,
        event_id: str,
        kind: str,
        channel: str,
        payload: dict[str, Any],
        occurred_at: datetime | None = None,
    ) -> bool:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO unified_events "
                "(tenant,event_id,phone,kind,channel,payload,occurred_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING event_id",
                (
                    tenant_id,
                    event_id,
                    phone,
                    kind,
                    channel,
                    Jsonb(payload),
                    occurred_at or utc_now(),
                ),
            )
            return await cursor.fetchone() is not None

    async def timeline(self, tenant_id: str, phone: str, limit: int = 100) -> list[MemoryEvent]:
        if not 1 <= limit <= 500:
            raise ValueError("Timeline limit must be between 1 and 500")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT event_id,tenant,phone,kind,channel,payload,occurred_at "
                "FROM unified_events WHERE tenant=%s AND phone=%s "
                "ORDER BY occurred_at DESC LIMIT %s",
                (tenant_id, phone, limit),
            )
            rows = await cursor.fetchall()
        return [_event_from_row(row) for row in rows]

    async def recent_events(self, tenant_id: str, limit: int = 100) -> list[MemoryEvent]:
        if not 1 <= limit <= 500:
            raise ValueError("Event limit must be between 1 and 500")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT event_id,tenant,phone,kind,channel,payload,occurred_at "
                "FROM unified_events WHERE tenant=%s ORDER BY occurred_at DESC LIMIT %s",
                (tenant_id, limit),
            )
            rows = await cursor.fetchall()
        return [_event_from_row(row) for row in rows]

    async def count_inbound_messages(
        self, tenant_id: str, start: datetime, end: datetime
    ) -> int:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) FROM unified_events WHERE tenant=%s AND kind='message' "
                "AND occurred_at >= %s AND occurred_at < %s "
                "AND COALESCE(payload->>'direction','') <> 'outbound' "
                "AND COALESCE(payload->>'role','') <> 'owner'",
                (tenant_id, start, end),
            )
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def ensure_request(
        self,
        tenant_id: str,
        phone: str,
        description: str,
        *,
        urgency: str = "routine",
        source: str,
        external_id: str | None = None,
    ) -> tuple[StaffRequest, str]:
        try:
            async with await self._connection() as conn:
                async with conn.transaction():
                    if external_id:
                        cursor = await conn.execute(
                            "SELECT request_id,ref,tenant,phone,description,urgency,status,source,"
                            "external_id,booked_for,booked_until,created_at,updated_at "
                            "FROM unified_requests "
                            "WHERE tenant=%s AND source=%s AND external_id=%s",
                            (tenant_id, source, external_id),
                        )
                        row = await cursor.fetchone()
                        if row:
                            return _request_from_row(row), "duplicate"
                    cursor = await conn.execute(
                        "SELECT request_id,ref,tenant,phone,description,urgency,status,source,"
                        "external_id,booked_for,booked_until,created_at,updated_at "
                            "FROM unified_requests "
                        "WHERE tenant=%s AND phone=%s AND status='pending_staff_review' "
                        "ORDER BY created_at LIMIT 1 FOR UPDATE",
                        (tenant_id, phone),
                    )
                    row = await cursor.fetchone()
                    if row:
                        request = _request_from_row(row)
                        await conn.execute(
                            "UPDATE unified_requests SET updated_at=CURRENT_TIMESTAMP "
                            "WHERE tenant=%s AND request_id=%s",
                            (tenant_id, request.request_id),
                        )
                        return request, "reused"
                    request_id = uuid4().hex
                    ref = _request_ref()
                    await conn.execute(
                        "INSERT INTO unified_requests "
                        "(tenant,request_id,ref,phone,description,urgency,status,"
                        "source,external_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            tenant_id,
                            request_id,
                            ref,
                            phone,
                            description.strip()[:1000] or "Staff review requested.",
                            urgency,
                            "pending_staff_review",
                            source,
                            external_id,
                        ),
                    )
        except psycopg.errors.UniqueViolation:
            # The same inbound message can arrive twice at once; the second
            # insert loses the race against the unique constraint. Answer with
            # the row the winner wrote instead of failing the webhook.
            if not external_id:
                raise
            existing = await self.request_by_external_id(tenant_id, source, external_id)
            if existing is None:
                raise
            return existing, "duplicate"
        request = await self._request(tenant_id, request_id)
        if request is None:
            raise RuntimeError("Unified request missing after insert")
        return request, "created"

    async def request_by_external_id(
        self, tenant_id: str, source: str, external_id: str
    ) -> StaffRequest | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at "
                            "FROM unified_requests "
                "WHERE tenant=%s AND source=%s AND external_id=%s",
                (tenant_id, source, external_id),
            )
            row = await cursor.fetchone()
        return _request_from_row(row) if row else None

    async def _request(self, tenant_id: str, request_id: str) -> StaffRequest | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at "
                            "FROM unified_requests "
                "WHERE tenant=%s AND request_id=%s",
                (tenant_id, request_id),
            )
            row = await cursor.fetchone()
        return _request_from_row(row) if row else None

    async def requests(
        self, tenant_id: str, *, status: str | None = None, limit: int = 50
    ) -> list[StaffRequest]:
        if not 1 <= limit <= 100:
            raise ValueError("Request limit must be between 1 and 100")
        where = "tenant=%s" + (" AND status=%s" if status else "")
        params: tuple[Any, ...] = (tenant_id, status, limit) if status else (tenant_id, limit)
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at "
                "FROM unified_requests WHERE "
                + where
                + " ORDER BY created_at DESC LIMIT %s",
                params,
            )
            rows = await cursor.fetchall()
        return [_request_from_row(row) for row in rows]

    async def booked_between(
        self, tenant_id: str, start: datetime, end: datetime
    ) -> list[StaffRequest]:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at "
                            "FROM unified_requests "
                "WHERE tenant=%s AND booked_for IS NOT NULL AND booked_for >= %s "
                "AND booked_for < %s AND status <> 'hidden' ORDER BY booked_for LIMIT 100",
                (tenant_id, start, end),
            )
            rows = await cursor.fetchall()
        return [_request_from_row(row) for row in rows]

    async def set_booked_for(
        self, tenant_id: str, ref: str, when: datetime | None, until: datetime | None = None
    ) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        if not wanted:
            return None
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_requests SET booked_for=%s,booked_until=%s,"
                "updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant=%s AND (lower(ref)=%s OR request_id LIKE %s) "
                "RETURNING request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at",
                (when, until, tenant_id, wanted, wanted + "%"),
            )
            row = await cursor.fetchone()
        return _request_from_row(row) if row else None

    async def mark_request_done(self, tenant_id: str, ref: str) -> StaffRequest | None:
        wanted = _wanted_ref(ref)
        if not wanted:
            return None
        async with await self._connection() as conn:
            async with conn.transaction():
                # The owner is shown four characters of the ref, so a prefix is
                # the normal input. left() rather than LIKE so a % or _ they
                # typed cannot widen the match.
                cursor = await conn.execute(
                    "SELECT request_id FROM unified_requests WHERE tenant=%s "
                    "AND (left(lower(ref), %s)=%s OR left(request_id, %s)=%s) "
                    "ORDER BY created_at DESC LIMIT 2",
                    (tenant_id, len(wanted), wanted, len(wanted), wanted),
                )
                rows = await cursor.fetchall()
                # No job fits that code, or more than one does: close nothing
                # rather than guess which job the owner meant.
                if len(rows) != 1:
                    return None
                cursor = await conn.execute(
                    "UPDATE unified_requests SET status='done',updated_at=CURRENT_TIMESTAMP "
                    "WHERE tenant=%s AND request_id=%s "
                    "RETURNING request_id,ref,tenant,phone,description,urgency,status,source,"
                    "external_id,booked_for,booked_until,created_at,updated_at",
                    (tenant_id, rows[0][0]),
                )
                row = await cursor.fetchone()
        return _request_from_row(row) if row else None

    async def request_by_ref(self, tenant_id: str, ref: str) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        if not wanted:
            return None
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at "
                            "FROM unified_requests "
                "WHERE tenant=%s AND lower(ref)=%s LIMIT 1",
                (tenant_id, wanted),
            )
            row = await cursor.fetchone()
        return _request_from_row(row) if row else None

    async def set_request_status(
        self, tenant_id: str, ref: str, status: str
    ) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        if not wanted:
            return None
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_requests SET status=%s,updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant=%s AND lower(ref)=%s "
                "RETURNING request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at",
                (status, tenant_id, wanted),
            )
            row = await cursor.fetchone()
        return _request_from_row(row) if row else None

    async def event_by_id(self, tenant_id: str, event_id: str) -> MemoryEvent | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT event_id,tenant,phone,kind,channel,payload,occurred_at "
                "FROM unified_events WHERE tenant=%s AND event_id=%s",
                (tenant_id, event_id),
            )
            row = await cursor.fetchone()
        return _event_from_row(row) if row else None

    async def summary(self, tenant_id: str, start: datetime, end: datetime) -> dict[str, int]:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT "
                "count(*) FILTER (WHERE kind='call'), "
                "count(*) FILTER (WHERE kind='message'), "
                "(SELECT count(*) FROM unified_requests WHERE tenant=%s "
                "AND created_at BETWEEN %s AND %s) "
                "FROM unified_events WHERE tenant=%s AND occurred_at BETWEEN %s AND %s",
                (tenant_id, start, end, tenant_id, start, end),
            )
            row = await cursor.fetchone()
        return (
            {"calls": int(row[0]), "sms": int(row[1]), "requests": int(row[2])}
            if row
            else {
                "calls": 0,
                "sms": 0,
                "requests": 0,
            }
        )

    async def set_paused(self, tenant_id: str, paused: bool) -> None:
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO unified_shop_state (tenant,agent_paused) VALUES (%s,%s) "
                "ON CONFLICT (tenant) DO UPDATE SET agent_paused=EXCLUDED.agent_paused,"
                "updated_at=CURRENT_TIMESTAMP",
                (tenant_id, paused),
            )

    async def is_paused(self, tenant_id: str) -> bool:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT agent_paused FROM unified_shop_state WHERE tenant=%s", (tenant_id,)
            )
            row = await cursor.fetchone()
        return bool(row and row[0])

    async def create_draft(self, tenant_id: str, to_number: str, body: str) -> OutboundDraft:
        for _ in range(20):
            code = _draft_code()
            async with await self._connection() as conn:
                cursor = await conn.execute(
                    "INSERT INTO unified_outbound_drafts (tenant,code,to_number,body,status) "
                    "VALUES (%s,%s,%s,%s,'draft') ON CONFLICT DO NOTHING RETURNING "
                    "tenant,code,to_number,body,status,created_at,updated_at",
                    (tenant_id, code, to_number, body[:1000]),
                )
                row = await cursor.fetchone()
            if row:
                return _draft_from_row(row)
        raise RuntimeError("Could not allocate a draft confirmation code")

    async def draft(self, tenant_id: str, code: str) -> OutboundDraft | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT tenant,code,to_number,body,status,created_at,updated_at "
                "FROM unified_outbound_drafts WHERE tenant=%s AND code=%s",
                (tenant_id, code.strip().upper()),
            )
            row = await cursor.fetchone()
        return _draft_from_row(row) if row else None

    async def finish_draft(self, tenant_id: str, code: str, status: str) -> OutboundDraft | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_outbound_drafts SET status=%s,updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant=%s AND code=%s RETURNING "
                "tenant,code,to_number,body,status,created_at,updated_at",
                (status, tenant_id, code.strip().upper()),
            )
            row = await cursor.fetchone()
        return _draft_from_row(row) if row else None

    async def customer_texts_since(self, tenant_id: str, since: datetime) -> int:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) FROM unified_outbound WHERE tenant=%s "
                "AND message_key LIKE 'customer:%%' AND created_at >= %s",
                (tenant_id, since),
            )
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def claim_outbound(
        self, tenant_id: str, message_key: str, to_number: str, body: str, parts: int
    ) -> str:
        async with await self._connection() as conn:
            async with conn.transaction():
                cursor = await conn.execute(
                    "SELECT to_number,body,status FROM unified_outbound "
                    "WHERE tenant=%s AND message_key=%s FOR UPDATE",
                    (tenant_id, message_key),
                )
                existing = await cursor.fetchone()
                if existing:
                    if existing[0] != to_number or existing[1] != body:
                        return "held_configuration_changed"
                    return existing[2] if existing[2] != "claimed" else "unknown"
                cursor = await conn.execute(
                    "SELECT COALESCE(SUM(parts),0) FROM unified_outbound "
                    "WHERE tenant=%s AND created_at > CURRENT_TIMESTAMP - INTERVAL '1 day'",
                    (tenant_id,),
                )
                used = int((await cursor.fetchone())[0])
                if used + parts > 40:
                    return "held_budget"
                await conn.execute(
                    "INSERT INTO unified_outbound (tenant,message_key,to_number,body,parts,status) "
                    "VALUES (%s,%s,%s,%s,%s,'claimed')",
                    (tenant_id, message_key, to_number, body, parts),
                )
                return "claimed"

    async def finish_outbound(
        self, tenant_id: str, message_key: str, status: str, provider_id: str | None = None
    ) -> None:
        async with await self._connection() as conn:
            await conn.execute(
                "UPDATE unified_outbound SET status=%s,provider_id=%s,updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant=%s AND message_key=%s",
                (status, provider_id, tenant_id, message_key),
            )

    async def delete_older_than(self, days: int) -> None:
        if days < 1:
            raise ValueError("Retention must be at least one day")
        async with await self._connection() as conn:
            await conn.execute(
                "DELETE FROM unified_events WHERE occurred_at < "
                "CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')",
                (days,),
            )
            await conn.execute(
                "DELETE FROM unified_requests WHERE updated_at < "
                "CURRENT_TIMESTAMP - (%s * INTERVAL '1 day') "
                "AND (booked_for IS NULL OR booked_for < CURRENT_TIMESTAMP) "
                "AND (booked_until IS NULL OR booked_until < CURRENT_TIMESTAMP)",
                (days,),
            )
            await conn.execute(
                "DELETE FROM unified_outbound_drafts WHERE updated_at < "
                "CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')",
                (days,),
            )
            await conn.execute(
                "DELETE FROM unified_outbound WHERE created_at < "
                "CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')",
                (days,),
            )
            await conn.execute(
                "DELETE FROM unified_contacts WHERE updated_at < "
                "CURRENT_TIMESTAMP - (%s * INTERVAL '1 day') AND opted_out = FALSE",
                (days,),
            )


def store_for_dsn(dsn: str | None) -> ContactMemoryStore:
    return PostgresContactMemoryStore(dsn) if dsn else InMemoryContactMemoryStore()
