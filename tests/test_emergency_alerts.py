"""Emergency delivery uses only an in-memory HTTP transport and local Postgres."""

import asyncio
import os
from dataclasses import replace
from html import escape
from uuid import uuid4

import httpx
import pytest
from pydantic_ai import RunContext

from app.admin.screens import build_queue
from app.agent.intake import CallIntake
from app.agent.tools.receptionist import flag_safety_emergency, set_urgency
from app.api.routes.dashboard import _render_call
from app.core.alert_routes import EmergencyRouting
from app.core.config import Settings
from app.reporting.emergency import (
    EmergencyAlertStore,
    alert_outcome_text,
    alert_short_text,
    message_body,
    notify_emergency,
    recorded_alert_status,
    with_recorded_alert,
)
from app.reporting.report import CallReport
from tests.test_dashboard import _call_report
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


STATUSES = [
    "accepted",
    "failed",
    "unknown",
    "sending",
    "disabled",
    "dry_run",
    "held_configuration",
    "held_storage",
    "not_requested",
]


def test_every_alert_outcome_has_its_own_honest_sentence():
    sentences = {status: alert_outcome_text(status) for status in STATUSES}
    assert len(set(sentences.values())) == len(STATUSES)
    # Only the accepted sentence may even mention carrier acceptance, and it
    # must refuse to call that delivery.
    assert "accepted" in sentences["accepted"] and "not proof" in sentences["accepted"]
    for status, sentence in sentences.items():
        if status != "accepted":
            assert "not proof" not in sentence
    assert "not sent" in sentences["failed"]
    assert "switched off" in sentences["disabled"]
    assert "not sent" in sentences["dry_run"]
    assert "not sent" in sentences["held_configuration"]
    assert "not sent" in sentences["held_storage"]
    assert "unknown" in sentences["unknown"]
    assert "was not recorded" in sentences["sending"]
    assert "No owner alert was requested" in sentences["not_requested"]
    # The short table label must not read as "never delivered", which would
    # invite a redundant second alert.
    assert alert_short_text("accepted") == "accepted, delivery unconfirmed"
    # A status this build has never seen still refuses to guess.
    assert "not recognised" in alert_outcome_text("a_new_status")


@pytest.mark.parametrize("status", STATUSES)
def test_the_calls_page_states_the_alert_outcome_for_every_status(status):
    call = _call_report(intake=CallIntake(caller_name="Jordan", urgency="emergency"))
    call = call.model_copy(
        update={
            "intake": call.intake.model_copy(
                update={"emergency_alert_status": status, "alert_outcome_recorded": True}
            )
        }
    )
    html = _render_call(call)
    # The page escapes its text, so compare against the escaped sentence.
    assert escape(alert_outcome_text(status), quote=True) in html


def test_an_emergency_call_with_no_alert_requested_still_says_so():
    call = _call_report(
        intake=CallIntake(
            caller_name="Jordan",
            urgency="emergency",
            emergency_alert_status="not_requested",
            alert_outcome_recorded=True,
        )
    )
    assert "No owner alert was requested" in _render_call(call)
    assert "not proof" not in _render_call(call)


def test_an_older_report_with_no_alert_field_is_not_called_unrequested():
    """A report saved before this field existed has no outcome to read."""
    call = _call_report(intake=CallIntake(caller_name="Jordan", urgency="emergency"))
    assert "emergency_alert_status" not in call.intake.model_fields_set
    html = _render_call(call)
    assert "no saved owner-alert outcome" in html
    assert "No owner alert was requested" not in html
    items = build_queue([], [call], call.ended_at)
    flagged = [item for item in items if item.kind == "emergency_alert"]
    assert len(flagged) == 1 and "no saved owner-alert outcome" in flagged[0].line


def test_a_routine_call_is_not_cluttered_with_an_alert_line():
    call = _call_report(intake=CallIntake(caller_name="Jordan", urgency="routine"))
    assert "Owner alert" not in _render_call(call)


@pytest.mark.parametrize("status", [s for s in STATUSES if s != "accepted"])
def test_the_queue_flags_an_emergency_whose_alert_was_not_accepted(status):
    call = _call_report(intake=CallIntake(caller_name="Jordan", urgency="emergency"))
    call = call.model_copy(
        update={
            "intake": call.intake.model_copy(
                update={"emergency_alert_status": status, "alert_outcome_recorded": True}
            )
        }
    )
    items = build_queue([], [call], call.ended_at)
    flagged = [item for item in items if item.kind == "emergency_alert"]
    assert len(flagged) == 1
    assert flagged[0].line == alert_outcome_text(status)
    assert flagged[0].href.endswith(call.call_id)


