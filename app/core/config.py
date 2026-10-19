from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, Field, SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

GroqReasoningEffort = Literal["none", "default", "low", "medium", "high"]
OpenAIReasoningEffort = Literal["none", "low", "medium", "high", "xhigh"]
ReasoningProvider = Literal["openai", "groq"]

DEFAULT_BUSINESS_NAME = "Your HVAC Company"
DEFAULT_ASSISTANT_NAME = "Riley"
DEFAULT_BUSINESS_HOURS = "Monday to Friday, 8 AM to 6 PM, with 24/7 emergency service"
DEFAULT_TIMEZONE = "America/New_York"


def validate_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown IANA timezone: {value!r}") from exc
    return value


IanaTimezone = Annotated[str, AfterValidator(validate_timezone)]


class Settings(BaseSettings):
    """Application configuration loaded from environment variables / .env.

    The realtime voice model and the reasoning model are configured
    independently: `realtime_voice_model` belongs to the voice/session layer;
    `reasoning_provider` picks the PydanticAI agent's backend — `openai`
    (`openai_reasoning_model`, authenticated with `realtime_voice_api_key`) or
    `groq` (`groq_model` with `groq_api_key`).

    GPT-Live bills for the whole session duration, not just speech, so voice
    sessions end after `realtime_voice_idle_timeout_seconds` without
    conversation activity (0 disables the timeout); phone calls additionally
    end after `phone_max_call_seconds` (0 disables).

    `business_*` fields describe the HVAC company the receptionist answers for
    in single-tenant mode. `tenants_file` switches to multi-tenant mode.
    `webhook_only` exposes just the phone webhook routes (no browser,
    health, or API documentation) for publicly exposed phone deployments.

    `call_report_path` / `work_calendar_path` are the platform-level fallbacks
    for call reporting and pending appointment requests (per-tenant `reporting`
    / `calendar` blocks override them). Both are opt-in: unset means reporting
    is off and appointment requests stay in the intake — nothing fires for
    test calls until configured.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    reasoning_provider: ReasoningProvider = "openai"
    openai_reasoning_model: str = "gpt-5.4-mini"
    openai_reasoning_effort: OpenAIReasoningEffort | None = "none"
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_reasoning_effort: GroqReasoningEffort | None = "low"
    realtime_voice_api_key: SecretStr | None = None
    realtime_voice_model: str = "gpt-live-1"
    realtime_voice_voice: str = "marin"
    realtime_voice_idle_timeout_seconds: float = Field(default=30.0, ge=0, allow_inf_nan=False)
    openai_webhook_secret: SecretStr | None = None

    tenants_file: Path | None = None
    tenants_reload_interval_seconds: float = Field(default=5.0, ge=0, allow_inf_nan=False)
    default_tenant_id: str | None = None
    webhook_only: bool = False
    business_transfer_target_uri: str | None = None
    phone_max_call_seconds: float = Field(default=1800.0, ge=0, allow_inf_nan=False)
    phone_max_concurrent_calls: int = Field(default=0, ge=0)

    business_name: str = DEFAULT_BUSINESS_NAME
    business_assistant_name: str = DEFAULT_ASSISTANT_NAME
    business_service_area: str = ""
    business_hours: str = DEFAULT_BUSINESS_HOURS
    business_timezone: str = DEFAULT_TIMEZONE

    # Call reporting (JSONL of finished calls) and work calendar (JSONL queue
    # of pending appointment requests). Both contain caller PII once enabled.
    call_report_path: Path | None = None
    work_calendar_path: Path | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _blank_means_default(cls, value: object, info: ValidationInfo) -> object:
        """Treat empty env values as unset so `.env.example` blanks keep defaults."""
        if isinstance(value, str) and not value.strip() and info.field_name is not None:
            return cls.model_fields[info.field_name].default
        return value

    @field_validator("business_timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        return validate_timezone(value)

    def reasoning_api_key(self) -> SecretStr | None:
        """API key for the selected reasoning provider (None: agent disabled)."""
        if self.reasoning_provider == "groq":
            return self.groq_api_key
        return self.realtime_voice_api_key

    @property
    def reasoning_key_name(self) -> str:
        return "GROQ_API_KEY" if self.reasoning_provider == "groq" else "REALTIME_VOICE_API_KEY"


def get_settings() -> Settings:
    return Settings()
