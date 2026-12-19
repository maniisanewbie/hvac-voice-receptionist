"""Phone call orchestration for OpenAI direct SIP.

`PhoneCallService` turns a verified `live.transport.incoming` webhook into a
running call: dedupe -> tenant routing -> admission control -> accept ->
sideband attach -> `VoiceAgentBridge` over the existing receptionist agent ->
REFER/HANGUP teardown. Webhook handling never blocks on network calls; all
provider I/O happens in tracked background tasks.

Only SIP header names, session ids, and PII-free intake summaries are logged —
never header values, phone numbers, transcripts, keys, or payloads.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from openai import APIConnectionError, APIStatusError
from pydantic import SecretStr

from app.agent.agent import restore_call_state
from app.agent.dependencies import AgentDependencies
from app.agent.tools.receptionist import prefetch_availability
from app.calls.bridge import MAX_SEEN_DELEGATIONS, VoiceAgentBridge
from app.calls.claims import CallClaims, InProcessCallClaims
from app.calls.summary import log_call_summary
from app.calls.trial import TrialUsageUnavailable, decide_trial_call, tenant_trial_usage_seconds
from app.calls.trial_reservations import (
    InProcessTrialReservations,
    TrialReservations,
)
from app.core.timing import TimingRecorder
from app.reporting.report import report_call, reporter_for
from app.scheduling.calendar import calendar_for
from app.telephony.call import CallContext, NoCallControl, SipCallControl
from app.telephony.openai_sip import (
    IncomingSipCall,
    InvalidWebhookError,
    MalformedWebhookError,
    api_error_code,
    parse_incoming_call,
)
from app.telephony.sip import called_number, caller_number, sip_call_id, sip_project_id
from app.tenants.models import Tenant, openai_webhook_secret_for
from app.tenants.registry import TenantRegistry
from app.unified_sms.shop_history import apply_shop_history
from app.unified_sms.voice_context import apply_shared_memory
from app.voice.notice import notice_seconds, resolve_recording_notice
from app.voice.openai_live import (
    greeting_instruction,
    resolve_greeting_fixture,
    trial_ended_session,
)
from app.voice.session import (
    DelegationRequestEvent,
    SessionEvent,
    SteerableVoiceSession,
    TranscriptEvent,
    UsageEvent,
    VoiceEvent,
)

if TYPE_CHECKING:
    from pydantic_ai import Agent

    from app.core.config import Settings

logger = logging.getLogger(__name__)

DEDUPE_TTL_SECONDS = 3600.0
SHUTDOWN_TIMEOUT_SECONDS = 10.0
TEARDOWN_TIMEOUT_SECONDS = 20.0

SIP_NOT_FOUND = 404
SIP_TEMPORARILY_UNAVAILABLE = 480
SIP_BUSY_HERE = 486
# Longest the trial-ended call stays up after its message is spoken.
TRIAL_ENDED_MAX_SECONDS = 20.0
# Speech runs about 2.5 words a second; the extra second covers the greeting
# nudge travelling to the provider before the first word.
TRIAL_MESSAGE_WORDS_PER_SECOND = 2.5


def trial_message_seconds(message: str) -> float:
    """How long to keep the line open for the trial-ended sentence."""
    words = max(1, len(message.split()))
    return min(TRIAL_ENDED_MAX_SECONDS, 1.0 + words / TRIAL_MESSAGE_WORDS_PER_SECOND)

SIDEBAND_REATTACH_ATTEMPTS = 2
# Backoff before each reattach attempt. The wait races the call's stop event,
# so shutdown lands promptly; a remote hang-up is learned on the new socket.
REATTACH_BACKOFF_SECONDS = (1.0, 2.0)
REATTACH_INSTRUCTION = (
    "There was a brief connection problem on our side. If the caller was waiting "
    "for an answer, apologize briefly and ask them to repeat their last request."
)

TRANSFER_FAILED_INSTRUCTION = (
    "The transfer to a team member did not go through. Apologize briefly, "
    "offer to take a message, and make sure the caller's name and callback "
    "number are recorded."
)

WRAP_UP_INSTRUCTION = (
    "You have about a minute left on this call. Briefly recap what happens "
    "next for the caller and say goodbye."
)


class SipProvider(Protocol):
    """Telephony adapter boundary used by `PhoneCallService`."""

    def verify_webhook(
        self, payload: bytes, headers: Any, *, secret: SecretStr, tenant: Tenant | None
    ) -> None:
        """Verify the webhook signature or raise `InvalidWebhookError`."""
        ...

    async def accept(self, tenant: Tenant, session_id: str, *, session: Any = None) -> None:
        """Accept the incoming call, optionally with an explicit session body."""
        ...

    async def reject(self, tenant: Tenant | None, session_id: str, status_code: int) -> None:
        """Best-effort SIP reject for calls we will not take."""
        ...

    def attach(self, tenant: Tenant, session_id: str) -> SteerableVoiceSession:
        """Attach a sideband voice session to an accepted call."""
        ...

    def call_control(
        self,
        tenant: Tenant,
        session_id: str,
        *,
        on_transfer_failed: Callable[[], Awaitable[None]] | None = None,
    ) -> SipCallControl:
        """Create REFER/HANGUP control for one call."""
        ...


@dataclass(frozen=True, slots=True)
class WebhookResult:
    http_status: int
    status: str


EndReason = Literal[
    "remote",
    "idle_timeout",
    "max_duration",
    "no_session_start",
    "shutdown",
    "sideband_lost",
    "accept_failed",
    "accept_unknown",
    "not_owner",
    "attach_failed",
    "trial_ended",
]


class _RunningCall:
    def __init__(
        self, tenant: Tenant, session_id: str, *, received_at: float | None = None
    ) -> None:
        self.tenant = tenant
        self.session_id = session_id
        self.stop = asyncio.Event()
        # When the answer webhook was handled. Start-of-call timings are
        # measured from here, not from the routing decisions that follow it.
        self.received_at = received_at if received_at is not None else time.monotonic()
        # When the sideband finished connecting; `first_event` is measured
        # from here.
        self.attached_at: float | None = None
        # Set when a hang-up attempt failed, so teardown tries once more
        # instead of leaving the line off the hook and billing.
        self.hang_up_failed = False
        # The first server event proves the sideband session is live; the
        # greeting gate opens on `session.started`, which may arrive later.
        self.first_event_seen = False
        self.remote_ended = False
        self.control: SipCallControl | None = None
        self.started_at = time.monotonic()
        # Sideband attachment replays recent events. Preserve dedupe across
        # reconnects so an already-started tool action cannot run a second time.
        self.seen_delegations: deque[str] = deque(maxlen=MAX_SEEN_DELEGATIONS)
        # Delegations running when the socket dropped, id -> captured caller
        # request. The next bridge replays them so an interrupted question is
        # still answered instead of being deduped away.
        self.in_flight_delegations: dict[str, str | None] = {}
        # The greeting nudge fires once per call, on the first `session.started`.
        # Sideband reattachment replays recent events, so this guard must live
        # here (per call), not on the voice session (per attachment).
        self.greeting_sent = False
        # Set once the greeting nudge was attempted; the wrap-up instruction
        # waits on it so it never lands before the hello.
        self.greeting_delivered = asyncio.Event()
        # Set when the first `session.started` event arrives; the no-start
        # watchdog waits on this directly so its reason matches its name.
        self.session_started = asyncio.Event()
        # Set once a greeting fixture play command was accepted; the clip
        # length lets the fixture watcher bound the greeting gate when the
        # server's `fixture.played` never arrives.
        self.fixture_sent = asyncio.Event()
        self.greeting_fixture_seconds = 0.0
        # The recording notice is a clip of its own, played before the approved
        # greeting. `notice_played` opens on its `fixture.played` so the
        # greeting is not queued on top of it.
        self.notice_sent = False
        self.notice_played = asyncio.Event()
        self.notice_seconds = 0.0
        # Held so the notice-then-greeting task is not collected mid-flight.
        self.greeting_task: asyncio.Task[None] | None = None
        # Per-call duration cap from trial admission; None uses the global
        # phone_max_call_seconds. Never extended once set.
        self.max_call_seconds: float | None = None
        # Same per-call reasoning as greeting_sent: the wrap-up instruction
        # must fire exactly once, even across a reattach.
        self.wrap_up_sent = False


class PhoneCallService:
    """Turns verified OpenAI SIP webhooks into running agent calls."""

    def __init__(
        self,
        *,
        settings: Settings,
        tenants: TenantRegistry,
        agent: Agent[AgentDependencies, str],
        provider: SipProvider,
        unified_store=None,
        agents: object | None = None,
        claims: CallClaims | None = None,
        trial_reservations: TrialReservations | None = None,
    ) -> None:
        self._settings = settings
        self._tenants = tenants
        self._agent = agent
        # Per-shop backend agents. None keeps the single startup agent, which is
        # what a call that cannot resolve a shop falls back to as well.
        self._agents = agents
        self._provider = provider
        self._unified_store = unified_store
        # Shared across replicas when Postgres is configured; in this process
        # only otherwise. See app/calls/claims.py.
        self._claims: CallClaims = claims if claims is not None else InProcessCallClaims()
        # A second guard for the same session in this process, so a shared
        # store that cannot answer never makes this process answer one call
        # twice. None when the shared store is this process.
        self._local_claims: InProcessCallClaims | None = (
            None if isinstance(self._claims, InProcessCallClaims) else InProcessCallClaims()
        )
        self._closing = False
        # session_id -> insert time; OpenAI may retry webhooks within seconds.
        self._seen: dict[str, float] = {}
        # Sessions being routed right now, so a second delivery cannot start a
        # second admission while the first is still deciding.
        self._incoming: set[str] = set()
        self._active: dict[str, _RunningCall] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._teardowns: set[asyncio.Task[None]] = set()
        # The seconds held for calls admitted on a trial and not yet torn down.
        # Admission adds them to the saved usage, so calls arriving together,
        # on this replica or another one, cannot each spend the same remaining
        # minutes. See app/calls/trial_reservations.py.
        self._trial_reservations: TrialReservations = (
            trial_reservations if trial_reservations is not None else InProcessTrialReservations()
        )
        # This process's own ledger, used only when the shared one is a
        # different object: it keeps the total enforced, and this process's
        # calls deduped, while the shared store cannot answer.
        self._trial_fallback: InProcessTrialReservations | None = (
            None
            if isinstance(self._trial_reservations, InProcessTrialReservations)
            else InProcessTrialReservations()
        )
        # tenant id -> the last usage figure a durable read returned. A later
        # read that fails falls back to it, so a broken read cannot switch the
        # trial's total cap off for every call until the store recovers.
        self._trial_usage_floor: dict[str, float] = {}
        # Start-of-call timings, aggregated offline by app.latency_report.
        self._timing = TimingRecorder()

    @property
    def closing(self) -> bool:
        return self._closing

    # -- webhook entry point -------------------------------------------------

    async def receive_webhook(
        self, payload: bytes, headers: Any, *, tenant_id: str | None = None
    ) -> WebhookResult:
        """Verify and route an incoming webhook; always returns fast."""
        if self._closing:
            return WebhookResult(503, "shutting_down")

        path_tenant: Tenant | None = None
        if tenant_id is not None:
            path_tenant = await self._tenants.get(tenant_id)
            if path_tenant is None:
                # Same response as a bad signature so the endpoint cannot be
                # used to enumerate tenant ids.
                logger.warning("Webhook for unknown tenant id %r", tenant_id)
                return WebhookResult(401, "invalid_signature")

        secret = openai_webhook_secret_for(path_tenant, self._settings)
        if secret is None:
            logger.error("No OpenAI webhook secret configured; cannot verify signatures.")
            return WebhookResult(503, "not_configured")

        try:
            self._provider.verify_webhook(payload, headers, secret=secret, tenant=path_tenant)
        except InvalidWebhookError as exc:
            logger.warning("Rejected OpenAI webhook: %s", exc)
            return WebhookResult(401, "invalid_signature")
        except RuntimeError:
            logger.error("No OpenAI API key configured; cannot verify webhooks.")
            return WebhookResult(503, "not_configured")

        try:
            call = parse_incoming_call(payload)
        except MalformedWebhookError:
            return WebhookResult(400, "malformed")
        if call is None:
            return WebhookResult(200, "ignored")

        accepted = await self.handle_incoming_call(call, tenant=path_tenant)
        return WebhookResult(200, "accepted" if accepted else "duplicate")

    # -- admission ------------------------------------------------------------

    def _prune_seen(self) -> None:
        cutoff = time.monotonic() - DEDUPE_TTL_SECONDS
        for key in [k for k, at in self._seen.items() if at < cutoff and k not in self._active]:
            del self._seen[key]

    def _track(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _reject(self, tenant: Tenant | None, session_id: str, status_code: int) -> None:
        try:
            await self._provider.reject(tenant, session_id, status_code)
        except APIStatusError as exc:
            if api_error_code(exc) != "decision_already_made":
                logger.warning(
                    "Reject %s failed: status=%s request_id=%s",
                    status_code,
                    exc.status_code,
                    exc.request_id,
                )
        except Exception as exc:
            logger.warning("Reject %s failed: %s", status_code, type(exc).__name__)

    async def handle_incoming_call(
        self, call: IncomingSipCall, *, tenant: Tenant | None = None
    ) -> bool:
        """Dedupe, route, and admit one incoming call; spawn `_run_call`.

        The session counts as seen only once routing and admission are done. A
        session marked seen up front turned one routing exception into a
        permanent duplicate: the provider's retry was answered "duplicate" and
        the caller never connected. `_incoming` still rejects a webhook that
        arrives twice while the first is being routed.
        """
        self._prune_seen()
        if call.session_id in self._seen or call.session_id in self._incoming:
            logger.info("Duplicate incoming-call webhook for session %s", call.session_id)
            return False
        self._incoming.add(call.session_id)
        try:
            handled = await self._route_incoming_call(call, tenant=tenant)
        except Exception:
            # A claim left behind would make the provider's retry look like a
            # duplicate for the claim's whole lifetime.
            await self._forget_claim(call.session_id)
            raise
        finally:
            self._incoming.discard(call.session_id)
        self._seen[call.session_id] = time.monotonic()
        return handled

    async def _route_incoming_call(
        self, call: IncomingSipCall, *, tenant: Tenant | None = None
    ) -> bool:
        received_at = time.monotonic()
        logger.info(
            "Incoming SIP call: session=%s media=%s",
            call.session_id,
            call.media_security,
        )
        # Diagnostics for tenant routing: header names only (values are
        # untrusted caller metadata), plus the parsed dialed number, which is
        # our own DID or None.
        logger.info(
            "Call %s SIP header names: %s; called_number=%s",
            call.session_id,
            sorted({h.name for h in call.sip_headers}),
            called_number(call.sip_headers),
        )
        if call.media_security == "rtp":
            logger.warning("Incoming call %s offers unencrypted media (rtp)", call.session_id)

        resolved = tenant
        route = "path" if tenant is not None else "called_number"
        called = called_number(call.sip_headers) or ""
        # Telnyx's Translated Number replaces the dialled DID with the OpenAI
        # project id, so the project id is often the only thing that says which
        # shop was called. It identifies the shop when each number is
        # translated to that shop's own project.
        project = sip_project_id(call.sip_headers)
        if resolved is None and called:
            resolved = await self._tenants.get_by_phone_number(called)
        if resolved is None and project:
            resolved = await self._tenant_for_project(project)
            if resolved is not None:
                route = "project_id"
        shops: list[Tenant] = []
        if resolved is None:
            shops = list(await self._tenants.list_tenants())
            if len(shops) == 1:
                # One line: the only shop answers, which is what it expects.
                resolved = shops[0]
                route = "only_shop"
            else:
                shared = [shop for shop in shops if shop.owns_shared_line]
                if not called and len(shared) == 1:
                    # No dialled number, and any project id named no shop (or
                    # there was none). One shop is configured as the owner of
                    # the shared line, so it answers by configuration rather
                    # than by being the default.
                    resolved = shared[0]
                    route = "shared_line"
                    if project:
                        logger.warning(
                            "Call %s arrived for OpenAI project %s, which no shop "
                            "claims; answering as the shared-line shop %s. Give "
                            "every other shop its own project id (and webhook "
                            "path) so its calls are not answered here.",
                            call.session_id,
                            project,
                            resolved.id,
                        )

        if self._closing:
            self._track(self._reject(resolved, call.session_id, SIP_TEMPORARILY_UNAVAILABLE))
            return True
        if resolved is None:
            logger.warning(
                "Cannot tell which shop call %s is for (dialled number=%r, OpenAI "
                "project=%r, %d shops configured); refusing it instead of answering "
                "as another shop. Give the number its own webhook path "
                "(/webhooks/openai/<shop>), its own OpenAI project id, or mark one "
                "shop as the shared-line owner.",
                call.session_id,
                called or None,
                project,
                len(shops),
            )
            self._track(self._reject(None, call.session_id, SIP_NOT_FOUND))
            return True
        if tenant is None and resolved.openai_webhook_secret is not None:
            # The shared route verifies with the platform secret, but this
            # tenant lives in its own OpenAI project: accepting with the
            # tenant's key would fail (different project), and the platform
            # project does not own the call. The tenant's webhook must point
            # at its per-tenant path instead.
            logger.warning(
                "Call %s resolved to tenant %s via the shared webhook, but that "
                "tenant uses its own OpenAI project; configure its webhook as "
                "/webhooks/openai/%s",
                call.session_id,
                resolved.id,
                resolved.id,
            )
            self._track(self._reject(None, call.session_id, SIP_NOT_FOUND))
            return True
        if not resolved.enabled:
            self._track(self._reject(resolved, call.session_id, SIP_TEMPORARILY_UNAVAILABLE))
            return True
        if resolved.owner_sms.allow_tone_changes:
            from app.owner_sms import apply_owner_tone

            try:
                resolved = await apply_owner_tone(resolved, self._settings)
            except Exception as exc:
                # The call is refused, so the operator has to be able to see why
                # rather than reading a bare 503 in the SIP trace.
                logger.error(
                    "Owner tone load failed for tenant %s (%s); call refused",
                    resolved.id,
                    type(exc).__name__,
                )
                self._track(self._reject(resolved, call.session_id, SIP_TEMPORARILY_UNAVAILABLE))
                return True
        if not resolved.coverage.covers(resolved.business.timezone):
            self._track(self._reject(resolved, call.session_id, resolved.coverage.rejection_code))
            return True
        # Claim the session before anything decides its fate. The claim is both
        # the duplicate guard and the shared count, so a webhook that lands on
        # another replica sees this call instead of admitting it again.
        if not await self._claim_session(call.session_id, resolved.id):
            logger.info("Duplicate incoming-call webhook for session %s", call.session_id)
            return False
        trial_cap: float | None = None
        saved_usage = 0.0
        if resolved.trial is not None:
            used: float | None = None
            try:
                used = await tenant_trial_usage_seconds(
                    self._settings, resolved.id, resolved.trial.started_at
                )
            except TrialUsageUnavailable as exc:
                logger.warning("Trial usage unavailable for %s (%s)", resolved.id, exc)
            except Exception as exc:
                logger.warning(
                    "Unexpected trial read error for %s (%s)",
                    resolved.id,
                    type(exc).__name__,
                )
            else:
                # Remember a good reading: a later failure must not drop the
                # total cap back to nothing.
                self._trial_usage_floor[resolved.id] = used
            if used is None:
                used = self._trial_usage_floor.get(resolved.id)
            # What the saved reports say, without the calls in flight: the
            # shared reservation statement adds those itself.
            saved_usage = used if used is not None else 0.0
            # Calls already admitted on this trial have spent nothing yet as far
            # as the saved usage knows, but each may run to its own cap. Their
            # held seconds live in the shared ledger when Postgres is
            # configured, so a call admitted on another replica counts here too.
            reserved = await self._reserved_seconds(resolved.id)
            if used is not None:
                used += reserved
            elif reserved:
                # A failed usage read must not leave the call on its per-call
                # cap alone. The seconds held by calls in flight are usage that
                # has not been reported yet, so they govern the total.
                used = reserved
                logger.error(
                    "Trial usage unreadable for %s and no earlier reading exists; "
                    "the %.0fs held by calls in flight governs the total",
                    resolved.id,
                    reserved,
                )
            else:
                logger.error(
                    "Trial usage unreadable for %s and nothing is held for it; "
                    "this call runs on its per-call cap alone",
                    resolved.id,
                )
            decision = decide_trial_call(
                trial=resolved.trial,
                used_seconds=used,
                now=datetime.now(UTC),
                settings_max_seconds=self._settings.phone_max_call_seconds,
                min_viable_seconds=self._settings.phone_min_viable_call_seconds,
            )
            if not decision.allowed:
                running = _RunningCall(resolved, call.session_id, received_at=received_at)
                self._active[call.session_id] = running
                logger.info(
                    "Trial admission denied for call %s (%s)",
                    call.session_id,
                    decision.reason,
                )
                self._track(self._run_trial_ended(running, call, resolved.trial.ended_message))
                return True
            trial_cap = decision.call_cap_seconds
        max_seconds = trial_cap if trial_cap is not None else self._settings.phone_max_call_seconds
        min_viable = self._settings.phone_min_viable_call_seconds
        if max_seconds and max_seconds < min_viable:
            # Accept + attach latency can consume a cap this small before the
            # greeting. Reject while the call is still free — no session
            # starts and no billing accrues — rather than picking up and
            # immediately hanging up. The configured cap is never extended.
            logger.warning(
                "Rejecting call %s: phone_max_call_seconds (%.1fs) is below "
                "phone_min_viable_call_seconds (%.1fs)",
                call.session_id,
                max_seconds,
                min_viable,
            )
            self._track(self._reject(resolved, call.session_id, SIP_BUSY_HERE))
            await self._forget_claim(call.session_id)
            return True
        cap = self._settings.phone_max_concurrent_calls
        # The count includes this call's own claim.
        if cap and await self._active_claims() > cap:
            await self._forget_claim(call.session_id)
            self._track(self._reject(resolved, call.session_id, SIP_BUSY_HERE))
            return True
        limit = resolved.max_concurrent_calls
        if limit is not None and await self._active_claims(resolved.id) > limit:
            await self._forget_claim(call.session_id)
            self._track(self._reject(resolved, call.session_id, SIP_BUSY_HERE))
            return True

        running = _RunningCall(resolved, call.session_id, received_at=received_at)
        if resolved.trial is not None and trial_cap is not None:
            # Hold the seconds this call may spend against the trial's total.
            # The decision above read the trial a moment ago; this is the
            # atomic one, so a call admitted on another replica in between
            # cannot be handed the same minutes.
            granted = await self._reserve_trial_seconds(
                call.session_id,
                resolved.id,
                trial_cap,
                used_seconds=saved_usage,
                cap_seconds=resolved.trial.max_minutes * 60.0,
            )
            if granted is None:
                logger.info(
                    "Trial reservation refused for call %s (trial_minutes_used)",
                    call.session_id,
                )
                self._active[call.session_id] = running
                self._track(self._run_trial_ended(running, call, resolved.trial.ended_message))
                return True
            trial_cap = granted
        running.max_call_seconds = trial_cap
        self._active[call.session_id] = running
        logger.info("Routing call %s to tenant %s (%s)", call.session_id, resolved.id, route)
        self._track(self._run_call(running, call))
        return True

    async def _tenant_for_project(self, project_id: str) -> Tenant | None:
        """The shop whose number is translated to this OpenAI project."""
        for shop in await self._tenants.list_tenants():
            if shop.openai_project_id == project_id:
                return shop
        return None

    def active_calls(self, tenant_id: str | None = None) -> int:
        if tenant_id is None:
            return len(self._active)
        return sum(1 for call in self._active.values() if call.tenant.id == tenant_id)

    # -- call lifecycle ---------------------------------------------------------

    async def _run_call(self, running: _RunningCall, call: IncomingSipCall) -> None:
        tenant = running.tenant
        session_id = call.session_id
        end_reason: EndReason = "accept_failed"
        billed_seconds = 0.0
        voice: SteerableVoiceSession | None = None
        deps: AgentDependencies | None = None

        async def notify_transfer_failed() -> None:
            if voice is not None:
                await voice.send_instruction(TRANSFER_FAILED_INSTRUCTION)

        try:
            # Have a cleanup handle before any request can accept the call.
            # Cancellation or a sideband-constructor error must not orphan it.
            control = self._provider.call_control(
                tenant, session_id, on_transfer_failed=notify_transfer_failed
            )
            running.control = control
            end_reason = "accept_unknown"
            try:
                with self._timing.measure("accept"):
                    await self._provider.accept(tenant, session_id)
            except Exception as exc:
                if (
                    isinstance(exc, APIStatusError)
                    and api_error_code(exc) == "decision_already_made"
                ):
                    logger.info("Call %s already decided elsewhere; standing down", session_id)
                    end_reason = "not_owner"
                    return
                if isinstance(exc, APIStatusError):
                    logger.error(
                        "Accept failed for %s: status=%s code=%s request_id=%s",
                        session_id,
                        exc.status_code,
                        api_error_code(exc),
                        exc.request_id,
                    )
                    # The Live session routes answer an unknown session with a
                    # bare 404 (no error code), which is what a key from another
                    # project sees, so hint on either signal.
                    if api_error_code(exc) == "session_id_not_found" or exc.status_code == 404:
                        logger.error(
                            "Hint: the OpenAI API key must belong to the same "
                            "project as the SIP trunk and webhook."
                        )
                else:
                    logger.error("Accept failed for %s: %s", session_id, type(exc).__name__)
                uncertain = isinstance(exc, (APIConnectionError, TimeoutError)) or (
                    isinstance(exc, APIStatusError)
                    and (exc.status_code == 408 or exc.status_code >= 500)
                )
                if not uncertain:
                    end_reason = "accept_failed"
                    await self._reject(tenant, session_id, SIP_TEMPORARILY_UNAVAILABLE)
                    return
                # A timeout/5xx can arrive after acceptance. Attach to the same
                # session to recover; never resend the accept decision.
                logger.warning("Accept outcome unknown for %s; attempting sideband", session_id)
            else:
                end_reason = "attach_failed"

            self._timing.record("answer_to_accept", running.received_at)
            if running.stop.is_set():
                end_reason = "shutdown"
                return
            caller = caller_number(call.sip_headers)
            try:
                deps = self._deps_for(running, call, control)
            except Exception as exc:
                # The carrier has already answered, so nothing else will release
                # the line: transfer to staff or hang up, loudly, rather than
                # leaving an answered call with nobody on it.
                logger.error(
                    "Call setup failed for %s (%s); releasing the line",
                    session_id,
                    type(exc).__name__,
                )
                end_reason = "attach_failed"
                await self._fallback(control, running)
                return
            self._attach_reporter(deps, tenant)
            self._track(prefetch_availability(deps))
            self._track(restore_call_state(deps))
            # The contact-memory read feeds the first model turn; the sideband
            # connect is a network round trip that does not depend on it. Start
            # the read now and join it with the connect so the caller waits for
            # the slower of the two instead of both in turn. Nothing reaches the
            # caller before both finish, so the greeting still sees the memory.
            memory_task = (
                self._track(self._preload_shared_memory(tenant, caller, deps))
                if self._unified_store is not None
                else None
            )

            try:
                voice = self._provider.attach(tenant, session_id)
                with self._timing.measure("attach"):
                    if memory_task is None:
                        await voice.start()
                    else:
                        await asyncio.gather(voice.start(), memory_task)
            except Exception as exc:
                if memory_task is not None and not memory_task.done():
                    memory_task.cancel()
                logger.error("Sideband attach failed for %s: %s", session_id, type(exc).__name__)
                if end_reason == "accept_unknown":
                    await self._reject(tenant, session_id, SIP_TEMPORARILY_UNAVAILABLE)
                end_reason = "attach_failed"
                await self._fallback(control, running)
                return

            running.attached_at = time.monotonic()
            self._timing.record("answer_to_attach", running.received_at)
            logger.info("Phone conversation ready: tenant=%s session=%s", tenant.id, session_id)
            end_reason, billed_seconds = await self._run_bridge(running, voice, deps)
            for attempt in range(SIDEBAND_REATTACH_ATTEMPTS):
                if end_reason != "sideband_lost" or running.stop.is_set():
                    break
                # The SIP call lives on at OpenAI; a dropped sideband can attach
                # again to the running session (server-controls guide). History
                # and intake live in `deps`, so the conversation continues.
                logger.warning(
                    "Sideband lost for %s; re-attaching (attempt %s/%s)",
                    session_id,
                    attempt + 1,
                    SIDEBAND_REATTACH_ATTEMPTS,
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(running.stop.wait(), REATTACH_BACKOFF_SECONDS[attempt])
                if running.stop.is_set():
                    end_reason = "shutdown"
                    break
                with contextlib.suppress(Exception):
                    await voice.close()
                try:
                    voice = self._provider.attach(tenant, session_id)
                    await voice.start()
                    await voice.send_instruction(REATTACH_INSTRUCTION)
                except Exception as exc:
                    logger.error(
                        "Sideband re-attach failed for %s: %s", session_id, type(exc).__name__
                    )
                    continue
                logger.info("Sideband re-attached for %s", session_id)
                end_reason, reattached_billed = await self._run_bridge(running, voice, deps)
                billed_seconds = max(billed_seconds, reattached_billed)
            if end_reason == "remote":
                running.remote_ended = True
            elif end_reason == "sideband_lost":
                await self._fallback(control, running)
        except asyncio.CancelledError:
            if end_reason not in ("not_owner", "accept_failed"):
                end_reason = "shutdown"
            raise
        except Exception as exc:
            logger.error("Call %s failed: %s", session_id, type(exc).__name__)
            if running.control is None:
                await self._reject(tenant, session_id, SIP_TEMPORARILY_UNAVAILABLE)
            elif voice is None:
                # Accepted but never attached: nothing further will release the
                # line, so transfer or hang up here instead of leaving it open.
                end_reason = "attach_failed"
                await self._fallback(running.control, running)
        finally:
            await self._teardown(running, deps, voice, end_reason, billed_seconds)

    def _deps_for(
        self, running: _RunningCall, call: IncomingSipCall, control: SipCallControl
    ) -> AgentDependencies:
        """Per-call dependencies, with reporting attached separately.

        Everything here is local object construction except `calendar_for` and
        `reporter_for`, and those are the two that can raise on a bad
        configuration. Reporting is resolved by `_attach_reporter` so a broken
        alert route cannot abort a call that the carrier has already answered.
        """
        tenant = running.tenant
        return AgentDependencies(
            settings=self._settings,
            agent=(
                self._agents.for_tenant(tenant)  # type: ignore[attr-defined]
                if self._agents is not None
                else self._agent
            ),
            business=tenant.business,
            emergency_routing=tenant.emergency_alerts,
            call=CallContext(
                channel="phone",
                call_id=call.session_id,
                tenant_id=tenant.id,
                caller_number=caller_number(call.sip_headers),
                called_number=called_number(call.sip_headers),
                sip_call_id=sip_call_id(call.sip_headers),
                provider_session_id=call.session_id,
            ),
            call_control=control,
            tenant=tenant,
            calendar=calendar_for(tenant, self._settings),
            unified_store=self._unified_store,
        )

    async def _claim_session(self, session_id: str, tenant_id: str) -> bool:
        """Take the shared claim on this session; False when it was seen before.

        A shared store that fails must not stop a call from being answered, so
        the call falls back to this process's own guard and says so at ERROR.
        The fallback is per call, never sticky: the next call asks the shared
        store again, so a recovered database takes the guard back. While the
        store is down a duplicate that lands on another replica cannot be seen
        here, which is the one thing this process alone cannot prevent.
        """
        if self._local_claims is not None and not await self._local_claims.claim(
            session_id, tenant_id
        ):
            return False
        try:
            claimed = await self._claims.claim(session_id, tenant_id)
        except Exception as exc:
            logger.error(
                "Shared call claim failed (%s); answering %s on this process's guard "
                "alone, so a duplicate on another replica could be answered too",
                type(exc).__name__,
                session_id,
            )
            return True
        if not claimed and self._local_claims is not None:
            # Another replica owns it: do not leave this process's guard behind.
            await self._local_claims.forget(session_id)
        return claimed

    async def _active_claims(self, tenant_id: str | None = None) -> int:
        try:
            return await self._claims.active(tenant_id)
        except Exception as exc:
            logger.error(
                "Shared call count failed (%s); counting this process only, so the "
                "concurrency cap holds per replica until the store answers",
                type(exc).__name__,
            )
            if self._local_claims is not None:
                return await self._local_claims.active(tenant_id)
            return 0

    async def _release_claim(self, session_id: str) -> None:
        if self._local_claims is not None:
            await self._local_claims.release(session_id)
        try:
            await self._claims.release(session_id)
        except Exception as exc:
            logger.warning(
                "Releasing the call claim failed for %s (%s)",
                session_id,
                type(exc).__name__,
            )

    async def _forget_claim(self, session_id: str) -> None:
        if self._local_claims is not None:
            await self._local_claims.forget(session_id)
        try:
            await self._claims.forget(session_id)
        except Exception as exc:
            logger.warning(
                "Dropping the call claim failed for %s (%s)",
                session_id,
                type(exc).__name__,
            )

    async def _reserved_seconds(self, tenant_id: str) -> float:
        """Seconds the shared ledger holds for this shop's calls in flight."""
        try:
            return await self._trial_reservations.reserved(tenant_id)
        except Exception as exc:
            logger.error(
                "Shared trial ledger unreadable (%s); counting this process's own "
                "reservations for %s only",
                type(exc).__name__,
                tenant_id,
            )
            if self._trial_fallback is not None:
                return await self._trial_fallback.reserved(tenant_id)
            return 0.0

    async def _reserve_trial_seconds(
        self,
        session_id: str,
        tenant_id: str,
        seconds: float,
        *,
        used_seconds: float,
        cap_seconds: float,
    ) -> float | None:
        """Hold trial seconds in the shared ledger; None when the trial is full.

        A ledger that cannot answer falls back to this process's own, so the
        call is still answered and still capped, and the degradation is logged
        at ERROR rather than passing for a reservation.
        """
        try:
            return await self._trial_reservations.reserve(
                session_id,
                tenant_id,
                seconds,
                used_seconds=used_seconds,
                cap_seconds=cap_seconds,
            )
        except Exception as exc:
            logger.error(
                "Shared trial reservation failed (%s); holding %s in this process's "
                "ledger instead, so another replica cannot see its minutes",
                type(exc).__name__,
                session_id,
            )
            if self._trial_fallback is not None:
                return await self._trial_fallback.reserve(
                    session_id,
                    tenant_id,
                    seconds,
                    used_seconds=used_seconds,
                    cap_seconds=cap_seconds,
                )
            return None

    async def _release_trial_reservation(self, session_id: str) -> None:
        """Stop holding a call's trial seconds, after its report is written."""
        for store in (self._trial_reservations, self._trial_fallback):
            if store is None:
                continue
            try:
                await store.release(session_id)
            except Exception as exc:
                logger.error(
                    "Releasing the trial reservation failed for %s (%s); the "
                    "minutes stay held until the reservation expires",
                    session_id,
                    type(exc).__name__,
                )

    def _attach_reporter(self, deps: AgentDependencies, tenant: Tenant) -> None:
        """Attach the shop's alert routes; a bad route never costs the call.

        `reporter_for` raises when a shop has email reporting with dry-run off
        and SMTP credentials are missing or rotated. Called inline while the
        call was being set up, that exception landed after the carrier had
        answered: no sideband, no hang-up, no report and no alert. Now the call
        runs with the sinks that do work, the report is still written, and the
        misconfiguration is logged as an error.
        """
        try:
            deps.reporter = reporter_for(tenant, self._settings)
        except Exception as exc:
            logger.error(
                "Owner report routing failed for tenant %s (%s); the call continues "
                "and its report is written without that sink",
                tenant.id,
                type(exc).__name__,
            )

    async def _preload_shared_memory(
        self, tenant: Tenant, caller: str | None, deps: AgentDependencies
    ) -> None:
        """Fill `deps` from the caller's shared SMS/voice memory, bounded.

        A failed or slow read must not hold the call: the conversation starts
        without the memory instead, exactly as it did when this read was
        awaited inline.
        """
        try:
            async with asyncio.timeout(self._settings.call_state_timeout_seconds):
                with self._timing.measure("memory_preload"):
                    deps.unified_memory = await apply_shared_memory(
                        self._unified_store,
                        tenant.id,
                        caller,
                        deps.intake,
                    )
                    deps.shop_history = await apply_shop_history(
                        self._unified_store,
                        tenant.id,
                    )
        except Exception as exc:
            logger.warning("Unified contact memory preload failed (%s)", type(exc).__name__)

    async def _run_bridge(
        self,
        running: _RunningCall,
        voice: SteerableVoiceSession,
        deps: AgentDependencies,
    ) -> tuple[EndReason, float]:
        billed = 0.0
        remote_ended = False
        idle_ended = False
        progress = asyncio.Event()
        stalled = asyncio.Event()

        async def emit(event: VoiceEvent) -> None:
            nonlocal billed, remote_ended, idle_ended
            if not running.first_event_seen:
                running.first_event_seen = True
                if running.attached_at is not None:
                    self._timing.record("first_event", running.attached_at)
                self._timing.record("answer_to_first_event", running.received_at)
            if isinstance(event, (TranscriptEvent, DelegationRequestEvent, UsageEvent)):
                # Caller/agent speech, tool work, or usage: proof the session
                # is alive. Lifecycle/error events alone are not.
                progress.set()
            # Live `error` events are not fatal by themselves (a rejected command,
            # or moderation cutting one utterance); a session that really ends
            # sends `session.closed` or drops the socket, which ends the bridge.
            # https://developers.openai.com/api/docs/guides/live-conversations
            if isinstance(event, UsageEvent):
                billed = event.seconds
            elif isinstance(event, SessionEvent) and event.kind == "started":
                running.session_started.set()
                if not running.greeting_sent:
                    # A configured fixture gives the greeting deterministic
                    # wording and timing; `greeting_delivered` then waits for
                    # the server's `fixture.played` completion event instead of
                    # opening on send. Falls back to the commentary nudge when
                    # no fixture resolves or the play command fails.
                    fixture_b64 = resolve_greeting_fixture(self._settings, running.tenant)
                    notice_b64 = (
                        resolve_recording_notice(self._settings)
                        if self._settings.recording_enabled
                        else None
                    )
                    notice_playing = False
                    # The notice is required inside the recording whether or not
                    # the shop also has a pre-recorded greeting: recording on
                    # with no notice is a caller recorded in silence.
                    if notice_b64 is not None:
                        try:
                            await voice.send_greeting_fixture(
                                notice_b64,
                                event_id=f"notice_{running.session_id}",
                            )
                        except Exception:
                            logger.warning(
                                "Recording notice play failed for %s; greeting follows",
                                running.session_id,
                            )
                        else:
                            notice_playing = True
                            running.notice_sent = True
                            running.notice_seconds = notice_seconds(
                                self._settings, notice_b64
                            )
                            logger.info(
                                "Recording notice playing for %s", running.session_id
                            )
                    if notice_playing:
                        # The greeting follows the notice, but the wait happens
                        # off this event stream: blocking here would mean the
                        # notice's own `fixture.played` is never read.
                        running.greeting_task = asyncio.create_task(
                            self._greet_after_notice(running, voice, deps, fixture_b64)
                        )
                    else:
                        await self._send_greeting(running, voice, deps, fixture_b64)
            elif isinstance(event, SessionEvent) and event.kind == "fixture_played":
                if running.notice_sent and not running.notice_played.is_set():
                    running.notice_played.set()
                elif not running.greeting_delivered.is_set():
                    logger.info("Greeting fixture finished playing for %s", running.session_id)
                    running.greeting_delivered.set()
            elif isinstance(event, SessionEvent) and event.kind == "ended":
                if event.detail == "idle_timeout":
                    idle_ended = True
                else:
                    remote_ended = True

        bridge = VoiceAgentBridge(
            voice,
            deps,
            idle_timeout_seconds=self._settings.realtime_voice_idle_timeout_seconds,
            seen_delegations=running.seen_delegations,
            in_flight_delegations=running.in_flight_delegations,
        )
        # On a reattach this re-issues delegations whose turn was cut off by
        # the dropped socket; on the first attachment the dict is empty.
        bridge.replay_delegations()
        bridge_task = asyncio.create_task(bridge.run(emit))
        stop_task = asyncio.create_task(running.stop.wait())
        wrap_task = asyncio.create_task(self._wrap_up_when_due(running, voice))
        no_start_task = asyncio.create_task(
            self._watch_no_session_start(running, stalled, getattr(voice, "alive", None))
        )
        progress_task = asyncio.create_task(self._watch_stalled_progress(running, progress))
        fixture_task = asyncio.create_task(self._watch_greeting_fixture(running))
        greeting_sent_task = asyncio.create_task(self._watch_greeting_sent(running))
        stalled_task = asyncio.create_task(stalled.wait())
        started = time.monotonic()
        outcome: tuple[EndReason, float] = ("shutdown", billed)
        try:
            max_seconds = running.max_call_seconds or self._settings.phone_max_call_seconds
            timeout = (
                max(0.0, max_seconds - (time.monotonic() - running.started_at))
                if max_seconds
                else None
            )
            done, _ = await asyncio.wait(
                {bridge_task, stop_task, stalled_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if running.stop.is_set():
                outcome = ("shutdown", billed)
            elif not done:
                outcome = ("max_duration", billed)
            elif stalled_task in done:
                outcome = ("no_session_start", billed)
            elif bridge_task in done:
                if idle_ended:
                    outcome = ("idle_timeout", billed)
                elif remote_ended:
                    outcome = ("remote", billed)
                else:
                    if exc := bridge_task.exception():
                        logger.warning(
                            "Bridge raised for %s: %s", running.session_id, type(exc).__name__
                        )
                    outcome = ("sideband_lost", billed)
            else:
                outcome = ("shutdown", billed)
        finally:
            for task in (
                bridge_task,
                stop_task,
                wrap_task,
                no_start_task,
                progress_task,
                fixture_task,
                greeting_sent_task,
                stalled_task,
            ):
                task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(
                    bridge_task,
                    stop_task,
                    wrap_task,
                    no_start_task,
                    progress_task,
                    fixture_task,
                    greeting_sent_task,
                    stalled_task,
                    return_exceptions=True,
                )
        if outcome[1] <= 0.0:
            # No usage event arrived before the call ended. A call that ends
            # early was still billed by the provider, so the wall clock the
            # bridge was up is the floor: reporting zero undercounts the trial
            # and lets a trial line run past its minutes.
            outcome = (outcome[0], max(0.0, time.monotonic() - started))
        return outcome

    async def _watch_no_session_start(
        self,
        running: _RunningCall,
        stalled: asyncio.Event,
        alive: asyncio.Event | None = None,
    ) -> None:
        """Flag the call when no `session.started` arrives after attachment.

        A healthy sideband attachment replays the started event immediately,
        and the greeting nudge gates on it; the Live guide treats
        `session.started` as the point the session becomes operational. Its
        absence means the session never came up (accept can succeed while the
        carrier's media path is dead, leaving a one-way line), so the bridge
        ends the call with reason `no_session_start` and teardown hangs up
        instead of holding until the duration cap. A quiet caller cannot trip
        this: the event is session lifecycle, not caller audio, per the Live
        guide — but provider behavior is only partially observed, so the
        timeout stays well above the healthy attach latency. It waits on
        the started event itself, not on the greeting gate: a started session
        whose greeting is still playing is healthy and must never trip this.
        """
        limit = self._settings.phone_no_session_start_seconds
        if not limit:
            return
        try:
            if alive is None:
                await asyncio.wait_for(running.session_started.wait(), limit)
            else:
                # The server stopped emitting `session.started` to SIP
                # sidebands; any server event proves the session is live, so
                # the watchdog accepts either signal.
                started_wait = asyncio.create_task(running.session_started.wait())
                alive_wait = asyncio.create_task(alive.wait())
                done, pending = await asyncio.wait(
                    (started_wait, alive_wait),
                    timeout=limit,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if not done:
                    raise TimeoutError
        except TimeoutError:
            logger.error(
                "No session.started within %.1fs for %s; ending the call (stalled session)",
                limit,
                running.session_id,
            )
            stalled.set()

    async def _greet_after_notice(
        self, running: _RunningCall, voice, deps, fixture_b64: str | None
    ) -> None:
        await self._await_notice(running)
        await self._send_greeting(running, voice, deps, fixture_b64)

    async def _send_greeting(
        self, running: _RunningCall, voice, deps, fixture_b64: str | None
    ) -> None:
        """Play the greeting, falling back to the spoken nudge, exactly once."""
        greeting_started = time.monotonic()
        if fixture_b64 is not None:
            try:
                await voice.send_greeting_fixture(
                    fixture_b64,
                    event_id=f"greeting_{running.session_id}",
                )
            except Exception:
                logger.warning(
                    "Greeting fixture play failed for %s; falling back to the model "
                    "greeting",
                    running.session_id,
                )
            else:
                running.greeting_sent = True
                # Raw mono PCM16 at 24 kHz: 48000 bytes per second.
                running.greeting_fixture_seconds = (
                    len(base64.b64decode(fixture_b64)) / 48000.0
                )
                running.fixture_sent.set()
                logger.info("Greeting fixture playing for %s", running.session_id)
        if not running.greeting_sent:
            try:
                await voice.send_greeting(
                    greeting_instruction(running.tenant, self._settings),
                    event_id=f"greeting_{running.session_id}",
                )
            except Exception:
                logger.warning("Greeting nudge failed for %s", running.session_id)
            else:
                running.greeting_sent = True
                logger.info("Greeting nudge sent for %s", running.session_id)
            running.greeting_delivered.set()
        self._timing.record(
            "greeting_send", greeting_started, "ok" if running.greeting_sent else "error"
        )
        if running.greeting_sent:
            self._timing.record("answer_to_greeting", running.received_at)

    async def _await_notice(self, running: _RunningCall) -> None:
        """Wait for the notice clip to finish, bounded, before the greeting.

        A lost `fixture.played` must not hold the greeting: the bound is the
        clip length plus the stalled-log margin, and the call continues either
        way. The notice is spoken into an already-running recording, which is
        what the strictest all-party state requires.
        """
        margin = self._settings.phone_stalled_log_seconds or 15.0
        limit = running.notice_seconds + margin
        try:
            await asyncio.wait_for(running.notice_played.wait(), limit)
        except TimeoutError:
            logger.warning(
                "No fixture.played for the recording notice within %.1fs for %s; "
                "playing the greeting anyway",
                limit,
                running.session_id,
            )

    async def _watch_greeting_fixture(self, running: _RunningCall) -> None:
        """Bound the greeting gate when a fixture was sent.

        In fixture mode `greeting_delivered` opens on the server's
        `fixture.played` completion event, so a fixture that is accepted but
        never confirmed would otherwise hold the gate until the duration cap
        (and, when the gate also fed the no-start watchdog, could kill a
        healthy long greeting mid-playback under a mismatched reason). The
        bound is the clip length plus a margin; when it passes without
        `fixture.played`, the gate opens and the call continues with the
        greeting unconfirmed. It never re-nudges: the fixture may actually
        have played while only the event was lost, and a second greeting
        would then be a duplicate. The error log keeps the miss visible.
        """
        await running.fixture_sent.wait()
        margin = self._settings.phone_stalled_log_seconds or 15.0
        limit = running.greeting_fixture_seconds + margin
        try:
            await asyncio.wait_for(running.greeting_delivered.wait(), limit)
        except TimeoutError:
            logger.error(
                "No fixture.played within %.1fs (clip %.1fs + %.1fs margin) for %s; "
                "opening the greeting gate with the fixture unconfirmed",
                limit,
                running.greeting_fixture_seconds,
                margin,
                running.session_id,
            )
            running.greeting_delivered.set()

    async def _watch_greeting_sent(self, running: _RunningCall) -> None:
        """Say so when no greeting went out at all.

        The greeting nudge gates on `session.started`. If the server never sends
        that event on a sideband, nothing greets the caller and, until this
        watcher, nothing said so either. It does not change what the caller
        hears: it makes the silence visible in the log on the first call.
        """
        limit = self._settings.phone_stalled_log_seconds or 15.0
        try:
            await asyncio.wait_for(running.greeting_delivered.wait(), limit)
        except TimeoutError:
            if running.greeting_sent or running.fixture_sent.is_set():
                return
            logger.warning(
                "No greeting went out in the first %.0fs of call %s: session.started "
                "never arrived, so the caller heard no greeting from us",
                limit,
                running.session_id,
            )

    async def _watch_stalled_progress(self, running: _RunningCall, progress: asyncio.Event) -> None:
        """Warn once when a started session shows no voice progress.

        Log-only by design: the Live guide explicitly allows the model to
        stay silent and a quiet caller is legitimate, so missing progress
        must never end a call on its own. The warning exists so a dead media
        path is visible in logs within seconds instead of after the cap.
        """
        limit = self._settings.phone_stalled_log_seconds
        if not limit:
            return
        await running.greeting_delivered.wait()
        try:
            await asyncio.wait_for(progress.wait(), limit)
        except TimeoutError:
            logger.warning(
                "No voice progress (transcripts/delegations/usage) within %.1fs of "
                "session start for %s; possible dead media path or a silent model",
                limit,
                running.session_id,
            )

    async def _wrap_up_when_due(self, running: _RunningCall, voice: SteerableVoiceSession) -> None:
        """Send the once-per-call wrap-up nudge when the cap's last window opens.

        The duration cap is never extended: this only gives the assistant a
        heads-up so it can recap and say goodbye before the hard cutoff. When
        the configured window is larger than the whole budget the instruction
        fires as soon as the greeting has gone out.
        """
        max_seconds = running.max_call_seconds or self._settings.phone_max_call_seconds
        window = self._settings.phone_wrap_up_seconds
        if not max_seconds or not window or running.wrap_up_sent:
            return
        delay = max_seconds - window - (time.monotonic() - running.started_at)
        if delay > 0:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(running.stop.wait(), delay)
            if running.stop.is_set():
                return
        if running.session_started.is_set():
            # The greeting is on its way: in fixture mode the fixture watcher
            # opens this gate even when `fixture.played` is lost, so the wait
            # is already bounded by the clip length.
            await running.greeting_delivered.wait()
        else:
            # Nothing has made the assistant speak yet. A session that never
            # reports `session.started` sends no greeting at all, so an
            # unbounded wait here would hold the wrap-up until the hard cap and
            # cut the caller off with no goodbye. Bound it and say so.
            limit = self._settings.phone_stalled_log_seconds or 15.0
            try:
                await asyncio.wait_for(running.greeting_delivered.wait(), limit)
            except TimeoutError:
                logger.warning(
                    "No greeting before the wrap-up window for %s; sending the "
                    "wrap-up anyway so the call is not cut off mid-conversation",
                    running.session_id,
                )
        if running.wrap_up_sent or running.stop.is_set():
            return
        try:
            await voice.send_instruction(WRAP_UP_INSTRUCTION)
        except Exception as exc:
            logger.warning(
                "Wrap-up instruction failed for %s: %s",
                running.session_id,
                type(exc).__name__,
            )
        else:
            running.wrap_up_sent = True

    async def _fallback(
        self, control: SipCallControl, running: _RunningCall | None = None
    ) -> None:
        """Voice path is gone: transfer to staff if possible, else hang up.

        A failed hang-up here must not be the end of it: teardown skips its own
        hang-up on the reasons that reach this path, so the flag it sets is what
        gets the line released on a second attempt.
        """
        if control.can_transfer:
            try:
                state = await control.transfer_now()
            except Exception:
                # A transfer that raised did not happen. Fall through to the
                # hang-up rather than leaving the line up because of it.
                logger.exception(
                    "Fallback transfer failed%s; hanging up instead",
                    f" for {running.session_id}" if running is not None else "",
                )
                state = "failed"
            if state != "failed":
                return
        try:
            released = await control.hang_up()
        except Exception:
            released = False
        if not released:
            # The control reports failure by returning False as well as by
            # raising: a request that came back 500 leaves the line up just the
            # same, and the retry has to know.
            if running is not None:
                running.hang_up_failed = True
            logger.error(
                "Fallback hang-up failed%s; the carrier may still hold the line",
                f" for {running.session_id}" if running is not None else "",
            )

    async def _run_trial_ended(
        self, running: _RunningCall, call: IncomingSipCall, message: str
    ) -> None:
        """Accept the call, speak the trial-ended message, hang up.

        No receptionist session: the accept body carries the one sentence, the
        sideband only nudges the model to say it, and the call ends. Every step
        is the provider's real interface, so a failure is logged and the line
        is released rather than left off the hook.
        """
        tenant = running.tenant
        session_id = call.session_id
        voice: SteerableVoiceSession | None = None
        answered_at: float | None = None
        try:
            running.control = self._provider.call_control(tenant, session_id)
            await asyncio.wait_for(
                self._provider.accept(
                    tenant,
                    session_id,
                    session=trial_ended_session(self._settings, tenant, message),
                ),
                timeout=15.0,
            )
            answered_at = time.monotonic()
            voice = self._provider.attach(tenant, session_id)
            await voice.start()
            # A trial-ended call is still a recorded call when recording is on,
            # so the notice has to be inside it before the sentence.
            notice_b64 = (
                resolve_recording_notice(self._settings)
                if self._settings.recording_enabled
                else None
            )
            if notice_b64 is not None:
                try:
                    await voice.send_greeting_fixture(
                        notice_b64, event_id=f"notice_{session_id}"
                    )
                except Exception:
                    logger.warning(
                        "Recording notice play failed for trial-ended call %s", session_id
                    )
                else:
                    await self._let_clip_play(
                        running, notice_seconds(self._settings, notice_b64)
                    )
            await voice.send_greeting(message, event_id=f"trial-ended-{session_id}")
            await self._let_message_play(running, message)
        except TimeoutError:
            logger.warning("Trial-ended call %s accept timed out", session_id)
        except Exception as exc:
            logger.warning(
                "Trial-ended call %s failed (%s)", session_id, type(exc).__name__
            )
        finally:
            # A failed release must be visible: silence here reads as a clean
            # call while the line may still be up and billing.
            if running.control is not None:
                try:
                    await running.control.hang_up()
                except Exception as exc:
                    logger.warning(
                        "Trial-ended hang-up failed for %s (%s); the carrier may "
                        "still hold the line",
                        session_id,
                        type(exc).__name__,
                    )
            if voice is not None:
                try:
                    await voice.close()
                except Exception as exc:
                    logger.warning(
                        "Trial-ended sideband close failed for %s (%s)",
                        session_id,
                        type(exc).__name__,
                    )
            self._active.pop(session_id, None)
            await self._release_claim(session_id)
            # A denied call was never granted trial seconds; this is a no-op
            # unless an earlier attempt on the same session held some.
            await self._release_trial_reservation(session_id)
            logger.info("Trial-ended call %s released", session_id)
            # A denied call is still answered and still billed by the provider.
            # Recording nothing left the trial meter untouched and the owner
            # unaware, so repeat calls to a capped line were free and invisible.
            await self._report_trial_ended(
                running,
                call,
                max(0.0, time.monotonic() - answered_at) if answered_at else 0.0,
            )

    async def _report_trial_ended(
        self, running: _RunningCall, call: IncomingSipCall, billed_seconds: float
    ) -> None:
        """Write the denied call's report so the trial meter moves.

        Never raises: the line is already released and the caller is gone, so a
        reporting fault here must not escape the task.
        """
        control = running.control if running.control is not None else NoCallControl()
        try:
            deps = self._deps_for(running, call, control)
        except Exception as exc:
            logger.error(
                "Trial-ended report skipped for %s (%s)",
                call.session_id,
                type(exc).__name__,
            )
            return
        self._attach_reporter(deps, running.tenant)
        try:
            await report_call(
                deps, end_reason="trial_ended", billed_seconds=billed_seconds
            )
        except Exception as exc:
            logger.error(
                "Trial-ended report failed for %s (%s)",
                call.session_id,
                type(exc).__name__,
            )

    async def _let_message_play(self, running: _RunningCall, message: str) -> None:
        """Wait out the spoken sentence, bounded, so the caller is not cut off."""
        await self._let_clip_play(running, trial_message_seconds(message))

    async def _let_clip_play(self, running: _RunningCall, seconds: float) -> None:
        """Wait out a clip already playing, bounded, so the caller is not cut off."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if running.stop.is_set():
                return
            await asyncio.sleep(0.25)

    async def _teardown(
        self,
        running: _RunningCall,
        deps: AgentDependencies | None,
        voice: SteerableVoiceSession | None,
        end_reason: EndReason,
        billed_seconds: float,
    ) -> None:
        """Shielded teardown: cancellation must not skip hang-up/close/summary."""

        async def do_teardown() -> None:
            try:
                await self._teardown_call(running, deps, voice, end_reason, billed_seconds)
            finally:
                self._active.pop(running.session_id, None)

        task = asyncio.create_task(do_teardown())
        self._teardowns.add(task)
        task.add_done_callback(self._teardowns.discard)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Teardown failed for session %s", running.session_id)

    async def _teardown_call(
        self,
        running: _RunningCall,
        deps: AgentDependencies | None,
        voice: SteerableVoiceSession | None,
        end_reason: EndReason,
        billed_seconds: float,
    ) -> None:
        control = running.control
        if control is not None:
            try:
                await control.aclose()
            except Exception as exc:
                logger.warning(
                    "Closing call control failed for %s (%s)",
                    running.session_id,
                    type(exc).__name__,
                )
            if (
                not running.remote_ended
                # _fallback already transferred or hung up on these two paths.
                and end_reason
                not in ("not_owner", "accept_failed", "attach_failed", "sideband_lost")
                and control.transfer_state not in ("requested", "unknown")
            ) or running.hang_up_failed:
                try:
                    released = await control.hang_up()
                except Exception:
                    released = False
                if not released:
                    # The line may still be up and billing. Say so loudly, and
                    # carry on: the sideband still has to close and the report
                    # still has to be written, or the owner sees nothing at all.
                    logger.error(
                        "Hang-up failed for %s; the carrier may still hold the line",
                        running.session_id,
                    )
        if voice is not None:
            try:
                await voice.close()
            except Exception:
                logger.exception("Failed to close sideband session")
        # The line is released and the sideband is closed: this call no longer
        # occupies a concurrency slot, whatever the reporting sinks do next.
        # Holding the slot through a slow sink blocked new callers at the cap.
        self._active.pop(running.session_id, None)
        await self._release_claim(running.session_id)
        try:
            if deps is not None:
                # Reporting must never stop a call from finishing cleanly, and a
                # reporting crash must not be silent: report_call is documented
                # not to raise, so anything here is a real fault worth an
                # exception log.
                try:
                    log_call_summary(deps)
                    await report_call(deps, end_reason=end_reason, billed_seconds=billed_seconds)
                except Exception:
                    logger.exception("Call reporting failed for %s", running.session_id)
        finally:
            # Held until the report is written: the saved usage then includes
            # this call before its reserved seconds stop counting, so the gap
            # between "reservation released" and "usage visible" is closed.
            await self._release_trial_reservation(running.session_id)
        logger.info(
            "Phone call ended: tenant=%s session=%s reason=%s billed=%.1fs transfer=%s",
            running.tenant.id,
            running.session_id,
            end_reason,
            billed_seconds,
            control.transfer_state if control is not None else "none",
        )

    # -- shutdown ---------------------------------------------------------------

    async def aclose(self) -> None:
        """Stop accepting calls, signal active calls to end, and drain tasks."""
        self._closing = True
        for call in self._active.values():
            call.stop.set()
        if self._tasks:
            _, pending = await asyncio.wait(self._tasks, timeout=SHUTDOWN_TIMEOUT_SECONDS)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        # Teardowns run shielded inside the call tasks; wait for in-flight
        # hang-ups/closes so provider clients are not closed underneath them.
        if self._teardowns:
            _, pending = await asyncio.wait(self._teardowns, timeout=TEARDOWN_TIMEOUT_SECONDS)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
