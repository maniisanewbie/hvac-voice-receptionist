"""The master switch for outbound texting: off unless clearly on, everywhere.

Each send path is checked twice with the same otherwise-sendable settings: off
must stop before any HTTP client is even built, on must reach the carrier. A
guard that always returned "disabled" would fail the second half; a guard that
were missing would fail the first.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.core.alert_routes import EmergencyRouting
from app.core.config import Settings
from app.core.sms_switch import (
    is_blocked_recipient,
    is_carrier_gateway,
    parse_switch,
    sms_sending_allowed,
)
from app.reporting.email import deliverable_recipients
from app.reporting.emergency import notify_emergency
from app.reporting.sms import _send_owner_sms, send_owner_sms
from app.reporting.sms_text import sms_text
from app.sms_chat.send import send_chat_sms
from app.tenants.models import Tenant
from app.unified_sms import customer_texts
from app.unified_sms.models import Contact, StaffRequest
from tests.test_reporting import make_deps

ROOT = Path(__file__).resolve().parent.parent
OWNER = "+15555550101"
SHOP_NUMBER = "+15555550100"
CUSTOMER = "+13179349201"


def tenant() -> Tenant:
    return Tenant(
        id=uuid4().hex,
        business={"name": "Synthetic Shop"},
        owner_sms={
            "enabled": True,
            "number": SHOP_NUMBER,
            "owner_number": OWNER,
            "messaging_profile_id": "synthetic-profile",
        },
    )


def settings(**values) -> Settings:
    """Everything a send needs, except the master switch."""
    base = dict(
        _env_file=None,
        realtime_voice_api_key="synthetic",
        owner_sms_enabled=True,
        owner_sms_dry_run=False,
        owner_sms_api_key="synthetic-owner-key",
        unified_sms_enabled=True,
        unified_sms_dry_run=False,
        unified_sms_api_key="synthetic-unified-key",
        unified_sms_allow_ephemeral=True,
        unified_sms_auto_reply=True,
        emergency_sms_enabled=True,
        emergency_sms_dry_run=False,
        emergency_sms_api_key="synthetic-emergency-key",
        emergency_sms_from=SHOP_NUMBER,
    )
    base.update(values)
    return Settings(**base)


# ---------------------------------------------------------------- the reading


@pytest.mark.parametrize("value", [True, 1, "1", "true", "TRUE", " yes ", "on", "y", "t"])
def test_a_clear_yes_switches_texting_on(value):
    assert parse_switch(value) is True


@pytest.mark.parametrize(
    "value",
    [
        False,
        0,
        "",
        "   ",
        "false",
        "off",
        "no",
        "0",
        None,
        "yes please",
        "ture",
        "enabled",
        "2",
        ["true"],
        {"on": True},
        1.5,
    ],
)
def test_everything_else_leaves_texting_off(value):
    assert parse_switch(value) is False


def test_settings_without_the_attribute_read_as_off():
    assert sms_sending_allowed(SimpleNamespace()) is False
    assert sms_sending_allowed(None) is False


def test_a_misspelt_value_does_not_stop_the_app_starting(caplog):
    with caplog.at_level("WARNING"):
        off = settings(sms_outbound_enabled="yes please")
    assert off.sms_outbound_enabled is False
    assert any("SMS_OUTBOUND_ENABLED" in record.message for record in caplog.records)


def test_the_switch_defaults_to_off(monkeypatch):
    monkeypatch.delenv("SMS_OUTBOUND_ENABLED", raising=False)
    assert Settings(_env_file=None).sms_outbound_enabled is False


def test_the_environment_switches_it_on(monkeypatch):
    monkeypatch.setenv("SMS_OUTBOUND_ENABLED", "true")
    assert Settings(_env_file=None).sms_outbound_enabled is True


def test_a_blank_environment_value_is_still_off(monkeypatch):
    monkeypatch.setenv("SMS_OUTBOUND_ENABLED", "  ")
    assert Settings(_env_file=None).sms_outbound_enabled is False


def test_the_shipped_image_and_example_config_ship_it_off():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "ENV SMS_OUTBOUND_ENABLED=false" in dockerfile
    assert "SMS_OUTBOUND_ENABLED=false" in (ROOT / ".env.example").read_text()


# ------------------------------------------------------------- the send paths


class Recorder:
    """Stands in for the carrier: counts posts, answers 202 like Telnyx does."""

    def __init__(self) -> None:
        self.posts: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def post(self, url, **kwargs):
        self.posts.append({"url": url, **kwargs})
        return httpx.Response(
            202,
            json={"data": {"id": "provider-message-id"}},
            request=httpx.Request("POST", url),
        )


class FakeCustomerStore:
    """The four store calls customer_texts.send_sms makes, nothing more."""

    def __init__(self) -> None:
        self.claimed: list[tuple] = []
        self.finished: list[tuple] = []

    async def is_paused(self, tenant_id: str) -> bool:
        return False

    async def contact(self, tenant_id: str, number: str) -> Contact | None:
        return None

    async def claim_outbound(self, tenant_id, key, number, body, parts) -> str:
        self.claimed.append((key, number, body))
        return "claimed"

    async def finish_outbound(self, tenant_id, key, status, provider_id) -> None:
        self.finished.append((key, status, provider_id))

    async def add_event(self, tenant_id, number, event_id, kind, channel, payload, now) -> None:
        self.finished.append((kind, payload))


def no_http(monkeypatch):
    """Any attempt to build an HTTP client fails the test."""

    def forbidden(*args, **kwargs):
        pytest.fail("no HTTP client may be built while texting is switched off")

    import app.reporting.emergency as emergency
    import app.reporting.sms as owner_sms
    import app.unified_sms.customer_texts as texts

    monkeypatch.setattr(owner_sms, "AsyncClient", forbidden)
    monkeypatch.setattr(emergency, "AsyncClient", forbidden)
    monkeypatch.setattr(texts, "AsyncClient", forbidden)


async def test_owner_summary_is_not_sent_with_the_switch_off(monkeypatch):
    no_http(monkeypatch)
    off = settings(sms_outbound_enabled=False)
    assert await send_owner_sms(off, tenant(), "key", "New call report") == "disabled"
    assert await _send_owner_sms(off, tenant(), "key", "New call report") == "disabled"


async def test_owner_summary_reaches_the_carrier_with_the_switch_on(monkeypatch):
    """Same settings, switch on: the guard is not what stops it, storage is."""
    on = settings(sms_outbound_enabled=True)
    assert await send_owner_sms(on, tenant(), "key", "New call report") == "held_storage"


async def test_emergency_alert_is_not_sent_and_says_so_with_the_switch_off():
    deps = make_deps(settings(sms_outbound_enabled=False))
    deps.emergency_routing = EmergencyRouting(enabled=True, default_to=OWNER)
    assert await notify_emergency(deps) == "disabled"
    assert deps.intake.emergency_alert_status == "disabled"


async def test_emergency_alert_gets_past_the_switch_with_it_on():
    deps = make_deps(settings(sms_outbound_enabled=True))
    deps.emergency_routing = EmergencyRouting(enabled=True, default_to=OWNER)
    assert await notify_emergency(deps) == "held_storage"


async def test_customer_status_text_is_not_sent_with_the_switch_off(monkeypatch):
    no_http(monkeypatch)
    store = FakeCustomerStore()
    off = settings(sms_outbound_enabled=False)
    result = await customer_texts.send_sms(
        off, tenant(), store, CUSTOMER, "Your visit is booked.", message_key="customer:x:1"
    )
    assert result == ("disabled", None)
    assert store.claimed == []


async def test_customer_status_text_reaches_the_carrier_with_the_switch_on(monkeypatch):
    recorder = Recorder()
    import app.unified_sms.customer_texts as texts

    monkeypatch.setattr(texts, "AsyncClient", lambda **kwargs: recorder)
    store = FakeCustomerStore()
    on = settings(sms_outbound_enabled=True)
    result = await customer_texts.send_sms(
        on, tenant(), store, CUSTOMER, "Your visit is booked.", message_key="customer:x:1"
    )
    assert result == ("accepted", "provider-message-id")
    assert len(recorder.posts) == 1
    assert recorder.posts[0]["json"]["to"] == CUSTOMER


async def test_owner_note_says_why_nothing_was_texted(monkeypatch):
    no_http(monkeypatch)
    store = FakeCustomerStore()
    request = StaffRequest(
        request_id=uuid4().hex,
        ref="abc123",
        tenant_id="shop-a",
        phone=CUSTOMER,
        description="No heat",
    )
    reason = await customer_texts.notify(
        settings(sms_outbound_enabled=False),
        tenant(),
        store,
        request,
        None,
        "confirmed",
        now=customer_texts.utc_now(),
        body="Your visit is booked.",
    )
    assert reason == "sms_off"


async def test_chat_reply_is_not_sent_with_the_switch_off():
    recorder = Recorder()
    result = await send_chat_sms(
        settings(sms_outbound_enabled=False),
        tenant(),
        CUSTOMER,
        "We can be there at 2pm.",
        "chat:1",
        client=recorder,
    )
    assert result == ("disabled", "")
    assert recorder.posts == []


async def test_chat_reply_reaches_the_carrier_with_the_switch_on():
    recorder = Recorder()
    result = await send_chat_sms(
        settings(sms_outbound_enabled=True),
        tenant(),
        CUSTOMER,
        "We can be there at 2pm.",
        "chat:1",
        client=recorder,
    )
    assert result == ("accepted", "provider-message-id")
    assert len(recorder.posts) == 1


# ------------------------------------------- the path that texts a customer


async def test_the_whole_customer_text_path_stops_at_the_switch(monkeypatch):
    """The real agent, the real change_status, with every HTTP client booby-trapped."""
    from tests.test_customer_texts import DAYTIME, intake, make_agent, request_for, shop

    no_http(monkeypatch)
    store, agent, _ = make_agent(sms_outbound_enabled=False)
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)

    _updated, outcome, _contact = await agent.change_status(
        tenant, "confirmed", request.ref, DAYTIME
    )

    assert outcome == "sms_off"
    events = await store.timeline(tenant.id, "13179349201")
    outbound = [
        event for event in events if event.payload.get("direction") == "outbound"
    ]
    assert outbound == []


def test_no_module_reaches_the_carrier_without_asking_the_switch():
    """A new direct post to the message endpoint would fail this."""
    carrier = "api.telnyx.com/v2/messages"
    unguarded = sorted(
        str(path.relative_to(ROOT))
        for path in (ROOT / "app").rglob("*.py")
        if carrier in path.read_text() and "sms_sending_allowed" not in path.read_text()
    )
    assert unguarded == []


# ------------------------------------- the email-to-SMS gateway is texting too


GATEWAY = "3175550100@txt.att.net"


def test_a_gateway_recipient_is_refused_at_startup_while_texting_is_off():
    """Config time, so the guard does not rest on the domain list staying complete."""
    with pytest.raises(ValidationError) as caught:
        settings(sms_outbound_enabled=False, report_email_to=GATEWAY)
    assert "email-to-SMS gateway" in str(caught.value)
    assert "SMS_OUTBOUND_ENABLED" in str(caught.value)


@pytest.mark.parametrize(
    "address",
    [
        "3175550100@txt.att.net.",
        "3175550100@sms.txt.att.net",
        "3175550100@ SMS.TXT.ATT.NET ",
        "3175550100@sms.cricketwireless.net",
        "3175550100@myboostmobile.com",
        "3175550100@pcs.rogers.com",
        "3175550100@txt.bell.ca",
        "3175550100@text.rogers.com",
        "3175550100@sms.telus.com",
    ],
)
def test_the_gateway_reading_survives_dots_subdomains_and_unknown_carriers(address):
    from app.core.sms_switch import is_carrier_gateway

    assert is_carrier_gateway(address) is True


def test_the_same_gateway_recipient_is_used_once_texting_is_on():
    from app.reporting.email import email_reporter_from_settings

    on = settings(sms_outbound_enabled=True, report_email_to=GATEWAY)
    reporter = email_reporter_from_settings(on)
    assert reporter is not None
    assert reporter._to == [GATEWAY]


@pytest.mark.parametrize("switch", [False, True])
def test_an_ordinary_address_is_never_touched(switch):
    from app.reporting.email import email_reporter_from_settings

    address = "owner@rivercityheating.example"
    reporter = email_reporter_from_settings(
        settings(sms_outbound_enabled=switch, report_email_to=address)
    )
    assert reporter is not None
    assert reporter._to == [address]


def test_a_tenant_reporting_block_also_drops_a_gateway_address():
    from app.reporting.report import NoCallReporter, reporter_for

    tenant = Tenant(
        id="gateway-shop",
        business={"name": "Synthetic Shop"},
        reporting={"type": "email", "to": [GATEWAY]},
    )
    held = reporter_for(tenant, settings(sms_outbound_enabled=False))
    assert isinstance(held, NoCallReporter)
    allowed = reporter_for(tenant, settings(sms_outbound_enabled=True))
    assert not isinstance(allowed, NoCallReporter)


async def test_the_owner_alert_email_does_not_text_a_gateway_while_off():
    """The third path: an owner alert addressed to a gateway is a text."""
    from app.reporting.email import DISABLED, send_owner_email

    shop = Tenant(
        id="gateway-owner",
        business={"name": "Synthetic Shop"},
        owner_email={"enabled": True, "address": GATEWAY, "alerts": True},
    )
    off = settings(
        sms_outbound_enabled=False,
        owner_email_enabled=True,
        owner_email_dry_run=False,
        smtp_host="smtp.example.com",
    )
    assert await send_owner_email(off, shop, "call-1", "Subject", "Body") == DISABLED

    on = settings(
        sms_outbound_enabled=True,
        owner_email_enabled=True,
        owner_email_dry_run=True,
    )
    assert await send_owner_email(on, shop, "call-1", "Subject", "Body") != DISABLED


@pytest.mark.parametrize(
    "address",
    [
        # The user's own config: a numeric local part at a university, and an
        # ordinary numeric mailbox. Neither is a text, and holding either would
        # silence the owner's alerts while texting is off.
        "2025503595@student.annauniv.edu",
        "12345@acmeheating.example",
        "12345@gmail.com",
    ],
)
def test_a_numeric_local_part_alone_is_not_a_text(address):
    assert is_carrier_gateway(address) is False
    assert deliverable_recipients([address], settings(sms_outbound_enabled=False)) == [address]


def test_a_numeric_local_part_at_a_carrier_domain_is_still_a_text():
    assert is_carrier_gateway("2025503595@txt.att.net") is True


def test_a_re_registered_gateway_domain_is_blocked_in_both_states():
    """mailmymobile.net was re-registered by a stranger; mail there is not a text."""
    address = "3175550100@mailmymobile.net"
    assert is_blocked_recipient(address) is True
    assert deliverable_recipients([address], settings(sms_outbound_enabled=False)) == []
    assert deliverable_recipients([address], settings(sms_outbound_enabled=True)) == []


def test_a_normal_owner_address_still_passes_with_texting_on():
    assert deliverable_recipients(
        ["2025503595@student.annauniv.edu"], settings(sms_outbound_enabled=True)
    ) == ["2025503595@student.annauniv.edu"]


def test_an_accented_shop_name_survives_the_fold():
    """The shop's own name, in front of its owner, must not lose letters."""
    assert sms_text("Müller & Søn Varme", 60) == "Muller and Son Varme"
    assert sms_text("River City Heating & Air", 60) == "River City Heating and Air"
    assert sms_text("Ærø Varme", 60) == "AEro Varme"
