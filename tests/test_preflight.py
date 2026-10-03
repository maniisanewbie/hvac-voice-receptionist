from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.preflight import check_phone_configuration, run
from app.tenants.models import Tenant


def test_preflight_reports_missing_keys_without_secret_values() -> None:
    tenant = Tenant(id="default", business=BusinessProfile(name="Example HVAC"))
    report = check_phone_configuration(Settings(), [tenant])
    assert not report.configured
    assert len(report.blockers) == 3
    assert any("human transfer" in warning for warning in report.warnings)


def test_tenant_credentials_satisfy_readiness_without_platform_keys() -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme"),
        openai_api_key="PRIVATE_OPENAI_KEY",
        openai_webhook_secret="PRIVATE_WEBHOOK_SECRET",
    )
    report = check_phone_configuration(Settings(groq_api_key="PRIVATE_GROQ_KEY"), [tenant])
    assert report.configured
    assert "PRIVATE" not in str(report)


def test_disabled_tenants_do_not_block_enabled_tenant() -> None:
    tenants = [
        Tenant(id="disabled", business=BusinessProfile(name="A"), enabled=False),
        Tenant(id="enabled", business=BusinessProfile(name="B")),
    ]
    report = check_phone_configuration(
        Settings(groq_api_key="test", realtime_voice_api_key="test", openai_webhook_secret="test"),
        tenants,
    )
    assert report.configured
    assert not check_phone_configuration(Settings(), tenants[:1]).configured


async def test_preflight_cli_exits_nonzero_for_missing_configuration(capsys) -> None:
    assert await run() == 1
    output = capsys.readouterr().out
    assert '"configured": false' in output
    assert "OPENAI_WEBHOOK_SECRET is missing" in output


async def test_live_voice_probe_feeds_silence_and_closes_session(monkeypatch) -> None:
    import asyncio

    from app.preflight import probe_providers
    from app.voice.session import AudioOutputEvent, TranscriptEvent

    fed = asyncio.Event()
    closed = False

    class Voice:
        def __init__(self, settings, tenant):
            pass

        async def start(self):
            pass

        async def send_audio(self, data):
            assert data == b"\0" * 4800
            fed.set()

        async def events(self):
            await fed.wait()
            yield TranscriptEvent(role="assistant", text="Hello")
            yield AudioOutputEvent(data=b"\1\0" * 100)

        async def close(self):
            nonlocal closed
            closed = True

    monkeypatch.setattr("app.voice.openai_live.OpenAILiveVoiceSession", Voice)
    tenant = Tenant(id="default", business=BusinessProfile(name="Example HVAC"))
    result = await probe_providers(Settings(realtime_voice_api_key="test"), tenant)
    assert result == {"reasoning": "missing_key", "voice_greeting": "passed"}
    assert closed
