"""Phone configuration check, with optional live voice/reasoning smoke tests.

Run `uv run python -m app.preflight` before exposing the webhook. `--live`
also makes billable provider requests; it never dials or changes carrier routing.
Live protocol: https://developers.openai.com/api/docs/guides/live
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import get_args

from openai.types.live.built_in_voice import BuiltInVoice

from app.core.config import DEFAULT_BUSINESS_NAME, Settings
from app.core.sms_switch import sms_sending_allowed
from app.tenants.models import Tenant, openai_api_key_for, openai_webhook_secret_for
from app.tenants.registry import TenantConfigError, load_tenant_registry
from app.voice.notice import resolve_recording_notice

AUTH_CHECK_TIMEOUT_SECONDS = 15.0
# The dashboard and the durable stores use Python 3.12 (pyproject, Dockerfile
# and .python-version all pin it); an older interpreter must fail loudly here
# rather than at the first request.
MIN_PYTHON = (3, 12)

# The SDK's `voice` field also accepts arbitrary strings, so an unknown value
# is only a warning, not a validation error.
_BUILTIN_VOICES = frozenset(get_args(BuiltInVoice))


@dataclass
class PhoneReadiness:
    """Configuration readiness only; never claims carrier or credential validation."""

    configured: bool
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def check_phone_configuration(
    settings: Settings, tenants: list[Tenant], *, default_tenant_id: str | None = None
) -> PhoneReadiness:
    blockers: list[str] = []
    warnings: list[str] = []
    if sys.version_info[:2] < MIN_PYTHON:
        blockers.append(
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer is required "
            f"(running {sys.version_info[0]}.{sys.version_info[1]})"
        )
    if settings.realtime_voice_api_key is None:
        blockers.append("REALTIME_VOICE_API_KEY is missing (reasoning agent)")
    if (
        settings.recording_enabled or settings.telnyx_loopback_playback_url
    ) and not settings.telnyx_call_webhook_public_key:
        blockers.append(
            "TELNYX_CALL_WEBHOOK_PUBLIC_KEY is missing: the carrier call webhook "
            "refuses every event, so recording and test playback would silently "
            "never start"
        )
    enabled = [tenant for tenant in tenants if tenant.enabled]
    if not enabled:
        blockers.append("No enabled tenant")
    # A line is answerable when a call can be attributed to a shop. A shop with a
    # number of its own or its own OpenAI project id can always be found, and a
    # single enabled shop answers every call by being the only one. A per-shop
    # webhook path does not count: every shop has one by construction, so it says
    # nothing about reachability. With several shops and no number or project id
    # between them, nothing can tell them apart, and that is a dead line rather
    # than a line with an extra record on it.
    if len(enabled) > 1 and not any(t.phone_numbers or t.openai_project_id for t in enabled):
        blockers.append(
            "No enabled shop can receive a call: none carries a number of its own "
            "or an OpenAI project id, so a call cannot be attributed to one shop"
        )
    # Ambiguity for a call that names no shop is refused per call by the router,
    # which logs which shop it could not choose between. It is not a reason to
    # call a working line unconfigured, so it is a warning here.
    if len(enabled) > 1 and not any(t.openai_project_id for t in enabled):
        if not any(t.owns_shared_line for t in enabled):
            warnings.append(
                "Several shops share one webhook and no shop carries an OpenAI "
                "project id or owns the shared line: a call that names no shop is "
                "refused rather than answered as another shop"
            )
    for owner in (t for t in enabled if t.owns_shared_line):
        if len(enabled) > 1 and owner.openai_project_id is None:
            warnings.append(
                f"{owner.id}: owns the shared line but names no project id, so a "
                "call carrying an unknown project id is answered here; set its "
                "project id to refuse those instead"
            )
    for tenant in enabled:
        if openai_api_key_for(tenant, settings) is None:
            blockers.append(f"{tenant.id}: OpenAI API key is missing")
        if openai_webhook_secret_for(tenant, settings) is None:
            blockers.append(f"{tenant.id}: OPENAI_WEBHOOK_SECRET is missing")
        if tenant.business.name == DEFAULT_BUSINESS_NAME:
            warnings.append(f"{tenant.id}: business profile still uses the example company name")
        if tenant.transfer_target_uri is None:
            warnings.append(f"{tenant.id}: human transfer is not configured")
        if (
            len(enabled) > 1
            and tenant.openai_project_id is None
            and not tenant.owns_shared_line
        ):
            warnings.append(
                f"{tenant.id}: nothing identifies this shop's calls when the "
                "carrier sends the OpenAI project id instead of the dialled "
                "number; give it its own project id or webhook path"
            )
        if tenant.calendar is None and settings.work_calendar_path is None:
            warnings.append(
                f"{tenant.id}: no work calendar; appointment requests are not dispatched to staff"
            )
        if (
            tenant.reporting is None
            and settings.call_report_path is None
            and settings.report_email_to is None
            and settings.report_webhook_url is None
        ):
            warnings.append(
                f"{tenant.id}: no call-report destination; call intakes are not delivered anywhere"
            )
        own_key = tenant.openai_api_key is not None
        own_secret = tenant.openai_webhook_secret is not None
        if own_key and not own_secret:
            warnings.append(
                f"{tenant.id}: own OpenAI key without own webhook secret; the key "
                "must belong to the platform OpenAI project"
            )
        if own_secret and not own_key:
            warnings.append(
                f"{tenant.id}: own webhook secret without own OpenAI key; the "
                "platform key must belong to that tenant's OpenAI project"
            )
        if own_secret:
            warnings.append(
                f"{tenant.id}: uses its own OpenAI project; configure its webhook "
                f"as /webhooks/openai/{tenant.id}"
            )
        if tenant.voice is not None and tenant.voice not in _BUILTIN_VOICES:
            warnings.append(f"{tenant.id}: voice '{tenant.voice}' is not a known built-in voice")
    if settings.tenants_file is not None and len(enabled) > 1:
        for tenant in enabled:
            if not tenant.phone_numbers and tenant.id != default_tenant_id:
                warnings.append(
                    f"{tenant.id}: no phone_numbers; reachable only via "
                    f"/webhooks/openai/{tenant.id}"
                )
    return PhoneReadiness(not blockers, blockers, warnings)


@dataclass
class EnvContractReport:
    """Plain-language result of the deployment env-contract check (`--env`)."""

    ok: bool
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _writable_path_problem(name: str, path: Path) -> str | None:
    """None when `path`'s parent directory exists or can be created by this process."""
    if path.is_dir():
        return f"{name} points at a directory ({path}); it must be a file path"
    ancestor = path.parent if path.is_absolute() else Path.cwd() / path.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    # Mode bits are checked as well as os.access so a read-only directory is
    # still reported when this runs as root (which bypasses permission bits).
    if (
        not ancestor.exists()
        or not os.access(ancestor, os.W_OK)
        or (ancestor.stat().st_mode & 0o222) == 0
    ):
        return f"{name} directory {ancestor} is not writable"
    return None


