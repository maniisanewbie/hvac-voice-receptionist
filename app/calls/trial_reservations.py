"""Trial minutes held for calls that are in flight, shared across replicas.

A trial's total is `max_minutes` of billed time. Saved reports only say what
earlier calls spent, so a call admitted now must hold the seconds it may spend
until its own report lands. Holding them in this process was enough for one
replica and wrong for two: ten calls arriving together each read the same
remaining minutes, and a second replica read nothing at all.

When `CALL_STATE_DATABASE_URL` is set, `reserve` decides in one statement that
Postgres executes atomically for the whole deployment: it adds the requested
seconds to the shop's live reservations only if the trial's total still fits,
and returns the grant or nothing. Two replicas admitting the same shop at the
same instant serialize on a per-shop advisory lock, so the second one sees the
first one's row and is refused rather than granted the same minutes again.

A row carries `expires_at` so a process that dies mid-call cannot hold minutes
for ever: an expired reservation stops counting and is deleted. Rows are
removed when their call ends, which is after the call's report is written, so
the saved usage includes the call before its reservation stops counting.

Failure behaviour, which is what an outage costs:

- The shared store cannot answer (database unreachable, lock timeout, table
  missing). The call is still answered, capped at its per-call cap, and its
  seconds are held in this process's own ledger instead. This process keeps
  enforcing the trial's total; a second replica cannot see those seconds until
  the shared store answers again. The fallback is logged at ERROR, never
  silent, and is not sticky: the next call tries the shared store first.
- Nothing is known at all (no saved usage, no earlier reading, no reservation).
  The call runs on its per-call cap and the admission is logged at ERROR as
  unmetered. Refusing the call would drop a paying shop's caller over a
  database problem, which is the worse failure for a receptionist.

Without a database this module keeps the ledger in the process, which is the
documented single-replica deployment: the total is still enforced, but only
against calls this process admitted.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# A call cannot outlive its per-call cap (5 minutes by default), so a
# reservation older than this belongs to a call whose process is gone.
RESERVATION_TTL_SECONDS = 900.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS trial_reservations (
    session_id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    reserved_seconds DOUBLE PRECISION NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    reserved_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS trial_reservations_tenant
    ON trial_reservations (tenant, expires_at);
"""

# One statement makes the whole decision: the row is inserted only when the
# saved usage plus this shop's live reservations plus the request still fit the
# trial's total. The advisory lock taken just before it is what makes the sum
# below safe to read; both run in the same transaction.
RESERVE_SQL = """
INSERT INTO trial_reservations (session_id, tenant, reserved_seconds, expires_at)
SELECT %s, %s, %s, CURRENT_TIMESTAMP + (%s * INTERVAL '1 second')
WHERE %s + (
        SELECT COALESCE(sum(reserved_seconds), 0)
          FROM trial_reservations
         WHERE tenant = %s AND expires_at > CURRENT_TIMESTAMP
      ) + %s <= %s
RETURNING reserved_seconds
"""

LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext(%s))"

RESERVED_SQL = """
SELECT COALESCE(sum(reserved_seconds), 0)
  FROM trial_reservations
 WHERE tenant = %s AND expires_at > CURRENT_TIMESTAMP
"""

PRUNE_SQL = "DELETE FROM trial_reservations WHERE expires_at <= CURRENT_TIMESTAMP"


class TrialReservations(Protocol):
    """Seconds held for calls in flight on one shop's trial."""

    async def reserve(
        self,
        session_id: str,
        tenant_id: str,
        seconds: float,
        *,
        used_seconds: float,
        cap_seconds: float,
    ) -> float | None:
        """Hold `seconds` if the trial still fits them; None when it does not."""
        ...

    async def reserved(self, tenant_id: str) -> float:
        """Seconds currently held for this shop's calls in flight."""
        ...

    async def release(self, session_id: str) -> None:
        """Stop holding the seconds for a call that has ended."""
        ...


