import asyncio
import base64
import json
import logging

import pytest
from openai import APIStatusError
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.agent.agent import create_agent
from app.business.profile import BusinessProfile
from app.calls.phone import (
    REATTACH_INSTRUCTION,
    SIP_BUSY_HERE,
    SIP_NOT_FOUND,
    SIP_TEMPORARILY_UNAVAILABLE,
    TRANSFER_FAILED_INSTRUCTION,
    WRAP_UP_INSTRUCTION,
    PhoneCallService,
)
from app.core.config import Settings
from app.telephony.openai_sip import OpenAISipProvider
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from app.voice.session import (
    DelegationRequestEvent,
    SessionEvent,
    TranscriptEvent,
    VoiceEvent,
    VoiceSessionError,
)
from tests.test_openai_sip import SECRET, sign


class FakeVoice:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[VoiceEvent | None] = asyncio.Queue()
        self.responses: list[tuple[str, str]] = []
        self.instructions: list[str] = []
        self.greetings: list[tuple[str, str]] = []
        self.fixture_plays: list[tuple[str, str]] = []
        self.fail_fixture = False
        self.closed = False
        self.started = False
        self.start_error: Exception | None = None

    async def start(self) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    async def send_response(self, text: str, *, delegation_id: str) -> None:
        self.responses.append((text, delegation_id))

    async def send_instruction(self, text: str) -> None:
        self.instructions.append(text)

    async def send_greeting(self, text: str, *, event_id: str) -> None:
        self.greetings.append((text, event_id))

    async def send_greeting_fixture(self, audio_b64: str, *, event_id: str) -> None:
        if self.fail_fixture:
            raise VoiceSessionError("fixture play failed")
        self.fixture_plays.append((audio_b64, event_id))

    async def events(self):
        while True:
            event = await self.queue.get()
            if event is None:
                return
            yield event

    async def close(self) -> None:
        self.closed = True


class FakeControl:
    def __init__(self, has_target: bool) -> None:
        self._has_target = has_target
        self.state = "none"
        self.hang_ups = 0
        self.transfer_calls = 0
        self.aclosed = False
        self.fail_transfers = False
        self.on_transfer_failed = None

    @property
    def can_transfer(self) -> bool:
        return self._has_target and self.state != "failed"

    @property
    def transfer_state(self):
        return self.state

    async def transfer_to_staff(self) -> None:
        self.transfer_calls += 1
        self.state = "scheduled"

    async def transfer_now(self):
        self.transfer_calls += 1
        if self.fail_transfers:
            self.state = "failed"
            if self.on_transfer_failed is not None:
                await self.on_transfer_failed()
        else:
            self.state = "requested"
        return self.state

    async def hang_up(self) -> bool:
        self.hang_ups += 1
        return True

    async def aclose(self) -> None:
        self.aclosed = True


class FakeProvider:
    """In-memory SipProvider; webhook verification delegates to the real SDK."""

    def __init__(self, settings: Settings) -> None:
        self._real = OpenAISipProvider(Settings(realtime_voice_api_key="test"))
        self.accepted: list[tuple[str, str]] = []
        self.sessions: list[dict | None] = []
        self.rejected: list[tuple[str | None, str, int]] = []
        self.voices: dict[str, FakeVoice] = {}
        self.controls: dict[str, FakeControl] = {}
        self.accept_error: Exception | None = None
        self.attaches: list[str] = []
        # Default: a lost sideband cannot be re-attached (the session is gone).
        self.reattach_error: Exception | None = OSError("session gone")

    def verify_webhook(self, payload, headers, *, secret, tenant) -> None:
        self._real.verify_webhook(payload, headers, secret=secret, tenant=tenant)

    async def accept(self, tenant, session_id, *, session=None) -> None:
        self.accepted.append((tenant.id, session_id))
        self.sessions.append(session)
        if self.accept_error is not None:
            raise self.accept_error

    async def reject(self, tenant, session_id, status_code) -> None:
        self.rejected.append((tenant.id if tenant else None, session_id, status_code))

    def attach(self, tenant, session_id) -> FakeVoice:
        reattaching = session_id in self.attaches
        self.attaches.append(session_id)
        voice = FakeVoice()
        if reattaching:
            voice.start_error = self.reattach_error
        self.voices[session_id] = voice
        return voice

    def call_control(self, tenant, session_id, *, on_transfer_failed=None) -> FakeControl:
        control = FakeControl(tenant.transfer_target_uri is not None)
        control.on_transfer_failed = on_transfer_failed
        self.controls[session_id] = control
        return control


def make_tenant(id: str, name: str | None = None, **overrides) -> Tenant:
    return Tenant(id=id, business=BusinessProfile(name=name or f"{id} HVAC"), **overrides)


def make_service(
    tenants: list[Tenant],
    *,
    default_tenant_id: str | None = None,
    provider: FakeProvider | None = None,
    registry=None,
    instructions: list[str] | None = None,
    claims=None,
    trial_reservations=None,
    **settings_overrides,
) -> tuple[PhoneCallService, FakeProvider]:
    settings_overrides.setdefault("realtime_voice_idle_timeout_seconds", 0.0)
    settings = Settings(
        realtime_voice_api_key="test",
        openai_webhook_secret=SECRET,
        **settings_overrides,
    )
    agent = create_agent(settings)
    captured = instructions if instructions is not None else []

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        # Static instructions plus the per-turn call state in the user prompt.
        if info.instructions:
            captured.append(info.instructions)
        captured.append(str(messages[-1].parts[-1].content))
        return ModelResponse(parts=[TextPart(content="ok")])

    agent.model = FunctionModel(model_fn)
    if registry is None:
        registry = InMemoryTenantRegistry(tenants, default_tenant_id=default_tenant_id)
    provider = provider or FakeProvider(settings)
    service = PhoneCallService(
        settings=settings,
        tenants=registry,
        agent=agent,
        provider=provider,
        claims=claims,
        trial_reservations=trial_reservations,
    )
    return service, provider


def incoming_payload(
    session_id: str,
    *,
    from_uri: str = "<sip:+15555550123@x.com>",
    to_uri: str = "<sip:proj_abc@sip.api.openai.com>",
) -> bytes:
    return json.dumps(
        {
            "object": "event",
            "id": f"evt_{session_id}",
            "type": "live.transport.incoming",
            "data": {
                "type": "sip",
                "session_id": session_id,
                "sip_headers": [
                    {"name": "From", "value": from_uri},
                    {"name": "To", "value": to_uri},
                    {"name": "Call-ID", "value": f"call-{session_id}"},
                ],
                "sip_media_security": "srtp",
            },
        }
    ).encode()


async def wait_call(service: PhoneCallService, session_id: str, timeout: float = 2.0) -> None:
    """Wait until the call leaves the active set (run + teardown done)."""
    for _ in range(int(timeout / 0.01)):
        if service.active_calls() == 0 and not service._tasks:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Call {session_id} did not finish")


