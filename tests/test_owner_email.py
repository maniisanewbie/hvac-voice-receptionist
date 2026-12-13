"""Owner alerts can also go by email, with the same facts and a logged result."""

from __future__ import annotations

import json
import smtplib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import ClassVar

import pytest
from pydantic import ValidationError

from app.agent.intake import CallIntake
from app.core.owner_email import OwnerEmailRoute
from app.reporting import email as email_module
from app.reporting.email import (
    ACCEPTED,
    DISABLED,
    DRY_RUN,
    FAILED,
    PARTIAL,
    alert_email,
    send_owner_email,
)
from app.reporting.report import CallReport, reporter_for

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
        # The platform sinks are off in these tests; only the shop's own
        # channels should fire.
        "report_email_to": None,
        "report_webhook_url": None,
        "call_report_path": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def tenant(address="owner@riverside.example", enabled=True, alerts=True, also=(), sms=False):
    return SimpleNamespace(
        id="shop-a",
        enabled=True,
        reporting=None,
        calendar=None,
        owner_email=OwnerEmailRoute(
            enabled=enabled, address=address, alerts=alerts, also_send_to=list(also)
        ),
        owner_sms=SimpleNamespace(
            enabled=sms, owner_number="+13175550000", number="+13175550001",
            text_number=None, sms_number="+13175550001",
            messaging_profile_id="profile-a" if sms else None,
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
    assert rows[-1]["results"] == [{"to": "owner@riverside.example", "status": DRY_RUN}]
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

        def starttls(self, **kwargs):
            self.tls = True
            self.tls_kwargs = kwargs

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
    assert "connection refused" in rows[-1]["results"][0]["error"]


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
    tenant_obj = tenant(sms=True)
    reporter = reporter_for(tenant_obj, config)
    call = report()
    await reporter.report(call)
    assert call.delivery_status["sms"]
    assert call.delivery_status["email"] == DRY_RUN
    rows = [json.loads(line) for line in open(config.owner_email_sink_path)]
    assert rows[-1]["key"] == "summary:call-1"


async def test_email_reaches_the_owner_with_texting_switched_off(tmp_path) -> None:
    """A shop still waiting on carrier approval must still hear about a call."""
    config = settings(tmp_path, owner_sms_dry_run=True, recording_enabled=False,
                      public_base_url=None)
    shop = tenant()  # texting not yet approved for this shop
    reporter = reporter_for(shop, config)
    call = report()

    await reporter.report(call)

    assert "sms" not in call.delivery_status
    assert call.delivery_status["email"] == DRY_RUN
    rows = [json.loads(line) for line in open(config.owner_email_sink_path)]
    assert rows[-1]["key"] == "summary:call-1"


async def test_one_call_sends_one_email_even_with_both_channels_on(tmp_path) -> None:
    config = settings(tmp_path, owner_sms_dry_run=True, recording_enabled=False,
                      public_base_url=None)
    reporter = reporter_for(tenant(sms=True), config)
    call = report()

    await reporter.report(call)

    rows = [json.loads(line) for line in open(config.owner_email_sink_path)]
    assert len([row for row in rows if row["key"] == "summary:call-1"]) == 1


async def test_a_second_address_keeps_the_alert_alive_when_one_bounces(
    tmp_path, monkeypatch
) -> None:
    """One dead mailbox must not silence the alert for the other address."""
    delivered: list[str] = []

    class PickySmtp:
        def __init__(self, *_a, **_k):
            self.message = None

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def starttls(self, **_kwargs):
            return None

        def send_message(self, message):
            if message["To"] == "dead@riverside.example":
                raise smtplib.SMTPRecipientsRefused({"dead@riverside.example": (550, b"no")})
            delivered.append(message["To"])

    monkeypatch.setattr(email_module.smtplib, "SMTP", PickySmtp)
    config = settings(tmp_path, owner_email_dry_run=False, smtp_host="smtp.example.test")
    shop = tenant(also=("dead@riverside.example",))
    status = await send_owner_email(config, shop, "summary:call-1", "S", "B")
    assert status == PARTIAL
    assert delivered == ["owner@riverside.example"]
    rows = [json.loads(line) for line in open(config.owner_email_sink_path)]
    results = {row["to"]: row["status"] for row in rows[-1]["results"]}
    assert results == {
        "owner@riverside.example": ACCEPTED,
        "dead@riverside.example": FAILED,
    }


def test_the_route_lists_each_address_once_primary_first() -> None:
    route = OwnerEmailRoute(
        enabled=True,
        address="primary@shop.example",
        also_send_to=["second@school.example", "primary@shop.example"],
    )
    assert route.recipients() == ["primary@shop.example", "second@school.example"]


def test_a_bad_second_address_is_refused() -> None:
    with pytest.raises(ValidationError):
        OwnerEmailRoute(
            enabled=True, address="primary@shop.example", also_send_to=["not-an-address"]
        )


# ------------------------------------------------- one SMTP setup, one transport


def test_the_smtp_settings_are_declared_once():
    """A second declaration of the same field silently won and split port from type."""
    from app.core.config import Settings

    names = [name for name in Settings.model_fields if name.startswith("smtp_")]
    assert sorted(names) == [
        "smtp_from",
        "smtp_host",
        "smtp_password",
        "smtp_port",
        "smtp_starttls",
        "smtp_username",
    ]
    defaults = Settings(_env_file=None)
    assert defaults.smtp_port == 587
    assert defaults.smtp_starttls is True


async def test_starttls_on_587_opens_a_plain_connection_then_upgrades(tmp_path, monkeypatch):
    from email.message import EmailMessage

    from app.reporting.email import _deliver

    calls: list[tuple[str, object]] = []

    class FakeSmtp:
        def __init__(self, host, port, timeout=None):
            calls.append(("SMTP", port))

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def starttls(self, **kwargs):
            calls.append(("starttls", bool(kwargs.get("context"))))

        def login(self, user, password):
            calls.append(("login", password))

        def send_message(self, message):
            calls.append(("send", message["To"]))

    class NoSsl:
        def __init__(self, *_a, **_k):
            raise AssertionError("465 is the only port that opens TLS directly")

    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSmtp)
    monkeypatch.setattr(email_module.smtplib, "SMTP_SSL", NoSsl)
    config = settings(tmp_path, smtp_host="smtp.example.test", smtp_username="u",
                      smtp_password="secret", smtp_port=587)
    message = EmailMessage()
    message["To"] = "owner@riverside.example"
    _deliver(config, message)
    assert calls[0] == ("SMTP", 587)
    assert ("starttls", True) in calls
    login = next(c for c in calls if c[0] == "login")
    assert login[1] == "secret" and isinstance(login[1], str)


async def test_port_465_opens_tls_directly_and_never_starttls(tmp_path, monkeypatch):
    from email.message import EmailMessage

    from app.reporting.email import _deliver

    calls: list[tuple[str, object]] = []

    class FakeSsl:
        def __init__(self, host, port, timeout=None, context=None):
            calls.append(("SMTP_SSL", port))
            assert context is not None

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def starttls(self, **kwargs):
            raise AssertionError("a 465 connection is already TLS")

        def login(self, user, password):
            calls.append(("login", password))

        def send_message(self, message):
            calls.append(("send", message["To"]))

    class NoPlain:
        def __init__(self, *_a, **_k):
            raise AssertionError("465 must not open a plain connection")

    monkeypatch.setattr(email_module.smtplib, "SMTP", NoPlain)
    monkeypatch.setattr(email_module.smtplib, "SMTP_SSL", FakeSsl)
    config = settings(tmp_path, smtp_host="smtp.example.test", smtp_username="u",
                      smtp_password="secret", smtp_port=465)
    message = EmailMessage()
    message["To"] = "owner@riverside.example"
    _deliver(config, message)
    assert calls[0] == ("SMTP_SSL", 465)
    assert all(c[0] != "starttls" for c in calls)
    login = next(c for c in calls if c[0] == "login")
    assert login[1] == "secret" and isinstance(login[1], str)
