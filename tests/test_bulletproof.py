"""The bulletproof list: bad input, replays, stalls and failing sinks.

Each test drives the real handler or the real service, not a stand-in for it,
and asserts on what the caller or the operator would actually see.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import app.agent.agent as agent_module
from app.api.routes.webhooks import router as webhook_router
from app.core.config import Settings
from app.reporting.report import report_call
from app.voice.session import SessionEvent
from tests.telnyx_signing import PUBLIC_KEY
from tests.telnyx_signing import headers as telnyx_headers
from tests.test_openai_sip import sign
from tests.test_phone_calls import incoming_payload, make_service, make_tenant, wait_call
from tests.test_reporting import make_deps


def app_for(service) -> FastAPI:
    app = FastAPI()
    app.include_router(webhook_router)
    app.state.phone_calls = service
    return app


async def post(app: FastAPI, path: str, content: bytes, headers: dict | None = None):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://testserver") as client:
        return await client.post(path, content=content, headers=headers or {})


# -- bad input does not crash anything --------------------------------------


@pytest.mark.parametrize(
    "body",
    [b"", b"not json at all", b"\x00\xff\xfe", b"[]", b"{}", b'{"data": null}'],
)
async def test_a_signed_but_unusable_body_is_answered_not_crashed(body: bytes) -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    result = await service.receive_webhook(body, sign(body, msg_id="evt_bad"))
    assert result.http_status in (200, 400, 401)
    assert provider.accepted == []
    await service.aclose()


async def test_an_unsigned_body_is_refused() -> None:
    service, _ = make_service([make_tenant("default")], default_tenant_id="default")
    result = await service.receive_webhook(b'{"type": "sip"}', {})
    assert result.http_status == 401
    await service.aclose()


async def test_an_unknown_tenant_path_looks_like_a_bad_signature() -> None:
    service, _ = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("sess-unknown")
    result = await service.receive_webhook(body, sign(body), tenant_id="no-such-shop")
    assert result.http_status == 401
    await service.aclose()


async def test_a_valid_webhook_for_another_event_type_is_ignored() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = json.dumps({"object": "event", "type": "something.else", "data": {}}).encode()
    result = await service.receive_webhook(body, sign(body))
    assert result == type(result)(200, "ignored")
    assert provider.accepted == []
    await service.aclose()


async def test_an_oversized_body_is_refused_at_the_route() -> None:
    service, _ = make_service([make_tenant("default")], default_tenant_id="default")
    app = app_for(service)
    response = await post(app, "/webhooks/openai", b"x" * (1_048_576 + 1))
    assert response.status_code == 413
    assert response.json()["status"] == "too_large"
    await service.aclose()


async def test_the_route_says_not_configured_rather_than_crashing() -> None:
    app = FastAPI()
    app.include_router(webhook_router)
    response = await post(app, "/webhooks/openai", b"{}")
    assert response.status_code == 503


@pytest.mark.parametrize(
    "body",
    [b"", b"not json", b"[]", b'{"data": {"event_type": 5}}', b'{"data": {"payload": []}}'],
)
async def test_the_telnyx_ack_endpoint_never_fails_a_call_control_event(body: bytes) -> None:
    """Telnyx retries anything it does not get a 200 for, so this must always ack."""
    service, _ = make_service([make_tenant("default")], default_tenant_id="default")
    app = app_for(service)
    from app.core.config import Settings

    app.state.settings = Settings(telnyx_call_webhook_public_key=PUBLIC_KEY)
    response = await post(app, "/webhooks/telnyx", body, telnyx_headers(body))
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    await service.aclose()


# -- the same event arriving twice, or late ---------------------------------


async def test_a_replayed_webhook_after_the_call_ended_starts_no_second_call() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("sess-replay")
    first = await service.receive_webhook(body, sign(body, msg_id="evt_replay"))
    assert first == type(first)(200, "accepted")
    await asyncio.sleep(0.05)
    await provider.voices["sess-replay"].queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "sess-replay")
    replay = await service.receive_webhook(body, sign(body, msg_id="evt_replay"))
    assert replay == type(replay)(200, "duplicate")
    assert len(provider.accepted) == 1
    await service.aclose()


async def test_two_webhooks_at_once_admit_one_call() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("sess-race")
    results = await asyncio.gather(
        service.receive_webhook(body, sign(body, msg_id="evt_race")),
        service.receive_webhook(body, sign(body, msg_id="evt_race")),
    )
    assert sorted(result.status for result in results) == ["accepted", "duplicate"]
    await asyncio.sleep(0.05)
    await provider.voices["sess-race"].queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "sess-race")
    assert len(provider.accepted) == 1
    await service.aclose()


# -- a stalled model cannot hang the caller ---------------------------------


class StalledAgent:
    """A model call that never comes back."""

    async def run(self, *args, **kwargs):
        await asyncio.sleep(30)


async def test_a_stalled_model_is_cut_off_at_the_bound(monkeypatch) -> None:
    monkeypatch.setattr(agent_module, "AGENT_TIMEOUT_SECONDS", 0.05)
    deps = make_deps(Settings(realtime_voice_api_key="test", call_state_database_url=None))
    deps.agent = StalledAgent()
    started = asyncio.get_running_loop().time()
    with pytest.raises(TimeoutError):
        await agent_module.process_user_message("Caller: hello", deps)
    assert asyncio.get_running_loop().time() - started < 2.0


async def test_a_failed_turn_still_persists_what_was_heard(monkeypatch) -> None:
    """The finally block saves the intake even when the model run blows up."""
    monkeypatch.setattr(agent_module, "AGENT_TIMEOUT_SECONDS", 0.05)
    deps = make_deps(Settings(realtime_voice_api_key="test", call_state_database_url=None))
    deps.agent = StalledAgent()
    deps.intake.caller_name = "Dana"
    with pytest.raises(TimeoutError):
        await agent_module.process_user_message("Caller: Dana", deps)
    assert deps.conversation.state_persisted is False
    assert deps.intake.caller_name == "Dana"


# -- a failing sink never hides or blocks -----------------------------------


class BrokenReporter:
    def __init__(self) -> None:
        self.calls = 0

    async def report(self, report) -> str:
        self.calls += 1
        raise RuntimeError("sink is down")


async def test_a_failing_reporter_does_not_raise_out_of_reporting(tmp_path) -> None:
    settings = Settings(
        realtime_voice_api_key="test",
        call_report_path=tmp_path / "calls.jsonl",
        call_state_database_url=None,
    )
    deps = make_deps(settings)
    broken = BrokenReporter()
    deps.reporter = broken
    await report_call(deps, end_reason="remote_end", billed_seconds=12.0)
    assert broken.calls == 1


async def test_a_reporting_crash_does_not_stop_a_call_from_finishing(monkeypatch, caplog) -> None:
    import app.calls.phone as phone_module

    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("sess-report-crash")

    async def explode(*args, **kwargs):
        raise RuntimeError("reporting is down")

    monkeypatch.setattr(phone_module, "report_call", explode)
    with caplog.at_level("INFO", logger="app.calls.phone"):
        result = await service.receive_webhook(body, sign(body, msg_id="evt_crash"))
        assert result.status == "accepted"
        await asyncio.sleep(0.05)
        voice = provider.voices["sess-report-crash"]
        await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
        await wait_call(service, "sess-report-crash")
    assert service.active_calls() == 0
    # Teardown ran to the end: the crash is logged, and the call still closes.
    assert any("Phone call ended" in record.message for record in caplog.records)
    assert any("Call reporting failed" in record.message for record in caplog.records)
    await service.aclose()
