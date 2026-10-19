import os

# Process env takes precedence over `.env`, and blank values resolve to defaults,
# so tests never pick up a developer's real credentials or hit the network.
for _name in (
    "REASONING_PROVIDER",
    "OPENAI_REASONING_MODEL",
    "OPENAI_REASONING_EFFORT",
    "WEBHOOK_ONLY",
    "GROQ_API_KEY",
    "GROQ_MODEL",
    "GROQ_REASONING_EFFORT",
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
    "WORK_CALENDAR_PATH",
):
    os.environ[_name] = ""
