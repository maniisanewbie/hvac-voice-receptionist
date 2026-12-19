"""Telnyx recordings: find the one for a call, mint a link, delete one.

Real calls run Telnyx to OpenAI over SIP, so there is no Call Control leg to
start a recording on. Recording is enabled on the number itself and the audio
is found afterwards through the Recordings API by the two numbers and the time
window, then played through a link minted at the moment someone taps it.

Identity is the open problem. The numbers and the window are a search filter,
not proof: the same caller can dial twice inside one window, and this call has
no Telnyx identifier we have verified end to end. So a lookup that returns more
than one recording attaches nothing. Duration is never used to choose between
candidates: the closest length is a guess, and a wrong guess is another caller's
audio saved permanently against this call.

Telnyx documents an exact filter, `filter[sip_call_id]`, on
https://developers.telnyx.com/api-reference/call-recordings/list-all-call-recordings
(fields also include call_session_id, call_leg_id and call_control_id). It is
not used yet: the SIP Call-ID OpenAI forwards in `live.transport.incoming` has
not been verified to be the same value Telnyx records, and the app does not
store it on the call. Until that is verified against a real call, playback
stays off rather than guessing.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx

logger = logging.getLogger(__name__)

RECORDINGS_URL = "https://api.telnyx.com/v2/recordings"
_TIMEOUT = httpx.Timeout(8.0)
# The download links Telnyx hands back are presigned S3 URLs. The webhook copy
# is documented as valid for ten minutes, so never store one: mint on demand.
_MAX_PAGES = 1


def _client(client: httpx.AsyncClient | None) -> tuple[httpx.AsyncClient, bool]:
    if client is not None:
        return client, False
    return httpx.AsyncClient(timeout=_TIMEOUT), True


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def _download_from(data: dict) -> str | None:
    urls = data.get("download_urls")
    if not isinstance(urls, dict):
        return None
    for fmt in ("mp3", "wav"):
        candidate = urls.get(fmt)
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _inside_window(item: dict, started_at: datetime, ended_at: datetime) -> bool:
    """True only when the recording's own start falls inside the search window."""
    raw = item.get("recording_started_at") or item.get("created_at")
    if not isinstance(raw, str) or not raw:
        return False
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return started_at <= moment <= ended_at


async def find_recording(
    api_key: str,
    *,
    from_number: str,
    to_number: str,
    started_at: datetime,
    ended_at: datetime,
    sip_call_id: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Return the recording id for one call, or None.

    Filters by both numbers and the call window, re-checks each recording's own
    start time against that window, and attaches one only when exactly one
    survives. Two candidates mean the identity is unproven, so nothing is
    returned. Never raises.
    """
    params = {
        "filter[from]": from_number,
        "filter[to]": to_number,
        "filter[created_at][gte]": started_at.isoformat(),
        "filter[created_at][lte]": ended_at.isoformat(),
        "page[size]": "10",
    }
    if sip_call_id:
        # The carrier's own identifier for this call: an exact filter, not a
        # search window. When it is present the numbers and the window are
        # still sent, but identity comes from this value.
        params["filter[sip_call_id]"] = sip_call_id
    http, owns = _client(client)
    try:
        response = await http.get(
            RECORDINGS_URL, params=params, headers=_headers(api_key)
        )
        if not response.is_success:
            logger.warning(
                "Recording lookup rejected: status %s", response.status_code
            )
            return None
        data = response.json().get("data")
        if not isinstance(data, list):
            return None
        candidates = [
            item
            for item in data
            if isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and item["id"]
            # The time filter is a query parameter this app has not seen the
            # server honour, so the window is re-checked here. A recording that
            # cannot be placed inside it is not a candidate.
            and _inside_window(item, started_at, ended_at)
        ]
        if sip_call_id and candidates:
            matched = [
                item
                for item in candidates
                if item.get("sip_call_id") in (None, sip_call_id)
            ]
            if len(matched) == 1:
                return matched[0]["id"]
            logger.warning(
                "Recording lookup by SIP Call-ID returned %s candidates; nothing attached",
                len(matched),
            )
            return None
        if len(candidates) == 1:
            return candidates[0]["id"]
        if candidates:
            # Two calls from one number inside the window. Picking by closest
            # duration would attach audio on a guess.
            logger.warning(
                "Recording lookup ambiguous: %s candidates in the window; nothing attached",
                len(candidates),
            )
        return None
    except Exception as exc:
        logger.warning("Recording lookup error: %s", type(exc).__name__)
        return None
    finally:
        if owns:
            await http.aclose()


async def download_url(
    api_key: str, recording_id: str, *, client: httpx.AsyncClient | None = None
) -> str | None:
    """Mint a fresh download link for one recording, or None.

    The link is a presigned URL that expires in minutes; hand it to the person
    who tapped the page and never store or text it. Never raises.
    """
    http, owns = _client(client)
    try:
        response = await http.get(
            f"{RECORDINGS_URL}/{recording_id}", headers=_headers(api_key)
        )
        if response.status_code == 404:
            logger.info("Recording %s no longer exists", recording_id)
            return None
        if not response.is_success:
            logger.warning(
                "Recording link rejected: status %s", response.status_code
            )
            return None
        data = response.json().get("data")
        if not isinstance(data, dict):
            return None
        return _download_from(data)
    except Exception as exc:
        logger.warning("Recording link error: %s", type(exc).__name__)
        return None
    finally:
        if owns:
            await http.aclose()


async def delete_recording(
    api_key: str, recording_id: str, *, client: httpx.AsyncClient | None = None
) -> str:
    """Delete one recording. Returns deleted, missing or failed. Never raises."""
    http, owns = _client(client)
    try:
        response = await http.delete(
            f"{RECORDINGS_URL}/{recording_id}", headers=_headers(api_key)
        )
        if response.is_success:
            return "deleted"
        if response.status_code == 404:
            return "missing"
        logger.warning("Recording delete rejected: status %s", response.status_code)
        return "failed"
    except Exception as exc:
        logger.warning("Recording delete error: %s", type(exc).__name__)
        return "failed"
    finally:
        if owns:
            await http.aclose()
