"""Tenant models: one HVAC company per tenant on a shared deployment."""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.business.profile import BusinessProfile
from app.core.alert_routes import EmergencyRouting
from app.core.booking import BookingRules
from app.core.config import Settings
from app.core.owner_email import OwnerEmailRoute
from app.core.owner_sms import OwnerSmsRoute
from app.core.phone import normalize_e164
from app.core.workflow import CoveragePolicy
from app.owner_auth import valid_password_hash

TenantId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")]

_URI_SCHEME = re.compile(r"^(sips?|tel):", re.IGNORECASE)


def _blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _resolve_env_secret(value: object) -> object:
    """Resolve "env:VAR_NAME" references from the process environment.

    Keeps real tenant secrets out of the committed tenants file; missing or
    blank environment values resolve to None (tenant falls back to the
    platform-level setting).
    """
    if isinstance(value, str) and value.startswith("env:"):
        env_value = os.environ.get(value[4:], "")
        return env_value if env_value.strip() else None
    return value


class JsonlReportingConfig(BaseModel):
    """Append each finished-call report as one JSON line to `path`.

    Relative paths resolve against the server working directory. Report lines
    contain caller PII — keep the file out of version control.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["jsonl"]
    path: Path


class EmailReportingConfig(BaseModel):
    """Email each finished-call report to the shop (e.g. the owner's mailbox,
    or a carrier email-to-SMS gateway address like 3175550100@txt.att.net).

    Uses the platform SMTP_* credentials; delivery stays dry-run until
    REPORT_EMAIL_DRY_RUN=false with SMTP_USERNAME and SMTP_PASSWORD set.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["email"]
    to: list[str] = Field(min_length=1)


ReportingConfig = Annotated[
    JsonlReportingConfig | EmailReportingConfig, Field(discriminator="type")
]
"""Where a tenant's finished-call reports go: `jsonl` file or `email`."""


class LocalCalendarConfig(BaseModel):
    """A JSONL queue of pending appointment requests — the offline stand-in."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["local"]
    path: Path


class GoogleCalendarConfig(BaseModel):
    """The contractor's own Google Calendar, reached through a service account.

    Exactly one credential source is required: `service_account_json` (the key
    file's contents) or `service_account_file` (a path to it, resolved against
    the server working directory). The contractor shares their calendar with
    the service-account email with "Make changes to events".
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["google"]
    calendar_id: str = Field(min_length=1)
    booking_rules: BookingRules = Field(default_factory=BookingRules)
    service_account_json: SecretStr | None = None
    service_account_file: Path | None = None

    @model_validator(mode="after")
    def _exactly_one_credential(self) -> GoogleCalendarConfig:
        if (self.service_account_json is None) == (self.service_account_file is None):
            raise ValueError(
                "Google calendar needs exactly one of service_account_json or service_account_file"
            )
        return self

    @field_validator("service_account_json", mode="before")
    @classmethod
    def _blank_secret_to_none(cls, value: object) -> object:
        return _blank_to_none(value)


CalendarConfig = Annotated[LocalCalendarConfig | GoogleCalendarConfig, Field(discriminator="type")]
"""The tenant's work calendar for appointment requests: `local` or `google`."""


# What a caller hears when the trial is over. The caller is the shop's customer,
# not a party to the trial: the message says the line cannot take the call and
# sends them to the shop, and never mentions a trial, a bill or a cap. The shop
# owner sees the trial state on the portal, not here.
DEFAULT_TRIAL_ENDED_MESSAGE = (
    "Thanks for calling. We cannot take calls on this line right now. "
    "Please contact the shop directly."
)


