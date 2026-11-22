import os
import tempfile
from pathlib import Path

# Process env takes precedence over `.env`, and blank values resolve to defaults,
# so tests never pick up a developer's real credentials or hit the network.
for _name in (
    "OPENAI_REASONING_MODEL",
    "OPENAI_REASONING_EFFORT",
    "WEBHOOK_ONLY",
    "REALTIME_VOICE_API_KEY",
    "REALTIME_VOICE_MODEL",
    "REALTIME_VOICE_VOICE",
    "REALTIME_VOICE_IDLE_TIMEOUT_SECONDS",
    "BUSINESS_NAME",
    "BUSINESS_ASSISTANT_NAME",
    "BUSINESS_SERVICE_AREA",
    "BUSINESS_HOURS",
    "BUSINESS_TIMEZONE",
    "OPENAI_WEBHOOK_SECRET",
    "TENANTS_FILE",
    "DEFAULT_TENANT_ID",
    "BUSINESS_TRANSFER_TARGET_URI",
    "PHONE_MAX_CALL_SECONDS",
    "PHONE_MAX_CONCURRENT_CALLS",
    "TENANTS_RELOAD_INTERVAL_SECONDS",
    "CALL_REPORT_PATH",
    "CALL_STATE_DATABASE_URL",
    "CALL_SUMMARY_ENABLED",
    "CALL_SUMMARY_MODEL",
    "GOOGLE_CALENDAR_ID",
    "GOOGLE_SERVICE_ACCOUNT_JSON",
    "GOOGLE_SERVICE_ACCOUNT_FILE",
    "CALENDAR_SLOT_BOOKING_ENABLED",
    "REPORT_EMAIL_TO",
    "REPORT_EMAIL_FROM",
    "REPORT_EMAIL_DRY_RUN",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "SMTP_HOST",
    "REPORT_WEBHOOK_URL",
    "REPORT_WEBHOOK_SECRET",
    "REPORT_WEBHOOK_DRY_RUN",
    "WORK_CALENDAR_PATH",
    "OWNER_DASHBOARD_TOKEN",
):
    os.environ[_name] = ""

# The call log defaults to a repo-relative path; point it at a throwaway file so
# tests that end calls don't leave artifacts in the working tree.
os.environ["CALL_LOG_PATH"] = str(Path(tempfile.gettempdir()) / "hvac-test-call-log.jsonl")

