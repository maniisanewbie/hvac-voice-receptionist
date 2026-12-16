"""Parallel admission against a real Postgres: the trial total and the claim.

The unit tests pin the statements; these pin the behaviour that only a real
database can show, because the guarantee is that Postgres serializes two
replicas for us:

- forty admissions for one shop, through two independent connection sources,
  can never hold more than the trial has left;
- two processes racing for the same call session: exactly one wins.

Set `TEST_POSTGRES_DSN` to run them against an existing database. Otherwise a
throwaway Postgres is started from the `pgserver` dev dependency, and the file
is skipped where that cannot run.
"""

import asyncio
import os
import pathlib
import subprocess
import sys

import pytest
from psycopg import AsyncConnection

import app.calls.phone as phone_module
from app.calls.claims import PostgresCallClaims
from app.calls.trial_reservations import PostgresTrialReservations
from tests.test_openai_sip import sign
from tests.test_phone_calls import incoming_payload, make_service, make_tenant

TRIAL_CAP_SECONDS = 1800.0


def live_trial(max_minutes: float = 30.0, max_call_seconds: float = 300.0):
    from datetime import UTC, datetime, timedelta

    from app.tenants.models import TrialConfig

    now = datetime.now(UTC)
    return TrialConfig(
        started_at=now - timedelta(hours=1),
        ends_at=now + timedelta(days=2),
        max_minutes=max_minutes,
        max_call_seconds=max_call_seconds,
        ended_message="This line is not taking calls right now.",
    )


@pytest.fixture(scope="session")
def postgres_dsn(tmp_path_factory) -> str:
    dsn = os.environ.get("TEST_POSTGRES_DSN", "").strip()
    if dsn:
        return dsn
    pgserver = pytest.importorskip(
        "pgserver", reason="Set TEST_POSTGRES_DSN, or install the pgserver dev dependency"
    )
    try:
        server = pgserver.get_server(tmp_path_factory.mktemp("pg") / "data", cleanup_mode="stop")
    except Exception as exc:  # no usable local server on this machine
        pytest.skip(f"No local Postgres available ({type(exc).__name__})")
    return server.get_uri()


@pytest.fixture
async def fresh_tables(postgres_dsn):
    """Empty the shared tables so each test starts from a known ledger."""
    async with await AsyncConnection.connect(postgres_dsn, autocommit=True) as connection:
        await connection.execute("DROP TABLE IF EXISTS trial_reservations")
        await connection.execute("DROP TABLE IF EXISTS call_claims")
    return postgres_dsn


def _connect():
    """A fresh connection per operation: two of these share nothing in-process."""
    return AsyncConnection.connect


async def test_forty_admissions_at_once_never_hold_more_than_the_trial_has(
    fresh_tables,
) -> None:
    dsn = fresh_tables
    # Two stores, each opening its own connections: two replicas, no shared
    # client-side state.
    replicas = [
        PostgresTrialReservations(dsn, connect=_connect()),
        PostgresTrialReservations(dsn, connect=_connect()),
    ]
    await asyncio.gather(*(replica.initialize() for replica in replicas))

    # 5 minutes left of a 30-minute trial, 40 callers each asking for 1 minute.
    grants = await asyncio.gather(
        *(
            replicas[index % 2].reserve(
                f"session-{index}",
                "shop-a",
                60.0,
                used_seconds=1500.0,
                cap_seconds=TRIAL_CAP_SECONDS,
            )
            for index in range(40)
        )
    )

    granted = [seconds for seconds in grants if seconds is not None]
    assert len(granted) == 5, f"{len(granted)} calls were granted the same remaining minutes"
    assert sum(granted) == 300.0
    held = await replicas[0].reserved("shop-a")
    assert held == 300.0
    assert held <= TRIAL_CAP_SECONDS - 1500.0


async def test_a_second_replica_sees_the_first_one_s_held_minutes(fresh_tables) -> None:
    dsn = fresh_tables
    first = PostgresTrialReservations(dsn, connect=_connect())
    second = PostgresTrialReservations(dsn, connect=_connect())
    await first.initialize()
    await second.initialize()

    assert await first.reserve(
        "session-1", "shop-a", 600.0, used_seconds=0.0, cap_seconds=TRIAL_CAP_SECONDS
    )
    assert await second.reserved("shop-a") == 600.0
    assert (
        await second.reserve(
            "session-2", "shop-a", 1300.0, used_seconds=0.0, cap_seconds=TRIAL_CAP_SECONDS
        )
        is None
    ), "the second replica handed out minutes the first replica had already held"
    # What still fits, still fits.
    assert (
        await second.reserve(
            "session-3", "shop-a", 1200.0, used_seconds=0.0, cap_seconds=TRIAL_CAP_SECONDS
        )
        == 1200.0
    )


