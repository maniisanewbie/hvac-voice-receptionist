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


# Addresses that turn an email into a text on someone's phone. Sending a call
# report to one of these is texting, so the same switch has to govern it.
CARRIER_GATEWAY_DOMAINS = frozenset(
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
    }
)


def is_carrier_gateway(address: str) -> bool:
    """True when this email address is a carrier's email-to-SMS gateway."""
    if "@" not in address:
        return False
    domain = address.rsplit("@", 1)[1].strip().lower()
    return domain in CARRIER_GATEWAY_DOMAINS


def sms_sending_allowed(settings: Any) -> bool:
    """True only when the deployment has clearly switched texting on.

    A settings object without the attribute (an older build, a stub in a test)
    reads as off, which is the safe direction.
    """
    if settings is None:
        return False
    return parse_switch(getattr(settings, "sms_outbound_enabled", False))
