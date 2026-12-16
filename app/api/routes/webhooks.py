"""HTTP endpoints for OpenAI signed webhooks (e.g. `live.transport.incoming`).

Two routes: `POST /webhooks/openai` (resolve the tenant from the call itself)
and `POST /webhooks/openai/{tenant_id}` (pin the tenant in the URL, the
recommended multi-tenant setup with one OpenAI project per tenant).
"""

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse

from app.api.routes.owner_sms import verified
from app.calls.phone import PhoneCallService
from app.core.config import Settings, get_settings
from app.telephony.loopback import start_loopback_playback
from app.telephony.recording import parse_recording_saved, start_call_recording
from app.voice.notice import resolve_recording_notice

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_WEBHOOK_BYTES = 1_048_576


async def _receive(request: Request, tenant_id: str | None) -> JSONResponse:
    service: PhoneCallService | None = getattr(request.app.state, "phone_calls", None)
    if service is None:
        return JSONResponse({"status": "not_configured"}, status_code=503)

    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_WEBHOOK_BYTES:
                return JSONResponse({"status": "too_large"}, status_code=413)
        except ValueError:
            pass
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WEBHOOK_BYTES:
            return JSONResponse({"status": "too_large"}, status_code=413)
        body.extend(chunk)

    result = await service.receive_webhook(bytes(body), request.headers, tenant_id=tenant_id)
    return JSONResponse({"status": result.status}, status_code=result.http_status)


@router.post("/webhooks/openai")
async def openai_webhook(request: Request) -> JSONResponse:
    return await _receive(request, tenant_id=None)


@router.post("/webhooks/openai/{tenant_id}")
async def openai_tenant_webhook(
    request: Request, tenant_id: Annotated[str, Path()]
) -> JSONResponse:
    return await _receive(request, tenant_id=tenant_id)


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


@router.post("/webhooks/telnyx")
async def telnyx_webhook(request: Request) -> JSONResponse:
    """Telnyx Call Control event sink for outbound test-call legs.

    Acknowledges events with a 200 and no commands so the outbound leg stays
    up while the real call flows through OpenAI; the leg itself is managed
    via the Call Control API (hangup). Logs only the event type, never phone
    numbers or payloads.

    Test-only loopback helper: with `TELNYX_API_KEY` and
    `TELNYX_LOOPBACK_PLAYBACK_URL` configured, a `call.answered` event also
    starts playback of the prepared caller clip on that leg, anchored to the
    webhook so no operator timing is needed. Unset keeps this a pure ack.

    Call recording: with `RECORDING_ENABLED` and `TELNYX_API_KEY` set, a
    `call.answered` event also starts recording on that leg (default-off;
    Telnyx bills recording storage). `call.recording.saved` events are
    parsed and logged; recordings are retrieved from Telnyx storage.
    """
    settings = _settings(request)
    public_key = settings.telnyx_call_webhook_public_key
    if not public_key:
        return JSONResponse({"status": "not_configured"}, status_code=503)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_WEBHOOK_BYTES:
            return JSONResponse({"status": "too_large"}, status_code=413)
        raw.extend(chunk)
    if not verified(
        bytes(raw),
        request.headers.get("telnyx-signature-ed25519"),
        request.headers.get("telnyx-timestamp"),
        public_key,
    ):
        return JSONResponse({"status": "unauthorized"}, status_code=403)

    event_type = "unknown"
    call_control_id: str | None = None
    payload: dict | None = None
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            payload = body
            data = body.get("data")
            if isinstance(data, dict):
                record = data.get("event_type")
                if isinstance(record, str) and record:
                    event_type = record
                event_payload = data.get("payload")
                if isinstance(event_payload, dict):
                    leg = event_payload.get("call_control_id")
                    if isinstance(leg, str) and leg:
                        call_control_id = leg
    except Exception:
        pass
    logger.info("Telnyx call-control event: %s", event_type)

    if event_type == "call.answered" and call_control_id is not None:
        media_url = settings.telnyx_loopback_playback_url
        api_key = settings.telnyx_api_key
        if media_url and api_key is not None:
            await start_loopback_playback(
                call_control_id,
                api_key=api_key.get_secret_value(),
                media_url=media_url,
            )
        # Inbound call recording: default-off, and only with a Telnyx API
        # key configured. Never blocks the ack; recordings land in Telnyx
        # storage and surface as call.recording.saved events below.
        if settings.recording_enabled and api_key is not None:
            # The notice has to be inside the recording, and a clip that cannot
            # be read cannot be played. `app/voice/notice.py` states the rule:
            # recording is simply not switched on without it. Starting the
            # recording anyway recorded the caller in silence.
            if resolve_recording_notice(settings) is None:
                logger.error(
                    "RECORDING_ENABLED with no readable notice clip: not recording this call"
                )
            else:
                await start_call_recording(
                    call_control_id,
                    api_key=api_key.get_secret_value(),
                    channels=settings.recording_channels,
                    recording_format=settings.recording_format,
                )
    if event_type == "call.recording.saved" and payload is not None:
        saved = parse_recording_saved(payload)
        if saved is not None:
            logger.info(
                "Call recording saved (duration_ms=%s, url=%s)",
                saved.duration_millis,
                "yes" if saved.recording_url else "no",
            )
    return JSONResponse({"status": "ok"}, status_code=200)

