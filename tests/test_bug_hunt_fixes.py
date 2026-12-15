"""Regression tests for the second-pass bug hunt.

Each test names the bug it pins: the first assertion is the behaviour that was
wrong, so the test fails on the code before the fix and passes after it.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

import app.calls.phone as phone_module
from app.calls.claims import InProcessCallClaims, PostgresCallClaims
from app.calls.phone import PhoneCallService
from app.reporting.sms import send_owner_sms
from app.telephony.openai_sip import OpenAISipCallControl
from app.tenants.models import TrialConfig
from app.unified_sms.store import InMemoryContactMemoryStore
from app.voice.session import SessionEvent, TranscriptEvent
from tests.test_openai_sip import FakeClient, api_error, sign
from tests.test_phone_calls import (
    FakeControl,
    incoming_payload,
    make_service,
    make_tenant,
    wait_call,
)

START = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


def live_trial(max_minutes: float = 30.0, max_call_seconds: float = 300.0) -> TrialConfig:
    """A trial that is running now."""
    now = datetime.now(UTC)
    return TrialConfig(
        started_at=now - timedelta(hours=1),
        ends_at=now + timedelta(days=2),
        max_minutes=max_minutes,
        max_call_seconds=max_call_seconds,
        ended_message="This line is not taking calls right now.",
    )


def ended_trial() -> TrialConfig:
    """A trial whose end time has passed."""
    now = datetime.now(UTC)
    return TrialConfig(
        started_at=now - timedelta(days=3),
        ends_at=now - timedelta(days=1),
        max_minutes=30.0,
        max_call_seconds=300.0,
        ended_message="This line is not taking calls right now.",
    )


async def run_a_call(service: PhoneCallService, provider, session_id: str) -> None:
    """Take one call from webhook to teardown, ending it from the caller's side."""
    body = incoming_payload(session_id)
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    voice = provider.voices[session_id]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.05)
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, session_id)


# -- 1. a failed hang-up is retried -----------------------------------------


async def test_a_hang_up_that_failed_can_be_attempted_again() -> None:
    client = FakeClient()
    calls = {"n": 0}

    async def hangup(_session_id: str) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise api_error(500, "carrier refused")

    client.live.sessions.hangup.side_effect = hangup
    control = OpenAISipCallControl(client, "live_1", transfer_target_uri=None)

    assert await control.hang_up() is False, "a failed hang-up must report failure"
    assert await control.hang_up() is True, "the retry must actually reach the provider"
    assert client.live.sessions.hangup.await_count == 2
    assert await control.hang_up() is True
    assert client.live.sessions.hangup.await_count == 2, "a released line is not re-hung"


async def test_a_failed_hang_up_marks_the_line_for_the_teardown_retry() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    attempts: list[int] = []

    async def hang_up_first_time_raises(self) -> bool:
        self.hang_ups += 1
        attempts.append(self.hang_ups)
        if self.hang_ups == 1:
            raise OSError("carrier refused")
        return True

    original = FakeControl.hang_up
    FakeControl.hang_up = hang_up_first_time_raises
    try:
        service._provider.attach = lambda tenant, session_id: (_ for _ in ()).throw(
            OSError("sideband unavailable")
        )
        body = incoming_payload("live_retry_hangup")
        await service.receive_webhook(body, sign(body))
        await wait_call(service, "live_retry_hangup")
    finally:
        FakeControl.hang_up = original

    assert provider.controls["live_retry_hangup"].hang_ups == 2


# -- 2. a broken reporting config cannot cost the call ----------------------


async def test_a_reporting_config_that_raises_still_lets_the_call_run(
    monkeypatch, caplog, tmp_path
) -> None:
    caplog.set_level("ERROR")

    def reporter_for_raises(tenant, settings):
        raise ValueError(
            "Tenant email reporting with REPORT_EMAIL_DRY_RUN=false requires SMTP_USERNAME"
        )

    monkeypatch.setattr(phone_module, "reporter_for", reporter_for_raises)
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        call_report_path=str(tmp_path / "calls.jsonl"),
    )

    await run_a_call(service, provider, "live_reporter_broken")

    assert provider.attaches == ["live_reporter_broken"], "the caller was answered into silence"
    assert provider.voices["live_reporter_broken"].closed
    messages = [r.getMessage() for r in caplog.records]
    assert any("Owner report routing failed" in m for m in messages), messages
    assert service.active_calls() == 0


