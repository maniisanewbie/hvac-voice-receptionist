import os

import pytest

from app.core.config import Settings
from app.next_test import check_next_test


async def test_missing_dependencies_fail_closed_without_secret_echo():
    report = await check_next_test(Settings())
    assert not report.configured
    assert any("Postgres" in b for b in report.blockers)
    assert any("destination" in b for b in report.blockers)
    assert any("Telnyx" in b for b in report.unverified)


async def test_configured_is_not_live_verified(tmp_path):
    settings = Settings(
        realtime_voice_api_key="fake",
        openai_webhook_secret="fake",
        phone_max_call_seconds=60,
        call_state_database_url="postgresql://fake:private@invalid/db",
        call_report_path=tmp_path / "reports.jsonl",
        work_calendar_path=tmp_path / "requests.jsonl",
    )
    report = await check_next_test(settings)
    assert report.configured
    assert any("Postgres connection" in b for b in report.unverified)
    assert "private" not in str(report)
    report = await check_next_test(settings, delivery="email", booking="reservation")
    assert not report.configured
    assert any("disabled" in b for b in report.blockers)
    assert any("SMTP" in b for b in report.blockers)


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_real_database_readiness_rolls_back(tmp_path):
    settings = Settings(
        realtime_voice_api_key="fake",
        openai_webhook_secret="fake",
        phone_max_call_seconds=60,
        call_state_database_url=os.environ["LOCAL_TEST_POSTGRES_DSN"],
        call_report_path=tmp_path / "reports.jsonl",
        work_calendar_path=tmp_path / "requests.jsonl",
    )
    report = await check_next_test(settings, database=True)
    assert report.configured
    assert any("rolled back" in b for b in report.proven)
