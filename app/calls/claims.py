"""Who owns an in-flight call, so two processes cannot both take it.

The dedupe and concurrency guards used to live only in one process. With a
second replica the guards were blind to each other: a webhook retried onto the
other replica was admitted a second time, and the concurrency cap applied once
per replica instead of once per deployment.

When `CALL_STATE_DATABASE_URL` is set the claim lives in Postgres, next to the
call state and reports that already require it. Without it the guard stays in
this process, which is the documented single-replica deployment. A claim row
outlives its call by `CLAIM_TTL_SECONDS`: a released row still answers "this
session was handled" to a retried webhook, and it is pruned after the TTL.

Every method is best-effort: `PhoneCallService` falls back to the in-process
store if the shared one raises, because a database problem must never stop a
call from being answered.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# A duplicate webhook arrives within seconds; an hour is the same window the
# in-process dedupe has always used, and it keeps a retried delivery from
# starting a second call after the first one has already ended.
CLAIM_TTL_SECONDS = 3600.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS call_claims (
    session_id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    released_at TIMESTAMPTZ
)
"""


class CallClaims(Protocol):
    """Shared claim on one call session."""

    async def claim(self, session_id: str, tenant_id: str) -> bool:
        """True when this process owns the session; False when it was seen before."""
        ...

    async def active(self, tenant_id: str | None = None) -> int:
        """Calls claimed and not yet released, for this shop or for everything."""
        ...

    async def release(self, session_id: str) -> None:
        """Mark the call finished; the session still counts as seen."""
        ...

    async def forget(self, session_id: str) -> None:
        """Drop the claim entirely, for a session this process refused."""
        ...


class InProcessCallClaims:
    """Per-process claims: correct for the supported single-replica deployment."""

    def __init__(self, ttl_seconds: float = CLAIM_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._claims: dict[str, list[Any]] = {}

    def _prune(self) -> None:
        cutoff = time.monotonic() - self._ttl
        for key in [k for k, item in self._claims.items() if item[1] < cutoff]:
            del self._claims[key]

    async def claim(self, session_id: str, tenant_id: str) -> bool:
        self._prune()
        if session_id in self._claims:
            return False
        self._claims[session_id] = [tenant_id, time.monotonic(), False]
        return True

    async def active(self, tenant_id: str | None = None) -> int:
        self._prune()
        return sum(
            1
            for claim_tenant, _at, released in self._claims.values()
            if not released and (tenant_id is None or claim_tenant == tenant_id)
        )

    async def release(self, session_id: str) -> None:
        item = self._claims.get(session_id)
        if item is not None:
            item[2] = True

    async def forget(self, session_id: str) -> None:
        self._claims.pop(session_id, None)


class PostgresCallClaims:
    """Claims in Postgres, so every replica sees the same in-flight calls."""

    def __init__(
        self, dsn: str, *, connect: Any = None, ttl_seconds: float = CLAIM_TTL_SECONDS
    ) -> None:
        self._dsn = dsn
        self._connect = connect
        self._ttl = ttl_seconds
        self._ready = False

    async def _connection(self):
        from app.agent.state import store_connection

        return await store_connection(self._dsn, connect=self._connect)

    async def initialize(self) -> None:
        try:
            async with await self._connection() as connection:
                await connection.execute(SCHEMA)
        except Exception:
            # `CREATE TABLE IF NOT EXISTS` is not atomic against an identical
            # concurrent create, so when two replicas start together the loser
            # gets a duplicate-key error for a table that now exists. One retry
            # settles it; a second failure is a real problem and is raised.
            async with await self._connection() as connection:
                await connection.execute(SCHEMA)
        self._ready = True

    async def claim(self, session_id: str, tenant_id: str) -> bool:
        if not self._ready:
            # Startup may not have reached the table (a slow or recovering
            # database); the first claim creates it rather than leaving every
            # call on the in-process guard for the life of the process.
            await self.initialize()
        async with await self._connection() as connection:
            await connection.execute(
                "DELETE FROM call_claims WHERE claimed_at < "
                "CURRENT_TIMESTAMP - (%s * INTERVAL '1 second')",
                (self._ttl,),
            )
            cursor = await connection.execute(
                "INSERT INTO call_claims (session_id, tenant) VALUES (%s, %s) "
                "ON CONFLICT (session_id) DO NOTHING",
                (session_id, tenant_id),
            )
            return cursor.rowcount == 1

    async def active(self, tenant_id: str | None = None) -> int:
        query = (
            "SELECT count(*) FROM call_claims WHERE released_at IS NULL AND claimed_at > "
            "CURRENT_TIMESTAMP - (%s * INTERVAL '1 second')"
        )
        params: list[Any] = [self._ttl]
        if tenant_id is not None:
            query += " AND tenant = %s"
            params.append(tenant_id)
        async with await self._connection() as connection:
            cursor = await connection.execute(query, tuple(params))
            row = await cursor.fetchone()
        return int(row[0]) if row is not None else 0

    async def release(self, session_id: str) -> None:
        async with await self._connection() as connection:
            await connection.execute(
                "UPDATE call_claims SET released_at = CURRENT_TIMESTAMP "
                "WHERE session_id = %s AND released_at IS NULL",
                (session_id,),
            )

    async def forget(self, session_id: str) -> None:
        async with await self._connection() as connection:
            await connection.execute(
                "DELETE FROM call_claims WHERE session_id = %s", (session_id,)
            )


async def call_claims_for(settings: Any, *, connect: Any = None) -> CallClaims:
    """The shared store when Postgres is configured, otherwise this process only."""
    dsn = getattr(settings, "call_state_database_url", None)
    if dsn is None:
        return InProcessCallClaims()
    return PostgresCallClaims(dsn.get_secret_value(), connect=connect)


async def initialize_call_claims(dsn: str) -> None:
    """Create the claims table; part of the idempotent startup schema pass.

    Bounded well inside the startup deadline so a database that is not
    answering cannot turn startup into a failure: the service keeps the
    in-process guard until the table is reachable.
    """
    try:
        async with asyncio.timeout(1.0):
            await PostgresCallClaims(dsn).initialize()
    except Exception as exc:  # the service falls back to in-process claims
        logger.warning("Shared call claims unavailable (%s)", type(exc).__name__)