class TrialConfig(BaseModel):
    """Free-trial limits for one tenant; absent means no trial cap.

    Usage is the tenant's billed seconds since `started_at`. Once usage
    reaches `max_minutes`, or the clock passes `ends_at`, new calls hear
    `ended_message` and hang up instead of starting an agent session.
    `max_call_seconds` additionally caps each individual call during the
    trial. The caps are never extended.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    started_at: datetime
    ends_at: datetime
    max_minutes: float = Field(gt=0)
    max_call_seconds: float = Field(gt=0)
    ended_message: str = DEFAULT_TRIAL_ENDED_MESSAGE

    @field_validator("started_at", "ends_at")
    @classmethod
    def _aware_datetimes(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("trial timestamps must carry a timezone offset")
        return value

    @model_validator(mode="after")
    def _ends_after_start(self):
        if self.ends_at <= self.started_at:
            raise ValueError("trial ends_at must be after started_at")
        return self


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
    coverage: CoveragePolicy = Field(default_factory=CoveragePolicy)
    emergency_alerts: EmergencyRouting = Field(default_factory=EmergencyRouting)
    owner_sms: OwnerSmsRoute = Field(default_factory=OwnerSmsRoute)
    owner_email: OwnerEmailRoute = Field(default_factory=OwnerEmailRoute)
    dashboard_password_hash: SecretStr | None = None
    phone_numbers: tuple[str, ...] = ()
    voice: str | None = None
    # Extra instructions for this shop, appended to the receptionist prompt.
    # Never a replacement: filling this in adds to what the assistant knows,
    # it cannot delete the rules that make it a receptionist.
    instructions: str = ""
    # This shop's prompt mode: "product" answers as a real receptionist,
    # "demo" is a pitch line. Unset means the deployment default (PROMPT_MODE),
    # so one deployment can host a real shop and a demo line at once.
    mode: Literal["product", "demo"] | None = None
    greeting: str = ""
    greeting_fixture_file: str | None = None
    transfer_target_uri: str | None = None
    max_concurrent_calls: int | None = Field(default=None, ge=1)
    openai_api_key: SecretStr | None = None
    openai_webhook_secret: SecretStr | None = None
    # The OpenAI project this shop's number is translated to. Telnyx's
    # "Translated Number" replaces the dialled number with the project id, so
    # this is what identifies the shop when the shared webhook receives its
    # call. Without it, a second shop's calls cannot be told apart from the
    # first shop's.
    openai_project_id: str | None = None
    # Exactly one shop may own the shared line: calls that carry neither a
    # dialled number nor a project id land there. Every other shop needs its
    # own webhook path, project id or dialled number, or its calls are refused
    # instead of being answered as another shop.
    owns_shared_line: bool = False
    reporting: ReportingConfig | None = None
    calendar: CalendarConfig | None = None
    trial: TrialConfig | None = None

    @field_validator("dashboard_password_hash")
    @classmethod
    def valid_dashboard_hash(cls, value):
        if value is not None and not valid_password_hash(value.get_secret_value()):
            raise ValueError("Dashboard credentials must be a supported scrypt hash, not plaintext")
        return value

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

    @field_validator("openai_project_id", mode="before")
    @classmethod
    def _valid_project_id(cls, value: object) -> object:
        value = _blank_to_none(value)
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"proj_[A-Za-z0-9]{4,}", value):
            raise ValueError("openai_project_id must look like proj_xxxx")
        return value

    @field_validator("voice", "transfer_target_uri", "greeting_fixture_file", mode="before")
    @classmethod
    def _blank_str_to_none(cls, value: object) -> object:
        return _blank_to_none(value)

    @field_validator("openai_api_key", "openai_webhook_secret", mode="before")
    @classmethod
    def _blank_secret_to_none(cls, value: object) -> object:
        return _resolve_env_secret(_blank_to_none(value))

    @field_validator("reporting", "calendar", "trial", mode="before")
    @classmethod
    def _blank_config_to_none(cls, value: object) -> object:
        return _blank_to_none(value)


class TenantsFile(BaseModel):
    """Schema of the JSON file loaded by `load_tenant_registry`."""

    model_config = ConfigDict(extra="forbid")

    tenants: list[Tenant] = Field(min_length=1)

    @model_validator(mode="after")
    def _one_shared_line_owner(self) -> TenantsFile:
        owners = [tenant.id for tenant in self.tenants if tenant.owns_shared_line]
        if len(owners) > 1:
            raise ValueError(
                "Only one shop can own the shared line; these all claim it: "
                + ", ".join(owners)
            )
        project_ids = [t.openai_project_id for t in self.tenants if t.openai_project_id]
        duplicates = {value for value in project_ids if project_ids.count(value) > 1}
        if duplicates:
            raise ValueError(
                "Two shops claim the same OpenAI project id: " + ", ".join(sorted(duplicates))
            )
        return self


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
