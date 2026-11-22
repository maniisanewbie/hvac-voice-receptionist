"""Extra free-only load, crash and outage checks, separate from the baseline suite.

All caller details and destinations are synthetic. Python network connections
are blocked except localhost; model and calendar adapters are in-memory fakes.
"""

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from app.agent.intake import AppointmentRequest, CallIntake
from app.agent.state import PostgresCallStateStore, state_key
from app.core.config import Settings
from app.reporting.outbox import ReportOutbox, sink_id
from app.reporting.report import JsonlCallReporter, report_call
from app.reporting.summary import generate_summary, render_facts, stored_facts
from app.voice.session import DelegationRequestEvent, SessionEvent, TranscriptEvent
from tests.test_google_calendar import FakeResponse
from tests.test_openai_sip import sign
from tests.test_owner_report_handoff import client_for
from tests.test_phone_calls import incoming_payload, make_service, make_tenant
from tests.test_reporting import make_deps
from tests.test_summary_outbox import fake_summary

PG_CTL = os.getenv("LOCAL_TEST_PG_CTL")
PG_DATA = os.getenv("LOCAL_TEST_PG_DATA")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    original = socket.socket.connect
    original_ex = socket.socket.connect_ex
    original_dns = socket.getaddrinfo

    def allowed(address):
        return not isinstance(address, tuple) or address[0] in {"127.0.0.1", "::1", "localhost"}

    def guarded(sock, address):
        assert allowed(address), "External connections are forbidden in free tests"
        return original(sock, address)

    def guarded_ex(sock, address):
        assert allowed(address), "External connections are forbidden in free tests"
        return original_ex(sock, address)

    def guarded_dns(host, *args, **kwargs):
        assert host in {"127.0.0.1", "::1", "localhost", None}, "External DNS is forbidden"
        return original_dns(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_dns)


@pytest.fixture
def dsn():
    value = os.environ.get("LOCAL_TEST_POSTGRES_DSN")
    if not value:
        pytest.skip("local Postgres required")
    assert "@127.0.0.1:55432/" in value
    return value


