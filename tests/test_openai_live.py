import base64

import pytest
from openai.types.live import (
    DelegationCreatedEvent,
    ErrorEvent,
    InfoEvent,
    InputTranscriptDeltaEvent,
    OutputAudioDeltaEvent,
    OutputAudioFixturePlayedEvent,
    OutputAudioFixturePlayingEvent,
    OutputTranscriptDeltaEvent,
    SessionClosedEvent,
    SessionStartedEvent,
    SessionUsageUpdatedEvent,
)
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.tenants.models import Tenant
from app.voice.audio import SAMPLE_RATE
from app.voice.openai_live import (
    DELEGATION_ACK_DELAY_MS,
    OpenAILiveSidebandSession,
    OpenAILiveVoiceSession,
    TranscriptFragmenter,
    _connect_error,
    build_greeting,
    build_greeting_played_notice,
    build_live_instructions,
    build_session_config,
    build_sip_accept_session,
    map_server_event,
    resolve_greeting_fixture,
    truncate_for_speech,
)
from app.voice.session import (
    AudioOutputEvent,
    DelegationRequestEvent,
    SessionEvent,
    TranscriptEvent,
    UsageEvent,
    VoiceSessionError,
)


def make_settings() -> Settings:
    return Settings(realtime_voice_api_key="test")


def make_tenant(settings: Settings | None = None, **overrides) -> Tenant:
    settings = settings or make_settings()
    return Tenant(id="default", business=BusinessProfile.from_settings(settings), **overrides)


def test_build_session_config() -> None:
    settings = make_settings()
    tenant = make_tenant(settings)
    config = build_session_config(settings, tenant)

    assert config["model"] == settings.realtime_voice_model
    assert config["instructions"] == build_live_instructions(tenant.business)
    assert config["audio"]["format"] == {"type": "audio/pcm", "rate": SAMPLE_RATE}
    assert config["audio"]["format"]["rate"] == 24000
    assert config["audio"]["output"]["voice"] == settings.realtime_voice_voice
    assert config["delegation"] == {
        "type": "client",
        "acknowledgement_delay_ms": DELEGATION_ACK_DELAY_MS,
    }


def test_delegation_ack_delay_within_api_bounds() -> None:
    # The Live API accepts 0-800 ms for acknowledgement_delay_ms.
    assert 0 < DELEGATION_ACK_DELAY_MS <= 800


def session_resource() -> dict:
    return {"id": "s1", "expires_at": 0, "model": "gpt-live-1", "status": "active"}


def test_map_session_started() -> None:
    event = SessionStartedEvent(type="session.started", event_id="e1", session=session_resource())
    assert map_server_event(event, TranscriptFragmenter()) == [SessionEvent(kind="started")]


def test_map_input_transcript_delta() -> None:
    event = InputTranscriptDeltaEvent(
        type="session.input_transcript.delta",
        event_id="e1",
        delta="Hello",
        start_ms=0,
        end_ms=1,
    )
    assert map_server_event(event, TranscriptFragmenter()) == [
        TranscriptEvent(role="user", text="Hello", start_ms=0, end_ms=1)
    ]


def test_map_output_transcript_delta() -> None:
    event = OutputTranscriptDeltaEvent(
        type="session.output_transcript.delta",
        event_id="e1",
        delta="Hi there",
        start_ms=0,
        end_ms=1,
    )
    assert map_server_event(event, TranscriptFragmenter()) == [
        TranscriptEvent(role="assistant", text="Hi there", start_ms=0, end_ms=1)
    ]


def test_transcript_spacing_fix() -> None:
    fragmenter = TranscriptFragmenter()
    first = InputTranscriptDeltaEvent(
        type="session.input_transcript.delta",
        event_id="e1",
        delta="Done.",
        start_ms=0,
        end_ms=1,
    )
    second = InputTranscriptDeltaEvent(
        type="session.input_transcript.delta",
        event_id="e2",
        delta="Thanks",
        start_ms=1,
        end_ms=2,
    )
    map_server_event(first, fragmenter)
    (result,) = map_server_event(second, fragmenter)
    assert result == TranscriptEvent(role="user", text=" Thanks", start_ms=1, end_ms=2)


def test_map_output_audio_delta() -> None:
    payload = base64.b64encode(b"\x01\x02\x03").decode()
    event = OutputAudioDeltaEvent(type="session.output_audio.delta", event_id="e1", delta=payload)
    assert map_server_event(event, TranscriptFragmenter()) == [
        AudioOutputEvent(data=b"\x01\x02\x03")
    ]


