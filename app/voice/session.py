from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from app.core.config import Settings
    from app.tenants.models import Tenant


@dataclass(frozen=True, slots=True)
class TranscriptEvent:
    """A transcript fragment emitted by the realtime voice provider.

    start_ms/end_ms are the fragment's interval on the provider's session
    timeline when the provider supplies them (None on channels that don't).
    """

    role: Literal["user", "assistant"]
    text: str
    start_ms: float | None = None
    end_ms: float | None = None


@dataclass(frozen=True, slots=True)
class AudioOutputEvent:
    """A chunk of synthesized speech (raw PCM16) from the voice provider."""

    data: bytes


@dataclass(frozen=True, slots=True)
class DelegationRequestEvent:
    """The voice provider delegated a task to the client for the agent to answer.

    offset_ms is the delegation's position on the provider's session
    timeline: transcript coverage at or past it means the caller's words
    for this turn have all arrived.
    """

    delegation_id: str
    offset_ms: float | None = None


@dataclass(frozen=True, slots=True)
class SessionEvent:
    """A lifecycle/control event emitted by the realtime voice provider."""

    kind: Literal["started", "ended", "error", "fixture_playing", "fixture_played"]
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class UsageEvent:
    """Cumulative billed voice-session duration reported by the provider."""

    seconds: float


VoiceEvent = TranscriptEvent | AudioOutputEvent | DelegationRequestEvent | SessionEvent | UsageEvent


class VoiceSessionError(RuntimeError):
    """A voice session failure whose message is safe to show to the end user.

    Messages must never contain credentials, raw audio, or transcript content.
    """


class VoiceSession(Protocol):
    """Provider-agnostic control boundary for the realtime voice layer (e.g. gpt-live-1).

    Implementations own the connection to the voice provider: transcripts,
    delegations, and session events flow out, and agent text responses are sent
    back for speech. Reasoning is delegated to the agent layer; the voice layer
    must never call the reasoning model.

    This protocol carries no audio so it also fits sessions whose audio travels
    elsewhere, such as a GPT-Live sideband for a SIP phone call.
    """

    async def start(self) -> None:
        """Open (or attach to) the realtime session with the voice provider."""
        ...

    async def send_response(self, text: str, *, delegation_id: str) -> None:
        """Send an agent text response to the provider for speech output."""
        ...

    def events(self) -> AsyncIterator[VoiceEvent]:
        """Yield provider events until the session ends."""
        ...

    async def close(self) -> None:
        """Release the connection and owned resources.

        A primary session ends its conversation. A SIP sideband only detaches;
        call control owns hanging up or transferring the primary phone call.
        """
        ...


class AudioVoiceSession(VoiceSession, Protocol):
    """A voice session whose audio is relayed through this application."""

    async def send_audio(self, chunk: bytes) -> None:
        """Forward an inbound audio chunk from the caller to the provider."""
        ...


class SteerableVoiceSession(VoiceSession, Protocol):
    """A voice session that accepts mid-call steering instructions."""

    async def send_instruction(self, text: str) -> None:
        """Append provider instructions outside a delegation (e.g. call alerts)."""
        ...

    async def send_greeting(self, text: str, *, event_id: str) -> None:
        """Nudge the provider to speak the greeting, outside any delegation."""
        ...

    async def send_greeting_fixture(self, audio_b64: str, *, event_id: str) -> None:
        """Play a pre-rendered greeting clip through the provider's output."""
        ...


VoiceSessionFactory = Callable[["Settings", "Tenant"], AudioVoiceSession]