async def test_happy_path_remote_end() -> None:
    instructions: list[str] = []
    service, provider = make_service(
        [make_tenant("default")], default_tenant_id="default", instructions=instructions
    )
    body = incoming_payload("live_happy")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.05)
    assert provider.accepted == [("default", "live_happy")]
    voice = provider.voices["live_happy"]
    assert voice.started

    await voice.queue.put(TranscriptEvent(role="user", text="My furnace is out."))
    await voice.queue.put(DelegationRequestEvent(delegation_id="d1"))
    await asyncio.sleep(0.8)  # let the transcript settle and the agent answer
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_happy")

    control = provider.controls["live_happy"]
    assert voice.responses == [("ok", "d1")]
    assert control.hang_ups == 0  # remote-ended calls are not hung up by us
    assert voice.closed
    assert service.active_calls() == 0
    joined = "\n".join(instructions)
    assert "default HVAC" in joined
    assert "Caller ID (unverified): +15555550123" in joined


async def test_greeting_nudge_sent_once_after_session_started() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("live_greet")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_greet"]
    assert voice.started

    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)
    # Sideband reattachment replays recent events: the greeting must not repeat.
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert len(voice.greetings) == 1
    text, event_id = voice.greetings[0]
    assert event_id == "greeting_live_greet"
    assert "thanks for calling default HVAC" in text

    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_greet")


async def test_greeting_fixture_played_on_session_started(tmp_path) -> None:
    clip = tmp_path / "greeting.pcm"
    clip.write_bytes(b"\x01\x02" * 2400)  # 0.1 s of PCM16
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_greeting_fixture_file=str(clip),
    )
    body = incoming_payload("live_fixture")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_fixture"]

    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert voice.greetings == []  # the fixture replaces the commentary nudge
    assert len(voice.fixture_plays) == 1
    audio_b64, event_id = voice.fixture_plays[0]
    assert event_id == "greeting_live_fixture"
    assert base64.b64decode(audio_b64) == clip.read_bytes()

    await voice.queue.put(SessionEvent(kind="fixture_played"))
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_fixture")


async def test_greeting_fixture_completion_is_bounded(tmp_path) -> None:
    """A missing `fixture.played` opens the greeting gate on a bounded timeout.

    The no-start watchdog waits on the started event itself, so a started
    call is never killed while the greeting fixture is still inside its own
    clip-plus-margin window; the gate then opens so the call continues with
    the greeting unconfirmed instead of stalling until the duration cap.
    """
    clip = tmp_path / "greeting.pcm"
    clip.write_bytes(b"\x00\x00" * 480)
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_greeting_fixture_file=str(clip),
        phone_no_session_start_seconds=0.3,
        phone_stalled_log_seconds=0.4,
    )
    body = incoming_payload("live_fixgate")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_fixgate"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)
    assert len(voice.fixture_plays) == 1
    control = provider.controls["live_fixgate"]

    # Past the no-start limit but inside the fixture window (clip + margin):
    # a started call must not be ended by the no-start watchdog here.
    await asyncio.sleep(0.5)
    assert control.hang_ups == 0

    await asyncio.sleep(0.4)  # fixture window closes; the gate opens, no hangup
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_fixgate")
    assert control.hang_ups == 0


async def test_greeting_fixture_falls_back_to_nudge_on_play_error(tmp_path) -> None:
    clip = tmp_path / "greeting.pcm"
    clip.write_bytes(b"\x01\x02" * 480)
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_greeting_fixture_file=str(clip),
    )
    body = incoming_payload("live_fixfail")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_fixfail"]
    voice.fail_fixture = True
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert voice.fixture_plays == []
    assert len(voice.greetings) == 1  # commentary nudge fallback
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_fixfail")


async def test_greeting_fixture_missing_file_uses_nudge() -> None:
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_greeting_fixture_file="/nonexistent/greeting.pcm",
    )
    body = incoming_payload("live_fixmissing")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_fixmissing"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert voice.fixture_plays == []
    assert len(voice.greetings) == 1
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_fixmissing")


async def test_tenant_greeting_fixture_overrides_platform(tmp_path) -> None:
    platform_clip = tmp_path / "platform.pcm"
    platform_clip.write_bytes(b"\x00\x00" * 480)
    tenant_clip = tmp_path / "tenant.pcm"
    tenant_clip.write_bytes(b"\x09\x09" * 480)
    tenant = make_tenant("default", greeting_fixture_file=str(tenant_clip))
    service, provider = make_service(
        [tenant],
        default_tenant_id="default",
        phone_greeting_fixture_file=str(platform_clip),
    )
    body = incoming_payload("live_fixtenant")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_fixtenant"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert len(voice.fixture_plays) == 1
    audio_b64, _ = voice.fixture_plays[0]
    assert base64.b64decode(audio_b64) == tenant_clip.read_bytes()
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_fixtenant")


async def test_duplicate_webhook_sequential_and_concurrent() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("live_dup")
    first, second = await asyncio.gather(
        service.receive_webhook(body, sign(body)),
        service.receive_webhook(body, sign(body)),
    )
    assert sorted([first.status, second.status]) == ["accepted", "duplicate"]
    third = await service.receive_webhook(body, sign(body))
    assert third.status == "duplicate"
    assert len(provider.accepted) == 1

    await service.aclose()


async def test_routing_by_called_number() -> None:
    a = make_tenant("a", phone_numbers=("+15555550001",))
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b], default_tenant_id="a")

    body = incoming_payload("live_route_b", to_uri="<tel:+15555550002>")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted[-1] == ("b", "live_route_b")
    await service.aclose()


async def test_unknown_number_with_one_shop_is_answered_by_it() -> None:
    """One line: the only shop answers a number that is not on its record."""
    service, provider = make_service(
        [make_tenant("default", phone_numbers=("+15555550001",))],
        default_tenant_id="default",
    )
    body = incoming_payload("live_default", to_uri="<tel:+15555559999>")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted[-1][0] == "default"
    await service.aclose()


async def test_unknown_number_with_two_shops_is_refused_not_answered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two shops: answering would name a business the caller did not call."""
    a = make_tenant("a", phone_numbers=("+15555550001",))
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b], default_tenant_id="a")
    body = incoming_payload("live_unclaimed", to_uri="<tel:+15555559999>")
    with caplog.at_level(logging.WARNING):
        result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == []
    assert (None, "live_unclaimed", SIP_NOT_FOUND) in provider.rejected
    refusal = [
        record for record in caplog.records if "Cannot tell which shop" in record.getMessage()
    ]
    assert refusal, [record.getMessage() for record in caplog.records]
    message = refusal[0].getMessage()
    assert "+15555559999" in message and "2 shops" in message
    await service.aclose()


async def test_a_second_shops_call_goes_to_the_second_shop_not_the_default() -> None:
    """Telnyx's Translated Number hides the DID behind the OpenAI project id.

    Each shop's number is translated to that shop's own project, so the project
    id in `To` is what says whose phone rang. Before this, the call fell back to
    the default shop and the second shop's callers heard the first shop.
    """
    a = make_tenant("a", phone_numbers=("+15555550001",), openai_project_id="proj_aaaa1111")
    b = make_tenant("b", phone_numbers=("+15555550002",), openai_project_id="proj_bbbb2222")
    service, provider = make_service([a, b], default_tenant_id="a")
    body = incoming_payload("live_b_call", to_uri="<sip:proj_bbbb2222@sip.api.openai.com>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == [("b", "live_b_call")]
    await service.aclose()


async def test_a_project_id_belonging_to_no_shop_is_refused_not_defaulted() -> None:
    a = make_tenant("a", phone_numbers=("+15555550001",), openai_project_id="proj_aaaa1111")
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b], default_tenant_id="a")
    body = incoming_payload("live_stranger", to_uri="<sip:proj_zzzz9999@sip.api.openai.com>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == []
    assert (None, "live_stranger", SIP_NOT_FOUND) in provider.rejected
    await service.aclose()


async def test_two_shops_with_nothing_naming_a_shop_are_refused_not_answered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No DID and no project id: nothing says whose phone rang.

    Answering as the default shop would name a business the caller did not
    call, so the call is refused and the log names the fix.
    """
    a = make_tenant("a", phone_numbers=("+15555550001",))
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b], default_tenant_id="a")
    body = incoming_payload("live_no_did", to_uri="<sip:anonymous@sip.api.openai.com>")
    with caplog.at_level(logging.WARNING):
        assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == []
    assert (None, "live_no_did", SIP_NOT_FOUND) in provider.rejected
    refusal = [
        record for record in caplog.records if "Cannot tell which shop" in record.getMessage()
    ]
    assert refusal, [record.getMessage() for record in caplog.records]
    assert "webhook path" in refusal[0].getMessage()
    await service.aclose()


