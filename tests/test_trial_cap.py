"""Trial cap: admission decisions, config validation, usage lookup."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

from app.agent.intake import CallIntake
from app.calls.trial import decide_trial_call, tenant_trial_usage_seconds
from app.core.config import Settings
from app.reporting.report import CallReport
from app.tenants.models import DEFAULT_TRIAL_ENDED_MESSAGE, TrialConfig

START = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
NOW = START + timedelta(hours=3)


def make_trial(**overrides) -> TrialConfig:
    values = {
        "started_at": START,
        "ends_at": START + timedelta(days=2),
        "max_minutes": 30.0,
        "max_call_seconds": 300.0,
    }
    values.update(overrides)
    return TrialConfig(**values)


def make_report(tenant_id: str, billed_seconds: float, ended_at: datetime) -> CallReport:
    return CallReport(
        call_id=str(uuid4()),
        channel="phone",
        tenant_id=tenant_id,
        business_name="Test Shop",
        caller_number=None,
        called_number=None,
        end_reason="completed",
        billed_seconds=billed_seconds,
        ended_at=ended_at,
        intake=CallIntake(),
        missing_for_booking=[],
        appointment_calendar_ref=None,
    )


class TestDecideTrialCall:
    def test_ok_within_limits_caps_call_at_trial_limit(self):
        decision = decide_trial_call(
            trial=make_trial(),
            used_seconds=60.0,
            now=NOW,
            settings_max_seconds=900.0,
            min_viable_seconds=20.0,
        )
        assert decision.allowed and decision.reason == "ok"
        assert decision.call_cap_seconds == 300.0

    def test_remaining_below_call_cap_tightens_the_cap(self):
        decision = decide_trial_call(
            trial=make_trial(),
            used_seconds=29.0 * 60.0,  # 60s left
            now=NOW,
            settings_max_seconds=900.0,
            min_viable_seconds=20.0,
        )
        assert decision.allowed
        assert decision.call_cap_seconds == 60.0

    def test_minutes_used_denies(self):
        decision = decide_trial_call(
            trial=make_trial(),
            used_seconds=30.0 * 60.0,
            now=NOW,
            settings_max_seconds=900.0,
            min_viable_seconds=20.0,
        )
        assert not decision.allowed and decision.reason == "trial_minutes_used"
        assert decision.call_cap_seconds is None

    def test_remaining_below_min_viable_denies(self):
        decision = decide_trial_call(
            trial=make_trial(),
            used_seconds=30.0 * 60.0 - 19.0,
            now=NOW,
            settings_max_seconds=900.0,
            min_viable_seconds=20.0,
        )
        assert not decision.allowed
        assert decision.reason == "trial_remaining_below_viable"

    def test_expired_denies(self):
        decision = decide_trial_call(
            trial=make_trial(),
            used_seconds=0.0,
            now=START + timedelta(days=3),
            settings_max_seconds=900.0,
            min_viable_seconds=20.0,
        )
        assert not decision.allowed and decision.reason == "trial_expired"

    def test_unknown_usage_still_caps_per_call(self):
        decision = decide_trial_call(
            trial=make_trial(),
            used_seconds=None,
            now=NOW,
            settings_max_seconds=900.0,
            min_viable_seconds=20.0,
        )
        assert decision.allowed and decision.reason == "usage_unknown"
        assert decision.call_cap_seconds == 300.0

    def test_unknown_usage_past_end_still_denies(self):
        decision = decide_trial_call(
            trial=make_trial(),
            used_seconds=None,
            now=START + timedelta(days=3),
            settings_max_seconds=900.0,
            min_viable_seconds=20.0,
        )
        assert not decision.allowed and decision.reason == "trial_expired"

    def test_lower_settings_cap_wins(self):
        decision = decide_trial_call(
            trial=make_trial(),
            used_seconds=0.0,
            now=NOW,
            settings_max_seconds=120.0,
            min_viable_seconds=20.0,
        )
        assert decision.call_cap_seconds == 120.0


class TestTrialConfig:
    def test_naive_timestamps_rejected(self):
        with pytest.raises(ValidationError):
            TrialConfig(
                started_at=datetime(2026, 12, 3, 9, 0),
                ends_at=datetime(2026, 12, 5, 9, 0),
                max_minutes=30.0,
                max_call_seconds=300.0,
            )

    def test_end_before_start_rejected(self):
        with pytest.raises(ValidationError):
            TrialConfig(
                started_at=START,
                ends_at=START - timedelta(seconds=1),
                max_minutes=30.0,
                max_call_seconds=300.0,
            )

    def test_default_ended_message(self):
        assert make_trial().ended_message == DEFAULT_TRIAL_ENDED_MESSAGE


class TestUsageLookup:
    async def test_jsonl_fallback_sums_only_tenant_since_start(
        self, tmp_path, monkeypatch
    ):
        log = tmp_path / "calls.jsonl"
        reports = [
            make_report("t1", 100.0, START + timedelta(minutes=10)),
            make_report("t1", 50.0, START - timedelta(minutes=10)),  # before start
            make_report("t2", 999.0, START + timedelta(minutes=5)),  # other tenant
            make_report("t1", 25.0, START + timedelta(minutes=20)),
        ]
        log.write_text("".join(r.model_dump_json() + "\n" for r in reports))
        settings = Settings(call_log_path=log)
        used = await tenant_trial_usage_seconds(settings, "t1", START)
        assert used == 125.0

    async def test_postgres_failure_falls_back_to_jsonl(self, tmp_path, monkeypatch):
        log = tmp_path / "calls.jsonl"
        log.write_text(
            make_report("t1", 42.0, START + timedelta(minutes=1)).model_dump_json()
            + "\n"
        )
        settings = Settings(
            call_log_path=log,
            call_state_database_url=SecretStr("postgres://u:p@example.invalid/db"),
        )
        used = await tenant_trial_usage_seconds(settings, "t1", START)
        assert used == 42.0

    async def test_lookup_failure_raises(self, tmp_path, monkeypatch):
        log = tmp_path / "calls.jsonl"
        log.write_text("")
        settings = Settings(call_log_path=log)

        def boom(path, model):
            raise OSError("disk gone")

        monkeypatch.setattr("app.api.routes.dashboard._read_models", boom)
        with pytest.raises(OSError):
            await tenant_trial_usage_seconds(settings, "t1", START)