async def test_a_setup_failure_after_accept_releases_the_line(monkeypatch, caplog) -> None:
    """Answered, then setup threw: nothing else would ever hang that line up."""
    caplog.set_level("ERROR")
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")

    def deps_raises(running, call, control):
        raise RuntimeError("agent registry unavailable")

    monkeypatch.setattr(service, "_deps_for", deps_raises)
    body = incoming_payload("live_setup_fails")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_setup_fails")

    control = provider.controls["live_setup_fails"]
    assert control.hang_ups == 1, "the answered line was left open"
    assert provider.accepted == [("default", "live_setup_fails")]
    messages = [r.getMessage() for r in caplog.records]
    assert any("Call setup failed" in m for m in messages), messages
    assert service.active_calls() == 0


# -- 4. concurrent calls cannot share the same remaining minutes ------------


async def test_calls_arriving_together_cannot_each_spend_the_last_minute(
    monkeypatch,
) -> None:
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())

    async def usage(settings, tenant_id, since, *, until=None):
        return 1700.0  # 100 s left of a 30-minute trial

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    monkeypatch.setattr(phone_module, "trial_message_seconds", lambda message: 0.0)
    service, provider = make_service([tenant])

    first = incoming_payload("live_first", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(first, sign(first))).status == "accepted"
    await asyncio.sleep(0.05)

    second = incoming_payload("live_second", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(second, sign(second))).status == "accepted"
    await asyncio.sleep(0.05)

    # The first call reserved the remaining 100 s, so the second is over the cap
    # instead of receiving the same 100 s again.
    session_body = provider.sessions[1]
    assert session_body is not None
    assert "not taking calls" in json.dumps(session_body)
    assert "live_second" in provider.controls
    provider.voices["live_first"].queue.put_nowait(SessionEvent(kind="ended", detail="hangup"))
    for _ in range(300):
        if service.active_calls() == 0 and not service._tasks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the calls did not finish")


# -- 5. a trial-ended call is recorded --------------------------------------