async def test_the_shop_that_owns_the_shared_line_answers_a_call_naming_no_shop() -> None:
    """One line, several shops: the owner is chosen by configuration."""
    a = make_tenant("a", phone_numbers=("+15555550001",), owns_shared_line=True)
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b], default_tenant_id="b")
    body = incoming_payload("live_shared", to_uri="<sip:anonymous@sip.api.openai.com>")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == [("a", "live_shared")]
    await service.aclose()


async def test_a_claimed_number_routes_to_its_own_shop_with_two_shops() -> None:
    a = make_tenant("a", phone_numbers=("+15555550001",))
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b], default_tenant_id="a")
    for session, number, expected in (
        ("live_own_a", "+15555550001", "a"),
        ("live_own_b", "+15555550002", "b"),
    ):
        body = incoming_payload(session, to_uri=f"<tel:{number}>")
        assert (await service.receive_webhook(body, sign(body))).status == "accepted"
        await asyncio.sleep(0.05)
        assert provider.accepted[-1] == (expected, session)
    await service.aclose()


async def test_no_tenant_rejects_404() -> None:
    a = make_tenant("a", phone_numbers=("+15555550001",))
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b])  # no default
    body = incoming_payload("live_orphan", to_uri="<tel:+15555559999>")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == []
    assert (None, "live_orphan", SIP_NOT_FOUND) in provider.rejected
    await service.aclose()


async def test_path_tenant_wins_over_called_number() -> None:
    a = make_tenant("a", phone_numbers=("+15555550001",))
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b], default_tenant_id="a")
    body = incoming_payload("live_path", to_uri="<tel:+15555550001>")
    result = await service.receive_webhook(body, sign(body), tenant_id="b")
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted[-1] == ("b", "live_path")
    await service.aclose()


async def test_disabled_tenant_rejects_480() -> None:
    service, provider = make_service(
        [make_tenant("default", enabled=False)], default_tenant_id="default"
    )
    body = incoming_payload("live_disabled")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    assert provider.accepted == []
    assert ("default", "live_disabled", SIP_TEMPORARILY_UNAVAILABLE) in provider.rejected
    await service.aclose()


async def test_max_concurrent_calls() -> None:
    tenant = make_tenant("default", max_concurrent_calls=1)
    service, provider = make_service([tenant], default_tenant_id="default")

    body1 = incoming_payload("live_one")
    await service.receive_webhook(body1, sign(body1))
    await asyncio.sleep(0.05)

    body2 = incoming_payload("live_two")
    await service.receive_webhook(body2, sign(body2))
    await asyncio.sleep(0.05)
    assert ("default", "live_two", SIP_BUSY_HERE) in provider.rejected
    assert provider.accepted == [("default", "live_one")]

    provider.voices["live_one"].queue.put_nowait(SessionEvent(kind="ended", detail="bye"))
    await wait_call(service, "live_one")

    body3 = incoming_payload("live_three")
    await service.receive_webhook(body3, sign(body3))
    await asyncio.sleep(0.05)
    assert ("default", "live_three") in provider.accepted
    await service.aclose()


async def test_accept_failure_rejects_480() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    provider.accept_error = APIStatusError(
        "down",
        response=_fake_response(400),
        body={"code": "upstream"},
    )
    body = incoming_payload("live_fail")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_fail")
    assert provider.voices == {}
    assert ("default", "live_fail", SIP_TEMPORARILY_UNAVAILABLE) in provider.rejected


async def test_accept_decision_already_made_stands_down() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    provider.accept_error = APIStatusError(
        "taken",
        response=_fake_response(409),
        body={"code": "decision_already_made"},
    )
    body = incoming_payload("live_race")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_race")
    assert provider.voices == {}
    assert provider.rejected == []


def _fake_response(status: int):
    import httpx2

    return httpx2.Response(status, request=httpx2.Request("POST", "http://api.test"))


async def test_attach_failure_falls_back_to_transfer() -> None:
    tenant = make_tenant("default", transfer_target_uri="tel:+15555550199")
    service, provider = make_service([tenant], default_tenant_id="default")

    original_attach = provider.attach

    def failing_attach(t, session_id):
        voice = original_attach(t, session_id)
        voice.start_error = VoiceSessionError("boom")
        return voice

    provider.attach = failing_attach
    body = incoming_payload("live_attachfail")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_attachfail")

    control = provider.controls["live_attachfail"]
    assert control.transfer_calls == 1
    assert control.transfer_state == "requested"
    assert control.hang_ups == 0
    await service.aclose()


async def test_attach_failure_without_target_hangs_up() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")

    original_attach = provider.attach

    def failing_attach(t, session_id):
        voice = original_attach(t, session_id)
        voice.start_error = VoiceSessionError("boom")
        return voice

    provider.attach = failing_attach
    body = incoming_payload("live_attachfail2")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_attachfail2")
    assert provider.controls["live_attachfail2"].hang_ups >= 1
    await service.aclose()


async def test_sideband_lost_falls_back(monkeypatch) -> None:
    import app.calls.phone as phone_mod

    monkeypatch.setattr(phone_mod, "REATTACH_BACKOFF_SECONDS", (0.01, 0.01))
    tenant = make_tenant("default", transfer_target_uri="tel:+15555550199")
    service, provider = make_service([tenant], default_tenant_id="default")
    body = incoming_payload("live_lost")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    provider.voices["live_lost"].queue.put_nowait(None)  # events() ends silently
    await wait_call(service, "live_lost")

    control = provider.controls["live_lost"]
    assert control.transfer_calls == 1
    assert control.transfer_state == "requested"
    assert control.hang_ups == 0
    # Both re-attach attempts were made before falling back.
    assert provider.attaches == ["live_lost"] * 3
    await service.aclose()


