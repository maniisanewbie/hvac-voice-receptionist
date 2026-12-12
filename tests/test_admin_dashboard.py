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
        assert client.get("/admin/today").status_code == 404
        assert client.get("/admin/login").status_code == 404


def test_admin_requires_cookie_or_bearer(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        assert client.get("/admin/today").status_code == 403
        assert (
            client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"}).status_code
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


def test_today_names_the_shops_and_is_reachable_from_the_nav(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        response = client.get("/admin/today", headers=AUTH_COOKIE)
        assert response.status_code == 200
        assert "<h1>Today</h1>" in response.text
        assert "2 shops" in response.text
        assert "call report totals unavailable" in response.text
        assert "without a report" in response.text
        assert "Reached a person" not in response.text
        # The nav, and none of the retired eleven-area nav.
        for href in ("/admin/queue", "/admin", "/admin/money", "/admin/health"):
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
        today = client.get("/admin/today", headers=AUTH_COOKIE)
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
            today = client.get("/admin/today", headers=AUTH_COOKIE)
            assert "Could not read the inbox" in today.text
        finally:
            app.state.sms_inbox = None



def test_money_and_today_include_shop_outside_global_recent_sample(tmp_path, monkeypatch):
    from app.api.routes import admin, admin_money
    from app.reporting.outbox import ReportOutbox

    now = datetime(2026, 12, 11, 12, tzinfo=UTC)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(admin, "datetime", Fixed)
    monkeypatch.setattr(admin_money, "datetime", Fixed)
    old = _call_report("client").model_copy(update={
        "ended_at": now - timedelta(hours=6), "billed_seconds": 120.0,
        "delivery_status": {"opaque-sms": "accepted", "opaque-email": "dry_run"},
    })
    sample = [_call_report().model_copy(update={
        "call_id": f"newer-{i}", "ended_at": now - timedelta(minutes=i + 1),
    }) for i in range(51)]
    assert old not in sample[:50]

    async def recent(self, limit):
        return [c.model_dump(mode="json") for c in sample[:limit]]

    async def period(self, start, end, *, tenant_id, limit):
        assert start == datetime(2026, 12, 1, tzinfo=UTC)
        assert end == now
        return [c.model_dump(mode="json") for c in [*sample, old]
                if tenant_id is None or c.tenant_id == tenant_id][:limit]

    async def latest(self, tenants):
        return {"demo": sample[0].ended_at, "client": old.ended_at}

    monkeypatch.setattr(ReportOutbox, "recent_reports", recent)
    monkeypatch.setattr(ReportOutbox, "reports_in_period", period)
    monkeypatch.setattr(ReportOutbox, "latest_phone_reports", latest)
    settings = _settings(tmp_path).model_copy(update={"call_state_database_url": None})
    with _client(settings) as client:
        from pydantic import SecretStr

        app.state.settings.call_state_database_url = SecretStr("unused-local-stub")
        today = client.get("/admin/today", headers=AUTH_COOKIE)
        money = client.get("/admin/money?tenant_id=client", headers=AUTH_COOKIE)
    assert today.status_code == money.status_code == 200
    assert "52 call reports since midnight UTC" in today.text
    assert '$2.53' in today.text  # 51 x 42 s and 120 s, voice only at $0.067/min
    assert "Recording is switched off now" in today.text
    assert 'data-label="Saved call reports"><strong>1</strong>' in money.text
    assert 'data-label="Reported phone minutes"><strong>2.0</strong>' in money.text
    assert 'data-label="Reports with SMS accepted"><strong>Unavailable</strong>' in money.text
    assert 'data-label="Reports with email accepted"><strong>Unavailable</strong>' in money.text


def test_today_suppresses_period_totals_over_safe_limit(tmp_path, monkeypatch):
    from app.api.routes import admin

    now = datetime.now(UTC)
    template = _call_report().model_copy(update={"ended_at": now})
    settings = _settings(tmp_path)
    _write_calls(settings.call_log_path, template, template.model_copy(update={"call_id": "other"}))
    monkeypatch.setattr(admin, "_PERIOD_LIMIT", 1)
    with _client(settings) as client:
        page = client.get("/admin/today", headers=AUTH_COOKIE)
    assert page.status_code == 200
    assert "the period exceeds the safe reporting limit" in page.text
    assert "Period estimates unavailable" in page.text
    assert 'data-label="Call reports"' not in page.text


def test_queue_does_not_call_missing_duration_short_or_missing_reports_no_calls(tmp_path):
    now = datetime.now(UTC)
    old = _call_report().model_copy(update={
        "ended_at": now - timedelta(hours=49), "billed_seconds": None,
    })
    settings = _settings(tmp_path)
    _write_calls(settings.call_log_path, old)
    with _client(settings) as client:
        page = client.get("/admin/queue", headers=AUTH_COOKIE)
    assert page.status_code == 200
    assert "Last saved report over 48 hours ago" in page.text
    assert "carrier traffic is not verified" in page.text
    assert "duration unknown" in page.text
    assert "Call under 30 seconds" not in page.text


def test_queue_names_assigned_line_without_reports_and_database_fallback(tmp_path, monkeypatch):
    from pydantic import SecretStr

    from app.reporting.outbox import ReportOutbox

    async def down(*args, **kwargs):
        raise RuntimeError("offline stub")

    monkeypatch.setattr(ReportOutbox, "recent_reports", down)
    monkeypatch.setattr(ReportOutbox, "latest_phone_reports", down)
    monkeypatch.setattr(ReportOutbox, "reports_in_period", down)
    settings = _settings(tmp_path)
    settings.call_log_path.write_text("")
    with _client(settings) as client:
        app.state.settings.call_state_database_url = SecretStr("local-test-only")
        page = client.get("/admin/queue", headers=AUTH_COOKIE)
        settings.call_log_path.unlink()
        missing = client.get("/admin/queue", headers=AUTH_COOKIE)
    assert page.status_code == missing.status_code == 200
    assert "Assigned line with no reports in this view" in page.text
    assert "Last saved report over 48 hours ago" not in page.text
    assert "Database report read failed; using local report file" in page.text
    assert "Database report read failed; no local report file available" in missing.text


def test_queue_suppresses_trial_sample_and_calls_show_unknown_nonfinite_length(tmp_path):
    now = datetime.now(UTC)
    usage = _call_report().model_copy(update={"ended_at": now - timedelta(minutes=1)})
    invalid = usage.model_copy(update={"call_id": "unknown-time", "billed_seconds": None})
    settings = _settings(tmp_path)
    _write_calls(settings.call_log_path, usage, invalid)
    with settings.call_log_path.open("a") as handle:
        handle.write(invalid.model_copy(update={"call_id": "invalid-time"}).model_dump_json()
                     .replace('"billed_seconds":null', '"billed_seconds":NaN') + "\n")
    with _client(settings) as client:
        app.state.tenants = InMemoryTenantRegistry([Tenant(
            id="demo", business={"name": "Test shop"}, phone_numbers=("+13175587752",),
            trial={"started_at": now - timedelta(days=1), "ends_at": now + timedelta(days=1),
                   "max_minutes": 0.5, "max_call_seconds": 30},
        )])
        queue = client.get("/admin/queue", headers=AUTH_COOKIE)
        calls = client.get("/admin/calls", headers=AUTH_COOKIE)
        money = client.get("/admin/money", headers=AUTH_COOKIE)
    assert queue.status_code == calls.status_code == money.status_code == 200
    assert "Trial usage unavailable" in queue.text
    assert "No durable report store" in queue.text
    assert "The total cap is not enforced when usage is unknown" in queue.text
    assert "Call under 30 seconds" not in queue.text
    assert calls.text.count('data-label="Length">Unknown') == 2
    assert 'data-label="Voice estimate"><strong>Unavailable</strong>' in money.text



def test_queue_uses_per_shop_phone_freshness_and_skips_expired_trial(tmp_path, monkeypatch):
    from pydantic import SecretStr

    from app.reporting.outbox import ReportOutbox

    now = datetime.now(UTC)
    phone = _call_report("demo").model_copy(update={"ended_at": now - timedelta(hours=49)})
    sample = _call_report("client").model_copy(update={"ended_at": now - timedelta(minutes=5)})

    async def recent(self, limit):
        return [sample.model_dump(mode="json")]

    async def latest(self, tenants):
        assert "demo" in tenants
        return {"demo": phone.ended_at}

    async def no_trial(self, *a, **kw):
        raise AssertionError("attempted expired trial lookup")

    monkeypatch.setattr(ReportOutbox, "recent_reports", recent)
    monkeypatch.setattr(ReportOutbox, "latest_phone_reports", latest)
    monkeypatch.setattr(ReportOutbox, "reports_in_period", no_trial)
    with _client(_settings(tmp_path)) as client:
        app.state.settings.call_state_database_url = SecretStr("offline-stub")
        app.state.tenants = InMemoryTenantRegistry([Tenant(
            id="demo", business={"name": "Test shop"}, phone_numbers=("+13175587752",),
            trial={"started_at": now - timedelta(days=5), "ends_at": now - timedelta(days=1),
                   "max_minutes": 2, "max_call_seconds": 30},
        )])
        queue = client.get("/admin/queue", headers=AUTH_COOKIE)
    assert queue.status_code == 200
    assert "Last saved report over 48 hours ago" in queue.text
    assert "Assigned line with no reports in this view" not in queue.text
    assert "Trial usage unavailable" not in queue.text


def test_queue_explains_unexpected_trial_read_error_without_failing_page(tmp_path, monkeypatch):
    from app.api.routes import admin

    async def broken(*args, **kwargs):
        raise RuntimeError("internal-only diagnostic")

    monkeypatch.setattr(admin, "tenant_trial_usage_seconds", broken)
    now = datetime.now(UTC)
    with _client(_settings(tmp_path)) as client:
        app.state.tenants = InMemoryTenantRegistry([Tenant(
            id="demo", business={"name": "Test shop"},
            trial={"started_at": now - timedelta(days=1), "ends_at": now + timedelta(days=1),
                   "max_minutes": 2, "max_call_seconds": 30},
        )])
        result = client.get("/admin/queue", headers=AUTH_COOKIE)
    assert result.status_code == 200
    assert "The trial report read did not complete" in result.text
    assert "The total cap is not enforced" in result.text
    assert "internal-only diagnostic" not in result.text


def test_today_has_pilot_gate_and_excess_trials_collapse_to_one_notice(tmp_path):
    now = datetime.now(UTC)
    trial = {"started_at": now - timedelta(days=1), "ends_at": now + timedelta(days=1),
             "max_minutes": 2, "max_call_seconds": 30}
    with _client(_settings(tmp_path)) as client:
        app.state.tenants = InMemoryTenantRegistry([
            Tenant(id=f"shop-{i}", business={"name": f"Test {i}"}, trial=trial)
            for i in range(5)
        ])
        today = client.get("/admin/today", headers=AUTH_COOKIE)
        queue = client.get("/admin/queue", headers=AUTH_COOKIE)
    assert "Do not start a capped pilot yet" in today.text
    assert "not enforced across phone and browser" in today.text
    assert today.text.count("Too many active trials") == 1
    assert queue.text.count("Too many active trials") == 1


def test_recent_keeps_valid_rows_but_period_totals_reject_mixed_reports(tmp_path, monkeypatch):
    from pydantic import SecretStr

    from app.reporting.outbox import ReportOutbox

    good = _call_report().model_copy(update={"ended_at": datetime.now(UTC)})
    legacy = {"tenant_id": "demo", "call_id": "legacy", "ended_at": None}

    async def mixed(*args, **kwargs):
        return [good.model_dump(mode="json"), legacy]

    async def latest(*args, **kwargs):
        return {}

    monkeypatch.setattr(ReportOutbox, "recent_reports", mixed)
    monkeypatch.setattr(ReportOutbox, "reports_in_period", mixed)
    monkeypatch.setattr(ReportOutbox, "latest_phone_reports", latest)
    with _client(_settings(tmp_path)) as client:
        app.state.settings.call_state_database_url = SecretStr("offline-stub")
        calls = client.get("/admin/calls", headers=AUTH_COOKIE)
        queue = client.get("/admin/queue", headers=AUTH_COOKIE)
        today = client.get("/admin/today", headers=AUTH_COOKIE)
        money = client.get("/admin/money?tenant_id=demo", headers=AUTH_COOKIE)
    assert calls.status_code == queue.status_code == today.status_code == money.status_code == 200
    assert "Jordan" in calls.text
    for response in (calls, queue, today):
        assert "skipped 1 unreadable recent report" in response.text
    assert "at least one relevant database report could not be read" in today.text
    assert "at least one relevant database report could not be read" in money.text
    assert 'data-label="Saved call reports"' not in money.text


def test_queue_and_today_name_an_emergency_whose_alert_never_left(tmp_path: Path) -> None:
    """A gas call the owner was never texted about must not look handled."""
    settings = _settings(tmp_path)
    call = _call_report(
        intake=CallIntake(
            caller_name="Jordan",
            urgency="emergency",
            safety_hazard="gas_smell",
            emergency_alert_status="held_configuration",
        )
    )
    call = call.model_copy(update={"ended_at": datetime.now(UTC)})
    _write_calls(settings.call_log_path, call)
    with _client(settings) as client:
        queue = client.get("/admin/queue", headers=AUTH_COOKIE)
        today = client.get("/admin/today", headers=AUTH_COOKIE)
        calls = client.get("/admin/calls", headers=AUTH_COOKIE)
    assert queue.status_code == 200
    assert "Emergency call, owner alert not confirmed sent" in queue.text
    assert "no recipient or sending credential is configured" in queue.text
    assert 'id="emergency_alert"' in queue.text
    assert "Emergency call, owner alert not confirmed sent" in today.text
    assert "held, not configured" in calls.text


def test_an_accepted_alert_is_not_flagged_but_still_not_called_delivered(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    call = _call_report(
        intake=CallIntake(
            caller_name="Jordan", urgency="emergency", emergency_alert_status="accepted"
        )
    )
    call = call.model_copy(update={"ended_at": datetime.now(UTC)})
    _write_calls(settings.call_log_path, call)
    with _client(settings) as client:
        queue = client.get("/admin/queue", headers=AUTH_COOKIE)
        calls = client.get("/admin/calls", headers=AUTH_COOKIE)
    assert "owner alert not confirmed sent" not in queue.text
    assert "accepted, delivery unconfirmed" in calls.text
    assert "not delivered" not in calls.text


def test_today_says_plainly_when_the_deploy_marker_is_not_set(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert page.status_code == 200
    assert "DEPLOY_BUMP=?" not in page.text
    assert "Deploy marker not set on this build" in page.text


def test_today_shows_the_deploy_marker_when_it_is_set(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DEPLOY_BUMP", "abc123")
    with _client(_settings(tmp_path)) as client:
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert "DEPLOY_BUMP=abc123" in page.text
    assert "not set on this build" not in page.text


def test_today_says_when_callers_are_being_told_it_is_a_demo(tmp_path: Path) -> None:
    """Demo mode changes what a caller hears, so it is on the first screen."""
    settings = _settings(tmp_path).model_copy(update={"prompt_mode": "demo"})
    with _client(settings) as client:
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert "Demo mode." in page.text
    assert "asked to role-play a customer" in page.text
    assert "PROMPT_MODE=product" in page.text


def test_today_says_nothing_about_demo_mode_for_a_real_line(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(update={"prompt_mode": "product"})
    with _client(settings) as client:
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert "Demo mode." not in page.text
    assert "role-play" not in page.text


def test_today_names_the_commit_the_image_was_built_from(tmp_path: Path) -> None:
    """So nobody has to open the cloud console to find out what is deployed."""
    settings = _settings(tmp_path).model_copy(update={"build_commit": "9015f60"})
    with _client(settings) as client:
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert "Built from commit <code>9015f60</code>" in page.text


def test_today_says_when_no_build_commit_was_baked_in(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(update={"build_commit": ""})
    with _client(settings) as client:
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert "no build commit was baked in" in page.text
    assert "Built from commit" not in page.text


def test_today_names_a_shop_whose_greeting_was_held_back(tmp_path: Path) -> None:
    """An operator should not have to read logs to learn their greeting did not take."""
    with _client(_settings(tmp_path)) as client:
        app.state.tenants = InMemoryTenantRegistry(
            [
                Tenant(
                    id="held",
                    business={"name": "Held Back Heating"},
                    phone_numbers=("+13175580001",),
                    greeting="Thanks for calling! How can I help?",
                )
            ]
        )
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert page.status_code == 200
    assert "Greeting held back for Held Back Heating." in page.text
    assert "does not say the caller is speaking with a virtual assistant" in page.text


def test_today_says_nothing_about_held_greetings_when_there_are_none(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        app.state.tenants = InMemoryTenantRegistry(
            [
                Tenant(
                    id="fine",
                    business={"name": "Fine Heating"},
                    phone_numbers=("+13175580002",),
                    greeting=(
                        "Thanks for calling Fine Heating, this is the virtual "
                        "assistant. What's going on?"
                    ),
                )
            ]
        )
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert page.status_code == 200
    assert "Greeting held back" not in page.text


def test_today_does_not_warn_about_a_greeting_a_recorded_clip_replaces(tmp_path: Path) -> None:
    """A shop with its own clip never uses the greeting text, so there is nothing held back."""
    with _client(_settings(tmp_path)) as client:
        app.state.tenants = InMemoryTenantRegistry(
            [
                Tenant(
                    id="clipped",
                    business={"name": "Clipped Heating"},
                    phone_numbers=("+13175580003",),
                    greeting="Thanks for calling! How can I help?",
                    greeting_fixture_file="assets/examples/greeting-acme-en.pcm",
                )
            ]
        )
        page = client.get("/admin/today", headers={"Authorization": f"Bearer {TOKEN}"})

    assert page.status_code == 200
    assert "Greeting held back" not in page.text
