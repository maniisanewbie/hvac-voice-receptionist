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


def uri_user(value: str) -> str | None:
    """The user part of a SIP name-addr or addr-spec, or None.

    Handles `"Dana" <sip:+15555550123@host;transport=tls>;tag=x`,
    `sip:15555550123@host`, `sips:`, and `tel:` forms.
    """
    match = re.search(r"<([^>]*)>", value)
    uri = match.group(1) if match else value.strip()
    uri = uri.split(";", 1)[0].strip() if match else uri
    lowered = uri.lower()
    if lowered.startswith("tel:"):
        return uri[4:].split(";", 1)[0]
    if lowered.startswith("sip:") or lowered.startswith("sips:"):
        return uri.split(":", 1)[1].split("@", 1)[0].split(";", 1)[0]
    return None


def uri_phone_number(value: str) -> str | None:
    """Extract an E.164 number from a SIP name-addr or addr-spec, or None.

    Returns None for non-numeric users like `proj_...` or `anonymous`.
    """
    user = uri_user(value)
    if user is None:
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


_PROJECT_ID = re.compile(r"^proj_[A-Za-z0-9]{4,}$")


def sip_project_id(headers: tuple[SipHeader, ...] | list[SipHeader]) -> str | None:
    """The OpenAI project id the call was addressed to, when the carrier sent it.

    Telnyx's "Translated Number" rewrites the dialled number to the OpenAI
    project id, so `To` carries `proj_...` instead of the DID. That id still
    says which shop's number was dialled, as long as each shop's number is
    translated to its own project.
    """
    for name in ("To", "P-Called-Party-ID"):
        for value in header_values(headers, name):
            user = uri_user(value)
            if user is not None and _PROJECT_ID.match(user):
                return user
    return None


def sip_call_id(headers: tuple[SipHeader, ...] | list[SipHeader]) -> str | None:
    """The SIP Call-ID the carrier sent; Telnyx records the same value.

    It is the only identifier this call has that Telnyx also holds, so it is
    what the recording lookup matches on when it is present.
    """
    for value in header_values(headers, "Call-ID"):
        candidate = value.split(";")[0].strip()
        if candidate:
            return candidate
    return None

