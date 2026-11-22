"""Google work calendar: window resolution, event shape, dispatch, config."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

import app.agent.agent  # noqa: F401  (first: resolves the app.agent <-> app.scheduling import cycle)
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.scheduling.calendar import LocalWorkCalendar, NoWorkCalendar, calendar_for
from app.scheduling.google_calendar import (
    GoogleWorkCalendar,
    build_event_body,
    google_work_calendar,
    resolve_preferred_window,
)
from app.tenants.models import Tenant
from tests.test_scheduling import make_request

TZ = "America/New_York"
# 2026-11-18 15:00 UTC = 10:00 EST on a Wednesday.
NOW = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)


def make_service_account_info() -> dict:
    """A valid service-account info dict with a throwaway RSA key."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return {
        "type": "service_account",
        "project_id": "test-project",
        "private_key_id": "key-id",
        "private_key": pem,
        "client_email": "receptionist@test-project.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


def make_credentials() -> object:
    """A real Credentials object with a preset token, so tests never refresh."""
    from google.oauth2 import service_account

    credentials = service_account.Credentials.from_service_account_info(
        make_service_account_info(),
        scopes=["https://www.googleapis.com/auth/calendar.events"],
    )
    credentials.token = "test-access-token"
    credentials.expiry = datetime(2999, 1, 1, tzinfo=UTC)
    return credentials


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


class FakeSession:
    """Captures POSTs the way google.auth's AuthorizedSession would make them."""

    def __init__(self, payload: dict | None = None, status_code: int = 200) -> None:
        self.payload = payload if payload is not None else {"id": "evt-123"}
        self.status_code = status_code
        self.posts: list[dict] = []

    def post(self, url: str, json: dict, timeout: float) -> FakeResponse:
        self.posts.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse(self.payload, self.status_code)


def make_google_calendar(session: FakeSession | None = None) -> GoogleWorkCalendar:
    return GoogleWorkCalendar(
        "shop-calendar@group.calendar.google.com",
        make_credentials(),
        TZ,
        session=session or FakeSession(),
    )


# --- preferred-window resolution -------------------------------------------


def test_resolve_tomorrow_morning_is_timed_block() -> None:
    resolved = resolve_preferred_window("tomorrow morning", TZ, now=NOW)
    assert resolved.unscheduled is False
    assert resolved.day.isoformat() == "2026-11-19"
    assert resolved.start_time.isoformat() == "08:00:00"
    assert resolved.end_time.isoformat() == "12:00:00"


def test_resolve_weekday_is_nearest_future_occurrence() -> None:
    resolved = resolve_preferred_window("Friday afternoon", TZ, now=NOW)
    assert resolved.day.isoformat() == "2026-11-20"  # the Friday two days out
    assert resolved.start_time.isoformat() == "12:00:00"
    assert resolved.end_time.isoformat() == "17:00:00"


def test_resolve_same_weekday_means_today() -> None:
    resolved = resolve_preferred_window("wednesday morning", TZ, now=NOW)
    assert resolved.day.isoformat() == "2026-11-18"


def test_resolve_today_without_day_part_is_all_day() -> None:
    resolved = resolve_preferred_window("today", TZ, now=NOW)
    assert resolved.day.isoformat() == "2026-11-18"
    assert resolved.start_time is None
    assert resolved.unscheduled is False


def test_resolve_tonight_is_today_evening() -> None:
    resolved = resolve_preferred_window("tonight", TZ, now=NOW)
    assert resolved.day.isoformat() == "2026-11-18"
    assert resolved.start_time.isoformat() == "17:00:00"


def test_resolve_unparseable_lands_unscheduled_today() -> None:
    resolved = resolve_preferred_window("whenever you can fit me in", TZ, now=NOW)
    assert resolved.unscheduled is True
    assert resolved.day.isoformat() == "2026-11-18"
    assert resolved.start_time is None


# --- event body -------------------------------------------------------------


