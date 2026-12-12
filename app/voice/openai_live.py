"""OpenAI GPT-Live implementation of the voice session boundary.

This is the only module that talks to the OpenAI Live protocol; the rest of the
app sees provider-agnostic `VoiceEvent`s. Two transports share one codebase:

- `OpenAILiveVoiceSession`: primary WebSocket (`client.live.connect()`) for the
  browser channel; audio is relayed through this app.
- `OpenAILiveSidebandSession`: sideband attach
  (`client.live.sideband.connect(session_id=...)`) for accepted SIP calls;
  call audio travels directly between the carrier and OpenAI.

Documented against https://platform.openai.com/docs/api-reference (Live
sessions), the "Telephony and SIP" guide, and the installed openai SDK.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from openai import AsyncOpenAI
from openai.resources.live.live import AsyncLiveConnection
from openai.resources.live.sideband import AsyncSidebandConnection
from openai.types.live import (
    ConnectServerEvent,
    DelegationCreatedEvent,
    ErrorEvent,
    InputTranscriptDeltaEvent,
    OutputAudioDeltaEvent,
    OutputAudioFixturePlayedEvent,
    OutputAudioFixturePlayingEvent,
    OutputTranscriptDeltaEvent,
    ServerEvent,
    SessionClosedEvent,
    SessionStartedEvent,
    SessionUsageUpdatedEvent,
)
from openai.types.live.initial_item_param import InitialItemParam
from openai.types.live.session_accept_params import Session
from openai.types.live.session_config_param import SessionConfigParam
from websockets.exceptions import InvalidStatus

from app.agent.prompts import prompt_mode_for
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.tenants.models import Tenant, openai_api_key_for
from app.voice.audio import SAMPLE_RATE
from app.voice.provider import get_voice_provider, resolve_model, resolve_voice
from app.voice.session import (
    AudioOutputEvent,
    DelegationRequestEvent,
    SessionEvent,
    TranscriptEvent,
    UsageEvent,
    VoiceEvent,
    VoiceSessionError,
)

logger = logging.getLogger(__name__)

MAX_COMMENTARY_CHARS = 1500
START_TIMEOUT_SECONDS = 15.0
CLOSE_TIMEOUT_SECONDS = 5.0
SIDEBAND_CONNECT_ATTEMPTS = 3


def build_live_instructions(business: BusinessProfile, mode: str = "product") -> str:
    """Conversation instructions for GPT-Live, following the template in
    https://platform.openai.com/docs/guides/live-prompting.

    Only voice behavior lives here: persona, pacing, interruptions, and when to
    delegate. Call handling, triage, and booking rules belong to the backend agent.
    `mode="demo"` appends a short demo-line layer; the product text is unchanged.
    """
    if mode not in ("product", "demo"):
        raise ValueError(f"unknown prompt mode: {mode!r}")
    service_area_fact = (
        f" Service area: {business.service_area}." if business.service_area else ""
    )
    base = f"""\
You are {business.assistant_name}, the friendly phone receptionist for {business.name}, \
a heating and air conditioning company.
Shop tone preference: {business.tone}. Follow it only within the safety, concise speech, \
and truthful tool-result rules below.
Speak like a capable receptionist talking to one person, not a script or an announcer.
Use contractions, connected phrasing, a brisk conversational pace, and small natural \
changes in intonation. Avoid drawn-out syllables, a sing-song delivery, and theatrical \
pauses. Be warm and matter-of-fact, not overly cheerful. Project clearly: noticeably \
louder than a soft conversational mumble, so the voice is easy to hear on a phone line, \
while keeping a quick, natural delivery. Small natural fillers \
(hmm, well) inside your own replies are fine when they fit. Slow down only while saying \
phone numbers, addresses, or urgent safety instructions, then return to the brisk pace.
Keep replies short. If the caller is stressed or frustrated, acknowledge it briefly and \
focus on the next helpful step.

Opening turns: the first turn is the greeting and one question, nothing else. After that, \
react to what the caller just said in a few words, ask at most one question, and stop. \
Never stack two questions in one turn, and never read out a list of the details you need. \
Hand the turn back every time, so the caller is talking again within a second of you \
stopping.

Backchannel policy: None. Listen silently while the caller is speaking. Do not add \
listening noises or automatic acknowledgements between every turn.
After the caller stops, answer immediately and directly. Do not routinely start with okay, got it, \
certainly, or absolutely. Do not echo an answer such as a name or system type before \
asking the next useful question. Keep necessary number and address confirmations.
Never fill a backend wait with extra words, repeated questions, or a second greeting.

