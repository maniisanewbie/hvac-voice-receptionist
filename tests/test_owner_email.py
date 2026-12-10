"""Owner alerts can also go by email, with the same facts and a logged result."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import ClassVar

import pytest

from app.agent.intake import CallIntake
from app.core.owner_email import OwnerEmailRoute
from app.reporting import email as email_module
from app.reporting.email import (
    ACCEPTED,
    DISABLED,
    DRY_RUN,
    FAILED,
    alert_email,
    send_owner_email,
)
from app.reporting.report import CallReport
from app.reporting.sms import SmsCallReporter

LINK = "https://shop.example.test/r/abc12345"


def report() -> CallReport:
    return CallReport(
        call_id="call-1",
        channel="phone",
        tenant_id="shop-a",
        business_name="River City Heating & Air",
        caller_number="+13175550142",
        called_number="+13175550000",
        end_reason="completed",
        billed_seconds=95.0,
        ended_at=datetime(2026, 12, 10, 14, 5, tzinfo=UTC),
        intake=CallIntake(
            caller_name="Dana Whitfield",
            callback_phone="+13179349201",
            service_address="412 Maple Street, Indianapolis",
            issue_summary="Furnace blowing cold air",
            urgency="urgent",
            message_for_staff="Please call before coming.",
        ),
        missing_for_booking=[],
        appointment_calendar_ref=None,
        summary="Caller wants a visit today.",
        caller_is_new=True,
    )


def settings(tmp_path, **overrides):
    base = {
        "owner_email_enabled": True,
        "owner_email_dry_run": True,
        "owner_email_sink_path": str(tmp_path / "outbox.jsonl"),
        "smtp_host": None,
        "smtp_port": 587,
        "smtp_starttls": True,
        "smtp_username": None,
        "smtp_password": None,
        "smtp_from": None,
        "call_state_timeout_seconds": 5,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def tenant(address="owner@riverside.example", enabled=True, alerts=True):
    return SimpleNamespace(
        id="shop-a",
        enabled=True,
        owner_email=OwnerEmailRoute(enabled=enabled, address=address, alerts=alerts),
        owner_sms=SimpleNamespace(
            enabled=False, owner_number="+13175550000", number="+13175550001",
            summaries=True, chat=False,
        ),
    )


def test_the_email_carries_everything_the_text_would() -> None:
    subject, body = alert_email(report(), LINK)
    assert "River City Heating & Air" in subject
    assert "Furnace blowing cold air" in subject
    for fact in (
        "River City Heating & Air",
        "Dana Whitfield",
        "+13179349201",
        "412 Maple Street, Indianapolis",
        "Furnace blowing cold air",
        "urgent",
        "Please call before coming.",
        LINK,
    ):
        assert fact in body, fact


def test_the_email_names_the_recording_link_only_when_there_is_one() -> None:
    _subject, with_link = alert_email(report(), LINK)
    _subject, without = alert_email(report(), None)
    assert LINK in with_link
    assert "Recording" not in without


async def test_a_dry_run_writes_to_the_sink_and_sends_nothing(tmp_path, monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(email_module.smtplib, "SMTP", lambda *a, **k: sent.append(a))
    config = settings(tmp_path)
    status = await send_owner_email(config, tenant(), "summary:call-1", "S", "B")
    assert status == DRY_RUN
    assert sent == []
    rows = [json.loads(line) for line in open(config.owner_email_sink_path)]
    assert rows[-1]["to"] == "owner@riverside.example"
    assert rows[-1]["status"] == DRY_RUN
    assert rows[-1]["tenant"] == "shop-a"


async def test_a_real_send_goes_through_smtp(tmp_path, monkeypatch) -> None:
    class FakeSmtp:
        instances: ClassVar[list] = []

        def __init__(self, host, port, timeout=None):
            self.host, self.port, self.sent = host, port, []
            FakeSmtp.instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def starttls(self):
            self.tls = True

        def login(self, user, password):
            self.credentials = (user, password)

        def send_message(self, message):
            self.sent.append(message)

    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSmtp)
    config = settings(
        tmp_path, owner_email_dry_run=False, smtp_host="smtp.example.test",
        smtp_username="user", smtp_password="secret", smtp_from="alerts@shop.example",
    )
    status = await send_owner_email(config, tenant(), "summary:call-1", "Subject", "Body")
    assert status == ACCEPTED
    smtp = FakeSmtp.instances[-1]
    assert smtp.host == "smtp.example.test" and smtp.port == 587
    assert smtp.credentials == ("user", "secret")
    message = smtp.sent[-1]
    assert message["To"] == "owner@riverside.example"
    assert message["Subject"] == "Subject"
    assert "Body" in message.get_content()


async def test_a_failed_send_is_logged_with_its_reason(tmp_path, monkeypatch) -> None:
    class Broken:
        def __init__(self, *_a, **_k):
            raise OSError("connection refused")

    monkeypatch.setattr(email_module.smtplib, "SMTP", Broken)
    config = settings(tmp_path, owner_email_dry_run=False, smtp_host="smtp.example.test")
    status = await send_owner_email(config, tenant(), "summary:call-1", "S", "B")
    assert status == FAILED
    rows = [json.loads(line) for line in open(config.owner_email_sink_path)]
    assert rows[-1]["status"] == FAILED
    assert "connection refused" in rows[-1]["error"]


@pytest.mark.parametrize(
    "route, config_kwargs",
    [
        (dict(enabled=False), {}),
        (dict(alerts=False), {}),
        (dict(), {"owner_email_enabled": False}),
    ],
)
async def test_nothing_is_sent_when_the_channel_is_off(tmp_path, route, config_kwargs) -> None:
    status = await send_owner_email(
        settings(tmp_path, **config_kwargs), tenant(**route), "summary:call-1", "S", "B"
    )
    assert status == DISABLED


async def test_the_call_records_both_attempts_side_by_side(tmp_path, monkeypatch) -> None:
    """The admin sees the text result and the email result on the same call."""
    config = settings(tmp_path, owner_sms_enabled=False, owner_sms_dry_run=True,
                      recording_enabled=False, public_base_url=None)
    tenant_obj = tenant()
    reporter = SmsCallReporter(tenant_obj, config)
    call = report()
    status = await reporter.report(call)
    assert status  # the text result is unchanged
    assert call.delivery_status["sms"]
    assert call.delivery_status["email"] == DRY_RUN
    rows = [json.loads(line) for line in open(config.owner_email_sink_path)]
    assert rows[-1]["key"] == "summary:call-1"
