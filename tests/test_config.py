from app.core.config import Settings


def test_blank_env_values_fall_back_to_defaults() -> None:
    settings = Settings(
        realtime_voice_api_key="",
        realtime_voice_model="",
        realtime_voice_voice="",
        realtime_voice_idle_timeout_seconds="",
    )
    assert settings.realtime_voice_api_key is None
    assert settings.realtime_voice_model == "gpt-live-1"
    assert settings.realtime_voice_voice == "gleam"
    assert settings.realtime_voice_idle_timeout_seconds == 30.0


def test_explicit_values_are_kept() -> None:
    settings = Settings(
        realtime_voice_api_key="k2",
        realtime_voice_model="m2",
        realtime_voice_voice="v2",
    )
    assert settings.realtime_voice_model == "m2"
    assert settings.realtime_voice_voice == "v2"


def test_new_settings_defaults() -> None:
    settings = Settings()
    assert settings.openai_webhook_secret is None
    assert settings.tenants_file is None
    assert settings.default_tenant_id is None
    assert settings.business_transfer_target_uri is None
    assert settings.phone_max_call_seconds == 1800.0
    assert settings.phone_min_viable_call_seconds == 20.0


def test_dashboard_settings_defaults() -> None:
    from pathlib import Path

    settings = Settings()
    assert settings.owner_dashboard_token is None
    # conftest points CALL_LOG_PATH at a temp file; a blank explicit value
    # still resolves to the field default.
    assert Settings(call_log_path="").call_log_path == Path("reports/call_log.jsonl")


def test_blank_new_settings_fall_back() -> None:
    import os

    os.environ["PHONE_MAX_CALL_SECONDS"] = ""
    os.environ["OPENAI_WEBHOOK_SECRET"] = ""
    try:
        settings = Settings()
    finally:
        os.environ["PHONE_MAX_CALL_SECONDS"] = ""
    assert settings.openai_webhook_secret is None
    assert settings.phone_max_call_seconds == 1800.0


def test_timeouts_reject_negative_and_nonfinite_values() -> None:
    import pytest
    from pydantic import ValidationError

    for field in (
        "phone_max_call_seconds",
        "phone_min_viable_call_seconds",
        "realtime_voice_idle_timeout_seconds",
    ):
        for value in (-1, float("inf"), float("nan")):
            with pytest.raises(ValidationError):
                Settings(**{field: value})
        assert getattr(Settings(**{field: 0}), field) == 0



def test_tenant_secret_env_reference(monkeypatch):
    from app.tenants.models import Tenant

    monkeypatch.setenv("CLIENT_OPENAI_API_KEY", "sk-test-client-key")
    tenant = Tenant.model_validate(
        {
            "id": "client",
            "business": {"name": "Shop"},
            "openai_api_key": "env:CLIENT_OPENAI_API_KEY",
            "openai_webhook_secret": "env:MISSING_SECRET_VAR",
        }
    )
    assert tenant.openai_api_key.get_secret_value() == "sk-test-client-key"
    assert tenant.openai_webhook_secret is None
