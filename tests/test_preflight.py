from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.preflight import check_environment, check_phone_configuration, run
from app.tenants.models import Tenant


def test_preflight_reports_missing_keys_without_secret_values() -> None:
    tenant = Tenant(
        id="default", business=BusinessProfile(name="Example HVAC"),
        phone_numbers=("+15555550001",),
    )
    report = check_phone_configuration(Settings(), [tenant])
    assert not report.configured
    assert len(report.blockers) == 3
    assert any("human transfer" in warning for warning in report.warnings)


def test_tenant_credentials_satisfy_readiness_without_platform_keys() -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme"),
        phone_numbers=("+15555550001",),
        openai_api_key="PRIVATE_OPENAI_KEY",
        openai_webhook_secret="PRIVATE_WEBHOOK_SECRET",
    )
    settings = Settings(realtime_voice_api_key="PRIVATE_PLATFORM_KEY")
    report = check_phone_configuration(settings, [tenant])
    assert report.configured
    assert "PRIVATE" not in str(report)
    # OpenAI reasoning runs on the platform key, which tenant keys do not replace.
    report = check_phone_configuration(Settings(), [tenant])
    assert report.blockers == ["REALTIME_VOICE_API_KEY is missing (reasoning agent)"]


def test_disabled_tenants_do_not_block_enabled_tenant() -> None:
    tenants = [
        Tenant(id="disabled", business=BusinessProfile(name="A"), enabled=False),
        Tenant(
            id="enabled", business=BusinessProfile(name="B"),
            phone_numbers=("+15555550002",),
        ),
    ]
    report = check_phone_configuration(
        Settings(realtime_voice_api_key="test", openai_webhook_secret="test"),
        tenants,
    )
    assert report.configured
    assert not check_phone_configuration(Settings(), tenants[:1]).configured


def _configured_settings() -> Settings:
    return Settings(realtime_voice_api_key="test", openai_webhook_secret="test")


def test_own_key_without_own_secret_warns() -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme"),
        openai_api_key="PRIVATE_KEY",
    )
    report = check_phone_configuration(_configured_settings(), [tenant])
    assert any("acme: own OpenAI key without own webhook secret" in w for w in report.warnings)
    assert "PRIVATE" not in str(report)


def test_own_secret_without_own_key_warns() -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme"),
        openai_webhook_secret="PRIVATE_SECRET",
    )
    report = check_phone_configuration(_configured_settings(), [tenant])
    assert any("acme: own webhook secret without own OpenAI key" in w for w in report.warnings)
    assert "PRIVATE" not in str(report)


def test_own_secret_warns_about_per_tenant_webhook_path() -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme"),
        openai_api_key="PRIVATE_KEY",
        openai_webhook_secret="PRIVATE_SECRET",
    )
    report = check_phone_configuration(_configured_settings(), [tenant])
    assert any(
        "acme: uses its own OpenAI project; configure its webhook as /webhooks/openai/acme" in w
        for w in report.warnings
    )
    assert "PRIVATE" not in str(report)


def test_unknown_voice_warns_but_does_not_block() -> None:
    tenant = Tenant(
        id="acme", business=BusinessProfile(name="Acme"), voice="notavoice",
        phone_numbers=("+15555550001",),
    )
    report = check_phone_configuration(_configured_settings(), [tenant])
    assert report.configured
    assert any("voice 'notavoice' is not a known built-in voice" in w for w in report.warnings)
    known = Tenant(
        id="acme", business=BusinessProfile(name="Acme"), voice="marin",
        phone_numbers=("+15555550001",),
    )
    report = check_phone_configuration(_configured_settings(), [known])
    assert not any("built-in voice" in w for w in report.warnings)