def test_map_client_delegation() -> None:
    event = DelegationCreatedEvent(
        type="session.delegation.created",
        event_id="e1",
        offset_ms=0,
        delegation={"id": "d1", "target": "client", "type": "delegation"},
    )
    assert map_server_event(event, TranscriptFragmenter()) == [
        DelegationRequestEvent(delegation_id="d1", offset_ms=0)
    ]


def test_map_responses_delegation_ignored() -> None:
    event = DelegationCreatedEvent(
        type="session.delegation.created",
        event_id="e1",
        offset_ms=0,
        delegation={"id": "d2", "target": "responses", "type": "delegation"},
    )
    assert map_server_event(event, TranscriptFragmenter()) == []


def test_map_error() -> None:
    event = ErrorEvent(
        type="error",
        event_id="e1",
        error={"code": "bad_request", "message": "oops", "type": "invalid_request_error"},
    )
    assert map_server_event(event, TranscriptFragmenter()) == [
        SessionEvent(kind="error", detail="bad_request: oops")
    ]


def test_map_session_closed() -> None:
    event = SessionClosedEvent(
        type="session.closed",
        event_id="e1",
        session=session_resource(),
        reason="close_requested",
        usage={"seconds": 1.0},
    )
    assert map_server_event(event, TranscriptFragmenter()) == [
        UsageEvent(seconds=1.0),
        SessionEvent(kind="ended", detail="close_requested"),
    ]


def test_map_usage_updated() -> None:
    event = SessionUsageUpdatedEvent(
        type="session.usage.updated", event_id="e1", usage={"seconds": 12.5}
    )
    assert map_server_event(event, TranscriptFragmenter()) == [UsageEvent(seconds=12.5)]


def test_live_persona_and_greeting_use_business_profile() -> None:
    settings = Settings(business_name="Polar Bear Heating", business_assistant_name="Sam")
    business = BusinessProfile.from_settings(settings)

    instructions = build_live_instructions(business)
    greeting = build_greeting(business)

    assert "You are Sam, the friendly phone receptionist for Polar Bear Heating" in instructions
    assert "Delegation policy:" in instructions
    assert "Polar Bear Heating" in greeting and "Sam" in greeting


def test_the_opening_is_one_question_and_then_stop() -> None:
    """The caller should be talking within a second of the greeting ending."""
    business = BusinessProfile(name="Polar Bear Heating", assistant_name="Sam")
    greeting = build_greeting(business)

    # One question, so the turn goes straight back to the caller.
    assert greeting.count("?") == 1
    assert "the virtual assistant" in greeting  # never claim to be a person
    assert "then stop and listen" in greeting
    assert "Add nothing else" in greeting
    # The old scripted close is gone: it added words before the caller spoke.
    assert "How can I help you today" not in greeting


def test_the_opening_rule_reaches_the_model_instructions() -> None:
    business = BusinessProfile(name="Polar Bear Heating", assistant_name="Sam")
    instructions = build_live_instructions(business)

    assert "Opening turns:" in instructions
    assert "ask at most one question" in instructions
    assert "Never stack two questions in one turn" in instructions


def test_truncate_for_speech_cuts_at_sentence_end() -> None:
    text = "First sentence. Second sentence. " + "x" * 50
    assert truncate_for_speech(text, limit=40) == "First sentence. Second sentence."
    assert truncate_for_speech("short", limit=40) == "short"
    assert truncate_for_speech("word " * 20, limit=22) == "word word word word"


def test_connect_error_messages_are_actionable() -> None:
    response = Response(status_code=401, reason_phrase="Unauthorized", headers=Headers())
    error = _connect_error(InvalidStatus(response))
    assert isinstance(error, VoiceSessionError)
    assert "REALTIME_VOICE_API_KEY" in str(error)
    assert "Timed out" in str(_connect_error(TimeoutError()))
    assert "Could not reach" in str(_connect_error(OSError("dns")))


def test_session_requires_api_key() -> None:
    with pytest.raises(RuntimeError, match="REALTIME_VOICE_API_KEY"):
        OpenAILiveVoiceSession(Settings(), make_tenant())


def test_map_unmapped_event_ignored() -> None:
    event = InfoEvent(type="info", event_id="e1", code="x", message="y")
    assert map_server_event(event, TranscriptFragmenter()) == []


