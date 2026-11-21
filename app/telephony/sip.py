"""Parsing of the SIP headers OpenAI forwards in `live.transport.incoming`.

Header values are untrusted caller-supplied metadata: they are only parsed,
never logged verbatim. Per the OpenAI "Telephony and SIP" guide
(https://platform.openai.com/docs/guides/voice-sip?api=live).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.phone import normalize_e164

# RFC 3261 compact forms: the short name maps to the long header name.
_COMPACT_FORMS = {"f": "from", "t": "to", "i": "call-id"}


@dataclass(frozen=True, slots=True)
class SipHeader:
    name: str
    value: str


def header_values(headers: tuple[SipHeader, ...] | list[SipHeader], name: str) -> list[str]:
    """All values for `name`, case-insensitive and honoring compact forms."""
    wanted = _COMPACT_FORMS.get(name.lower(), name.lower())
    return [
        header.value
        for header in headers
        if _COMPACT_FORMS.get(header.name.lower(), header.name.lower()) == wanted
    ]


def uri_phone_number(value: str) -> str | None:
    """Extract an E.164 number from a SIP name-addr or addr-spec, or None.

    Handles `"Dana" <sip:+15555550123@host;transport=tls>;tag=x`,
    `sip:15555550123@host`, `sips:`, and `tel:` forms. Returns None for
    non-numeric users like `proj_...` or `anonymous`.
    """
    match = re.search(r"<([^>]*)>", value)
    uri = match.group(1) if match else value.strip()
    uri = uri.split(";", 1)[0].strip() if match else uri
    lowered = uri.lower()
    if lowered.startswith("tel:"):
        user = uri[4:].split(";", 1)[0]
    elif lowered.startswith("sip:") or lowered.startswith("sips:"):
        user = uri.split(":", 1)[1].split("@", 1)[0].split(";", 1)[0]
    else:
        return None
    return normalize_e164(user, allow_missing_plus=True)


def caller_number(headers: tuple[SipHeader, ...] | list[SipHeader]) -> str | None:
    """Caller's number: P-Asserted-Identity first, then From."""
    for name in ("P-Asserted-Identity", "From"):
        for value in header_values(headers, name):
            number = uri_phone_number(value)
            if number is not None:
                return number
    return None


def called_number(headers: tuple[SipHeader, ...] | list[SipHeader]) -> str | None:
    """Dialed number: To first, then P-Called-Party-ID.

    With Telnyx's "Translated Number" set to the OpenAI project id, `To`
    usually carries `proj_...` rather than the DID, hence the fallback.
    """
    for name in ("To", "P-Called-Party-ID"):
        for value in header_values(headers, name):
            number = uri_phone_number(value)
            if number is not None:
                return number
    return None


def sip_call_id(headers: tuple[SipHeader, ...] | list[SipHeader]) -> str | None:
    values = header_values(headers, "Call-ID")
    return values[0] if values else None