def test_file_mode_tenant_without_numbers_warns(tmp_path) -> None:
    path = tmp_path / "tenants.json"
    path.write_text("{}")
    settings = Settings(
        realtime_voice_api_key="test",
        openai_webhook_secret="test",
        tenants_file=str(path),
    )
    tenants = [
        Tenant(id="routed", business=BusinessProfile(name="A"), phone_numbers=("+15555550001",)),
        Tenant(id="orphan", business=BusinessProfile(name="B")),
        Tenant(id="defaulted", business=BusinessProfile(name="C")),
    ]
    report = check_phone_configuration(settings, tenants, default_tenant_id="defaulted")
    assert any(
        "orphan: no phone_numbers; reachable only via /webhooks/openai/orphan" in w
        for w in report.warnings
    )
    assert not any("routed: no phone_numbers" in w for w in report.warnings)
    assert not any("defaulted: no phone_numbers" in w for w in report.warnings)


def test_env_check_names_each_missing_required_variable() -> None:
    report = check_environment(Settings())
    assert not report.ok
    assert any("REALTIME_VOICE_API_KEY" in problem for problem in report.problems)
    assert any("OPENAI_WEBHOOK_SECRET" in problem for problem in report.problems)


def test_env_check_flags_dashboard_disabled_instead_of_failing() -> None:
    settings = Settings(realtime_voice_api_key="k", openai_webhook_secret="s")
    report = check_environment(settings)
    assert report.ok
    assert any("dashboard disabled" in note for note in report.notes)

    settings = Settings(
        realtime_voice_api_key="k", openai_webhook_secret="s", owner_dashboard_token="SECRET"
    )
    report = check_environment(settings)
    assert report.ok
    assert any("dashboard enabled" in note for note in report.notes)
    assert "SECRET" not in str(report)


def test_env_check_reports_unwritable_paths(tmp_path) -> None:
    blocked = tmp_path / "readonly"
    blocked.mkdir()
    blocked.chmod(0o555)
    settings = Settings(
        realtime_voice_api_key="k",
        openai_webhook_secret="s",
        call_report_path=blocked / "reports" / "calls.jsonl",
    )
    report = check_environment(settings)
    assert not report.ok
    assert any("CALL_REPORT_PATH" in problem for problem in report.problems)

    writable = tmp_path / "data"
    settings = Settings(
        realtime_voice_api_key="k",
        openai_webhook_secret="s",
        call_report_path=writable / "reports" / "calls.jsonl",
        work_calendar_path=writable / "queue.jsonl",
    )
    report = check_environment(settings)
    assert report.ok
    assert any("WORK_CALENDAR_PATH writes to" in note for note in report.notes)


def test_env_check_reports_missing_tenants_file(tmp_path) -> None:
    settings = Settings(
        realtime_voice_api_key="k",
        openai_webhook_secret="s",
        tenants_file=tmp_path / "tenants.json",
    )
    report = check_environment(settings)
    assert not report.ok
    assert any("TENANTS_FILE" in problem for problem in report.problems)


async def test_env_flag_prints_plain_report(capsys) -> None:
    assert await run(env=True) == 1
    output = capsys.readouterr().out
    assert "Environment check: NOT READY" in output
    assert "FIX: REALTIME_VOICE_API_KEY" in output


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
    tenant = Tenant(
        id="default",
        business=BusinessProfile(name="Example HVAC"),
        openai_api_key="test",
    )
    settings = Settings()
    result = await probe_providers(settings, tenant)
    assert result == {"reasoning": "missing_key", "voice_greeting": "passed"}
    assert closed


async def test_auth_check_is_bounded_when_provider_stalls(monkeypatch) -> None:
    import asyncio

    from app.preflight import check_openai_keys, check_reasoning_access

    class Client:
        def __init__(self, **kwargs):
            self.models = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def list(self):
            await asyncio.Event().wait()

        async def retrieve(self, model):
            await asyncio.Event().wait()

    monkeypatch.setattr("openai.AsyncOpenAI", Client)
    monkeypatch.setattr("app.preflight.AUTH_CHECK_TIMEOUT_SECONDS", 0.01)
    settings = Settings(realtime_voice_api_key="test")
    tenant = Tenant(id="default", business=BusinessProfile(name="Acme"))
    assert await check_openai_keys(settings, [tenant]) == {"default": "failed:TimeoutError"}
    assert await check_reasoning_access(settings) == "failed:TimeoutError"