async def test_sideband_drops_reflected_audio_and_control_events() -> None:
    """Reflected sideband events must surface nothing, on any SDK version.

    Older SDKs misparsed these unknown-to-the-union types as
    `SessionStartedEvent`; current releases parse them as their real types.
    Either way the sideband carries no audio or call control of its own, so
    its event stream must stay empty for them.
    """
    for payload in (
        {"type": "session.output_audio.delta", "delta": "AAAA", "start_ms": 0, "end_ms": 10},
        {"type": "session.input_audio.append"},
        {"type": "transport.dtmf.received", "digit": "1"},
    ):
        conn = FakeSidebandConnection(events=[_sideband_event(payload)])
        session = OpenAILiveSidebandSession(FakeClient(conn), "live_1")
        await session.start()
        mapped = [event async for event in session.events()]
        assert mapped == [], f"{payload['type']} leaked: {mapped}"


def test_build_session_config_voice_override() -> None:
    settings = make_settings()
    config = build_session_config(settings, make_tenant(settings, voice="cedar"))
    assert config["audio"]["output"]["voice"] == "cedar"


@pytest.mark.parametrize("build", [build_session_config, build_sip_accept_session])
def test_greeting_is_available_at_session_creation(build) -> None:
    settings = make_settings()
    tenant = make_tenant(settings)
    config = build(settings, tenant)
    assert config["input"] == [
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": build_greeting(tenant.business)}],
        }
    ]


def test_build_sip_accept_session() -> None:
    settings = make_settings()
    session = build_sip_accept_session(settings, make_tenant(settings, voice="cedar"))

    assert session["type"] == "live"
    assert session["model"] == settings.realtime_voice_model
    assert session["instructions"] == build_live_instructions(
        BusinessProfile.from_settings(settings)
    )
    assert session["audio"]["output"]["voice"] == "cedar"
    assert "format" not in session["audio"]
    assert session["delegation"] == {
        "type": "client",
        "acknowledgement_delay_ms": DELEGATION_ACK_DELAY_MS,
    }


def test_sip_accept_store_defaults_off_and_honours_override() -> None:
    settings = make_settings()
    assert build_sip_accept_session(settings, make_tenant(settings))["store"] is False
    stored = Settings(realtime_voice_api_key="test", realtime_store_sessions=True)
    assert build_sip_accept_session(stored, make_tenant(stored))["store"] is True


def test_map_fixture_events() -> None:
    fragmenter = TranscriptFragmenter()
    assert map_server_event(
        OutputAudioFixturePlayingEvent(type="session.output_audio.fixture.playing", event_id="e1"),
        fragmenter,
    ) == [SessionEvent(kind="fixture_playing")]
    assert map_server_event(
        OutputAudioFixturePlayedEvent(type="session.output_audio.fixture.played", event_id="e1"),
        fragmenter,
    ) == [SessionEvent(kind="fixture_played")]


def test_build_sip_accept_session_with_fixture(tmp_path) -> None:
    clip = tmp_path / "greeting.pcm"
    clip.write_bytes(b"\x01\x02" * 480)
    settings = make_settings()
    tenant = make_tenant(settings, greeting_fixture_file=str(clip))
    session = build_sip_accept_session(settings, tenant)

    text = session["input"][0]["content"][0]["text"]
    assert text == build_greeting_played_notice(tenant.business)
    assert "already played" in text


def test_build_sip_accept_session_fixture_missing_keeps_model_greeting() -> None:
    settings = make_settings()
    tenant = make_tenant(settings, greeting_fixture_file="/nonexistent/greeting.pcm")
    session = build_sip_accept_session(settings, tenant)

    text = session["input"][0]["content"][0]["text"]
    assert text == build_greeting(tenant.business)


def test_resolve_greeting_fixture_validation(tmp_path) -> None:
    settings = make_settings()
    assert resolve_greeting_fixture(settings, make_tenant(settings)) is None

    odd = tmp_path / "odd.pcm"
    odd.write_bytes(b"\x01\x02\x03")
    assert (
        resolve_greeting_fixture(settings, make_tenant(settings, greeting_fixture_file=str(odd)))
        is None
    )

    oversize = tmp_path / "big.pcm"
    oversize.write_bytes(b"\x00\x00" * 720001)
    assert (
        resolve_greeting_fixture(
            settings, make_tenant(settings, greeting_fixture_file=str(oversize))
        )
        is None
    )

    ok = tmp_path / "ok.pcm"
    ok.write_bytes(b"\x01\x02" * 480)
    encoded = resolve_greeting_fixture(
        settings, make_tenant(settings, greeting_fixture_file=str(ok))
    )
    assert encoded is not None
    assert base64.b64decode(encoded) == ok.read_bytes()


