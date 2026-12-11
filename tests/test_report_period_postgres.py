"""The period reads use a tenant filter and real timestamps before the limit."""

import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from app.reporting.outbox import ReportOutbox


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_period_filters_tenant_and_half_open_dates_before_limit():
    db = ReportOutbox(os.environ["LOCAL_TEST_POSTGRES_DSN"])
    await db.initialize()
    tenant, other = uuid4().hex, uuid4().hex
    start = datetime(2050, 2, 1, tzinfo=UTC)
    end = datetime(2050, 3, 1, tzinfo=UTC)
    async with await db._connection() as conn:
        for shop, key, stamp in (
            (tenant, "start", "2050-02-01T05:30:00+05:30"),
            (tenant, "end", "2050-03-01T00:00:00Z"),
            (tenant, "old", "2050-01-31T23:59:59Z"),
            (other, "newer", "2050-02-28T00:00:00Z"),
            (other, "phone", "2050-02-27T00:00:00Z"),
            (other, "legacy-no-date", None),
        ):
            await conn.execute(
                "INSERT INTO call_reports (tenant, call_id, payload) VALUES (%s, %s, %s)",
                (shop, key, Jsonb({"tenant_id": shop, "call_id": key, "ended_at": stamp,
                                 "channel": "phone" if key in ("start", "phone") else "browser"})),
            )
    try:
        big = uuid4().hex
        async with await db._connection() as conn:
            await conn.execute(
                "INSERT INTO call_reports (tenant, call_id, payload) "
                "SELECT %s, i::text, '{}'::jsonb FROM generate_series(1, 51) i", (big,),
            )
        rows = await db.reports_in_period(start, end, tenant_id=tenant, limit=1)
        assert [row["call_id"] for row in rows] == ["start"]
        other_rows = await db.reports_in_period(start, end, tenant_id=other, limit=10)
        assert {r["call_id"] for r in other_rows} == {"newer", "phone", "legacy-no-date"}
        assert await db.latest_phone_reports([tenant, other, big, "empty"]) == {
            tenant: start, other: datetime(2050, 2, 27, tzinfo=UTC), "empty": None,
        }
    finally:
        async with await db._connection() as conn:
            await conn.execute(
                "DELETE FROM call_reports WHERE tenant IN (%s,%s,%s)", (tenant, other, big)
            )