def test_event_body_is_tentative_with_full_intake() -> None:
    request = make_request()
    body = build_event_body(request, TZ, now=NOW)

    assert body["status"] == "tentative"
    assert body["summary"].startswith("PENDING: Jordan")
    assert "AC not cooling" in body["summary"]
    assert "555 123 4567" in body["description"]
    assert "12 Elm Street" in body["description"]
    assert "tomorrow morning" in body["description"]
    assert request.request_id in body["description"]
    assert "not a booked slot" in body["description"]

    private = body["extendedProperties"]["private"]
    assert private["type"] == "pending_appointment"
    assert private["appointmentStatus"] == "pending_confirmation"
    assert private["requestId"] == request.request_id
    assert private["callId"] == "call123"
    assert private["tenantId"] == "acme"

    assert body["start"] == {"dateTime": "2026-11-19T08:00:00", "timeZone": TZ}
    assert body["end"] == {"dateTime": "2026-11-19T12:00:00", "timeZone": TZ}


def test_event_body_all_day_uses_dates() -> None:
    body = build_event_body(make_request(preferred_window="today"), TZ, now=NOW)
    assert body["start"] == {"date": "2026-11-18"}
    assert body["end"] == {"date": "2026-11-19"}
    assert "timeZone" not in body["start"]


def test_event_body_marks_unscheduled_time() -> None:
    body = build_event_body(make_request(preferred_window="sometime soon"), TZ, now=NOW)
    assert body["summary"].startswith("PENDING (UNSCHEDULED TIME): ")
    assert body["start"] == {"date": "2026-11-18"}


# --- submission -------------------------------------------------------------


async def test_submit_creates_event_and_returns_id() -> None:
    session = FakeSession(payload={"id": "evt-abc", "status": "confirmed"})
    calendar = make_google_calendar(session)

    reference = await calendar.submit_request(make_request())

    assert reference == "evt-abc"
    assert len(session.posts) == 1
    post = session.posts[0]
    assert post["url"] == (
        "https://www.googleapis.com/calendar/v3/calendars/"
        "shop-calendar%40group.calendar.google.com/events"
    )
    assert post["json"]["status"] == "tentative"
    assert post["timeout"] > 0


async def test_submit_raises_on_google_error() -> None:
    calendar = make_google_calendar(FakeSession(payload={}, status_code=500))
    with pytest.raises(RuntimeError):
        await calendar.submit_request(make_request())


async def test_submit_raises_without_event_id() -> None:
    calendar = make_google_calendar(FakeSession(payload={"status": "confirmed"}))
    with pytest.raises(ValueError, match="event id"):
        await calendar.submit_request(make_request())


# --- construction and config wiring ----------------------------------------


def test_google_work_calendar_requires_exactly_one_credential(tmp_path: Path) -> None:
    key_file = tmp_path / "sa.json"
    key_file.write_text("{}")
    with pytest.raises(ValueError, match="exactly one"):
        google_work_calendar(calendar_id="cal", timezone=TZ)
    with pytest.raises(ValueError, match="exactly one"):
        google_work_calendar(
            calendar_id="cal",
            timezone=TZ,
            service_account_json="{}",
            service_account_file=key_file,
        )


def test_google_work_calendar_rejects_bad_json(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not valid JSON"):
        google_work_calendar(calendar_id="cal", timezone=TZ, service_account_json="{nope")
    with pytest.raises(ValueError, match="not readable"):
        google_work_calendar(
            calendar_id="cal",
            timezone=TZ,
            service_account_file=tmp_path / "missing.json",
        )
    with pytest.raises(ValueError, match="incomplete"):
        google_work_calendar(calendar_id="cal", timezone=TZ, service_account_json="{}")


def test_tenant_google_calendar_config_validation(tmp_path: Path) -> None:
    key_file = tmp_path / "sa.json"
    key_file.write_text("{}")
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme HVAC"),
        calendar={
            "type": "google",
            "calendar_id": "cal@group.calendar.google.com",
            "service_account_file": str(key_file),
        },
    )
    assert tenant.calendar is not None
    assert tenant.calendar.type == "google"
    with pytest.raises(ValidationError):
        Tenant(
            id="acme",
            business=BusinessProfile(name="Acme HVAC"),
            calendar={"type": "google", "calendar_id": "cal"},
        )
    with pytest.raises(ValidationError):
        Tenant(
            id="acme",
            business=BusinessProfile(name="Acme HVAC"),
            calendar={
                "type": "google",
                "calendar_id": "cal",
                "service_account_json": "{}",  # both sources at once
                "service_account_file": str(key_file),
            },
        )


