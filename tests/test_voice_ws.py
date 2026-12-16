import asyncio
from collections.abc import AsyncIterator

from fastapi import WebSocket
from fastapi.testclient import TestClient
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.agent.agent import create_agent
from app.agent.dependencies import AgentDependencies
from app.api.websocket.voice import get_agent_dependencies, get_voice_session_factory
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.main import app
from app.voice.session import (
    AudioOutputEvent,
    DelegationRequestEvent,
    TranscriptEvent,
    VoiceEvent,
    VoiceSessionError,
)


class FakeVoiceSession:
    def __init__(self, events: list[VoiceEvent]) -> None:
        self.scripted = events
        self.audio: list[bytes] = []
        self.responses: list[tuple[str, str]] = []
        self.closed = False

    async def start(self) -> None:
        pass

    async def send_audio(self, chunk: bytes) -> None:
        self.audio.append(chunk)

    async def send_response(self, text: str, *, delegation_id: str) -> None:
        self.responses.append((text, delegation_id))

    async def events(self) -> AsyncIterator[VoiceEvent]:
        for event in self.scripted:
            yield event
        await asyncio.Event().wait()

    async def close(self) -> None:
        self.closed = True


def test_missing_agent_returns_error() -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/ws/voice") as ws:
            message = ws.receive_json()
    assert message == {
        "type": "error",
        "message": "Reasoning agent is not configured (missing REALTIME_VOICE_API_KEY).",
    }


class FailingVoiceSession(FakeVoiceSession):
    async def start(self) -> None:
        raise VoiceSessionError("The realtime voice provider rejected the API key (HTTP 401).")


def test_voice_start_failure_reports_safe_error() -> None:
    fake = FailingVoiceSession(events=[])
    settings = Settings(realtime_voice_api_key="test")
    deps = AgentDependencies(
        settings=settings,
        agent=create_agent(settings),
        business=BusinessProfile.from_settings(settings),
    )

    def override_deps(websocket: WebSocket) -> AgentDependencies:
        return deps

    app.dependency_overrides[get_agent_dependencies] = override_deps
    app.dependency_overrides[get_voice_session_factory] = lambda: lambda s, t: fake
    try:
        with TestClient(app) as client:
            app.state.settings = settings
            with client.websocket_connect("/ws/voice") as ws:
                message = ws.receive_json()
    finally:
        app.dependency_overrides.clear()

    assert message == {
        "type": "error",
        "message": "The realtime voice provider rejected the API key (HTTP 401).",
    }
    assert fake.closed


def test_voice_ws_sends_intake_after_agent_turn() -> None:
    fake = FakeVoiceSession(
        events=[
            TranscriptEvent(role="user", text="My AC is broken, I'm Dana."),
            DelegationRequestEvent(delegation_id="d1"),
        ]
    )
    settings = Settings(realtime_voice_api_key="test")
    agent = create_agent(settings)
    deps = AgentDependencies(
        settings=settings, agent=agent, business=BusinessProfile.from_settings(settings)
    )

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        if any(
            isinstance(part, ToolReturnPart)
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        ):
            return ModelResponse(parts=[TextPart(content="Thanks Dana.")])
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="update_call_intake",
                    args={"caller_name": "Dana", "system_type": "central AC"},
                    tool_call_id="c1",
                )
            ]
        )

    def override_deps(websocket: WebSocket) -> AgentDependencies:
        return deps

    app.dependency_overrides[get_agent_dependencies] = override_deps
    app.dependency_overrides[get_voice_session_factory] = lambda: lambda s, t: fake
    try:
        with TestClient(app) as client:
            app.state.settings = settings
            with agent.override(model=FunctionModel(model_fn)):
                with client.websocket_connect("/ws/voice") as ws:
                    messages = [ws.receive_json() for _ in range(4)]
                    ws.close()
    finally:
        app.dependency_overrides.clear()

    intake = next(m for m in messages if m["type"] == "intake")["intake"]
    assert intake["caller_name"] == "Dana"
    assert intake["system_type"] == "central AC"
    assert fake.responses == [("Thanks Dana.", "d1")]


def test_voice_ws_happy_path() -> None:
    fake = FakeVoiceSession(
        events=[
            TranscriptEvent(role="user", text="Hello"),
            AudioOutputEvent(data=b"\x05\x06" * 4),
        ]
    )

    settings = Settings(realtime_voice_api_key="test")
    agent = create_agent(settings)
    deps = AgentDependencies(
        settings=settings, agent=agent, business=BusinessProfile.from_settings(settings)
    )

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="ok")])

    def override_deps(websocket: WebSocket) -> AgentDependencies:
        return deps

    def override_factory():
        return lambda s, t: fake

    app.dependency_overrides[get_agent_dependencies] = override_deps
    app.dependency_overrides[get_voice_session_factory] = override_factory
    try:
        with TestClient(app) as client:
            app.state.settings = settings
            with agent.override(model=FunctionModel(model_fn)):
                with client.websocket_connect("/ws/voice") as ws:
                    ws.send_bytes(b"\x00" * 481)
                    ws.send_bytes(b"\x00")
                    started = ws.receive_json()
                    transcript = ws.receive_json()
                    audio = ws.receive_bytes()
                    ws.close()
    finally:
        app.dependency_overrides.clear()

    assert started == {"type": "status", "kind": "started", "detail": None}
    # Odd-length frames are re-aligned to whole PCM16 samples before forwarding.
    assert fake.audio == [b"\x00" * 480, b"\x00" * 2]
    assert fake.closed
    assert audio == b"\x05\x06" * 4
    assert transcript == {"type": "transcript", "role": "user", "text": "Hello"}


def test_unknown_tenant_rejected() -> None:
    import pytest
    from starlette.websockets import WebSocketDisconnect

    with TestClient(app) as client, pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect("/ws/voice?tenant=nope"):
            pass
    assert excinfo.value.code == 1008


def test_default_tenant_query_param_works() -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/ws/voice?tenant=default") as ws:
            message = ws.receive_json()
    assert message["type"] == "error"



def test_browser_session_reports_its_billed_seconds(monkeypatch) -> None:
    """A browser session's provider usage reaches the saved report.

    Without it the shop's month-to-date money page could not see browser
    minutes, and one report with an unknown duration made a trial's saved-usage
    read fail, which dropped the trial's total cap to a per-call cap.
    """
    from app.api.websocket import voice as voice_module
    from app.voice.session import UsageEvent

    captured: dict[str, float | None] = {}

    async def fake_report_call(deps, *, end_reason=None, billed_seconds=None):
        captured["end_reason"] = end_reason
        captured["billed_seconds"] = billed_seconds

    monkeypatch.setattr(voice_module, "report_call", fake_report_call)

    fake = FakeVoiceSession(events=[UsageEvent(seconds=42.5)])
    settings = Settings(realtime_voice_api_key="test")
    agent = create_agent(settings)
    deps = AgentDependencies(
        settings=settings, agent=agent, business=BusinessProfile.from_settings(settings)
    )

    def override_deps(websocket: WebSocket) -> AgentDependencies:
        return deps

    def override_factory():
        return lambda s, t: fake

    app.dependency_overrides[get_agent_dependencies] = override_deps
    app.dependency_overrides[get_voice_session_factory] = override_factory
    try:
        with TestClient(app) as client:
            app.state.settings = settings
            with client.websocket_connect("/ws/voice") as ws:
                ws.receive_json()  # status: started
                usage = ws.receive_json()
                ws.close()
    finally:
        app.dependency_overrides.clear()

    assert usage == {"type": "usage", "seconds": 42.5}
    assert captured["billed_seconds"] == 42.5
