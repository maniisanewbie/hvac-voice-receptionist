"""Intro ordering, current key selection and exact query semantics, all free."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from pydantic import SecretStr

from app.owner_sms import date_window, owner_reply
from app.owner_sms_intents import OwnerIntent, basic_intent
from app.owner_sms_store import OwnerSmsStore
from app.reporting.sms import send_owner_sms
from tests.test_owner_sms import config, dsn, shop, transport

__all__ = ["dsn"]


async def test_intro_is_first_once_and_a_rename_does_not_reintroduce(monkeypatch, dsn):
    tenant, store = shop(), OwnerSmsStore(dsn)
    await store.subscribe(tenant, True)
    attempts = []

    def respond(request):
        attempts.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"id": "synthetic"}})

    transport(monkeypatch, respond)
    assert await send_owner_sms(config(dsn), tenant, "one", "First answer") == "accepted"
    assert len(attempts) == 2
    assert "Synthetic Shop Assistant" in attempts[0]["text"]
    assert "any name you prefer" in attempts[0]["text"]
    assert attempts[1]["text"] == "First answer"
    renamed = tenant.model_copy(
        update={"business": tenant.business.model_copy(update={"name": "Renamed Synthetic Shop"})}
    )
    assert await send_owner_sms(config(dsn), renamed, "two", "Second answer") == "accepted"
    assert len(attempts) == 3 and attempts[2]["text"] == "Second answer"
    assert await send_owner_sms(config(dsn), renamed, "two", "Changed answer") == (
        "held_configuration_changed"
    )
    assert len(attempts) == 3


async def test_uncertain_intro_blocks_data_and_does_not_repeat(monkeypatch, dsn):
    tenant, store = shop(), OwnerSmsStore(dsn)
    await store.subscribe(tenant, True)
    attempts = []

    def respond(request):
        attempts.append(json.loads(request.content))
        raise httpx.ReadTimeout("synthetic timeout")

    transport(monkeypatch, respond)
    assert await send_owner_sms(config(dsn), tenant, "one", "Private summary") == "unknown"
    assert await send_owner_sms(config(dsn), tenant, "two", "Private reply") == "unknown"
    assert len(attempts) == 1 and "Private" not in attempts[0]["text"]


async def test_model_uses_the_shop_key_not_another_shop_or_platform_key(monkeypatch, dsn):
    import app.owner_sms as module

    tenant = shop().model_copy(update={"openai_api_key": SecretStr("synthetic-tenant-key")})
    store = OwnerSmsStore(dsn)
    await store.subscribe(tenant, True)
    seen = []

    async def parser(text, settings, **kwargs):
        seen.append(settings.realtime_voice_api_key.get_secret_value())
        assert settings.owner_sms_model == "gpt-6-luna"
        return OwnerIntent(action="stats")

    monkeypatch.setattr(module, "parse_intent", parser)
    reply = await owner_reply(
        tenant,
        "how many calls",
        config(dsn, owner_sms_llm_enabled=True, realtime_voice_api_key="synthetic-platform-key"),
        store,
        message_id=uuid4().hex,
    )
    assert seen == ["synthetic-tenant-key"] and "0 matching calls" in reply


async def test_order_counts_are_not_call_counts_and_filters_are_not_silently_dropped(dsn):
    tenant, store = shop(), OwnerSmsStore(dsn)
    await store.subscribe(tenant, True)
    nonce = await store.propose_request(
        tenant, {"kind": "purchase_draft", "description": "Filters"}
    )
    await store.confirm_request(tenant, nonce)
    assert "1 matching saved requests" in await owner_reply(
        tenant, "how many orders last 4 weeks", config(dsn), store
    )
    assert "0 matching calls" in await owner_reply(
        tenant, "how many calls last 4 weeks", config(dsn), store
    )
    assert basic_intent("how many calls from Alice").action == "help"
    assert basic_intent("how many paid jobs").action == "help"
    assert basic_intent("routine calls today").urgency == "routine"


def test_calendar_weeks_and_rolling_windows_are_not_interchanged():
    tenant, now = shop(), datetime(2026, 11, 22, 14, 6, tzinfo=UTC)
    week_start, _ = date_window(tenant, "week", now)
    last_start, last_end = date_window(tenant, "last_week", now)
    assert week_start.weekday() == 0 and last_end == week_start
    assert last_end - last_start == timedelta(days=7)
    seven_start, seven_end = date_window(tenant, "seven_days", now)
    assert seven_end == now and seven_end - seven_start == timedelta(days=7)
    assert basic_intent("calls last week").period == "last_week"
    assert basic_intent("calls last 7 days").period == "seven_days"