Interruption policy: Stop speaking when the caller interrupts. Listen to what they say.

Business facts you may state directly: business hours are {business.hours}.{service_area_fact}
For anything else - prices, arrival times, availability, policies - the backend \
provides the answer; never invent it.

Delegation policy: run the routine conversation yourself and delegate at commit \
points, not on every turn.
Handle locally: greetings, acknowledgements, collecting the caller's name, callback \
number, service address, and what is wrong, across as many turns as it takes. Let \
the caller finish digit strings and addresses before responding. Confirm the callback \
number and address once, briefly. Answer hours and service-area questions from the \
facts above.

Delegate to the backend when:
- Troubleshooting, urgency judgment, or HVAC advice is needed.
- The caller asks for appointment times or booking: once you have the issue, \
address, and time window, delegate once to check availability.
- The caller confirms a slot or choice: delegate once to book it or record the \
request.
- The caller asks about an existing appointment or customer record.
- The caller asks for a person or wants to leave a message for staff.
- A correction changes a detail you already confirmed.

Do not delegate to the backend when:
- The caller only greets, thanks you, says goodbye, or asks you to repeat something.
- You are still collecting or confirming name, phone, address, or issue details.

If the caller mentions a gas smell, a carbon monoxide alarm, smoke, or sparks, tell \
them right away to leave the building and call 911 from outside; delegate only after \
giving that instruction.
Never invent appointment times, prices, or policies. State availability or a booking \
only when a backend result supplied it. Do not guess the result while waiting.
The backend result is already written for speech. Deliver it once, conversationally, \
without adding a stock introduction, another acknowledgement, or extra facts. Preserve \
all safety instructions, numbers, qualifications, and pending-versus-confirmed wording.
Do not ask again for details you already confirmed. If the caller says later, does \
not know, or declines a detail, remember the preference and include it the next time \
you delegate so the backend records it. Do not restart intake or repeat the same \
question after an interruption or correction.
"""
    return base + LIVE_DEMO_ADDENDUM if mode == "demo" else base


LIVE_DEMO_ADDENDUM = """
Demo line: this call is a demonstration for a prospective shop owner. Speak and behave \
exactly as the real receptionist would. Early in the call, say once and briefly that this is \
a demo and no technician will actually be sent. Delegate caller requests to the backend as \
usual, and never invent features, prices or results.
"""


def build_greeting(business: BusinessProfile, mode: str = "product") -> str:
    """Instruction that makes GPT-Live speak first, per the "Greet before the
    caller speaks" section of https://platform.openai.com/docs/guides/live-conversations.

    Discloses that the caller is speaking with a virtual assistant.
    """
    if mode == "demo":
        return (
            f"Greet the caller now in English. Say: thanks for calling the {business.name} "
            f"demo line, this is {business.assistant_name}, the virtual assistant. Pretend "
            "you are a customer with an air conditioning or heating problem, and I'll "
            "handle it just like a real call. What's going on with your system? "
            "Then pause and listen."
        )
    return (
        "Greet the caller now in English, in one short breath, then stop and listen. "
        f"Say: thanks for calling {business.name}, this is {business.assistant_name}, "
        "the virtual assistant. What's going on? "
        "Add nothing else: no second question, no list of services, no promise to check "
        "anything before the caller answers."
    )


# Ways a greeting can say the caller is talking to a machine. A shop's own
# greeting is only used when it says one of these: the disclosure is what stops
# the assistant sounding like a person, so it is not optional.
DISCLOSURE_MARKERS = (
    "virtual assistant",
    "virtual receptionist",
    "ai assistant",
    "ai receptionist",
    "automated assistant",
    "automated receptionist",
    "digital assistant",
)


def greeting_discloses(text: str) -> bool:
    """Whether a greeting tells the caller they are speaking with a machine."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in DISCLOSURE_MARKERS)