def check_environment(settings: Settings) -> EnvContractReport:
    """Validate the deployment env contract and describe what is enabled.

    Local configuration checks only — no network, carrier, or provider
    verification. Secret values are never included in the output.
    """
    problems: list[str] = []
    notes: list[str] = []
    if settings.realtime_voice_api_key is None:
        problems.append("REALTIME_VOICE_API_KEY is not set (agent and voice calls need it)")
    if settings.openai_webhook_secret is None:
        problems.append("OPENAI_WEBHOOK_SECRET is not set (phone calls cannot be verified)")
    notes.append(
        "owner dashboard disabled (set OWNER_DASHBOARD_TOKEN to enable GET /owner)"
        if settings.owner_dashboard_token is None
        else "owner dashboard enabled at GET /owner"
    )
    for name, path, disabled in (
        ("CALL_LOG_PATH", settings.call_log_path, "the dashboard shows no calls"),
        ("CALL_REPORT_PATH", settings.call_report_path, "no per-call reports are written"),
        (
            "WORK_CALENDAR_PATH",
            settings.work_calendar_path,
            "appointment requests are not queued for staff",
        ),
    ):
        if path is None:
            notes.append(f"{name} is not set — {disabled}")
            continue
        problem = _writable_path_problem(name, path)
        if problem is not None:
            problems.append(problem)
        else:
            notes.append(f"{name} writes to {path}")
    if settings.report_email_to is not None:
        if settings.report_email_dry_run:
            notes.append("call-report email delivery is dry-run only (nothing is sent)")
        elif not (settings.smtp_username and settings.smtp_password):
            problems.append("REPORT_EMAIL_DRY_RUN=false needs SMTP_USERNAME and SMTP_PASSWORD")
        else:
            notes.append(
                f"call-report email delivery live via "
                f"{settings.smtp_host or 'smtp.gmail.com'} to {settings.report_email_to}"
            )
    if settings.call_state_required and settings.call_state_database_url is None:
        problems.append("CALL_STATE_REQUIRED needs CALL_STATE_DATABASE_URL")
    if settings.call_state_database_url is not None:
        notes.append(
            "Postgres configured; startup initializes call state and report/summary tables"
        )
    if settings.calendar_test_mode:
        notes.append(
            "Pending Google events are marked TEST and transparent; confirmed slots disabled"
        )
    if settings.google_calendar_id is not None:
        _check_google_calendar_env(settings, problems, notes)
    if settings.tenants_file is not None and not settings.tenants_file.exists():
        problems.append(f"TENANTS_FILE {settings.tenants_file} does not exist")
    if settings.webhook_only:
        notes.append("WEBHOOK_ONLY is on — only the webhook routes are exposed")
    # The three settings that change what a caller experiences, said plainly.
    # Recording is a decision, so it is a note; recording with no notice is not a
    # decision anyone can defend, so that one is a problem.
    if settings.recording_enabled:
        if resolve_recording_notice(settings) is None:
            problems.append(
                "RECORDING_ENABLED is on but no readable RECORDING_NOTICE_FILE is "
                "configured: callers would be recorded with no notice. Add the clip "
                "or switch recording off."
            )
        else:
            notes.append(
                "call recording is ON: calls are recorded and the notice plays before "
                "the greeting"
            )
    else:
        notes.append("call recording is off")
    if not settings.phone_max_concurrent_calls:
        notes.append(
            "PHONE_MAX_CONCURRENT_CALLS is 0: any number of calls can be answered at once, "
            "each one paid provider time"
        )
    # The browser voice channel is mounted only in single-tenant mode, and it is
    # open to anyone who knows the URL unless BROWSER_CHANNEL_TOKEN is set. It
    # also has no session or concurrency cap unless one is configured, and every
    # open session is paid provider time.
    if settings.tenants_file is None and not settings.webhook_only:
        if settings.browser_channel_token is None:
            notes.append(
                "browser voice channel is exposed with no BROWSER_CHANNEL_TOKEN: anyone "
                "who reaches /ws/voice can open a paid voice session"
            )
        if not settings.browser_max_session_seconds:
            notes.append("BROWSER_MAX_SESSION_SECONDS is 0: a browser session has no time cap")
        if not settings.browser_max_concurrent_sessions:
            notes.append(
                "BROWSER_MAX_CONCURRENT_SESSIONS is 0: browser sessions have no concurrency cap"
            )
    notes.append(
        "outbound texting is ON: a message can reach a real phone"
        if sms_sending_allowed(settings)
        else "outbound texting is off: nothing can be texted"
    )
    notes.append(
        "PROMPT_MODE=demo: callers are told this is a demo line and asked to role-play a customer"
        if settings.prompt_mode == "demo"
        else "PROMPT_MODE=product: callers hear the shop's real receptionist"
    )
    return EnvContractReport(not problems, problems, notes)