async def test_lost_sideband_reattaches_and_the_call_continues(monkeypatch) -> None:
    import app.calls.phone as phone_mod

    monkeypatch.setattr(phone_mod, "REATTACH_BACKOFF_SECONDS", (0.01, 0.01))
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    provider.reattach_error = None
    body = incoming_payload("live_reattach")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    first = provider.voices["live_reattach"]
    await first.queue.put(TranscriptEvent(role="user", text="My furnace is out."))
    await first.queue.put(DelegationRequestEvent(delegation_id="d1"))
    await asyncio.sleep(0.6)
    first.queue.put_nowait(None)  # socket dropped without session.closed
    await asyncio.sleep(0.1)

    second = provider.voices["live_reattach"]
    assert second is not first and first.closed and second.started
    assert provider.attaches == ["live_reattach", "live_reattach"]
    assert REATTACH_INSTRUCTION in second.instructions
    assert service.active_calls() == 1

    # OpenAI replays recent events on attachment; already-handled work must
    # not invoke the agent again (or produce an empty-input fallback).
    await second.queue.put(DelegationRequestEvent(delegation_id="d1"))
    await second.queue.put(TranscriptEvent(role="user", text="Still there?"))
    await second.queue.put(DelegationRequestEvent(delegation_id="d2"))
    await asyncio.sleep(0.6)
    assert second.responses == [("ok", "d2")]
    await second.queue.put(SessionEvent(kind="ended", detail="remote_hangup"))
    await wait_call(service, "live_reattach")
    control = provider.controls["live_reattach"]
    assert (control.hang_ups, control.transfer_calls) == (0, 0)
    await service.aclose()


async def test_idle_timeout_hangs_up() -> None:
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        realtime_voice_idle_timeout_seconds=0.05,
    )
    body = incoming_payload("live_idle")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_idle")

    control = provider.controls["live_idle"]
    assert control.hang_ups == 1
    assert provider.voices["live_idle"].closed
    await service.aclose()


async def test_max_duration_hangs_up() -> None:
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=0.05,
        phone_min_viable_call_seconds=0.0,
    )
    body = incoming_payload("live_max")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_max")

    assert provider.controls["live_max"].hang_ups == 1
    assert provider.voices["live_max"].closed
    await service.aclose()


async def test_aclose_hangs_up_active_calls() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("live_active")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    assert service.active_calls() == 1

    await service.aclose()
    assert provider.controls["live_active"].hang_ups >= 1
    assert provider.voices["live_active"].closed

    result = await service.receive_webhook(incoming_payload("live_late"), sign(b"x"))
    assert result.http_status == 503
    assert result.status == "shutting_down"


async def test_transfer_failure_instruction_reaches_voice(monkeypatch) -> None:
    import app.calls.phone as phone_mod

    monkeypatch.setattr(phone_mod, "REATTACH_BACKOFF_SECONDS", (0.01, 0.01))
    tenant = make_tenant("default", transfer_target_uri="tel:+15555550199")
    service, provider = make_service([tenant], default_tenant_id="default")
    body = incoming_payload("live_tfail")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)

    provider.controls["live_tfail"].fail_transfers = True
    provider.voices["live_tfail"].queue.put_nowait(None)  # sideband lost -> fallback
    await wait_call(service, "live_tfail")

    voice = provider.voices["live_tfail"]
    assert TRANSFER_FAILED_INSTRUCTION in voice.instructions
    await service.aclose()


async def test_receive_webhook_status_codes(caplog) -> None:
    service, _ = make_service([make_tenant("default")], default_tenant_id="default")

    # Bad signature -> 401, with the rejection reason logged
    with caplog.at_level(logging.WARNING):
        result = await service.receive_webhook(incoming_payload("live_s1"), sign(b"other"))
    assert (result.http_status, result.status) == (401, "invalid_signature")
    assert "Rejected OpenAI webhook" in caplog.text

    # Unknown path tenant -> same 401 as a bad signature (no enumeration)
    result = await service.receive_webhook(
        incoming_payload("live_s2"), sign(b"x"), tenant_id="nope"
    )
    assert (result.http_status, result.status) == (401, "invalid_signature")

    # Signed but malformed incoming event -> 400
    bad = json.dumps({"type": "live.transport.incoming", "data": {"type": "sip"}}).encode()
    result = await service.receive_webhook(bad, sign(bad))
    assert (result.http_status, result.status) == (400, "malformed")

    # Signed non-incoming event -> 200 ignored
    other = json.dumps({"type": "live.session.ended", "data": {}}).encode()
    result = await service.receive_webhook(other, sign(other))
    assert (result.http_status, result.status) == (200, "ignored")

    await service.aclose()


async def test_receive_webhook_not_configured_without_secret() -> None:
    settings = Settings(realtime_voice_api_key="test")
    agent = create_agent(settings)
    registry = InMemoryTenantRegistry([make_tenant("default")], default_tenant_id="default")
    provider = FakeProvider(settings)
    service = PhoneCallService(settings=settings, tenants=registry, agent=agent, provider=provider)
    body = incoming_payload("live_nosecret")
    result = await service.receive_webhook(body, sign(body))
    assert (result.http_status, result.status) == (503, "not_configured")
    await service.aclose()


async def test_accept_failure_logs_accept_failed(caplog) -> None:
    import logging

    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    provider.accept_error = APIStatusError(
        "down", response=_fake_response(400), body={"code": "upstream"}
    )
    with caplog.at_level(logging.INFO):
        body = incoming_payload("live_reason")
        await service.receive_webhook(body, sign(body))
        await wait_call(service, "live_reason")
    assert "reason=accept_failed" in caplog.text


async def test_aclose_waits_for_slow_teardown(monkeypatch) -> None:
    import app.calls.phone as phone_mod

    monkeypatch.setattr(phone_mod, "SHUTDOWN_TIMEOUT_SECONDS", 0.05)
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("live_slow")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)

    control = provider.controls["live_slow"]
    finished = False

    async def slow_hang_up() -> None:
        nonlocal finished
        await asyncio.sleep(0.3)
        control.hang_ups += 1
        finished = True

    control.hang_up = slow_hang_up
    await service.aclose()

    assert finished
    assert service.active_calls() == 0


async def test_uncertain_accept_recovers_without_second_accept() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    provider.accept_error = TimeoutError()
    body = incoming_payload("live_uncertain")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_uncertain"]
    assert voice.started
    assert provider.accepted == [("default", "live_uncertain")]
    assert provider.rejected == []
    voice.queue.put_nowait(SessionEvent(kind="ended", detail="remote_hangup"))
    await wait_call(service, "live_uncertain")
    assert provider.controls["live_uncertain"].hang_ups == 0


async def test_uncertain_accept_and_failed_attach_clean_up() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    provider.accept_error = APIStatusError(
        "down", response=_fake_response(500), body={"code": "upstream"}
    )

    def broken_attach(tenant, session_id):
        raise RuntimeError("attach construction failed")

    provider.attach = broken_attach
    body = incoming_payload("live_uncertain_failed")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_uncertain_failed")
    assert provider.controls["live_uncertain_failed"].hang_ups >= 1
    assert provider.rejected == [("default", "live_uncertain_failed", 480)]


async def test_sideband_constructor_failure_cleans_up_accepted_call(caplog) -> None:
    import logging

    service, provider = make_service([make_tenant("default")], default_tenant_id="default")

    def broken_attach(tenant, session_id):
        raise RuntimeError("PRIVATE_PROVIDER_DATA")

    provider.attach = broken_attach
    body = incoming_payload("live_constructor")
    with caplog.at_level(logging.INFO):
        await service.receive_webhook(body, sign(body))
        await wait_call(service, "live_constructor")
    assert provider.controls["live_constructor"].hang_ups >= 1
    assert "reason=attach_failed" in caplog.text
    assert "PRIVATE_PROVIDER_DATA" not in caplog.text


