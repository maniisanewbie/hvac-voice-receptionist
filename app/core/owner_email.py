"""The shop's own email address for owner alerts. Never taken from a call or text."""

import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

ADDRESS_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[A-Za-z]{2,}$")


class OwnerEmailRoute(BaseModel):
    """An extra channel for the same owner alerts the text message carries."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = False
    address: str | None = Field(default=None, max_length=254)
    alerts: bool = True

    @model_validator(mode="after")
    def complete_binding(self):
        if self.enabled:
            if not self.address:
                raise ValueError("Enabled owner email requires an address")
            if not ADDRESS_RE.match(self.address):
                raise ValueError("The owner email address is not a plain email address")
        if self.address is not None and self.address != self.address.strip().lower():
            raise ValueError("The owner email address must be lower case and trimmed")
        return self
