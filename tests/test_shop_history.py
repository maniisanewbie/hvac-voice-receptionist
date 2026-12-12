"""The shop's own history, in front of the assistant, bounded and per shop.

A caller following up should not be asked for the address they gave yesterday,
and one shop's open jobs must never appear on another shop's line.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.agent.dependencies import AgentDependencies
from app.agent.intake import CallIntake
from app.agent.prompts import call_context_instructions
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.unified_sms.models import StaffRequest
from app.unified_sms.shop_history import apply_shop_history, render_shop_history
from app.unified_sms.store import InMemoryContactMemoryStore
from app.unified_sms.voice_context import apply_shared_memory

SHOP = "river-city"
OTHER = "northside"
CALLER = "+13175550111"
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=UTC)


@pytest.fixture
def store() -> InMemoryContactMemoryStore:
    return InMemoryContactMemoryStore()


async def _request(store, *, tenant=SHOP, phone=CALLER, description="Furnace blowing cold air",
                   urgency="routine"):
    request, _ = await store.ensure_request(
        tenant, phone, description, urgency=urgency, source="voice"
    )
    return request


async def test_a_shop_with_nothing_recorded_renders_nothing(store):
    assert await apply_shop_history(store, SHOP, now=NOW) == ""


async def test_an_open_request_is_rendered_with_its_reference_and_urgency(store):
    request = await _request(store, urgency="urgent")

    block = await apply_shop_history(store, SHOP)

    assert request.ref in block
    assert "Furnace blowing cold air" in block
    assert "urgent" in block
    assert "Do not record one of these again" in block


def test_a_requests_age_is_stated_honestly():
    request = StaffRequest(
        request_id="req-000000000000001",
        ref="R7K2",
        tenant_id=SHOP,
        phone=CALLER,
        description="Furnace blowing cold air",
        urgency="urgent",
        created_at=NOW - timedelta(hours=3),
        updated_at=NOW - timedelta(hours=3),
    )

    block = render_shop_history([request], [], now=NOW)

    assert "3 h ago" in block


async def test_closed_requests_are_not_open_work(store):
    request = await _request(store)
    await store.mark_request_done(SHOP, request.ref)

    assert await apply_shop_history(store, SHOP, now=NOW) == ""


async def test_one_shop_never_sees_another_shops_history(store):
    mine = await _request(store, description="No heat upstairs")
    theirs = await _request(
        store, tenant=OTHER, phone="+13175550222", description="AC short cycling"
    )

    ours = await apply_shop_history(store, SHOP, now=NOW)
    yours = await apply_shop_history(store, OTHER, now=NOW)

    assert mine.ref in ours and theirs.ref not in ours
    assert theirs.ref in yours and mine.ref not in yours
    assert "AC short cycling" not in ours


async def test_another_callers_contact_details_stay_out_of_the_block(store):
    await _request(store, phone="+13175550222", description="Water leaking from the air handler")

    block = await apply_shop_history(store, SHOP, now=NOW)

    assert "Water leaking" in block
    assert "+13175550222" not in block


async def test_a_call_flagged_urgent_in_the_last_day_is_flagged_for_the_owner(store):
    await store.add_event(
        SHOP,
        CALLER,
        "evt-flagged-1",
        "call",
        "voice",
        {"summary": "Gas smell, caller told to leave and call 911", "urgency": "emergency"},
        occurred_at=NOW - timedelta(minutes=40),
    )

    block = await apply_shop_history(store, SHOP, now=NOW)

    assert "Flagged for the owner 40 min ago" in block
    assert "Gas smell" in block


async def test_an_old_flag_is_not_current_work(store):
    await store.add_event(
        SHOP,
        CALLER,
        "evt-flagged-old",
        "call",
        "voice",
        {"summary": "No heat", "urgency": "urgent"},
        occurred_at=NOW - timedelta(days=4),
    )

    assert await apply_shop_history(store, SHOP, now=NOW) == ""


async def test_the_block_is_bounded_however_busy_the_shop_is(store):
    for index in range(12):
        await _request(store, description=f"Job number {index} " + "x" * 400)

    block = render_shop_history(
        await store.requests(SHOP, limit=48), await store.recent_events(SHOP, limit=24), now=NOW
    )

    assert len(block) <= 1200
    assert block.count("- Open request") <= 5


async def test_a_second_call_from_the_same_number_sees_the_first_calls_details(store):
    await store.upsert_contact(SHOP, CALLER, "customer")
    await store.update_facts(
        SHOP,
        CALLER,
        {
            "name": "Dana",
            "service_address": "14 Elm Street",
            "system_type": "furnace",
            "issue": "short cycling since Tuesday",
        },
    )
    await store.add_event(
        SHOP,
        CALLER,
        "evt-call-1",
        "call",
        "voice",
        {"summary": "Furnace short cycling, Dana at 14 Elm Street"},
        occurred_at=NOW - timedelta(hours=20),
    )
    intake = CallIntake()

    memory = await apply_shared_memory(store, SHOP, CALLER, intake)

    assert intake.caller_name == "Dana"
    assert intake.service_address == "14 Elm Street"
    assert "short cycling since Tuesday" in memory
    assert "14 Elm Street" in memory


async def test_the_call_prompt_carries_the_shop_history(store):
    request = await _request(store, description="Thermostat blank")
    deps = AgentDependencies(
        settings=Settings(_env_file=None, realtime_voice_api_key="synthetic"),
        agent=None,  # type: ignore[arg-type]
        business=BusinessProfile(
            name="River City Heating & Air",
            assistant_name="Ava",
            hours="Mon-Sat 7-7",
            timezone="America/Indiana/Indianapolis",
        ),
        intake=CallIntake(),
        shop_history=await apply_shop_history(store, SHOP, now=NOW),
    )

    prompt = call_context_instructions(deps)

    assert request.ref in prompt
    assert "open requests and flagged calls" in prompt