async def test_cancellation_during_accept_does_not_orphan_call() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    started = asyncio.Event()

    async def slow_accept(tenant, session_id):
        started.set()
        await asyncio.Event().wait()

    provider.accept = slow_accept
    body = incoming_payload("live_cancel_accept")
    await service.receive_webhook(body, sign(body))
    await started.wait()
    for task in list(service._tasks):
        task.cancel()
    await wait_call(service, "live_cancel_accept")
    assert provider.controls["live_cancel_accept"].hang_ups == 1
    await service.aclose()


async def test_non_owner_never_hangs_up_other_handlers_call() -> None:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    provider.accept_error = APIStatusError(
        "taken", response=_fake_response(409), body={"code": "decision_already_made"}
    )
    body = incoming_payload("live_not_owner")
    await service.receive_webhook(body, sign(body))
    await wait_call(service, "live_not_owner")
    assert provider.controls["live_not_owner"].hang_ups == 0
    assert provider.voices == {}


async def test_provider_error_event_does_not_end_call() -> None:
    service, provider = make_service(
        [make_tenant("default", transfer_target_uri="tel:+15555550199")],
        default_tenant_id="default",
    )
    body = incoming_payload("live_provider_error")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_provider_error"]
    voice.queue.put_nowait(SessionEvent(kind="error", detail="invalid_request_error: rejected"))
    await asyncio.sleep(0.1)
    assert service.active_calls() == 1
    control = provider.controls["live_provider_error"]
    assert (control.transfer_calls, control.hang_ups) == (0, 0)

    voice.queue.put_nowait(SessionEvent(kind="ended", detail="client_closed"))
    await wait_call(service, "live_provider_error")
    assert (control.transfer_calls, control.hang_ups) == (0, 0)


async def test_active_call_remains_deduped_after_ttl() -> None:
    import time

    from app.calls.phone import DEDUPE_TTL_SECONDS

    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("live_long")
    await service.receive_webhook(body, sign(body))
    service._seen["live_long"] = time.monotonic() - DEDUPE_TTL_SECONDS - 1
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "duplicate"
    await service.aclose()
    assert len(provider.accepted) == 1


async def test_shared_route_own_secret_tenant_rejected_404(caplog) -> None:
    import base64
    import logging

    own_secret = "whsec_" + base64.b64encode(b"tenant-secret-key-32-bytes-padded!!"[:32]).decode()
    own = make_tenant("own", openai_webhook_secret=own_secret)
    service, provider = make_service([own], default_tenant_id="own")

    body = incoming_payload("live_cross")
    with caplog.at_level(logging.WARNING):
        result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"  # the reject happens in the background
    await asyncio.sleep(0.05)
    assert provider.accepted == []
    assert (None, "live_cross", SIP_NOT_FOUND) in provider.rejected
    assert "/webhooks/openai/own" in caplog.text
    await service.aclose()


async def test_path_route_own_secret_tenant_accepted() -> None:
    import base64

    own_secret = "whsec_" + base64.b64encode(b"tenant-secret-key-32-bytes-padded!!"[:32]).decode()
    own = make_tenant("own", openai_webhook_secret=own_secret)
    service, provider = make_service([own], default_tenant_id="own")

    body = incoming_payload("live_pathown")
    result = await service.receive_webhook(body, sign(body, secret=own_secret), tenant_id="own")
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == [("own", "live_pathown")]
    await service.aclose()


async def test_platform_wide_concurrent_call_cap() -> None:
    a = make_tenant("a", phone_numbers=("+15555550001",))
    b = make_tenant("b", phone_numbers=("+15555550002",))
    service, provider = make_service([a, b], default_tenant_id="a", phone_max_concurrent_calls=1)

    body1 = incoming_payload("live_cap1", to_uri="<tel:+15555550001>")
    await service.receive_webhook(body1, sign(body1))
    await asyncio.sleep(0.05)
    assert provider.accepted == [("a", "live_cap1")]

    # The cap applies across tenants, not just within one.
    body2 = incoming_payload("live_cap2", to_uri="<tel:+15555550002>")
    await service.receive_webhook(body2, sign(body2))
    await asyncio.sleep(0.05)
    assert ("b", "live_cap2", SIP_BUSY_HERE) in provider.rejected
    assert provider.accepted == [("a", "live_cap1")]
    await service.aclose()


async def test_per_tenant_limit_still_applies_under_global_cap() -> None:
    a = make_tenant("a", phone_numbers=("+15555550001",), max_concurrent_calls=1)
    service, provider = make_service([a], default_tenant_id="a", phone_max_concurrent_calls=10)
    body1 = incoming_payload("live_p1")
    await service.receive_webhook(body1, sign(body1))
    await asyncio.sleep(0.05)
    body2 = incoming_payload("live_p2")
    await service.receive_webhook(body2, sign(body2))
    await asyncio.sleep(0.05)
    assert ("a", "live_p2", SIP_BUSY_HERE) in provider.rejected
    await service.aclose()


async def test_active_call_survives_tenant_removal_via_reload(tmp_path) -> None:
    import json

    from app.tenants.registry import ReloadingTenantRegistry

    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": [{"id": "a", "business": {"name": "A"}}]}))
    registry = ReloadingTenantRegistry(Settings(tenants_file=str(path)))
    service, provider = make_service([], registry=registry)

    body = incoming_payload("live_keep")
    result = await service.receive_webhook(body, sign(body), tenant_id="a")
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert service.active_calls() == 1

    # Removing the tenant mid-call: the running call holds its frozen Tenant.
    path.write_text(json.dumps({"tenants": [{"id": "b", "business": {"name": "B"}}]}))
    stat = path.stat()
    import os

    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert await registry.reload_if_changed() is True
    assert service.active_calls() == 1

    voice = provider.voices["live_keep"]
    voice.queue.put_nowait(SessionEvent(kind="ended", detail="remote_hangup"))
    await wait_call(service, "live_keep")

    # New calls can no longer reach the removed tenant.
    body2 = incoming_payload("live_gone")
    result = await service.receive_webhook(body2, sign(body2), tenant_id="a")
    assert (result.http_status, result.status) == (401, "invalid_signature")
    await service.aclose()


async def test_reconnecting_does_not_restart_call_duration_limit(monkeypatch) -> None:
    import app.calls.phone as phone_mod

    monkeypatch.setattr(phone_mod, "REATTACH_BACKOFF_SECONDS", (0.01, 0.01))
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=10,
        phone_min_viable_call_seconds=0.0,
    )
    provider.reattach_error = None
    session_id = "live_deadline"
    body = incoming_payload(session_id)
    try:
        await service.receive_webhook(body, sign(body))
        await asyncio.sleep(0.05)
        # Simulate elapsed call time before losing the first connection.
        service._active[session_id].started_at -= 20
        provider.voices[session_id].queue.put_nowait(None)
        await wait_call(service, session_id)
        assert provider.attaches == [session_id, session_id]
        assert provider.controls[session_id].hang_ups == 1
        assert provider.voices[session_id].closed
    finally:
        await service.aclose()


