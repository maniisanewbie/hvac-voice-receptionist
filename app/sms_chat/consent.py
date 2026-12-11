"""Consent ledger: the evidence a toll-free verification and a carrier ask for.

Kept separately from the 28-day message store because the Telemarketing Sales
Rule requires 60 months of records (16 CFR 310.5), and a purged thread must not
take the proof of consent with it.

One row per (tenant, sender): the opt-in source, the exact wording shown, when
it happened, and every STOP/START since.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

ConsentEvent = Literal["opt_in", "stop", "start", "help"]

# The ledger has to survive five years, so it cannot grow without limit and it
# cannot drop its beginning either: the first entry is the original consent.
HISTORY_LIMIT = 200


def trim_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the first event (the original consent) plus the newest ones."""
    if len(history) <= HISTORY_LIMIT:
        return history
    return history[:1] + history[-(HISTORY_LIMIT - 1) :]

SCHEMA = """
CREATE TABLE IF NOT EXISTS sms_consent (
    tenant TEXT NOT NULL,
    phone TEXT NOT NULL,
    opt_in_source TEXT NOT NULL DEFAULT '',
    opt_in_wording TEXT NOT NULL DEFAULT '',
    opt_in_at TIMESTAMPTZ,
    opted_out BOOLEAN NOT NULL DEFAULT FALSE,
    history JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, phone)
);
"""


class ConsentRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    phone: str
    opt_in_source: str = ""
    opt_in_wording: str = ""
    opt_in_at: datetime | None = None
    opted_out: bool = False
    history: list[dict[str, Any]] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def add(self, event: ConsentEvent, *, note: str = "") -> ConsentRecord:
        history = list(self.history)
        history.append({"event": event, "at": datetime.now(UTC).isoformat(), "note": note[:200]})
        return self.model_copy(
            update={
                "history": trim_history(history),
                "opted_out": True
                if event == "stop"
                else False
                if event == "start"
                else self.opted_out,
                "updated_at": datetime.now(UTC),
            }
        )


class ConsentStore(Protocol):
    async def initialize(self) -> None: ...

    async def record(
        self, tenant_id: str, phone: str, event: ConsentEvent, *, note: str = ""
    ) -> ConsentRecord: ...

    async def record_opt_in(
        self, tenant_id: str, phone: str, *, source: str, wording: str
    ) -> ConsentRecord: ...

    async def get(self, tenant_id: str, phone: str) -> ConsentRecord | None: ...

    async def list(self, tenant_id: str, limit: int = 50) -> list[ConsentRecord]: ...

    async def purge(self, tenant_id: str, phone: str) -> None: ...


class InMemoryConsentStore:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], ConsentRecord] = {}
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        return None

    async def record(
        self, tenant_id: str, phone: str, event: ConsentEvent, *, note: str = ""
    ) -> ConsentRecord:
        async with self._lock:
            record = self._rows.get((tenant_id, phone)) or ConsentRecord(
                tenant_id=tenant_id, phone=phone
            )
            record = record.add(event, note=note)
            self._rows[(tenant_id, phone)] = record
            return record

    async def record_opt_in(
        self, tenant_id: str, phone: str, *, source: str, wording: str
    ) -> ConsentRecord:
        async with self._lock:
            record = self._rows.get((tenant_id, phone)) or ConsentRecord(
                tenant_id=tenant_id, phone=phone
            )
            history = list(record.history)
            history.append(
                {
                    "event": "opt_in",
                    "at": datetime.now(UTC).isoformat(),
                    "note": source[:200],
                }
            )
            record = record.model_copy(
                update={
                    "opt_in_source": source[:200],
                    "opt_in_wording": wording[:500],
                    "opt_in_at": datetime.now(UTC),
                    "history": trim_history(history),
                    "opted_out": False,
                    "updated_at": datetime.now(UTC),
                }
            )
            self._rows[(tenant_id, phone)] = record
            return record

    async def get(self, tenant_id: str, phone: str) -> ConsentRecord | None:
        async with self._lock:
            return self._rows.get((tenant_id, phone))

    async def list(self, tenant_id: str, limit: int = 50) -> list[ConsentRecord]:
        async with self._lock:
            rows = [row for (tenant, _), row in self._rows.items() if tenant == tenant_id]
        return sorted(rows, key=lambda item: item.updated_at, reverse=True)[:limit]

    async def purge(self, tenant_id: str, phone: str) -> None:
        async with self._lock:
            self._rows.pop((tenant_id, phone), None)


