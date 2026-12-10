"""Emergency delivery uses only an in-memory HTTP transport and local Postgres."""

import asyncio
import os
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from pydantic_ai import RunContext

from app.agent.tools.receptionist import flag_safety_emergency, set_urgency
from app.core.alert_routes import EmergencyRouting
from app.core.config import Settings
from app.reporting.emergency import EmergencyAlertStore, message_body, notify_emergency
from tests.test_reporting import make_deps

ORIGINAL_CLIENT = httpx.AsyncClient


def deps_for(dsn=None, **settings):
    values = dict(
        realtime_voice_api_key="synthetic",
        call_log_path=None,
        call_state_database_url=dsn,
        sms_outbound_enabled=True,
        emergency_sms_enabled=True,
        emergency_sms_dry_run=False,
        emergency_sms_api_key="synthetic-messaging-key",
        emergency_sms_from="+15555550100",
    )
    values.update(settings)
    deps = make_deps(Settings(**values))
    deps.call = replace(deps.call, call_id=uuid4().hex)
    deps.emergency_routing = EmergencyRouting(enabled=True, default_to="+15555550101")
    return deps


def fake_http(monkeypatch, responder):
    import app.reporting.emergency as module

    def client(**kwargs):
        return ORIGINAL_CLIENT(transport=httpx.MockTransport(responder), **kwargs)

    monkeypatch.setattr(module, "AsyncClient", client)


@pytest.mark.parametrize(
    "global_gate,shop_gate,dry_run,expected",
    [
        (False, True, False, "disabled"),
        (True, False, False, "disabled"),
        (True, True, True, "dry_run"),
    ],
)
async def test_no_send_in_any_default_or_dry_run_state(
    monkeypatch, global_gate, shop_gate, dry_run, expected
):
    deps = deps_for(emergency_sms_enabled=global_gate, emergency_sms_dry_run=dry_run)
    deps.emergency_routing = EmergencyRouting(enabled=shop_gate, default_to="+15555550101")

    def forbidden(**kwargs):
        pytest.fail("No HTTP client may be created")

    import app.reporting.emergency as module

    monkeypatch.setattr(module, "AsyncClient", forbidden)
    assert await notify_emergency(deps) == expected


async def test_no_storage_or_bad_configuration_never_starts_http(monkeypatch):
    def forbidden(**kwargs):
        pytest.fail("No HTTP client may be created")

    import app.reporting.emergency as module

    monkeypatch.setattr(module, "AsyncClient", forbidden)
    assert await notify_emergency(deps_for()) == "held_storage"
    assert await notify_emergency(deps_for(emergency_sms_api_key=None)) == "held_configuration"
    assert (
        await notify_emergency(deps_for(emergency_sms_from="not-a-number")) == "held_configuration"
    )


@pytest.fixture
async def dsn():
    value = os.getenv("LOCAL_TEST_POSTGRES_DSN")
    if not value:
        pytest.skip("local Postgres required")
    assert "@127.0.0.1:55432/" in value
    await EmergencyAlertStore(value).initialize()
    return value


async def test_64_concurrent_emergencies_and_rebuild_send_only_once(monkeypatch, dsn):
    attempts = []
    deps = deps_for(dsn)
    deps.intake.safety_hazard = "gas_smell"

    def respond(request):
        attempts.append(request)
        return httpx.Response(202, json={"data": {"id": "synthetic-sms-id"}})

    fake_http(monkeypatch, respond)
    semaphore = asyncio.Semaphore(8)

    async def one():
        async with semaphore:
            return await notify_emergency(deps)

    await asyncio.gather(*(one() for _ in range(64)))
    assert len(attempts) == 1
    rebuilt = deps_for(dsn)
    rebuilt.call = deps.call
    rebuilt.emergency_routing = EmergencyRouting(enabled=True, default_to="+15555550102")
    assert await notify_emergency(rebuilt) == "accepted"
    assert len(attempts) == 1
    assert len(attempts[0].headers["Idempotency-Key"]) == 64
    assert attempts[0].headers["Authorization"] == "Bearer synthetic-messaging-key"


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("accepted", "accepted"),
        ("bad_request", "failed"),
        ("rate_limit", "failed"),
        ("timeout", "unknown"),
        ("server_error", "unknown"),
        ("redirect", "unknown"),
        ("malformed", "unknown"),
    ],
)
async def test_provider_outcomes_are_not_delivery_and_never_auto_retry(
    monkeypatch, dsn, outcome, expected
):
    deps = deps_for(dsn)
    attempts = []

    def respond(request):
        attempts.append(request)
        if outcome == "timeout":
            raise httpx.ReadTimeout("Synthetic uncertain response")
        code = {
            "accepted": 200,
            "bad_request": 400,
            "rate_limit": 429,
            "server_error": 500,
            "redirect": 302,
            "malformed": 200,
        }[outcome]
        return httpx.Response(
            code, json={"data": {"id": "synthetic"}} if outcome == "accepted" else {}
        )

    fake_http(monkeypatch, respond)
    assert await notify_emergency(deps) == expected
    assert await notify_emergency(deps) == expected
    assert len(attempts) == 1


