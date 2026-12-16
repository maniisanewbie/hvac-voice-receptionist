"""Customer status texts: one segment, gated, logged, never a false promise."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.core.config import Settings
from app.tenants.models import Tenant
from app.unified_sms import customer_texts
from app.unified_sms.agent import UnifiedSmsAgent
from app.unified_sms.store import InMemoryContactMemoryStore

BUSINESS_NUMBER = "+13175587752"
CUSTOMER_NUMBER = "+13179349201"
OWNER_NUMBER = "+15550001111"
TOMORROW_NINE = (datetime.now(UTC) + timedelta(days=1)).replace(
    hour=14, minute=0, second=0, microsecond=0
)


def shop(**values):
    data = {
        "id": "shop-a",
        "business": {"name": "Northside Heating", "timezone": "America/New_York"},
        "owner_sms": {
            "enabled": True,
            "number": BUSINESS_NUMBER,
            "owner_number": OWNER_NUMBER,
            "messaging_profile_id": "profile-a",
        },
    }
    data.update(values)
    return Tenant(**data)


def config(**values):
    result = dict(
        _env_file=None,
        unified_sms_enabled=True,
        sms_outbound_enabled=True,
        unified_sms_allow_mock=True,
        unified_sms_allow_ephemeral=True,
        unified_sms_auto_reply=True,
        unified_sms_dry_run=True,
        unified_sms_test_customer_number=CUSTOMER_NUMBER,
    )
    result.update(values)
    return Settings(**result)


def make_agent(**settings_values):
    store = InMemoryContactMemoryStore()
    settings = config(**settings_values)
    return store, UnifiedSmsAgent(settings, store), settings


# Noon in the shop's timezone, so the quiet-hours gate is never what a test
# trips over, whatever hour the suite happens to run at.
SHOP_TZ = ZoneInfo("America/New_York")
DAYTIME = (
    datetime.now(SHOP_TZ).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(UTC)
)


async def sms(agent, tenant, source, text, *, at=None):
    return await agent.handle_message(
        tenant,
        source=source,
        destination=tenant.owner_sms.number,
        text=text,
        external_id=f"sms-{uuid4().hex}",
        occurred_at=at or DAYTIME,
    )


async def intake(agent, tenant, address="412 Maple Street, Indianapolis"):
    await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is blowing cold air.")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Alex")
    return await sms(agent, tenant, CUSTOMER_NUMBER, address)


async def request_for(store, tenant):
    rows = await store.requests(tenant.id, status="pending_staff_review")
    return rows[0]


# -- the request received text ---------------------------------------------


async def test_request_received_says_request_not_booked_and_fits_one_segment():
    _, agent, _ = make_agent()
    tenant = shop()
    reply = await intake(agent, tenant)

    assert reply.reply.startswith("Hi Alex, Northside Heating.")
    assert "Request received" in reply.reply
    assert "412 Maple Street" in reply.reply
    assert "Reply to change" in reply.reply
    assert "book" not in reply.reply.lower()
    assert customer_texts.segments(reply.reply) == 1


async def test_request_received_is_logged_against_the_job_and_the_customer():
    store, agent, _ = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)

    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    told = [
        event
        for event in events
        if event.payload.get("direction") == "outbound"
        and event.payload.get("ref") == request.ref
    ]
    assert told
    assert "Request received" in told[0].payload["text"]
    assert told[0].payload["kind"] == "received"


async def test_a_call_that_books_a_slot_texts_the_customer_the_window():
    store, agent, _ = make_agent()
    tenant = shop()
    from tests.test_owner_chat import call_report

    await agent.record_call(
        tenant.id, call_report("call-1", booked_at=TOMORROW_NINE), tenant=tenant
    )
    request = await request_for(store, tenant)

    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    told = [event for event in events if event.payload.get("kind") == "received"]
    assert told, "the caller should be told their request was received"
    text = told[0].payload["text"]
    assert "Request received" in text
    assert "9-11am" in text
    assert customer_texts.segments(text) == 1
    assert told[0].payload["ref"] == request.ref


# -- accepted, declined, cancelled -----------------------------------------


async def test_owner_accepts_and_the_customer_is_told_it_is_booked():
    store, agent, _ = make_agent()
    tenant = shop()
    from tests.test_owner_chat import call_report

    await agent.record_call(
        tenant.id, call_report("call-1", booked_at=TOMORROW_NINE), tenant=tenant
    )
    request = await request_for(store, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, f"OK {request.ref[:4]}")

    assert reply.reply.splitlines()[0] == "Alex accepted."
    updated = await store.request_by_ref(tenant.id, request.ref)
    assert updated.status == "confirmed"
    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    told = [event for event in events if event.payload.get("kind") == "confirmed"]
    assert told
    text = told[0].payload["text"]
    assert "you're booked for" in text
    assert "9-11am" in text
    assert "(317) 558-7752" in text
    assert customer_texts.segments(text) == 1


async def test_accepting_without_a_time_does_not_claim_a_window():
    store, agent, _ = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)

    await sms(agent, tenant, OWNER_NUMBER, f"accept {request.ref}")

    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    text = next(e for e in events if e.payload.get("kind") == "confirmed").payload["text"]
    assert "in the schedule" in text
    assert "booked for" not in text
    assert "9-11am" not in text


async def test_owner_declines_and_the_customer_gets_the_shop_number():
    store, agent, _ = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, f"NO {request.ref[:4]}")

    assert reply.reply.splitlines()[0] == "Alex declined."
    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    text = next(e for e in events if e.payload.get("kind") == "declined").payload["text"]
    assert "cannot take that job" in text
    assert "(317) 558-7752" in text
    assert (await store.request_by_ref(tenant.id, request.ref)).status == "declined"


async def test_owner_cancels_and_the_customer_is_told():
    store, agent, _ = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, f"cancel {request.ref}")

    assert reply.reply.splitlines()[0] == "Alex cancelled."
    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    text = next(e for e in events if e.payload.get("kind") == "cancelled").payload["text"]
    assert "has been cancelled" in text
    assert "rebook" in text


async def test_an_unknown_or_ambiguous_code_changes_nothing():
    store, agent, _ = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)

    unknown = await sms(agent, tenant, OWNER_NUMBER, "OK zzzz")
    assert unknown.reply == "No job matched that code."
    assert (await store.request_by_ref(tenant.id, request.ref)).status == "pending_staff_review"


# -- the gates -------------------------------------------------------------


async def test_opted_out_customer_is_not_texted_and_the_reason_is_logged():
    store, agent, _ = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    await store.set_opted_out(tenant.id, CUSTOMER_NUMBER, True)

    reply = await sms(agent, tenant, OWNER_NUMBER, f"OK {request.ref[:4]}")

    assert "The customer opted out" in reply.reply
    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    told = next(e for e in events if e.payload.get("kind") == "confirmed")
    assert told.payload["reason"] == "opted_out"
    assert told.payload["status"] == "held"


async def test_dry_run_never_sends_and_says_so_to_the_owner():
    store, agent, _ = make_agent(unified_sms_dry_run=True)
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, f"OK {request.ref[:4]}")

    assert "Test mode, not sent." in reply.reply
    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    told = next(e for e in events if e.payload.get("kind") == "confirmed")
    assert told.payload["status"] == "dry_run"


async def test_reply_switch_off_holds_the_text():
    store, agent, _ = make_agent(unified_sms_auto_reply=False)
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, f"OK {request.ref[:4]}")

    assert "Customer texts are switched off" in reply.reply
    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    told = next(e for e in events if e.payload.get("kind") == "confirmed")
    assert told.payload["reason"] == "reply_switch_off"


async def test_daily_cap_stops_a_runaway_sender():
    store, agent, _ = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    for index in range(customer_texts.DAILY_CUSTOMER_TEXTS):
        await store.claim_outbound(
            tenant.id, f"customer:seed:{index}", CUSTOMER_NUMBER, "seed", 1
        )

    reply = await sms(agent, tenant, OWNER_NUMBER, f"OK {request.ref[:4]}")

    assert "Daily customer text cap reached" in reply.reply
    events = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    told = next(e for e in events if e.payload.get("kind") == "confirmed")
    assert told.payload["reason"] == "held_daily_cap"


async def test_a_text_the_shop_starts_waits_for_quiet_hours_but_a_reply_does_not():
    store, agent, _ = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    three_am = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)  # 3am in New York

    assert customer_texts.quiet_hours(tenant, three_am) is True
    held = await customer_texts.notify(
        agent.settings,
        tenant,
        store,
        request,
        await store.contact(tenant.id, CUSTOMER_NUMBER),
        "received",
        now=three_am,
        body="Northside Heating: request received.",
        inbound_reply=False,
    )
    sent = await customer_texts.notify(
        agent.settings,
        tenant,
        store,
        request,
        await store.contact(tenant.id, CUSTOMER_NUMBER),
        "received",
        now=three_am,
        body="Northside Heating: request received.",
        inbound_reply=True,
    )

    assert held == "held_quiet_hours"
    assert sent == "dry_run"


async def test_shop_disabled_stops_every_customer_text():
    store, agent, _ = make_agent(unified_sms_enabled=False)
    tenant = shop()
    request = await store.ensure_request(
        tenant.id, CUSTOMER_NUMBER, "Furnace", source="sms"
    )
    request = request[0]

    outcome = await customer_texts.notify(
        agent.settings,
        tenant,
        store,
        request,
        None,
        "received",
        now=datetime.now(UTC),
        body="Northside Heating: request received.",
    )

    assert outcome == "shop_disabled"


# -- format ---------------------------------------------------------------


def test_every_template_fits_one_segment_and_carries_the_shop_name():
    from app.unified_sms.models import Contact, StaffRequest

    tenant = shop()
    contact = Contact(
        tenant_id="shop-a",
        phone=CUSTOMER_NUMBER,
        facts={
            "name": "Alex Rivera",
            "service_address": "412 Maple Street, Indianapolis, IN 46220",
            "issue": "Furnace blowing cold air, upstairs is freezing",
        },
    )
    request = StaffRequest(
        request_id="a" * 32,
        ref="52a0b1c2",
        tenant_id="shop-a",
        phone=CUSTOMER_NUMBER,
        description="Furnace repair",
        booked_for=TOMORROW_NINE,
        booked_until=TOMORROW_NINE + timedelta(hours=2),
    )
    for kind in ("received", "confirmed", "declined", "cancelled"):
        text = customer_texts.body_for(kind, tenant, contact, request)
        assert text.startswith("Northside Heating") or text.startswith("Hi Alex, Northside")
        assert customer_texts.segments(text) == 1, (kind, text)
        assert "booked" not in text.lower() or kind == "confirmed"


def test_sanitiser_strips_what_forces_a_second_encoding():
    raw = "Furnace at 72\u00b0F \u2014 \u201cno heat\u201d \U0001F525 caf\u00e9"
    clean = customer_texts.gsm_safe(raw)

    assert clean == "Furnace at 72F - \"no heat\" cafe"
    assert customer_texts.slots(clean) == len(clean)
    assert customer_texts.segments(clean) == 1



@pytest.mark.parametrize(("command", "saved"), [("accept", "confirmed"), ("decline", "declined")])
@pytest.mark.parametrize(("outcome", "wording"), [
    ("accepted", "Delivery is not confirmed"),
    ("failed", "The carrier rejected the customer text"),
    ("unknown", "Check the message log before retrying"),
    ("timeout", "Check the message log before retrying"),
    ("held_configuration", "Texting is not configured"),
    ("held_configuration_changed", "Duplicate protection blocked a new text"),
    ("dry_run", "Test mode, not sent"),
    ("sms_off", "Texting is switched off. No text was sent"),
    ("new_provider_word", "Check the message log before retrying"),
])
async def test_owner_job_reply_separates_saved_decision_and_text(
    monkeypatch, command, saved, outcome, wording,
):
    store, agent, settings = make_agent()
    tenant = shop()
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    calls = []

    async def fake_send(settings, tenant, store, to, body, *, message_key, **kwargs):
        if message_key.startswith("reply:"):
            return "dry_run", None
        calls.append(message_key)
        if outcome == "timeout":
            raise TimeoutError("offline stub")
        return outcome, "stub-id" if outcome == "accepted" else None

    monkeypatch.setattr(customer_texts, "send_sms", fake_send)
    settings.unified_sms_dry_run = outcome == "dry_run"
    settings.sms_outbound_enabled = outcome != "sms_off"
    reply = await sms(agent, tenant, OWNER_NUMBER, f"{command} {request.ref}")
    assert (await store.request_by_ref(tenant.id, request.ref)).status == saved
    first, delivery = reply.reply.splitlines()
    assert first == ("Alex accepted." if command == "accept" else "Alex declined.")
    assert wording in delivery
    assert len(calls) == (0 if outcome in {"dry_run", "sms_off"} else 1)


# -- read as the customer reads it -----------------------------------------


def _request(**values):
    from app.unified_sms.store import StaffRequest

    base = datetime.now(SHOP_TZ).replace(hour=9, minute=0, second=0, microsecond=0)
    data = dict(
        tenant_id="shop-a",
        request_id="req-00000001",
        ref="52a0b1c2",
        phone=CUSTOMER_NUMBER,
        description="no heat",
        urgency="routine",
        status="pending_staff_review",
        source="voice",
        created_at=base,
        booked_for=base + timedelta(days=1),
        booked_until=base + timedelta(days=1, hours=2),
    )
    data.update(values)
    return StaffRequest(**data)


def _contact(**facts):
    from app.unified_sms.store import Contact

    return Contact(
        tenant_id="shop-a",
        phone=CUSTOMER_NUMBER,
        role="customer",
        facts=facts,
        opted_out=False,
    )


def test_a_time_the_caller_asked_for_is_named_as_asked_for_not_as_booked():
    tenant = shop()
    text = customer_texts.request_received(
        tenant, _contact(name="Dana", issue="no heat"), _request()
    )

    assert "you asked for" in text
    assert "9-11am" in text
    assert "book" not in text.lower()
    assert customer_texts.segments(text) == 1


def test_a_blank_saved_issue_falls_through_to_the_call_description():
    tenant = shop()
    text = customer_texts.request_received(
        tenant,
        _contact(issue="   "),
        _request(booked_for=None, booked_until=None),
    )

    assert "Request received: no heat." in text
    assert "request: request" not in text.lower()


def test_the_call_description_stands_in_when_no_issue_was_saved():
    tenant = shop()
    text = customer_texts.request_received(
        tenant, _contact(), _request(booked_for=None, booked_until=None)
    )

    assert "Request received: no heat." in text


def test_a_booking_with_no_time_does_not_say_it_will_text_twice():
    tenant = shop()
    text = customer_texts.confirmed(
        tenant, _contact(), _request(booked_for=None, booked_until=None)
    )

    assert text.count("text") == 1
    assert "We will text your arrival window" in text
    assert customer_texts.segments(text) == 1


async def test_customer_text_goes_out_from_the_shop_texting_line(monkeypatch) -> None:
    """A shop with a separate texting number texts from it, not from its voice line.

    The saved event already recorded `sms_number` as the sender, so sending
    from `number` also made the log disagree with the carrier.
    """
    sent: list[dict] = []

    class FakeResponse:
        status_code = 202

        @staticmethod
        def json() -> dict:
            return {"data": {"id": "msg-1"}}

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, *, json, headers):
            sent.append(json)
            return FakeResponse()

    class DurableishStore:
        """Stands in for the Postgres store: only the send path is under test."""

        async def is_paused(self, _tenant_id: str) -> bool:
            return False

        async def contact(self, _tenant_id: str, _number: str):
            return None

        async def claim_outbound(self, _tenant_id, _key, _number, _body, _parts):
            return "claimed"

        async def finish_outbound(self, *_args) -> None:
            return None

    monkeypatch.setattr(customer_texts, "AsyncClient", FakeClient)
    store = DurableishStore()
    settings = config(
        unified_sms_dry_run=False,
        unified_sms_allow_ephemeral=False,
        unified_sms_api_key="test-key",
    )
    tenant = shop(
        owner_sms={
            "enabled": True,
            "number": BUSINESS_NUMBER,
            "text_number": "+18885550100",
            "owner_number": OWNER_NUMBER,
            "messaging_profile_id": "profile-a",
        }
    )

    status, _provider = await customer_texts.send_sms(
        settings,
        tenant,
        store,
        CUSTOMER_NUMBER,
        "Northside Heating: test body",
        message_key="customer:test:1",
    )

    assert status == "accepted"
    assert sent[0]["from"] == "+18885550100"


async def test_customer_text_uses_the_deployments_shared_line_when_configured(monkeypatch) -> None:
    """The shared pair wins, the same way the owner alert resolves its sender.

    A shop record cannot carry the shared messaging profile, so a shop with its
    own profile would be rejected by the carrier for a sender that profile does
    not own.
    """
    sent: list[dict] = []

    class FakeResponse:
        status_code = 202

        @staticmethod
        def json() -> dict:
            return {"data": {"id": "msg-2"}}

    class FakeClient:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, *, json, headers):
            sent.append(json)
            return FakeResponse()

    class DurableishStore:
        async def is_paused(self, _tenant_id: str) -> bool:
            return False

        async def contact(self, _tenant_id: str, _number: str):
            return None

        async def claim_outbound(self, _tenant_id, _key, _number, _body, _parts):
            return "claimed"

        async def finish_outbound(self, *_args) -> None:
            return None

    monkeypatch.setattr(customer_texts, "AsyncClient", FakeClient)
    settings = config(
        unified_sms_dry_run=False,
        unified_sms_allow_ephemeral=False,
        unified_sms_api_key="test-key",
        sms_shared_number="+18775550123",
        sms_shared_profile_id="shared-profile",
    )

    status, _provider = await customer_texts.send_sms(
        settings, shop(), DurableishStore(), CUSTOMER_NUMBER, "Northside Heating: hi",
        message_key="customer:test:2",
    )

    assert status == "accepted"
    assert sent[0]["from"] == "+18775550123"
    assert sent[0]["messaging_profile_id"] == "shared-profile"