def test_greeting_discloses_virtual_assistant() -> None:
    business = BusinessProfile(name="Polar Bear Heating", assistant_name="Sam")
    greeting = build_greeting(business)
    assert "Polar Bear Heating" in greeting
    assert "Sam" in greeting
    assert "virtual assistant" in greeting


class _FakeInstructions:
    def __init__(self) -> None:
        self.appended: list[dict] = []

    async def append(
        self, content: str, delegation_id: str | None = None, event_id: str | None = None
    ) -> None:
        self.appended.append(
            {"content": content, "delegation_id": delegation_id, "event_id": event_id}
        )


class _FakeSession:
    def __init__(self) -> None:
        self.instructions = _FakeInstructions()
        self.commentary = _FakeInstructions()
        self.close_sent = False

    async def close(self) -> None:
        self.close_sent = True


class FakeSidebandConnection:
    """Stands in for `AsyncSidebandConnection` with scripted server events."""

    def __init__(self, events: list) -> None:
        self.session = _FakeSession()
        self._events = events

    def __aiter__(self) -> "FakeSidebandConnection":
        self._iter = iter(self._events)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration from None


class FakeSidebandManager:
    """Async context manager returned by client.live.sideband.connect()."""

    def __init__(self, conn: FakeSidebandConnection) -> None:
        self.conn = conn
        self.session_ids: list[str] = []

    async def __aenter__(self) -> FakeSidebandConnection:
        return self.conn

    async def __aexit__(self, *exc) -> None:
        return None


class FakeSideband:
    def __init__(self, conn: FakeSidebandConnection) -> None:
        self._manager = FakeSidebandManager(conn)
        self.session_ids: list[str] = []

    def connect(self, *, session_id: str, **kwargs) -> FakeSidebandManager:
        self.session_ids.append(session_id)
        return self._manager


class FakeLive:
    def __init__(self, conn: FakeSidebandConnection) -> None:
        self.sideband = FakeSideband(conn)


class FakeClient:
    def __init__(self, conn: FakeSidebandConnection) -> None:
        self.live = FakeLive(conn)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _sideband_event(payload: dict) -> object:
    import json
    from unittest.mock import MagicMock

    from openai.resources.live.sideband import AsyncSidebandConnection

    return AsyncSidebandConnection(MagicMock()).parse_event(json.dumps(payload))


async def test_sideband_attach_does_not_repeat_startup_greeting() -> None:
    conn = FakeSidebandConnection(events=[])
    client = FakeClient(conn)
    session = OpenAILiveSidebandSession(client, "live_123")

    await session.start()

    assert client.live.sideband.session_ids == ["live_123"]
    assert not conn.session.instructions.appended


async def test_sideband_send_greeting_appends_commentary_without_delegation() -> None:
    conn = FakeSidebandConnection(events=[])
    session = OpenAILiveSidebandSession(FakeClient(conn), "live_2")
    await session.start()

    await session.send_greeting("Greet the caller now.", event_id="greeting_live_2")

    (entry,) = conn.session.commentary.appended
    assert entry == {
        "content": "Greet the caller now.",
        "delegation_id": None,
        "event_id": "greeting_live_2",
    }


async def test_sideband_send_response_truncates_and_keeps_delegation() -> None:
    conn = FakeSidebandConnection(events=[])
    session = OpenAILiveSidebandSession(FakeClient(conn), "live_1")
    await session.start()

    long_text = ("One sentence. " * 200).strip()
    await session.send_response(long_text, delegation_id="d9")

    (entry,) = conn.session.commentary.appended
    assert entry["delegation_id"] == "d9"
    assert len(entry["content"]) < len(long_text)
    assert entry["content"].endswith(".")


