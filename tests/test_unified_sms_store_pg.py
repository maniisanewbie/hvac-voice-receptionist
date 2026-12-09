"""The Postgres backend paths that a unit test can reach with a fake driver."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import psycopg
import pytest

from app.unified_sms.models import StaffRequest
from app.unified_sms.store import PostgresContactMemoryStore


class FakeCursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return [] if self._row is None else [self._row]


class FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConnection:
    """Answers each execute() from a script of rows and exceptions."""

    def __init__(self, script):
        self._script = list(script)
        self.executed: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def transaction(self):
        return FakeTransaction()

    async def execute(self, sql, params=None):
        self.executed.append(" ".join(sql.split()))
        step = self._script.pop(0) if self._script else None
        if isinstance(step, Exception):
            raise step
        return FakeCursor(step)


def request_row():
    now = datetime.now(UTC)
    return (
        "request-1",
        "ab12cd34",
        "shop-a",
        "+15550000001",
        "AC not cooling",
        "routine",
        "pending_staff_review",
        "sms",
        "msg-1",
        now,
        now,
    )


def store_with(*connections):
    pending = list(connections)

    async def connect(*args, **kwargs):
        return pending.pop(0)

    return PostgresContactMemoryStore("postgresql://example/db", connect=connect)


def test_a_duplicate_delivery_that_loses_the_insert_race_answers_duplicate():
    """Two simultaneous deliveries: the loser must not surface as a 500."""

    class LosingInsert(psycopg.errors.UniqueViolation):
        pass

    first = FakeConnection([None, None, LosingInsert("duplicate key")])
    second = FakeConnection([request_row()])
    store = store_with(first, second)

    request, outcome = asyncio.run(
        store.ensure_request(
            "shop-a",
            "+15550000001",
            "AC not cooling",
            source="sms",
            external_id="msg-1",
        )
    )

    assert outcome == "duplicate"
    assert isinstance(request, StaffRequest)
    assert request.request_id == "request-1"
    assert any("INSERT INTO unified_requests" in sql for sql in first.executed)


def test_a_duplicate_that_cannot_be_read_back_still_raises():
    class LosingInsert(psycopg.errors.UniqueViolation):
        pass

    first = FakeConnection([None, None, LosingInsert("duplicate key")])
    second = FakeConnection([None])
    store = store_with(first, second)

    with pytest.raises(psycopg.errors.UniqueViolation):
        asyncio.run(
            store.ensure_request(
                "shop-a",
                "+15550000001",
                "AC not cooling",
                source="sms",
                external_id="msg-1",
            )
        )
