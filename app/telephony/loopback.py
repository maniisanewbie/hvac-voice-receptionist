"""Loopback test-call playback anchored to the Telnyx answer webhook.

Test-only helper. When ``TELNYX_API_KEY`` and ``TELNYX_LOOPBACK_PLAYBACK_URL``
are set, the ``/webhooks/telnyx`` sink answers a ``call.answered`` event by
starting playback of the prepared caller clip on that leg through the Call
Control API. The second value accepts a media URL or a Telnyx media-storage
name (the proven shape for uploaded clips). Firing at the webhook anchors
the clip's built-in silence lead-in to the real answer moment, so caller
speech lands right as the greeting fixture finishes instead of an operator
racing the greeting with manual API calls. Both unset keeps the sink a pure
ack.
"""

import logging

import httpx

from app.telephony.recording import command_id_for

logger = logging.getLogger(__name__)

# httpx logs every request line (full URL) at INFO. The playback URL embeds
# the leg's call_control_id, so keep request logging at WARNING.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

PLAYBACK_START_URL = (
    "https://api.telnyx.com/v2/calls/{call_control_id}/actions/playback_start"
)
_TIMEOUT = httpx.Timeout(5.0)


async def start_loopback_playback(
    call_control_id: str,
    *,
    api_key: str,
    media_url: str,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Fire ``playback_start`` for one answered leg; True on a 2xx response.

    ``media_url`` accepts either a real URL (sent as ``media_url``) or a
    Telnyx media-storage name (sent as ``media_name``), which is the proven
    shape for clips uploaded to Telnyx. Never raises: the webhook ack must
    not depend on a test helper. Logs the outcome status only, never the
    key, the URL, or the payload.
    """
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=_TIMEOUT)
    media = (
        {"media_url": media_url}
        if media_url.startswith(("http://", "https://"))
        else {"media_name": media_url}
    )
    body = {**media, "command_id": command_id_for("playback_start", call_control_id)}
    try:
        response = await http.post(
            PLAYBACK_START_URL.format(call_control_id=call_control_id),
            json=body,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if response.is_success:
            logger.info("Loopback playback started (status %s)", response.status_code)
            return True
        logger.warning(
            "Loopback playback_start rejected: status %s", response.status_code
        )
        return False
    except Exception as exc:
        logger.warning("Loopback playback_start error: %s", type(exc).__name__)
        return False
    finally:
        if owns_client:
            await http.aclose()