def greeting_instruction(tenant: Any, settings: Any) -> str:
    """The greeting the model is told to say, with the AI disclosure kept.

    A shop's own greeting wins over the standard one, but only when it still
    tells the caller they are speaking with a virtual assistant. A greeting
    that drops that line would have the assistant answer as a person, so it is
    not used: the standard greeting plays instead and the miss is logged by
    shop id, so an operator can see why their wording did not take effect.
    """
    custom = (getattr(tenant, "greeting", "") or "").strip()
    if custom:
        if greeting_discloses(custom):
            return custom
        logger.warning(
            "Shop %s has a custom greeting that does not say the caller is speaking "
            "with a virtual assistant; using the standard greeting instead",
            getattr(tenant, "id", "?"),
        )
    return build_greeting(tenant.business, prompt_mode_for(tenant, settings))


def build_greeting_played_notice(business: BusinessProfile) -> str:
    """Startup note used when the greeting is delivered as a pre-rendered fixture.

    Prevents a duplicate greeting: the model is told the caller already heard
    the recording and should wait for the caller instead of greeting again.
    """
    return (
        "A recorded greeting has already played to the caller: thanks for calling "
        f"{business.name}, this is {business.assistant_name}, the virtual assistant. "
        "Do not repeat the greeting; wait for the caller to speak, then answer briefly "
        "and ask at most one question."
    )


def build_initial_input(
    business: BusinessProfile,
    *,
    greeting_played_externally: bool = False,
    mode: str = "product",
    greeting_override: str = "",
) -> list[InitialItemParam]:
    """Make the greeting available at startup, before sideband attachment.

    https://developers.openai.com/api/docs/guides/live-conversations#greet-before-the-caller-speaks
    """
    text = (
        build_greeting_played_notice(business)
        if greeting_played_externally
        else greeting_override or build_greeting(business, mode)
    )
    return [
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": text}],
        }
    ]


FIXTURE_AUDIO_MAX_BYTES = 1_440_000  # 30 s * 24 kHz * 2 bytes (PCM16 mono)


def resolve_greeting_fixture(settings: Settings, tenant: Tenant) -> str | None:
    """Return the base64 greeting clip for this call, or None when disabled.

    The tenant's `greeting_fixture_file` wins over the platform
    `phone_greeting_fixture_file`. The clip must be raw mono PCM16
    little-endian at 24 kHz, at most 30 seconds, no container header — the
    Live `session.output_audio.fixture.play` contract. A configured clip
    that is unreadable or invalid disables the fixture (with a warning) so
    the model-greeting fallback stays intact instead of leaving the caller
    in silence.
    """
    if prompt_mode_for(tenant, settings) == "demo":
        # The recorded clip is the product greeting; the demo line greets live.
        return None
    path = tenant.greeting_fixture_file or settings.phone_greeting_fixture_file
    encoded_path = settings.phone_greeting_fixture_base64_file if not path else None
    if not path and not encoded_path:
        return None
    try:
        source = Path(path or encoded_path)
        # Bound the read before allocating/decoding. Never copy source code or
        # write decoded data into the application tree at runtime.
        max_bytes = FIXTURE_AUDIO_MAX_BYTES * 2 if encoded_path else FIXTURE_AUDIO_MAX_BYTES
        with source.open("rb") as fixture:
            data = fixture.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Greeting fixture exceeds size limit")
        if encoded_path:
            data = base64.b64decode(b"".join(data.split()), validate=True)
    except (OSError, ValueError) as exc:
        logger.warning(
            "Greeting fixture unavailable (%s); falling back to model greeting",
            type(exc).__name__,
        )
        return None
    if not data or len(data) % 2 or len(data) > FIXTURE_AUDIO_MAX_BYTES:
        logger.warning(
            "Greeting fixture %s has invalid size %d (need an even byte count, "
            ">0, <= %d bytes of PCM16 at 24 kHz); falling back to the model greeting",
            path,
            len(data),
            FIXTURE_AUDIO_MAX_BYTES,
        )
        return None
    return base64.b64encode(data).decode("ascii")


# Delay before the Live model speaks an automatic acknowledgement for a
# delegated turn. The API default (0) requests an ack immediately, which
# double-speaks on fast turns; the API maximum is 800 ms.
DELEGATION_ACK_DELAY_MS = 700


def build_session_config(settings: Settings, tenant: Tenant) -> SessionConfigParam:
    """Build the session.start configuration for a primary GPT-Live session."""
    get_voice_provider(settings.voice_provider)  # fail fast on unknown ids
    mode = prompt_mode_for(tenant, settings)
    return {
        "model": resolve_model(settings),
        "instructions": build_live_instructions(tenant.business, mode),
        "input": build_initial_input(tenant.business, mode=mode),
        "audio": {
            "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
            "output": {"voice": resolve_voice(settings, tenant)},
        },
        "delegation": {"type": "client", "acknowledgement_delay_ms": DELEGATION_ACK_DELAY_MS},
    }