async def until(predicate, timeout=15):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def test_120_complete_calls_with_600_retries_and_30_reconnects(tmp_path, monkeypatch, dsn):
    import app.calls.phone as phone
    import app.reporting.summary as summary
    import app.scheduling.google_calendar as calendar

    await ReportOutbox(dsn).initialize()
    monkeypatch.setattr(phone, "REATTACH_BACKOFF_SECONDS", (0.001, 0.001))
    posts = []
    summary_names = []
    initial_turns = []

    class Session:
        def post(self, url, json, timeout):
            posts.append(json)
            return FakeResponse({"id": "mock-" + json["extendedProperties"]["private"]["callId"]})

    def adapter(**kwargs):
        return calendar.GoogleWorkCalendar(
            kwargs["calendar_id"],
            None,
            kwargs["timezone"],
            session=Session(),
            booking_rules=kwargs["booking_rules"],
            test_mode=kwargs["test_mode"],
        )

    async def summarize(intake, settings):
        summary_names.append(intake.caller_name)
        return await generate_summary(intake, settings, model=fake_summary())

    monkeypatch.setattr(calendar, "google_work_calendar", adapter)
    monkeypatch.setattr(summary, "generate_summary", summarize)
    reports = tmp_path / "load-reports.jsonl"
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_concurrent_calls=12,
        phone_max_call_seconds=120,
        call_state_database_url=dsn,
        call_summary_enabled=True,
        call_report_path=reports,
        call_log_path=None,
        google_calendar_id="synthetic@example.invalid",
        google_service_account_json="{}",
        calendar_test_mode=True,
    )
    provider.reattach_error = None

    def model(messages, info):
        last = messages[-1]
        if any(isinstance(part, ToolReturnPart) for part in last.parts):
            return ModelResponse(parts=[TextPart("This request is pending staff confirmation.")])
        prompt = str(last.parts[-1].content)
        index = int(re.search(r"LOAD-(\d+)", prompt).group(1))
        initial_turns.append(index)
        if "book LOAD-" in prompt:
            tool, args = "request_appointment", {"preferred_window": "tomorrow morning"}
        else:
            tool, args = (
                "update_call_intake",
                {
                    "caller_name": f"Synthetic {index}",
                    "callback_phone": f"555{index:07d}",
                    "service_address": f"{index} Test Lane",
                    "issue_summary": f"Furnace fault {index}",
                },
            )
        return ModelResponse(parts=[ToolCallPart(tool, args=args, tool_call_id=uuid4().hex)])

    service._agent.model = FunctionModel(model)
    prefix = uuid4().hex
    try:
        for offset in range(0, 120, 12):
            ids = [(n, f"{prefix}-LOAD-{n}") for n in range(offset, offset + 12)]
            for _, sid in ids:
                body = incoming_payload(sid)
                await asyncio.gather(*(service.receive_webhook(body, sign(body)) for _ in range(6)))
            await until(lambda ids=ids: all(sid in provider.voices for _, sid in ids))
            for index, sid in ids:
                voice = provider.voices[sid]
                await voice.queue.put(SessionEvent(kind="started"))
                await voice.queue.put(TranscriptEvent(role="user", text=f"intake LOAD-{index}"))
                await voice.queue.put(DelegationRequestEvent(delegation_id="intake"))
            await until(lambda ids=ids: all(provider.voices[sid].responses for _, sid in ids))
            for index, sid in ids:
                if index % 4 == 0:
                    original = provider.voices[sid]
                    await original.queue.put(None)
                    await until(
                        lambda sid=sid, original=original: provider.voices[sid] is not original
                    )
                    await provider.voices[sid].queue.put(
                        DelegationRequestEvent(delegation_id="intake")
                    )
                voice = provider.voices[sid]
                await voice.queue.put(TranscriptEvent(role="user", text=f"book LOAD-{index}"))
                await voice.queue.put(DelegationRequestEvent(delegation_id="book"))
            await until(
                lambda ids=ids: all(
                    any(delegation == "book" for _, delegation in provider.voices[sid].responses)
                    for _, sid in ids
                )
            )
            for _, sid in ids:
                await provider.voices[sid].queue.put(
                    SessionEvent(kind="ended", detail="remote_hangup")
                )
            await until(
                lambda: not service._active and not service._tasks and not service._teardowns
            )
        saved = [json.loads(line) for line in reports.read_text().splitlines()]
        assert len(saved) == len(provider.accepted) == len(posts) == len(summary_names) == 120
        assert len(provider.attaches) == 150
        assert len(initial_turns) == 240
        assert len({item["call_id"] for item in saved}) == 120
        assert len({item["intake"]["caller_name"] for item in saved}) == 120
        for item in saved:
            index = int(item["call_id"].rsplit("-", 1)[-1])
            assert item["intake"]["caller_name"] == f"Synthetic {index}"
            assert item["intake"]["service_address"] == f"{index} Test Lane"
            assert item["summary_status"] == "model_validated"
            assert item["state_source"] == "postgres"
            assert item["intake"]["appointment"]["status"] == "pending_confirmation"
        assert all(item["status"] == "tentative" for item in posts)
        assert all(item["transparency"] == "transparent" for item in posts)
        assert all(item["summary"].startswith("[TEST] PENDING") for item in posts)
        assert not provider.rejected
        assert all(control.hang_ups == 0 for control in provider.controls.values())
    finally:
        await service.aclose()


