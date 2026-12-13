"""The sweep that answers a stored text which never got a reply."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.sms_chat.sweep import UnansweredSweep, unanswered
from app.tenants.registry import InMemoryTenantRegistry
from tests.test_sms_chat import OWNER, make_agent, shop

NOW = datetime.now(UTC)


def seed(store, tenant, event_id: str, *, direction: str, minutes_ago: int, text: str):
    asyncio.run(
        store.add_event(
            tenant.id,
            OWNER,
            event_id,
            "message",
            "sms",
            {
                "direction": direction,
                "from": OWNER if direction == "inbound" else tenant.owner_sms.number,
                "to": tenant.owner_sms.number if direction == "inbound" else OWNER,
                "text": text,
            },
            NOW - timedelta(minutes=minutes_ago),
        )
    )


def make_sweep(agent, tenant):
    return UnansweredSweep(agent.settings, InMemoryTenantRegistry([tenant]), agent, now=lambda: NOW)


def outbound_count(store, tenant) -> int:
    events = asyncio.run(store.timeline(tenant.id, OWNER, limit=50))
    return len([event for event in events if event.payload.get("direction") == "outbound"])


def test_a_silent_text_gets_one_answer_and_a_second_pass_does_nothing():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-1", direction="inbound", minutes_ago=10, text="my AC is dead")
    sweep = make_sweep(agent, tenant)

    first = asyncio.run(sweep.sweep_once())
    assert [entry[1] for entry in first] == [OWNER]
    assert outbound_count(store, tenant) == 1

    second = asyncio.run(sweep.sweep_once())
    assert second == []
    assert outbound_count(store, tenant) == 1


def test_an_answered_text_is_left_alone():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-1", direction="inbound", minutes_ago=10, text="my AC is dead")
    seed(store, tenant, "out-1", direction="outbound", minutes_ago=9, text="On our way.")
    assert asyncio.run(make_sweep(agent, tenant).sweep_once()) == []
    assert outbound_count(store, tenant) == 1


def test_a_text_inside_the_grace_window_is_left_for_the_webhook():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-1", direction="inbound", minutes_ago=0, text="hello?")
    assert asyncio.run(make_sweep(agent, tenant).sweep_once()) == []
    assert outbound_count(store, tenant) == 0


def test_a_text_older_than_the_lookback_is_not_resurrected():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-1", direction="inbound", minutes_ago=60 * 48, text="old question")
    assert asyncio.run(make_sweep(agent, tenant).sweep_once()) == []
    assert outbound_count(store, tenant) == 0


def test_an_opted_out_contact_is_never_texted_by_the_sweep():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-1", direction="inbound", minutes_ago=10, text="stop texting me")
    asyncio.run(store.set_opted_out(tenant.id, OWNER, True))
    assert asyncio.run(make_sweep(agent, tenant).sweep_once()) == []
    assert outbound_count(store, tenant) == 0


def test_a_paused_shop_is_skipped():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-1", direction="inbound", minutes_ago=10, text="anyone there?")
    asyncio.run(store.set_paused(tenant.id, True))
    assert asyncio.run(make_sweep(agent, tenant).sweep_once()) == []
    assert outbound_count(store, tenant) == 0


def test_unanswered_picks_the_newest_inbound_only():
    _agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-1", direction="inbound", minutes_ago=30, text="first")
    seed(store, tenant, "in-2", direction="inbound", minutes_ago=10, text="second")
    events = asyncio.run(store.timeline(tenant.id, OWNER, limit=20))
    silent = unanswered(events)
    assert silent is not None and silent.payload["text"] == "second"


def test_a_sweep_built_the_way_the_app_builds_it_actually_answers():
    """The app passes no clock. That construction used to shadow `_now` with
    None, so every pass died on its first line and the loop only logged it."""
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-default-clock", direction="inbound", minutes_ago=10, text="no heat")
    sweep = UnansweredSweep(agent.settings, InMemoryTenantRegistry([tenant]), agent)

    answered = asyncio.run(sweep.sweep_once())
    assert [entry[1] for entry in answered] == [OWNER]
    assert outbound_count(store, tenant) == 1


def test_a_clock_passed_in_is_still_honoured():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    seed(store, tenant, "in-old", direction="inbound", minutes_ago=600, text="ancient")
    later = NOW + timedelta(hours=2)
    sweep = UnansweredSweep(
        agent.settings, InMemoryTenantRegistry([tenant]), agent, now=lambda: later
    )
    assert [entry[1] for entry in asyncio.run(sweep.sweep_once())] == [OWNER]