async def test_claim_crash_or_storage_failure_holds_send(monkeypatch, dsn):
    from app.agent.state import state_key

    deps = deps_for(dsn)
    store = EmergencyAlertStore(dsn)
    assert await store.claim(deps.call.tenant_id, state_key(deps.call), "+15555550101")

    def forbidden(**kwargs):
        pytest.fail("No replay after an uncertain prior attempt")

    import app.reporting.emergency as module

    monkeypatch.setattr(module, "AsyncClient", forbidden)
    assert await notify_emergency(deps) == "sending"

    async def unavailable(*args, **kwargs):
        raise OSError("Synthetic storage outage")

    monkeypatch.setattr(EmergencyAlertStore, "claim", unavailable)
    assert await notify_emergency(deps) == "held_storage"


@pytest.mark.parametrize("tool", ["hazard", "urgency"])
async def test_alert_is_sent_inside_emergency_tool_before_call_end(monkeypatch, dsn, tool):
    deps = deps_for(dsn)
    requests = []
    fake_http(
        monkeypatch,
        lambda request: (
            requests.append(request) or httpx.Response(200, json={"data": {"id": "synthetic"}})
        ),
    )
    ctx = RunContext(deps=deps, model=deps.agent.model, usage=None, prompt="synthetic")
    await set_urgency(ctx, "urgent", "Synthetic water leak")
    assert requests == []
    if tool == "hazard":
        advice = await flag_safety_emergency(ctx, "gas_smell")
        assert "leave the building" in advice
    else:
        await set_urgency(ctx, "emergency", "Dangerous synthetic heat")
    assert len(requests) == 1
    assert deps.intake.emergency_alert_status == "accepted"
    await set_urgency(ctx, "emergency", "Same synthetic emergency")
    assert len(requests) == 1


def test_division_routing_never_takes_a_number_from_caller_data_and_sms_is_one_segment():
    deps = deps_for()
    deps.emergency_routing = EmergencyRouting(
        enabled=True, default_to="+15555550101", by_division={"heating": "+15555550102"}
    )
    assert deps.emergency_routing.recipient({"division": "heating"}) == "+15555550102"
    assert deps.emergency_routing.recipient({"division": "+19999999999"}) == "+15555550101"
    deps.business = deps.business.model_copy(update={"name": "Synthetic " + ("é[]{}^" * 50)})
    deps.intake.urgency_reason = "Synthetic " + ("é[]{}^" * 50)
    text = message_body(deps)
    assert len(text) <= 160 and text.isascii()
    assert all(char not in text for char in "[]{}^\\|~")
    assert "unverified" in text


@pytest.mark.parametrize(
    ("name", "display"),
    [
        ("River City Heating & Air", "River City Heating and Air"),
        ("Müller & Søn Varme", "Muller and Son Varme"),
        ("Ærø Varme", "AEro Varme"),
        ("O\u2019Brien & Sons", "O'Brien and Sons"),
    ],
)
def test_emergency_message_keeps_the_shop_name_and_shared_reference(name, display):
    from app.reporting.sms_text import call_reference

    deps = deps_for()
    deps.business = deps.business.model_copy(update={"name": name})
    text = message_body(deps)
    assert text.startswith(f"URGENT {display}.")
    assert text.endswith(f"Ref {call_reference(deps.call.call_id)}.")
    assert deps.call.call_id not in text


def test_long_emergency_reason_ends_at_a_word_boundary_with_explicit_marker():
    deps = deps_for()
    deps.business = deps.business.model_copy(update={"name": "Heating Service " * 4})
    reason = "Carbon monoxide alarm is sounding and the residents are experiencing dizziness " * 3
    deps.intake.urgency_reason = reason
    text = message_body(deps)
    prefix = text.split(". ", 1)[1].split("... Callback ", 1)[0]
    assert reason.startswith(prefix + " ")
    assert "... Callback " in text and " (unverified). Ref " in text
    assert len(text) <= 160