async def test_1000_arrival_burst_obeys_three_call_limit_then_shutdowns_cleanly(tmp_path):
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_concurrent_calls=3,
        phone_max_call_seconds=60,
        call_log_path=tmp_path / "burst.jsonl",
    )
    prefix = uuid4().hex
    try:
        bodies = [incoming_payload(f"{prefix}-{n}") for n in range(1000)]
        await asyncio.gather(*(service.receive_webhook(body, sign(body)) for body in bodies))
        await until(lambda: len(provider.accepted) == 3 and len(provider.rejected) == 997)
        assert service.active_calls() == 3
        assert all(code == 486 for _, _, code in provider.rejected)
        # A further 500 retries of an active call cannot consume another slot.
        await asyncio.gather(
            *(service.receive_webhook(bodies[0], sign(bodies[0])) for _ in range(500))
        )
        assert len(provider.accepted) == 3
    finally:
        await service.aclose()
    assert not service._active and not service._tasks and not service._teardowns
    assert len(provider.controls) == 3
    assert all(control.hang_ups == 1 for control in provider.controls.values())


async def test_128_competing_durable_claims_have_one_winner_per_tenant(tmp_path, dsn):
    outbox = ReportOutbox(dsn)
    await outbox.initialize()
    deps = make_deps(Settings(realtime_voice_api_key="fake", call_state_database_url=dsn))
    deps.call = replace(deps.call, call_id=uuid4().hex)
    sink = JsonlCallReporter(tmp_path / "claim.jsonl")
    deps.reporter = sink
    await report_call(deps)
    sem = asyncio.Semaphore(12)

    async def claim(index):
        async with sem:
            tenant = f"synthetic-tenant-{index % 8}"
            return tenant, await outbox.claim_summary(tenant, deps.call.call_id)

    results = await asyncio.gather(*(claim(i) for i in range(128)))
    winners = [tenant for tenant, won in results if won]
    assert len(winners) == len(set(winners)) == 8

    # A saved report can never be claimed by any of 128 racing retries.
    async def report_claim():
        async with sem:
            return await outbox.claim(deps.call.tenant_id, deps.call.call_id, sink_id(sink))

    assert not any(await asyncio.gather(*(report_claim() for _ in range(128))))
    assert len((tmp_path / "claim.jsonl").read_text().splitlines()) == 1


def _pg(action):
    args = [str(PG_CTL), "-D", str(PG_DATA)]
    if action == "start":
        args += [
            "-l",
            str(Path(PG_DATA) / "free-extra-tests.log"),
            "-o",
            "-p 55432 -h 127.0.0.1 -k /tmp",
        ]
    else:
        args += ["-m", "fast"]
    subprocess.run([*args, action], check=True, capture_output=True, text=True)


@pytest.mark.skipif(
    not (PG_CTL and PG_DATA), reason="explicit local-only Postgres outage harness required"
)
async def test_actual_database_loss_holds_calendar_summary_and_delivery(tmp_path, monkeypatch, dsn):
    from pydantic_ai import RunContext

    import app.reporting.summary as summary
    from app.agent.tools.receptionist import request_appointment

    await ReportOutbox(dsn).initialize()
    settings = Settings(
        realtime_voice_api_key="fake",
        call_state_database_url=dsn,
        call_summary_enabled=True,
        call_log_path=tmp_path / "fallback.jsonl",
        owner_dashboard_token="synthetic-token",
    )
    deps = make_deps(settings)
    deps.call = replace(deps.call, call_id=uuid4().hex)
    deps.intake = CallIntake(
        caller_name="Before outage",
        callback_phone="5550101234",
        service_address="1 Test Lane",
        issue_summary="Synthetic fault",
    )
    await PostgresCallStateStore(dsn).save(deps.call.tenant_id, state_key(deps.call), deps.intake)
    attempts = []

    class NeverCalendar:
        async def submit_request(self, request):
            attempts.append("calendar")
            raise AssertionError("Calendar must not be called without durable write-ahead state")

    class NeverSink:
        async def report(self, report):
            attempts.append("sink")
            raise AssertionError("External report must be held during an outbox outage")

    async def forbidden(*args, **kwargs):
        attempts.append("summary")
        raise AssertionError("Summary must not run without durable budget claim")

    deps.calendar = NeverCalendar()
    deps.reporter = NeverSink()
    monkeypatch.setattr(summary, "generate_summary", forbidden)
    _pg("stop")
    try:
        deps.intake.caller_name = "Corrected during outage"
        context = RunContext(deps=deps, model=deps.agent.model, usage=None, prompt="synthetic")
        result = await request_appointment(context, "tomorrow morning")
        assert result.startswith("Not submitted: safe booking state unavailable")
        assert deps.intake.appointment.status == "not_submitted"
        await report_call(deps)
        client = client_for(settings)
        response = client.get("/owner/reports", headers={"Authorization": "Bearer synthetic-token"})
        assert response.status_code == 503
        assert attempts == []
        report = json.loads(settings.call_log_path.read_text().strip())
        assert report["state_source"] == "persistence_failed"
        assert report["summary_status"] == "deterministic"
        assert report["intake"]["caller_name"] == "Corrected during outage"
        assert report["intake"]["appointment"]["status"] == "not_submitted"
    finally:
        _pg("start")
    assert await PostgresCallStateStore(dsn).load(deps.call.tenant_id, state_key(deps.call))


