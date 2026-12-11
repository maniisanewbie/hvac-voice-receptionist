"""Admin-side memory edits shared by both unified memory backends.

Kept out of `store.py` so the send path stays untouched. The admin service is
the only caller; each method is a single atomic operation and returns a value
that says whether it applied.
"""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Jsonb

from app.unified_sms.models import StaffRequest, utc_now

HIDDEN = "hidden"


class AdminMemoryOpsMixin:
    """In-process implementations for `InMemoryContactMemoryStore`."""

    async def delete_fact(self, tenant_id: str, phone: str, field: str) -> Any:
        async with self._lock:
            contact = self._contacts.get((tenant_id, phone))
            if contact is None:
                return None
            facts = dict(contact.facts)
            if field not in facts:
                return contact
            facts.pop(field)
            updated = contact.model_copy(update={"facts": facts, "updated_at": utc_now()})
            self._contacts[(tenant_id, phone)] = updated
            return updated

    async def set_request_description(
        self, tenant_id: str, ref: str, description: str
    ) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        async with self._lock:
            for key, request in self._requests.items():
                if request.tenant_id == tenant_id and request.ref.casefold() == wanted:
                    updated = request.model_copy(
                        update={"description": description, "updated_at": utc_now()}
                    )
                    self._requests[key] = updated
                    return updated
        return None

    async def hide_request(self, tenant_id: str, ref: str) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        async with self._lock:
            for key, request in self._requests.items():
                if request.tenant_id == tenant_id and request.ref.casefold() == wanted:
                    updated = request.model_copy(update={"status": HIDDEN, "updated_at": utc_now()})
                    self._requests[key] = updated
                    return updated
        return None

    async def edit_event_text(self, tenant_id: str, event_id: str, text: str) -> bool:
        async with self._lock:
            event = self._events.get((tenant_id, event_id))
            if event is None:
                return False
            payload = dict(event.payload)
            payload["text"] = text
            payload["admin_edited"] = True
            self._events[(tenant_id, event_id)] = event.model_copy(update={"payload": payload})
            return True

    async def delete_event(self, tenant_id: str, event_id: str) -> bool:
        async with self._lock:
            return self._events.pop((tenant_id, event_id), None) is not None

    async def set_event_status(self, tenant_id: str, event_id: str, status: str) -> bool:
        async with self._lock:
            event = self._events.get((tenant_id, event_id))
            if event is None:
                return False
            payload = dict(event.payload)
            payload["status"] = status
            self._events[(tenant_id, event_id)] = event.model_copy(update={"payload": payload})
            return True

    async def apply_receipt(self, tenant_id: str, provider_id: str, status: str) -> bool:
        async with self._lock:
            for key, event in self._events.items():
                if key[0] != tenant_id:
                    continue
                if event.payload.get("provider_id") != provider_id:
                    continue
                payload = dict(event.payload)
                payload["status"] = status
                payload["receipt_at"] = utc_now().isoformat()
                self._events[key] = event.model_copy(update={"payload": payload})
                return True
        return False


class PostgresAdminMemoryOpsMixin:
    """SQL implementations for `PostgresContactMemoryStore`."""

    async def delete_fact(self, tenant_id: str, phone: str, field: str) -> Any:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_contacts SET facts = facts - %s, updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant=%s AND phone=%s "
                "RETURNING tenant,phone,role,facts,opted_out,created_at,updated_at",
                (field, tenant_id, phone),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        from app.unified_sms.store import _contact_from_row

        return _contact_from_row(row)

    async def set_request_description(
        self, tenant_id: str, ref: str, description: str
    ) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_requests SET description=%s, updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant=%s AND lower(ref)=%s "
                "RETURNING request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at",
                (description, tenant_id, wanted),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        from app.unified_sms.store import _request_from_row

        return _request_from_row(row)

    async def hide_request(self, tenant_id: str, ref: str) -> StaffRequest | None:
        wanted = ref.strip().removeprefix("REQ-").casefold()
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_requests SET status=%s, updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant=%s AND lower(ref)=%s "
                "RETURNING request_id,ref,tenant,phone,description,urgency,status,source,"
                "external_id,booked_for,booked_until,created_at,updated_at",
                (HIDDEN, tenant_id, wanted),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        from app.unified_sms.store import _request_from_row

        return _request_from_row(row)

    async def edit_event_text(self, tenant_id: str, event_id: str, text: str) -> bool:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_events SET payload = payload || %s "
                "WHERE tenant=%s AND event_id=%s RETURNING event_id",
                (Jsonb({"text": text, "admin_edited": True}), tenant_id, event_id),
            )
            return await cursor.fetchone() is not None

    async def set_event_status(self, tenant_id: str, event_id: str, status: str) -> bool:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_events SET payload = payload || %s "
                "WHERE tenant=%s AND event_id=%s RETURNING event_id",
                (Jsonb({"status": status}), tenant_id, event_id),
            )
            return await cursor.fetchone() is not None

    async def delete_event(self, tenant_id: str, event_id: str) -> bool:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM unified_events WHERE tenant=%s AND event_id=%s RETURNING event_id",
                (tenant_id, event_id),
            )
            return await cursor.fetchone() is not None

    async def apply_receipt(self, tenant_id: str, provider_id: str, status: str) -> bool:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE unified_events SET payload = payload || %s "
                "WHERE tenant=%s AND payload->>'provider_id'=%s RETURNING event_id",
                (
                    Jsonb({"status": status, "receipt_at": utc_now().isoformat()}),
                    tenant_id,
                    provider_id,
                ),
            )
            return await cursor.fetchone() is not None
