"""End-to-end phone-call flow with a real sideband session over a fake transport.

The OpenAI side is mocked at the wire level: `PhoneCallService` runs unchanged
(webhook verify -> tenant routing -> accept -> sideband attach -> bridge), but
`attach` returns a real `OpenAILiveSidebandSession` bound to a queue-fed fake
connection, so commentary appends, event mapping, and delegation handling are
all exercised for real.
"""

import asyncio
import json

from app.voice.openai_live import OpenAILiveSidebandSession
from tests.test_openai_live import (
    FakeClient,
    _FakeSession,
    _sideband_event,
    session_resource,
)
from tests.test_openai_sip import sign
from tests.test_phone_calls import (
    incoming_payload,
    make_service,
    make_tenant,
    wait_call,
)


class QueueSidebandConnection:
    """`AsyncSidebandConnection` stand-in driven by test-pushed server events."""

    def __init__(self) -> None:
        self.session = _FakeSession()
        self._queue: asyncio.Queue = asyncio.Queue()

    def push(self, payload: dict) -> None:
        self._queue.put_nowait(_sideband_event(payload))

    def end(self) -> None:
        self._queue.put_nowait(None)

    def __aiter__(self) -> "QueueSidebandConnection":
        return self

    async def __anext__(self):
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item


async def test_first_call_flows_end_to_end(tmp_path) -> None:
    report_path = tmp_path / "reports.jsonl"
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        call_report_path=report_path,
    )
    conns: dict[str, QueueSidebandConnection] = {}

    def attach(tenant, session_id):
        provider.attaches.append(session_id)
        conn = QueueSidebandConnection()
        conns[session_id] = conn
        return OpenAILiveSidebandSession(FakeClient(conn), session_id)

    provider.attach = attach

    # Signed live.transport.incoming webhook -> accepted and routed to default.
    body = incoming_payload("live_e2e")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == [("default", "live_e2e")]
    conn = conns["live_e2e"]

    # session.started -> exactly one greeting nudge, tied to no delegation.
    conn.push(
        {"type": "session.started", "event_id": "e1", "session": session_resource()}
    )
    await asyncio.sleep(0.1)
    greetings = [
        entry for entry in conn.session.commentary.appended if entry["delegation_id"] is None
    ]
    assert greetings == [
        {
            "content": greetings[0]["content"],
            "delegation_id": None,
            "event_id": "greeting_live_e2e",
        }
    ]
    assert "default HVAC" in greetings[0]["content"]

    # Caller speaks, the client delegates once -> exactly one agent response.
    conn.push(
        {
            "type": "session.input_transcript.delta",
            "event_id": "e2",
            "delta": "My furnace is out.",
            "start_ms": 0,
            "end_ms": 1,
        }
    )
    conn.push(
        {
            "type": "session.delegation.created",
            "event_id": "e3",
            "offset_ms": 0,
            "delegation": {"id": "d1", "target": "client", "type": "delegation"},
        }
    )
    await asyncio.sleep(0.8)  # transcript settle + agent run, as in test_phone_calls
    answers = [e for e in conn.session.commentary.appended if e["delegation_id"] == "d1"]
    assert [a["content"] for a in answers] == ["ok"]
    assert len(conn.session.commentary.appended) == 2  # greeting + the one answer

    # The remote party hangs up: session.closed ends the call without us
    # sending a hangup or a transfer.
    conn.push(
        {
            "type": "session.closed",
            "event_id": "e4",
            "session": session_resource(),
            "reason": "remote_hangup",
            "usage": {"seconds": 12.0},
        }
    )
    await wait_call(service, "live_e2e")

    control = provider.controls["live_e2e"]
    assert (control.hang_ups, control.transfer_calls) == (0, 0)
    assert provider.attaches == ["live_e2e"]  # no reattach was needed

    (report,) = [json.loads(line) for line in report_path.read_text().splitlines()]
    assert report["channel"] == "phone"
    assert report["tenant_id"] == "default"
    assert report["end_reason"] == "remote"

    await service.aclose()