async def test_sideband_events_maps_and_drops_misparsed() -> None:
    events = [
        _sideband_event(
            {
                "type": "session.input_transcript.delta",
                "event_id": "e1",
                "delta": "My AC broke",
                "start_ms": 0,
                "end_ms": 1,
            }
        ),
        _sideband_event(
            {
                "type": "session.delegation.created",
                "event_id": "e2",
                "offset_ms": 0,
                "delegation": {"id": "d1", "target": "client", "type": "delegation"},
            }
        ),
        _sideband_event(
            {"type": "session.output_audio.delta", "delta": "AAAA", "start_ms": 0, "end_ms": 1}
        ),
    ]
    conn = FakeSidebandConnection(events=events)
    session = OpenAILiveSidebandSession(FakeClient(conn), "live_1")
    await session.start()

    mapped = [event async for event in session.events()]

    assert mapped == [
        TranscriptEvent(role="user", text="My AC broke", start_ms=0, end_ms=1),
        DelegationRequestEvent(delegation_id="d1", offset_ms=0),
    ]


async def test_sideband_close_detaches_without_ending_sip_session() -> None:
    closed = _sideband_event(
        {
            "type": "session.closed",
            "event_id": "e3",
            "session": {"id": "s1", "expires_at": 0, "model": "m", "status": "closed"},
            "reason": "close_requested",
            "usage": {"seconds": 3.0},
        }
    )
    conn = FakeSidebandConnection(events=[closed])
    client = FakeClient(conn)
    session = OpenAILiveSidebandSession(client, "live_1")
    await session.start()

    await session.close()

    assert not conn.session.close_sent
    assert not client.closed


async def test_sideband_close_skips_close_when_already_observed() -> None:
    closed = _sideband_event(
        {
            "type": "session.closed",
            "event_id": "e3",
            "session": {"id": "s1", "expires_at": 0, "model": "m", "status": "closed"},
            "reason": "remote",
            "usage": {"seconds": 1.0},
        }
    )
    conn = FakeSidebandConnection(events=[closed])
    client = FakeClient(conn)
    session = OpenAILiveSidebandSession(client, "live_1")
    await session.start()
    # Observe session.closed through the events iterator.
    async for _ in session.events():
        pass

    await session.close()

    assert not conn.session.close_sent
    assert not client.closed


async def test_sideband_retries_transient_connect_without_repeating_greeting() -> None:
    from contextlib import asynccontextmanager

    conn = FakeSidebandConnection(events=[])
    client = FakeClient(conn)
    attempts = 0
    detached = False

    @asynccontextmanager
    async def connect(**kwargs):
        nonlocal attempts, detached
        attempts += 1
        if attempts == 1:
            raise OSError("temporary disconnect")
        try:
            yield conn
        finally:
            detached = True

    client.live.sideband.connect = connect
    session = OpenAILiveSidebandSession(client, "live_retry")
    await session.start()
    assert attempts == 2
    assert not conn.session.instructions.appended
    await session.close()
    assert detached
    assert not conn.session.close_sent


async def test_sideband_does_not_retry_rejected_credentials() -> None:
    from contextlib import asynccontextmanager

    conn = FakeSidebandConnection(events=[])
    client = FakeClient(conn)
    attempts = 0

    @asynccontextmanager
    async def connect(**kwargs):
        nonlocal attempts
        attempts += 1
        raise InvalidStatus(
            Response(status_code=401, reason_phrase="Unauthorized", headers=Headers())
        )
        yield conn

    client.live.sideband.connect = connect
    session = OpenAILiveSidebandSession(client, "live_auth")
    with pytest.raises(VoiceSessionError, match="API key"):
        await session.start()
    assert attempts == 1
    await session.close()