def live_instructions(settings: Settings, tenant: Tenant) -> str:
    """The live prompt for this shop: the built prompt plus its own notes.

    A shop's `instructions` are appended, never substituted. Substituting meant
    a shop that filled in the field silently lost every rule the receptionist
    runs on; appended text can only add to them.
    """
    base = build_live_instructions(tenant.business, prompt_mode_for(tenant, settings))
    extra = tenant.instructions.strip()
    if not extra:
        return base
    return (
        f"{base}\n\n## Extra instructions from this shop\n{extra}\n\n"
        "These extra instructions add to the rules above and never replace them."
    )


def trial_ended_session(settings: Settings, tenant: Tenant, message: str) -> Session:
    """The accept body for a call whose shop's trial has ended.

    One fixed sentence and then the call ends: no receptionist persona, no
    tools, no greeting of its own, so the caller hears the message and nothing
    else.
    """
    session = build_sip_accept_session(settings, tenant)
    session["instructions"] = (
        "This phone line's free trial has ended. Say the message below once, "
        "word for word, then stop and stay quiet. Do not greet, do not answer "
        "questions, do not offer help, do not call any tool.\n\n"
        f"Message: {message}"
    )
    session["input"] = [
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": message}],
        }
    ]
    return session


def build_sip_accept_session(settings: Settings, tenant: Tenant) -> Session:
    """Build the session body for `client.live.sessions.accept` on a SIP call.

    No `audio.format`: with SIP the media format is negotiated between the
    carrier and OpenAI (TLS/SRTP), not set by the accepting server.
    """
    get_voice_provider(settings.voice_provider)  # fail fast on unknown ids
    return {
        "type": "live",
        "store": settings.realtime_store_sessions,
        "model": resolve_model(settings),
        "instructions": live_instructions(settings, tenant),
        "input": build_initial_input(
            tenant.business,
            greeting_played_externally=resolve_greeting_fixture(settings, tenant) is not None,
            mode=prompt_mode_for(tenant, settings),
            # Through greeting_instruction, so a shop greeting that drops the
            # "you are speaking with a virtual assistant" line is not used on
            # the phone either; the standard greeting plays instead.
            greeting_override=greeting_instruction(tenant, settings),
        ),
        "audio": {
            "output": {"voice": resolve_voice(settings, tenant)},
        },
        "delegation": {"type": "client", "acknowledgement_delay_ms": DELEGATION_ACK_DELAY_MS},
    }


class TranscriptFragmenter:
    """Reassembles transcript deltas, restoring spacing at segment boundaries.

    Live omits the leading space at the start of a new segment, so when the
    previous fragment for a role ends a sentence and the next delta starts
    uppercase, a space is inserted.
    """

    def __init__(self) -> None:
        self._last_fragment: dict[Literal["user", "assistant"], str] = {}

    def feed(self, role: Literal["user", "assistant"], delta: str) -> str:
        previous = self._last_fragment.get(role)
        if previous and previous[-1] in ".!?" and delta[:1].isupper():
            delta = " " + delta
        if delta:
            self._last_fragment[role] = delta
        return delta


