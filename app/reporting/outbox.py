"""Durable report outbox. Accepted means sink acceptance, not human receipt.

Claim-before-send prevents concurrent duplicate attempts. A crash or uncertain
send stays `sending`/`unknown` and is NOT replayed automatically. Replaying a
pending/failed item requires exactly the same destination fingerprint.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from app.agent.state import PostgresCallStateStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS summary_attempts (
    tenant TEXT NOT NULL, call_id TEXT NOT NULL,
    attempted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, call_id)
);
CREATE TABLE IF NOT EXISTS call_reports (
    tenant TEXT NOT NULL, call_id TEXT NOT NULL, payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, call_id)
);
CREATE TABLE IF NOT EXISTS report_outbox (
    tenant TEXT NOT NULL, call_id TEXT NOT NULL, sink TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, call_id, sink)
)
"""


def sinks(reporter: Any) -> list[Any]:
    return list(reporter._reporters) if hasattr(reporter, "_reporters") else [reporter]


def sink_id(reporter: Any) -> str:
    target = {
        key: str(getattr(reporter, key, ""))
        for key in ("_path", "_to", "_url", "_sender", "_host", "_port", "_dry_run")
    }
    raw = type(reporter).__name__ + json.dumps(target, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


class ReportOutbox(PostgresCallStateStore):
    async def initialize(self) -> None:
        await super().initialize()
        async with await self._connection() as conn:
            await conn.execute(SCHEMA)
            # Tables created before retention existed have no write time; give
            # them one so old rows age out instead of living forever.
            await conn.execute(
                "ALTER TABLE call_reports ADD COLUMN IF NOT EXISTS created_at "
                "TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP"
            )

    async def delete_older_than(self, days: int) -> None:
        """Delete finished reports and their outbox rows past the window.

        Caller reports carry a name, a callback number and a service address,
        so they are kept for a window and then removed rather than accumulating
        in the database forever.
        """
        if days < 1:
            raise ValueError("Retention must be at least one day")
        window = "CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')"
        async with await self._connection() as conn:
            await conn.execute(f"DELETE FROM call_reports WHERE created_at < {window}", (days,))
            await conn.execute(f"DELETE FROM report_outbox WHERE updated_at < {window}", (days,))
            await conn.execute(
                f"DELETE FROM summary_attempts WHERE attempted_at < {window}", (days,)
            )

    async def claim_summary(self, tenant: str | None, call_id: str) -> bool:
        """Durable one-attempt budget. An uncertain model request is never retried."""
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO summary_attempts (tenant, call_id) VALUES (%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING call_id",
                (tenant or "", call_id),
            )
            return await cursor.fetchone() is not None

    async def recent_reports(self, limit: int = 20) -> list[dict]:
        if not 1 <= limit <= 50:
            raise ValueError("Report limit must be between 1 and 50")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT r.payload || jsonb_build_object('delivery_status', COALESCE("
                "(SELECT jsonb_object_agg(o.sink,o.status) FROM report_outbox o "
                "WHERE o.tenant=r.tenant AND o.call_id=r.call_id), '{}'::jsonb)) "
                "FROM call_reports r ORDER BY r.payload->>'ended_at' DESC LIMIT %s",
                (limit,),
            )
            return [row[0] for row in await cursor.fetchall()]

    async def recent_tenant_reports(self, tenant_id: str, limit: int = 20) -> list[dict]:
        if not tenant_id or not 1 <= limit <= 50:
            raise ValueError("A tenant id and report limit between 1 and 50 are required")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT r.payload || jsonb_build_object('delivery_status', COALESCE("
                "(SELECT jsonb_object_agg(o.sink,o.status) FROM report_outbox o "
                "WHERE o.tenant=r.tenant AND o.call_id=r.call_id), '{}'::jsonb)) "
                "FROM call_reports r WHERE r.tenant=%s AND r.payload->>'tenant_id'=%s "
                "ORDER BY r.payload->>'ended_at' DESC LIMIT %s",
                (tenant_id, tenant_id, limit),
            )
            return [row[0] for row in await cursor.fetchall()]

    async def reports_in_period(
        self, start: datetime, end: datetime, *, tenant_id: str | None, limit: int
    ) -> list[dict]:
        # Missing timestamps might belong to the requested period. Include those rows
        # so a completeness-sensitive caller cannot mistake them for absent reports.
        date = "(payload->>'ended_at')::timestamptz"
        sql = ("SELECT payload FROM call_reports WHERE "
               f"({date} IS NULL OR ({date} >= %s AND {date} < %s)) ")
        params: tuple[Any, ...] = (start, end)
        if tenant_id is not None:
            sql += "AND tenant=%s "
            params += (tenant_id,)
        async with await self._connection() as conn:
            cursor = await conn.execute(sql + "LIMIT %s", (*params, limit))
            return [row[0] for row in await cursor.fetchall()]

    async def latest_phone_reports(self, tenant_ids: list[str]) -> dict[str, datetime | None]:
        """Latest saved phone report where the tenant has at most 50 retained reports.

        No key means the shop exceeds the bound; a null timestamp means the
        full retained set was checked and had no phone reports.
        """
        if not tenant_ids:
            return {}
        if len(tenant_ids) > 12:
            return {}
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT shops.id, COUNT(r.payload), MAX(CASE WHEN "
                "r.payload->>'channel'='phone' AND r.payload->>'tenant_id'=shops.id "
                "THEN (r.payload->>'ended_at')::timestamptz END) "
                "FROM unnest(%s::text[]) AS shops(id) LEFT JOIN LATERAL ("
                "SELECT payload FROM call_reports WHERE tenant=shops.id ORDER BY call_id LIMIT 51"
                ") r ON TRUE GROUP BY shops.id",
                (tenant_ids,),
            )
            rows = await cursor.fetchall()
            return {tenant: stamp for tenant, count, stamp in rows if count <= 50}

    async def enqueue(self, report: Any, reporters: list[Any]) -> None:
        tenant = report.tenant_id or ""
        payload = Jsonb(json.loads(report.model_dump_json()))
        async with await self._connection() as conn:
            inserted = await conn.execute(
                "INSERT INTO call_reports (tenant, call_id, payload) VALUES (%s, %s, %s) "
                "ON CONFLICT (tenant, call_id) DO NOTHING RETURNING call_id",
                (tenant, report.call_id, payload),
            )
            if await inserted.fetchone() is None:
                # Existing report's audience is immutable too. A repeat teardown
                # cannot silently give old caller data to a changed destination.
                return
            for reporter in reporters:
                await conn.execute(
                    "INSERT INTO report_outbox (tenant, call_id, sink) VALUES (%s, %s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (tenant, report.call_id, sink_id(reporter)),
                )

    async def claim(self, tenant: str | None, call_id: str, sink: str) -> bool:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE report_outbox SET status='sending', attempts=attempts+1, "
                "updated_at=CURRENT_TIMESTAMP WHERE tenant=%s AND call_id=%s AND sink=%s "
                "AND status IN ('pending', 'failed') RETURNING sink",
                (tenant or "", call_id, sink),
            )
            return await cursor.fetchone() is not None

    async def finish(self, tenant: str | None, call_id: str, sink: str, status: str) -> None:
        if status not in {
            "accepted",
            "saved",
            "failed",
            "unknown",
            "dry_run",
            "disabled",
            "held_budget",
            "held_storage",
            "held_configuration",
            "held_configuration_changed",
            "held_consent",
            "held_tenant",
            "opted_out",
        }:
            status = "unknown"
        async with await self._connection() as conn:
            await conn.execute(
                "UPDATE report_outbox SET status=%s, updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant=%s AND call_id=%s AND sink=%s",
                (status, tenant or "", call_id, sink),
            )

    async def read(self, tenant: str | None, call_id: str) -> tuple[dict, dict] | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT payload FROM call_reports WHERE tenant=%s AND call_id=%s",
                (tenant or "", call_id),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            cursor = await conn.execute(
                "SELECT sink,status FROM report_outbox WHERE tenant=%s AND call_id=%s",
                (tenant or "", call_id),
            )
            outcomes = dict(await cursor.fetchall())
            return row[0], outcomes
