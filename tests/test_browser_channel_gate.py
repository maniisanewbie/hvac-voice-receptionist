"""Browser-channel safeguards: token gate, concurrency ceiling, session cap."""

import asyncio
from collections.abc import AsyncIterator

import pytest
from fastapi import WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.agent.agent import create_agent
from app.agent.dependencies import AgentDependencies
from app.api.websocket.voice import get_agent_dependencies, get_voice_session_factory
from app.business.profile import BusinessProfile
from app.calls.bridge import VoiceAgentBridge
from app.core.config import Settings
from app.main import app
from app.voice.session import SessionEvent, VoiceEvent, VoiceSessionError

TOKEN = "test-gate-token"


class FakeVoiceSession:
    def __init__(self, events: list[VoiceEvent]) -> None:
        self.scripted = events
        self.closed = False

    async def start(self) -> None:
        pass

    async def send_audio(self, chunk: bytes) -> None:
        pass

    async def send_response(self, text: str, *, delegation_id: str) -> None:
        pass

    async def events(self) -> AsyncIterator[VoiceEvent]:
        for event in self.scripted:
            yield event
        await asyncio.Event().wait()

    async def close(self) -> None:
        self.closed = True


def _settings(**overrides) -> Settings:
    return Settings(realtime_voice_api_key="test", **overrides)


def _install(settings: Settings):
    deps = AgentDependencies(
        settings=settings,
        agent=create_agent(settings),
        business=BusinessProfile.from_settings(settings),
    )

    def override_deps(websocket: WebSocket) -> AgentDependencies:
        return deps

    fake = FakeVoiceSession(events=[])
    app.dependency_overrides[get_agent_dependencies] = override_deps
    app.dependency_overrides[get_voice_session_factory] = lambda: lambda s, t: fake
    app.state.settings = settings
    return fake


def _uninstall() -> None:
    app.dependency_overrides.clear()
    if hasattr(app.state, "settings"):
        delattr(app.state, "settings")


def test_login_routes_404_when_gate_disabled() -> None:
    with TestClient(app) as client:
        _install(_settings())
        try:
            assert client.get("/voice/login").status_code == 404
            assert client.post("/voice/login", data={"token": TOKEN}).status_code == 404
            # Gate disabled: the index stays open for local development.
            assert client.get("/").status_code == 200
        finally:
            _uninstall()


def test_index_redirects_and_login_flow_sets_cookie() -> None:
    with TestClient(app) as client:
        _install(_settings(browser_channel_token=TOKEN))
        try:
            client.follow_redirects = False
            response = client.get("/")
            assert response.status_code == 303
            assert response.headers["location"] == "/voice/login"
            assert "token" in client.get("/voice/login").text

            assert client.post("/voice/login", data={"token": "wrong"}).status_code == 403

            response = client.post("/voice/login", data={"token": TOKEN})
            assert response.status_code == 303
            assert response.cookies.get("voice_token") == TOKEN

            client.cookies.set("voice_token", TOKEN)
            assert client.get("/").status_code == 200
        finally:
            _uninstall()


def test_ws_rejected_without_token_and_accepted_with_cookie() -> None:
    with TestClient(app) as client:
        _install(_settings(browser_channel_token=TOKEN))
        try:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect("/ws/voice"):
                    pass
            client.cookies.set("voice_token", TOKEN)
            with client.websocket_connect("/ws/voice") as ws:
                assert ws.receive_json() == {
                    "type": "status",
                    "kind": "started",
                    "detail": None,
                }
        finally:
            _uninstall()


def test_ws_concurrency_ceiling_rejects_extra_session() -> None:
    with TestClient(app) as client:
        _install(_settings(browser_max_concurrent_sessions=1))
        try:
            with client.websocket_connect("/ws/voice") as first:
                # The started event lands after the session slot is taken.
                assert first.receive_json()["kind"] == "started"
                with pytest.raises(WebSocketDisconnect):
                    with client.websocket_connect("/ws/voice"):
                        pass
            # The slot is released on disconnect.
            with client.websocket_connect("/ws/voice") as third:
                assert third.receive_json()["kind"] == "started"
        finally:
            _uninstall()


async def test_bridge_session_cap_emits_ended_event() -> None:
    fake = FakeVoiceSession(events=[])
    bridge = VoiceAgentBridge(fake, deps=None, max_session_seconds=0.05)
    emitted: list[VoiceEvent] = []

    async def emit(event: VoiceEvent) -> None:
        emitted.append(event)

    await bridge.run(emit)
    assert SessionEvent(kind="ended", detail="session_cap") in emitted


def test_ws_rejection_never_starts_provider_session() -> None:
    with TestClient(app) as client:
        _install(_settings(browser_channel_token=TOKEN))
        factory_calls: list = []
        app.dependency_overrides[get_voice_session_factory] = (
            lambda: lambda s, t: factory_calls.append(1) or FakeVoiceSession(events=[])
        )
        try:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect("/ws/voice"):
                    pass
        finally:
            _uninstall()
    assert factory_calls == []


async def test_session_cap_cancelled_when_session_ends_first() -> None:
    fake = FakeVoiceSession(events=[SessionEvent(kind="ended", detail="remote")])
    bridge = VoiceAgentBridge(fake, deps=None, max_session_seconds=60.0)
    emitted: list[VoiceEvent] = []

    async def emit(event: VoiceEvent) -> None:
        emitted.append(event)

    await bridge.run(emit)
    await asyncio.sleep(0.05)  # give a stray cap task a chance to misfire
    assert emitted == [SessionEvent(kind="ended", detail="remote")]


def test_session_slot_released_when_provider_start_fails() -> None:
    class FailingVoiceSession(FakeVoiceSession):
        async def start(self) -> None:
            raise VoiceSessionError("provider rejected the session")

    with TestClient(app) as client:
        _install(_settings(browser_max_concurrent_sessions=1))
        app.dependency_overrides[get_voice_session_factory] = (
            lambda: lambda s, t: FailingVoiceSession(events=[])
        )
        try:
            with client.websocket_connect("/ws/voice") as ws:
                assert ws.receive_json()["type"] == "error"
            assert app.state.browser_active_sessions == 0
        finally:
            _uninstall()

