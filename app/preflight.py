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

from app.core.config import DEFAULT_BUSINESS_NAME, Settings
from app.tenants.models import Tenant, openai_api_key_for, openai_webhook_secret_for
from app.tenants.registry import TenantConfigError, load_tenant_registry


@dataclass
class PhoneReadiness:
    """Configuration readiness only; never claims carrier or credential validation."""

    configured: bool
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def check_phone_configuration(settings: Settings, tenants: list[Tenant]) -> PhoneReadiness:
    blockers: list[str] = []
    warnings: list[str] = []
    if settings.groq_api_key is None:
        blockers.append("GROQ_API_KEY is missing")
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
    return PhoneReadiness(not blockers, blockers, warnings)


async def probe_providers(settings: Settings, tenant: Tenant) -> dict[str, str]:
    """Exercise reasoning and audible greeting output without making a phone call.

    These probes do not validate inbound SIP access, the webhook, microphone
    audio, or the carrier. Errors are reported by type, never by raw message.
    """
    from app.agent.agent import create_agent, process_user_message
    from app.agent.dependencies import AgentDependencies
    from app.voice.openai_live import OpenAILiveVoiceSession
    from app.voice.session import AudioOutputEvent, SessionEvent, TranscriptEvent

    results: dict[str, str] = {}
    if settings.groq_api_key is None:
        results["reasoning"] = "missing_key"
    else:
        try:
            agent = create_agent(settings)
            async with agent:
                deps = AgentDependencies(settings=settings, agent=agent, business=tenant.business)
                reply = await process_user_message(
                    "Caller: My air conditioner is not cooling. What information do you need?", deps
                )
            results["reasoning"] = "passed" if reply else "empty_response"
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


async def run(live: bool = False, tenant_id: str | None = None) -> int:
    from pydantic import ValidationError

    try:
        settings = Settings()
        registry = load_tenant_registry(settings)
    except (ValidationError, TenantConfigError):
        print(json.dumps({"configured": False, "blockers": ["Invalid application configuration"]}))
        return 1
    tenants = await registry.list_tenants()
    readiness = check_phone_configuration(settings, tenants)
    report = asdict(readiness)
    report["webhook_paths"] = [f"/webhooks/openai/{t.id}" for t in tenants if t.enabled]
    report["external_setup"] = "Verify public HTTPS, OpenAI project SIP access, and Telnyx routing"
    success = readiness.configured
    if live:
        tenant = await registry.get(tenant_id) if tenant_id else await registry.get_default()
        if tenant is None or not tenant.enabled:
            report["provider_checks"] = {"error": "Select an enabled tenant with --tenant"}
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
    parser.add_argument("--tenant", help="Tenant to use for live probes (default tenant otherwise)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(asyncio.run(run(live=args.live, tenant_id=args.tenant)))
