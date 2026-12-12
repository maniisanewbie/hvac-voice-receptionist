"""Shops kept in the database, one row each.

The tenants file describes the shops a deployment starts with. This table is
what the admin page writes when someone adds a second shop, so a new shop can go
live without editing a secret and restarting the app.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    tenant text PRIMARY KEY,
    config jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
"""


class InMemoryTenantRecordStore:
    """Same interface as the Postgres store, for tests and single-process runs."""

    def __init__(self) -> None:
        self._rows: dict[str, dict[str, Any]] = {}

    async def initialize(self) -> None:
        return None

    async def list(self) -> list[dict[str, Any]]:
        return [json.loads(json.dumps(row)) for row in self._rows.values()]

    async def get(self, tenant_id: str) -> dict[str, Any] | None:
        row = self._rows.get(tenant_id)
        return json.loads(json.dumps(row)) if row is not None else None

    async def upsert(self, config: dict[str, Any]) -> None:
        self._rows[str(config["id"])] = json.loads(json.dumps(config))

    async def delete(self, tenant_id: str) -> bool:
        return self._rows.pop(str(tenant_id), None) is not None


class PostgresTenantRecordStore:
    """Durable shop records. Writes are upserts keyed by the shop id."""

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

    async def list(self) -> list[dict[str, Any]]:
        conn = await self._connection()
        try:
            rows = await conn.fetch("SELECT config FROM tenants ORDER BY created_at, tenant")
        finally:
            await conn.close()
        return [
            json.loads(row["config"]) if isinstance(row["config"], str) else row["config"]
            for row in rows
        ]

    async def get(self, tenant_id: str) -> dict[str, Any] | None:
        conn = await self._connection()
        try:
            row = await conn.fetchrow("SELECT config FROM tenants WHERE tenant=$1", tenant_id)
        finally:
            await conn.close()
        if row is None:
            return None
        return json.loads(row["config"]) if isinstance(row["config"], str) else row["config"]

    async def upsert(self, config: dict[str, Any]) -> None:
        conn = await self._connection()
        try:
            await conn.execute(
                "INSERT INTO tenants (tenant, config) VALUES ($1, $2::jsonb) "
                "ON CONFLICT (tenant) DO UPDATE SET config=EXCLUDED.config, updated_at=now()",
                str(config["id"]),
                json.dumps(config),
            )
        finally:
            await conn.close()

    async def delete(self, tenant_id: str) -> bool:
        conn = await self._connection()
        try:
            result = await conn.execute("DELETE FROM tenants WHERE tenant=$1", str(tenant_id))
        finally:
            await conn.close()
        return result.rsplit(" ", 1)[-1] not in {"0", ""}