def _check_google_calendar_env(settings: Settings, problems: list[str], notes: list[str]) -> None:
    """Local-only sanity checks for the Google work calendar; no network, no secrets out."""
    has_json = settings.google_service_account_json is not None
    has_file = settings.google_service_account_file is not None
    if has_json == has_file:
        problems.append(
            "GOOGLE_CALENDAR_ID needs exactly one of GOOGLE_SERVICE_ACCOUNT_JSON or "
            "GOOGLE_SERVICE_ACCOUNT_FILE"
        )
        return
    if has_file and settings.google_service_account_file is not None:
        path = settings.google_service_account_file
        if not path.is_file():
            problems.append(f"GOOGLE_SERVICE_ACCOUNT_FILE {path} does not exist")
            return
        raw: str | None = path.read_text(encoding="utf-8")
    elif has_json and settings.google_service_account_json is not None:
        raw = settings.google_service_account_json.get_secret_value()
    else:
        raw = None
    try:
        parsed = json.loads(raw or "")
    except json.JSONDecodeError:
        problems.append("Google service-account credential is not valid JSON")
        return
    for field_name in ("client_email", "private_key", "token_uri"):
        if not isinstance(parsed, dict) or not parsed.get(field_name):
            problems.append(f"Google service-account credential is missing {field_name!r}")
            return
    notes.append(
        "Google Calendar work calendar enabled — pending appointment requests land "
        "as tentative events on the shared calendar"
    )