async def test_reattach_replays_in_flight_delegation(monkeypatch) -> None:
    """A delegation cut off by a dropped socket is re-run on the new bridge."""
    import app.calls.phone as phone_mod

    monkeypatch.setattr(phone_mod, "REATTACH_BACKOFF_SECONDS", (0.01, 0.01))
    release = asyncio.Event()
    prompts: list[str] = []
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    provider.reattach_error = None

    async def slow_fn(messages: list, info: AgentInfo) -> ModelResponse:
        prompts.append(str(messages[-1].parts[-1].content))
        await release.wait()
        return ModelResponse(parts=[TextPart(content="late answer")])

    service._agent.model = FunctionModel(slow_fn)
    body = incoming_payload("live_inflight")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    first = provider.voices["live_inflight"]
    await first.queue.put(TranscriptEvent(role="user", text="My furnace is out."))
    await first.queue.put(DelegationRequestEvent(delegation_id="d1"))
    await asyncio.sleep(0.5)  # settle -> request snapshot stored; agent blocked
    first.queue.put_nowait(None)  # socket drops mid-turn
    await asyncio.sleep(0.15)

    second = provider.voices["live_inflight"]
    assert second is not first and second.started
    release.set()
    await asyncio.sleep(0.3)

    # The interrupted turn ran again on the new bridge with the stored request.
    assert second.responses == [("late answer", "d1")]
    assert len(prompts) == 2
    assert "My furnace is out." in prompts[-1]
    await second.queue.put(SessionEvent(kind="ended", detail="remote_hangup"))
    await wait_call(service, "live_inflight")
    await service.aclose()


async def test_reattach_succeeds_on_second_attempt(monkeypatch) -> None:
    """One failed attach is retried before falling back."""
    import app.calls.phone as phone_mod

    monkeypatch.setattr(phone_mod, "REATTACH_BACKOFF_SECONDS", (0.01, 0.01))
    tenant = make_tenant("default", transfer_target_uri="tel:+15555550199")
    service, provider = make_service([tenant], default_tenant_id="default")

    attach_calls = {"n": 0}
    voices: list[FakeVoice] = []

    def flaky_attach(t, session_id):
        attach_calls["n"] += 1
        voice = FakeVoice()
        voices.append(voice)
        provider.voices[session_id] = voice
        if attach_calls["n"] == 2:  # first reattach fails
            voice.start_error = OSError("attach failed")
        return voice

    provider.attach = flaky_attach
    body = incoming_payload("live_retry")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voices[0].queue.put_nowait(None)  # sideband lost
    await asyncio.sleep(0.2)

    assert attach_calls["n"] == 3  # initial + 2 reattach attempts
    third = voices[2]
    assert third.started
    assert REATTACH_INSTRUCTION in third.instructions
    assert service.active_calls() == 1

    await third.queue.put(SessionEvent(kind="ended", detail="remote_hangup"))
    await wait_call(service, "live_retry")
    control = provider.controls["live_retry"]
    assert (control.hang_ups, control.transfer_calls) == (0, 0)
    await service.aclose()


async def test_reattach_attempts_exhausted_hangs_up_without_target(monkeypatch) -> None:
    """Both attach attempts fail and there is no transfer target -> hang up."""
    import app.calls.phone as phone_mod

    monkeypatch.setattr(phone_mod, "REATTACH_BACKOFF_SECONDS", (0.01, 0.01))
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    body = incoming_payload("live_noretry")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    provider.voices["live_noretry"].queue.put_nowait(None)
    await wait_call(service, "live_noretry")

    control = provider.controls["live_noretry"]
    assert provider.attaches == ["live_noretry"] * 3
    assert control.transfer_calls == 0
    assert control.hang_ups == 1
    await service.aclose()


async def test_below_min_viable_cap_rejected_486_before_accept(caplog) -> None:
    """A cap under the viable floor rejects with SIP 486; no session starts."""
    import logging

    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=5.0,
    )
    body = incoming_payload("live_shortcap")
    with caplog.at_level(logging.WARNING):
        result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"  # the reject runs in a background task
    await asyncio.sleep(0.05)

    assert provider.accepted == []
    assert provider.voices == {}
    assert ("default", "live_shortcap", SIP_BUSY_HERE) in provider.rejected
    assert "min_viable" in caplog.text
    assert service.active_calls() == 0
    await service.aclose()


async def test_cap_above_floor_enforced_exactly_at_cap() -> None:
    """A cap above the viable floor admits the call; cutoff hits at the cap."""
    cap = 0.3
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=cap,
        phone_min_viable_call_seconds=0.1,
    )
    started = asyncio.get_running_loop().time()
    body = incoming_payload("live_floorcap")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"
    await asyncio.sleep(0.05)
    assert provider.accepted == [("default", "live_floorcap")]
    assert provider.voices["live_floorcap"].started
    assert service.active_calls() == 1

    await wait_call(service, "live_floorcap")
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed >= cap
    control = provider.controls["live_floorcap"]
    assert control.hang_ups == 1
    assert control.transfer_calls == 0
    await service.aclose()


async def test_wrap_up_instruction_fires_once_before_cap() -> None:
    """The wrap-up nudge lands inside the window; the cap still ends the call."""
    cap = 0.4
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=cap,
        phone_min_viable_call_seconds=0.0,
        phone_wrap_up_seconds=0.1,
    )
    started = asyncio.get_running_loop().time()
    body = incoming_payload("live_wrap")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_wrap"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.05)
    assert voice.instructions == []  # the window has not opened yet

    deadline = started + cap
    while not voice.instructions:
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    assert voice.instructions == [WRAP_UP_INSTRUCTION]

    await wait_call(service, "live_wrap")
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed >= cap  # the hard cap still wins; wrap-up never extends it
    assert provider.controls["live_wrap"].hang_ups == 1
    assert voice.instructions == [WRAP_UP_INSTRUCTION]  # still exactly once
    await service.aclose()


async def test_wrap_up_instruction_after_greeting_when_window_exceeds_cap() -> None:
    """A window larger than the budget fires right after the greeting."""
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=0.3,
        phone_min_viable_call_seconds=0.0,
        phone_wrap_up_seconds=60.0,
    )
    body = incoming_payload("live_wide")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_wide"]
    assert voice.instructions == []  # waiting on the greeting
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.05)
    assert voice.instructions == [WRAP_UP_INSTRUCTION]
    assert len(voice.greetings) == 1
    await wait_call(service, "live_wide")
    await service.aclose()


async def test_wrap_up_still_fires_when_no_session_started_ever_arrives() -> None:
    """A missing hello must not swallow the goodbye.

    The wrap-up waits for the greeting so it never lands first. If the session
    never reports `session.started` no greeting is sent at all, so an unbounded
    wait would hold the wrap-up until the hard cap and cut the call off with no
    goodbye. The wait is bounded instead.
    """
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=3.0,
        phone_min_viable_call_seconds=0.0,
        phone_wrap_up_seconds=60.0,  # window larger than the budget: fires at once
        phone_stalled_log_seconds=0.1,
    )
    body = incoming_payload("live_nostart")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_nostart"]
    # No `session.started`, ever: the greeting gate can never open.
    deadline = asyncio.get_running_loop().time() + 2.0
    while not voice.instructions:
        assert asyncio.get_running_loop().time() < deadline, "wrap-up never fired"
        await asyncio.sleep(0.01)
    assert voice.instructions == [WRAP_UP_INSTRUCTION]
    assert voice.greetings == []  # nothing greeted, and the wrap-up still went out
    service._closing = True
    await service.aclose()


async def test_wrap_up_disabled_when_zero() -> None:
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=0.1,
        phone_min_viable_call_seconds=0.0,
        phone_wrap_up_seconds=0,
    )
    body = incoming_payload("live_nowrap")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.03)
    provider.voices["live_nowrap"].queue.put_nowait(SessionEvent(kind="started"))
    await wait_call(service, "live_nowrap")

    assert provider.voices["live_nowrap"].instructions == []
    assert provider.controls["live_nowrap"].hang_ups == 1
    await service.aclose()


