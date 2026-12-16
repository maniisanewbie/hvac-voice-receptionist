"""Call-end reporting: JSONL sink, opt-in behavior, and per-tenant resolution."""

import json
import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agent.agent import create_agent
from app.agent.dependencies import AgentDependencies
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.reporting.report import (
    JsonlCallReporter,
    NoCallReporter,
    report_call,
    reporter_for,
)
from app.telephony.call import CallContext
from app.tenants.models import Tenant


def make_deps(settings: Settings) -> AgentDependencies:
    return AgentDependencies(
        settings=settings,
        agent=create_agent(settings),
        business=BusinessProfile.from_settings(settings),
        call=CallContext(
            channel="phone",
            tenant_id="default",
            caller_number="+15551234567",
            called_number="+15555550100",
        ),
    )


def make_tenant(reporting: object = None, calendar: object = None) -> Tenant:
    return Tenant(
        id="acme",
        business=BusinessProfile(name="Acme HVAC"),
        reporting=reporting,
        calendar=calendar,
    )


async def test_report_call_writes_jsonl_line(tmp_path: Path) -> None:
    settings = Settings(
        realtime_voice_api_key="test",
        call_report_path=tmp_path / "reports" / "calls.jsonl",
    )
    deps = make_deps(settings)
    deps.reporter = reporter_for(None, settings)
    deps.intake.caller_name = "Jordan"
    deps.intake.callback_phone = "555 123 4567"
    deps.intake.issue_summary = "AC not cooling"
    deps.intake.urgency = "urgent"

    await report_call(deps, end_reason="remote", billed_seconds=12.5)

    lines = settings.call_report_path.read_text().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["call_id"] == deps.call.call_id
    assert record["channel"] == "phone"
    assert record["tenant_id"] == "default"
    assert record["caller_number"] == "+15551234567"
    assert record["called_number"] == "+15555550100"
    assert record["end_reason"] == "remote"
    assert record["billed_seconds"] == 12.5
    assert record["intake"]["caller_name"] == "Jordan"
    assert record["intake"]["issue_summary"] == "AC not cooling"
    assert record["intake"]["urgency"] == "urgent"
    assert "ended_at" in record


async def test_report_call_is_inert_without_configuration(tmp_path: Path) -> None:
    deps = make_deps(Settings(realtime_voice_api_key="test", call_log_path=None))
    assert isinstance(deps.reporter, NoCallReporter)
    await report_call(deps, end_reason="idle_timeout")
    assert not (tmp_path / "calls.jsonl").exists()


async def test_report_call_appends_to_call_log(tmp_path: Path) -> None:
    settings = Settings(
        realtime_voice_api_key="test",
        call_report_path=None,
        call_log_path=tmp_path / "log" / "calls.jsonl",
    )
    deps = make_deps(settings)
    deps.intake.caller_name = "Jordan"

    await report_call(deps, end_reason="remote", billed_seconds=8.0)

    lines = settings.call_log_path.read_text().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["call_id"] == deps.call.call_id
    assert record["end_reason"] == "remote"
    assert record["intake"]["caller_name"] == "Jordan"
    # The log fires even without an opt-in report sink.
    assert isinstance(deps.reporter, NoCallReporter)


async def test_report_sink_failure_is_logged_not_raised(caplog) -> None:
    class FailingReporter:
        async def report(self, report) -> None:
            raise RuntimeError("sink down")

    deps = make_deps(Settings(realtime_voice_api_key="test"))
    deps.reporter = FailingReporter()
    with caplog.at_level(logging.WARNING):
        await report_call(deps)
    assert "Call report delivery failed" in caplog.text


def test_reporter_for_prefers_tenant_over_platform(tmp_path: Path) -> None:
    tenant_path = tmp_path / "tenant.jsonl"
    tenant = make_tenant(reporting={"type": "jsonl", "path": str(tenant_path)})
    settings = Settings(realtime_voice_api_key="test", call_report_path=tmp_path / "platform.jsonl")
    reporter = reporter_for(tenant, settings)
    assert isinstance(reporter, JsonlCallReporter)
    assert reporter._path == tenant_path


def test_reporter_for_platform_fallback_and_default(tmp_path: Path) -> None:
    settings = Settings(call_report_path=tmp_path / "platform.jsonl")
    assert isinstance(reporter_for(None, settings), JsonlCallReporter)
    assert isinstance(reporter_for(make_tenant(), settings), JsonlCallReporter)
    assert isinstance(reporter_for(make_tenant(), Settings()), NoCallReporter)


def test_tenant_reporting_config_validation(tmp_path: Path) -> None:
    tenant = make_tenant(reporting={"type": "jsonl", "path": "reports/acme.jsonl"})
    assert tenant.reporting is not None
    assert tenant.reporting.path == Path("reports/acme.jsonl")
    assert make_tenant(reporting="").reporting is None
    with pytest.raises(ValidationError):
        make_tenant(reporting={"type": "carrier-pigeon", "path": "x.jsonl"})
    with pytest.raises(ValidationError):
        make_tenant(reporting={"type": "jsonl", "path": "x.jsonl", "surprise": 1})



async def test_a_broken_report_outbox_never_sends_an_unsaved_report(monkeypatch, tmp_path):
    """The outbox is the record; a sink must not receive what it could not save.

    With a database configured, the report is saved before any delivery. If the
    save fails, delivery is held (and logged), because a sent alert with no
    saved record is exactly what the trial meter and the owner's page cannot see.
    """
    from app.reporting import outbox as outbox_module

    delivered: list[str] = []

    class FailingOutbox(outbox_module.ReportOutbox):
        def __init__(self, _dsn: str) -> None:
            pass

        async def enqueue(self, _report, _reporters) -> None:
            raise RuntimeError("the database is not answering")

    class CountingReporter:
        _path = "counting"

        async def report(self, _report) -> str:
            delivered.append("sent")
            return "accepted"

    monkeypatch.setattr(outbox_module, "ReportOutbox", FailingOutbox)
    settings = Settings(
        realtime_voice_api_key="test",
        call_state_database_url="postgresql://user:pass@127.0.0.1:1/db",
    )
    deps = make_deps(settings)
    deps.reporter = CountingReporter()

    await report_call(deps, end_reason="remote", billed_seconds=9.0)

    assert delivered == []
