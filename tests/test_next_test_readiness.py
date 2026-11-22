import json
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.next_test_readiness import check_next_test_settings


def ready_settings(**changes):
    values = dict(
        _env_file=None,
        realtime_voice_api_key="fake-key",
        openai_webhook_secret="fake-webhook",
        call_state_database_url="postgresql://fake",
        call_state_required=True,
        call_summary_enabled=True,
        owner_dashboard_token="fake-owner",
        browser_channel_token="fake-browser",
        google_calendar_id="test-calendar@example.test",
        google_service_account_json=json.dumps({"client_email": "fake@example.test"}),
        calendar_test_mode=True,
        calendar_slot_booking_enabled=False,
        phone_max_call_seconds=60,
        browser_max_session_seconds=60,
        phone_max_concurrent_calls=1,
        browser_max_concurrent_sessions=1,
        phone_wrap_up_seconds=10,
        business_name="Demo HVAC Co",
        business_assistant_name="Alex",
        business_timezone="America/Indiana/Indianapolis",
    )
    values.update(changes)
    return Settings(**values)


def check(settings, **changes):
    values = dict(
        planned_max_seconds=60,
        expected_calendar_id="test-calendar@example.test",
        expected_timezone="America/Indiana/Indianapolis",
    )
    values.update(changes)
    return check_next_test_settings(settings, **values)


def test_local_config_can_pass_without_granting_dial_permission():
    report = check(ready_settings())
    assert report["configuration_ok"]
    assert "not permission" in report["scope"]
    assert any("Fresh user yes" in item for item in report["still_required"])
    assert any("carrier-side" in item for item in report["still_required"])
    assert not report["candidate_greeting_selected"]


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"phone_max_call_seconds": 300}, "PHONE_MAX_CALL_SECONDS"),
        ({"browser_max_session_seconds": 0}, "BROWSER_MAX_SESSION_SECONDS"),
        ({"call_state_required": False}, "CALL_STATE_REQUIRED"),
        ({"call_summary_enabled": False}, "CALL_SUMMARY_ENABLED"),
        ({"owner_dashboard_token": None}, "owner report"),
        ({"webhook_only": True}, "owner report"),
        ({"calendar_test_mode": False}, "pending test events"),
        ({"calendar_slot_booking_enabled": True}, "pending test events"),
        ({"google_calendar_id": "different@example.test"}, "test destination"),
        ({"business_timezone": "UTC"}, "timezone"),
        ({"report_email_to": "unexpected@example.test"}, "external email"),
        ({"phone_max_concurrent_calls": 0}, "one concurrent"),
        ({"phone_max_call_seconds": 10}, "minimum viable"),
        ({"phone_wrap_up_seconds": 60}, "Wrap-up"),
    ],
)
def test_incomplete_config_blocks_test_plan(change, problem):
    report = check(ready_settings(**change))
    assert not report["configuration_ok"]
    assert any(problem in value for value in report["problems"])


def test_greeting_stays_inert_until_explicitly_selected():
    settings = ready_settings()
    assert check(settings)["configuration_ok"]
    assert not check(settings, include_candidate_greeting=True)["configuration_ok"]
    settings.phone_greeting_fixture_file = "assets/greetings/demo-hvac-en-gleam.pcm"
    assert check(settings, include_candidate_greeting=True)["configuration_ok"]
    settings.business_assistant_name = "Someone else"
    assert not check(settings, include_candidate_greeting=True)["configuration_ok"]


async def test_required_database_blocks_start_without_dsn(monkeypatch):
    import app.main as main

    settings = Settings(_env_file=None, call_state_required=True)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    with pytest.raises(RuntimeError, match="CALL_STATE_REQUIRED"):
        async with main.lifespan(main.create_app()):
            pytest.fail("must not serve")


async def test_required_database_blocks_start_when_initialization_fails(monkeypatch):
    import app.main as main

    settings = Settings(
        _env_file=None,
        call_state_required=True,
        call_state_database_url=SecretStr("postgresql://fake"),
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(
        "app.agent.state.PostgresCallStateStore.initialize", AsyncMock(side_effect=OSError)
    )
    with pytest.raises(RuntimeError, match="Required durable"):
        async with main.lifespan(main.create_app()):
            pytest.fail("must not serve")


async def test_required_storage_initializes_state_and_report_tables(monkeypatch):
    import app.main as main

    settings = Settings(
        _env_file=None,
        call_state_required=True,
        call_state_database_url=SecretStr("postgresql://fake"),
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    state_init = AsyncMock()
    report_init = AsyncMock()
    alert_init = AsyncMock()
    sms_init = AsyncMock()
    monkeypatch.setattr("app.owner_sms_store.OwnerSmsStore.initialize", sms_init)
    monkeypatch.setattr("app.reporting.emergency.EmergencyAlertStore.initialize", alert_init)
    monkeypatch.setattr("app.agent.state.PostgresCallStateStore.initialize", state_init)
    monkeypatch.setattr("app.reporting.outbox.ReportOutbox.initialize", report_init)
    async with main.lifespan(main.create_app()):
        state_init.assert_awaited_once()
        report_init.assert_awaited_once()
        alert_init.assert_awaited_once()
        sms_init.assert_awaited_once()
