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
    groq = Settings(reasoning_provider="groq", groq_api_key="PRIVATE_GROQ_KEY")
    report = check_phone_configuration(groq, [tenant])
    assert report.configured
    assert "PRIVATE" not in str(report)
    # OpenAI reasoning runs on the platform key, which tenant keys do not replace.
    report = check_phone_configuration(Settings(), [tenant])
    assert report.blockers == ["REALTIME_VOICE_API_KEY is missing (reasoning agent)"]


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


async def test_openai_key_check_reports_status_without_secrets(monkeypatch) -> None:
    import httpx
    from openai import AuthenticationError

    from app.preflight import check_openai_keys

    class Models:
        def __init__(self, key: str) -> None:
            self.key = key

        async def list(self):
            if self.key == "PRIVATE_EXPIRED_KEY":
                response = httpx.Response(
                    401, request=httpx.Request("GET", "https://api.openai.com/v1/models")
                )
                raise AuthenticationError(
                    "expired",
                    response=response,
                    body={"error": {"code": "expired_secret_key"}},
                )

    class Client:
        def __init__(self, api_key: str, max_retries: int) -> None:
            self.models = Models(api_key)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr("openai.AsyncOpenAI", Client)
    tenants = [
        Tenant(id="ok", business=BusinessProfile(name="A"), openai_api_key="PRIVATE_GOOD_KEY"),
        Tenant(
            id="expired", business=BusinessProfile(name="B"), openai_api_key="PRIVATE_EXPIRED_KEY"
        ),
        Tenant(id="nokey", business=BusinessProfile(name="C")),
        Tenant(id="off", business=BusinessProfile(name="D"), enabled=False),
    ]
    result = await check_openai_keys(Settings(), tenants)
    assert result == {
        "ok": "passed",
        "expired": "failed:401:expired_secret_key",
        "nokey": "missing_key",
    }
    assert "PRIVATE" not in str(result)


async def test_reasoning_access_checks_openai_model(monkeypatch) -> None:
    from app.preflight import check_reasoning_access

    retrieved: list[str] = []

    class Client:
        def __init__(self, api_key: str, max_retries: int) -> None:
            async def retrieve(model: str):
                retrieved.append(model)

            self.models = type("Models", (), {"retrieve": staticmethod(retrieve)})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr("openai.AsyncOpenAI", Client)
    assert await check_reasoning_access(Settings(realtime_voice_api_key="k")) == "passed"
    assert retrieved == ["gpt-5.4-mini"]
    assert await check_reasoning_access(Settings()) == "missing_key"


async def test_groq_reasoning_access_flags_free_tier_token_limit(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.preflight import check_reasoning_access as check_groq_capacity

    limit = {"value": "8000"}

    class Client:
        def __init__(self, api_key: str) -> None:
            async def create(**kwargs):
                return SimpleNamespace(headers={"x-ratelimit-limit-tokens": limit["value"]})

            self.chat = SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=SimpleNamespace(create=create))
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr("groq.AsyncGroq", Client)
    settings = Settings(reasoning_provider="groq", groq_api_key="PRIVATE_GROQ_KEY")
    result = await check_groq_capacity(settings)
    assert result.startswith("failed:tpm_limit=8000")
    assert "PRIVATE" not in result
    limit["value"] = "250000"
    assert await check_groq_capacity(settings) == "passed"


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
    settings = Settings(reasoning_provider="groq", realtime_voice_api_key="test")
    result = await probe_providers(settings, tenant)
    assert result == {"reasoning": "missing_key", "voice_greeting": "passed"}
    assert closed
