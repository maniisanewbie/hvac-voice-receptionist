"""Postgres snapshots keyed by tenant and opaque call identity, never caller ID.

Use a restricted application database role. Payloads contain PII; do not log
connection strings or payloads. A new phone call cannot restore another call.

Connections come from one lazily opened pool per DSN (min_size 1): call-state
saves happen on every delegated turn, so per-operation connects add the TCP +
auth round trip to each one. The `connect=` constructor argument keeps the
legacy per-operation connection path for tests and one-off scripts.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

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

_CONNECT_OPTIONS = "-c statement_timeout=1500 -c lock_timeout=1000"

_pools: dict[str, AsyncConnectionPool] = {}
_pool_locks: dict[str, asyncio.Lock] = {}


async def _pool_for(dsn: str) -> AsyncConnectionPool:
    pool = _pools.get(dsn)
    if pool is not None:
        return pool
    lock = _pool_locks.setdefault(dsn, asyncio.Lock())
    async with lock:
        pool = _pools.get(dsn)
        if pool is None:
            pool = AsyncConnectionPool(
                dsn,
                min_size=1,
                open=False,
                kwargs={"connect_timeout": 2, "options": _CONNECT_OPTIONS},
            )
            await pool.open()
            _pools[dsn] = pool
    return pool


async def close_pools() -> None:
    """Close every open pool; call from application shutdown."""
    for dsn, pool in list(_pools.items()):
        await pool.close()
        del _pools[dsn]


async def store_connection(dsn: str, *, connect: Any = None):
    """A pooled connection for the shared Postgres stores.

    `connect` keeps the legacy per-operation path for tests and one-off
    scripts; the pool is the normal route.
    """
    if connect is not None:
        return await connect(
            dsn, connect_timeout=2,
            options=_CONNECT_OPTIONS,
        )
    pool = await _pool_for(dsn)
    return pool.connection()


class PostgresCallStateStore:
    def __init__(self, dsn: str, *, connect: Any = None) -> None:
        self._dsn = dsn
        self._connect = connect

    async def _connection(self):
        return await store_connection(self._dsn, connect=self._connect)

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
