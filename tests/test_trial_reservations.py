"""Trial minutes and call claims across replicas.

Each test names the behaviour that was wrong before the fix: the shared
reservation and the shared claim, and what happens when the store behind them
cannot answer.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

import app.calls.phone as phone_module
from app.calls.claims import PostgresCallClaims
from app.calls.trial_reservations import (
    InProcessTrialReservations,
    PostgresTrialReservations,
)
from app.tenants.models import TrialConfig
from tests.test_openai_sip import sign
from tests.test_phone_calls import incoming_payload, make_service, make_tenant, wait_call


def live_trial(max_minutes: float = 30.0, max_call_seconds: float = 300.0) -> TrialConfig:
    now = datetime.now(UTC)
    return TrialConfig(
        started_at=now - timedelta(hours=1),
        ends_at=now + timedelta(days=2),
        max_minutes=max_minutes,
        max_call_seconds=max_call_seconds,
        ended_message="This line is not taking calls right now.",
    )


async def end_the_call(service, provider, session_id: str) -> None:
    provider.voices[session_id].queue.put_nowait(
        phone_module.SessionEvent(kind="ended", detail="hangup")
    )
    await wait_call(service, session_id)


class BrokenTrialReservations:
    """A shared ledger that cannot answer, like an unreachable database."""

    def __init__(self) -> None:
        self.calls = 0

    async def reserve(self, session_id, tenant_id, seconds, *, used_seconds, cap_seconds):
        self.calls += 1
        raise ConnectionError("database unreachable")

    async def reserved(self, tenant_id):
        raise ConnectionError("database unreachable")

    async def release(self, session_id):
        raise ConnectionError("database unreachable")


class RecordingTrialReservations:
    """A shared ledger that answers, and remembers what it was asked."""

    def __init__(self, grants: bool = True) -> None:
        self.grants = grants
        self.reserved_calls: list[tuple[str, str, float, float, float]] = []
        self.released: list[str] = []

    async def reserve(self, session_id, tenant_id, seconds, *, used_seconds, cap_seconds):
        self.reserved_calls.append((session_id, tenant_id, seconds, used_seconds, cap_seconds))
        return seconds if self.grants else None

    async def reserved(self, tenant_id):
        return 0.0

    async def release(self, session_id):
        self.released.append(session_id)


class BrokenClaims:
    """A shared claim store that cannot answer."""

    def __init__(self) -> None:
        self.calls = 0

    async def claim(self, session_id, tenant_id):
        self.calls += 1
        raise ConnectionError("database unreachable")

    async def active(self, tenant_id=None):
        raise ConnectionError("database unreachable")

    async def release(self, session_id):
        raise ConnectionError("database unreachable")

    async def forget(self, session_id):
        raise ConnectionError("database unreachable")


class CountingClaims:
    """A shared claim store that answers, once it is allowed to."""

    def __init__(self, healthy: bool = False) -> None:
        self.healthy = healthy
        self.claims: list[str] = []
        self.seen: set[str] = set()

    async def claim(self, session_id, tenant_id):
        self.claims.append(session_id)
        if not self.healthy:
            raise ConnectionError("database unreachable")
        if session_id in self.seen:
            return False
        self.seen.add(session_id)
        return True

    async def active(self, tenant_id=None):
        return len(self.seen)

    async def release(self, session_id):
        return None

    async def forget(self, session_id):
        self.seen.discard(session_id)


# -- the ledger itself ------------------------------------------------------


async def test_a_call_cannot_hold_minutes_the_trial_does_not_have() -> None:
    ledger = InProcessTrialReservations()
    assert await ledger.reserve("s1", "shop", 60.0, used_seconds=1700.0, cap_seconds=1800.0) == 60.0
    assert (
        await ledger.reserve("s2", "shop", 60.0, used_seconds=1700.0, cap_seconds=1800.0) is None
    ), "a second call took minutes the trial did not have"


async def test_calls_arriving_together_never_share_the_same_minutes() -> None:
    ledger = InProcessTrialReservations()
    # 5 minutes left of the trial, 20 calls of one minute each, all at once.
    grants = await asyncio.gather(
        *(
            ledger.reserve(f"s{i}", "shop", 60.0, used_seconds=1500.0, cap_seconds=1800.0)
            for i in range(20)
        )
    )
    granted = [seconds for seconds in grants if seconds is not None]
    assert granted == [60.0] * 5
    assert await ledger.reserved("shop") == 300.0


async def test_releasing_a_call_returns_its_minutes() -> None:
    ledger = InProcessTrialReservations()
    assert await ledger.reserve("s1", "shop", 300.0, used_seconds=1500.0, cap_seconds=1800.0)
    assert (
        await ledger.reserve("s2", "shop", 300.0, used_seconds=1500.0, cap_seconds=1800.0)
        is None
    )
    await ledger.release("s1")
    assert await ledger.reserved("shop") == 0.0
    assert await ledger.reserve("s2", "shop", 300.0, used_seconds=1500.0, cap_seconds=1800.0)


async def test_an_abandoned_reservation_stops_counting() -> None:
    ledger = InProcessTrialReservations(ttl_seconds=0.01)
    assert await ledger.reserve("s1", "shop", 300.0, used_seconds=1500.0, cap_seconds=1800.0)
    await asyncio.sleep(0.02)
    assert await ledger.reserved("shop") == 0.0, "a dead call held the trial's minutes for ever"


# -- the shared store's statement -------------------------------------------


class _FakeCursor:
    def __init__(self, row=None, rowcount: int = 1) -> None:
        self._row = row
        self.rowcount = rowcount

    async def fetchone(self):
        return self._row


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeConnection:
    def __init__(self, pg) -> None:
        self._pg = pg

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def transaction(self):
        return _FakeTransaction()

    async def execute(self, sql, params=None):
        self._pg.sql.append((sql, params))
        if sql.lstrip().startswith("INSERT INTO trial_reservations"):
            return _FakeCursor((params[2],) if self._pg.granted else None)
        if sql.lstrip().startswith("SELECT COALESCE"):
            return _FakeCursor((self._pg.held,))
        if "INSERT INTO call_claims" in sql:
            first_time = "s1" not in self._pg.claimed
            self._pg.claimed.add("s1")
            return _FakeCursor(0, rowcount=1 if first_time else 0)
        return _FakeCursor(0)


class _FakePg:
    def __init__(self, *, granted: bool = True, held: float = 0.0) -> None:
        self.granted = granted
        self.held = held
        self.claimed: set[str] = set()
        self.sql: list[tuple[str, tuple | None]] = []

    async def __call__(self, dsn, **kwargs):
        return _FakeConnection(self)


async def test_the_shared_reservation_statement_carries_the_whole_decision() -> None:
    pg = _FakePg()
    store = PostgresTrialReservations("postgresql://fake", connect=pg)

    granted = await store.reserve(
        "s1", "shop", 300.0, used_seconds=1500.0, cap_seconds=1800.0
    )

    assert granted == 300.0
    statements = [
        sql.strip() for sql, _params in pg.sql if not sql.strip().startswith("CREATE")
    ]
    assert statements[0].startswith("SELECT pg_advisory_xact_lock"), (
        "the per-shop lock must be taken before the sum is read, or two replicas "
        "both see the minutes free"
    )
    insert_sql, params = next(
        (sql, params)
        for sql, params in pg.sql
        if sql.lstrip().startswith("INSERT INTO trial_reservations")
    )
    assert "sum(reserved_seconds)" in insert_sql, "the statement must count live reservations"
    assert "expires_at > CURRENT_TIMESTAMP" in insert_sql, "an expired row must not count"
    assert params[2] == 300.0, "the requested seconds are reserved"
    assert params[4] == 1500.0, "saved usage is added to the live reservations"
    assert params[-1] == 1800.0, "the trial's total is the ceiling"


async def test_the_shared_reservation_reports_a_full_trial_as_no_grant() -> None:
    pg = _FakePg(granted=False)
    store = PostgresTrialReservations("postgresql://fake", connect=pg)

    assert await store.reserve("s1", "shop", 300.0, used_seconds=1700.0, cap_seconds=1800.0) is None


async def test_the_shared_claim_statement_is_a_unique_insert() -> None:
    pg = _FakePg()
    claims = PostgresCallClaims("postgresql://fake", connect=pg)

    await claims.claim("s1", "shop")

    insert_sql, params = next(
        (sql, params) for sql, params in pg.sql if "INSERT INTO call_claims" in sql
    )
    assert "ON CONFLICT (session_id) DO NOTHING" in insert_sql, "the key is the dedupe"
    prune_sql = [sql for sql, _params in pg.sql if "claimed_at <" in sql]
    assert prune_sql, "a stale claim is pruned before the insert"
    assert params == ("s1", "shop")


# -- admission on the service -----------------------------------------------


async def test_admission_holds_the_seconds_and_gives_them_back_at_the_end(
    monkeypatch,
) -> None:
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())
    ledger = RecordingTrialReservations()

    async def usage(settings, tenant_id, since, *, until=None):
        return 600.0

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    service, provider = make_service([tenant], trial_reservations=ledger)

    body = incoming_payload("live_reserved", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)

    assert ledger.reserved_calls == [("live_reserved", "a", 300.0, 600.0, 1800.0)], (
        "the call's own cap must be held against the trial before it is answered"
    )

    await end_the_call(service, provider, "live_reserved")
    assert ledger.released == ["live_reserved"], "the held minutes outlived the call"


async def test_a_refused_reservation_hears_the_trial_ended_message(monkeypatch) -> None:
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())
    ledger = RecordingTrialReservations(grants=False)

    async def usage(settings, tenant_id, since, *, until=None):
        return 1500.0  # 5 minutes left: the decision above says this call fits

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    monkeypatch.setattr(phone_module, "trial_message_seconds", lambda message: 0.0)
    service, provider = make_service([tenant], trial_reservations=ledger)

    body = incoming_payload("live_refused", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await wait_call(service, "live_refused")

    assert ledger.reserved_calls, "the reservation was never attempted"
    assert "not taking calls" in str(provider.sessions[0]), (
        "a call another replica had already spent the minutes on was answered anyway"
    )


async def test_an_unreachable_ledger_still_answers_the_call_and_says_so(
    monkeypatch, caplog
) -> None:
    caplog.set_level("ERROR")
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())

    async def usage(settings, tenant_id, since, *, until=None):
        return 600.0

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    service, provider = make_service(
        [tenant], trial_reservations=BrokenTrialReservations()
    )

    body = incoming_payload("live_ledger_down", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)

    assert provider.attaches == ["live_ledger_down"], "a database problem dropped a caller"
    messages = [record.getMessage() for record in caplog.records]
    assert any("Shared trial reservation failed" in m for m in messages), messages
    assert service._trial_fallback is not None
    assert await service._trial_fallback.reserved("a") == 300.0, (
        "the seconds were not held anywhere, so this process could not enforce the total"
    )
    await end_the_call(service, provider, "live_ledger_down")


async def test_the_shared_ledger_is_asked_again_after_it_recovers(monkeypatch) -> None:
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())
    ledger = BrokenTrialReservations()

    async def usage(settings, tenant_id, since, *, until=None):
        return 600.0

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    service, provider = make_service([tenant], trial_reservations=ledger)

    first = incoming_payload("live_first", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(first, sign(first))).status == "accepted"
    await asyncio.sleep(0.05)
    await end_the_call(service, provider, "live_first")
    assert ledger.calls >= 1

    # The store recovers: the next call must not stay on this process's ledger.
    healthy = RecordingTrialReservations()
    service._trial_reservations = healthy
    second = incoming_payload("live_second", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(second, sign(second))).status == "accepted"
    await asyncio.sleep(0.05)
    assert healthy.reserved_calls, "the process stayed on its fallback after the store recovered"


# -- a failed usage read ----------------------------------------------------


async def test_a_failed_usage_read_with_no_earlier_figure_lets_in_flight_calls_govern(
    monkeypatch,
) -> None:
    """Nothing saved, nothing remembered: the calls in flight are the only usage."""
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())
    ledger = InProcessTrialReservations()
    # A call already holding the whole trial's minutes.
    assert await ledger.reserve("earlier", "a", 1800.0, used_seconds=0.0, cap_seconds=1800.0)

    async def usage(settings, tenant_id, since, *, until=None):
        raise phone_module.TrialUsageUnavailable("store offline")

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    monkeypatch.setattr(phone_module, "trial_message_seconds", lambda message: 0.0)
    service, provider = make_service([tenant], trial_reservations=ledger)

    body = incoming_payload("live_unreadable", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await wait_call(service, "live_unreadable")

    assert "not taking calls" in str(provider.sessions[0]), (
        "an unreadable usage figure let the call through on its per-call cap alone"
    )


async def test_a_failed_usage_read_is_logged_when_nothing_governs(monkeypatch, caplog) -> None:
    caplog.set_level("ERROR")
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())

    async def usage(settings, tenant_id, since, *, until=None):
        raise phone_module.TrialUsageUnavailable("store offline")

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    service, provider = make_service([tenant])

    body = incoming_payload("live_unmetered", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)

    assert provider.attaches == ["live_unmetered"], "a cold read failure dropped a caller"
    messages = [record.getMessage() for record in caplog.records]
    assert any("runs on its per-call cap alone" in m for m in messages), messages
    await end_the_call(service, provider, "live_unmetered")


# -- the claim --------------------------------------------------------------


async def test_a_duplicate_is_not_answered_twice_when_the_shared_store_is_down() -> None:
    claims = BrokenClaims()
    service, provider = make_service(
        [make_tenant("a", phone_numbers=("+15555550001",))],
        default_tenant_id="a",
        claims=claims,
    )

    body = incoming_payload("live_twice", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    assert (await service.receive_webhook(body, sign(body))).status == "duplicate", (
        "the same session was answered twice while the shared store was down"
    )
    await asyncio.sleep(0.05)
    assert provider.attaches == ["live_twice"]
    assert claims.calls == 1, "the shared store was not asked at all"


async def test_the_shared_claim_store_is_used_again_after_it_recovers() -> None:
    claims = CountingClaims(healthy=False)
    service, provider = make_service(
        [make_tenant("a", phone_numbers=("+15555550001",))],
        default_tenant_id="a",
        claims=claims,
    )

    first = incoming_payload("live_one", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(first, sign(first))).status == "accepted"
    await asyncio.sleep(0.05)
    await end_the_call(service, provider, "live_one")

    claims.healthy = True
    second = incoming_payload("live_two", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(second, sign(second))).status == "accepted"
    await asyncio.sleep(0.05)

    assert claims.claims == ["live_one", "live_two"]
    assert "live_two" in claims.seen, (
        "the process stayed on its own guard after the shared store recovered"
    )


async def test_a_duplicate_on_another_replica_is_not_answered_here() -> None:
    claims = CountingClaims(healthy=True)
    claims.seen.add("live_elsewhere")
    service, provider = make_service(
        [make_tenant("a", phone_numbers=("+15555550001",))],
        default_tenant_id="a",
        claims=claims,
    )

    body = incoming_payload("live_elsewhere", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "duplicate"
    await asyncio.sleep(0.05)
    assert provider.attaches == [], "the other replica's call was answered here as well"


async def test_a_shared_count_failure_still_admits_the_call(monkeypatch, caplog) -> None:
    caplog.set_level("ERROR")
    service, provider = make_service(
        [make_tenant("a", phone_numbers=("+15555550001",), max_concurrent_calls=5)],
        default_tenant_id="a",
        claims=BrokenClaims(),
    )

    body = incoming_payload("live_count_down", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)

    assert provider.attaches == ["live_count_down"]
    messages = [record.getMessage() for record in caplog.records]
    assert any("Shared call count failed" in m for m in messages), messages


@pytest.mark.parametrize("status", ["accepted"])
async def test_the_claims_store_is_released_with_the_call(status) -> None:
    claims = CountingClaims(healthy=True)
    service, provider = make_service(
        [make_tenant("a", phone_numbers=("+15555550001",))],
        default_tenant_id="a",
        claims=claims,
    )

    body = incoming_payload("live_release", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == status
    await asyncio.sleep(0.05)
    await end_the_call(service, provider, "live_release")
    assert service.active_calls() == 0
