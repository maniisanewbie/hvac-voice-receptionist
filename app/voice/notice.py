"""The recorded notice played at the very start of a recorded call.

Washington requires that the announcement be inside the recording
(RCW 9.73.030(3)), so the notice is a clip of its own, played before the
approved greeting and never edited into it. A missing clip is not an error
that ends a call: recording is simply not switched on without it.
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

NOTICE_TEXT = "This call is recorded."
# Raw mono PCM16 little-endian at 24 kHz, the Live fixture contract.
BYTES_PER_SECOND = 48000
MAX_SECONDS = 8


def resolve_recording_notice(settings) -> str | None:
    """Base64 of the notice clip, or None when it is not configured/readable."""
    path = getattr(settings, "recording_notice_file", "") or ""
    if not path:
        return None
    try:
        data = Path(path).read_bytes()
    except OSError:
        logger.warning("Recording notice clip is not readable: %s", path)
        return None
    if not data or len(data) % 2 or len(data) > MAX_SECONDS * BYTES_PER_SECOND * 2:
        logger.warning("Recording notice clip has the wrong size: %s", path)
        return None
    return base64.b64encode(data).decode()


def notice_seconds(settings, audio_b64: str) -> float:
    """Length of the notice clip, for bounding the wait before the greeting."""
    return len(base64.b64decode(audio_b64)) / BYTES_PER_SECOND