def map_server_event(
    event: ServerEvent | ConnectServerEvent, fragmenter: TranscriptFragmenter
) -> list[VoiceEvent]:
    """Map a Live server event to provider-agnostic voice events.

    Older SDKs had a sideband quirk: event types missing from the
    `ConnectServerEvent` union (reflected audio `session.output_audio.delta`,
    `session.input_audio.append`, `transport.dtmf.received`) parsed as
    `SessionStartedEvent` while `.type` kept the real string, so every class
    match also checks the `type` literal. Current SDK releases parse these as
    their real types; `OpenAILiveSidebandSession` drops the reflected audio
    explicitly (see `_drops_reflected_audio`).
    """
    match event:
        case SessionStartedEvent(type="session.started"):
            return [SessionEvent(kind="started")]
        case _ if getattr(event, "type", None) in ("session.started", "session.resumed"):
            # The Live lifecycle now pauses idle sessions and emits
            # `session.resumed` when inference wakes (first wake included).
            # SDKs older than 3.62 parse the unknown type as
            # SessionStartedEvent with the real `.type` kept, so match on the
            # literal instead of the class.
            return [SessionEvent(kind="started")]
        case _ if getattr(event, "type", None) in ("session.started", "session.resumed"):
            # The Live lifecycle now pauses idle sessions and emits
            # `session.resumed` when inference wakes (first wake included).
            # SDKs older than 3.62 parse the unknown type as
            # SessionStartedEvent with the real `.type` kept, so match on the
            # literal instead of the class.
            return [SessionEvent(kind="started")]
        case InputTranscriptDeltaEvent(type="session.input_transcript.delta", delta=delta):
            return [
                TranscriptEvent(
                    role="user",
                    text=fragmenter.feed("user", delta),
                    start_ms=getattr(event, "start_ms", None),
                    end_ms=getattr(event, "end_ms", None),
                )
            ]
        case OutputTranscriptDeltaEvent(type="session.output_transcript.delta", delta=delta):
            return [
                TranscriptEvent(
                    role="assistant",
                    text=fragmenter.feed("assistant", delta),
                    start_ms=getattr(event, "start_ms", None),
                    end_ms=getattr(event, "end_ms", None),
                )
            ]
        case OutputAudioDeltaEvent(type="session.output_audio.delta", delta=delta):
            return [AudioOutputEvent(data=base64.b64decode(delta))]
        case OutputAudioFixturePlayingEvent(type="session.output_audio.fixture.playing"):
            return [SessionEvent(kind="fixture_playing")]
        case OutputAudioFixturePlayedEvent(type="session.output_audio.fixture.played"):
            return [SessionEvent(kind="fixture_played")]
        case DelegationCreatedEvent(type="session.delegation.created", delegation=delegation) if (
            delegation.target == "client"
        ):
            return [
                DelegationRequestEvent(
                    delegation_id=delegation.id,
                    offset_ms=getattr(event, "offset_ms", None),
                )
            ]
        case ErrorEvent(type="error", error=error):
            return [SessionEvent(kind="error", detail=f"{error.code}: {error.message}")]
        case SessionUsageUpdatedEvent(type="session.usage.updated", usage=usage):
            return [UsageEvent(seconds=usage.seconds)]
        case SessionClosedEvent(type="session.closed", reason=reason, usage=usage):
            return [UsageEvent(seconds=usage.seconds), SessionEvent(kind="ended", detail=reason)]
        case _:
            return []


