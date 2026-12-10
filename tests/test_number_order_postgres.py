"""Optional local-only verification of the shared reservation and restart behavior."""

import asyncio
import os
from uuid import uuid4

import pytest

from app.admin.setup import PostgresSetupStore


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_two_stores_cannot_claim_the_same_number():
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    first = PostgresSetupStore(dsn)
    second = PostgresSetupStore(dsn)
    await first.initialize()
    suffix = uuid4().hex
    tenant = f"test-shop-{suffix}"
    number = f"test-number-{suffix}"
    a, b = await asyncio.gather(
        first.claim_number_order(tenant, number, "reference-A"),
        second.claim_number_order(tenant, number, "reference-B"),
    )
    assert a != b
    ref = "reference-A" if a else "reference-B"
    restarted = PostgresSetupStore(dsn)
    assert not await restarted.claim_number_order("another-shop", number, "duplicate")
    assert await restarted.recent_number_orders(tenant) == [(number, ref, "unconfirmed", "")]
    await restarted.set_number_order_status(number, ref, "pending", "carrier-order")
    assert await first.recent_number_orders(tenant) == [(number, ref, "pending", "carrier-order")]
