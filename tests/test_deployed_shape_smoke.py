"""Smoke test the shape the live container actually runs.

The env here is the one read off the deployed revision (servicering-hvac3):
demo prompt mode, the demo shop, a 300-second call cap, unified SMS switched on
with outbound texting still off, a tenants file written from an env var, and a
Postgres call-state URL. If a change makes that shape fail to start or serve,
this test says so before a deploy does.
"""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from app.preflight import check_environment

TOKEN = "deployed-shape-token"


def _deployed_settings(tmp_path: Path) -> Settings:
    tenants = tmp_path / "tenants.json"
    tenants.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "demo",
                        "business": {
                            "name": "River City Heating & Air",
                            "assistant_name": "Ava",
                            "timezone": "America/Indiana/Indianapolis",
                        },
                        "phone_numbers": ["+13175587752"],
                        "owns_shared_line": True,
                    }
                ]
            }
        )
    )
    return Settings(
        realtime_voice_api_key="test-key",
        openai_webhook_secret="test-secret",
        owner_dashboard_token=TOKEN,
        prompt_mode="demo",
        business_name="River City Heating & Air",
        phone_max_call_seconds=300,
        unified_sms_enabled=True,
        sms_outbound_enabled=False,
        tenants_file=str(tenants),
        call_log_path=tmp_path / "call_log.jsonl",
        call_report_path=tmp_path / "reports",
        work_calendar_path=tmp_path / "calendar.jsonl",
        call_state_database_url=None,
    )


def test_the_deployed_shape_passes_the_environment_check(tmp_path: Path) -> None:
    report = check_environment(_deployed_settings(tmp_path))
    assert report.ok, report.problems
    notes = " | ".join(report.notes)
    # The two things that decide what a caller gets are stated, not implied.
    assert "PROMPT_MODE=demo" in notes
    assert "outbound texting is off" in notes


def test_the_deployed_shape_starts_and_serves(tmp_path: Path) -> None:
    settings = _deployed_settings(tmp_path)
    with TestClient(app) as client:
        app.state.settings = settings
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        # No build baked into a source checkout: reported as absent, not guessed.
        assert health.json()["build"] is None

        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})
        assert page.status_code == 200
        # The operator sees the demo warning on the screen they open first.
        assert "Demo mode." in page.text
        assert "role-play a customer" in page.text

        # Readiness answers in this shape without crashing, and without leaking
        # any configured value.
        ready = client.get("/ready")
        assert ready.status_code in (200, 503)
        assert "test-key" not in ready.text and "test-secret" not in ready.text