async def test_releasing_a_call_gives_its_minutes_back(fresh_tables) -> None:
    dsn = fresh_tables
    store = PostgresTrialReservations(dsn, connect=_connect())
    await store.initialize()

    assert await store.reserve(
        "session-1", "shop-a", 1800.0, used_seconds=0.0, cap_seconds=TRIAL_CAP_SECONDS
    )
    assert (
        await store.reserve(
            "session-2", "shop-a", 60.0, used_seconds=0.0, cap_seconds=TRIAL_CAP_SECONDS
        )
        is None
    )
    await store.release("session-1")
    assert await store.reserved("shop-a") == 0.0
    assert await store.reserve(
        "session-2", "shop-a", 60.0, used_seconds=0.0, cap_seconds=TRIAL_CAP_SECONDS
    )


async def test_an_expired_reservation_stops_counting(fresh_tables) -> None:
    dsn = fresh_tables
    store = PostgresTrialReservations(dsn, connect=_connect())
    await store.initialize()
    # A call whose process died: the row is there, its deadline is not.
    async with await AsyncConnection.connect(dsn, autocommit=True) as connection:
        await connection.execute(
            "INSERT INTO trial_reservations (session_id, tenant, reserved_seconds, expires_at) "
            "VALUES (%s, %s, %s, CURRENT_TIMESTAMP - INTERVAL '1 second')",
            ("session-dead", "shop-a", TRIAL_CAP_SECONDS),
        )

    assert await store.reserved("shop-a") == 0.0
    assert await store.reserve(
        "session-2", "shop-a", 60.0, used_seconds=0.0, cap_seconds=TRIAL_CAP_SECONDS
    ), "an abandoned reservation held the trial's minutes for ever"


CLAIM_SCRIPT = """
import asyncio
import sys

from app.calls.claims import PostgresCallClaims


async def main() -> None:
    claims = PostgresCallClaims(sys.argv[1])
    won = await claims.claim(sys.argv[2], "shop-a")
    print("granted" if won else "duplicate")


asyncio.run(main())
"""


async def test_two_processes_claiming_one_call_answer_it_once(fresh_tables) -> None:
    dsn = fresh_tables
    root = pathlib.Path(__file__).resolve().parent.parent
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", CLAIM_SCRIPT, dsn, "session-shared"],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    results = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=60)
        assert process.returncode == 0, stderr
        results.append(stdout.strip())

    assert sorted(results) == ["duplicate", "granted"], results
    assert await PostgresCallClaims(dsn, connect=_connect()).active("shop-a") == 1


async def test_two_replicas_cannot_each_spend_the_last_minutes(fresh_tables, monkeypatch) -> None:
    """The end-to-end version: two services, one trial, one shared ledger."""
    dsn = fresh_tables
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())

    async def usage(settings, tenant_id, since, *, until=None):
        return 1700.0  # 100 s left of the trial

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    monkeypatch.setattr(phone_module, "trial_message_seconds", lambda message: 0.0)

    replicas = [
        make_service(
            [tenant],
            trial_reservations=PostgresTrialReservations(dsn, connect=_connect()),
        )
        for _ in range(2)
    ]
    sessions = ["live_replica_a", "live_replica_b"]
    await asyncio.gather(
        *(
            service.receive_webhook(
                incoming_payload(session, to_uri="<tel:+15555550001>"),
                sign(incoming_payload(session, to_uri="<tel:+15555550001>")),
            )
            for (service, _provider), session in zip(replicas, sessions, strict=True)
        )
    )
    await asyncio.sleep(0.1)

    outcomes = [
        "trial_ended" if "not taking calls" in str(provider.sessions[0]) else "answered"
        for _service, provider in replicas
    ]
    assert outcomes.count("answered") == 1, (
        f"both replicas answered a call on the last 100 s: {outcomes}"
    )
    assert outcomes.count("trial_ended") == 1
    held = await PostgresTrialReservations(dsn, connect=_connect()).reserved("a")
    assert held == 100.0, f"the trial held {held}s for one 100s call"
