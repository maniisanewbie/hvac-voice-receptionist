"""Owner conversation: grounded answers, logged actions, no invented facts."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.agent.intake import AppointmentRequest, AppointmentSlot, CallIntake
from app.core.config import Settings
from app.reporting.report import CallReport
from app.tenants.models import Tenant
from app.unified_sms.agent import UnifiedSmsAgent
from app.unified_sms.store import InMemoryContactMemoryStore

BUSINESS_NUMBER = "+13175587752"
CUSTOMER_NUMBER = "+13179349201"
OWNER_NUMBER = "+15550001111"


def shop(identity="shop-a", *, trial=None):
    values = {
        "id": identity,
        "business": {"name": "Shop A", "timezone": "America/New_York"},
        "owner_sms": {
            "enabled": True,
            "number": BUSINESS_NUMBER,
            "owner_number": OWNER_NUMBER,
            "messaging_profile_id": f"profile-{identity}",
        },
    }
    if trial is not None:
        values["trial"] = trial
    return Tenant(**values)


def config(**values):
    result = dict(
        _env_file=None,
        unified_sms_enabled=True,
        unified_sms_allow_mock=True,
        unified_sms_allow_ephemeral=True,
        unified_sms_auto_reply=False,
        unified_sms_dry_run=True,
        unified_sms_test_customer_number=CUSTOMER_NUMBER,
    )
    result.update(values)
    return Settings(**result)


def make_agent(**settings_values):
    store = InMemoryContactMemoryStore()
    settings = config(**settings_values)
    return store, UnifiedSmsAgent(settings, store), settings


async def sms(agent, tenant, source, text):
    return await agent.handle_message(
        tenant,
        source=source,
        destination=tenant.owner_sms.number,
        text=text,
        external_id=f"sms-{uuid4().hex}",
    )


async def known_customer(agent, tenant, name="Alex"):
    await sms(agent, tenant, CUSTOMER_NUMBER, "My name is Alex and my furnace is out.")
    await sms(agent, tenant, CUSTOMER_NUMBER, "123 Main Street")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Anytime tomorrow morning")
    return name


def call_report(call_id, *, booked_at=None, issue="Furnace blowing cold air"):
    appointment = None
    if booked_at is not None:
        appointment = AppointmentRequest(
            preferred_window="tomorrow morning",
            status="confirmed",
            slot=AppointmentSlot(start=booked_at, end=booked_at + timedelta(hours=1)),
            calendar_ref="cal-1",
        )
    return CallReport(
        call_id=call_id,
        channel="phone",
        tenant_id="shop-a",
        business_name="Shop A",
        caller_number=CUSTOMER_NUMBER,
        called_number=BUSINESS_NUMBER,
        end_reason="remote",
        billed_seconds=90.0,
        ended_at=datetime.now(UTC),
        intake=CallIntake(issue_summary=issue, caller_name="Alex", appointment=appointment),
        missing_for_booking=[],
        appointment_calendar_ref="cal-1" if appointment else None,
    )


async def owner_events(store, tenant):
    return await store.timeline(tenant.id, CUSTOMER_NUMBER)


# -- questions answered from records ---------------------------------------
def _tomorrow_nine_shop_time() -> datetime:
    """9am tomorrow in the shop's timezone, as UTC: the fixture must not guess in UTC."""
    zone = ZoneInfo(shop().business.timezone)
    tomorrow = datetime.now(zone).date() + timedelta(days=1)
    local = datetime.combine(tomorrow, time(9, 0), tzinfo=zone)
    return local.astimezone(UTC)




async def test_owner_asks_what_is_booked_tomorrow_and_gets_the_booking():
    _, agent, _ = make_agent()
    tenant = shop()
    tomorrow_nine = _tomorrow_nine_shop_time()
    await agent.record_call(tenant.id, call_report("call-booked", booked_at=tomorrow_nine))

    reply = await sms(agent, tenant, OWNER_NUMBER, "what is booked tomorrow")

    assert reply.reply.splitlines()[0].endswith(": 1 job")
    assert "9-11am" in reply.reply
    assert "REQ " in reply.reply


async def test_booking_answer_flags_jobs_that_have_no_booked_time():
    _, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, "anything booked tomorrow?")

    assert reply.reply.startswith("Nothing booked for")
    assert "1 request waiting" in reply.reply


async def test_owner_asks_what_came_in_today():
    _, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, "what came in today?")

    assert reply.reply.startswith("Today: 0 calls, 3 texts, 1 new request.")
    assert "Reply OK " in reply.reply


async def test_owner_asks_about_a_client_by_name_and_gets_their_record():
    _, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, "what did Alex need?")

    assert "Alex" in reply.reply
    assert "furnace" in reply.reply.lower()
    assert "123 Main Street" in reply.reply


async def test_owner_asks_who_a_number_belongs_to():
    _, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, f"who is this number {CUSTOMER_NUMBER}")

    assert "Alex" in reply.reply
    assert "123 Main Street" in reply.reply


