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

from app.core.alert_routes import EmergencyRouting
from app.core.config import Settings
from app.core.sms_switch import parse_switch, sms_sending_allowed
from app.reporting.emergency import notify_emergency
from app.reporting.sms import _send_owner_sms, send_owner_sms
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
