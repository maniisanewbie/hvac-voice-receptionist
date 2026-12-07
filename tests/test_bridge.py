import asyncio
import time
from collections.abc import AsyncIterator

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.agent.agent import create_agent
from app.agent.dependencies import AgentDependencies
from app.business.profile import BusinessProfile
from app.calls.bridge import (
    AGENT_ERROR_FALLBACK,
    AGENT_TIMEOUT_FALLBACK,
    EMPTY_REQUEST_FALLBACK,
    HOLD_MESSAGE,
    VoiceAgentBridge,
)
from app.core.config import Settings
from app.voice.session import (
    DelegationRequestEvent,
    SessionEvent,
    TranscriptEvent,
    VoiceEvent,
)


class FakeVoiceSession:
    """Scripted voice session driven by an event queue; records responses."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[VoiceEvent | None] = asyncio.Queue()
        self.audio: list[bytes] = []
        self.responses: list[tuple[str, str]] = []

    async def start(self) -> None:
        pass

    async def send_audio(self, chunk: bytes) -> None:
        self.audio.append(chunk)

    async def send_response(self, text: str, *, delegation_id: str) -> None:
        self.responses.append((text, delegation_id))
        self.queue.put_nowait(SessionEvent(kind="ended"))

    async def events(self) -> AsyncIterator[VoiceEvent]:
        while (event := await self.queue.get()) is not None:
            yield event

    async def close(self) -> None:
        pass


def make_deps(model_fn) -> tuple[AgentDependencies, FunctionModel]:
    settings = Settings(realtime_voice_api_key="test")
    agent = create_agent(settings)
    deps = AgentDependencies(
        settings=settings, agent=agent, business=BusinessProfile.from_settings(settings)
    )
    return deps, FunctionModel(model_fn)


async def collect(
    bridge: VoiceAgentBridge, voice: FakeVoiceSession, events: list[VoiceEvent]
) -> list[VoiceEvent]:
    emitted: list[VoiceEvent] = []
    for event in events:
        voice.queue.put_nowait(event)

    async def emit(event: VoiceEvent) -> None:
        emitted.append(event)

    await bridge.run(emit)
    return emitted


async def test_delegation_runs_agent_with_transcript() -> None:
    captured: list[list] = []

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        captured.append(list(messages))
        return ModelResponse(parts=[TextPart(content="Paris is the capital.")])

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)

    events = [
        TranscriptEvent(role="user", text="What's the"),
        TranscriptEvent(role="user", text=" capital of France?"),
        TranscriptEvent(role="assistant", text="One moment."),
        DelegationRequestEvent(delegation_id="d1"),
    ]
    with deps.agent.override(model=model):
        emitted = await collect(bridge, voice, events)

    assert len(captured) == 1
    request = captured[0][-1]
    assert isinstance(request, ModelRequest)
    prompt = next(p for p in request.parts if isinstance(p, UserPromptPart)).content
    assert prompt.startswith("Caller: What's the capital of France?\nAssistant: One moment.\n")
    assert voice.responses == [("Paris is the capital.", "d1")]
    assert emitted[-1] == SessionEvent(kind="ended")


async def test_slow_agent_sends_hold_message_then_answer() -> None:
    async def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(0.2)
        return ModelResponse(parts=[TextPart(content="Done.")])

    deps, _ = make_deps(lambda messages, info: ModelResponse(parts=[]))
    voice = FakeVoiceSession()
    sent: list[tuple[str, str]] = []

    async def send_response(text: str, *, delegation_id: str) -> None:
        sent.append((text, delegation_id))
        if text != HOLD_MESSAGE:
            voice.queue.put_nowait(SessionEvent(kind="ended"))

    voice.send_response = send_response
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0, hold_after_seconds=0.05)
    events = [TranscriptEvent(role="user", text="Book me."), DelegationRequestEvent("d1")]
    with deps.agent.override(model=FunctionModel(function=model_fn)):
        await collect(bridge, voice, events)
    assert sent == [(HOLD_MESSAGE, "d1"), ("Done.", "d1")]


async def test_hold_message_always_precedes_a_failure_fallback() -> None:
    async def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(0.2)
        raise RuntimeError("provider down")

    deps, _ = make_deps(lambda messages, info: ModelResponse(parts=[]))
    voice = FakeVoiceSession()
    sent: list[tuple[str, str]] = []

    async def send_response(text: str, *, delegation_id: str) -> None:
        if text == HOLD_MESSAGE:
            await asyncio.sleep(0.3)  # still sending when the agent fails
        sent.append((text, delegation_id))
        if text != HOLD_MESSAGE:
            voice.queue.put_nowait(SessionEvent(kind="ended"))

    voice.send_response = send_response
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0, hold_after_seconds=0.05)
    events = [TranscriptEvent(role="user", text="Hi."), DelegationRequestEvent("d1")]
    with deps.agent.override(model=FunctionModel(function=model_fn)):
        await collect(bridge, voice, events)
    assert sent == [(HOLD_MESSAGE, "d1"), (AGENT_ERROR_FALLBACK, "d1")]


async def test_fast_agent_sends_no_hold_message() -> None:
    deps, model = make_deps(lambda messages, info: ModelResponse(parts=[TextPart(content="Hi.")]))
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0, hold_after_seconds=0.5)
    events = [TranscriptEvent(role="user", text="Hello?"), DelegationRequestEvent("d1")]
    with deps.agent.override(model=model):
        await collect(bridge, voice, events)
    await asyncio.sleep(0.6)
    assert voice.responses == [("Hi.", "d1")]


async def test_delegation_empty_transcript_fallback() -> None:
    calls: list = []

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        calls.append(messages)
        return ModelResponse(parts=[TextPart(content="unused")])

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0, max_settle_seconds=0.1)

    with deps.agent.override(model=model):
        await collect(bridge, voice, [DelegationRequestEvent(delegation_id="d2")])

    assert calls == []
    assert voice.responses == [(EMPTY_REQUEST_FALLBACK, "d2")]


async def test_delegation_waits_for_late_transcript() -> None:
    prompts: list[str] = []

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        request = messages[-1]
        prompts.append(next(p for p in request.parts if isinstance(p, UserPromptPart)).content)
        return ModelResponse(parts=[TextPart(content="Sure.")])

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0.05, max_settle_seconds=2)

    async def late_transcript() -> None:
        await asyncio.sleep(0.2)
        voice.queue.put_nowait(TranscriptEvent(role="user", text="Tell me a joke."))

    with deps.agent.override(model=model):
        feeder = asyncio.create_task(late_transcript())
        await collect(bridge, voice, [DelegationRequestEvent(delegation_id="d4")])
        await feeder

    assert [p.split("\n\n<call_state>")[0] for p in prompts] == ["Caller: Tell me a joke."]
    assert voice.responses == [("Sure.", "d4")]


async def test_delegation_agent_timeout_fallback(monkeypatch) -> None:
    monkeypatch.setattr("app.agent.agent.AGENT_TIMEOUT_SECONDS", 0.05)

    async def slow_model(messages: list, info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(1)
        return ModelResponse(parts=[TextPart(content="too late")])

    deps, _ = make_deps(lambda m, i: ModelResponse(parts=[]))
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)

    events = [
        TranscriptEvent(role="user", text="Hello?"),
        DelegationRequestEvent(delegation_id="d5"),
    ]
    with deps.agent.override(model=FunctionModel(slow_model)):
        await collect(bridge, voice, events)

    assert voice.responses == [(AGENT_TIMEOUT_FALLBACK, "d5")]


async def test_delegation_survives_send_failure() -> None:
    class BrokenSendVoice(FakeVoiceSession):
        async def send_response(self, text: str, *, delegation_id: str) -> None:
            self.queue.put_nowait(SessionEvent(kind="ended"))
            raise ConnectionError("socket closed")

    deps, model = make_deps(lambda m, i: ModelResponse(parts=[TextPart(content="hi")]))
    voice = BrokenSendVoice()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)

    events = [
        TranscriptEvent(role="user", text="Hello?"),
        DelegationRequestEvent(delegation_id="d6"),
    ]
    with deps.agent.override(model=model):
        emitted = await collect(bridge, voice, events)

    assert emitted[-1] == SessionEvent(kind="ended")


async def test_idle_session_ends_after_timeout() -> None:
    deps, _ = make_deps(lambda m, i: ModelResponse(parts=[]))
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, idle_timeout_seconds=0.2)

    emitted = await asyncio.wait_for(
        collect(bridge, voice, [TranscriptEvent(role="user", text="Hi")]), timeout=2
    )

    assert emitted[-1] == SessionEvent(kind="ended", detail="idle_timeout")


async def test_activity_keeps_session_alive() -> None:
    deps, _ = make_deps(lambda m, i: ModelResponse(parts=[]))
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, idle_timeout_seconds=0.4)
    started = asyncio.get_running_loop().time()

    async def chatter() -> None:
        for _ in range(4):
            await asyncio.sleep(0.2)
            voice.queue.put_nowait(TranscriptEvent(role="user", text=" more"))

    feeder = asyncio.create_task(chatter())
    emitted = await asyncio.wait_for(collect(bridge, voice, []), timeout=3)
    await feeder

    assert emitted[-1] == SessionEvent(kind="ended", detail="idle_timeout")
    assert asyncio.get_running_loop().time() - started >= 1.0


async def test_delegation_agent_error_fallback() -> None:
    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        raise RuntimeError("model exploded")

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)

    events = [
        TranscriptEvent(role="user", text="Hello?"),
        DelegationRequestEvent(delegation_id="d3"),
    ]
    with deps.agent.override(model=model):
        await collect(bridge, voice, events)

    assert voice.responses == [(AGENT_ERROR_FALLBACK, "d3")]


async def test_duplicate_delegation_does_not_run_agent_twice() -> None:
    calls = 0

    async def model_fn(messages, info):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return ModelResponse(parts=[TextPart(content="How can I help?")])

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)
    with deps.agent.override(model=model):
        await collect(
            bridge,
            voice,
            [
                TranscriptEvent(role="user", text="My AC is broken."),
                DelegationRequestEvent(delegation_id="same"),
                DelegationRequestEvent(delegation_id="same"),
            ],
        )
    assert calls == 1
    assert voice.responses == [("How can I help?", "same")]


async def test_overlapping_turns_keep_history_and_new_caller_details() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    prompts = []

    async def model_fn(messages, info):
        prompts.append(messages[-1].parts[0].content)
        if len(prompts) == 1:
            started.set()
            await release.wait()
        return ModelResponse(parts=[TextPart(content=f"Reply {len(prompts)}")])

    class TwoTurnVoice(FakeVoiceSession):
        async def send_response(self, text, *, delegation_id):
            self.responses.append((text, delegation_id))
            if len(self.responses) == 2:
                self.queue.put_nowait(SessionEvent(kind="ended"))

    deps, model = make_deps(model_fn)
    voice = TwoTurnVoice()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)

    async def followup():
        await started.wait()
        voice.queue.put_nowait(TranscriptEvent(role="user", text="My name is Dana."))
        voice.queue.put_nowait(DelegationRequestEvent(delegation_id="second"))
        release.set()

    with deps.agent.override(model=model):
        feeder = asyncio.create_task(followup())
        await asyncio.wait_for(
            collect(
                bridge,
                voice,
                [
                    TranscriptEvent(role="user", text="My AC is broken."),
                    DelegationRequestEvent(delegation_id="first"),
                ],
            ),
            timeout=2,
        )
        await feeder
    assert [p.split("\n\n<call_state>")[0] for p in prompts] == [
        "Caller: My AC is broken.",
        "Caller: My name is Dana.",
    ]
    assert voice.responses == [("Reply 1", "first"), ("Reply 2", "second")]


async def test_failed_response_delivery_stops_bridge_for_phone_fallback() -> None:
    import pytest

    from app.voice.session import VoiceSessionError

    class FailedDelivery(FakeVoiceSession):
        async def send_response(self, text, *, delegation_id):
            raise ConnectionError("private provider response")

    deps, model = make_deps(lambda m, i: ModelResponse(parts=[TextPart(content="Hello")]))
    voice = FailedDelivery()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)
    with deps.agent.override(model=model), pytest.raises(VoiceSessionError, match="deliver"):
        await asyncio.wait_for(
            collect(
                bridge,
                voice,
                [
                    TranscriptEvent(role="user", text="Hello"),
                    DelegationRequestEvent(delegation_id="failed"),
                ],
            ),
            timeout=2,
        )


async def test_stalled_response_delivery_is_bounded(monkeypatch) -> None:
    import pytest

    from app.voice.session import VoiceSessionError

    monkeypatch.setattr("app.calls.bridge.SEND_TIMEOUT_SECONDS", 0.03)

    class StalledDelivery(FakeVoiceSession):
        async def send_response(self, text, *, delegation_id):
            await asyncio.Event().wait()

    deps, model = make_deps(lambda m, i: ModelResponse(parts=[TextPart(content="Hello")]))
    voice = StalledDelivery()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)
    with deps.agent.override(model=model), pytest.raises(VoiceSessionError, match="deliver"):
        await asyncio.wait_for(
            collect(
                bridge,
                voice,
                [
                    TranscriptEvent(role="user", text="Hello"),
                    DelegationRequestEvent(delegation_id="stalled"),
                ],
            ),
            timeout=2,
        )


async def test_agent_exception_does_not_log_caller_data(caplog) -> None:
    def model_fn(messages, info):
        raise RuntimeError("PRIVATE_CALLER_DETAILS")

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    with deps.agent.override(model=model):
        await collect(
            VoiceAgentBridge(voice, deps, settle_seconds=0),
            voice,
            [
                TranscriptEvent(role="user", text="Hello"),
                DelegationRequestEvent(delegation_id="error"),
            ],
        )
    assert "PRIVATE_CALLER_DETAILS" not in caplog.text
    assert voice.responses == [(AGENT_ERROR_FALLBACK, "error")]


async def test_server_phase_metrics_with_fake_voice_and_model() -> None:
    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="Test reply")])

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0)
    with deps.agent.override(model=model):
        await bridge._handle_delegation("empty")
        bridge._record_transcript(TranscriptEvent(role="user", text="Test request"))
        await bridge._handle_delegation("test-turn")
    samples = deps.conversation.timings.samples
    assert {s["phase"] for s in samples} >= {
        "transcript_settle",
        "backend_reasoning_and_tools",
        "commentary_command",
        "backend_to_commentary_command",
    }
    assert all(s["elapsed_ms"] >= 0 and s["outcome"] == "ok" for s in samples)
    assert all("Test request" not in str(s) for s in samples)


async def test_failed_command_is_not_successful_turn_metric() -> None:
    class FailingVoice(FakeVoiceSession):
        async def send_response(self, text: str, *, delegation_id: str) -> None:
            raise ConnectionError("fake disconnect")

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="Test reply")])

    deps, model = make_deps(model_fn)
    bridge = VoiceAgentBridge(FailingVoice(), deps, settle_seconds=0)
    bridge._record_transcript(TranscriptEvent(role="user", text="Test request"))
    with deps.agent.override(model=model):
        await bridge._handle_delegation("failure")
    samples = deps.conversation.timings.samples
    assert next(s for s in samples if s["phase"] == "commentary_command")["outcome"] == "error"
    assert samples[-1]["phase"] == "backend_to_commentary_command"
    assert samples[-1]["outcome"] == "error"


async def test_failed_response_replayed_without_rerunning_backend():
    from collections import deque

    class FailsOnce(FakeVoiceSession):
        async def send_response(self, text: str, *, delegation_id: str) -> None:
            raise ConnectionError("fake lost command response")

    calls = []

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        calls.append(1)
        return ModelResponse(parts=[TextPart(content="Saved answer")])

    deps, model = make_deps(model_fn)
    pending = {"d-failed": "Caller: Test request"}
    seen = deque(maxlen=256)
    first = VoiceAgentBridge(
        FailsOnce(), deps, in_flight_delegations=pending, seen_delegations=seen
    )
    with deps.agent.override(model=model):
        await first._handle_delegation("d-failed")
        assert "d-failed" in pending and "d-failed" not in seen
        second_voice = FakeVoiceSession()
        second = VoiceAgentBridge(
            second_voice, deps, in_flight_delegations=pending, seen_delegations=seen
        )
        await second._handle_delegation("d-failed")
    assert len(calls) == 1
    assert second_voice.responses == [("Saved answer", "d-failed")]
    assert "d-failed" not in pending and "d-failed" in seen
    assert not deps.conversation.delegation_replies


async def test_covered_delegation_offset_skips_settle_wait() -> None:
    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="Answer.")])

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    # A long settle window would stall the turn for seconds if the coverage
    # check did not short-circuit it.
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=5, max_settle_seconds=5)
    started = time.monotonic()
    with deps.agent.override(model=model):
        await collect(
            bridge,
            voice,
            [
                TranscriptEvent(
                    role="user", text="My furnace is out", start_ms=0, end_ms=1200
                ),
                DelegationRequestEvent(delegation_id="d1", offset_ms=1200),
            ],
        )
    assert time.monotonic() - started < 1
    assert voice.responses == [("Answer.", "d1")]


async def test_short_coverage_falls_back_to_settle_wait() -> None:
    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="Answer.")])

    deps, model = make_deps(model_fn)
    voice = FakeVoiceSession()
    bridge = VoiceAgentBridge(voice, deps, settle_seconds=0.2, max_settle_seconds=2)
    started = time.monotonic()
    with deps.agent.override(model=model):
        await collect(
            bridge,
            voice,
            [
                TranscriptEvent(role="user", text="My furnace", start_ms=0, end_ms=500),
                DelegationRequestEvent(delegation_id="d1", offset_ms=1200),
            ],
        )
    assert time.monotonic() - started >= 0.2
    assert voice.responses == [("Answer.", "d1")]
