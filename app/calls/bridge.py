"""Bridges a voice session to the reasoning agent.

Consumes provider-agnostic voice events, collects the spoken transcript, and on
each client delegation runs the PydanticAI agent and returns its reply to the
voice provider for speech output. It depends only on `VoiceSession` (no audio),
so the browser relay and SIP sideband share it unchanged.
"""

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Literal

from app.agent.agent import process_user_message
from app.agent.dependencies import AgentDependencies
from app.agent.intake_writer import default_country_code, record_caller_words
from app.voice.session import (
    DelegationRequestEvent,
    SessionEvent,
    TranscriptEvent,
    VoiceEvent,
    VoiceSession,
    VoiceSessionError,
)

logger = logging.getLogger(__name__)

EMPTY_REQUEST_FALLBACK = "Sorry, I didn't catch that. Could you say it again?"
AGENT_ERROR_FALLBACK = "Sorry, I'm having trouble on my end. Could you say that one more time?"
AGENT_TIMEOUT_FALLBACK = (
    "Sorry, that's taking me a moment longer than expected. Could you repeat that?"
)
# Spoken once per delegation when reasoning is slow, so the caller never sits in
# silence. A client delegation may receive several commentary updates:
# https://developers.openai.com/api/docs/guides/live-delegation
HOLD_MESSAGE = "One moment while I take care of that."
HOLD_AFTER_SECONDS = 2.0

ROLE_LABELS = {"user": "Caller", "assistant": "Assistant"}
MAX_TRANSCRIPT_SEGMENTS = 30
MAX_TRANSCRIPT_CHARS = 12000
# One caller turn, held until it is complete before the intake extractors read
# it. A caller who talks for a long time is bounded the same way the prompt is.
MAX_UTTERANCE_CHARS = 4000
MAX_PENDING_DELEGATIONS = 8
MAX_SEEN_DELEGATIONS = 256
SEND_TIMEOUT_SECONDS = 5.0

Role = Literal["user", "assistant"]


