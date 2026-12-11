"""Postgres call-state store pooling: one pool per DSN, legacy connect path kept."""

from typing import ClassVar

import app.agent.state as state_module
from app.agent.intake import CallIntake
from app.agent.state import PostgresCallStateStore


class FakeConnection:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def __aenter__(self) -> "FakeConnection":
        return self

    async def __aexit__(self, *args) -> bool:
        return False

    async def execute(self, statement: str, params=None) -> None:
        self.statements.append(statement)


class FakePool:
    created: ClassVar[list["FakePool"]] = []

    def __init__(self, dsn: str, **kwargs) -> None:
        self.dsn = dsn
        self.kwargs = kwargs
        self.opened = False
        FakePool.created.append(self)

    async def open(self) -> None:
        self.opened = True

    def connection(self) -> FakeConnection:
        return FakeConnection()


def fake_pool_module(monkeypatch) -> None:
    FakePool.created = []
    monkeypatch.setattr(state_module, "AsyncConnectionPool", FakePool)
    monkeypatch.setattr(state_module, "_pools", {})
    monkeypatch.setattr(state_module, "_pool_locks", {})


async def test_store_shares_one_pool_per_dsn(monkeypatch) -> None:
    fake_pool_module(monkeypatch)
    store = PostgresCallStateStore("postgresql://shop-db")

    await store.save("shop-a", "call-1", CallIntake())
    await store.save("shop-a", "call-1", CallIntake())

    assert len(FakePool.created) == 1
    pool = FakePool.created[0]
    assert pool.opened and pool.kwargs["min_size"] == 1
    assert "statement_timeout=1500" in pool.kwargs["kwargs"]["options"]


async def test_store_pools_keyed_by_dsn(monkeypatch) -> None:
    fake_pool_module(monkeypatch)

    await PostgresCallStateStore("postgresql://one").initialize()
    await PostgresCallStateStore("postgresql://two").initialize()

    assert {pool.dsn for pool in FakePool.created} == {"postgresql://one", "postgresql://two"}


async def test_legacy_connect_path_still_used_when_given(monkeypatch) -> None:
    fake_pool_module(monkeypatch)
    calls = []

    async def legacy_connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return FakeConnection()

    store = PostgresCallStateStore("postgresql://shop-db", connect=legacy_connect)
    await store.save("shop-a", "call-1", CallIntake())

    assert len(calls) == 1
    assert FakePool.created == []


async def test_close_pools_closes_and_clears(monkeypatch) -> None:
    fake_pool_module(monkeypatch)
    closed = []

    async def aclose(self):
        closed.append(self.dsn)

    FakePool.close = aclose
    try:
        await PostgresCallStateStore("postgresql://one").initialize()
        await state_module.close_pools()
        assert closed == ["postgresql://one"]
        assert state_module._pools == {}
    finally:
        del FakePool.close
