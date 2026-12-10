"""Telnyx recordings: find the one for a call, mint a link, delete one.

Real calls run Telnyx to OpenAI over SIP, so there is no Call Control leg to
start a recording on. Recording is enabled on the number itself and the audio
is found afterwards through the Recordings API by the two numbers and the time
window, then played through a link minted at the moment someone taps it.
"""

from __future__ import annotations

import logging
from datetime import datetime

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


async def find_recording(
    api_key: str,
    *,
    from_number: str,
    to_number: str,
    started_at: datetime,
    ended_at: datetime,
    expected_seconds: float | None = None,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Return the recording id for one call, or None.

    Filters by both numbers and the call window, then prefers the recording
    whose duration is closest to what the call billed. Never raises.
    """
    params = {
        "filter[from]": from_number,
        "filter[to]": to_number,
        "filter[created_at][gte]": started_at.isoformat(),
        "filter[created_at][lte]": ended_at.isoformat(),
        "page[size]": "10",
    }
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
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
        ]
        if not candidates:
            return None
        if expected_seconds and len(candidates) > 1:

            def distance(item: dict) -> float:
                millis = item.get("duration_millis")
                if not isinstance(millis, (int, float)):
                    return float("inf")
                return abs(millis / 1000.0 - expected_seconds)

            candidates.sort(key=distance)
        return candidates[0]["id"]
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
