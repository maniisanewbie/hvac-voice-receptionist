import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.dashboard import router
from app.core.config import Settings
from app.reporting.outbox import ReportOutbox, sink_id
from app.reporting.report import JsonlCallReporter
from tests.test_dashboard import _call_report


def client_for(settings):
    app = FastAPI()
    app.state.settings = settings
    app.include_router(router)
    return TestClient(app)


def test_reports_require_existing_owner_auth():
    client = client_for(Settings(owner_dashboard_token="synthetic-token"))
    assert client.get("/owner/reports").status_code == 403
    assert (
        client.get("/owner/reports", headers={"Authorization": "Bearer wrong"}).status_code == 403
    )
    assert client.post("/owner/reports").status_code == 405
    client = client_for(Settings())
    assert client.get("/owner/reports").status_code == 404


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_read_only_handoff_uses_durable_report_after_local_file_loss(tmp_path):
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    outbox = ReportOutbox(dsn)
    await outbox.initialize()
    report = _call_report().model_copy(
        update={
            "call_id": uuid4().hex,
            "ended_at": datetime.now(UTC),
            "summary": "Caller name: Synthetic caller <script>alert(1)</script>",
            "summary_status": "model_validated",
            "state_source": "postgres",
            "appointment_calendar_ref": "synthetic-calendar-reference",
        }
    )
    sink = JsonlCallReporter(tmp_path / "already-lost.jsonl")
    await outbox.enqueue(report, [sink])
    assert await outbox.claim(report.tenant_id, report.call_id, sink_id(sink))
    await outbox.finish(report.tenant_id, report.call_id, sink_id(sink), "saved")
    settings = Settings(
        owner_dashboard_token="synthetic-token",
        call_state_database_url=dsn,
        call_log_path=tmp_path / "missing-calls.jsonl",
    )
    client = client_for(settings)
    auth = {"Authorization": "Bearer synthetic-token"}
    response = client.get("/owner/reports?limit=1", headers=auth)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    saved = response.json()["reports"][0]
    assert saved["call_id"] == report.call_id
    assert saved["summary"] == report.summary
    assert saved["appointment_calendar_ref"] == report.appointment_calendar_ref
    assert set(saved["delivery_status"].values()) == {"saved"}
    page = client.get("/owner", headers=auth)
    assert page.status_code == 200
    assert "Synthetic caller &lt;script&gt;" in page.text
    assert "synthetic-calendar-reference" in page.text
    assert "Summary: model_validated" in page.text
    assert "<script>alert(1)</script>" not in page.text
    assert client.get("/owner/reports?limit=1000", headers=auth).status_code == 422


async def test_report_store_failure_is_not_an_empty_success(monkeypatch):
    async def failed(*args, **kwargs):
        raise OSError("mock unavailable storage")

    monkeypatch.setattr(ReportOutbox, "recent_reports", failed)
    client = client_for(
        Settings(
            owner_dashboard_token="synthetic-token",
            call_state_database_url="postgresql://test-only",
        )
    )
    headers = {"Authorization": "Bearer synthetic-token"}
    assert client.get("/owner/reports", headers=headers).status_code == 503
    assert client.get("/owner", headers=headers).status_code == 503
