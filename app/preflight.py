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
from dataclasses import asdict, dataclass, field
from typing import get_args

from openai.types.live.built_in_voice import BuiltInVoice

from app.core.config import DEFAULT_BUSINESS_NAME, Settings
from app.tenants.models import Tenant, openai_api_key_for, openai_webhook_secret_for
from app.tenants.registry import TenantConfigError, load_tenant_registry

MIN_GROQ_TOKENS_PER_MINUTE = 30_000
AUTH_CHECK_TIMEOUT_SECONDS = 15.0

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
    if settings.reasoning_api_key() is None:
        blockers.append(f"{settings.reasoning_key_name} is missing (reasoning agent)")
    enabled = [tenant for tenant in tenants if tenant.enabled]
    if not enabled:
        blockers.append("No enabled tenant")
    for tenant in enabled:
        if openai_api_key_for(tenant, settings) is None:
            blockers.append(f"{tenant.id}: OpenAI API key is missing")
        if openai_webhook_secret_for(tenant, settings) is None:
            blockers.append(f"{tenant.id}: OPENAI_WEBHOOK_SECRET is missing")
        if tenant.business.name == DEFAULT_BUSINESS_NAME:
            warnings.append(f"{tenant.id}: business profile still uses the example company name")
        if tenant.transfer_target_uri is None:
            warnings.append(f"{tenant.id}: human transfer is not configured")
        if tenant.calendar is None and settings.work_calendar_path is None:
            warnings.append(
                f"{tenant.id}: no work calendar; appointment requests are not dispatched to staff"
            )
        if tenant.reporting is None and settings.call_report_path is None:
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
    """Check the reasoning provider can actually serve a phone call.

    OpenAI: free `GET /v1/models/{model}` (key valid, model available).
    Groq: read the tokens-per-minute limit from a 1-token completion. A phone
    turn sends the instructions, tool schemas, and history (often twice when a
    tool runs), roughly 1.5-3.5K tokens; Groq's free plan allows 8K TPM for
    gpt-oss models, so a call stalls on 429 retries within a minute.
    Limits: https://console.groq.com/docs/rate-limits
    """
    from groq import APIStatusError as GroqStatusError
    from groq import AsyncGroq
    from openai import APIStatusError, AsyncOpenAI

    api_key = settings.reasoning_api_key()
    if api_key is None:
        return "missing_key"
    try:
        if settings.reasoning_provider == "openai":
            async with (
                asyncio.timeout(AUTH_CHECK_TIMEOUT_SECONDS),
                AsyncOpenAI(api_key=api_key.get_secret_value(), max_retries=1) as client,
            ):
                await client.models.retrieve(settings.openai_reasoning_model)
            return "passed"
        async with (
            asyncio.timeout(AUTH_CHECK_TIMEOUT_SECONDS),
            AsyncGroq(api_key=api_key.get_secret_value()) as groq_client,
        ):
            raw = await groq_client.chat.completions.with_raw_response.create(
                model=settings.groq_model,
                messages=[{"role": "user", "content": "ok"}],
                max_completion_tokens=1,
            )
    except (APIStatusError, GroqStatusError) as exc:
        return f"failed:{exc.status_code}"
    except Exception as exc:
        return f"failed:{type(exc).__name__}"
    limit = raw.headers.get("x-ratelimit-limit-tokens", "")
    if limit.isdigit() and int(limit) < MIN_GROQ_TOKENS_PER_MINUTE:
        return f"failed:tpm_limit={limit}:need>={MIN_GROQ_TOKENS_PER_MINUTE}:upgrade_groq_plan"
    return "passed"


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
    if settings.reasoning_api_key() is None:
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


async def run(live: bool = False, tenant_id: str | None = None, auth: bool = False) -> int:
    from pydantic import ValidationError

    try:
        settings = Settings()
        registry = load_tenant_registry(settings)
    except (ValidationError, TenantConfigError):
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
    parser.add_argument("--live", action="store_true", help="Make billable voice/reasoning probes")
    parser.add_argument(
        "--auth", action="store_true", help="Free check that OpenAI keys authenticate"
    )
    parser.add_argument("--tenant", help="Tenant to use for live probes (default tenant otherwise)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(asyncio.run(run(live=args.live, tenant_id=args.tenant, auth=args.auth)))
