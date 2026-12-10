"""One switch that stops every outbound text.

Texting is off unless the deployment says otherwise. The flag defaults to
False, and anything that is not a clear yes (unset, blank, misspelt, a value
of the wrong type) counts as no, so a bad edit or a missing variable can only
ever leave texting off.

Every module that posts to the carrier's message endpoint asks this first, so
there is one place to turn texting off and no path around it. That includes
the emergency alert to the owner: with the switch off, nobody is texted, and
the call report records the alert as `disabled` so the silence is visible
rather than mysterious.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Only these read as "yes". Everything else, including near-misses, is a no.
TRUE_WORDS = frozenset({"1", "true", "yes", "on", "y", "t"})
FALSE_WORDS = frozenset({"", "0", "false", "no", "off", "n", "f", "none", "null"})


def parse_switch(value: Any) -> bool:
    """Read a switch value the fail-closed way: unclear means off."""
    if value is True:
        return True
    if value is False or value is None:
        return False
    if isinstance(value, int) and not isinstance(value, bool):
        return value == 1
    if isinstance(value, str):
        word = value.strip().lower()
        if word in TRUE_WORDS:
            return True
        if word not in FALSE_WORDS:
            logger.warning(
                "SMS_OUTBOUND_ENABLED=%r is not a clear yes or no; texting stays off",
                value,
            )
        return False
    return False


# Domains that turn an email into a text on someone's phone. Matching is on
# the domain SUFFIX, so sms.txt.att.net and txt.att.net. both land, and a
# subdomain cannot slip past a list written as exact strings.
CARRIER_GATEWAY_SUFFIXES = frozenset(
    {
        "txt.att.net",
        "mms.att.net",
        "vtext.com",
        "vzwpix.com",
        "tmomail.net",
        "messaging.sprintpcs.com",
        "pm.sprint.com",
        "mymetropcs.com",
        "email.uscc.net",
        "msg.fi.google.com",
        "sms.cricketwireless.net",
        "myboostmobile.com",
        "pcs.rogers.com",
        "txt.bell.ca",
        "text.rogers.com",
        "sms.telus.com",
        "fido.ca",
        "msg.telus.com",
        "vmobl.com",
        "text.republicwireless.com",
        "mmst5.tracfone.com",
        "sms.sprintpcs.com",
    }
)

# Only the domain decides whether an address becomes a text. A numeric local
# part alone does not: 2025503595@student.annauniv.edu is a person's inbox, and
# holding it would silence the owner's own alerts.


def _domain_of(address: str) -> str:
    cleaned = address.strip().strip("<>").strip()
    while cleaned.endswith("."):
        cleaned = cleaned[:-1]
    if "@" not in cleaned:
        return ""
    return cleaned.rsplit("@", 1)[1].strip().lower().rstrip(".")


def is_carrier_gateway(address: str) -> bool:
    """True when this email address is, or very likely is, an email-to-SMS gateway."""
    domain = _domain_of(address)
    if not domain:
        return False
    for suffix in CARRIER_GATEWAY_SUFFIXES:
        if domain == suffix or domain.endswith("." + suffix):
            return True
    # A numeric local part used to be enough on its own, which held ordinary
    # addresses like 2025503595@student.annauniv.edu and silenced the owner's
    # own alerts. Only the domain decides now.
    return False


# Domains that must never receive an owner alert in any switch state. This one
# was Consumer Cellular's email-to-SMS gateway, but the domain was re-registered
# in June 2025 by an unrelated owner: mail sent there reaches a stranger, not a
# phone. Do not re-add it as a gateway; it is a block, not a route.
BLOCKED_RECIPIENT_DOMAINS = frozenset({"mailmymobile.net"})


def is_blocked_recipient(address: str) -> bool:
    """True for an address that must never be mailed, whatever the switch says."""
    domain = _domain_of(address)
    return any(
        domain == blocked or domain.endswith("." + blocked)
        for blocked in BLOCKED_RECIPIENT_DOMAINS
    )


def gateway_recipients(addresses: Any) -> list[str]:
    """The addresses in a recipient list that would arrive as a text."""
    return [address for address in addresses if is_carrier_gateway(str(address))]


def sms_sending_allowed(settings: Any) -> bool:
    """True only when the deployment has clearly switched texting on.

    A settings object without the attribute (an older build, a stub in a test)
    reads as off, which is the safe direction.
    """
    if settings is None:
        return False
    return parse_switch(getattr(settings, "sms_outbound_enabled", False))
