"""The shop's own email address for owner alerts. Never taken from a call or text."""

import logging
import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

ADDRESS_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[A-Za-z]{2,}$")


class OwnerEmailRoute(BaseModel):
    """An extra channel for the same owner alerts the text message carries."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = False
    address: str | None = Field(default=None, max_length=254)
    # A second inbox so one bounce cannot silence every owner alert.
    also_send_to: list[str] = Field(default_factory=list, max_length=3)
    alerts: bool = True

    def recipients(self) -> list[str]:
        """Every address, primary first, without duplicates."""
        seen: list[str] = []
        for value in [self.address, *self.also_send_to]:
            if value and value not in seen:
                seen.append(value)
        return seen

    @model_validator(mode="after")
    def complete_binding(self):
        if self.enabled:
            if not self.address:
                raise ValueError("Enabled owner email requires an address")
            if not ADDRESS_RE.match(self.address):
                raise ValueError("The owner email address is not a plain email address")
        for value in [self.address, *self.also_send_to]:
            if value is None:
                continue
            if value != value.strip().lower():
                raise ValueError("The owner email address must be lower case and trimmed")
            if not ADDRESS_RE.match(value):
                raise ValueError("The owner email address is not a plain email address")
            # A digits-only local part is how an email-to-SMS gateway usually
            # looks. It is not refused, but it leaves a trace so an unlisted
            # carrier domain does not disappear silently.
            if value.split("@", 1)[0].isdigit():
                logger.warning(
                    "Owner email %s has a digits-only local part: if that domain is a "
                    "carrier gateway, alerts to it are held while texting is off",
                    value,
                )
        return self
