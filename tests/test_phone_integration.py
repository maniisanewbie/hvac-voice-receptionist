"""Signed webhooks, app lifespan, real SDK REST/WS serialization, and agent tools.

OpenAI HTTP is mocked; the sideband is a real loopback WebSocket server. Only
provider responses and the reasoning model are scripted, never SDK methods.
"""

import asyncio
import contextlib
import json
from unittest.mock import AsyncMock

import httpx2
import pytest
from httpx import ASGITransport, AsyncClient
from openai import AsyncOpenAI
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from app.agent.agent import create_agent
from app.calls.phone import REATTACH_INSTRUCTION
from app.core.config import Settings
from app.main import create_app
from app.telephony.openai_sip import OpenAISipProvider
from app.voice.openai_live import DELEGATION_ACK_DELAY_MS
from tests.test_openai_sip import SECRET, sign
from tests.test_phone_calls import incoming_payload, wait_call


def transcript(text: str, index: int) -> dict:
    return {
        "type": "session.input_transcript.delta",
        "event_id": f"t{index}",
        "delta": text,
        "start_ms": index * 1000,
        "end_ms": index * 1000 + 100,
    }


def delegation(index: int) -> dict:
    return {
        "type": "session.delegation.created",
        "event_id": f"d{index}",
        "offset_ms": index * 1000 + 100,
        "delegation": {"type": "delegation", "target": "client", "id": f"d{index}"},
    }