async def test_live_probe_skipped_after_auth_failure(monkeypatch, capsys) -> None:
    import json
    from unittest.mock import AsyncMock

    settings = Settings(realtime_voice_api_key="test", openai_webhook_secret="test")
    monkeypatch.setattr("app.preflight.Settings", lambda: settings)
    monkeypatch.setattr(
        "app.preflight.check_openai_keys",
        AsyncMock(return_value={"default": "failed:401:invalid_api_key"}),
    )
    monkeypatch.setattr(
        "app.preflight.check_reasoning_access", AsyncMock(return_value="failed:401")
    )
    probe = AsyncMock()
    monkeypatch.setattr("app.preflight.probe_providers", probe)
    assert await run(live=True) == 1
    probe.assert_not_awaited()
    report = json.loads(capsys.readouterr().out)
    assert report["provider_checks"] == {"status": "skipped:fix_authentication_or_model_access"}


async def test_reasoning_probe_requires_real_intake_updates_and_correction(monkeypatch) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel

    from app.agent.agent import create_agent
    from app.preflight import probe_providers

    settings = Settings(realtime_voice_api_key="test")
    tenant = Tenant(id="default", business=BusinessProfile(name="Acme"))
    # Reasoning and voice share the platform key; simulate a tenant without a
    # voice key so only the reasoning probe runs.
    monkeypatch.setattr("app.preflight.openai_api_key_for", lambda tenant, settings: None)
    agent = create_agent(settings)
    monkeypatch.setattr("app.agent.agent.create_agent", lambda _: agent)
    agent.model = FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart("Okay.")]))
    result = await probe_providers(settings, tenant)
    assert result["reasoning"] == "failed:intake_or_correction_not_recorded"

    turns = 0

    def model_fn(messages, info):
        nonlocal turns
        if any(isinstance(p, ToolReturnPart) for p in messages[-1].parts):
            return ModelResponse(parts=[TextPart("Recorded.")])
        turns += 1
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "update_call_intake",
                    {
                        "caller_name": "Alex" if turns == 1 else "Jordan",
                        "issue_summary": "AC not cooling",
                    },
                    f"tool_{turns}",
                )
            ]
        )

    agent.model = FunctionModel(model_fn)
    result = await probe_providers(settings, tenant)
    assert result == {"reasoning": "passed", "voice_greeting": "missing_key"}
    assert turns == 2



def test_env_check_says_what_a_caller_would_get() -> None:
    """Recording, texting and prompt mode decide what a caller hears. Say all three."""
    settings = Settings(realtime_voice_api_key="k", openai_webhook_secret="s")
    report = check_environment(settings)
    notes = " | ".join(report.notes)
    assert "call recording is off" in notes
    assert "outbound texting is off" in notes
    assert "PROMPT_MODE=product" in notes
    # Off by default is a note, never a problem: these are choices, not faults.
    assert report.ok


def test_env_check_warns_plainly_when_the_risky_settings_are_on(tmp_path) -> None:
    notice = tmp_path / "notice.pcm"
    notice.write_bytes(b"\x03\x04" * 4800)
    settings = Settings(
        realtime_voice_api_key="k",
        openai_webhook_secret="s",
        recording_enabled=True,
        recording_notice_file=str(notice),
        sms_outbound_enabled=True,
        prompt_mode="demo",
    )
    report = check_environment(settings)
    notes = " | ".join(report.notes)
    assert "call recording is ON" in notes
    assert "outbound texting is ON" in notes
    assert "PROMPT_MODE=demo" in notes
    assert "role-play a customer" in notes


def test_env_check_refuses_recording_with_no_notice_clip() -> None:
    """Recording without the notice is a caller recorded in silence."""
    settings = Settings(
        realtime_voice_api_key="k",
        openai_webhook_secret="s",
        recording_enabled=True,
    )
    report = check_environment(settings)
    assert not report.ok
    assert any("RECORDING_NOTICE_FILE" in problem for problem in report.problems)
    assert "call recording is ON" not in " | ".join(report.notes)