def print_env_report(report: EnvContractReport) -> None:
    print("Environment check: READY" if report.ok else "Environment check: NOT READY")
    for problem in report.problems:
        print(f"  FIX: {problem}")
    for note in report.notes:
        print(f"  note: {note}")


async def check_openai_keys(settings: Settings, tenants: list[Tenant]) -> dict[str, str]:
    """Free authentication check (`GET /v1/models`) of each enabled tenant's OpenAI key.

    Catches expired or revoked keys that configuration checks cannot see.
    Results carry only the error code, never the key or the raw message.
    """
    from openai import APIStatusError, AsyncOpenAI

    from app.telephony.openai_sip import api_error_code

    results: dict[str, str] = {}
    for tenant in tenants:
        if not tenant.enabled:
            continue
        key = openai_api_key_for(tenant, settings)
        if key is None:
            results[tenant.id] = "missing_key"
            continue
        try:
            async with (
                asyncio.timeout(AUTH_CHECK_TIMEOUT_SECONDS),
                AsyncOpenAI(api_key=key.get_secret_value(), max_retries=1) as client,
            ):
                await client.models.list()
            results[tenant.id] = "passed"
        except APIStatusError as exc:
            results[tenant.id] = f"failed:{exc.status_code}:{api_error_code(exc)}"
        except Exception as exc:
            results[tenant.id] = f"failed:{type(exc).__name__}"
    return results


async def check_reasoning_access(settings: Settings) -> str:
    """Check the reasoning model is available to the configured OpenAI key.

    Free `GET /v1/models/{model}`: the key is valid and the model is
    available to it.
    """
    from openai import APIStatusError, AsyncOpenAI

    api_key = settings.realtime_voice_api_key
    if api_key is None:
        return "missing_key"
    try:
        async with (
            asyncio.timeout(AUTH_CHECK_TIMEOUT_SECONDS),
            AsyncOpenAI(api_key=api_key.get_secret_value(), max_retries=1) as client,
        ):
            await client.models.retrieve(settings.openai_reasoning_model)
        return "passed"
    except APIStatusError as exc:
        return f"failed:{exc.status_code}"
    except Exception as exc:
        return f"failed:{type(exc).__name__}"


