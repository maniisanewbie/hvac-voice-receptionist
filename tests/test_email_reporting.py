"""Email call reporting: message shape, dry-run, SMTP send, config wiring."""

import logging
import ssl
from datetime import UTC, datetime

import pytest

import app.agent.agent  # noqa: F401  (first: resolves the app.agent <-> app.scheduling import cycle)
from app.agent.intake import AppointmentRequest, CallIntake
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.reporting.email import (
    EmailCallReporter,
    build_message,
    email_reporter_from_settings,
    split_recipients,
)
from app.reporting.report import CallReport, JsonlCallReporter, reporter_for
from app.tenants.models import Tenant


def make_report(**intake_overrides) -> CallReport:
    fields = {
        "caller_name": "Dana",
        "callback_phone": "555 123 4567",
        "service_address": "12 Elm Street",
        "system_type": "central AC",
        "issue_summary": "AC not cooling",
        "urgency": "urgent",
        "appointment": AppointmentRequest(preferred_window="tomorrow morning"),
    }
    intake = CallIntake(**(fields | intake_overrides))
    return CallReport(
        call_id="call123",
        channel="phone",
        tenant_id="acme",
        business_name="Acme HVAC",
        caller_number="+13175550100",
        called_number="+13175587752",
        end_reason="caller_done",
        billed_seconds=87.4,
        ended_at=datetime(2026, 11, 19, 12, 30, tzinfo=UTC),
        intake=intake,
        missing_for_booking=[],
        appointment_calendar_ref="evt-abc",
    )


def make_reporter(**overrides) -> EmailCallReporter:
    fields = {
        "to": ["owner@acmehvac.com"],
        "username": "receptionist@example.com",
        "password": "app-password",
        "dry_run": True,
    }
    return EmailCallReporter(**(fields | overrides))


# --- message shape ----------------------------------------------------------


def test_message_carries_full_intake() -> None:
    message = build_message(
        make_report(), to=["owner@acmehvac.com"], sender="receptionist@example.com"
    )
    assert message["To"] == "owner@acmehvac.com"
    assert message["From"] == "receptionist@example.com"
    assert message["Subject"].startswith("URGENT service request: Dana")
    assert "AC not cooling" in message["Subject"]
    body = message.get_content()
    for needle in (
        "Dana",
        "555 123 4567",
        "12 Elm Street",
        "central AC",
        "AC not cooling",
        "tomorrow morning",
        "evt-abc",
        "call123",
        "Acme HVAC",
    ):
        assert needle in body


def test_message_marks_missing_booking_fields() -> None:
    report = make_report(caller_name=None)
    report.missing_for_booking = ["caller_name"]
    body = build_message(report, to=["o@x.com"], sender="s@x.com").get_content()
    assert "Still missing for booking: caller_name" in body
    assert "Caller: not given" in body


def test_routine_request_is_not_marked_urgent() -> None:
    report = make_report(urgency="routine")
    subject = build_message(report, to=["o@x.com"], sender="s@x.com")["Subject"]
    assert subject.startswith("New service request: Dana")


# --- dry-run and sending ----------------------------------------------------


async def test_dry_run_logs_without_smtp(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        await make_reporter().report(make_report())
    assert any(
        "[dry-run]" in r.message and "owner@acmehvac.com" in r.message for r in caplog.records
    )


async def test_live_send_goes_through_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float, context) -> None:
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
            sent.append({"host": host, "port": port})

        def __enter__(self) -> "FakeSMTP":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def login(self, username: str, password: str) -> None:
            sent.append({"login": username})

        def send_message(self, message: object) -> None:
            sent.append({"message": message})

    monkeypatch.setattr("smtplib.SMTP_SSL", FakeSMTP)
    await make_reporter(dry_run=False).report(make_report())

    assert sent[0] == {"host": "smtp.gmail.com", "port": 465}
    assert sent[1] == {"login": "receptionist@example.com"}
    assert sent[2]["message"]["To"] == "owner@acmehvac.com"