def test_a_second_record_with_no_number_does_not_unconfigure_the_line() -> None:
    """A prospect record with no line of its own must not take the line down.

    This is the shape the live deployment has: one shop with the number, one
    record with none. Every call on the number resolves by the number dialled,
    so the line is answerable and /ready must say configured.
    """
    tenants = [
        Tenant(
            id="demo", business=BusinessProfile(name="River City Heating & Air"),
            phone_numbers=("+13175587752",), owns_shared_line=False,
        ),
        Tenant(id="prospect", business=BusinessProfile(name="Placeholder Heating & Air")),
    ]
    report = check_phone_configuration(_configured_settings(), tenants)
    assert report.configured, report.blockers
    assert any("refused rather than answered as another shop" in w for w in report.warnings)


def test_a_line_where_no_shop_can_be_attributed_is_not_configured() -> None:
    """Two enabled shops, neither with a number or a project id: nothing can route.

    One shop alone is different and stays configured, because the only enabled
    shop answers every call; that case is pinned by the test below.
    """
    tenants = [
        Tenant(id="a", business=BusinessProfile(name="A")),
        Tenant(id="b", business=BusinessProfile(name="B")),
    ]
    report = check_phone_configuration(_configured_settings(), tenants)
    assert not report.configured
    assert any("No enabled shop can receive a call" in b for b in report.blockers)


def test_a_single_enabled_shop_without_a_number_is_still_configured() -> None:
    """The only shop answers every call, so the line is answerable."""
    tenant = Tenant(id="acme", business=BusinessProfile(name="Acme"))
    assert check_phone_configuration(_configured_settings(), [tenant]).configured


def test_a_shop_with_its_own_project_id_alone_is_enough() -> None:
    tenant = Tenant(
        id="acme", business=BusinessProfile(name="Acme"), openai_project_id="proj_abc12345"
    )
    assert check_phone_configuration(_configured_settings(), [tenant]).configured


def test_preflight_names_an_ungated_browser_channel() -> None:
    """The browser channel is paid provider time and, without a token, open."""
    settings = Settings(
        _env_file=None,
        realtime_voice_api_key="test",
        openai_webhook_secret="test-secret",
        browser_channel_token=None,
        browser_max_session_seconds=0,
        browser_max_concurrent_sessions=0,
    )
    report = check_environment(settings)
    joined = " ".join(report.notes)
    assert "BROWSER_CHANNEL_TOKEN" in joined
    assert "BROWSER_MAX_SESSION_SECONDS" in joined
    assert "BROWSER_MAX_CONCURRENT_SESSIONS" in joined


def test_preflight_is_quiet_about_a_gated_browser_channel() -> None:
    settings = Settings(
        _env_file=None,
        realtime_voice_api_key="test",
        openai_webhook_secret="test-secret",
        browser_channel_token="a-token",
        browser_max_session_seconds=600,
        browser_max_concurrent_sessions=2,
    )
    joined = " ".join(check_environment(settings).notes)
    assert "BROWSER_CHANNEL_TOKEN" not in joined
    assert "BROWSER_MAX_SESSION_SECONDS" not in joined


def test_preflight_names_an_uncapped_phone_concurrency() -> None:
    settings = Settings(
        _env_file=None,
        realtime_voice_api_key="test",
        openai_webhook_secret="test-secret",
        phone_max_concurrent_calls=0,
    )
    assert "PHONE_MAX_CONCURRENT_CALLS" in " ".join(check_environment(settings).notes)
    capped = Settings(
        _env_file=None,
        realtime_voice_api_key="test",
        openai_webhook_secret="test-secret",
        phone_max_concurrent_calls=3,
    )
    assert "PHONE_MAX_CONCURRENT_CALLS" not in " ".join(check_environment(capped).notes)
