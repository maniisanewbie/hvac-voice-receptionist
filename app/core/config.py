from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.alert_routes import EmergencyRouting
from app.core.owner_sms import OwnerSmsRoute
from app.core.workflow import CoveragePolicy, IntakeQuestion

OpenAIReasoningEffort = Literal["none", "low", "medium", "high", "xhigh"]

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
    `openai_reasoning_model` is the PydanticAI agent's backend, authenticated
    with `realtime_voice_api_key`.

    GPT-Live bills for the whole session duration, not just speech, so voice
    sessions end after `realtime_voice_idle_timeout_seconds` without
    conversation activity (0 disables the timeout); phone calls additionally
    end after `phone_max_call_seconds` (0 disables). A configured cap below
    `phone_min_viable_call_seconds` cannot survive accept+attach latency, so
    such calls are rejected with SIP 486 at admission instead of being picked
    up and immediately cut off; the cap itself is never extended. In the last
    `phone_wrap_up_seconds` before that cap the call gets one wrap-up
    instruction so the assistant can recap and say goodbye (0 disables).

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

    openai_reasoning_model: str = "gpt-5.4-mini"
    openai_reasoning_effort: OpenAIReasoningEffort | None = "none"
    realtime_voice_api_key: SecretStr | None = None
    realtime_voice_model: str = "gpt-live-1"
    realtime_voice_voice: str = "gleam"
    realtime_voice_idle_timeout_seconds: float = Field(default=30.0, ge=0, allow_inf_nan=False)
    # OpenAI-side session storage on SIP accepts. When true, OpenAI keeps the
    # call recording and conversation for 30 days (downloadable, forkable);
    # when false no call content is retained. Default off per the user's
    # choice (Dec 7), matching Telnyx call recording being switched off.
    realtime_store_sessions: bool = False
    # Voice provider registry id (app.voice.provider). Only "openai" exists
    # today; the registry is the single choke point for adding another.
    voice_provider: str = "openai"
    openai_webhook_secret: SecretStr | None = None

    tenants_file: Path | None = None
    tenants_reload_interval_seconds: float = Field(default=5.0, ge=0, allow_inf_nan=False)
    default_tenant_id: str | None = None
    webhook_only: bool = False
    business_transfer_target_uri: str | None = None
    phone_max_call_seconds: float = Field(default=1800.0, ge=0, allow_inf_nan=False)
    phone_min_viable_call_seconds: float = Field(default=20.0, ge=0, allow_inf_nan=False)
    phone_max_concurrent_calls: int = Field(default=0, ge=0)
    phone_wrap_up_seconds: float = Field(default=45.0, ge=0, allow_inf_nan=False)
    phone_no_session_start_seconds: float = Field(default=10.0, ge=0, allow_inf_nan=False)
    phone_stalled_log_seconds: float = Field(default=15.0, ge=0, allow_inf_nan=False)
    phone_greeting_fixture_base64_file: Path | None = None
    phone_greeting_fixture_file: str = ""

    # Loopback test-call helper (test only). When both are set, the
    # /webhooks/telnyx sink answers a `call.answered` event by starting
    # playback of the prepared caller clip on that leg via the Call Control
    # API, anchoring the clip's timing to the answer webhook instead of an
    # operator racing the greeting. Unset keeps the sink a pure ack.
    telnyx_api_key: SecretStr | None = None
    telnyx_call_webhook_public_key: str | None = None
    telnyx_loopback_playback_url: str | None = None
    # The openai-sip voice connection a shop's number is attached to, so calls
    # reach the agent. Set once per account; the admin page wires numbers to it.
    telnyx_voice_connection_id: str | None = None

    # Inbound call recording (Telnyx Call Control). Off by default: Telnyx
    # bills recording storage, so it is enabled deliberately. When on and a
    # telnyx_api_key is configured, the /webhooks/telnyx sink starts
    # recording on each answered leg; recordings land in Telnyx storage and
    # surface on call.recording.saved webhooks.
    recording_enabled: bool = False
    recording_channels: Literal["single", "dual"] = "dual"
    recording_format: Literal["wav", "mp3"] = "mp3"
    # Recordings are deleted this many days after the call, by a daily job.
    recording_retention_days: int = Field(default=30, ge=1, le=365)
    # The owner's link is a short code in a text; it stops working after this.
    recording_link_ttl_seconds: int = Field(default=86400, ge=300, le=2592000)
    # Spoken once at the start of the call, inside the recording, before the
    # approved greeting. Raw mono PCM16 little-endian at 24 kHz, like the
    # greeting clip. Empty or missing means recording must not be switched on.
    recording_notice_file: str = ""
    recording_notice_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    # Public origin the owner's phone can reach, e.g.
    # https://servicering-hvac3.<region>.azurecontainerapps.io. No trailing
    # slash. Empty means no recording link is texted.
    public_base_url: str | None = None

    # Browser voice channel safeguards. Unset/zero keeps local development
    # open; set them before exposing a keyed deployment publicly. The token
    # is checked from an HttpOnly cookie or Authorization header and never
    # appears in URLs or logs.
    browser_channel_token: SecretStr | None = None
    browser_max_session_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    browser_max_concurrent_sessions: int = Field(default=0, ge=0)

    business_name: str = DEFAULT_BUSINESS_NAME
    business_assistant_name: str = DEFAULT_ASSISTANT_NAME
    business_service_area: str = ""
    business_hours: str = DEFAULT_BUSINESS_HOURS
    business_timezone: str = DEFAULT_TIMEZONE
    business_services: tuple[str, ...] = ()
    business_tone: str = "Warm, calm and concise"
    business_custom_script: str = ""
    business_intake_questions: tuple[IntakeQuestion, ...] = ()
    business_coverage: CoveragePolicy = Field(default_factory=CoveragePolicy)
    business_emergency_alerts: EmergencyRouting = Field(default_factory=EmergencyRouting)
    business_dashboard_password_hash: SecretStr | None = None
    business_owner_sms: OwnerSmsRoute = Field(default_factory=OwnerSmsRoute)
    # One switch for every outbound text. Off unless the deployment says
    # otherwise, and anything that is not a clear yes reads as off.
    sms_outbound_enabled: bool = False
    owner_sms_enabled: bool = False
    owner_sms_dry_run: bool = True
    # Owner alerts can also go by email. Off until a shop is given an address, and
    # dry run by default so a test run never mails a real person.
    owner_email_enabled: bool = False
    owner_email_dry_run: bool = True
    owner_email_sink_path: str | None = None
    # One SMTP setup for every email path, declared once. The transport follows
    # the port: 465 is implicit TLS (SMTP_SSL), anything else is a plain
    # connection upgraded with STARTTLS when `smtp_starttls` is on. Declaring the
    # same fields twice let the later declaration silently win, which is how the
    # port and the password type drifted apart from what the sender expected.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str | None = None
    owner_sms_api_key: SecretStr | None = None
    owner_sms_public_key: str | None = None
    owner_sms_llm_enabled: bool = False
    owner_sms_model: str = Field(default="gpt-6-luna", min_length=1, max_length=128)
    owner_sms_poll_seconds: float = Field(default=2, ge=0.1, le=60)
    owner_sms_model_timeout_seconds: float = Field(default=8, ge=0.1, le=15)

    # Unified customer/owner SMS test console and shared contact memory.
    # Everything is off, token-gated, mock-disabled and dry-run by default.
    unified_sms_enabled: bool = False
    unified_sms_allow_mock: bool = False
    unified_sms_allow_ephemeral: bool = False
    unified_sms_auto_reply: bool = False
    unified_sms_dry_run: bool = True
    unified_sms_api_key: SecretStr | None = None
    unified_sms_public_key: str | None = None
    unified_sms_viewer_token: SecretStr | None = None
    unified_sms_test_customer_number: str | None = None
    unified_sms_retention_days: int = Field(default=28, ge=1, le=365)
    # Caller data does not accumulate: per-call intake state and finished call
    # reports are deleted once they are older than these windows.
    call_state_retention_days: int = Field(default=90, ge=1, le=3650)
    report_retention_days: int = Field(default=180, ge=1, le=3650)
    # Owner conversation: a model may word the answer, but every fact comes
    # from the shop's stored records. Off by default, like every paid path.
    owner_chat_enabled: bool = False
    owner_chat_model: str = Field(default="", max_length=128)
    sms_chat_enabled: bool = False
    sms_chat_model: str = Field(default="", max_length=128)
    sms_chat_auto_reply: bool = False
    sms_chat_dry_run: bool = True
    sms_chat_timeout_seconds: float = Field(default=8, ge=0.1, le=15)
    sms_chat_max_reply_chars: int = Field(default=306, ge=80, le=900)
    sms_chat_context_max_chars: int = Field(default=4000, ge=500, le=8000)
    # One number carries every shop's texts, so a text is matched to a shop by
    # who sent it. Calls keep one number per shop, because the dialled number is
    # the shop's identifier there.
    sms_shared_number: str | None = None
    sms_shared_profile_id: str | None = None
    # Sweep for stored texts that never got an answer (crash between store and reply).
    sms_sweep_enabled: bool = False
    sms_sweep_interval_seconds: float = Field(default=300, ge=30, le=86400)
    sms_sweep_grace_seconds: float = Field(default=120, ge=0, le=3600)
    sms_sweep_lookback_hours: float = Field(default=24, ge=1, le=168)
    # Separate SMS key and two off/dry-run gates. Never reuse the voice key.
    emergency_sms_enabled: bool = False
    emergency_sms_dry_run: bool = True
    emergency_sms_api_key: SecretStr | None = None
    emergency_sms_from: str | None = None
    emergency_sms_messaging_profile_id: str | None = None

    # Call reporting (JSONL of finished calls) and work calendar (JSONL queue
    # of pending appointment requests). Both contain caller PII once enabled.
    call_report_path: Path | None = None
    work_calendar_path: Path | None = None
    # Postgres contains caller PII. Unset means ephemeral call state only.
    call_state_database_url: SecretStr | None = None
    # Opt-in fail-closed startup for a test that requires a durable report.
    call_state_required: bool = False
    call_summary_enabled: bool = False
    # The end-of-call intake pass may ask the model to read a caller's own words
    # for a detail the extractors could not. On by default; off means the report
    # is built from deterministic extraction alone.
    intake_model_extraction_enabled: bool = True
    call_summary_model: str = "gpt-6-luna"
    call_summary_timeout_seconds: float = Field(default=8.0, ge=0.1, le=30.0)
    call_summary_max_input_bytes: int = Field(default=4096, ge=512, le=8192)
    call_summary_max_output_tokens: int = Field(default=1024, ge=256, le=2048)
    call_state_timeout_seconds: float = Field(default=2.5, ge=0.1, le=5.0)

    # Which system prompts this deployment uses. "product" is the real
    # receptionist for a shop. "demo" is the same product, same safety and
    # tool rules, with a prompt layer that tells the caller it is a demo and
    # lets it explain itself to a prospective shop owner. Same code, one env var.
    prompt_mode: Literal["product", "demo"] = "product"

    # Which commit this image was built from, set by the build (BUILD_COMMIT).
    # Empty on a source checkout, which is honest: it means "not baked in".
    build_commit: str = ""

    @field_validator("build_commit", mode="before")
    @classmethod
    def _unset_build_commit_is_empty(cls, value: object) -> object:
        """The Dockerfile default is "unknown"; that is not a commit, so it is empty.

        Every reader of this field treats empty as "not recorded"; letting
        "unknown" through would make the health check report it as a build.
        """
        if isinstance(value, str) and value.strip().lower() in ("", "unknown", "none", "null"):
            return ""
        return value

    # Platform-level Google Calendar for pending appointment requests
    # (per-tenant "calendar" blocks override). A broken credential logs and
    # falls back so calls keep answering; preflight --env flags it.
    google_calendar_id: str | None = None
    calendar_slot_booking_enabled: bool = False
    # Marks pending demo events without silently changing normal calendars.
    calendar_test_mode: bool = False
    google_service_account_json: SecretStr | None = None
    google_service_account_file: Path | None = None

    # Optional email delivery of finished call reports to the shop (owner's
    # mailbox or a carrier email-to-SMS gateway address). Off when
    # `report_email_to` is unset. Dry-run defaults on; live sends require
    # SMTP_USERNAME + SMTP_PASSWORD (a Gmail app password works).
    report_email_to: str | None = None
    report_email_from: str | None = None
    report_email_dry_run: bool = True

    # Optional webhook delivery of finished call reports to an operator-owned
    # endpoint. Off when `report_webhook_url` is unset. `report_webhook_dry_run`
    # defaults on so configuring a URL alone never sends traffic; disable it to
    # go live (which then requires `report_webhook_secret` for the HMAC
    # signature). Targets are restricted to https on non-private hosts unless
    # `report_webhook_allow_insecure_targets` is set.
    report_webhook_url: str | None = None
    report_webhook_secret: SecretStr | None = None
    report_webhook_dry_run: bool = True
    report_webhook_timeout_seconds: float = Field(default=5.0, ge=0.5, le=30.0, allow_inf_nan=False)
    report_webhook_allow_insecure_targets: bool = False

    # Owner dashboard: `GET /owner` is served only when a token is configured.
    # `call_log_path` is the always-on JSONL log of ended calls the page reads;
    # it contains caller PII like the call report.
    owner_dashboard_token: SecretStr | None = None
    call_log_path: Path | None = Path("reports/call_log.jsonl")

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

    @model_validator(mode="after")
    def _no_gateway_recipient_while_texting_is_off(self):
        """A configured gateway address is a text waiting to happen.

        Refusing it at startup means the guard does not rest on a list of
        carrier domains staying complete: with texting off, nothing addressed
        to a phone number is allowed in the config at all.
        """
        from app.core.sms_switch import gateway_recipients, parse_switch

        if parse_switch(self.sms_outbound_enabled) or not self.report_email_to:
            return self
        found = gateway_recipients(self.report_email_to.split(","))
        if found:
            raise ValueError(
                "REPORT_EMAIL_TO contains an email-to-SMS gateway address "
                f"({found[0]}) while SMS_OUTBOUND_ENABLED is off. Remove it, or set "
                "SMS_OUTBOUND_ENABLED=true to allow texts."
            )
        return self

    @field_validator("sms_outbound_enabled", mode="before")
    @classmethod
    def _sms_switch_fails_closed(cls, value: object) -> object:
        """Only a clear yes switches texting on; anything else leaves it off.

        A plain bool field would raise on a value like "yes please", which
        stops the app from starting over a typo. This reads it as no instead.
        """
        from app.core.sms_switch import parse_switch

        if isinstance(value, bool):
            return value
        return parse_switch(value)


def get_settings() -> Settings:
    return Settings()
