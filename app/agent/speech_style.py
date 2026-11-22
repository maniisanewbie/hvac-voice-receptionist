"""Conservative cleanup of stock backend lead-ins, never caller facts.

This does not alter audio or guarantee how the separate voice model performs.
Keep standalone acknowledgements and meaningful yes/no/booking confirmations.
"""

from __future__ import annotations

import re

_STOCK_LEAD_IN = re.compile(
    r"^(?:okay|ok|got it|certainly|absolutely|sure|thanks for sharing|"
    r"thank you for providing that information)[.,!:]\s+",
    re.IGNORECASE,
)


def clean_spoken_reply(text: str) -> str:
    original = text.strip()
    result = original
    for _ in range(3):
        candidate = _STOCK_LEAD_IN.sub("", result, count=1).lstrip()
        if candidate == result or not candidate:
            break
        result = candidate
    return result or original
