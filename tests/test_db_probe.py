import asyncio
from types import SimpleNamespace

import pytest

from app.core import db_probe
from app.core.db_probe import StageResult, format_probe, probe_database, probe_target

DSN = "postgresql://avnadmin:secretpass@db.example.com:20654/defaultdb?sslmode=require"


def test_probe_target_strips_credentials():
    assert probe_target(DSN) == "db.example.com:20654"
    assert "secretpass" not in probe_target(DSN)
    assert "avnadmin" not in probe_target(DSN)


def test_format_probe_never_contains_credentials():
    target = probe_target(DSN)
    line = format_probe(
        target,
        [
            StageResult("dns", True, 3),
            StageResult("tcp", True, 41),
            StageResult("tls", True, 210),
            StageResult("auth", False, 4002, "TimeoutError"),
        ],
    )
    assert line == (
        "Postgres probe db.example.com:20654 "
        "dns=OK(3ms) tcp=OK(41ms) tls=OK(210ms) auth=FAIL(TimeoutError,4002ms)"
    )
    assert "secretpass" not in line
    assert "avnadmin" not in line


async def test_probe_stops_after_first_failure(monkeypatch):
    calls = []

    async def fake_getaddrinfo(host, port, type=None):
        calls.append("dns")
        raise OSError("no dns")

    async def fake_open_connection(*args, **kwargs):
        calls.append("tcp/tls")
        raise AssertionError("must not run after dns failure")

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)

    target, results = await probe_database(DSN)
    assert target == "db.example.com:20654"
    assert [r.stage for r in results] == ["dns"]
    assert results[0].ok is False
    assert results[0].error == "OSError"
    assert calls == ["dns"]


async def test_probe_all_stages_pass(monkeypatch):
    class Writer:
        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def fake_getaddrinfo(host, port, type=None):
        return [(2, 1, 6, "", (host, port))]

    async def fake_open_connection(*args, **kwargs):
        return None, Writer()

    class FakeConn:
        async def execute(self, sql):
            assert sql == "SELECT 1"

        async def close(self):
            pass

    async def fake_connect(dsn, connect_timeout):
        assert "secretpass" in dsn  # the real DSN reaches psycopg, just never logs
        return FakeConn()

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
    monkeypatch.setattr(db_probe.psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    _target, results = await probe_database(DSN)
    assert [r.stage for r in results] == ["dns", "tcp", "tls", "auth"]
    assert all(r.ok for r in results)


async def test_recovery_sets_ready_after_retry(monkeypatch):
    from app import main

    app = SimpleNamespace(state=SimpleNamespace(call_state_ready=False))
    attempts = []

    async def fake_probe(dsn):
        return "db.example.com:20654", [StageResult("auth", False, 4002, "TimeoutError")]

    async def fake_init(dsn):
        attempts.append(dsn)
        if len(attempts) < 2:
            raise TimeoutError

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("app.core.db_probe.probe_database", fake_probe)
    monkeypatch.setattr(main, "_init_durable_stores", fake_init)
    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)

    await main._postgres_recovery(app, DSN, first_delay=0.01, deadline_seconds=60)
    assert len(attempts) == 2
    assert app.state.call_state_ready is True
    assert sleeps[0] == pytest.approx(0.01)


async def test_recovery_gives_up_after_deadline(monkeypatch, caplog):
    from app import main

    app = SimpleNamespace(state=SimpleNamespace(call_state_ready=False))

    async def fake_probe(dsn):
        return "db.example.com:20654", [StageResult("tcp", False, 12, "OSError")]

    async def fake_init(dsn):
        raise OSError("no route")

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr("app.core.db_probe.probe_database", fake_probe)
    monkeypatch.setattr(main, "_init_durable_stores", fake_init)
    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    ticks = iter([0.0] * 200 + [4000.0] * 200)
    monkeypatch.setattr(main.time, "monotonic", lambda: next(ticks))

    with caplog.at_level("ERROR"):
        await main._postgres_recovery(app, DSN, first_delay=0.01, deadline_seconds=60)
    assert app.state.call_state_ready is False
    assert any("gave up" in record.message for record in caplog.records)