class PostgresConsentStore:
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

    async def _read(
        self, conn: Any, tenant_id: str, phone: str, *, for_update: bool = False
    ) -> ConsentRecord | None:
        # A writer must lock the row before rebuilding the history, otherwise
        # two events arriving at once (a STOP and a START, or the same STOP
        # twice) both read the old history and the second one erases the first.
        sql = (
            "SELECT tenant,phone,opt_in_source,opt_in_wording,opt_in_at,opted_out,history,"
            "updated_at FROM sms_consent WHERE tenant=%s AND phone=%s"
        )
        if for_update:
            sql += " FOR UPDATE"
        cursor = await conn.execute(sql, (tenant_id, phone))
        row = await cursor.fetchone()
        if row is None:
            return None
        return ConsentRecord(
            tenant_id=row[0],
            phone=row[1],
            opt_in_source=row[2],
            opt_in_wording=row[3],
            opt_in_at=row[4],
            opted_out=row[5],
            history=list(row[6] or []),
            updated_at=row[7],
        )

    async def record(
        self, tenant_id: str, phone: str, event: ConsentEvent, *, note: str = ""
    ) -> ConsentRecord:
        async with await self._connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO sms_consent (tenant,phone) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                    (tenant_id, phone),
                )
                current = await self._read(conn, tenant_id, phone, for_update=True)
                record = (current or ConsentRecord(tenant_id=tenant_id, phone=phone)).add(
                    event, note=note
                )
                await conn.execute(
                    "UPDATE sms_consent SET opted_out=%s,history=%s,updated_at=CURRENT_TIMESTAMP "
                    "WHERE tenant=%s AND phone=%s",
                    (record.opted_out, Jsonb(record.history), tenant_id, phone),
                )
        return record

    async def record_opt_in(
        self, tenant_id: str, phone: str, *, source: str, wording: str
    ) -> ConsentRecord:
        async with await self._connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO sms_consent (tenant,phone) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                    (tenant_id, phone),
                )
                current = await self._read(
                    conn, tenant_id, phone, for_update=True
                ) or ConsentRecord(tenant_id=tenant_id, phone=phone)
                history = list(current.history)
                history.append(
                    {
                        "event": "opt_in",
                        "at": datetime.now(UTC).isoformat(),
                        "note": source[:200],
                    }
                )
                await conn.execute(
                    "UPDATE sms_consent SET opt_in_source=%s,opt_in_wording=%s,"
                    "opt_in_at=CURRENT_TIMESTAMP,opted_out=FALSE,history=%s,"
                    "updated_at=CURRENT_TIMESTAMP WHERE tenant=%s AND phone=%s",
                    (source[:200], wording[:500], Jsonb(trim_history(history)), tenant_id, phone),
                )
                updated = await self._read(conn, tenant_id, phone)
        if updated is None:
            raise RuntimeError("Consent row missing after opt-in")
        return updated

    async def get(self, tenant_id: str, phone: str) -> ConsentRecord | None:
        async with await self._connection() as conn:
            return await self._read(conn, tenant_id, phone)

    async def list(self, tenant_id: str, limit: int = 50) -> list[ConsentRecord]:
        if not 1 <= limit <= 200:
            raise ValueError("Consent list limit must be 1-200")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT tenant,phone,opt_in_source,opt_in_wording,opt_in_at,opted_out,history,"
                "updated_at FROM sms_consent WHERE tenant=%s ORDER BY updated_at DESC LIMIT %s",
                (tenant_id, limit),
            )
            rows = await cursor.fetchall()
        return [
            ConsentRecord(
                tenant_id=row[0],
                phone=row[1],
                opt_in_source=row[2],
                opt_in_wording=row[3],
                opt_in_at=row[4],
                opted_out=row[5],
                history=list(row[6] or []),
                updated_at=row[7],
            )
            for row in rows
        ]

    async def purge(self, tenant_id: str, phone: str) -> None:
        async with await self._connection() as conn:
            await conn.execute(
                "DELETE FROM sms_consent WHERE tenant=%s AND phone=%s", (tenant_id, phone)
            )
