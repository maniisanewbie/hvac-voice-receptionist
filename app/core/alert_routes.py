"""Explicit shop-owned alert destinations. Caller input cannot supply a recipient."""

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.phone import normalize_e164


class EmergencyRouting(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = False
    default_to: str | None = None
    division_field: str = "division"
    by_division: dict[str, str] = Field(default_factory=dict, max_length=20)

    @field_validator("default_to")
    @classmethod
    def phone(cls, value):
        if value is not None and normalize_e164(value) != value:
            raise ValueError("Alert destinations must be canonical E.164 numbers")
        return value

    @field_validator("by_division")
    @classmethod
    def division_phones(cls, value):
        if any(not k.strip() or len(k) > 100 or normalize_e164(v) != v for k, v in value.items()):
            raise ValueError("Division alert routes need named divisions and E.164 numbers")
        return value

    @model_validator(mode="after")
    def configured_when_enabled(self):
        if self.enabled and self.default_to is None:
            raise ValueError("Enabled alerts require a default recipient for unclassified calls")
        return self

    def recipient(self, answers: dict[str, str]) -> str | None:
        return self.by_division.get(answers.get(self.division_field, ""), self.default_to)
