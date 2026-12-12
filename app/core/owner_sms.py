"""Provisioned owner/number bindings. These are never taken from SMS text."""

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.phone import normalize_e164


class OwnerSmsRoute(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = False
    number: str | None = None
    # The number texts arrive on, when it is not the number calls ring on. A
    # toll-free line for texting next to a local voice line is the usual case.
    text_number: str | None = None
    owner_number: str | None = None
    messaging_profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    summaries: bool = True
    chat: bool = True
    allow_tone_changes: bool = False
    daily_outbound_parts: int = Field(default=40, ge=2, le=1000)
    daily_model_requests: int = Field(default=10, ge=0, le=100)

    @property
    def sms_number(self) -> str | None:
        """Where inbound texts are matched and outbound texts come from."""
        return self.text_number or self.number

    @field_validator("number", "owner_number", "text_number")
    @classmethod
    def canonical_phone(cls, value):
        if value is not None and normalize_e164(value) != value:
            raise ValueError("SMS bindings require canonical E.164 numbers")
        return value

    @model_validator(mode="after")
    def complete_binding(self):
        if self.enabled and not (self.number and self.owner_number and self.messaging_profile_id):
            raise ValueError("Enabled owner SMS requires numbers and a dedicated messaging profile")
        if self.number and self.number == self.owner_number:
            raise ValueError("The owner must not be the shop SMS bot number")
        if self.text_number and self.text_number == self.owner_number:
            raise ValueError("The owner must not be the shop texting number")
        return self
