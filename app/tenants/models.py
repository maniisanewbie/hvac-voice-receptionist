"""Tenant models: one HVAC company per tenant on a shared deployment."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
)

from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.core.phone import normalize_e164

TenantId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")]

_URI_SCHEME = re.compile(r"^(sips?|tel):", re.IGNORECASE)


def _blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


class ReportingConfig(BaseModel):
    """Where a tenant's finished-call reports go; `jsonl` appends to `path`.

    Relative paths resolve against the server working directory. Report lines
    contain caller PII — keep the file out of version control.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["jsonl"] = "jsonl"
    path: Path


class CalendarConfig(BaseModel):
    """The tenant's work calendar for appointment requests.

    `local` appends pending requests as JSON lines to `path` — the stand-in
    until a real calendar provider (e.g. `google`) joins this union.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["local"] = "local"
    path: Path


class Tenant(BaseModel):
    """One HVAC company: business persona plus routing and credentials.

    `phone_numbers` are dialed numbers (E.164) that route calls to this tenant.
    `openai_api_key` / `openai_webhook_secret` override the platform-level
    credentials so a tenant can use its own OpenAI project.
    `greeting_fixture_file` overrides the platform greeting clip for this
    tenant. `calendar` and
    `reporting` override the platform work calendar / call-report destination;
    unset means the env-level settings apply (and no reporting fires at all
    when nothing is configured anywhere).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: TenantId
    business: BusinessProfile
    enabled: bool = True
    phone_numbers: tuple[str, ...] = ()
    voice: str | None = None
    greeting_fixture_file: str | None = None
    transfer_target_uri: str | None = None
    max_concurrent_calls: int | None = Field(default=None, ge=1)
    openai_api_key: SecretStr | None = None
    openai_webhook_secret: SecretStr | None = None
    reporting: ReportingConfig | None = None
    calendar: CalendarConfig | None = None

    @field_validator("phone_numbers", mode="before")
    @classmethod
    def _normalize_numbers(cls, value: object) -> object:
        if not isinstance(value, (list, tuple)):
            return value
        normalized: list[str] = []
        for raw in value:
            number = normalize_e164(raw) if isinstance(raw, str) else None
            if number is None:
                raise ValueError(f"Invalid E.164 phone number: {raw!r}")
            if number not in normalized:
                normalized.append(number)
        return tuple(normalized)

    @field_validator("transfer_target_uri")
    @classmethod
    def _valid_transfer_uri(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(ch.isspace() for ch in value):
            raise ValueError("Transfer target URI must not contain whitespace.")
        if value.lower().startswith("tel:"):
            if normalize_e164(value[4:]) is None:
                raise ValueError("tel: transfer target must be a valid E.164 number.")
            return value
        if _URI_SCHEME.match(value) and len(value.split(":", 1)[1]) > 0:
            return value
        raise ValueError("Transfer target URI must be tel:+E164 or a non-empty sip:/sips: URI.")

    @field_validator("voice", "transfer_target_uri", "greeting_fixture_file", mode="before")
    @classmethod
    def _blank_str_to_none(cls, value: object) -> object:
        return _blank_to_none(value)

    @field_validator("openai_api_key", "openai_webhook_secret", mode="before")
    @classmethod
    def _blank_secret_to_none(cls, value: object) -> object:
        return _blank_to_none(value)

    @field_validator("reporting", "calendar", mode="before")
    @classmethod
    def _blank_config_to_none(cls, value: object) -> object:
        return _blank_to_none(value)


class TenantsFile(BaseModel):
    """Schema of the JSON file loaded by `load_tenant_registry`."""

    model_config = ConfigDict(extra="forbid")

    tenants: list[Tenant] = Field(min_length=1)


def openai_api_key_for(tenant: Tenant | None, settings: Settings) -> SecretStr | None:
    """Tenant-specific OpenAI key, falling back to REALTIME_VOICE_API_KEY."""
    if tenant is not None and tenant.openai_api_key is not None:
        return tenant.openai_api_key
    return settings.realtime_voice_api_key


def openai_webhook_secret_for(tenant: Tenant | None, settings: Settings) -> SecretStr | None:
    """Tenant-specific webhook secret, falling back to OPENAI_WEBHOOK_SECRET."""
    if tenant is not None and tenant.openai_webhook_secret is not None:
        return tenant.openai_webhook_secret
    return settings.openai_webhook_secret