async def probe_providers(settings: Settings, tenant: Tenant) -> dict[str, str]:
    """Exercise tool use, a caller correction, and an audible voice greeting.

    These probes do not validate inbound SIP access, the webhook, microphone
    audio, or the carrier. Errors are reported by type, never by raw message.
    """
    from app.agent.agent import create_agent, process_user_message
    from app.agent.dependencies import AgentDependencies
    from app.voice.openai_live import OpenAILiveVoiceSession
    from app.voice.session import AudioOutputEvent, SessionEvent, TranscriptEvent

    results: dict[str, str] = {}
    if settings.realtime_voice_api_key is None:
        results["reasoning"] = "missing_key"
    else:
        try:
            agent = create_agent(settings)
            async with agent:
                deps = AgentDependencies(settings=settings, agent=agent, business=tenant.business)
                first = await process_user_message(
                    "Caller: My name is Alex. My air conditioner is not cooling. "
                    "Please record my name and the problem.",
                    deps,
                )
                recorded = (deps.intake.caller_name or "").casefold() == "alex" and bool(
                    deps.intake.issue_summary
                )
                second = await process_user_message(
                    "Caller: Correction: my name is Jordan, not Alex. Please correct it "
                    "and tell me what detail you need next.",
                    deps,
                )
                corrected = (deps.intake.caller_name or "").casefold() == "jordan"
            results["reasoning"] = (
                "passed"
                if first and second and recorded and corrected
                else "failed:intake_or_correction_not_recorded"
            )
        except Exception as exc:
            results["reasoning"] = f"failed:{type(exc).__name__}"

    if openai_api_key_for(tenant, settings) is None:
        results["voice_greeting"] = "missing_key"
        return results
    voice = None
    audio_pump: asyncio.Task[None] | None = None
    try:
        voice = OpenAILiveVoiceSession(settings, tenant)
        await voice.start()

        async def send_silence() -> None:
            # GPT-Live's WebSocket clock advances with input audio. Keep a
            # real-time 24 kHz PCM16 stream running even before anyone speaks.
            # https://developers.openai.com/api/docs/guides/live-conversations
            while True:
                await voice.send_audio(b"\0" * 4800)
                await asyncio.sleep(0.1)

        audio_pump = asyncio.create_task(send_silence())
        text_received = False
        audio_received = False
        async with asyncio.timeout(15):
            async for event in voice.events():
                if isinstance(event, TranscriptEvent) and event.role == "assistant":
                    text_received |= bool(event.text.strip())
                elif isinstance(event, AudioOutputEvent):
                    audio_received |= any(event.data)
                elif isinstance(event, SessionEvent) and event.kind in ("ended", "error"):
                    break
                if text_received and audio_received:
                    break
        results["voice_greeting"] = (
            "passed" if text_received and audio_received else "missing_speech_output"
        )
    except Exception as exc:
        results["voice_greeting"] = f"failed:{type(exc).__name__}"
    finally:
        if audio_pump is not None:
            audio_pump.cancel()
            await asyncio.gather(audio_pump, return_exceptions=True)
        if voice is not None:
            await voice.close()
    return results


async def run(
    live: bool = False, tenant_id: str | None = None, auth: bool = False, env: bool = False
) -> int:
    from pydantic import ValidationError

    try:
        settings = Settings()
    except ValidationError:
        if env:
            print_env_report(
                EnvContractReport(
                    ok=False, problems=[".env could not be loaded (an invalid value was set)"]
                )
            )
        else:
            print(
                json.dumps({"configured": False, "blockers": ["Invalid application configuration"]})
            )
        return 1
    if env:
        report = check_environment(settings)
        print_env_report(report)
        return 0 if report.ok else 1
    try:
        registry = load_tenant_registry(settings)
    except TenantConfigError:
        print(json.dumps({"configured": False, "blockers": ["Invalid application configuration"]}))
        return 1
    tenants = await registry.list_tenants()
    readiness = check_phone_configuration(
        settings, tenants, default_tenant_id=settings.default_tenant_id
    )
    report = asdict(readiness)
    report["webhook_paths"] = [f"/webhooks/openai/{t.id}" for t in tenants if t.enabled]
    report["external_setup"] = "Verify public HTTPS, OpenAI project SIP access, and Telnyx routing"
    success = readiness.configured
    if auth or live:
        key_checks = await check_openai_keys(settings, tenants)
        report["openai_key_checks"] = key_checks
        report["reasoning_access"] = await check_reasoning_access(settings)
        success &= all(result == "passed" for result in key_checks.values())
        success &= report["reasoning_access"] == "passed"
    if live:
        tenant = await registry.get(tenant_id) if tenant_id else await registry.get_default()
        if tenant is None or not tenant.enabled:
            report["provider_checks"] = {"error": "Select an enabled tenant with --tenant"}
            success = False
        elif (
            report["reasoning_access"] != "passed"
            or report["openai_key_checks"].get(tenant.id) != "passed"
        ):
            report["provider_checks"] = {"status": "skipped:fix_authentication_or_model_access"}
            success = False
        else:
            checks = await probe_providers(settings, tenant)
            report["provider_checks"] = checks
            success &= all(result == "passed" for result in checks.values())
    print(json.dumps(report, indent=2))
    return 0 if success else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env",
        action="store_true",
        help="Check the deployment env contract and print a plain-language report",
    )
    parser.add_argument("--live", action="store_true", help="Make billable voice/reasoning probes")
    parser.add_argument(
        "--auth", action="store_true", help="Free check that OpenAI keys authenticate"
    )
    parser.add_argument("--tenant", help="Tenant to use for live probes (default tenant otherwise)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(
        asyncio.run(run(live=args.live, tenant_id=args.tenant, auth=args.auth, env=args.env))
    )
