"""Admin dashboard: cookie/Bearer auth, cross-tenant read-only view, XSS escaping."""

import contextlib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from app.agent.intake import CallIntake
from app.core.config import Settings
from app.main import app
from app.reporting.report import CallReport
from app.scheduling.calendar import PendingAppointmentRequest
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry

TOKEN = "test-admin-token"
AUTH_COOKIE = {"Cookie": f"admin_token={TOKEN}"}


def _settings(tmp_path: Path, token: str | None = TOKEN) -> Settings:
    return Settings(
        owner_dashboard_token=token,
        call_log_path=tmp_path / "calls.jsonl",
        work_calendar_path=tmp_path / "calendar.jsonl",
        call_state_database_url=None,
    )


@contextlib.contextmanager
def _client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(app) as client:
        app.state.settings = settings
        app.state.tenants = InMemoryTenantRegistry(
            [
                Tenant(
                    id="demo",
                    business={"name": "River City Heating & Air"},
                    phone_numbers=("+13175587752",),
                ),
                Tenant(id="client", business={"name": "Placeholder Client"}),
            ]
        )
        yield client


def _call_report(
    tenant_id: str = "demo",
    caller_number: str = "+15551234567",
    intake: CallIntake | None = None,
) -> CallReport:
    intake = intake or CallIntake(caller_name="Jordan", urgency="urgent")
    return CallReport(
        call_id=f"call-{tenant_id}-{caller_number}",
        channel="phone",
        tenant_id=tenant_id,
        business_name="River City Heating & Air",
        caller_number=caller_number,
        called_number="+13175587752",
        end_reason="remote",
        billed_seconds=42.0,
        ended_at=datetime(2026, 10, 29, 15, 30, tzinfo=UTC),
        intake=intake,
        missing_for_booking=intake.missing_for_booking(),
        appointment_calendar_ref=None,
    )


def _write_calls(path: Path, *reports: CallReport) -> None:
    path.write_text(
        "".join(r.model_dump_json() + "\n" for r in reports), encoding="utf-8"
    )


def _pending_request(tenant_id: str = "demo") -> PendingAppointmentRequest:
    return PendingAppointmentRequest(
        tenant_id=tenant_id,
        call_id="call-1",
        business_name="River City Heating & Air",
        caller_name="Jordan",
        callback_phone="+15551234567",
        service_address="12 Main St",
        system_type="central AC",
        issue_summary="AC not cooling",
        urgency="urgent",
        preferred_window="tomorrow morning",
    )


def test_admin_disabled_returns_404(tmp_path: Path) -> None:
    with _client(_settings(tmp_path, token=None)) as client:
        assert client.get("/admin").status_code == 404
        assert client.get("/admin/login").status_code == 404


def test_admin_requires_cookie_or_bearer(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        assert client.get("/admin").status_code == 403
        assert (
            client.get("/admin", headers={"Authorization": f"Bearer {TOKEN}"}).status_code
            == 200
        )


def test_login_sets_cookie_and_redirects(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.post(
            "/admin/login", data={"token": TOKEN}, follow_redirects=False
        )
        assert response.status_code == 303
        cookie = response.headers["set-cookie"]
        assert "admin_token=" in cookie
        assert "HttpOnly" in cookie and "Secure" in cookie


def test_login_wrong_token_is_generic_403(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.post(
            "/admin/login", data={"token": "wrong"}, follow_redirects=False
        )
        assert response.status_code == 403


def test_admin_lists_numbers_and_clients(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.get("/admin", headers=AUTH_COOKIE)
        assert response.status_code == 200
        assert "+13175587752" in response.text
        assert "River City Heating &amp; Air" in response.text
        assert "Placeholder Client" in response.text
        assert "Postgres" in response.text


def test_admin_lists_jobs_and_calls_from_jsonl(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(
        settings.call_log_path, _call_report(), _call_report(tenant_id="client")
    )
    settings.work_calendar_path.write_text(
        _pending_request().model_dump_json() + "\n", encoding="utf-8"
    )
    with _client(settings) as client:
        response = client.get("/admin", headers=AUTH_COOKIE)
        assert response.status_code == 200
        assert "AC not cooling" in response.text
        assert "42.0s" in response.text
        # Usage rollup: one row per tenant, 42s billed each.
        assert response.text.count("42s (0.7 min)") == 2


def test_admin_escapes_caller_supplied_html(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(
        settings.call_log_path,
        _call_report(intake=CallIntake(caller_name="<script>alert(1)</script>")),
    )
    with _client(settings) as client:
        response = client.get("/admin", headers=AUTH_COOKIE)
        assert "<script>alert(1)</script>" not in response.text
        assert "&lt;script&gt;" in response.text