async def test_owner_asks_how_much_trial_time_is_left():
    trial = {
        "started_at": "2026-12-01T00:00:00+00:00",
        "ends_at": "2027-01-01T00:00:00+00:00",
        "max_minutes": 30,
        "max_call_seconds": 300,
    }
    _, agent, _ = make_agent()
    tenant = shop(trial=trial)

    reply = await sms(agent, tenant, OWNER_NUMBER, "how much trial time is left?")

    assert "Trial:" in reply.reply
    assert "30" in reply.reply
    assert "usage not readable" in reply.reply
    assert "total cap is not enforced" in reply.reply
    assert "minutes left" not in reply.reply


async def test_owner_question_without_a_record_says_so_instead_of_guessing():
    _, agent, _ = make_agent()
    tenant = shop()

    reply = await sms(agent, tenant, OWNER_NUMBER, "what is the weather like tomorrow?")

    assert reply.reply.startswith("That is not recorded.")
    assert "weather" not in reply.reply.lower()


# -- model wording, still grounded -----------------------------------------


class FakeModel:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def answer(self, question, context):
        self.calls.append((question, context))
        return self.reply


async def test_model_wording_is_used_when_it_is_grounded():
    model = FakeModel(
        "Alex reported a furnace issue at 123 Main Street. It is pending staff review."
    )
    store = InMemoryContactMemoryStore()
    agent = UnifiedSmsAgent(config(), store, model_client=model)
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, "what did Alex need?")

    assert reply.reply == model.reply
    assert "Alex" in model.calls[0][1]
    assert "booked_tomorrow" in model.calls[0][1]


async def test_model_claiming_it_contacted_a_client_is_discarded():
    model = FakeModel("I told Alex you will call him back today.")
    store = InMemoryContactMemoryStore()
    agent = UnifiedSmsAgent(config(), store, model_client=model)
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, "what did Alex need?")

    assert "I told" not in reply.reply
    assert "Alex" in reply.reply
    assert "furnace" in reply.reply.lower()


# -- actions are logged, and nothing is texted to the client ---------------


async def test_owner_note_is_logged_and_nothing_is_sent_to_the_client():
    store, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, "note Alex: gate code 4412")

    assert reply.reply == "Saved on Alex. Nothing sent."
    events = await owner_events(store, tenant)
    notes = [item for item in events if item.payload.get("action") == "note"]
    assert notes and notes[0].payload["text"] == "gate code 4412"
    assert not [
        item
        for item in events
        if item.payload.get("action") == "note" and item.payload.get("direction") == "outbound"
    ]


async def test_owner_callback_request_is_logged():
    store, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, OWNER_NUMBER, "call back Alex")

    assert reply.reply == "Callback logged for Alex. Nothing sent."
    events = await owner_events(store, tenant)
    assert any(item.payload.get("action") == "callback" for item in events)


async def test_owner_action_for_an_unknown_client_asks_for_the_name():
    _, agent, _ = make_agent()
    tenant = shop()

    reply = await sms(agent, tenant, OWNER_NUMBER, "note Nobody: gate code 1")

    assert "do not have" in reply.reply
    assert "on file" in reply.reply


async def test_done_command_still_works_and_is_logged():
    store, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)
    pending = await store.requests(tenant.id, status="pending_staff_review")
    ref = pending[0].ref
    listed = await sms(agent, tenant, OWNER_NUMBER, "pending")
    assert ref in listed.reply

    reply = await sms(agent, tenant, OWNER_NUMBER, f"done {ref}")

    assert reply.reply == f"Ref {ref} marked done."
    events = await owner_events(store, tenant)
    assert any(item.payload.get("action") == "request_done" for item in events)


async def test_summary_pause_and_help_commands_still_work():
    _, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)

    summary = await sms(agent, tenant, OWNER_NUMBER, "summary today")
    paused = await sms(agent, tenant, OWNER_NUMBER, "pause")
    resumed = await sms(agent, tenant, OWNER_NUMBER, "resume")
    help_reply = await sms(agent, tenant, OWNER_NUMBER, "help")

    assert "calls" in summary.reply and "SMS" in summary.reply
    assert "paused" in paused.reply.casefold()
    assert "resumed" in resumed.reply.casefold()
    assert "done REF" in help_reply.reply


async def test_a_customer_text_cannot_use_owner_actions():
    _, agent, _ = make_agent()
    tenant = shop()
    await known_customer(agent, tenant)

    reply = await sms(agent, tenant, CUSTOMER_NUMBER, "note Alex: gate code 4412")

    assert reply.role == "customer"
    assert "Nothing sent" not in (reply.reply or "")


async def test_an_empty_tomorrow_answer_names_tomorrow_not_today():
    _, agent, _ = make_agent()
    tenant = shop()

    reply = await sms(agent, tenant, OWNER_NUMBER, "what is booked tomorrow")

    zone = ZoneInfo(tenant.business.timezone)
    tomorrow = datetime.now(zone).date() + timedelta(days=1)
    assert reply.reply.splitlines()[0] == (
        f"Nothing booked for {tomorrow.strftime('%a %b')} {tomorrow.day} yet."
    )
