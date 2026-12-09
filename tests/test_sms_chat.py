"""Conversational SMS agent and admin memory editor. No network, no sends."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import admin_context as admin_context_module
from app.api.routes.admin_context import _csrf, router as admin_context_router
from app.core.config import Settings
from app.sms_chat.agent import FALLBACK_REPLY, SmsChatAgent, extract_facts
from app.sms_chat.context import build_chat_context
from app.sms_chat.memory_admin import (
    ConflictFailure,
    InMemoryMemoryAdminStore,
    MemoryAdminService,
    ValidationFailure,
)
from app.sms_chat.model import OfflineChatModel
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from app.unified_sms.store import InMemoryContactMemoryStore

SHOP_NUMBER = "+18885550100"
OWNER = "+13175550100"
OTHER = "+13175550101"
TOKEN = "admin-token-for-tests"


def shop(identity: str = "shop-a") -> Tenant:
    return Tenant(
        id=identity,
        business={
            "name": "Blue Ridge HVAC",
            "hours": "Mon-Sat 8am-6pm",
            "service_area": "Round Rock and north Austin",
            "services": ["AC repair", "furnace repair"],
        },
        owner_sms={
            "enabled": True,
            "number": SHOP_NUMBER,
            "owner_number": OWNER,
            "messaging_profile_id": "profile-a",
        },
    )


def settings(**values) -> Settings:
    base = dict(
        _env_file=None,
        unified_sms_enabled=True,
        unified_sms_allow_mock=True,
        unified_sms_allow_ephemeral=True,
        unified_sms_auto_reply=False,
        unified_sms_dry_run=True,
    )
    base.update(values)
    return Settings(**base)


class SlowModel:
    name = "slow"

    def __init__(self, delay: float = 0.02, reply: str = "ok") -> None:
        self.delay = delay
        self.reply_text = reply
        self.active = 0
        self.max_active = 0

    async def reply(self, context, message):  # noqa: ANN001
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            return self.reply_text
        finally:
            self.active -= 1


class BrokenModel:
    name = "broken"

    async def reply(self, context, message):  # noqa: ANN001
        raise RuntimeError("model down")


def make_agent(**settings_values):
    store = InMemoryContactMemoryStore()
    admin_store = InMemoryMemoryAdminStore()
    admin = MemoryAdminService(store, admin_store)
    agent = SmsChatAgent(
        settings(**settings_values), store, model=OfflineChatModel(), memory_admin=admin
    )
    return agent, store, admin, admin_store


async def send(agent, tenant, text, *, sender=OWNER, event_id=None):
    return await agent.handle(
        tenant,
        sender=sender,
        text=text,
        event_id=event_id or f"evt-{text[:12]}-{sender[-2:]}",
        occurred_at=datetime.now(UTC),
    )


# -- conversational agent ---------------------------------------------------


async def test_replies_are_grounded_in_shop_memory():
    agent, _store, _admin, _admin_store = make_agent()
    tenant = shop()
    hours = await send(agent, tenant, "what are your hours?")
    assert "Mon-Sat 8am-6pm" in hours.reply
    area = await send(agent, tenant, "do you cover Round Rock?")
    assert "Round Rock" in area.reply
    assert hours.status == "dry_run"


async def test_unknown_facts_are_not_invented():
    agent, _store, _admin, _admin_store = make_agent()
    tenant = shop()
    tenant = tenant.model_copy(
        update={"business": tenant.business.model_copy(update={"hours": ""})}
    )
    reply = await send(agent, tenant, "what are your hours?")
    assert "Mon-Sat" not in reply.reply
    assert "not have the shop hours recorded" in reply.reply
    price = await send(agent, tenant, "how much for a repair?")
    assert "cannot quote prices" in price.reply


async def test_per_sender_memory_is_separate():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    await send(agent, tenant, "my name is Dana", sender=OWNER)
    await send(agent, tenant, "my name is Lee", sender=OTHER)
    dana = await send(agent, tenant, "what is my name?", sender=OWNER)
    lee = await send(agent, tenant, "what is my name?", sender=OTHER)
    assert "Dana" in dana.reply and "Lee" not in dana.reply
    assert "Lee" in lee.reply and "Dana" not in lee.reply
    assert (await store.contact(tenant.id, OWNER)).facts["name"] == "Dana"
    assert (await store.contact(tenant.id, OTHER)).facts["name"] == "Lee"
    dana_thread = await store.timeline(tenant.id, OWNER, limit=50)
    assert all(event.phone == OWNER for event in dana_thread)


async def test_stop_then_silence_then_start():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    stopped = await send(agent, tenant, "STOP")
    assert stopped.opted_out and "opted out" in stopped.reply
    silent = await send(agent, tenant, "are you there?")
    assert silent.status == "opted_out" and silent.reply == ""
    again = await send(agent, tenant, "stop")
    assert again.reply == ""  # one confirmation only
    resumed = await send(agent, tenant, "START")
    assert "resumed" in resumed.reply.lower()
    back = await send(agent, tenant, "what are your hours?")
    assert back.status == "dry_run" and back.reply
    assert (await store.contact(tenant.id, OWNER)).opted_out is False


async def test_duplicate_event_id_gets_one_reply():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    first = await send(agent, tenant, "hello", event_id="dup-1")
    second = await send(agent, tenant, "hello", event_id="dup-1")
    assert first.reply and second.status == "duplicate" and second.reply == ""
    outbound = [
        event
        for event in await store.timeline(tenant.id, OWNER, limit=20)
        if event.payload.get("direction") == "outbound"
    ]
    assert len(outbound) == 1


async def test_same_sender_turns_serialize():
    store = InMemoryContactMemoryStore()
    model = SlowModel()
    agent = SmsChatAgent(settings(), store, model=model)
    tenant = shop()
    await asyncio.gather(
        *[
            agent.handle(
                tenant,
                sender=OWNER,
                text=f"message {index}",
                event_id=f"same-{index}",
                occurred_at=datetime.now(UTC),
            )
            for index in range(5)
        ]
    )
    assert model.max_active == 1


async def test_different_senders_run_in_parallel():
    store = InMemoryContactMemoryStore()
    model = SlowModel()
    agent = SmsChatAgent(settings(), store, model=model)
    tenant = shop()
    await asyncio.gather(
        *[
            agent.handle(
                tenant,
                sender=f"+1317555010{index}",
                text="hello",
                event_id=f"par-{index}",
                occurred_at=datetime.now(UTC),
            )
            for index in range(5)
        ]
    )
    assert model.max_active > 1


async def test_model_failure_uses_fallback_reply():
    store = InMemoryContactMemoryStore()
    agent = SmsChatAgent(settings(), store, model=BrokenModel())
    result = await send(agent, shop(), "hello")
    assert result.reply == FALLBACK_REPLY and result.status == "dry_run"


async def test_reply_is_capped_and_auto_reply_holds_without_sender():
    store = InMemoryContactMemoryStore()
    long_reply = "x " * 2000
    agent = SmsChatAgent(settings(sms_chat_max_reply_chars=120), store, model=SlowModel(reply=long_reply))
    result = await send(agent, shop(), "hello")
    assert len(result.reply) <= 120

    holding = SmsChatAgent(
        settings(sms_chat_auto_reply=True, sms_chat_dry_run=False), store, model=SlowModel()
    )
    held = await send(holding, shop(), "hello again")
    assert held.status == "held_configuration"


async def test_context_is_capped_and_flags_truncation():
    store = InMemoryContactMemoryStore()
    tenant = shop()
    for index in range(40):
        await store.add_event(
            tenant.id, OWNER, f"e{index}", "message", "sms",
            {"direction": "inbound", "text": "word " * 60},
            datetime.now(UTC),
        )
    contact = await store.contact(tenant.id, OWNER)
    context = build_chat_context(
        tenant, sender=OWNER, contact=contact,
        events=await store.timeline(tenant.id, OWNER, limit=40), max_chars=600,
    )
    assert context.truncated is True
    assert len(context.rendered) <= 700
    assert "shortened to fit" in context.rendered


def test_extract_facts_reads_name_and_address():
    facts = extract_facts("my name is Dana White and my address is 12 Oak St, Round Rock")
    assert facts["name"] == "Dana White"
    assert facts["service_address"].startswith("12 Oak St")


# -- admin memory service ---------------------------------------------------


async def test_admin_shop_edit_reaches_the_next_reply():
    agent, _store, admin, _admin_store = make_agent()
    tenant = shop()
    before = await send(agent, tenant, "what are your hours?", event_id="hours-before")
    assert "24/7" not in before.reply
    await admin.edit_shop(tenant.id, "hours", "24/7 emergency line", actor="mani")
    after = await send(agent, tenant, "what are your hours?", event_id="hours-after")
    assert "24/7 emergency line" in after.reply
    memory = await admin.shop_memory(tenant.id)
    assert memory.version == 1


async def test_admin_rejects_bad_input():
    _agent, _store, admin, _admin_store = make_agent()
    with pytest.raises(ValidationFailure):
        await admin.edit_shop("shop-a", "Bad Field!", "x")
    with pytest.raises(ValidationFailure):
        await admin.edit_shop("shop-a", "hours", "   ")
    with pytest.raises(ValidationFailure):
        await admin.edit_shop("shop-a", "hours", "x" * 501)
    with pytest.raises(ValidationFailure):
        await admin.delete_shop("shop-a", "never_set")


async def test_admin_conflict_detection():
    _agent, _store, admin, _admin_store = make_agent()
    await admin.edit_shop("shop-a", "hours", "8-5", expected_version=0)
    with pytest.raises(ConflictFailure):
        await admin.edit_shop("shop-a", "hours", "9-6", expected_version=0)
    assert (await admin.shop_memory("shop-a")).fields["hours"] == "8-5"


async def test_admin_rolls_back_when_the_log_write_fails():
    _agent, store, admin, admin_store = make_agent()
    await store.update_facts("shop-a", OWNER, {"name": "Dana"})
    admin_store.fail_log = True
    with pytest.raises(Exception):
        await admin.edit_contact_fact("shop-a", OWNER, "name", "Lee")
    assert (await store.contact("shop-a", OWNER)).facts["name"] == "Dana"


async def test_admin_edits_every_part_and_logs_it():
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()
    await store.update_facts(tenant.id, OWNER, {"name": "Dana", "gate_code": "1234"})
    request, _ = await store.ensure_request(
        tenant.id, OWNER, "AC not cooling", source="sms", external_id="req-1"
    )

    await admin.edit_shop(tenant.id, "notes", "Owner prefers texts before 9am", actor="mani")
    await admin.edit_contact_fact(tenant.id, OWNER, "name", "Dana White", actor="mani")
    await admin.delete_contact_fact(tenant.id, OWNER, "gate_code", actor="mani")
    await admin.set_opt_out(tenant.id, OWNER, True, actor="mani", note="asked by phone")
    await admin.edit_job(tenant.id, request.ref, "AC not cooling upstairs", actor="mani")
    await admin.hide_job(tenant.id, request.ref, actor="mani")
    await admin.set_paused(tenant.id, True, actor="mani")
    events = await store.timeline(tenant.id, OWNER, limit=10)
    await store.add_event(tenant.id, OWNER, "thread-1", "message", "sms",
                          {"direction": "inbound", "text": "hello"}, datetime.now(UTC))
    await admin.edit_thread_message(tenant.id, OWNER, "thread-1", "hello there", actor="mani")
    await admin.delete_thread_message(tenant.id, OWNER, "thread-1", actor="mani")

    contact = await store.contact(tenant.id, OWNER)
    assert contact.facts["name"] == "Dana White" and "gate_code" not in contact.facts
    assert contact.opted_out is True
    jobs = await store.requests(tenant.id, limit=10)
    assert jobs[0].status == "hidden"
    assert "upstairs" in jobs[0].description
    assert await store.is_paused(tenant.id) is True
    assert await store.timeline(tenant.id, OWNER, limit=10) == events

    log = await admin.changelog(tenant.id, limit=50)
    scopes = {record.scope for record in log}
    assert {"shop", "contact", "job", "thread", "settings"} <= scopes
    assert all(record.actor == "mani" for record in log)
    shop_entry = next(record for record in log if record.scope == "shop")
    assert shop_entry.old_value == "" and shop_entry.new_value.startswith("Owner prefers")


async def test_paused_shop_gets_no_replies_but_stop_still_works():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    await store.set_paused(tenant.id, True)
    quiet = await send(agent, tenant, "what are your hours?")
    assert quiet.status == "ignored" and quiet.reply == ""
    stop = await send(agent, tenant, "STOP")
    assert stop.opted_out is True


# -- admin routes -----------------------------------------------------------


def make_client(*, token: str | None = TOKEN):
    admin_context_module._HITS.clear()
    store = InMemoryContactMemoryStore()
    admin_store = InMemoryMemoryAdminStore()
    service = MemoryAdminService(store, admin_store)
    tenant = shop()
    app = FastAPI()
    app.state.settings = settings(owner_dashboard_token=token) if token else settings()
    app.state.tenants = InMemoryTenantRegistry([tenant])
    app.state.unified_sms_store = store
    app.state.sms_chat_admin = service
    app.include_router(admin_context_router)
    client = TestClient(app, follow_redirects=False)
    if token:
        client.cookies.set("admin_token", token)
    return client, service, store, tenant


def post(client, path: str, data: dict, *, origin: str = "http://testserver"):
    return client.post(path, data=data, headers={"origin": origin})


def test_page_404s_without_a_configured_token():
    client, *_ = make_client(token=None)
    assert client.get("/admin/context").status_code == 404


def test_page_403s_without_the_cookie():
    client, *_ = make_client()
    client.cookies.clear()
    assert client.get("/admin/context").status_code == 403


def test_page_renders_dark_and_escapes_values():
    client, service, store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "notes", "<script>alert(1)</script>"))
    response = client.get("/admin/context")
    assert response.status_code == 200
    body = response.text
    assert "#0e1116" in body  # dark theme
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>alert(1)</script>" not in body
    assert "Change log" in body and "Shop memory" in body


def test_writes_require_csrf_and_same_origin():
    client, service, store, tenant = make_client()
    no_csrf = post(client, "/admin/context/shop", {"tenant_id": tenant.id, "field": "hours",
                                                   "value": "8-5", "action": "set"})
    assert no_csrf.status_code == 403
    cross = post(
        client,
        "/admin/context/shop",
        {"tenant_id": tenant.id, "field": "hours", "value": "8-5", "action": "set",
         "csrf": _csrf(TOKEN)},
        origin="https://evil.example",
    )
    assert cross.status_code == 403
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}


def test_valid_post_saves_and_redirects():
    client, service, _store, tenant = make_client()
    response = post(
        client,
        "/admin/context/shop",
        {"tenant_id": tenant.id, "field": "hours", "value": "Mon-Sat 8-6",
         "action": "set", "csrf": _csrf(TOKEN), "version": "0", "note": "corrected"},
    )
    assert response.status_code == 303
    memory = asyncio.run(service.shop_memory(tenant.id))
    assert memory.fields["hours"] == "Mon-Sat 8-6"
    log = asyncio.run(service.changelog(tenant.id))
    assert log[0].note == "corrected" and log[0].new_value == "Mon-Sat 8-6"


def test_stale_version_is_refused_with_a_message():
    client, service, _store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "hours", "first"))
    response = post(
        client,
        "/admin/context/shop",
        {"tenant_id": tenant.id, "field": "hours", "value": "second", "action": "set",
         "csrf": _csrf(TOKEN), "version": "0"},
    )
    assert response.status_code == 303 and "err=" in response.headers["location"]
    assert asyncio.run(service.shop_memory(tenant.id)).fields["hours"] == "first"


def test_delete_requires_the_confirm_word():
    client, service, _store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "notes", "keep me"))
    refused = post(
        client,
        "/admin/context/shop",
        {"tenant_id": tenant.id, "field": "notes", "action": "delete",
         "csrf": _csrf(TOKEN), "version": "1"},
    )
    assert refused.status_code == 303 and "err=" in refused.headers["location"]
    assert asyncio.run(service.shop_memory(tenant.id)).fields["notes"] == "keep me"
    deleted = post(
        client,
        "/admin/context/shop",
        {"tenant_id": tenant.id, "field": "notes", "action": "delete",
         "csrf": _csrf(TOKEN), "version": "1", "confirm": "DELETE"},
    )
    assert deleted.status_code == 303 and "msg=" in deleted.headers["location"]
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}


def test_contact_and_settings_posts_apply():
    client, service, store, tenant = make_client()
    asyncio.run(store.update_facts(tenant.id, OWNER, {"name": "Dana"}))
    saved = post(
        client,
        "/admin/context/contact",
        {"tenant_id": tenant.id, "phone": OWNER, "field": "name", "value": "Dana White",
         "action": "set_fact", "csrf": _csrf(TOKEN)},
    )
    assert saved.status_code == 303
    assert asyncio.run(store.contact(tenant.id, OWNER)).facts["name"] == "Dana White"
    optout = post(
        client,
        "/admin/context/contact",
        {"tenant_id": tenant.id, "phone": OWNER, "action": "optout", "csrf": _csrf(TOKEN)},
    )
    assert optout.status_code == 303
    assert asyncio.run(store.contact(tenant.id, OWNER)).opted_out is True
    paused = post(
        client,
        "/admin/context/settings",
        {"tenant_id": tenant.id, "action": "pause", "csrf": _csrf(TOKEN)},
    )
    assert paused.status_code == 303
    assert asyncio.run(store.is_paused(tenant.id)) is True


def test_rate_limit_blocks_a_write_flood():
    client, _service, _store, tenant = make_client()
    payload = {"tenant_id": tenant.id, "field": "hours", "value": "8-5", "action": "set",
               "csrf": _csrf(TOKEN)}
    codes = [post(client, "/admin/context/shop", payload).status_code for _ in range(65)]
    assert 429 in codes