def test_calendar_for_builds_tenant_google_calendar(tmp_path: Path) -> None:
    key_file = tmp_path / "sa.json"
    key_file.write_text(json.dumps(make_service_account_info()))
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme HVAC", timezone="America/Chicago"),
        calendar={
            "type": "google",
            "calendar_id": "cal@group.calendar.google.com",
            "service_account_file": str(key_file),
        },
    )
    calendar = calendar_for(tenant, Settings())
    assert isinstance(calendar, GoogleWorkCalendar)
    assert calendar._calendar_id == "cal%40group.calendar.google.com"
    assert calendar._timezone == "America/Chicago"


def test_calendar_for_broken_google_env_falls_back_to_local(tmp_path: Path) -> None:
    settings = Settings(
        google_calendar_id="cal@group.calendar.google.com",
        google_service_account_json="not-json",
        work_calendar_path=tmp_path / "local.jsonl",
    )
    # Calls keep answering: a broken credential degrades to the JSONL queue
    # (flagged by preflight, logged) instead of failing the call.
    assert isinstance(calendar_for(None, settings), LocalWorkCalendar)


def test_calendar_for_broken_google_env_alone_falls_back_to_none() -> None:
    settings = Settings(google_calendar_id="cal@group.calendar.google.com")
    assert isinstance(calendar_for(None, settings), NoWorkCalendar)


# --- preflight env contract -------------------------------------------------


def test_preflight_accepts_valid_google_calendar_env(tmp_path: Path) -> None:
    from app.preflight import check_environment

    key_file = tmp_path / "sa.json"
    key_file.write_text(json.dumps(make_service_account_info()))
    report = check_environment(
        Settings(
            realtime_voice_api_key="test",
            openai_webhook_secret="whsec_test",
            google_calendar_id="cal@group.calendar.google.com",
            google_service_account_file=key_file,
        )
    )
    assert report.ok
    assert any("Google Calendar work calendar enabled" in note for note in report.notes)


def test_preflight_flags_half_configured_google_calendar() -> None:
    from app.preflight import check_environment

    base = {"realtime_voice_api_key": "test", "openai_webhook_secret": "whsec_test"}
    missing = check_environment(
        Settings(**base, google_calendar_id="cal@group.calendar.google.com")
    )
    assert not missing.ok
    assert any("exactly one" in problem for problem in missing.problems)

    bad_json = check_environment(
        Settings(
            **base,
            google_calendar_id="cal@group.calendar.google.com",
            google_service_account_json="{nope",
        )
    )
    assert not bad_json.ok
    assert any("not valid JSON" in problem for problem in bad_json.problems)


async def test_opt_in_demo_event_is_marked_pending_and_does_not_block_time():
    session = FakeSession()
    calendar = GoogleWorkCalendar(
        "test-calendar", make_credentials(), TZ, session=session, test_mode=True
    )
    await calendar.submit_request(make_request())
    body = session.posts[0]["json"]
    assert body["summary"].startswith("[TEST] PENDING")
    assert body["status"] == "tentative"
    assert body["transparency"] == "transparent"
    assert body["extendedProperties"]["private"]["testEvent"] == "true"
    assert "No real service is scheduled" in body["description"]
    assert "request, not a booked slot" in body["description"]


async def test_demo_mode_cannot_create_confirmed_reservation_even_if_flag_enabled():
    from app.core.booking import BookingRules

    session = FakeSession()
    calendar = GoogleWorkCalendar(
        "test-calendar",
        make_credentials(),
        TZ,
        session=session,
        test_mode=True,
        booking_rules=BookingRules(enabled=True),
    )
    assert not calendar.booking_enabled
    with pytest.raises(ValueError, match="disabled"):
        await calendar.book_slot(make_request(), None)
    assert not session.posts


def test_platform_demo_mode_is_explicitly_wired(monkeypatch):
    import app.scheduling.google_calendar as google

    captured = {}

    def construct(**kwargs):
        captured.update(kwargs)
        return "mock-calendar"

    monkeypatch.setattr(google, "google_work_calendar", construct)
    settings = Settings(
        google_calendar_id="test-calendar",
        google_service_account_json="mock-credential",
        calendar_test_mode=True,
    )
    tenant = Tenant(id="demo", business=BusinessProfile(name="Demo"))
    assert calendar_for(tenant, settings) == "mock-calendar"
    assert captured["test_mode"] is True
