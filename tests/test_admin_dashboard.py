"""Admin dashboard: cookie/Bearer auth, cross-tenant read-only view, XSS escaping."""

import contextlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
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
        assert "That password did not match" in response.text
        assert 'action="/admin/login"' in response.text


def test_admin_login_throttle_explains_the_wait(tmp_path, monkeypatch):
    from app.api.routes import admin
    from app.owner_auth import OwnerSessions

    monkeypatch.setattr(admin, "_ADMIN_LOGIN_LIMIT", OwnerSessions())
    with _client(_settings(tmp_path)) as client:
        for _ in range(8):
            assert client.post("/admin/login", data={"token": "wrong"}).status_code == 403
        response = client.post("/admin/login", data={"token": TOKEN})
    assert response.status_code == 429
    assert response.headers["retry-after"] == "300"
    assert "Wait five minutes" in response.text


def test_today_is_the_landing_page_and_names_the_shops(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.get("/admin", headers=AUTH_COOKIE)
        assert response.status_code == 200
        assert "<h1>Today</h1>" in response.text
        assert "2 shops" in response.text
        assert any(f"call {word} since midnight" in response.text for word in ("report", "reports"))
        assert "without a report" in response.text
        assert "Reached a person" not in response.text
        # The five-screen nav, and none of the retired eleven-area nav.
        for href in ("/admin/queue", "/admin/shops", "/admin/money", "/admin/health"):
            assert f'href="{href}"' in response.text
        for gone in ("/admin/verifications", "/admin/numbers", "/admin/clients"):
            assert f'href="{gone}"' not in response.text


def test_consoles_holds_the_number_and_the_ids_to_copy(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.get("/admin/consoles", headers=AUTH_COOKIE)
        assert response.status_code == 200
        assert "+13175587752" in response.text
        assert "/webhooks/openai/demo" in response.text


def test_calls_page_lists_the_recorded_calls(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(settings.call_log_path, _call_report(), _call_report(tenant_id="client"))
    with _client(settings) as client:
        response = client.get("/admin/calls", headers=AUTH_COOKIE)
        assert response.status_code == 200
        assert "Jordan" in response.text
        assert "42s" in response.text
        assert "no address" in response.text


def test_queue_carries_an_unfinished_request(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    request = _pending_request()
    request = request.model_copy(
        update={"created_at": datetime.now(UTC)}
    ) if hasattr(request, "created_at") else request
    settings.work_calendar_path.write_text(
        request.model_dump_json() + "\n", encoding="utf-8"
    )
    with _client(settings) as client:
        response = client.get("/admin/queue", headers=AUTH_COOKIE)
        assert response.status_code == 200
        assert "Request with no decision" in response.text
        assert "AC not cooling" in response.text


def test_queue_carries_a_call_missing_an_address_from_today(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    call = _call_report()
    call = call.model_copy(update={"ended_at": datetime.now(UTC)})
    _write_calls(settings.call_log_path, call)
    with _client(settings) as client:
        response = client.get("/admin/queue", headers=AUTH_COOKIE)
        assert "Call missing a name or address" in response.text
        today = client.get("/admin", headers=AUTH_COOKIE)
        assert "needs you" in today.text


def test_a_call_older_than_a_week_folds_out_of_the_queue(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(settings.call_log_path, _call_report())
    with _client(settings) as client:
        response = client.get("/admin/queue", headers=AUTH_COOKIE)
        assert "Call missing a name or address" not in response.text


def test_admin_escapes_caller_supplied_html(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_calls(
        settings.call_log_path,
        _call_report(intake=CallIntake(caller_name="<script>alert(1)</script>")),
    )
    with _client(settings) as client:
        response = client.get("/admin/calls", headers=AUTH_COOKIE)
        assert "<script>alert(1)</script>" not in response.text
        assert "&lt;script&gt;" in response.text


def test_a_call_timestamped_in_the_future_does_not_read_as_a_negative_age() -> None:
    from app.admin.screens import _lights

    now = datetime.now(UTC)
    page = _lights("up", [], now + timedelta(hours=2), now)
    assert "just now" in page
    assert "min ago" not in page


def test_a_queue_row_from_the_future_reads_as_just_now() -> None:
    from app.admin.screens import QueueItem

    now = datetime.now(UTC)
    ahead = QueueItem(
        "short_call", "Call under 30 seconds", "demo", now + timedelta(hours=1), "", ""
    )
    assert ahead.age(now) == "just now"
    older = QueueItem(
        "short_call", "Call under 30 seconds", "demo", now - timedelta(minutes=5), "", ""
    )
    assert older.age(now) == "5 min"


def test_the_webhook_light_names_the_shop_missing_a_secret(tmp_path: Path) -> None:
    """The real gate resolves per shop with a platform fallback, so the light must too."""
    settings = _settings(tmp_path)
    settings = settings.model_copy(update={"openai_webhook_secret": None})
    with _client(settings) as client:
        response = client.get("/admin/health", headers=AUTH_COOKIE)
        assert "no signing secret for: demo, client" in response.text


def test_the_queue_says_when_the_inbox_could_not_be_read(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    class DeadInbox:
        async def list(self, **kwargs):
            raise RuntimeError("inbox is down")

    with _client(settings) as client:
        app.state.sms_inbox = DeadInbox()
        try:
            response = client.get("/admin/queue", headers=AUTH_COOKIE)
            assert "Could not read the inbox" in response.text
            today = client.get("/admin", headers=AUTH_COOKIE)
            assert "Could not read the inbox" in today.text
        finally:
            app.state.sms_inbox = None