async def test_primary_session_starts_greets_and_finalizes(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    conn = FakeSidebandConnection(
        events=[
            SessionStartedEvent(type="session.started", event_id="e1", session=session_resource()),
            SessionClosedEvent(
                type="session.closed",
                event_id="e2",
                session=session_resource(),
                reason="close_requested",
                usage={"seconds": 1},
            ),
        ]
    )
    conn.session.start = AsyncMock()
    client = FakeClient(conn)
    client.live.connect = lambda: FakeSidebandManager(conn)
    monkeypatch.setattr("app.voice.openai_live.AsyncOpenAI", lambda **kwargs: client)
    settings = make_settings()
    tenant = make_tenant(settings)
    voice = OpenAILiveVoiceSession(settings, tenant)
    await voice.start()
    conn.session.start.assert_awaited_once_with(session=build_session_config(settings, tenant))
    assert not conn.session.instructions.appended
    await voice.close()
    assert conn.session.close_sent
    assert client.closed
    assert voice._finalized


@pytest.mark.parametrize("nested", [True, False])
async def test_rejected_app_response_breaks_delivery_without_exposing_payload(nested) -> None:
    conn = FakeSidebandConnection(events=[])
    session = OpenAILiveSidebandSession(FakeClient(conn), "live_rejected")
    await session.start()
    await session.send_response("Recorded.", delegation_id="d1")
    event_id = conn.session.commentary.appended[0]["event_id"]
    payload = {
        "type": "error",
        "event_id": "error_1",
        "error": {
            "code": "invalid_delegation",
            "type": "invalid_request_error",
            "message": "PRIVATE_PROVIDER_PAYLOAD",
        },
    }
    target = payload["error"] if nested else payload
    target["client_event_id"] = event_id
    conn._events.append(_sideband_event(payload))
    with pytest.raises(VoiceSessionError, match="rejected a response") as exc:
        _ = [event async for event in session.events()]
    assert "PRIVATE" not in str(exc.value)
    await session.close()


async def test_unrelated_live_error_does_not_break_delivery() -> None:
    conn = FakeSidebandConnection(
        events=[
            _sideband_event(
                {
                    "type": "error",
                    "event_id": "error_1",
                    "error": {"code": "audio_cut", "type": "moderation", "message": "Audio cut"},
                }
            )
        ]
    )
    session = OpenAILiveSidebandSession(FakeClient(conn), "live_error")
    await session.start()
    events = [event async for event in session.events()]
    assert len(events) == 1 and events[0].kind == "error"
    await session.close()


@pytest.mark.parametrize("builder", [build_session_config, build_sip_accept_session])
def test_conversational_style_reaches_both_transports(builder) -> None:
    settings = make_settings()
    config = builder(settings, make_tenant(settings))
    instructions = config["instructions"]
    assert config["model"] == "gpt-live-1"
    assert config["audio"]["output"]["voice"] == "gleam"
    for required in (
        "brisk conversational pace",
        "Use contractions",
        "Backchannel policy: None.",
        "Never fill a backend wait",
        "without adding a stock introduction",
        "Stop speaking when the caller interrupts",
        "Keep necessary number and address confirmations",
        "all safety instructions, numbers, qualifications, and pending-versus-confirmed wording",
        "delegate at commit points",
        "State availability or a booking only when a backend result supplied it",
        "Do not ask again for details you already confirmed",
        "collecting the caller's name, callback number, service address, and what is wrong",
    ):
        assert required in instructions
    assert "unhurried pace" not in instructions
    assert "Use light backchannels" not in instructions


@pytest.mark.parametrize("builder", [build_session_config, build_sip_accept_session])
def test_voice_trial_preserves_explicit_environment_and_tenant_choice(builder) -> None:
    settings = Settings(realtime_voice_voice="marin")
    assert builder(settings, make_tenant(settings))["audio"]["output"]["voice"] == "marin"
    tenant = make_tenant(settings, voice="cedar")
    assert builder(settings, tenant)["audio"]["output"]["voice"] == "cedar"


def test_a_shop_greeting_is_used_when_it_says_it_is_a_virtual_assistant() -> None:
    from app.tenants.models import Tenant
    from app.voice.openai_live import greeting_instruction

    tenant = Tenant(
        id="shop",
        business=BusinessProfile(name="Polar Bear Heating", assistant_name="Sam"),
        greeting=(
            "Thanks for calling Polar Bear Heating, this is Sam, the virtual "
            "assistant. What's going on?"
        ),
    )
    assert greeting_instruction(tenant, Settings()) == tenant.greeting


def test_a_shop_greeting_that_drops_the_disclosure_is_not_used(caplog) -> None:
    """A greeting that sounds like a person would have the assistant answer as one."""
    from app.tenants.models import Tenant
    from app.voice.openai_live import greeting_instruction

    caplog.set_level("WARNING")
    tenant = Tenant(
        id="shop",
        business=BusinessProfile(name="Polar Bear Heating", assistant_name="Sam"),
        greeting="Thanks for calling Polar Bear Heating! How can I help?",
    )
    used = greeting_instruction(tenant, Settings())
    assert used != tenant.greeting
    assert "virtual assistant" in used  # the standard greeting carries it
    assert any("does not say the caller is speaking with a virtual assistant" in r.getMessage()
               for r in caplog.records)


def test_no_shop_greeting_uses_the_standard_one() -> None:
    from app.tenants.models import Tenant
    from app.voice.openai_live import greeting_instruction

    tenant = Tenant(id="shop", business=BusinessProfile(name="Polar Bear Heating"))
    assert greeting_instruction(tenant, Settings()) == build_greeting(tenant.business)
