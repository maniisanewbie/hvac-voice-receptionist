"""WebSocket endpoint bridging the browser client to a voice session.

This is the browser channel: audio is relayed through this server. Phone calls
arrive over direct SIP instead (see `app.telephony` and `app.calls.phone`) and
reuse the same `VoiceAgentBridge` and agent.

Client protocol: the client sends binary frames of mono PCM16 audio at
`SAMPLE_RATE`; the server sends binary frames of synthesized PCM16 audio and
JSON text frames of type `transcript`, `status`, `usage`, `intake`, or `error`.
"""

import asyncio
import contextlib
import logging
import math
import time
from typing import Annotated

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, WebSocketException, status
from starlette.websockets import WebSocketState

from app.agent.dependencies import AgentDependencies
from app.api.routes import voice_gate
from app.calls.bridge import VoiceAgentBridge
from app.calls.summary import log_call_summary
from app.reporting.report import report_call, reporter_for
from app.scheduling.calendar import calendar_for
from app.telephony.call import CallContext
from app.tenants.models import Tenant, openai_api_key_for
from app.voice.openai_live import OpenAILiveVoiceSession
from app.voice.session import (
    AudioOutputEvent,
    DelegationRequestEvent,
    SessionEvent,
    TranscriptEvent,
    UsageEvent,
    VoiceEvent,
    VoiceSession,
    VoiceSessionError,
    VoiceSessionFactory,
)

logger = logging.getLogger(__name__)

router = APIRouter()

GENERIC_FAILURE = "The voice session failed unexpectedly. Check the server logs."


async def get_tenant(websocket: WebSocket) -> Tenant:
    """Resolve `?tenant=<id>` (or the default tenant) for this connection."""
    registry = websocket.app.state.tenants
    tenant_id = websocket.query_params.get("tenant")
    tenant = (
        await registry.get(tenant_id) if tenant_id is not None else await registry.get_default()
    )
    if tenant is None or not tenant.enabled:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Unknown tenant.")
    if tenant.owner_sms.allow_tone_changes:
        from app.owner_sms import apply_owner_tone

        try:
            tenant = await apply_owner_tone(tenant, websocket.app.state.settings)
        except Exception:
            raise WebSocketException(
                code=status.WS_1013_TRY_AGAIN_LATER, reason="Shop settings unavailable."
            ) from None
    return tenant


async def get_agent_dependencies(
    websocket: WebSocket, tenant: Annotated[Tenant, Depends(get_tenant)]
) -> AgentDependencies | None:
    """Build per-call agent dependencies; None when the reasoning agent is off."""
    agent = websocket.app.state.agent
    if agent is None:
        return None
    pool = getattr(websocket.app.state, "agents", None)
    if pool is not None:
        agent = pool.for_tenant(tenant)
    return AgentDependencies(
        settings=websocket.app.state.settings,
        agent=agent,
        business=tenant.business,
        emergency_routing=tenant.emergency_alerts,
        call=CallContext(channel="browser", tenant_id=tenant.id),
        tenant=tenant,
        calendar=calendar_for(tenant, websocket.app.state.settings),
        reporter=reporter_for(tenant, websocket.app.state.settings),
        unified_store=getattr(websocket.app.state, "unified_sms_store", None),
    )


def get_voice_session_factory() -> VoiceSessionFactory:
    """Return the voice session constructor used for new connections."""
    return OpenAILiveVoiceSession


TenantDep = Annotated[Tenant, Depends(get_tenant)]
AgentDeps = Annotated[AgentDependencies | None, Depends(get_agent_dependencies)]
SessionFactory = Annotated[VoiceSessionFactory, Depends(get_voice_session_factory)]


async def _send_error(websocket: WebSocket, message: str) -> None:
    with contextlib.suppress(Exception):
        await websocket.send_json({"type": "error", "message": message})


def billed_seconds_for_session(
    *, last_usage_seconds: float | None, elapsed_seconds: float, cap_seconds: float
) -> float:
    """Seconds to bill for one browser session; never None.

    The provider's last usage event is the billed figure whenever one arrived.
    A session that dies before its first usage event has no such figure, so the
    wall clock stands in, capped at the session's own cap. A saved report must
    never carry an unknown duration: one None used to disable the whole shop's
    trial read until that report aged out (see app/calls/trial.py).
    """
    if (
        last_usage_seconds is not None
        and math.isfinite(last_usage_seconds)
        and last_usage_seconds > 0
    ):
        return last_usage_seconds
    elapsed = elapsed_seconds if math.isfinite(elapsed_seconds) else 0.0
    elapsed = max(0.0, elapsed)
    if cap_seconds and math.isfinite(cap_seconds) and cap_seconds > 0:
        return min(elapsed, cap_seconds)
    return elapsed


