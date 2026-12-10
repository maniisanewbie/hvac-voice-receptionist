"""Inbound call recording via the Telnyx Call Control API.

Off by default (``settings.recording_enabled``). When enabled and a Telnyx
API key is configured, the ``/webhooks/telnyx`` sink starts recording on
each answered leg (dual-channel mp3 by default). Recordings land in Telnyx
storage and surface on ``call.recording.saved`` webhooks; retrieval stays
in the Telnyx portal until an admin view is built.

API shape verified against developers.telnyx.com (Call Commands, Recording
start): POST /v2/calls/{call_control_id}/actions/record_start with
``channels`` (single|dual, default single), ``format`` (wav|mp3, default
wav), optional ``play_beep``.
"""

import logging
import uuid
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

# httpx logs every request line (full URL) at INFO. The record URL embeds
# the leg's call_control_id, so keep request logging at WARNING.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

RECORD_START_URL = (
    "https://api.telnyx.com/v2/calls/{call_control_id}/actions/record_start"
)
_TIMEOUT = httpx.Timeout(5.0)
_COMMAND_NAMESPACE = uuid.UUID("6f1c2a52-7d54-4c3e-9a0b-3f5b0d9e8a11")


def command_id_for(action: str, call_control_id: str) -> str:
    """Stable id for one command on one leg.

    Telnyx ignores a repeated ``command_id`` on the same ``call_control_id``,
    so a legitimately redelivered webhook cannot start a second recording or
    playback. Derived, not stored: it survives restarts and replicas.
    """
    return str(uuid.uuid5(_COMMAND_NAMESPACE, f"{action}:{call_control_id}"))


async def start_call_recording(
    call_control_id: str,
    *,
    api_key: str,
    channels: str = "dual",
    recording_format: str = "mp3",
    max_length_seconds: int = 1800,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Fire ``record_start`` for one answered leg; True on a 2xx response.

    Never raises: the webhook ack must not depend on recording. Logs the
    outcome status only, never the key, the leg id, or the payload.
    """
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=_TIMEOUT)
    try:
        response = await http.post(
            RECORD_START_URL.format(call_control_id=call_control_id),
            json={
                "channels": channels,
                "format": recording_format,
                # Bound the file to the call cap so a stuck leg cannot record
                # for hours. 0 would mean no limit at all.
                "max_length": max_length_seconds,
                "command_id": command_id_for("record_start", call_control_id),
            },
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if response.is_success:
            logger.info("Call recording started (status %s)", response.status_code)
            return True
        logger.warning(
            "Call recording record_start rejected: status %s", response.status_code
        )
        return False
    except Exception as exc:
        logger.warning("Call recording record_start error: %s", type(exc).__name__)
        return False
    finally:
        if owns_client:
            await http.aclose()


@dataclass(frozen=True)
class RecordingSaved:
    """Parsed ``call.recording.saved`` webhook facts."""

    call_control_id: str
    recording_url: str | None
    duration_millis: int | None


def parse_recording_saved(payload: dict) -> RecordingSaved | None:
    """Extract recording facts from a ``call.recording.saved`` envelope.

    Returns None for anything that is not a recording-saved event or lacks
    a leg id. Prefers the authenticated download URLs (mp3, then wav), then
    the public URL variant.
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("event_type") != "call.recording.saved":
        return None
    event_payload = data.get("payload")
    if not isinstance(event_payload, dict):
        return None
    call_control_id = event_payload.get("call_control_id")
    if not isinstance(call_control_id, str) or not call_control_id:
        return None
    url: str | None = None
    for key in ("recording_urls", "public_recording_urls"):
        urls = event_payload.get(key)
        if isinstance(urls, dict):
            for fmt in ("mp3", "wav"):
                candidate = urls.get(fmt)
                if isinstance(candidate, str) and candidate:
                    url = candidate
                    break
        if url:
            break
    duration = event_payload.get("duration_millis")
    return RecordingSaved(
        call_control_id=call_control_id,
        recording_url=url,
        duration_millis=duration if isinstance(duration, int) else None,
    )