def _count_tool_returns(messages: list) -> int:
    return sum(isinstance(part, ToolReturnPart) for message in messages for part in message.parts)


async def test_full_call_reports_complete_intake_and_calendar_ref(tmp_path) -> None:
    """A scripted booking call ends with a complete intake and a calendar ref."""
    calendar_path = tmp_path / "calendar.jsonl"
    report_path = tmp_path / "reports.jsonl"
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        work_calendar_path=calendar_path,
        call_report_path=report_path,
    )

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        tool_returns = _count_tool_returns(messages)
        if tool_returns == 0:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="update_call_intake",
                        tool_call_id="t1",
                        args={
                            "caller_name": "Dana",
                            "callback_phone": "555 0100",
                            "service_address": "1 Main St",
                            "issue_summary": "AC not cooling",
                        },
                    )
                ]
            )
        if tool_returns == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="request_appointment",
                        tool_call_id="t2",
                        args={"preferred_window": "tomorrow morning"},
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="All set, goodbye.")])

    service._agent.model = FunctionModel(model_fn)
    body = incoming_payload("live_full")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_full"]
    await voice.queue.put(TranscriptEvent(role="user", text="AC out, Dana, 1 Main St."))
    await voice.queue.put(DelegationRequestEvent(delegation_id="d1"))
    await asyncio.sleep(1.2)  # settle + three model turns (two of them tool calls)
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_full")

    (request,) = [json.loads(line) for line in calendar_path.read_text().splitlines()]
    assert request["caller_name"] == "Dana"
    assert request["preferred_window"] == "tomorrow morning"
    (report,) = [json.loads(line) for line in report_path.read_text().splitlines()]
    assert report["end_reason"] == "remote"
    assert report["missing_for_booking"] == []
    assert report["appointment_calendar_ref"] == request["request_id"]
    assert report["intake"]["appointment"]["status"] == "pending_confirmation"
    await service.aclose()


async def test_incomplete_intake_report_lists_missing_fields_and_message(tmp_path) -> None:
    """A message-taking call reports the fields still missing for booking."""
    report_path = tmp_path / "reports.jsonl"
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        call_report_path=report_path,
    )

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        tool_returns = _count_tool_returns(messages)
        if tool_returns == 0:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="update_call_intake",
                        tool_call_id="t1",
                        args={"caller_name": "Dana"},
                    )
                ]
            )
        if tool_returns == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="leave_message_for_staff",
                        tool_call_id="t2",
                        args={"message": "Please call Dana back about the quote."},
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="Goodbye.")])

    service._agent.model = FunctionModel(model_fn)
    body = incoming_payload("live_incomplete")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_incomplete"]
    await voice.queue.put(TranscriptEvent(role="user", text="Dana here, take a message."))
    await voice.queue.put(DelegationRequestEvent(delegation_id="d1"))
    await asyncio.sleep(1.2)
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_incomplete")

    (report,) = [json.loads(line) for line in report_path.read_text().splitlines()]
    assert report["missing_for_booking"] == [
        "callback_phone",
        "service_address",
        "issue_summary",
    ]
    assert report["appointment_calendar_ref"] is None
    assert report["intake"]["message_for_staff"] == "Please call Dana back about the quote."
    await service.aclose()


async def test_no_session_start_watchdog_hangs_up(caplog) -> None:
    import logging

    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_no_session_start_seconds=0.2,
    )
    with caplog.at_level(logging.INFO):
        body = incoming_payload("live_stall")
        result = await service.receive_webhook(body, sign(body))
        assert result.status == "accepted"
        await wait_call(service, "live_stall")

    control = provider.controls["live_stall"]
    voice = provider.voices["live_stall"]
    assert control.hang_ups == 1  # stalled session is hung up by us
    assert voice.closed
    assert voice.greetings == []  # no session.started, no greeting nudge
    assert "reason=no_session_start" in caplog.text
    assert "No session.started within" in caplog.text


async def test_session_start_before_deadline_keeps_call_alive() -> None:
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_no_session_start_seconds=0.5,
    )
    body = incoming_payload("live_ontime")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_ontime"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.7)  # past the watchdog deadline
    assert service.active_calls() == 1  # healthy start: call must still run

    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_ontime")
    assert provider.controls["live_ontime"].hang_ups == 0  # remote-ended


async def test_no_session_start_watchdog_disabled() -> None:
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_no_session_start_seconds=0.0,
    )
    body = incoming_payload("live_nowd")
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"

    await asyncio.sleep(0.3)  # no started event; watchdog off
    assert service.active_calls() == 1

    voice = provider.voices["live_nowd"]
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_nowd")
    assert provider.controls["live_nowd"].hang_ups == 0


async def test_stalled_progress_logs_once_but_call_continues(caplog) -> None:
    import logging

    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_stalled_log_seconds=0.2,
    )
    with caplog.at_level(logging.WARNING):
        body = incoming_payload("live_quiet")
        result = await service.receive_webhook(body, sign(body))
        assert result.status == "accepted"

        await asyncio.sleep(0.05)
        voice = provider.voices["live_quiet"]
        await voice.queue.put(SessionEvent(kind="started"))
        await asyncio.sleep(0.5)
        assert service.active_calls() == 1  # log-only: call must NOT be ended

        await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
        await wait_call(service, "live_quiet")

    assert provider.controls["live_quiet"].hang_ups == 0
    assert sum("No voice progress" in r.message for r in caplog.records) == 1


async def test_stalled_progress_silent_when_progress_arrives(caplog) -> None:
    import logging

    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_stalled_log_seconds=0.3,
    )
    with caplog.at_level(logging.WARNING):
        body = incoming_payload("live_lively")
        result = await service.receive_webhook(body, sign(body))
        assert result.status == "accepted"

        await asyncio.sleep(0.05)
        voice = provider.voices["live_lively"]
        await voice.queue.put(SessionEvent(kind="started"))
        await voice.queue.put(TranscriptEvent(role="user", text="hello"))
        await asyncio.sleep(0.6)

        await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
        await wait_call(service, "live_lively")

    assert not any("No voice progress" in r.message for r in caplog.records)



async def test_recording_notice_plays_before_the_greeting(tmp_path) -> None:
    """The notice is a clip of its own, inside the recording, before the greeting."""
    greeting = tmp_path / "greeting.pcm"
    greeting.write_bytes(b"\x01\x02" * 2400)  # 0.1 s of PCM16
    notice = tmp_path / "notice.pcm"
    notice.write_bytes(b"\x03\x04" * 4800)  # 0.2 s of PCM16
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_greeting_fixture_file=str(greeting),
        recording_enabled=True,
        recording_notice_file=str(notice),
    )
    body = incoming_payload("live_notice")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_notice"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    # The notice goes first and the greeting waits for it.
    assert len(voice.fixture_plays) == 1
    audio_b64, event_id = voice.fixture_plays[0]
    assert event_id == "notice_live_notice"
    assert base64.b64decode(audio_b64) == notice.read_bytes()

    await voice.queue.put(SessionEvent(kind="fixture_played"))
    await asyncio.sleep(0.2)

    assert len(voice.fixture_plays) == 2
    greeting_b64, greeting_event = voice.fixture_plays[1]
    assert greeting_event == "greeting_live_notice"
    assert base64.b64decode(greeting_b64) == greeting.read_bytes()

    await voice.queue.put(SessionEvent(kind="fixture_played"))
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_notice")


