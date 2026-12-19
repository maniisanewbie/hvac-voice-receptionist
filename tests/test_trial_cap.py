"""Trial cap: admission decisions, config validation, usage lookup."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

from app.agent.intake import CallIntake
from app.calls.trial import (
    TrialUsageUnavailable,
    decide_trial_call,
    tenant_trial_usage_seconds,
)
from app.core.config import Settings
from app.reporting.outbox import ReportOutbox
from app.reporting.report import CallReport
from app.tenants.models import DEFAULT_TRIAL_ENDED_MESSAGE, TrialConfig

START = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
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

    def test_the_caller_is_not_told_about_the_shops_trial(self):
        """The caller is the shop's customer; the trial is the shop's business."""
        message = make_trial().ended_message.lower()

        assert "trial" not in message
        assert "shop" in message
        assert "cannot take calls" in message


class TestUsageLookup:
    async def test_durable_tenant_window_counts_phone_minutes_only(self, monkeypatch):
        async def period(self, start, end, *, tenant_id, limit):
            assert (start, end, tenant_id, limit) == (START, NOW, "t1", 1001)
            phone = make_report("t1", 100, START + timedelta(minutes=1))
            browser = phone.model_copy(update={"channel": "browser", "billed_seconds": 25.0})
            return [r.model_dump(mode="json") for r in (phone, browser)]

        monkeypatch.setattr(ReportOutbox, "reports_in_period", period)
        settings = Settings(_env_file=None, call_state_database_url=SecretStr("local-stub"))
        assert await tenant_trial_usage_seconds(settings, "t1", START, until=NOW) == 100

    async def test_a_browser_report_without_a_duration_does_not_break_the_shop(
        self, monkeypatch
    ):
        """One console session used to raise for every later trial read of the shop."""

        async def period(self, *args, **kwargs):
            phone = make_report("t1", 42.0, START + timedelta(minutes=1))
            browser = phone.model_copy(update={"channel": "browser", "billed_seconds": None})
            return [r.model_dump(mode="json") for r in (phone, browser)]

        monkeypatch.setattr(ReportOutbox, "reports_in_period", period)
        settings = Settings(_env_file=None, call_state_database_url=SecretStr("local-stub"))
        assert await tenant_trial_usage_seconds(settings, "t1", START, until=NOW) == 42

    @pytest.mark.parametrize("case", ["nonfinite phone", "limit", "failure"])
    async def test_incomplete_data_is_not_zero_or_a_partial_total(self, monkeypatch, case):
        async def period(self, *args, **kwargs):
            if case == "failure":
                raise OSError("offline stub")
            report = make_report("t1", 42.0, START + timedelta(minutes=1)).model_dump()
            if case == "limit":
                return [report] * 1001
            report.update(billed_seconds=float("nan"))
            return [report]

        monkeypatch.setattr(ReportOutbox, "reports_in_period", period)
        settings = Settings(_env_file=None, call_state_database_url=SecretStr("local-stub"))
        with pytest.raises(TrialUsageUnavailable):
            await tenant_trial_usage_seconds(settings, "t1", START, until=NOW)

    async def test_local_file_is_not_authoritative_for_trial(self, tmp_path):
        log = tmp_path / "calls.jsonl"
        log.write_text(make_report("t1", 42.0, START).model_dump_json() + "\n")
        with pytest.raises(TrialUsageUnavailable, match="No durable report store"):
            await tenant_trial_usage_seconds(Settings(_env_file=None, call_log_path=log),
                                             "t1", START, until=NOW)
