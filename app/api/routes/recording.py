"""The owner's recording link: one short code, a fresh Telnyx URL on tap.

The code is what goes in the text. It is not a login and not a signed blob:
it is a random capability that expires in a day, and the page mints the real
download link at the moment it is opened, because Telnyx's own link dies in
minutes and anyone holding it could open it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.admin.ui import shell
from app.api.routes.admin_context import _client, _rate_ok
from app.reporting import recordings
from app.telephony.recordings_api import download_url, find_recording

router = APIRouter()
logger = logging.getLogger(__name__)

# A recording code is a capability. Guessing one is worth slowing down, and a
# person opening their own link twice a minute is not.
RECORDING_READ_LIMIT = 20

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
    "frame-ancestors 'none'",
}


def _page(title: str, message: str, status: int) -> HTMLResponse:
    body = f"<h1>{escape(title)}</h1><p>{escape(message)}</p>"
    return HTMLResponse(
        shell(title, body, brand="ServiceRing call recording"),
        status_code=status,
        headers=HEADERS,
    )


@router.get("/r/{code}", include_in_schema=False)
async def recording_link(request: Request, code: str) -> Response:
    if not _rate_ok(f"recording:{_client(request)}", RECORDING_READ_LIMIT):
        return _page(
            "Too many tries",
            "That is a lot of recording links in a short time. Wait a minute and open "
            "the link again.",
            429,
        )
    settings = getattr(request.app.state, "settings", None)
    index = recordings.get_index() or (recordings.index_for(settings) if settings else None)
    if index is None or not getattr(settings, "recording_enabled", False):
        return _page(
            "Recording not available",
            "Call recording is switched off for this line, so there is nothing to play.",
            404,
        )
    if not code.replace("-", "").replace("_", "").isalnum() or len(code) > 24:
        logger.warning("Recording link refused: malformed code from %s", _client(request))
        return _page("Recording not available", "That link is not one we issued.", 404)
    link = await index.by_code(code)
    if link is None:
        logger.warning("Recording link refused: unknown code from %s", _client(request))
        return _page("Recording not available", "That link is not one we issued.", 404)
    if link.deleted_at is not None:
        return _page(
            "Recording deleted",
            "This recording has been deleted. Ask the shop if you need the call details.",
            410,
        )
    if link.expires_at <= datetime.now(UTC):
        return _page(
            "Link expired",
            "This recording link has expired. Ask the shop to send a new one.",
            410,
        )
    api_key = getattr(settings, "telnyx_api_key", None)
    if api_key is None:
        return _page(
            "Recording not available",
            "Recording playback is not configured on this line.",
            503,
        )
    key = api_key.get_secret_value()
    # A pinned id skips the selector below entirely. Ids pinned before the
    # selector required a unique candidate came from a closest-duration guess,
    # so they are not proof of identity; see the recording-off gate in
    # docs/first-client-runbook.md before any playback is enabled.
    recording_id = link.recording_id
    if recording_id is None:
        if not (link.from_number and link.to_number and link.started_at):
            return _page(
                "No recording for this call",
                "We have no recording details for this call. If it just ended, try again "
                "in a minute.",
                404,
            )
        # The stored window is a search filter padded around the call, never a
        # duration and never an identity. One match attaches; two attach nothing.
        recording_id = await find_recording(
            key,
            from_number=link.from_number,
            to_number=link.to_number,
            started_at=link.started_at,
            ended_at=link.ended_at or link.started_at,
            sip_call_id=link.sip_call_id,
        )
        if recording_id is not None:
            await index.set_recording_id(link.tenant_id, link.call_id, recording_id)
    if recording_id is None:
        return _page(
            "No recording for this call",
            "No single recording is matched to this call yet. If it just ended, try again "
            "in a minute. If the caller dialled more than once, ask the shop: this page "
            "will not guess which audio belongs to this call.",
            404,
        )
    url = await download_url(key, recording_id)
    if url is None:
        return _page(
            "Recording not available",
            "The recording could not be fetched. It may have been deleted, or the link "
            "may have expired. Ask the shop for a new one.",
            502,
        )
    return RedirectResponse(url, status_code=302, headers=HEADERS)