async def test_no_notice_plays_while_recording_is_off(tmp_path) -> None:
    greeting = tmp_path / "greeting.pcm"
    greeting.write_bytes(b"\x01\x02" * 2400)
    notice = tmp_path / "notice.pcm"
    notice.write_bytes(b"\x03\x04" * 4800)
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_greeting_fixture_file=str(greeting),
        recording_notice_file=str(notice),
    )
    body = incoming_payload("live_nonotice")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_nonotice"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert [event for _clip, event in voice.fixture_plays] == ["greeting_live_nonotice"]
    await voice.queue.put(SessionEvent(kind="fixture_played"))
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_nonotice")


async def test_a_missing_notice_clip_still_greets(tmp_path) -> None:
    greeting = tmp_path / "greeting.pcm"
    greeting.write_bytes(b"\x01\x02" * 2400)
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_greeting_fixture_file=str(greeting),
        recording_enabled=True,
        recording_notice_file=str(tmp_path / "missing.pcm"),
    )
    body = incoming_payload("live_notice_missing")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_notice_missing"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert [event for _clip, event in voice.fixture_plays] == ["greeting_live_notice_missing"]
    await voice.queue.put(SessionEvent(kind="fixture_played"))
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_notice_missing")


async def test_a_failed_hang_up_still_closes_and_reports(caplog) -> None:
    """The worst moment to lose the report is when the line may still be up."""
    caplog.set_level("INFO")
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_max_call_seconds=0.3,
        phone_min_viable_call_seconds=0.0,
    )

    async def hang_up_raises(self) -> None:
        self.hang_ups += 1
        raise OSError("carrier refused")

    original = FakeControl.hang_up
    FakeControl.hang_up = hang_up_raises
    try:
        body = incoming_payload("live_hangup_fail")
        await service.receive_webhook(body, sign(body))
        await wait_call(service, "live_hangup_fail")
    finally:
        FakeControl.hang_up = original

    voice = provider.voices["live_hangup_fail"]
    assert provider.controls["live_hangup_fail"].hang_ups == 1  # it was attempted
    assert voice.closed, "the sideband is still closed after a failed hang-up"
    messages = [r.getMessage() for r in caplog.records]
    assert any("Hang-up failed" in m for m in messages), messages
    assert any(m.startswith("Call live_hangup_fail ended") for m in messages), messages
    assert any(m.startswith("Phone call ended") for m in messages), messages
    assert service.active_calls() == 0


async def test_a_failed_fallback_hang_up_is_retried_once_at_teardown(caplog) -> None:
    """A line left off the hook bills. One failed hang-up must not be the end of it."""
    caplog.set_level("INFO")
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    attempts: list[int] = []

    async def hang_up_first_time_raises(self) -> None:
        self.hang_ups += 1
        attempts.append(self.hang_ups)
        if self.hang_ups == 1:
            raise OSError("carrier refused")

    original = FakeControl.hang_up
    FakeControl.hang_up = hang_up_first_time_raises
    try:
        service._provider.attach = lambda tenant, session_id: (_ for _ in ()).throw(
            OSError("sideband unavailable")
        )
        body = incoming_payload("live_retry_hangup")
        await service.receive_webhook(body, sign(body))
        await wait_call(service, "live_retry_hangup")
    finally:
        FakeControl.hang_up = original

    control = provider.controls["live_retry_hangup"]
    assert control.hang_ups == 2, "the hang-up was retried once after it failed"
    messages = [r.getMessage() for r in caplog.records]
    assert any("Fallback hang-up failed" in m for m in messages), messages
    assert service.active_calls() == 0


async def test_a_shop_greeting_without_the_disclosure_never_reaches_the_caller() -> None:
    tenant = make_tenant("default", greeting="Thanks for calling! How can I help?")
    service, provider = make_service([tenant], default_tenant_id="default")
    body = incoming_payload("live_greeting_disclosure")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_greeting_disclosure"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert len(voice.greetings) == 1
    said, _ = voice.greetings[0]
    assert "virtual assistant" in said
    assert "How can I help?" not in said
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_greeting_disclosure")


async def test_the_notice_plays_even_when_no_greeting_clip_is_configured(tmp_path) -> None:
    """Recording without the notice is a caller recorded in silence."""
    notice = tmp_path / "notice.pcm"
    notice.write_bytes(b"\x03\x04" * 4800)  # 0.2 s of PCM16
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        recording_enabled=True,
        recording_notice_file=str(notice),
        # No greeting fixture: the model greeting follows the notice.
    )
    body = incoming_payload("live_notice_only")
    assert (await service.receive_webhook(body, sign(body))).status == "accepted"

    await asyncio.sleep(0.05)
    voice = provider.voices["live_notice_only"]
    await voice.queue.put(SessionEvent(kind="started"))
    await asyncio.sleep(0.1)

    assert [event for _clip, event in voice.fixture_plays] == ["notice_live_notice_only"]
    assert voice.greetings == []  # the greeting waits for the notice to finish
    await voice.queue.put(SessionEvent(kind="fixture_played"))
    await asyncio.sleep(0.2)
    assert len(voice.greetings) == 1
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_notice_only")


async def test_a_transfer_that_raises_still_releases_the_line(caplog) -> None:
    """A failed transfer must not be the reason a call is left off the hook."""
    caplog.set_level("INFO")
    tenant = make_tenant("default", transfer_target_uri="tel:+15555550100")
    service, provider = make_service([tenant], default_tenant_id="default")

    async def transfer_raises(self):
        self.transfer_calls += 1
        raise OSError("carrier refused")

    original = FakeControl.transfer_now
    FakeControl.transfer_now = transfer_raises
    try:
        service._provider.attach = lambda tenant, session_id: (_ for _ in ()).throw(
            OSError("sideband unavailable")
        )
        body = incoming_payload("live_transfer_raises")
        await service.receive_webhook(body, sign(body))
        await wait_call(service, "live_transfer_raises")
    finally:
        FakeControl.transfer_now = original

    control = provider.controls["live_transfer_raises"]
    assert control.transfer_calls == 1  # it was attempted
    assert control.hang_ups == 1, "the line was released after the transfer failed"
    messages = [r.getMessage() for r in caplog.records]
    assert any("Fallback transfer failed" in m for m in messages), messages
    assert service.active_calls() == 0


async def test_a_call_that_never_greets_says_so_in_the_log(caplog) -> None:
    """If session.started never arrives, the silence must not pass unreported."""
    caplog.set_level("INFO")
    service, provider = make_service(
        [make_tenant("default")],
        default_tenant_id="default",
        phone_stalled_log_seconds=0.2,
        phone_max_call_seconds=2.0,
        phone_min_viable_call_seconds=0.0,
    )
    body = incoming_payload("live_no_greeting")
    await service.receive_webhook(body, sign(body))
    await asyncio.sleep(0.05)
    voice = provider.voices["live_no_greeting"]
    # A server event arrives, so the session is alive, but never `started`.
    await voice.queue.put(TranscriptEvent(role="user", text="Hello?"))
    await asyncio.sleep(0.5)

    warnings = [r.getMessage() for r in caplog.records if "No greeting went out" in r.getMessage()]
    assert warnings, [r.getMessage() for r in caplog.records]
    assert voice.greetings == []  # nothing was said, which is the point

    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, "live_no_greeting")
