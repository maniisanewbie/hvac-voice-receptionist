"""Signed HTTP webhook -> real SDK adapter -> voice bridge -> tool-using agent.

Only the remote HTTP/WebSocket transports and reasoning model are substituted.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx2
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

from app.agent.agent import create_agent
from app.business.profile import BusinessProfile
from app.calls.phone import PhoneCallService
from app.core.config import Settings
from app.main import create_app
from app.telephony.openai_sip import OpenAISipProvider
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from tests.test_openai_live import _sideband_event
from tests.test_openai_sip import SECRET, sign
from tests.test_phone_calls import incoming_payload, wait_call


async def test_signed_phone_call_greets_runs_two_tool_turns_and_cleans_up() -> None:
    requests: list[tuple[str, dict]] = []

    def handle_http(request):
        requests.append((request.url.path, json.loads(request.content or b"{}")))
        return httpx2.Response(200)

    client = AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle_http)),
    )
    settings = Settings(
        groq_api_key="test",
        realtime_voice_api_key="test",
        openai_webhook_secret=SECRET,
        realtime_voice_idle_timeout_seconds=0,
    )
    tenant = Tenant(id="acme", business=BusinessProfile(name="Acme HVAC"))
    registry = InMemoryTenantRegistry([tenant], default_tenant_id="acme")
    provider = OpenAISipProvider(settings)
    provider._clients["test"] = client
    incoming: asyncio.Queue = asyncio.Queue()
    greetings = []
    responses = []
    greeted = asyncio.Event()
    answered = asyncio.Event()
    detached = False

    async def instructions_append(**kwargs):
        greetings.append(kwargs)
        greeted.set()

    async def commentary_append(**kwargs):
        responses.append(kwargs)
        answered.set()

    async def forbidden_session_close():
        raise AssertionError("The sideband must not close the primary SIP session")

    class Connection:
        session = SimpleNamespace(
            instructions=SimpleNamespace(append=instructions_append),
            commentary=SimpleNamespace(append=commentary_append),
            close=forbidden_session_close,
        )

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await incoming.get()

    @asynccontextmanager
    async def connect(*, session_id):
        nonlocal detached
        assert session_id == "live_integration"
        try:
            yield Connection()
        finally:
            detached = True

    client.live.sideband.connect = connect
    agent = create_agent(settings)
    prompts = []

    def model_fn(messages, info):
        if any(isinstance(part, ToolReturnPart) for part in messages[-1].parts):
            return ModelResponse(parts=[TextPart(content="Thanks. What else can I help with?")])
        user = next(
            part.content
            for message in reversed(messages)
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
        prompts.append(user)
        args = {"caller_name": "Dana"} if "Dana" in user else {"issue_summary": "AC not cooling"}
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="update_call_intake", args=args, tool_call_id=f"tool_{len(prompts)}"
                )
            ]
        )

    agent.model = FunctionModel(model_fn)
    service = PhoneCallService(settings=settings, tenants=registry, agent=agent, provider=provider)
    app = create_app()
    app.state.phone_calls = service
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            body = incoming_payload("live_integration")
            invalid = await http.post("/webhooks/openai", content=body, headers=sign(b"wrong"))
            assert invalid.status_code == 401
            assert not requests
            result = await http.post("/webhooks/openai", content=body, headers=sign(body))
            assert result.json() == {"status": "accepted"}
            duplicate = await http.post("/webhooks/openai", content=body, headers=sign(body))
            assert duplicate.json() == {"status": "duplicate"}
            await asyncio.wait_for(greeted.wait(), 2)
            assert "Acme HVAC" in greetings[0]["content"]
            assert "virtual assistant" in greetings[0]["content"]
            assert len(requests) == 1
            path, payload = requests[0]
            assert path == "/v1/live/sessions/live_integration/accept"
            assert payload["session"]["type"] == "live"
            assert payload["session"]["delegation"] == {"type": "client"}
            assert "format" not in payload["session"]["audio"]

            for index, text in enumerate(("My AC is broken.", "My name is Dana."), start=1):
                answered.clear()
                incoming.put_nowait(
                    _sideband_event(
                        {
                            "type": "session.input_transcript.delta",
                            "event_id": f"t{index}",
                            "delta": text,
                            "start_ms": index * 1000,
                            "end_ms": index * 1000 + 100,
                        }
                    )
                )
                incoming.put_nowait(
                    _sideband_event(
                        {
                            "type": "session.delegation.created",
                            "event_id": f"d{index}",
                            "offset_ms": index * 1000 + 100,
                            "delegation": {
                                "type": "delegation",
                                "target": "client",
                                "id": f"d{index}",
                            },
                        }
                    )
                )
                await asyncio.wait_for(answered.wait(), 2)
            assert len(prompts) == 2
            assert "Dana" in prompts[1]
            assert [r["delegation_id"] for r in responses] == ["d1", "d2"]

            # Server shutdown hangs up through REST, then detaches the sideband.
            await service.aclose()
            assert requests[-1][0] == "/v1/live/sessions/live_integration/hangup"
            await wait_call(service, "live_integration")
            assert detached
    finally:
        await service.aclose()
        await provider.aclose()