@router.websocket("/ws/voice")
async def voice_ws(
    websocket: WebSocket,
    tenant: TenantDep,
    deps: AgentDeps,
    session_factory: SessionFactory,
) -> None:
    settings = websocket.app.state.settings
    if not tenant.coverage.covers(tenant.business.timezone):
        await websocket.close(code=1008)
        return
    expected = settings.browser_channel_token
    if expected is not None and not voice_gate.tokens_match(
        voice_gate.provided_token(websocket.cookies, websocket.headers),
        expected.get_secret_value(),
    ):
        await websocket.close(code=1008)
        return
    limit = settings.browser_max_concurrent_sessions
    active = getattr(websocket.app.state, "browser_active_sessions", 0)
    if limit > 0 and active >= limit:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    if deps is None:
        await _send_error(
            websocket,
            "Reasoning agent is not configured (missing REALTIME_VOICE_API_KEY).",
        )
        await websocket.close(code=1011)
        return
    if openai_api_key_for(tenant, settings) is None:
        await _send_error(
            websocket, "Realtime voice is not configured (missing REALTIME_VOICE_API_KEY)."
        )
        await websocket.close(code=1011)
        return

    websocket.app.state.browser_active_sessions = (
        getattr(websocket.app.state, "browser_active_sessions", 0) + 1
    )
    started_at = time.monotonic()
    last_usage_seconds: float | None = None
    voice = session_factory(settings, tenant)

    async def send_intake() -> None:
        await websocket.send_json({"type": "intake", "intake": deps.intake.model_dump(mode="json")})

    bridge = VoiceAgentBridge(
        voice,
        deps,
        idle_timeout_seconds=settings.realtime_voice_idle_timeout_seconds,
        max_session_seconds=settings.browser_max_session_seconds,
        on_turn_complete=send_intake,
    )

    async def emit(event: VoiceEvent) -> None:
        nonlocal last_usage_seconds
        if isinstance(event, AudioOutputEvent):
            await websocket.send_bytes(event.data)
        elif isinstance(event, TranscriptEvent):
            await websocket.send_json(
                {"type": "transcript", "role": event.role, "text": event.text}
            )
        elif isinstance(event, DelegationRequestEvent):
            await websocket.send_json({"type": "status", "kind": "thinking", "detail": None})
        elif isinstance(event, SessionEvent):
            await websocket.send_json(
                {"type": "status", "kind": event.kind, "detail": event.detail}
            )
        elif isinstance(event, UsageEvent):
            last_usage_seconds = event.seconds
            await websocket.send_json({"type": "usage", "seconds": event.seconds})

    async def client_to_voice() -> None:
        pending = b""
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            chunk = message.get("bytes")
            if not chunk:
                continue
            data = pending + chunk
            aligned = len(data) - len(data) % 2
            pending = data[aligned:]
            if aligned:
                await voice.send_audio(data[:aligned])

    tasks: list[asyncio.Task[None]] = []
    try:
        await voice.start()
        await emit(SessionEvent(kind="started"))
        tasks = [
            asyncio.create_task(client_to_voice()),
            asyncio.create_task(bridge.run(emit)),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        pass
    except VoiceSessionError as exc:
        logger.warning("Voice session error: %s", exc)
        await _send_error(websocket, str(exc))
    except Exception:
        logger.exception("Voice session failed")
        await _send_error(websocket, GENERIC_FAILURE)
    finally:
        websocket.app.state.browser_active_sessions -= 1
        billed_seconds = billed_seconds_for_session(
            last_usage_seconds=last_usage_seconds,
            elapsed_seconds=time.monotonic() - started_at,
            cap_seconds=settings.browser_max_session_seconds,
        )
        # Shielded so teardown completes even if this handler is cancelled:
        # an unclosed GPT-Live session keeps billing until it times out.
        await asyncio.shield(
            asyncio.create_task(_teardown(tasks, voice, websocket, deps, billed_seconds))
        )


async def _teardown(
    tasks: list[asyncio.Task[None]],
    voice: VoiceSession,
    websocket: WebSocket,
    deps: AgentDependencies,
    billed_seconds: float,
) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    try:
        await voice.close()
    except Exception:
        logger.exception("Failed to close voice session")
    log_call_summary(deps)
    await report_call(deps, billed_seconds=billed_seconds)
    if websocket.client_state is WebSocketState.CONNECTED:
        with contextlib.suppress(Exception):
            await websocket.close()
