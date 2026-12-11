"""Owner dashboard: cookie/Bearer auth, tenant scoping, XSS escaping, GET-only."""

import contextlib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from app.agent.intake import CallIntake
from app.api.routes.dashboard import router as dashboard_router
from app.core.config import Settings
from app.main import app
from app.reporting.report import CallReport
from app.scheduling.calendar import PendingAppointmentRequest

TOKEN = "test-dashboard-token"
AUTH_COOKIE = {"Cookie": f"owner_token={TOKEN}"}


def _settings(tmp_path: Path, token: str | None = TOKEN) -> Settings:
    return Settings(
        owner_dashboard_token=token,
        call_log_path=tmp_path / "calls.jsonl",
        work_calendar_path=tmp_path / "calendar.jsonl",
    )


@contextlib.contextmanager
def _client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(app) as client:
        app.state.settings = settings
        yield client


def _call_report(
    tenant_id: str = "default",
    caller_number: str = "+15551234567",
    intake: CallIntake | None = None,
) -> CallReport:
    intake = intake or CallIntake(caller_name="Jordan", urgency="urgent")
    return CallReport(
        call_id=f"call-{tenant_id}-{caller_number}",
        channel="phone",
        tenant_id=tenant_id,
        business_name="Acme HVAC",
        caller_number=caller_number,
        called_number="+15555550100",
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


def _pending_request(tenant_id: str = "default") -> PendingAppointmentRequest:
    return PendingAppointmentRequest(
        tenant_id=tenant_id,
        call_id="call-1",
        business_name="Acme HVAC",
        caller_name="Jordan",
        callback_phone="+15551234567",
        service_address="12 Main St",
        system_type="central AC",
        issue_summary="AC not cooling",
        urgency="urgent",
        preferred_window="tomorrow morning",
    )


def test_dashboard_disabled_returns_404(tmp_path: Path) -> None:
    with _client(_settings(tmp_path, token=None)) as client:
        assert client.get("/owner", headers=AUTH_COOKIE).status_code == 404
        assert client.get("/owner/login").status_code == 404
        response = client.post("/owner/login", data={"token": TOKEN})
        assert response.status_code == 404


def test_dashboard_requires_cookie_or_bearer(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        # No credential at all -> 403 (the route exists, the caller is rejected).
        assert client.get("/owner").status_code == 403
        # Query-param tokens are not accepted (tokens never appear in URLs).
        assert client.get("/owner", params={"token": TOKEN}).status_code == 403
        response = client.get("/owner", headers={"Cookie": "owner_token=wrong"})
        assert response.status_code == 403
        response = client.get("/owner", headers={"Authorization": "Bearer wrong"})
        assert response.status_code == 403
        # Valid credentials via cookie or Bearer.
        assert client.get("/owner", headers=AUTH_COOKIE).status_code == 200
        response = client.get("/owner", headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]


def test_login_sets_cookie_and_redirects(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.post(
            "/owner/login", data={"token": TOKEN}, follow_redirects=False
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/owner"
        cookie = response.headers["set-cookie"]
        assert f"owner_token={TOKEN}" in cookie
        assert "httponly" in cookie.lower()
        assert "secure" in cookie.lower()
        assert "samesite=strict" in cookie.lower()


def test_login_wrong_token_is_generic_403(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.post(
            "/owner/login", data={"token": "wrong"}, follow_redirects=False
        )
        assert response.status_code == 403
        assert "set-cookie" not in response.headers
        response = client.post("/owner/login", data={}, follow_redirects=False)
        assert response.status_code == 403


def test_login_form_renders(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.get("/owner/login")
    assert response.status_code == 200
    assert 'action="/owner/login"' in response.text


def test_dashboard_lists_ended_call(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(settings.call_log_path, _call_report())
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)
    assert response.status_code == 200
    body = response.text
    assert "Tenant: default" in body
    assert "+15551234567" in body
    assert "The call ended" in body
    assert "Jordan" in body
    assert "Number:" in body and "The call ended" in body
    assert "Recent calls (1)" in body


def test_dashboard_lists_pending_requests(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.work_calendar_path.write_text(
        _pending_request().model_dump_json() + "\n", encoding="utf-8"
    )
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)
    assert response.status_code == 200
    body = response.text
    assert "Waiting for you to confirm (1)" in body
    assert "Jordan" in body
    assert "AC not cooling" in body
    assert "tomorrow morning" in body
    assert "pending_confirmation" in body


def test_dashboard_scopes_records_by_tenant(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(
        settings.call_log_path,
        _call_report(tenant_id="alpha", caller_number="+15550000001"),
        _call_report(tenant_id="beta", caller_number="+15550000002"),
    )
    settings.work_calendar_path.write_text(
        _pending_request(tenant_id="beta").model_dump_json() + "\n", encoding="utf-8"
    )
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)
    assert response.status_code == 200
    body = response.text
    alpha = body.index("Tenant: alpha")
    beta = body.index("Tenant: beta")
    assert alpha < beta
    # alpha's section has only its own call; beta's section has its call and
    # the pending request.
    alpha_section, beta_section = body[alpha:beta], body[beta:]
    assert "+15550000001" in alpha_section and "+15550000002" not in alpha_section
    assert "+15550000002" in beta_section and "+15550000001" not in beta_section
    assert "Waiting for you to confirm (0)" in alpha_section
    assert "Waiting for you to confirm (1)" in beta_section
    assert "tomorrow morning" in beta_section


def test_dashboard_escapes_intake_html(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    intake = CallIntake(
        caller_name="<script>alert(1)</script>",
        issue_summary="<b>AC</b>",
        message_for_staff="<img src=x onerror=alert(1)>",
    )
    _write_calls(settings.call_log_path, _call_report(intake=intake))
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)
    assert response.status_code == 200
    body = response.text
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "&lt;b&gt;AC&lt;/b&gt;" in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body


def test_dashboard_skips_corrupt_lines(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.call_log_path.write_text(
        _call_report().model_dump_json() + "\nnot-json\n{bad\n", encoding="utf-8"
    )
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)
    assert response.status_code == 200
    assert "2 corrupt record(s) skipped." in response.text
    assert "Recent calls (1)" in response.text


def test_dashboard_is_get_only(tmp_path: Path) -> None:
    write_methods = {"POST", "PUT", "DELETE", "PATCH"}
    owner_write_routes = [
        route
        for route in dashboard_router.routes
        if route.path == "/owner" and route.methods & write_methods
    ]
    assert owner_write_routes == []
    with _client(_settings(tmp_path)) as client:
        for method in (client.post, client.put, client.delete):
            response = method("/owner", headers=AUTH_COOKIE)
            assert response.status_code == 405



def test_the_calls_list_says_when_it_stops_before_the_oldest_call(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    reports = [
        _call_report(caller_number=f"+1555123456{index}") for index in range(55)
    ]
    _write_calls(settings.call_log_path, *reports)
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)

    assert response.status_code == 200
    assert "Recent calls (55)" in response.text
    assert "Showing the newest 50 of 55. Older calls are not listed on this page." in (
        response.text
    )


def test_a_short_calls_list_does_not_carry_the_note(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(settings.call_log_path, _call_report())
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)

    assert "Older calls are not listed on this page." not in response.text


def test_an_empty_page_says_what_it_cannot_show(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)

    assert response.status_code == 200
    assert "No calls or pending requests recorded yet." in response.text
    assert "the carrier's own call log is the record that the phone rang" in response.text


def test_a_page_with_calls_does_not_repeat_the_empty_note(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(settings.call_log_path, _call_report())
    with _client(settings) as client:
        response = client.get("/owner", headers=AUTH_COOKIE)

    assert "carrier's own call log" not in response.text