@pytest.mark.parametrize(
    ("webhook_only", "recovery", "remote_hangup"),
    [
        (False, None, False),
        (True, "disconnect", False),
        (True, None, True),
        (True, "rejected_update", False),
    ],
)
async def test_signed_phone_call_over_real_sdk_websocket(
    monkeypatch, tmp_path, webhook_only, recovery, remote_hangup
) -> None:
    requests: list[tuple[str, dict]] = []
    connections: asyncio.Queue[ServerConnection] = asyncio.Queue()
    commands: asyncio.Queue[dict] = asyncio.Queue()
    all_commands: list[dict] = []
    snapshots: list[dict] = []
    prompts: list[str] = []

    def handle_http(request):
        assert request.headers["authorization"] == "Bearer test"
        requests.append((request.url.path, json.loads(request.content or b"{}")))
        return httpx2.Response(200)

    async def handle_socket(socket: ServerConnection) -> None:
        assert socket.request is not None
        assert socket.request.path == "/v1/live/sessions/live_integration/attach"
        assert socket.request.headers["Authorization"] == "Bearer test"
        assert requests[0][0].endswith("/accept")
        await connections.put(socket)
        with contextlib.suppress(ConnectionClosed):
            async for raw in socket:
                command = json.loads(raw)
                all_commands.append(command)
                await commands.put(command)

    def model_fn(messages, info):
        if any(isinstance(part, ToolReturnPart) for part in messages[-1].parts):
            return ModelResponse(parts=[TextPart(content="Thanks. What else can I help with?")])
        prompt = next(
            part.content
            for message in reversed(messages)
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
        prompts.append(prompt)
        caller = prompt.split("<call_state>")[0]
        if "Correction" in caller:
            args = {"caller_name": "Taylor"}
        elif "Dana" in caller:
            args = {"caller_name": "Dana"}
        else:
            args = {"issue_summary": "AC not cooling"}
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="update_call_intake", args=args, tool_call_id=f"tool_{len(prompts)}"
                )
            ]
        )

    async with serve(handle_socket, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = AsyncOpenAI(
            api_key="test",
            websocket_base_url=f"ws://127.0.0.1:{port}/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle_http)),
        )
        settings = Settings(
            realtime_voice_api_key="test",
            openai_webhook_secret=SECRET,
            realtime_voice_idle_timeout_seconds=0,
            default_tenant_id="acme",
            business_name="Acme HVAC",
            webhook_only=webhook_only,
            call_report_path=tmp_path / "call_reports.jsonl",
        )
        provider = OpenAISipProvider(settings)
        provider._clients["test"] = client
        agent = create_agent(settings)
        agent.model = FunctionModel(model_fn)

        @agent.output_validator
        async def capture_intake(ctx, output):
            snapshots.append(ctx.deps.intake.model_dump())
            return output

        monkeypatch.setattr("app.main.get_settings", lambda: settings)
        monkeypatch.setattr("app.main.create_agent", lambda _: agent)
        # This test drives one agent end to end; the per-shop pool has its own tests.
        monkeypatch.setattr("app.main.TenantAgents", lambda settings, agent: None)
        monkeypatch.setattr("app.main.OpenAISipProvider", lambda _: provider)
        monkeypatch.setattr("app.main.check_reasoning_model", AsyncMock())
        app = create_app()
        async with app.router.lifespan_context(app):
            service = app.state.phone_calls
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as http:
                if webhook_only:
                    for path in ("/", "/health", "/ready", "/docs", "/openapi.json"):
                        assert (await http.get(path)).status_code == 404
                else:
                    assert (await http.get("/ready")).status_code == 200
                body = incoming_payload("live_integration")
                url = "/webhooks/openai/acme"
                invalid = await http.post(url, content=body, headers=sign(b"wrong"))
                assert invalid.status_code == 401
                assert not requests
                result = await http.post(url, content=body, headers=sign(body))
                assert result.json() == {"status": "accepted"}
                duplicate = await http.post(url, content=body, headers=sign(body))
                assert duplicate.json() == {"status": "duplicate"}
                socket = await asyncio.wait_for(connections.get(), 3)
                assert len(requests) == 1
                path, payload = requests[0]
                assert path == "/v1/live/sessions/live_integration/accept"
                session = payload["session"]
                assert session["type"] == "live"
                assert session["delegation"] == {
                    "type": "client",
                    "acknowledgement_delay_ms": DELEGATION_ACK_DELAY_MS,
                }
                assert "format" not in session["audio"]
                greeting = session["input"][0]
                assert greeting["role"] == "developer"
                assert "Acme HVAC" in greeting["content"][0]["text"]
                assert "virtual assistant" in greeting["content"][0]["text"]

                for index, text in enumerate(
                    ("My AC is broken.", "My name is Dana.", "Correction: my name is Taylor."),
                    start=1,
                ):
                    # Delegation may precede its transcript. Exercise the settle wait.
                    await socket.send(json.dumps(delegation(index)))
                    await socket.send(json.dumps(transcript(text, index)))
                    reply = await asyncio.wait_for(commands.get(), 3)
                    assert reply["type"] == "session.commentary.append"
                    assert reply["delegation_id"] == f"d{index}"
                    assert reply["content"] == "Thanks. What else can I help with?"
                    if recovery and index == 1:
                        if recovery == "disconnect":
                            await socket.close(code=1011, reason="simulated network loss")
                        else:
                            await socket.send(
                                json.dumps(
                                    {
                                        "type": "error",
                                        "event_id": "rejected_reply",
                                        "error": {
                                            "code": "invalid_delegation",
                                            "type": "invalid_request_error",
                                            "message": "Rejected test update",
                                            "client_event_id": reply["event_id"],
                                        },
                                    }
                                )
                            )
                        socket = await asyncio.wait_for(connections.get(), 3)
                        instruction = await asyncio.wait_for(commands.get(), 3)
                        assert instruction["type"] == "session.instructions.append"
                        assert instruction["content"] == REATTACH_INSTRUCTION
                        # Replayed delegations must not execute the tool again.
                        await socket.send(json.dumps(delegation(1)))

                assert len(prompts) == 3
                assert [s["caller_name"] for s in snapshots] == [None, "Dana", "Taylor"]
                assert all(s["issue_summary"] == "AC not cooling" for s in snapshots)
                assert len(requests) == 1  # reconnect never accepts again
                if remote_hangup:
                    await socket.send(
                        json.dumps(
                            {
                                "type": "session.closed",
                                "event_id": "closed",
                                "session": {
                                    "id": "live_integration",
                                    "model": "gpt-live-1",
                                    "expires_at": 0,
                                    "status": "closed",
                                },
                                "reason": "remote",
                                "usage": {"seconds": 5.0},
                            }
                        )
                    )
                    await wait_call(service, "live_integration")
            # Otherwise real lifespan shutdown must hang up and detach.
        assert service.active_calls() == 0
        assert client.is_closed()
        assert not any(c["type"] in ("session.start", "session.close") for c in all_commands)
        assert sum(path.endswith("/hangup") for path, _ in requests) == (0 if remote_hangup else 1)
        await asyncio.wait_for(socket.wait_closed(), 2)

    # The finished call produced exactly one end-of-call report.
    reports = (tmp_path / "call_reports.jsonl").read_text().splitlines()
    assert len(reports) == 1
    record = json.loads(reports[0])
    assert record["channel"] == "phone"
    assert record["tenant_id"] == "acme"
    assert record["business_name"] == "Acme HVAC"
    assert record["intake"]["caller_name"] == "Taylor"
    assert record["intake"]["issue_summary"] == "AC not cooling"

