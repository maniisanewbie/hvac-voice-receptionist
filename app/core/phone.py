"""Phone number normalization shared by SIP parsing and tenant configuration."""

from __future__ import annotations

import re

_SEPARATORS = re.compile(r"[\s.\-()]+")
_E164 = re.compile(r"^\+([1-9]\d{6,14})$")


def normalize_e164(raw: str, *, allow_missing_plus: bool = False) -> str | None:
    """Normalize `raw` to E.164 form (`+` plus 7-15 digits), or None if invalid.

    With `allow_missing_plus`, a bare string of 11-15 digits is accepted and
    prefixed with `+` (carrier headers often drop the sign).
    """
    candidate = _SEPARATORS.sub("", raw.strip())
    match = _E164.match(candidate)
    if match:
        return "+" + match.group(1)
    if allow_missing_plus and candidate.isdigit() and 11 <= len(candidate) <= 15:
        return "+" + candidate
    return None