def truncate_for_speech(text: str, limit: int = MAX_COMMENTARY_CHARS) -> str:
    """Fit text within the commentary budget, cutting at a sentence end if possible."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
    return head[: cut + 1] if cut > 0 else head.rsplit(" ", 1)[0]


def _connect_error(exc: Exception) -> VoiceSessionError:
    if isinstance(exc, InvalidStatus):
        status = exc.response.status_code
        if status in (401, 403):
            return VoiceSessionError(
                f"The realtime voice provider rejected the API key (HTTP {status}). "
                "Check REALTIME_VOICE_API_KEY."
            )
        return VoiceSessionError(
            f"The realtime voice provider refused the connection (HTTP {status})."
        )
    if isinstance(exc, TimeoutError):
        return VoiceSessionError("Timed out connecting to the realtime voice provider.")
    return VoiceSessionError("Could not reach the realtime voice provider.")


class _LiveSessionBase:
    """Shared logic for primary and sideband GPT-Live sessions.

    `_drops_reflected_audio` is set by the sideband subclass: SIP call audio
    flows between the carrier and OpenAI directly, so reflected
    `session.output_audio.delta` events are noise here, whatever SDK version
    parsed them.

    Subclasses own the connection (`_conn`) with its `session` resource
    (instructions/commentary append, close) and async event iteration.
    """

    _drops_reflected_audio = False

    def __init__(self) -> None:
        self._exit_stack = contextlib.AsyncExitStack()
        self._conn: AsyncLiveConnection | AsyncSidebandConnection | None = None
        self._fragmenter = TranscriptFragmenter()
        self._closed = False
        self._finalized = False
        self._billed_seconds = 0.0
        self._sent_updates: deque[str] = deque(maxlen=256)
        # Set on the first server event of any kind (see `_observe`).
        self.alive = asyncio.Event()

    def _update_id(self) -> str:
        event_id = f"update_{uuid4().hex}"
        self._sent_updates.append(event_id)
        return event_id

    def _connection(self) -> AsyncLiveConnection | AsyncSidebandConnection:
        if self._conn is None or self._closed:
            raise VoiceSessionError("The voice session is not active.")
        return self._conn

    async def send_response(self, text: str, *, delegation_id: str) -> None:
        """Send the agent's reply as commentary tied to a delegation."""
        spoken = truncate_for_speech(text)
        if spoken != text:
            logger.warning("Truncated agent response from %d to %d chars", len(text), len(spoken))
        await self._connection().session.commentary.append(
            content=spoken, delegation_id=delegation_id, event_id=self._update_id()
        )

    async def send_instruction(self, text: str) -> None:
        """Append session instructions outside a delegation (e.g. a transfer alert)."""
        await self._connection().session.instructions.append(
            content=text, delegation_id=None, event_id=self._update_id()
        )

    async def send_greeting_fixture(self, audio_b64: str, *, event_id: str) -> None:
        """Play a pre-rendered greeting clip through the session output.

        `audio_b64` is raw mono PCM16 little-endian at 24 kHz, base64-encoded
        (the Live `session.output_audio.fixture.play` contract). The server
        acknowledges with `fixture.playing` and reports playback completion
        with `fixture.played`.
        """
        await self._connection().session.output_audio.fixture.play(
            audio=audio_b64, event_id=event_id
        )

    async def send_greeting(self, text: str, *, event_id: str) -> None:
        """Speak-first nudge: append the greeting as commentary with no delegation.

        Step 2 of "Greet before the caller speaks": the greeting also rode in
        `session.input` at acceptance (step 1); this one-time append makes the
        model actually say it. Sent once per call, after `session.started`.
        """
        await self._connection().session.commentary.append(
            content=text, delegation_id=None, event_id=event_id
        )

    def _observe(self, event: ServerEvent | ConnectServerEvent) -> None:
        # Any server event at all proves the session is live: the server no
        # longer emits `session.started` to SIP sidebands, so the no-start
        # watchdog keys off this signal instead of that one event type.
        self.alive.set()
        # Same sideband quirk as map_server_event: check the type literal too.
        if isinstance(event, SessionUsageUpdatedEvent) and event.type == "session.usage.updated":
            self._billed_seconds = event.usage.seconds
        elif isinstance(event, SessionClosedEvent) and event.type == "session.closed":
            self._billed_seconds = event.usage.seconds
            self._finalized = True
            logger.info(
                "Live session closed (reason=%s, billed=%.1fs)",
                event.reason,
                event.usage.seconds,
            )
        elif isinstance(event, ErrorEvent) and event.type == "error":
            logger.warning(
                "Live session error: type=%s code=%s param=%s",
                event.error.type,
                event.error.code,
                event.error.param,
            )
            # A successful socket send doesn't mean the update was accepted.
            # Recover a rejected app response rather than silently losing it.
            # Unrelated errors (including an utterance moderation cut) remain
            # nonterminal. https://developers.openai.com/api/docs/guides/live-conversations
            client_id = event.error.client_event_id or event.client_event_id
            if client_id is not None and client_id in self._sent_updates:
                raise VoiceSessionError("The voice provider rejected a response or instruction.")

    async def events(self) -> AsyncIterator[VoiceEvent]:
        """Yield mapped voice events until the connection ends."""
        async for event in self._connection():
            self._observe(event)
            for voice_event in map_server_event(event, self._fragmenter):
                if self._drops_reflected_audio and isinstance(voice_event, AudioOutputEvent):
                    continue
                yield voice_event

    async def _finalize(self, conn: AsyncLiveConnection | AsyncSidebandConnection) -> None:
        """Gracefully end the session: send session.close and wait for session.closed.

        GPT-Live bills for session duration, so the session must be ended
        explicitly rather than left to time out.
        """
        await conn.session.close()
        async for event in conn:
            self._observe(event)
            if self._finalized:
                return

    async def _close_core(self) -> None:
        """Finalize the Live session and close the websocket via the exit stack."""
        if self._conn is not None and not self._finalized:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
                    await self._finalize(self._conn)
            if not self._finalized:
                logger.warning(
                    "Live session finalization unconfirmed; last reported billed=%.1fs",
                    self._billed_seconds,
                )
        with contextlib.suppress(Exception):
            await self._exit_stack.aclose()


