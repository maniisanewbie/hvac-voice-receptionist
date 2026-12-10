"""The shop setup checklist, and the record of who did each step.

Six steps, five of which the admin page can do through the Telnyx API. The
sixth, forwarding the shop's own phone system to its new number, is theirs:
the page says so plainly instead of showing a button that cannot work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import psycopg

SCHEMA = """
CREATE TABLE IF NOT EXISTS shop_setup (
    tenant TEXT NOT NULL,
    step TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    actor TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant, step)
);
CREATE TABLE IF NOT EXISTS shop_number_orders (
    phone_number TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    reference TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unconfirmed',
    provider_id TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

# Ordered as an owner works through them.
STEPS: tuple[tuple[str, str, bool], ...] = (
    ("number_bought", "Number bought", False),
    ("connection_attached", "Voice connection attached", False),
    ("profile_set", "Messaging profile set", False),
    ("verification_filed", "Toll-free verification filed", False),
    ("webhook_wired", "Text webhook wired", False),
    ("forwarding_done", "Shop forwards its own line to the new number", True),
)

STEP_KEYS = tuple(key for key, _label, _manual in STEPS)
# A step that ends in one of these is not finished, whatever else is true.
UNFINISHED = {"failed", "rejected", "pending", "not_filed", "unknown"}


@dataclass(frozen=True)
class Step:
    status: str
    detail: str = ""
    actor: str = ""
    at: datetime | None = None

    @property
    def done(self) -> bool:
        return self.status == "done"


@dataclass(frozen=True)
class ShopSetup:
    tenant_id: str
    steps: dict[str, Step] = field(default_factory=dict)

    def step(self, key: str) -> Step:
        return self.steps.get(key, Step(status="not_done"))

    @property
    def complete(self) -> bool:
        return all(self.step(key).done for key in STEP_KEYS)


def checklist(setup: ShopSetup) -> list[dict[str, Any]]:
    """Each step with what the page shows: label, state, detail, who and when."""
    rows = []
    for key, label, manual in STEPS:
        step = setup.step(key)
        rows.append(
            {
                "key": key,
                "label": label,
                "manual": manual,
                "done": step.done,
                "status": step.status,
                "detail": step.detail,
                "actor": step.actor,
                "at": step.at.isoformat() if step.at else "",
            }
        )
    return rows


def normalise_status(status: str) -> str:
    """Keep provider statuses verbatim, but never call an unfinished step done."""
    value = (status or "").strip().lower()
    if value in UNFINISHED:
        return value
    return "done" if value in {"done", "approved", "accepted", "active"} else value


class InMemorySetupStore:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], Step] = {}

    async def initialize(self) -> None:
        return None

    async def record(
        self, tenant_id: str, step: str, status: str, *, detail: str = "", actor: str = ""
    ) -> Step:
        if step not in STEP_KEYS:
            raise ValueError(f"Unknown setup step: {step}")
        saved = Step(
            status=normalise_status(status),
            detail=detail[:300],
            actor=actor[:80],
            at=datetime.now(UTC),
        )
        self._rows[(tenant_id, step)] = saved
        return saved

    async def load(self, tenant_id: str) -> ShopSetup:
        steps = {
            key: step for (tenant, key), step in self._rows.items() if tenant == tenant_id
        }
        return ShopSetup(tenant_id=tenant_id, steps=steps)


class PostgresSetupStore:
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

    async def record(
        self, tenant_id: str, step: str, status: str, *, detail: str = "", actor: str = ""
    ) -> Step:
        if step not in STEP_KEYS:
            raise ValueError(f"Unknown setup step: {step}")
        saved = Step(
            status=normalise_status(status),
            detail=detail[:300],
            actor=actor[:80],
            at=datetime.now(UTC),
        )
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO shop_setup (tenant,step,status,detail,actor,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,CURRENT_TIMESTAMP) "
                "ON CONFLICT (tenant,step) DO UPDATE SET status=EXCLUDED.status,"
                "detail=EXCLUDED.detail,actor=EXCLUDED.actor,"
                "updated_at=CURRENT_TIMESTAMP",
                (tenant_id, step, saved.status, saved.detail, saved.actor),
            )
        return saved

    async def load(self, tenant_id: str) -> ShopSetup:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT step,status,detail,actor,updated_at FROM shop_setup "
                "WHERE tenant=%s",
                (tenant_id,),
            )
            rows = await cursor.fetchall()
        steps = {
            row[0]: Step(status=row[1], detail=row[2] or "", actor=row[3] or "", at=row[4])
            for row in rows
        }
        return ShopSetup(tenant_id=tenant_id, steps=steps)


    async def claim_number_order(self, tenant: str, number: str, reference: str) -> bool:
        """Commit the claim before contacting Telnyx. A restart never frees it."""
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO shop_number_orders (phone_number, tenant, reference) "
                "VALUES (%s,%s,%s) ON CONFLICT (phone_number) DO NOTHING RETURNING reference",
                (number, tenant, reference),
            )
            return await cursor.fetchone() is not None

    async def set_number_order_status(
        self, number: str, reference: str, status: str, provider_id: str
    ) -> None:
        async with await self._connection() as conn:
            await conn.execute(
                "UPDATE shop_number_orders SET status=%s, provider_id=%s "
                "WHERE phone_number=%s AND reference=%s",
                (status, provider_id, number, reference),
            )

    async def recent_number_orders(self, tenant: str) -> list[tuple[str, str, str, str]]:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT phone_number, reference, status, provider_id FROM shop_number_orders "
                "WHERE tenant=%s ORDER BY created_at DESC LIMIT 10",
                (tenant,),
            )
            return await cursor.fetchall()