def test_live_send_without_password_fails_closed() -> None:
    with pytest.raises(ValueError, match="SMTP password"):
        EmailCallReporter(to=["o@x.com"], username="u@x.com", password=None, dry_run=False)


def test_split_recipients() -> None:
    assert split_recipients("a@x.com, b@y.com ,, ") == ["a@x.com", "b@y.com"]
    assert split_recipients("") == []


# --- settings and tenant wiring ---------------------------------------------


def test_email_reporter_from_settings_defaults_to_dry_run() -> None:
    reporter = email_reporter_from_settings(
        Settings(
            report_email_to="owner@acmehvac.com",
            smtp_username="receptionist@example.com",
            smtp_password="app-password",
        )
    )
    assert reporter is not None and reporter._dry_run is True


def test_email_reporter_live_without_credentials_fails_closed() -> None:
    with pytest.raises(ValueError, match="SMTP_USERNAME and SMTP_PASSWORD"):
        email_reporter_from_settings(
            Settings(report_email_to="owner@acmehvac.com", report_email_dry_run=False)
        )


def test_email_reporter_from_settings_off_when_unconfigured() -> None:
    assert email_reporter_from_settings(Settings()) is None
    assert email_reporter_from_settings(Settings(report_email_to=" , ")) is None


def test_reporter_for_combines_email_and_jsonl(tmp_path) -> None:
    settings = Settings(
        report_email_to="owner@acmehvac.com",
        call_report_path=tmp_path / "reports.jsonl",
    )
    reporter = reporter_for(None, settings)
    assert reporter.__class__.__name__ == "CompositeCallReporter"
    kinds = {type(r).__name__ for r in reporter._reporters}
    assert kinds == {"EmailCallReporter", "JsonlCallReporter"}


def test_reporter_for_tenant_email_block_uses_platform_smtp() -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme HVAC"),
        reporting={"type": "email", "to": ["owner@acmehvac.com"]},
    )
    reporter = reporter_for(
        tenant,
        Settings(smtp_username="receptionist@example.com", smtp_password="pw"),
    )
    assert isinstance(reporter, EmailCallReporter)
    assert reporter._to == ["owner@acmehvac.com"]
    assert reporter._dry_run is True


def test_reporter_for_tenant_email_live_requires_platform_credentials() -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme HVAC"),
        reporting={"type": "email", "to": ["owner@acmehvac.com"]},
    )
    with pytest.raises(ValueError, match="SMTP_USERNAME and SMTP_PASSWORD"):
        reporter_for(tenant, Settings(report_email_dry_run=False))


def test_tenant_jsonl_reporting_still_works(tmp_path) -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme HVAC"),
        reporting={"type": "jsonl", "path": str(tmp_path / "r.jsonl")},
    )
    assert isinstance(reporter_for(tenant, Settings()), JsonlCallReporter)


async def test_partial_smtp_refusal_is_not_reported_as_accepted(monkeypatch):
    import smtplib

    class PartialSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def login(self, *args):
            pass

        def send_message(self, message):
            return {"refused@example.test": (550, b"test rejected")}

    monkeypatch.setattr("smtplib.SMTP_SSL", PartialSMTP)
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        await make_reporter(dry_run=False).report(make_report())


def test_the_report_email_says_what_happened_to_the_owner_alert() -> None:
    held = make_report(urgency="emergency", emergency_alert_status="held_configuration")
    body = build_message(held, to=["o@x.com"], sender="s@x.com").get_content()
    assert "Owner alert: The owner alert was not sent: no recipient" in body

    accepted = make_report(urgency="emergency", emergency_alert_status="accepted")
    body = build_message(accepted, to=["o@x.com"], sender="s@x.com").get_content()
    assert "Owner alert: The carrier accepted the owner alert. That is not proof" in body


def test_a_routine_report_email_carries_no_alert_line() -> None:
    body = build_message(make_report(urgency="routine"), to=["o@x.com"], sender="s@x.com")
    assert "Owner alert" not in body.get_content()