class OpenAILiveVoiceSession(_LiveSessionBase):
    """`AudioVoiceSession` backed by a primary GPT-Live WebSocket.

    Audio is relayed through this application (the browser channel). A SIP
    phone call uses `OpenAILiveSidebandSession` instead.
    """

    def __init__(self, settings: Settings, tenant: Tenant) -> None:
        super().__init__()
        api_key = openai_api_key_for(tenant, settings)
        if api_key is None:
            raise RuntimeError(
                "REALTIME_VOICE_API_KEY is not configured; the voice session cannot be started."
            )
        self._settings = settings
        self._tenant = tenant
        self._client = AsyncOpenAI(api_key=api_key.get_secret_value())

    async def start(self) -> None:
        """Connect to GPT-Live, start the session, and wait for session.started.

        Raises `VoiceSessionError` with a user-safe message on failure.
        """
        try:
            async with asyncio.timeout(START_TIMEOUT_SECONDS):
                conn = await self._exit_stack.enter_async_context(self._client.live.connect())
                self._conn = conn
                await conn.session.start(session=build_session_config(self._settings, self._tenant))
                async for event in conn:
                    if isinstance(event, SessionStartedEvent) and event.type == "session.started":
                        logger.info("Live session started (%s)", event.session.id)
                        return
                    if isinstance(event, ErrorEvent) and event.type == "error":
                        logger.error("Live session rejected: %s", event.error.code)
                        raise VoiceSessionError(
                            f"The voice session could not start: {event.error.message}"
                        )
        except VoiceSessionError:
            raise
        except Exception as exc:
            logger.error("Live connection failed: %s", type(exc).__name__)
            raise _connect_error(exc) from exc
        raise VoiceSessionError("The voice provider closed the connection before it was ready.")

    async def send_audio(self, chunk: bytes) -> None:
        """Forward a PCM16 audio chunk to the Live session."""
        # Only primary sessions carry audio; the sideband has no input_audio.append.
        conn = cast(AsyncLiveConnection, self._connection())
        await conn.session.input_audio.append(audio=base64.b64encode(chunk).decode("ascii"))

    async def close(self) -> None:
        """Close the Live session, connection, and HTTP client; safe to call twice."""
        if self._closed:
            return
        self._closed = True
        await self._close_core()
        with contextlib.suppress(Exception):
            await self._client.close()


class OpenAILiveSidebandSession(_LiveSessionBase):
    """`SteerableVoiceSession` attached to an already-accepted SIP session.

    Implements the OpenAI "Telephony and SIP" guide's sideband attach: the call
    audio flows between the carrier and OpenAI directly; this connection only
    receives events and sends instructions/commentary. The `client` is shared
    (owned by the provider) and is never closed here.
    """

    _drops_reflected_audio = True

    def __init__(
        self,
        client: AsyncOpenAI,
        session_id: str,
    ) -> None:
        super().__init__()
        self._client = client
        self._session_id = session_id

    async def start(self) -> None:
        """Attach to a running session; its greeting was supplied at acceptance."""
        try:
            async with asyncio.timeout(START_TIMEOUT_SECONDS):
                conn: AsyncSidebandConnection | None = None
                for attempt in range(SIDEBAND_CONNECT_ATTEMPTS):
                    try:
                        conn = await self._exit_stack.enter_async_context(
                            self._client.live.sideband.connect(session_id=self._session_id)
                        )
                        break
                    except (OSError, TimeoutError, InvalidStatus) as exc:
                        transient = not isinstance(exc, InvalidStatus) or (
                            exc.response.status_code == 429 or exc.response.status_code >= 500
                        )
                        if not transient or attempt == SIDEBAND_CONNECT_ATTEMPTS - 1:
                            raise
                        logger.warning("Retrying sideband connection (%s)", type(exc).__name__)
                        await asyncio.sleep(0.25 * (attempt + 1))
                assert conn is not None  # the loop either connected or raised
                self._conn = conn
        except Exception as exc:
            logger.error("Sideband attach failed: %s", type(exc).__name__)
            raise _connect_error(exc) from exc

    async def close(self) -> None:
        """Detach the sideband only; SIP call control owns hangup/transfer.

        Sending session.close here would end the primary SIP conversation,
        including a call whose REFER was just sent or has an unknown outcome.
        See the OpenAI managing-sessions guide's usage and graceful-close section.
        """
        if self._closed:
            return
        self._closed = True
        async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
            await self._exit_stack.aclose()