class VoiceAgentBridge:
    """Drives one voice session: events in, agent answers out."""

    def __init__(
        self,
        voice: VoiceSession,
        deps: AgentDependencies,
        *,
        settle_seconds: float = 0.15,
        max_settle_seconds: float = 0.8,
        idle_timeout_seconds: float = 0.0,
        max_session_seconds: float = 0.0,
        hold_after_seconds: float = HOLD_AFTER_SECONDS,
        seen_delegations: deque[str] | None = None,
        in_flight_delegations: dict[str, str | None] | None = None,
        on_turn_complete: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._voice = voice
        self._deps = deps
        self._on_turn_complete = on_turn_complete
        self._hold_after_seconds = hold_after_seconds
        self._settle_seconds = settle_seconds
        self._max_settle_seconds = max_settle_seconds
        self._idle_timeout_seconds = idle_timeout_seconds
        self._max_session_seconds = max_session_seconds
        self._transcript: list[tuple[Role, str]] = []
        self._last_user_fragment_at: float | None = None
        # Furthest user-transcript coverage on the provider's session
        # timeline (max end_ms seen), used to skip the settle wait when the
        # delegation offset is already covered.
        self._user_coverage_ms: float | None = None
        self._last_activity_at = time.monotonic()
        self._tasks: set[asyncio.Task[None]] = set()
        self._turn_lock = asyncio.Lock()
        self._seen_delegations = (
            seen_delegations if seen_delegations is not None else deque(maxlen=MAX_SEEN_DELEGATIONS)
        )
        # Delegations currently being worked, id -> captured caller request
        # (None until the transcript snapshot is taken). Shared across
        # reattachments like `_seen_delegations`: a bridge that dies mid-turn
        # leaves the entry so the next bridge can replay it instead of
        # silently dropping the caller's question.
        self._in_flight = in_flight_delegations if in_flight_delegations is not None else {}
        self._delivery_failed = asyncio.Event()
        # The caller's turn as it arrives. Transcript deltas are fragments: a
        # caller saying "my name is Dana" arrives as "my name is " then "Da"
        # then "na". Extracting from a fragment stored "Da" as the name, and
        # the intake never overwrites, so it stuck. The extractors only see a
        # complete utterance, at the end of the turn.
        self._caller_utterance = ""

    def _flush_caller_utterance(self) -> None:
        """Hand the finished caller turn to the intake extractors, once."""
        text = self._caller_utterance
        self._caller_utterance = ""
        if not text.strip():
            return
        record_caller_words(
            self._deps.conversation,
            self._deps.intake,
            text,
            country_code=default_country_code(self._deps.call.called_number),
        )

    def _record_transcript(self, event: TranscriptEvent) -> None:
        if not event.text:
            return
        self._last_activity_at = time.monotonic()
        if event.role == "assistant":
            # The assistant answering means the caller's turn is over.
            self._flush_caller_utterance()
        if event.role == "user":
            self._last_user_fragment_at = time.monotonic()
            # The backend writes caller details from the conversation itself;
            # nothing here depends on the model choosing to delegate. Collect
            # the whole utterance first: a delta is a fragment, not a sentence.
            self._caller_utterance = (self._caller_utterance + event.text)[-MAX_UTTERANCE_CHARS:]
            if event.end_ms is not None and (
                self._user_coverage_ms is None or event.end_ms > self._user_coverage_ms
            ):
                self._user_coverage_ms = event.end_ms
        if self._transcript and self._transcript[-1][0] == event.role:
            role, text = self._transcript[-1]
            self._transcript[-1] = (role, text + event.text)
        else:
            self._transcript.append((event.role, event.text))
            del self._transcript[:-MAX_TRANSCRIPT_SEGMENTS]
        # A long uninterrupted utterance must not grow the prompt indefinitely.
        budget = MAX_TRANSCRIPT_CHARS
        bounded: list[tuple[Role, str]] = []
        for role, text in reversed(self._transcript):
            if budget <= 0:
                break
            bounded.append((role, text[-budget:]))
            budget -= len(bounded[-1][1])
        self._transcript = list(reversed(bounded))

    def _has_user_speech(self) -> bool:
        return any(role == "user" and text.strip() for role, text in self._transcript)

    async def _wait_for_transcript_settle(self, offset_ms: float | None = None) -> None:
        """Wait until the caller's transcript has stopped arriving.

        When the provider's session timeline already covers the delegation's
        offset, every word the caller said for this turn has arrived and the
        wait is skipped entirely. Otherwise transcripts can lag the
        delegation event, so this waits for at least one caller fragment and
        then for `settle_seconds` of quiet, never longer than
        `max_settle_seconds` in total.
        """
        if (
            offset_ms is not None
            and self._user_coverage_ms is not None
            and self._user_coverage_ms >= offset_ms
            and self._has_user_speech()
        ):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._max_settle_seconds
        while loop.time() < deadline:
            last = self._last_user_fragment_at
            if (
                self._has_user_speech()
                and last is not None
                and time.monotonic() - last >= self._settle_seconds
            ):
                return
            await asyncio.sleep(0.05)

    def _snapshot_transcript(self) -> str:
        # The caller's turn is over: the intake extractors get the whole of it.
        self._flush_caller_utterance()
        lines = [
            f"{ROLE_LABELS[role]}: {text.strip()}"
            for role, text in self._transcript
            if text.strip()
        ]
        self._transcript.clear()
        return "\n".join(lines)

    async def _respond(self, text: str, delegation_id: str) -> bool:
        try:
            with self._deps.conversation.timings.measure("commentary_command"):
                async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                    await self._voice.send_response(text, delegation_id=delegation_id)
            return True
        except Exception as exc:
            logger.warning(
                "Could not deliver response for delegation %s (%s)",
                delegation_id,
                type(exc).__name__,
            )
            self._delivery_failed.set()
            return False

    async def _send_hold(self, delegation_id: str, sending: asyncio.Event) -> None:
        await asyncio.sleep(self._hold_after_seconds)
        sending.set()
        logger.info("Delegation %s is slow; sending hold message", delegation_id)
        await self._respond(HOLD_MESSAGE, delegation_id)

    @staticmethod
    async def _finish_hold(hold: asyncio.Task[None], sending: asyncio.Event) -> None:
        """Cancel a pending hold, or let an in-flight one land before the reply."""
        if sending.is_set():
            await hold
            return
        hold.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hold

    async def _handle_delegation(
        self, delegation_id: str, offset_ms: float | None = None
    ) -> None:
        # Serialize transcript snapshots as well as model runs. Otherwise two
        # overlapping delegations race to consume the same caller fragments.
        async with self._turn_lock:
            try:
                if not await self._run_turn(delegation_id, offset_ms):
                    return
            except asyncio.CancelledError:
                # The socket dropped mid-turn: leave the entry in `_in_flight`
                # so the next bridge can replay it instead of deduping it away.
                raise
            self._in_flight.pop(delegation_id, None)
            self._deps.conversation.delegation_replies.pop(delegation_id, None)
            self._seen_delegations.append(delegation_id)

    async def _run_turn(self, delegation_id: str, offset_ms: float | None = None) -> bool:
        cached = self._deps.conversation.delegation_replies.get(delegation_id)
        if cached is not None:
            return await self._respond(cached, delegation_id)
        request = self._in_flight.get(delegation_id)
        if request is None:
            with self._deps.conversation.timings.measure("transcript_settle"):
                await self._wait_for_transcript_settle(offset_ms)
            if not self._has_user_speech():
                self._transcript.clear()
                return await self._respond(EMPTY_REQUEST_FALLBACK, delegation_id)
            request = self._snapshot_transcript()
            self._in_flight[delegation_id] = request
        started = time.monotonic()
        sending = asyncio.Event()
        hold = asyncio.create_task(self._send_hold(delegation_id, sending))
        answered = False
        try:
            output = await process_user_message(request, self._deps)
        except TimeoutError:
            logger.error("Agent timed out for delegation %s", delegation_id)
            reply = AGENT_TIMEOUT_FALLBACK
        except Exception as exc:
            # Provider exceptions can contain prompts, caller data, or headers.
            logger.error(
                "Agent run failed for delegation %s (%s)", delegation_id, type(exc).__name__
            )
            reply = AGENT_ERROR_FALLBACK
        else:
            logger.info(
                "Delegation %s answered in %.2fs", delegation_id, time.monotonic() - started
            )
            reply = output or AGENT_ERROR_FALLBACK
            answered = True
        finally:
            await self._finish_hold(hold, sending)
        self._deps.conversation.delegation_replies[delegation_id] = reply
        delivered = await self._respond(reply, delegation_id)
        # Server-local delegation processing, NOT speech-end to first audio.
        self._deps.conversation.timings.record(
            "backend_to_commentary_command", started, "ok" if answered and delivered else "error"
        )
        if answered and delivered and self._on_turn_complete is not None:
            try:
                async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                    await self._on_turn_complete()
            except Exception as exc:
                logger.warning("Turn-complete hook failed (%s)", type(exc).__name__)
        return delivered

    async def _consume(self, emit: Callable[[VoiceEvent], Awaitable[None]]) -> None:
        async for event in self._voice.events():
            if isinstance(event, TranscriptEvent):
                self._record_transcript(event)
            elif isinstance(event, DelegationRequestEvent):
                if (
                    event.delegation_id in self._seen_delegations
                    or event.delegation_id in self._in_flight
                ):
                    continue
                if len(self._tasks) >= MAX_PENDING_DELEGATIONS:
                    raise VoiceSessionError("Too many pending voice requests.")
                self._in_flight[event.delegation_id] = None
                self._last_activity_at = time.monotonic()
                task = asyncio.create_task(
                    self._handle_delegation(event.delegation_id, event.offset_ms)
                )
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            await emit(event)
            if isinstance(event, SessionEvent) and event.kind == "ended":
                return

    async def _session_cap(self) -> None:
        """Return once the hard browser-session budget is spent."""
        await asyncio.sleep(self._max_session_seconds)

    async def _idle_watchdog(self) -> None:
        """Return once nothing has been said for `idle_timeout_seconds`.

        The provider's output audio is a continuous track (silence included),
        so only transcripts and delegations count as conversation activity.
        """
        while True:
            await asyncio.sleep(min(0.5, self._idle_timeout_seconds))
            if self._tasks:
                self._last_activity_at = time.monotonic()
            elif time.monotonic() - self._last_activity_at >= self._idle_timeout_seconds:
                return

    def replay_delegations(self) -> None:
        """Re-run delegations left in flight by a previous bridge.

        Used after a sideband reattach: the replayed `delegation.created`
        events are deduped (the ids are in `_in_flight`), so the stored
        caller request is re-issued to the agent on the new attachment.
        """
        for delegation_id in list(self._in_flight):
            if len(self._tasks) >= MAX_PENDING_DELEGATIONS:
                break
            task = asyncio.create_task(self._handle_delegation(delegation_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def run(self, emit: Callable[[VoiceEvent], Awaitable[None]]) -> None:
        """Process voice events until the session ends or goes idle.

        `emit` receives every event (including delegations) for transport to
        the client. An idle timeout emits `SessionEvent("ended", "idle_timeout")`.
        """
        self._last_activity_at = time.monotonic()
        consumer = asyncio.create_task(self._consume(emit))
        delivery_failed = asyncio.create_task(self._delivery_failed.wait())
        watchdog = (
            asyncio.create_task(self._idle_watchdog()) if self._idle_timeout_seconds > 0 else None
        )
        cap = asyncio.create_task(self._session_cap()) if self._max_session_seconds > 0 else None
        try:
            await asyncio.wait(
                [t for t in (consumer, watchdog, cap, delivery_failed) if t is not None],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if consumer.done():
                consumer.result()
            elif delivery_failed.done():
                raise VoiceSessionError("Could not deliver the voice response.")
            elif cap is not None and cap.done():
                logger.info("Ending voice session at %.0fs session cap", self._max_session_seconds)
                await emit(SessionEvent(kind="ended", detail="session_cap"))
            else:
                logger.info("Ending voice session after %.0fs idle", self._idle_timeout_seconds)
                await emit(SessionEvent(kind="ended", detail="idle_timeout"))
        finally:
            tasks = [consumer, delivery_failed, *self._tasks] + [
                t for t in (watchdog, cap) if t is not None
            ]
            for task in tasks:
                task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(*tasks, return_exceptions=True)
            # Land any background state save before the session fully closes.
            save = (
                self._deps.conversation.state_save_task
                if self._deps is not None
                else None
            )
            if save is not None:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                        await save
            # A caller who spoke and never triggered a delegation still has
            # their words read before the call-end intake pass runs.
            self._flush_caller_utterance()
