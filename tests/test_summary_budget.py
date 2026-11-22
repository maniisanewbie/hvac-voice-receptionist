import asyncio
import json
import os
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic_ai.exceptions import ModelHTTPError

from app.agent.intake import CallIntake
from app.core.config import Settings
from app.reporting.outbox import ReportOutbox
from app.reporting.report import JsonlCallReporter, report_call
from app.reporting.summary import generate_summary
from tests.test_reporting import make_deps
from tests.test_summary_outbox import fake_summary


async def test_oversized_summary_never_calls_model():
    def forbidden(*args, **kwargs):
        raise AssertionError("Model must not run")

    text, status = await generate_summary(
        CallIntake(message_for_staff="x" * 5000),
        Settings(),
        model=forbidden,
    )
    assert status == "input_limit_fallback"
    assert "x" * 5000 in text


async def test_summary_disables_sdk_retries_and_caps_request(monkeypatch):
    import app.reporting.summary as module

    attempts = []

    def respond(request):
        attempts.append(json.loads(request.content))
        return httpx.Response(
            429, json={"error": {"message": "mock rate limit", "type": "rate_limit"}}
        )

    configured = {}

    def client(**kwargs):
        configured.update(kwargs)
        return AsyncOpenAI(
            **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
        )

    monkeypatch.setattr(module, "AsyncOpenAI", client)
    with pytest.raises(ModelHTTPError):
        await generate_summary(
            CallIntake(caller_name="Synthetic caller"),
            Settings(call_summary_enabled=True, realtime_voice_api_key="fake-test-key"),
        )
    assert configured["max_retries"] == 0
    assert len(attempts) == 1
    assert attempts[0]["model"] == "gpt-6-luna"
    assert attempts[0]["max_output_tokens"] == 1024
    assert attempts[0]["store"] is False


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
@pytest.mark.parametrize("fails", [False, True])
async def test_one_summary_attempt_for_concurrent_and_rebuilt_teardown(
    tmp_path, monkeypatch, fails
):
    import app.reporting.summary as module

    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    outbox = ReportOutbox(dsn)
    await outbox.initialize()
    settings = Settings(
        realtime_voice_api_key="fake-test-key",
        call_summary_enabled=True,
        call_state_database_url=dsn,
        call_log_path=None,
    )
    deps = make_deps(settings)
    deps.call = replace(deps.call, call_id=uuid4().hex)
    deps.intake.caller_name = "Corrected synthetic name"
    deps.reporter = JsonlCallReporter(tmp_path / "reports.jsonl")
    attempts = 0
    original = generate_summary

    async def fake(intake, settings):
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.03)
        if fails:
            raise TimeoutError("Unknown outcome, never retry")
        return await original(intake, settings, model=fake_summary())

    monkeypatch.setattr(module, "generate_summary", fake)
    await asyncio.gather(report_call(deps), report_call(deps))
    rebuilt = make_deps(settings)
    rebuilt.call = deps.call
    rebuilt.intake = deps.intake.model_copy(deep=True)
    rebuilt.reporter = deps.reporter
    await report_call(rebuilt)
    assert attempts == 1
    lines = (tmp_path / "reports.jsonl").read_text().splitlines()
    assert len(lines) == 1
    report = json.loads(lines[0])
    assert report["summary_status"] == ("fallback" if fails else "model_validated")
    assert "Corrected synthetic name" in report["summary"]
    recent = await outbox.recent_reports(50)
    saved = next(item for item in recent if item["call_id"] == deps.call.call_id)
    assert set(saved["delivery_status"].values()) == {"saved"}


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_crash_after_claim_and_budget_failure_never_start_model(tmp_path, monkeypatch):
    import app.reporting.summary as module

    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    outbox = ReportOutbox(dsn)
    await outbox.initialize()
    deps = make_deps(
        Settings(
            realtime_voice_api_key="fake-test-key",
            call_summary_enabled=True,
            call_state_database_url=dsn,
            call_log_path=None,
        )
    )
    deps.call = replace(deps.call, call_id=uuid4().hex)
    deps.reporter = JsonlCallReporter(tmp_path / "reports.jsonl")

    async def forbidden(*args, **kwargs):
        raise AssertionError("Model must not run")

    monkeypatch.setattr(module, "generate_summary", forbidden)
    assert await outbox.claim_summary(deps.call.tenant_id, deps.call.call_id)
    await report_call(deps)
    saved = await outbox.read(deps.call.tenant_id, deps.call.call_id)
    assert saved[0]["summary_status"] == "already_attempted"
    deps.call = replace(deps.call, call_id=uuid4().hex)

    async def unavailable(*args, **kwargs):
        raise OSError("mock database claim failure")

    monkeypatch.setattr(ReportOutbox, "claim_summary", unavailable)
    await report_call(deps)
    saved = await outbox.read(deps.call.tenant_id, deps.call.call_id)
    assert saved[0]["summary_status"] == "fallback"
