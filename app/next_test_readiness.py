"""Free local configuration check for the next single-demo summary/calendar test.

This never opens a provider connection, changes settings, deploys, or dials.
A passing result is not user approval or proof of the hosted/carrier state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

from app.core.config import Settings


def check_next_test_settings(
    settings: Settings,
    *,
    planned_max_seconds: float,
    expected_calendar_id: str,
    expected_timezone: str,
    include_candidate_greeting: bool = False,
) -> dict:
    problems: list[str] = []
    if not math.isfinite(planned_max_seconds) or planned_max_seconds <= 0:
        problems.append("The planned maximum duration must be a finite positive number")
    if not expected_calendar_id.strip() or not expected_timezone.strip():
        problems.append("Supply the intended calendar and timezone explicitly")
    if settings.tenants_file is not None:
        problems.append(
            "This checklist is single-demo only; review tenant-specific routing separately"
        )
    if settings.realtime_voice_api_key is None or settings.openai_webhook_secret is None:
        problems.append("Voice key and webhook secret must be configured, then checked separately")
    if settings.call_state_database_url is None or not settings.call_state_required:
        problems.append("Durable storage must be configured with CALL_STATE_REQUIRED=true")
    if not settings.call_summary_enabled:
        problems.append("CALL_SUMMARY_ENABLED must be true for the summary test")
    if settings.owner_dashboard_token is None or settings.webhook_only:
        problems.append("The authenticated owner report route must be available")
    if settings.google_calendar_id != expected_calendar_id:
        problems.append("Configured Google calendar does not match the explicit test destination")
    if (settings.google_service_account_json is None) == (
        settings.google_service_account_file is None
    ):
        problems.append("Configure exactly one Google service-account credential source")
    if settings.business_timezone != expected_timezone:
        problems.append("Business timezone does not match the explicit test plan")
    if not settings.calendar_test_mode or settings.calendar_slot_booking_enabled:
        problems.append("Use marked pending test events, with confirmed slot booking disabled")
    if settings.report_email_to is not None or settings.report_webhook_url is not None:
        problems.append(
            "This private-handoff test must not have external email/webhook report sinks"
        )
    if settings.browser_channel_token is None:
        problems.append("Protect the browser voice route with its separate token")
    for label, value in (
        ("PHONE_MAX_CALL_SECONDS", settings.phone_max_call_seconds),
        ("BROWSER_MAX_SESSION_SECONDS", settings.browser_max_session_seconds),
    ):
        if not 0 < value <= planned_max_seconds:
            problems.append(f"{label} must be positive and no longer than the planned cap")
    if settings.phone_max_call_seconds < settings.phone_min_viable_call_seconds:
        problems.append("Phone cap is below the minimum viable call duration")
    if settings.phone_wrap_up_seconds >= settings.phone_max_call_seconds:
        problems.append("Wrap-up must be shorter than the call cap")
    if settings.phone_max_concurrent_calls != 1 or settings.browser_max_concurrent_sessions != 1:
        problems.append("Limit each voice channel to one concurrent test session")
    if include_candidate_greeting:
        candidate = Path("assets/greetings/demo-hvac-en-gleam.pcm")
        manifest_path = candidate.with_suffix(".json")
        try:
            manifest = json.loads(manifest_path.read_text())
            selected = Path(settings.phone_greeting_fixture_file)
            if selected.resolve() != candidate.resolve():
                raise ValueError
            if (
                hashlib.sha256(selected.read_bytes()).hexdigest()
                != manifest["sha256"][candidate.name]
            ):
                raise ValueError
            intended = (
                f"Thank you for calling {settings.business_name}. "
                f"This is {settings.business_assistant_name}, the virtual assistant. "
                "How can I help you today?"
            )
            if intended != manifest["expected_text"] or settings.realtime_voice_voice != "gleam":
                raise ValueError
        except (OSError, ValueError, KeyError):
            problems.append("Candidate greeting path, bytes, profile, or live voice do not match")
    return {
        "configuration_ok": not problems,
        "scope": "Local single-demo configuration only, not permission to deploy or dial",
        "problems": problems,
        "planned_max_seconds": planned_max_seconds,
        "calendar_destination": settings.google_calendar_id,
        "business_timezone": settings.business_timezone,
        "live_voice": settings.realtime_voice_voice,
        "candidate_greeting_selected": include_candidate_greeting,
        "still_required": [
            "Fresh user yes: exact one-call destination, duration, summary and calendar effects",
            "Listening approval before selecting the candidate greeting",
            "Verify deployed commit, required database startup, owner read and current credentials",
            "Verify the carrier-side time limit independently, then one dial only",
            "Limit the active window; concurrency caps do not block unrelated sequential calls",
            "Read the report, suspend the service, and follow the agreed test-event cleanup",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--planned-max-seconds", type=float, required=True)
    parser.add_argument("--expected-calendar-id", required=True)
    parser.add_argument("--expected-timezone", required=True)
    parser.add_argument("--include-candidate-greeting", action="store_true")
    args = parser.parse_args()
    report = check_next_test_settings(Settings(), **vars(args))
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report["configuration_ok"] else 1)


if __name__ == "__main__":
    main()