def test_the_queue_does_not_flag_an_emergency_the_carrier_accepted():
    call = _call_report(intake=CallIntake(caller_name="Jordan", urgency="emergency"))
    call = call.model_copy(
        update={"intake": call.intake.model_copy(update={"emergency_alert_status": "accepted"})}
    )
    items = build_queue([], [call], call.ended_at)
    assert [item for item in items if item.kind == "emergency_alert"] == []


def test_the_queue_flags_a_hazard_call_whose_alert_never_left():
    call = _call_report(
        intake=CallIntake(
            caller_name="Jordan", urgency="routine", safety_hazard="gas_smell",
            emergency_alert_status="held_configuration",
        )
    )
    items = build_queue([], [call], call.ended_at)
    flagged = [item for item in items if item.kind == "emergency_alert"]
    assert len(flagged) == 1
    assert "not sent" in flagged[0].line


def test_a_routine_call_with_no_alert_is_not_in_the_queue():
    call = _call_report(intake=CallIntake(caller_name="Jordan", urgency="routine"))
    items = build_queue([], [call], call.ended_at)
    assert [item for item in items if item.kind == "emergency_alert"] == []


def test_an_unrecorded_alert_survives_a_call_state_round_trip():
    """Save and reload must not turn "never recorded" into "not requested"."""
    intake = CallIntake(caller_name="Jordan", urgency="emergency")
    assert intake.emergency_alert_status is None
    reloaded = CallIntake.model_validate_json(intake.model_dump_json())
    assert reloaded.emergency_alert_status is None
    assert recorded_alert_status(reloaded) == "not_recorded"

    explicit = CallIntake(
        caller_name="Jordan",
        urgency="routine",
        emergency_alert_status="not_requested",
        alert_outcome_recorded=True,
    )
    again = CallIntake.model_validate_json(explicit.model_dump_json())
    assert recorded_alert_status(again) == "not_requested"


def test_an_unrecorded_alert_survives_a_report_round_trip():
    """The report outbox stores and reloads the same intake; the two stay apart."""
    call = _call_report(intake=CallIntake(caller_name="Jordan", urgency="emergency"))
    stored = CallReport.model_validate_json(call.model_dump_json())
    assert recorded_alert_status(stored.intake) == "not_recorded"
    assert "no saved owner-alert outcome" in _render_call(stored)

    explicit = _call_report(
        intake=CallIntake(
            caller_name="Jordan",
            urgency="emergency",
            emergency_alert_status="not_requested",
            alert_outcome_recorded=True,
        )
    )
    stored = CallReport.model_validate_json(explicit.model_dump_json())
    assert recorded_alert_status(stored.intake) == "not_requested"
    assert "No owner alert was requested" in _render_call(stored)


def test_a_finished_routine_call_states_that_no_alert_was_requested():
    routine = CallIntake(caller_name="Jordan", urgency="routine")
    assert with_recorded_alert(routine).emergency_alert_status == "not_requested"


@pytest.mark.parametrize(
    "intake",
    [
        CallIntake(caller_name="Jordan", urgency="emergency"),
        CallIntake(caller_name="Jordan", urgency="routine", safety_hazard="gas_smell"),
    ],
)
def test_a_hazard_or_emergency_call_never_claims_an_alert_was_not_requested(intake):
    assert with_recorded_alert(intake).emergency_alert_status is None


def test_an_existing_alert_outcome_is_left_alone():
    held = CallIntake(caller_name="Jordan", urgency="routine", emergency_alert_status="failed")
    assert with_recorded_alert(held).emergency_alert_status == "failed"


def test_an_old_row_with_a_serialized_default_is_not_read_as_a_decision():
    """Before this build tracked outcomes, every row carried the default value."""
    old = CallIntake.model_validate(
        {"caller_name": "Jordan", "urgency": "emergency", "emergency_alert_status": "not_requested"}
    )
    assert old.alert_outcome_recorded is False
    assert recorded_alert_status(old) == "not_recorded"
    html = _render_call(_call_report(intake=old))
    assert "no saved owner-alert outcome" in html
    assert "No owner alert was requested" not in html
    assert old.model_dump_json() and recorded_alert_status(
        CallIntake.model_validate_json(old.model_dump_json())
    ) == "not_recorded"


def test_a_recorded_outcome_is_trusted_even_without_the_marker():
    """A value the default could never produce is a real attempt outcome."""
    old = CallIntake.model_validate(
        {"caller_name": "Jordan", "urgency": "emergency", "emergency_alert_status": "failed"}
    )
    assert old.alert_outcome_recorded is False
    assert recorded_alert_status(old) == "failed"


async def test_the_alert_path_marks_its_own_outcome(monkeypatch):
    deps = deps_for(sms_outbound_enabled=False)
    assert await notify_emergency(deps) == "disabled"
    assert deps.intake.alert_outcome_recorded is True
    assert recorded_alert_status(deps.intake) == "disabled"