async def test_a_trial_ended_call_writes_a_report(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(phone_module, "trial_message_seconds", lambda message: 0.0)
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=ended_trial())
    report_path = tmp_path / "calls.jsonl"
    service, _provider = make_service([tenant], call_report_path=str(report_path))

    body = incoming_payload("live_trial_over", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    for _ in range(200):
        if service.active_calls() == 0 and not service._tasks:
            break
        await asyncio.sleep(0.01)

    assert report_path.exists(), "the denied call left no record at all"
    report = json.loads(report_path.read_text().strip().splitlines()[0])
    assert report["end_reason"] == "trial_ended"
    assert report["tenant_id"] == "a"
    assert report["billed_seconds"] is not None
    assert report["billed_seconds"] > 0.0, "a denied call is still billed by the provider"


# -- 8. a routing failure does not turn the retry into a duplicate ----------


async def test_a_retried_webhook_after_a_routing_error_is_handled() -> None:
    service, provider = make_service(
        [make_tenant("a", phone_numbers=("+15555550001",))], default_tenant_id="a"
    )
    registry = service._tenants
    original = registry.get_by_phone_number
    calls = {"n": 0}

    async def flaky(number):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("shop lookup unavailable")
        return await original(number)

    registry.get_by_phone_number = flaky
    body = incoming_payload("live_retry_routing", to_uri="<tel:+15555550001>")

    with pytest.raises(RuntimeError):
        await service.receive_webhook(body, sign(body))

    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.attaches == ["live_retry_routing"]
    provider.voices["live_retry_routing"].queue.put_nowait(
        SessionEvent(kind="ended", detail="hangup")
    )
    await wait_call(service, "live_retry_routing")


# -- 9. a failed usage read keeps the last known figure ---------------------


async def test_a_failed_usage_read_keeps_enforcing_the_total_cap(monkeypatch) -> None:
    tenant = make_tenant("a", phone_numbers=("+15555550001",), trial=live_trial())
    state = {"fail": False}

    async def usage(settings, tenant_id, since, *, until=None):
        if state["fail"]:
            raise phone_module.TrialUsageUnavailable("store offline")
        return 1790.0  # 10 s left, below the minimum viable call

    monkeypatch.setattr(phone_module, "tenant_trial_usage_seconds", usage)
    monkeypatch.setattr(phone_module, "trial_message_seconds", lambda message: 0.0)
    service, provider = make_service([tenant])

    first = incoming_payload("live_read_ok", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(first, sign(first))).status == "accepted"
    for _ in range(200):
        if service.active_calls() == 0 and not service._tasks:
            break
        await asyncio.sleep(0.01)
    assert "not taking calls" in json.dumps(provider.sessions[0])

    state["fail"] = True
    second = incoming_payload("live_read_fails", to_uri="<tel:+15555550001>")
    assert (await service.receive_webhook(second, sign(second))).status == "accepted"
    for _ in range(200):
        if service.active_calls() == 0 and not service._tasks:
            break
        await asyncio.sleep(0.01)

    assert len(provider.sessions) == 2
    assert "not taking calls" in json.dumps(provider.sessions[1]), (
        "a failed usage read let the call through on the per-call cap alone"
    )


# -- 10. retention keeps a STOP --------------------------------------------


async def test_retention_keeps_an_opted_out_contact() -> None:
    store = InMemoryContactMemoryStore()
    await store.upsert_contact("t1", "+15555550100", "customer")
    await store.upsert_contact("t1", "+15555550101", "customer")
    await store.set_opted_out("t1", "+15555550100", True)
    old = datetime.now(UTC) - timedelta(days=400)
    for key, contact in list(store._contacts.items()):
        store._contacts[key] = contact.model_copy(update={"updated_at": old})

    await store.delete_older_than(30)

    assert await store.contact("t1", "+15555550100") is not None, "the STOP was forgotten"
    assert await store.contact("t1", "+15555550101") is None


# -- 11. the dedupe and cap guards are shared, not per process -------------


async def test_a_second_replica_sees_the_first_ones_calls() -> None:
    tenant = make_tenant("default")
    shared = InProcessCallClaims()
    service_a, provider_a = make_service(
        [tenant], default_tenant_id="default", phone_max_concurrent_calls=1
    )
    service_b, provider_b = make_service(
        [tenant], default_tenant_id="default", phone_max_concurrent_calls=1
    )
    service_a._claims = shared
    service_b._claims = shared

    body = incoming_payload("live_shared")
    assert (await service_a.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    assert (await service_b.receive_webhook(body, sign(body))).status == "duplicate"

    other = incoming_payload("live_other")
    assert (await service_b.receive_webhook(other, sign(other))).status == "accepted"
    await asyncio.sleep(0.05)
    # The cap is the deployment's, so the second replica refuses at the same
    # limit the first one is already using.
    assert service_b.active_calls() == 0
    assert provider_b.accepted == []
    assert provider_b.rejected[-1] == ("default", "live_other", 486)

    provider_a.voices["live_shared"].queue.put_nowait(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service_a, "live_shared")


class _FakeCursor:
    def __init__(self, rowcount: int = 0, row=None) -> None:
        self.rowcount = rowcount
        self._row = row

    async def fetchone(self):
        return self._row


class _FakeConnection:
    def __init__(self, pg: "_FakePg") -> None:
        self._pg = pg

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def execute(self, query: str, params=None):
        sql = " ".join(query.split())
        self._pg.sql.append(sql)
        if sql.startswith("INSERT INTO call_claims"):
            session_id, tenant_id = params
            if session_id in self._pg.rows:
                return _FakeCursor(0)
            self._pg.rows[session_id] = tenant_id
            return _FakeCursor(1)
        if sql.startswith("DELETE FROM call_claims WHERE session_id"):
            self._pg.rows.pop(params[0], None)
            return _FakeCursor(1)
        if sql.startswith("UPDATE call_claims"):
            self._pg.released.add(params[0])
            return _FakeCursor(1)
        if sql.startswith("SELECT count(*)"):
            tenant = params[1] if len(params) > 1 else None
            active = [
                session
                for session, owner in self._pg.rows.items()
                if session not in self._pg.released and (tenant is None or owner == tenant)
            ]
            return _FakeCursor(1, (len(active),))
        return _FakeCursor(0)


class _FakePg:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}
        self.released: set[str] = set()
        self.sql: list[str] = []

    async def __call__(self, dsn: str, **kwargs):
        return _FakeConnection(self)


async def test_the_shared_claim_store_claims_releases_and_counts() -> None:
    pg = _FakePg()
    claims = PostgresCallClaims("postgresql://fake", connect=pg)

    assert await claims.claim("s1", "shop") is True
    assert await claims.claim("s1", "shop") is False, "a retried webhook is a duplicate"
    assert await claims.active() == 1
    assert await claims.active("shop") == 1
    await claims.release("s1")
    assert await claims.active() == 0
    assert await claims.claim("s1", "shop") is False, "a released session is still seen"
    await claims.forget("s2")
    assert any(sql.startswith("DELETE FROM call_claims WHERE session_id") for sql in pg.sql)


# -- 12. a failed introduction does not lose the summary -------------------


async def test_a_failed_owner_introduction_still_sends_the_summary(monkeypatch) -> None:
    from pydantic import SecretStr

    from app.core.config import Settings

    tenant = make_tenant(
        "a",
        owner_sms={
            "enabled": True,
            "summaries": True,
            "number": "+15555550111",
            "owner_number": "+15555550112",
            "messaging_profile_id": "profile-1",
        },
    )
    settings = Settings(
        _env_file=None,
        sms_outbound_enabled=True,
        owner_sms_enabled=True,
        owner_sms_dry_run=False,
        owner_sms_api_key=SecretStr("key"),
        call_state_database_url=SecretStr("postgresql://fake"),
    )
    sent: list[str] = []

    class _Store:
        def __init__(self, dsn: str) -> None:
            pass

        async def outbound_body(self, tenant, key):
            return None

    monkeypatch.setattr("app.reporting.sms.OwnerSmsStore", _Store)

    async def fake_send(settings, tenant, key, text):
        sent.append(key)
        return "failed" if key.startswith("intro:") else "accepted"

    monkeypatch.setattr("app.reporting.sms._send_owner_sms", fake_send)

    status = await send_owner_sms(settings, tenant, "call-1", "New call summary")

    assert status == "accepted"
    assert sent[0].startswith("intro:")
    assert sent[-1] == "call-1", "the call's own alert was dropped with the introduction"


# -- 13. a call that ends before usage arrives is not billed as zero -------


async def test_a_call_that_ends_before_any_usage_event_reports_its_time(tmp_path) -> None:
    report_path = tmp_path / "calls.jsonl"
    service, provider = make_service(
        [make_tenant("default")], default_tenant_id="default", call_report_path=str(report_path)
    )

    body = incoming_payload("live_no_usage")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    voice = provider.voices["live_no_usage"]
    await voice.queue.put(TranscriptEvent(role="user", text="hello"))
    await asyncio.sleep(0.2)
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_no_usage")

    report = json.loads(report_path.read_text().strip().splitlines()[0])
    assert report["billed_seconds"] > 0.0, "the call reported zero billed time"


# -- 14. the concurrency slot frees before reporting finishes -------------


async def test_the_call_slot_is_free_while_the_report_is_still_running(
    monkeypatch,
) -> None:
    reporting = asyncio.Event()
    release = asyncio.Event()

    async def slow_report(deps, *, end_reason=None, billed_seconds=None):
        reporting.set()
        await release.wait()

    monkeypatch.setattr(phone_module, "report_call", slow_report)
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_concurrent_calls=1,
    )

    body = incoming_payload("live_slow_report")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    provider.voices["live_slow_report"].queue.put_nowait(
        SessionEvent(kind="ended", detail="hangup")
    )
    await asyncio.wait_for(reporting.wait(), timeout=2.0)

    assert service.active_calls() == 0, "a slow sink still holds the only call slot"

    second = incoming_payload("live_while_reporting")
    assert (await service.receive_webhook(second, sign(second))).status == "accepted"
    await asyncio.sleep(0.05)
    provider.voices["live_while_reporting"].queue.put_nowait(
        SessionEvent(kind="ended", detail="hangup")
    )
    release.set()
    for _ in range(300):
        if service.active_calls() == 0 and not service._tasks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the calls did not finish")
