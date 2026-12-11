"""Texts on the shared number that could not be given to a shop.

Nothing here is answered. A text from a number that is a client of two shops,
or of none, is held with the reason, shown in the admin, and left alone until a
person assigns it to a shop.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

UNASSIGNED = "unassigned"
AMBIGUOUS = "ambiguous"
ASSIGNED = "assigned"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sms_inbox (
    id text PRIMARY KEY,
    from_number text NOT NULL,
    body text NOT NULL,
    received_at timestamptz NOT NULL,
    status text NOT NULL,
    candidates text[] NOT NULL DEFAULT '{}',
    owners text[] NOT NULL DEFAULT '{}',
    assigned_tenant text,
    assigned_at timestamptz,
    asked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sms_inbox_open ON sms_inbox (status, received_at DESC);
"""


@dataclass
class InboxItem:
    id: str
    from_number: str
    body: str
    received_at: datetime
    status: str
    candidates: list[str] = field(default_factory=list)
    owners: list[str] = field(default_factory=list)
    assigned_tenant: str | None = None
    assigned_at: datetime | None = None
    asked_at: datetime | None = None


def _row_to_item(row: dict[str, Any]) -> InboxItem:
    def as_list(value: Any) -> list[str]:
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                return []
            return [str(item) for item in parsed] if isinstance(parsed, list) else []
        return [str(item) for item in value] if value else []

    return InboxItem(
        id=str(row["id"]),
        from_number=str(row["from_number"]),
        body=str(row["body"]),
        received_at=row["received_at"],
        status=str(row["status"]),
        candidates=as_list(row.get("candidates")),
        owners=as_list(row.get("owners")),
        assigned_tenant=row.get("assigned_tenant"),
        assigned_at=row.get("assigned_at"),
        asked_at=row.get("asked_at"),
    )


class InMemorySmsInbox:
    def __init__(self) -> None:
        self._items: dict[str, InboxItem] = {}

    async def initialize(self) -> None:
        return None

    async def add(
        self,
        item_id: str,
        from_number: str,
        body: str,
        status: str,
        *,
        candidates: tuple[str, ...] = (),
        owners: tuple[str, ...] = (),
        received_at: datetime | None = None,
    ) -> bool:
        if item_id in self._items:
            return False
        self._items[item_id] = InboxItem(
            id=item_id,
            from_number=from_number,
            body=body,
            received_at=received_at or datetime.now(UTC),
            status=status,
            candidates=list(candidates),
            owners=list(owners),
        )
        return True

    async def list(self, *, statuses: tuple[str, ...] = (UNASSIGNED, AMBIGUOUS), limit: int = 50):
        rows = [item for item in self._items.values() if item.status in statuses]
        return sorted(rows, key=lambda item: item.received_at, reverse=True)[:limit]

    async def get(self, item_id: str) -> InboxItem | None:
        return self._items.get(item_id)

    async def assign(self, item_id: str, tenant_id: str) -> InboxItem | None:
        item = self._items.get(item_id)
        if item is None:
            return None
        item.status = ASSIGNED
        item.assigned_tenant = tenant_id
        item.assigned_at = datetime.now(UTC)
        return item

    async def mark_asked(self, item_id: str) -> None:
        item = self._items.get(item_id)
        if item is not None:
            item.asked_at = datetime.now(UTC)

    async def open_count(self) -> int:
        return sum(1 for item in self._items.values() if item.status in {UNASSIGNED, AMBIGUOUS})


class PostgresSmsInbox:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    async def _connection(self):
        import asyncpg

        return await asyncpg.connect(self._dsn, timeout=10)

    async def initialize(self) -> None:
        conn = await self._connection()
        try:
            await conn.execute(SCHEMA)
        finally:
            await conn.close()

    async def add(
        self,
        item_id: str,
        from_number: str,
        body: str,
        status: str,
        *,
        candidates: tuple[str, ...] = (),
        owners: tuple[str, ...] = (),
        received_at: datetime | None = None,
    ) -> bool:
        conn = await self._connection()
        try:
            result = await conn.execute(
                "INSERT INTO sms_inbox (id, from_number, body, received_at, status, candidates,"
                " owners) VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (id) DO NOTHING",
                item_id,
                from_number,
                body,
                received_at or datetime.now(UTC),
                status,
                list(candidates),
                list(owners),
            )
        finally:
            await conn.close()
        return result.endswith("1")

    async def list(self, *, statuses: tuple[str, ...] = (UNASSIGNED, AMBIGUOUS), limit: int = 50):
        conn = await self._connection()
        try:
            rows = await conn.fetch(
                "SELECT * FROM sms_inbox WHERE status = ANY($1::text[])"
                " ORDER BY received_at DESC LIMIT $2",
                list(statuses),
                limit,
            )
        finally:
            await conn.close()
        return [_row_to_item(dict(row)) for row in rows]

    async def get(self, item_id: str) -> InboxItem | None:
        conn = await self._connection()
        try:
            row = await conn.fetchrow("SELECT * FROM sms_inbox WHERE id=$1", item_id)
        finally:
            await conn.close()
        return _row_to_item(dict(row)) if row is not None else None

    async def assign(self, item_id: str, tenant_id: str) -> InboxItem | None:
        conn = await self._connection()
        try:
            row = await conn.fetchrow(
                "UPDATE sms_inbox SET status=$2, assigned_tenant=$3, assigned_at=now()"
                " WHERE id=$1 RETURNING *",
                item_id,
                ASSIGNED,
                tenant_id,
            )
        finally:
            await conn.close()
        return _row_to_item(dict(row)) if row is not None else None

    async def mark_asked(self, item_id: str) -> None:
        conn = await self._connection()
        try:
            await conn.execute("UPDATE sms_inbox SET asked_at=now() WHERE id=$1", item_id)
        finally:
            await conn.close()

    async def open_count(self) -> int:
        conn = await self._connection()
        try:
            row = await conn.fetchrow(
                "SELECT count(*) AS n FROM sms_inbox WHERE status = ANY($1::text[])",
                [UNASSIGNED, AMBIGUOUS],
            )
        finally:
            await conn.close()
        return int(row["n"]) if row is not None else 0
