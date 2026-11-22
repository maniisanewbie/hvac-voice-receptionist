"""One simulated phone lifecycle with real local Postgres/files, no paid network.

Fake model follows an explicit script. This proves wiring and state, not speech
recognition, human interruption handling, or real-model no-repeat compliance.
"""

import asyncio
import json
import os
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from app.agent.state import PostgresCallStateStore
from app.reporting.outbox import ReportOutbox
from app.voice.session import DelegationRequestEvent, SessionEvent, TranscriptEvent
from tests.test_openai_sip import sign
from tests.test_phone_calls import incoming_payload, make_service, make_tenant, wait_call


async def until(predicate, timeout=4):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_next_simulated_phone_call_memory_reconnect_booking_and_report(tmp_path, monkeypatch):
    import app.calls.phone as phone_module

    monkeypatch.setattr(phone_module, "REATTACH_BACKOFF_SECONDS", (0.01, 0.01))
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    await ReportOutbox(dsn).initialize()
    report_path = tmp_path / "reports.jsonl"
    requests_path = tmp_path / "requests.jsonl"
    sid = "local-contract-" + uuid4().hex
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        call_state_database_url=dsn,
        call_report_path=report_path,
        work_calendar_path=requests_path,
        call_log_path=tmp_path / "calls.jsonl",
        phone_max_call_seconds=60,
    )
    provider.reattach_error = None
    prompts = []

    def model(messages, info):
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            text = "Recorded. What address should the team use?"
            if any(
                "pending confirmation" in str(p.content)
                for p in last.parts
                if isinstance(p, ToolReturnPart)
            ):
                text = "Your request is pending staff confirmation, not a confirmed reservation."
            return ModelResponse(parts=[TextPart(content=text)])
        prompt = str(last.parts[-1].content)
        prompts.append(prompt)
        if "first intake" in prompt:
            calls = [
                ("update_call_intake", {"caller_name": "Dana", "issue_summary": "Furnace out"}),
                ("defer_call_intake_fields", {"fields": ["callback_phone"], "status": "later"}),
            ]
        elif "correct details" in prompt:
            assert "caller name: Dana" in prompt
            assert "callback_phone: later; do not ask again" in prompt
            calls = [
                (
                    "update_call_intake",
                    {
                        "caller_name": "Dina",
                        "callback_phone": "5551234567",
                        "service_address": "12 Test Lane",
                    },
                )
            ]
        elif "request service" in prompt:
            assert "caller name: Dina" in prompt and "caller name: Dana" not in prompt
            assert "callback_phone: later" not in prompt
            calls = [("request_appointment", {"preferred_window": "tomorrow morning"})]
        else:
            raise AssertionError("Unexpected fake-model input")
        return ModelResponse(
            parts=[ToolCallPart(tool_name=n, args=a, tool_call_id=uuid4().hex) for n, a in calls]
        )

    service._agent.model = FunctionModel(model)
    try:
        body = incoming_payload(sid)
        assert (await service.receive_webhook(body, sign(body))).status == "accepted"
        await until(lambda: sid in provider.voices)
        first = provider.voices[sid]
        await first.queue.put(SessionEvent(kind="started"))
        await first.queue.put(TranscriptEvent(role="user", text="first intake"))
        await first.queue.put(DelegationRequestEvent(delegation_id="d1"))
        await until(lambda: bool(first.responses))
        state = await PostgresCallStateStore(dsn).load("default", "phone:" + sid)
        assert state.caller_name == "Dana"
        assert state.deferred_fields == {"callback_phone": "later"}
        # Lose sideband after completed intake. Replay d1 must not re-run backend.
        await first.queue.put(None)
        await until(lambda: provider.voices[sid] is not first)
        second = provider.voices[sid]
        await second.queue.put(DelegationRequestEvent(delegation_id="d1"))
        await second.queue.put(TranscriptEvent(role="user", text="correct details"))
        await second.queue.put(DelegationRequestEvent(delegation_id="d2"))
        await until(lambda: len(second.responses) == 1)
        await second.queue.put(TranscriptEvent(role="user", text="request service"))
        await second.queue.put(DelegationRequestEvent(delegation_id="d3"))
        await until(lambda: len(second.responses) == 2)
        assert "pending staff confirmation" in second.responses[-1][0]
        await second.queue.put(SessionEvent(kind="ended", detail="remote_hangup"))
        await wait_call(service, sid, timeout=5)
        report = json.loads(report_path.read_text().strip())
        request = json.loads(requests_path.read_text().strip())
        assert request["caller_name"] == report["intake"]["caller_name"] == "Dina"
        assert report["state_source"] == "postgres"
        assert "Caller name: Dina" in report["summary"]
        assert "Booking status: pending_confirmation" in report["summary"]
        assert "later" not in report["summary"]
        assert report["intake"]["appointment"]["status"] == "pending_confirmation"
        persisted = await ReportOutbox(dsn).read("default", sid)
        assert persisted[0]["intake"]["caller_name"] == "Dina"
        assert set(persisted[1].values()) == {"saved"}
        assert len(prompts) == 3
        assert provider.controls[sid].hang_ups == 0
    finally:
        await service.aclose()
