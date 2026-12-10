import json
import os
from dataclasses import replace
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.agent.intake import AppointmentRequest, CallIntake
from app.core.config import Settings
from app.reporting.outbox import ReportOutbox, sink_id
from app.reporting.report import replay_report, report_call
from app.reporting.summary import generate_summary, stored_facts
from tests.test_reporting import make_deps


def fake_summary(*, invent=False):
    def fn(messages, info):
        content = messages[-1].parts[-1].content
        facts = json.loads(content)
        if invent:
            facts["caller_name"] = "Invented"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    args={"facts": [{"field": k, "value": v} for k, v in facts.items()]},
                )
            ]
        )

    return FunctionModel(fn)


async def test_summary_has_exact_latest_facts_and_unknowns():
    intake = CallIntake(
        caller_name="Corrected name",
        deferred_fields={"callback_phone": "later"},
        appointment=AppointmentRequest(preferred_window="tomorrow", status="unknown"),
    )
    text, status = await generate_summary(intake, Settings(), model=fake_summary())
    assert status == "model_validated"
    assert "Corrected name" in text
    assert "Callback phone: unknown" in text
    assert "Booking status: outcome unknown, staff must check" in text
    assert "later" in text


async def test_summary_rejects_invented_details_without_paid_retry():
    intake = CallIntake(caller_name="Dana")
    text, status = await generate_summary(intake, Settings(), model=fake_summary(invent=True))
    assert status == "rejected_ungrounded"
    assert "Invented" not in text
    assert "Dana" in text
    assert stored_facts(intake)["service_address"] == "unknown"


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_outbox_persists_before_send_and_does_not_duplicate(tmp_path):
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    outbox = ReportOutbox(dsn)
    await outbox.initialize()
    deps = make_deps(
        Settings(
            realtime_voice_api_key="test",
            call_log_path=tmp_path / "calls.jsonl",
            call_state_database_url=dsn,
        )
    )
    deps.call = replace(deps.call, call_id=uuid4().hex)
    deps.intake.caller_name = "Latest name"

    class Sink:
        _to = "configured-shop"
        calls = 0

        async def report(self, report):
            self.calls += 1
            saved = await outbox.read(report.tenant_id, report.call_id)
            assert saved[0]["intake"]["caller_name"] == "Latest name"
            assert saved[1][sink_id(self)] == "sending"
            return "accepted"

    sink = Sink()
    deps.reporter = sink
    await report_call(deps)
    await report_call(deps)
    assert sink.calls == 1
    record = await outbox.read(deps.call.tenant_id, deps.call.call_id)
    assert record[1][sink_id(sink)] == "accepted"
    assert record[0]["state_source"] == "postgres"
    assert "Latest name" in record[0]["summary"]
    assert await outbox.read("wrong-tenant", deps.call.call_id) is None


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_failed_replay_matches_destination_and_unknown_is_not_retried(tmp_path):
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    outbox = ReportOutbox(dsn)
    await outbox.initialize()
    deps = make_deps(
        Settings(realtime_voice_api_key="test", call_state_database_url=dsn, call_log_path=None)
    )
    deps.call = replace(deps.call, call_id=uuid4().hex)

    class Sink:
        _to = "original"
        calls = 0
        status = "failed"

        async def report(self, report):
            self.calls += 1
            return self.status

    sink = Sink()
    deps.reporter = sink
    await report_call(deps)
    sink._to = "new-unapproved-destination"
    await replay_report(deps, deps.call.call_id)
    assert sink.calls == 1
    sink._to = "original"
    sink.status = "unknown"
    await replay_report(deps, deps.call.call_id)
    assert sink.calls == 2
    await replay_report(deps, deps.call.call_id)
    assert sink.calls == 2


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_repeated_teardown_cannot_change_immutable_report_audience(tmp_path):
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    outbox = ReportOutbox(dsn)
    await outbox.initialize()
    deps = make_deps(
        Settings(realtime_voice_api_key="test", call_state_database_url=dsn, call_log_path=None)
    )
    deps.call = replace(deps.call, call_id=uuid4().hex)
    deps.intake.caller_name = "Original fact"

    class Sink:
        _to = "original"
        calls = 0

        async def report(self, report):
            self.calls += 1
            return "failed"

    sink = Sink()
    deps.reporter = sink
    await report_call(deps)
    sink._to = "different-destination"
    deps.intake.caller_name = "Changed fact"
    await report_call(deps)
    assert sink.calls == 1
    stored = await outbox.read(deps.call.tenant_id, deps.call.call_id)
    assert stored[0]["intake"]["caller_name"] == "Original fact"
    assert sink_id(sink) not in stored[1]


def test_the_deterministic_summary_speaks_plain_words_not_internal_tokens():
    from app.reporting.summary import render_facts

    intake = CallIntake(
        caller_name="Jordan",
        urgency="emergency",
        emergency_alert_status="held_configuration",
        appointment=AppointmentRequest(preferred_window="today", status="unknown"),
    )
    text = render_facts(stored_facts(intake))
    assert "held_configuration" not in text
    assert "no recipient or sending credential is configured" in text
    assert "outcome unknown, staff must check" in text
    assert "pending_confirmation" not in text


def test_the_summary_does_not_turn_an_unrecorded_alert_into_a_decision():
    from app.reporting.summary import render_facts

    intake = CallIntake(caller_name="Jordan", urgency="emergency")
    text = render_facts(stored_facts(intake))
    assert "no saved owner-alert outcome" in text
    assert "No owner alert was requested" not in text
