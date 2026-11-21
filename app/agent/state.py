"""Postgres snapshots keyed by tenant and opaque call identity, never caller ID.

Use a restricted application database role. Payloads contain PII; do not log
connection strings or payloads. A new phone call cannot restore another call.
"""
from __future__ import annotations

import json
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.agent.intake import CallIntake

SCHEMA = """
CREATE TABLE IF NOT EXISTS call_state (
    tenant TEXT NOT NULL,
    call_id TEXT NOT NULL,
    intake JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, call_id)
)
"""


class PostgresCallStateStore:
    def __init__(self, dsn: str, *, connect: Any = None) -> None:
        self._dsn = dsn
        self._connect = connect or psycopg.AsyncConnection.connect

    async def _connection(self):
        return await self._connect(
            self._dsn, connect_timeout=2,
            options="-c statement_timeout=1500 -c lock_timeout=1000",
        )

    async def initialize(self) -> None:
        async with await self._connection() as connection:
            await connection.execute(SCHEMA)

    async def load(self, tenant_id: str | None, call_id: str) -> CallIntake | None:
        async with await self._connection() as connection:
            cursor = await connection.execute(
                "SELECT intake FROM call_state WHERE tenant=%s AND call_id=%s",
                (tenant_id or "", call_id),
            )
            row = await cursor.fetchone()
        return CallIntake.model_validate(row[0]) if row else None

    async def save(self, tenant_id: str | None, call_id: str, intake: CallIntake) -> None:
        payload = json.loads(intake.model_dump_json())
        async with await self._connection() as connection:
            await connection.execute(
                "INSERT INTO call_state (tenant, call_id, intake) VALUES (%s, %s, %s) "
                "ON CONFLICT(tenant, call_id) DO UPDATE SET "
                "intake=excluded.intake, updated_at=CURRENT_TIMESTAMP",
                (tenant_id or "", call_id, Jsonb(payload)),
            )

    async def delete_older_than(self, days: int) -> None:
        if days < 1:
            raise ValueError("Retention must be at least one day")
        async with await self._connection() as connection:
            await connection.execute(
                "DELETE FROM call_state WHERE updated_at < "
                "CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')", (days,),
            )


def state_key(call) -> str:
    # Provider session identity survives a dependency rebuild, unlike a fresh UUID.
    return f"{call.channel}:{call.provider_session_id or call.call_id}"