class InProcessTrialReservations:
    """This process's ledger: the single-replica deployment and the fallback."""

    def __init__(self, ttl_seconds: float = RESERVATION_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        # session_id -> (tenant id, seconds, monotonic deadline)
        self._rows: dict[str, tuple[str, float, float]] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [k for k, row in self._rows.items() if row[2] <= now]:
            del self._rows[key]

    def _held(self, tenant_id: str) -> float:
        return sum(row[1] for row in self._rows.values() if row[0] == tenant_id)

    async def reserve(
        self,
        session_id: str,
        tenant_id: str,
        seconds: float,
        *,
        used_seconds: float,
        cap_seconds: float,
    ) -> float | None:
        self._prune()
        if session_id in self._rows:
            # The claim already guarantees one admission per session; a second
            # reservation for the same session would count its minutes twice.
            return None
        if used_seconds + self._held(tenant_id) + seconds > cap_seconds:
            return None
        self._rows[session_id] = (tenant_id, seconds, time.monotonic() + self._ttl)
        return seconds

    async def reserved(self, tenant_id: str) -> float:
        self._prune()
        return self._held(tenant_id)

    async def release(self, session_id: str) -> None:
        self._rows.pop(session_id, None)


class PostgresTrialReservations:
    """Trial minutes held in Postgres, so every replica sees the same total."""

    def __init__(
        self, dsn: str, *, connect: Any = None, ttl_seconds: float = RESERVATION_TTL_SECONDS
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

    async def reserve(
        self,
        session_id: str,
        tenant_id: str,
        seconds: float,
        *,
        used_seconds: float,
        cap_seconds: float,
    ) -> float | None:
        if not self._ready:
            # Startup may not have reached the table (a slow or recovering
            # database); the first call creates it rather than leaving the
            # whole deployment on the in-process ledger.
            await self.initialize()
        async with await self._connection() as connection:
            async with connection.transaction():
                await connection.execute(LOCK_SQL, (tenant_id,))
                await connection.execute(PRUNE_SQL)
                cursor = await connection.execute(
                    RESERVE_SQL,
                    (
                        session_id,
                        tenant_id,
                        seconds,
                        self._ttl,
                        used_seconds,
                        tenant_id,
                        seconds,
                        cap_seconds,
                    ),
                )
                row = await cursor.fetchone()
        return float(row[0]) if row is not None else None

    async def reserved(self, tenant_id: str) -> float:
        if not self._ready:
            await self.initialize()
        async with await self._connection() as connection:
            cursor = await connection.execute(RESERVED_SQL, (tenant_id,))
            row = await cursor.fetchone()
        return float(row[0]) if row is not None else 0.0

    async def release(self, session_id: str) -> None:
        async with await self._connection() as connection:
            await connection.execute(
                "DELETE FROM trial_reservations WHERE session_id = %s", (session_id,)
            )


def trial_reservations_for(settings: Any, *, connect: Any = None) -> TrialReservations:
    """The shared ledger when Postgres is configured, otherwise this process only."""
    dsn = getattr(settings, "call_state_database_url", None)
    if dsn is None:
        return InProcessTrialReservations()
    return PostgresTrialReservations(dsn.get_secret_value(), connect=connect)


async def initialize_trial_reservations(dsn: str) -> None:
    """Create the reservation table; part of the idempotent startup schema pass.

    A database that is not answering must not turn startup into a failure: the
    service keeps its in-process ledger until the table is reachable.
    """
    try:
        # Bounded like the claim store's pass: a database that is not answering
        # must not turn startup into a failure, and the service keeps its
        # in-process ledger until the table is reachable.
        async with asyncio.timeout(1.0):
            await PostgresTrialReservations(dsn).initialize()
    except Exception as exc:  # the service falls back to its in-process ledger
        logger.warning("Shared trial reservations unavailable (%s)", type(exc).__name__)