async def test_hard_process_kill_after_calendar_accept_prevents_resubmission(tmp_path, dsn):
    import psycopg

    call_id = "crash-" + uuid4().hex
    marker = tmp_path / "mock-calendar-accepted.jsonl"
    result = tmp_path / "restored-report.json"
    env = dict(os.environ, LOCAL_TEST_POSTGRES_DSN=dsn)
    command = [sys.executable, "-m", "tests.free_crash_worker", call_id, str(marker), str(result)]
    process = await asyncio.create_subprocess_exec(
        *command,
        "before-kill",
        cwd=ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await until(marker.exists)
        process.kill()
        await process.wait()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == -9
    before = await PostgresCallStateStore(dsn).load("default", "phone:" + call_id)
    assert before.appointment.status == "unknown"
    assert before.caller_name == "Synthetic crash caller"
    second = await asyncio.create_subprocess_exec(
        *command,
        "after-restart",
        cwd=ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(second.communicate(), timeout=20)
    assert second.returncode == 0, (stdout.decode(), stderr.decode())
    saved = json.loads(result.read_text())
    assert saved["intake"]["appointment"]["status"] == "unknown"
    assert saved["intake"]["caller_name"] == "Synthetic crash caller"
    assert saved["summary_status"] == "model_validated"
    assert len(marker.read_text().splitlines()) == 1
    # The first process died before teardown; the rebuilt process saved one report.
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM call_reports WHERE call_id=%s", (call_id,)
        )
        assert (await cursor.fetchone())[0] == 1


@pytest.mark.parametrize("field", list(stored_facts(CallIntake())))
@pytest.mark.parametrize("fault", ["changed", "omitted", "duplicated"])
async def test_each_summary_field_rejects_corruption_and_keeps_every_stored_fact(field, fault):
    intake = CallIntake(
        caller_name="Synthetic caller",
        callback_phone="5550101234",
        service_address="1 Test Lane",
        issue_summary="Furnace not heating",
        appointment=AppointmentRequest(preferred_window="tomorrow morning", status="unknown"),
    )
    facts = stored_facts(intake)
    count = 0

    def corrupted(messages, info):
        nonlocal count
        count += 1
        proposed = [{"field": key, "value": value} for key, value in facts.items()]
        if fault == "changed":
            next(item for item in proposed if item["field"] == field)["value"] = "different"
        elif fault == "omitted":
            proposed = [item for item in proposed if item["field"] != field]
        else:
            proposed.append({"field": field, "value": facts[field]})
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, args={"facts": proposed})]
        )

    text, status = await generate_summary(intake, Settings(), model=FunctionModel(corrupted))
    assert count == 1
    assert status == "rejected_ungrounded"
    assert text == render_facts(facts)
