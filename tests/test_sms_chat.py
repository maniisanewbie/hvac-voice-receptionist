"""Conversational SMS agent and admin memory editor. No network, no sends."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import admin_context as admin_context_module
from app.api.routes.admin_context import _csrf
from app.api.routes.admin_context import router as admin_context_router
from app.core.config import Settings
from app.sms_chat.agent import FALLBACK_REPLY, SmsChatAgent, extract_facts
from app.sms_chat.context import build_chat_context, shop_fields
from app.sms_chat.memory_admin import (
    ConflictFailure,
    InMemoryMemoryAdminStore,
    MemoryAdminError,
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
        sms_outbound_enabled=True,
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

    async def reply(self, context, message):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            return self.reply_text
        finally:
            self.active -= 1


class FixedModel:
    name = "fixed"

    def __init__(self, text: str) -> None:
        self.text = text

    async def reply(self, context, message):
        return self.text


class BrokenModel:
    name = "broken"

    async def reply(self, context, message):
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
    agent = SmsChatAgent(
        settings(sms_chat_max_reply_chars=120), store, model=SlowModel(reply=long_reply)
    )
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
            tenant.id,
            OWNER,
            f"e{index}",
            "message",
            "sms",
            {"direction": "inbound", "text": "word " * 60},
            datetime.now(UTC),
        )
    contact = await store.contact(tenant.id, OWNER)
    context = build_chat_context(
        tenant,
        sender=OWNER,
        contact=contact,
        events=await store.timeline(tenant.id, OWNER, limit=40),
        max_chars=600,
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
    with pytest.raises(MemoryAdminError):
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
    await store.add_event(
        tenant.id,
        OWNER,
        "thread-1",
        "message",
        "sms",
        {"direction": "inbound", "text": "hello"},
        datetime.now(UTC),
    )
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
    client, service, _store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "notes", "<script>alert(1)</script>"))
    response = client.get("/admin/context")
    assert response.status_code == 200
    body = response.text
    assert "#0e1116" in body  # dark theme
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>alert(1)</script>" not in body
    assert "Shop memory" in body


def test_writes_require_the_form_token():
    client, service, _store, tenant = make_client()
    no_csrf = post(
        client,
        "/admin/context/shop",
        {"tenant_id": tenant.id, "field": "hours", "value": "8-5", "action": "set"},
    )
    assert no_csrf.status_code == 403
    forged = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "hours",
            "value": "8-5",
            "action": "set",
            "csrf": "0.deadbeefdeadbeefdeadbeef",
        },
        origin="https://evil.example",
    )
    assert forged.status_code == 403
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}


def test_a_mismatched_origin_is_recorded_not_refused():
    """The ingress rewrites Host and X-Forwarded-Host, so this cannot refuse.

    A cross-site write is stopped by the SameSite=strict session cookie and by
    the form token being an HMAC of that session; the origin header is logged.
    """
    client, service, _store, tenant = make_client()
    cross = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "hours",
            "value": "8-5",
            "action": "set",
            "csrf": _csrf(TOKEN),
        },
        origin="https://evil.example",
    )
    assert cross.status_code == 303
    assert asyncio.run(service.shop_memory(tenant.id)).fields["hours"] == "8-5"


def test_valid_post_saves_and_redirects():
    client, service, _store, tenant = make_client()
    response = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "hours",
            "value": "Mon-Sat 8-6",
            "action": "set",
            "csrf": _csrf(TOKEN),
            "version": "0",
            "note": "corrected",
        },
    )
    assert response.status_code == 303
    memory = asyncio.run(service.shop_memory(tenant.id))
    assert memory.fields["hours"] == "Mon-Sat 8-6"
    log = asyncio.run(service.changelog(tenant.id))
    assert log[0].note == "corrected" and log[0].new_value == "Mon-Sat 8-6"


def test_context_form_lists_every_placeholder_with_the_profile_default():
    client, _service, _store, tenant = make_client()
    body = client.get("/admin/context").text
    assert "the context the assistant speaks" in body
    for label in (
        "Business name",
        "Service area",
        "Hours",
        "Timezone",
        "Services offered",
        "Greeting",
        "Extra instructions",
    ):
        assert label in body
    assert tenant.business.name in body
    assert str(tenant.business.timezone) in body
    assert "from the shop profile" in body
    assert 'value="reset"' not in body


def test_saving_a_placeholder_overrides_the_profile_and_reaches_the_model():
    client, service, _store, tenant = make_client()
    saved = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "greeting",
            "value": "Hi, ServiceRing here, how can we help?",
            "action": "set",
            "csrf": _csrf(TOKEN),
            "version": "0",
            "note": "shorter greeting",
        },
    )
    assert saved.status_code == 303
    memory = asyncio.run(service.shop_memory(tenant.id))
    assert memory.fields["greeting"] == "Hi, ServiceRing here, how can we help?"
    fields = shop_fields(tenant, memory.fields)
    assert fields["greeting"] == "Hi, ServiceRing here, how can we help?"
    assert fields["name"] == tenant.business.name
    body = client.get("/admin/context").text
    assert "set here" in body and "Reset to default" in body
    entry = asyncio.run(service.changelog(tenant.id))[0]
    assert entry.field == "greeting" and entry.note == "shorter greeting"
    assert entry.old_value == "" and entry.new_value.startswith("Hi, ServiceRing here")


def test_reset_removes_the_override_without_typing_delete_and_is_logged():
    client, service, _store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "instructions", "Always mention the service fee."))
    memory = asyncio.run(service.shop_memory(tenant.id))
    reset = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "instructions",
            "action": "reset",
            "csrf": _csrf(TOKEN),
            "version": str(memory.version),
            "note": "back to profile",
        },
    )
    assert reset.status_code == 303
    assert "err=" not in reset.headers["location"]
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}
    assert "instructions" not in shop_fields(tenant, {})
    log = asyncio.run(service.changelog(tenant.id))
    assert [item.action for item in log[:2]] == ["delete", "set"]
    assert log[0].old_value == "Always mention the service fee." and log[0].new_value == ""


def test_stale_version_is_refused_with_a_message():
    client, service, _store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "hours", "first"))
    response = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "hours",
            "value": "second",
            "action": "set",
            "csrf": _csrf(TOKEN),
            "version": "0",
        },
    )
    assert response.status_code == 303 and "err=" in response.headers["location"]
    assert asyncio.run(service.shop_memory(tenant.id)).fields["hours"] == "first"


def test_delete_requires_the_confirm_word():
    client, service, _store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "notes", "keep me"))
    refused = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "notes",
            "action": "delete",
            "csrf": _csrf(TOKEN),
            "version": "1",
        },
    )
    assert refused.status_code == 303 and "err=" in refused.headers["location"]
    assert asyncio.run(service.shop_memory(tenant.id)).fields["notes"] == "keep me"
    deleted = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "notes",
            "action": "delete",
            "csrf": _csrf(TOKEN),
            "version": "1",
            "confirm": "DELETE",
        },
    )
    assert deleted.status_code == 303 and "msg=" in deleted.headers["location"]
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}


def test_contact_and_settings_posts_apply():
    client, _service, store, tenant = make_client()
    asyncio.run(store.update_facts(tenant.id, OWNER, {"name": "Dana"}))
    saved = post(
        client,
        "/admin/context/contact",
        {
            "tenant_id": tenant.id,
            "phone": OWNER,
            "field": "name",
            "value": "Dana White",
            "action": "set_fact",
            "csrf": _csrf(TOKEN),
        },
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
    payload = {
        "tenant_id": tenant.id,
        "field": "hours",
        "value": "8-5",
        "action": "set",
        "csrf": _csrf(TOKEN),
    }
    codes = [post(client, "/admin/context/shop", payload).status_code for _ in range(65)]
    assert 429 in codes


# -- researched behaviour: consent, help, rate limit, escalation -------------


async def test_help_reply_and_consent_ledger():
    from app.sms_chat.consent import InMemoryConsentStore

    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    agent = SmsChatAgent(settings(), store, model=OfflineChatModel(), consent=consent)
    tenant = shop()
    help_reply = await send(agent, tenant, "HELP")
    assert "STOP to opt out" in help_reply.reply
    await send(agent, tenant, "STOP")
    await send(agent, tenant, "START")
    record = await consent.get(tenant.id, OWNER)
    assert record is not None and record.opted_out is False
    events = [item["event"] for item in record.history]
    assert events == ["help", "stop", "start"]


async def test_escalation_gets_fixed_reply_without_the_model():
    store = InMemoryContactMemoryStore()
    model = SlowModel(reply="SHOULD NOT BE USED")
    agent = SmsChatAgent(settings(), store, model=model)
    result = await send(agent, shop(), "I was overcharged, I want a refund")
    # The reply may not claim the shop was told: nothing pages the owner, so it says
    # what actually happened and routes anything urgent to a phone call.
    assert "saved this to the shop's messages" in result.reply.lower()
    assert "passed this to the shop" not in result.reply.lower()
    assert model.max_active == 0


async def test_per_sender_rate_limit_stops_a_flood():
    store = InMemoryContactMemoryStore()
    agent = SmsChatAgent(settings(), store, model=OfflineChatModel())
    tenant = shop()
    replies = 0
    for index in range(15):
        result = await send(agent, tenant, "hello", event_id=f"flood-{index}")
        replies += 1 if result.reply else 0
    assert replies == 12  # twelve answered, then the limit stops the flood


async def test_delivery_receipt_updates_the_outbound_row():
    store = InMemoryContactMemoryStore()
    agent = SmsChatAgent(settings(), store, model=OfflineChatModel())
    tenant = shop()
    await send(agent, tenant, "hello", event_id="receipt-1")
    events = await store.timeline(tenant.id, OWNER, limit=10)
    outbound = next(item for item in events if item.payload.get("direction") == "outbound")
    await store.apply_receipt(tenant.id, outbound.payload.get("provider_id", ""), "delivered")
    assert await store.apply_receipt(tenant.id, "nope", "delivered") is False


async def test_purge_removes_every_copy():
    from app.sms_chat.consent import InMemoryConsentStore

    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    admin_store = InMemoryMemoryAdminStore()
    admin = MemoryAdminService(store, admin_store, consent)
    agent = SmsChatAgent(settings(), store, model=OfflineChatModel(), consent=consent)
    tenant = shop()
    await send(agent, tenant, "my name is Dana", event_id="purge-1")
    await send(agent, tenant, "STOP", event_id="purge-2")
    await admin.edit_contact_fact(tenant.id, OWNER, "name", "Dana", actor="mani")
    removed = await admin.purge_contact(tenant.id, OWNER, actor="mani", note="asked to delete")
    assert removed["facts"] >= 1 and removed["messages"] >= 1 and removed["consent"] == 1
    contact = await store.contact(tenant.id, OWNER)
    assert contact is None or contact.facts == {}
    assert await store.timeline(tenant.id, OWNER, limit=10) == []
    assert await consent.get(tenant.id, OWNER) is None
    log = await admin.changelog(tenant.id, limit=50)
    assert [item.field for item in log] == ["purge"]


def test_stale_form_token_is_refused():
    client, service, _store, tenant = make_client()
    stale = _csrf(TOKEN, int(__import__("time").time()) - 3600)
    response = post(
        client,
        "/admin/context/shop",
        {"tenant_id": tenant.id, "field": "hours", "value": "8-5", "action": "set", "csrf": stale},
    )
    assert response.status_code == 403
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}


def test_purge_route_requires_confirm():
    client, _service, store, tenant = make_client()
    asyncio.run(store.update_facts(tenant.id, OWNER, {"name": "Dana"}))
    refused = post(
        client,
        "/admin/context/purge",
        {"tenant_id": tenant.id, "phone": OWNER, "csrf": _csrf(TOKEN)},
    )
    assert refused.status_code == 303 and "err=" in refused.headers["location"]
    assert asyncio.run(store.contact(tenant.id, OWNER)).facts["name"] == "Dana"
    done = post(
        client,
        "/admin/context/purge",
        {"tenant_id": tenant.id, "phone": OWNER, "csrf": _csrf(TOKEN), "confirm": "DELETE"},
    )
    assert done.status_code == 303 and "msg=" in done.headers["location"]


def _client_with_consent():
    from app.sms_chat.consent import InMemoryConsentStore

    admin_context_module._HITS.clear()
    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    service = MemoryAdminService(store, InMemoryMemoryAdminStore(), consent)
    tenant = shop()
    app = FastAPI()
    app.state.settings = settings(owner_dashboard_token=TOKEN)
    app.state.tenants = InMemoryTenantRegistry([tenant])
    app.state.unified_sms_store = store
    app.state.sms_chat_admin = service
    app.state.sms_chat_consent = consent
    app.include_router(admin_context_router)
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("admin_token", TOKEN)
    return client, service, store, consent, tenant


def _message(response) -> str:
    from urllib.parse import parse_qs, urlsplit

    query = parse_qs(urlsplit(response.headers["location"]).query)
    return (query.get("msg") or query.get("err") or [""])[0]


def test_the_purge_control_says_it_clears_memory_not_the_client():
    client, _service, _store, consent, tenant = _client_with_consent()
    asyncio.run(consent.record_opt_in(tenant.id, OWNER, source="sms", wording="HELP/STOP"))
    page = client.get("/admin/context")
    assert "Clear saved memory" in page.text
    assert "Delete client" not in page.text
    assert "not a full erasure" in page.text
    assert "Saved call reports, job requests" in page.text
    assert "not the separate outbound SMS log" in page.text
    assert "any pending outbound draft" in page.text


def test_the_purge_result_names_what_it_cleared_and_what_it_left():
    client, _service, store, consent, tenant = _client_with_consent()
    asyncio.run(store.update_facts(tenant.id, OWNER, {"name": "Dana"}))
    asyncio.run(consent.record_opt_in(tenant.id, OWNER, source="sms", wording="HELP/STOP"))
    response = post(
        client,
        "/admin/context/purge",
        {"tenant_id": tenant.id, "phone": OWNER, "csrf": _csrf(TOKEN), "confirm": "DELETE"},
    )
    message = _message(response)
    assert message.startswith(f"Cleared saved client memory for {OWNER}")
    assert "Its consent row was removed." in message
    assert "the stored conversational memory, not the separate outbound SMS log" in message
    assert "the outbound SMS log and each text's delivery status" in message
    assert "any pending outbound draft" in message
    assert "not a full erasure" in message
    assert "Delete" not in message.replace("DELETE", "")


def test_clearing_memory_keeps_the_outbound_text_the_shop_sent():
    client, _service, store, _consent, tenant = _client_with_consent()
    asyncio.run(
        store.claim_outbound(
            tenant.id, "customer:purge-check:1", OWNER, "we can come Thursday at nine", 1
        )
    )
    post(
        client,
        "/admin/context/purge",
        {"tenant_id": tenant.id, "phone": OWNER, "csrf": _csrf(TOKEN), "confirm": "DELETE"},
    )

    since = datetime.now(UTC) - timedelta(days=1)
    assert asyncio.run(store.customer_texts_since(tenant.id, since)) == 1
    assert asyncio.run(store.timeline(tenant.id, OWNER)) == []


def test_clearing_memory_keeps_a_pending_outbound_draft():
    client, _service, store, _consent, tenant = _client_with_consent()
    draft = asyncio.run(store.create_draft(tenant.id, OWNER, "we can come Thursday at nine"))
    post(
        client,
        "/admin/context/purge",
        {"tenant_id": tenant.id, "phone": OWNER, "csrf": _csrf(TOKEN), "confirm": "DELETE"},
    )

    kept = asyncio.run(store.draft(tenant.id, draft.code))
    assert kept is not None and kept.body == "we can come Thursday at nine"


def test_without_a_consent_store_the_result_says_consent_was_not_checked():
    client, _service, store, _consent, tenant = _client_with_consent()
    app = client.app
    app.state.sms_chat_consent = None
    app.state.sms_chat_admin = MemoryAdminService(store, InMemoryMemoryAdminStore(), None)
    asyncio.run(store.update_facts(tenant.id, OWNER, {"name": "Dana"}))
    response = post(
        client,
        "/admin/context/purge",
        {"tenant_id": tenant.id, "phone": OWNER, "csrf": _csrf(TOKEN), "confirm": "DELETE"},
    )
    message = _message(response)
    assert "Consent was not checked" in message
    assert "no consent row was saved" not in message.casefold()
    assert "consent row was removed" not in message


def test_no_consent_row_is_reported_as_none_not_as_removed():
    client, _service, store, _consent, tenant = _client_with_consent()
    asyncio.run(store.update_facts(tenant.id, OWNER, {"name": "Dana"}))
    response = post(
        client,
        "/admin/context/purge",
        {"tenant_id": tenant.id, "phone": OWNER, "csrf": _csrf(TOKEN), "confirm": "DELETE"},
    )
    message = _message(response)
    assert "No consent row was saved for that number." in message
    assert "consent row was removed" not in message


def test_a_consent_row_that_survives_is_not_reported_as_removed():
    from app.sms_chat.consent import InMemoryConsentStore

    class _StubbornConsent(InMemoryConsentStore):
        async def purge(self, tenant_id: str, phone: str) -> None:
            return None

    admin_context_module._HITS.clear()
    store = InMemoryContactMemoryStore()
    consent = _StubbornConsent()
    service = MemoryAdminService(store, InMemoryMemoryAdminStore(), consent)
    tenant = shop()
    app = FastAPI()
    app.state.settings = settings(owner_dashboard_token=TOKEN)
    app.state.tenants = InMemoryTenantRegistry([tenant])
    app.state.unified_sms_store = store
    app.state.sms_chat_admin = service
    app.state.sms_chat_consent = consent
    app.include_router(admin_context_router)
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("admin_token", TOKEN)
    asyncio.run(consent.record_opt_in(tenant.id, OWNER, source="sms", wording="HELP/STOP"))
    response = post(
        client,
        "/admin/context/purge",
        {"tenant_id": tenant.id, "phone": OWNER, "csrf": _csrf(TOKEN), "confirm": "DELETE"},
    )
    message = _message(response)
    assert "could not be confirmed as removed" in message
    assert asyncio.run(consent.get(tenant.id, OWNER)) is not None


def test_a_message_pass_that_stops_early_says_messages_may_remain():
    class _StubbornStore(InMemoryContactMemoryStore):
        async def delete_event(self, tenant_id: str, event_id: str) -> bool:
            return False

    store = _StubbornStore()
    consent = None
    admin = MemoryAdminService(store, InMemoryMemoryAdminStore(), consent)
    tenant = shop()
    asyncio.run(
        store.add_event(
            tenant.id, OWNER, "stuck-1", "message", "sms", {"text": "hi"}, datetime.now(UTC)
        )
    )
    removed = asyncio.run(admin.purge_contact(tenant.id, OWNER, actor="mani"))
    assert removed["thread_clear"] == 0 and removed["messages"] == 0
    message = admin_context_module._purge_summary(OWNER, removed)
    assert "stopped before the thread was empty" in message
    assert "may still be saved" in message


def test_offline_dryrun_runs_without_network(capsys):
    from app.sms_chat import dryrun

    assert dryrun.main(["--demo"]) == 0
    out = capsys.readouterr().out
    assert "them: what are your hours?" in out
    assert "Mon-Sat 8am-6pm" in out
    assert "0 network calls" in out


# -- signed webhook ---------------------------------------------------------


def make_webhook_client(*, send=None, auto_reply=False):
    import base64
    import json as jsonlib
    import time as time_module

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from app.api.routes.sms_chat import router as sms_chat_router
    from app.sms_chat.consent import InMemoryConsentStore

    admin_context_module._HITS.clear()
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_b64 = base64.b64encode(public).decode()
    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    agent = SmsChatAgent(
        settings(sms_chat_auto_reply=auto_reply),
        store,
        model=OfflineChatModel(),
        consent=consent,
        send=send,
    )
    tenant = shop()
    app = FastAPI()
    app.state.settings = settings(
        sms_chat_enabled=True,
        unified_sms_public_key=public_b64,
        sms_chat_auto_reply=auto_reply,
    )
    app.state.tenants = InMemoryTenantRegistry([tenant])
    app.state.unified_sms_store = store
    app.state.sms_chat_agent = agent
    app.state.sms_chat_consent = consent
    app.include_router(sms_chat_router)
    client = TestClient(app)

    def signed(event: dict) -> dict:
        raw = jsonlib.dumps(event).encode()
        stamp = str(int(time_module.time()))
        signature = key.sign(stamp.encode() + b"|" + raw)
        return {
            "content": raw,
            "headers": {
                "telnyx-signature-ed25519": base64.b64encode(signature).decode(),
                "telnyx-timestamp": stamp,
                "content-type": "application/json",
            },
        }

    return client, store, tenant, signed


def inbound_event(event_id: str = "wh-1", text: str = "hello") -> dict:
    return {
        "data": {
            "id": event_id,
            "event_type": "message.received",
            "occurred_at": "2026-12-09T15:00:00.000Z",
            "payload": {
                "id": "msg-" + event_id,
                "direction": "inbound",
                "type": "SMS",
                "from": {"phone_number": OWNER},
                "to": [{"phone_number": SHOP_NUMBER}],
                "text": text,
                "messaging_profile_id": "profile-a",
            },
        }
    }


def test_webhook_verifies_and_acks_then_queues():
    client, store, tenant, signed = make_webhook_client()
    request = signed(inbound_event())
    response = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert response.status_code == 200 and response.json().get("queued") is True
    stored = asyncio.run(store.timeline(tenant.id, OWNER, limit=5))
    inbound = [item for item in stored if item.payload.get("direction") == "inbound"]
    assert inbound and inbound[0].payload["text"] == "hello"
    outbound = [item for item in stored if item.payload.get("direction") == "outbound"]
    assert outbound, "the background task should have answered from the stored row"
    again = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert again.json().get("duplicate") is True


def test_webhook_rejects_a_bad_signature():
    client, _store, _tenant, signed = make_webhook_client()
    request = signed(inbound_event())
    request["headers"]["telnyx-signature-ed25519"] = "AAAA"
    response = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert response.status_code == 403


def test_webhook_accepts_a_delivery_receipt():
    client, _store, _tenant, signed = make_webhook_client()
    event = {
        "data": {
            "id": "dr-1",
            "event_type": "message.delivered",
            "payload": {
                "id": "provider-msg-1",
                "to": [{"phone_number": SHOP_NUMBER}],
            },
        }
    }
    request = signed(event)
    response = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert response.status_code == 200 and response.json()["ok"] is True


# -- review pass: compliance keywords, admin headers, proxy-aware limits -----


@pytest.mark.parametrize("word", ["Stop!", "stop.", "  STOP  ", "Unsubscribe!", "opt-out."])
async def test_stop_keyword_survives_punctuation(word):
    store = InMemoryContactMemoryStore()
    agent = SmsChatAgent(settings(), store, model=OfflineChatModel())
    tenant = shop()
    result = await send(agent, tenant, word, event_id=f"stop-{word.strip()}")
    assert result.opted_out is True
    contact = await store.contact(tenant.id, OWNER)
    assert contact is not None and contact.opted_out is True
    after = await send(agent, tenant, "are you open tomorrow?", event_id=f"after-{word.strip()}")
    assert after.status == "opted_out" and not after.reply


async def test_start_keyword_survives_punctuation():
    store = InMemoryContactMemoryStore()
    agent = SmsChatAgent(settings(), store, model=OfflineChatModel())
    tenant = shop()
    await send(agent, tenant, "STOP", event_id="stop-1")
    back = await send(agent, tenant, "Start!", event_id="start-1")
    assert back.opted_out is False and back.reply
    contact = await store.contact(tenant.id, OWNER)
    assert contact is not None and contact.opted_out is False


async def test_help_reports_the_real_delivery_status():
    store = InMemoryContactMemoryStore()
    sent: list[str] = []

    async def fake_send(tenant, phone, reply, key):
        sent.append(reply)
        return "accepted"

    agent = SmsChatAgent(
        settings(sms_chat_auto_reply=True, sms_chat_dry_run=False),
        store,
        model=OfflineChatModel(),
        send=fake_send,
    )
    result = await send(agent, shop(), "help", event_id="help-send-1")
    assert result.status == "replied" and result.reply in sent


def test_admin_page_sends_hardening_headers():
    client, *_ = make_client()
    response = client.get("/admin/context")
    assert response.status_code == 200
    headers = {key.lower(): value for key, value in response.headers.items()}
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert "default-src 'none'" in headers["content-security-policy"]
    body = response.text
    assert "<script" not in body.lower()
    assert "onchange" not in body.lower()
    assert "javascript:" not in body.lower()


def test_write_limit_is_keyed_by_the_ingress_client_address():
    client, _service, _store, tenant = make_client()
    payload = {
        "tenant_id": tenant.id,
        "field": "hours",
        "value": "8-5",
        "action": "set",
        "csrf": _csrf(TOKEN),
    }
    flooded = [
        client.post(
            "/admin/context/shop",
            data=payload,
            headers={"origin": "http://testserver", "x-forwarded-for": "203.0.113.9"},
        ).status_code
        for _ in range(65)
    ]
    assert 429 in flooded
    other = client.post(
        "/admin/context/shop",
        data=payload,
        headers={"origin": "http://testserver", "x-forwarded-for": "198.51.100.4"},
    )
    assert other.status_code == 303


def test_admin_error_responses_carry_the_hardening_headers():
    """A refused request is still rendered by a browser, so it needs the headers too."""
    from app.main import create_app

    app = create_app()
    app.state.settings = settings(owner_dashboard_token=TOKEN)
    app.state.tenants = InMemoryTenantRegistry([shop()])
    app.state.sms_chat_admin = MemoryAdminService(
        InMemoryContactMemoryStore(), InMemoryMemoryAdminStore()
    )
    client = TestClient(app)
    refused = client.get("/admin/context")
    assert refused.status_code in {403, 404, 503}
    headers = {key.lower(): value for key, value in refused.headers.items()}
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("x-content-type-options") == "nosniff"
    assert "frame-ancestors 'none'" in headers.get("content-security-policy", "")


# -- review pass: unlogged changes are undone, old values are logged ---------


async def test_opt_out_is_undone_when_the_log_write_fails():
    _agent, store, admin, admin_store = make_agent()
    await store.upsert_contact("shop-a", OWNER, "customer")
    admin_store.fail_log = True
    with pytest.raises(MemoryAdminError):
        await admin.set_opt_out("shop-a", OWNER, True, actor="mani")
    contact = await store.contact("shop-a", OWNER)
    assert contact is not None and contact.opted_out is False


async def test_pause_is_undone_when_the_log_write_fails():
    _agent, store, admin, admin_store = make_agent()
    admin_store.fail_log = True
    with pytest.raises(MemoryAdminError):
        await admin.set_paused("shop-a", True, actor="mani")
    assert await store.is_paused("shop-a") is False


async def test_job_edit_is_undone_and_logs_the_old_description():
    _agent, store, admin, admin_store = make_agent()
    tenant = shop()
    request, _ = await store.ensure_request(
        tenant.id, OWNER, "AC not cooling", source="sms", external_id="req-2"
    )
    await admin.edit_job(tenant.id, request.ref, "AC not cooling upstairs", actor="mani")
    log = await admin.changelog(tenant.id, limit=10)
    entry = next(record for record in log if record.scope == "job")
    assert entry.old_value == "AC not cooling"
    assert entry.new_value == "AC not cooling upstairs"

    admin_store.fail_log = True
    with pytest.raises(MemoryAdminError):
        await admin.edit_job(tenant.id, request.ref, "someone else wrote this", actor="mani")
    jobs = await store.requests(tenant.id, limit=10)
    assert jobs[0].description == "AC not cooling upstairs"


async def test_thread_edit_logs_the_old_text_and_rolls_back():
    _agent, store, admin, admin_store = make_agent()
    tenant = shop()
    await store.add_event(
        tenant.id,
        OWNER,
        "thread-9",
        "message",
        "sms",
        {"direction": "inbound", "text": "my boiler leaks"},
        datetime.now(UTC),
    )
    await admin.edit_thread_message(tenant.id, OWNER, "thread-9", "boiler leak", actor="mani")
    log = await admin.changelog(tenant.id, limit=10)
    entry = next(record for record in log if record.scope == "thread")
    assert entry.old_value == "my boiler leaks" and entry.new_value == "boiler leak"

    admin_store.fail_log = True
    with pytest.raises(MemoryAdminError):
        await admin.edit_thread_message(tenant.id, OWNER, "thread-9", "wrong text", actor="mani")
    events = await store.timeline(tenant.id, OWNER, limit=10)
    assert [event.payload.get("text") for event in events] == ["boiler leak"]


async def test_consent_history_keeps_the_first_event_and_the_newest():
    from app.sms_chat.consent import HISTORY_LIMIT, InMemoryConsentStore

    store = InMemoryConsentStore()
    await store.record_opt_in("shop-a", OWNER, source="web form", wording="Text me about my job")
    for index in range(HISTORY_LIMIT + 60):
        await store.record("shop-a", OWNER, "help" if index % 2 else "stop")
    record = await store.get("shop-a", OWNER)
    assert record is not None
    assert len(record.history) == HISTORY_LIMIT
    assert record.history[0]["event"] == "opt_in"
    assert record.history[-1]["event"] == "help"
    assert record.opt_in_source == "web form" and record.opt_in_at is not None


# -- adversarial webhook payloads -------------------------------------------


def test_webhook_rejects_an_oversized_body():
    client, store, tenant, signed = make_webhook_client()
    request = signed(inbound_event(text="x" * 20000))
    response = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert response.status_code == 413
    assert asyncio.run(store.timeline(tenant.id, OWNER, limit=5)) == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda event: event["data"].pop("id"),
        lambda event: event["data"].__setitem__("id", ""),
        lambda event: event["data"].__setitem__("id", "x" * 200),
        lambda event: event["data"].pop("payload"),
        lambda event: event["data"].pop("event_type"),
    ],
)
def test_webhook_rejects_malformed_envelopes(mutate):
    client, store, tenant, signed = make_webhook_client()
    event = inbound_event("bad-1")
    mutate(event)
    request = signed(event)
    response = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert response.status_code in {400, 422}
    assert asyncio.run(store.timeline(tenant.id, OWNER, limit=5)) == []


def test_webhook_ignores_outbound_and_non_sms_payloads():
    client, store, tenant, signed = make_webhook_client()
    outbound = inbound_event("out-1")
    outbound["data"]["payload"]["direction"] = "outbound"
    request = signed(outbound)
    assert client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    ).json() == {"ok": True}

    mms = inbound_event("mms-1")
    mms["data"]["payload"]["type"] = "MMS"
    request = signed(mms)
    assert client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    ).json() == {"ok": True}
    assert asyncio.run(store.timeline(tenant.id, OWNER, limit=5)) == []


def test_webhook_ignores_a_number_belonging_to_no_shop():
    client, store, tenant, signed = make_webhook_client()
    event = inbound_event("other-1")
    event["data"]["payload"]["to"] = [{"phone_number": "+18885559999"}]
    request = signed(event)
    assert client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    ).json() == {"ok": True}
    assert asyncio.run(store.timeline(tenant.id, OWNER, limit=5)) == []


def test_webhook_ignores_a_wrong_messaging_profile():
    client, store, tenant, signed = make_webhook_client()
    event = inbound_event("profile-1")
    event["data"]["payload"]["messaging_profile_id"] = "someone-elses-profile"
    request = signed(event)
    assert client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    ).json() == {"ok": True}
    assert asyncio.run(store.timeline(tenant.id, OWNER, limit=5)) == []


def test_webhook_replay_stores_one_row_and_queues_once():
    client, store, tenant, signed = make_webhook_client()
    request = signed(inbound_event("replay-1"))
    first = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    second = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert first.json().get("queued") is True
    assert second.json().get("duplicate") is True
    inbound = [
        event
        for event in asyncio.run(store.timeline(tenant.id, OWNER, limit=20))
        if event.payload.get("direction") == "inbound"
    ]
    assert len(inbound) == 1


def test_receipt_for_an_unknown_message_is_accepted_quietly():
    client, _store, _tenant, signed = make_webhook_client()
    receipt = {
        "data": {
            "id": "rcpt-1",
            "event_type": "message.delivered",
            "payload": {
                "id": "provider-id-that-does-not-exist",
                "to": [{"phone_number": OWNER}],
            },
        }
    }
    request = signed(receipt)
    response = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert response.status_code == 200 and response.json() == {"ok": True}


def test_resubscribing_a_contact_needs_its_own_typed_confirmation():
    client, _service, store, tenant = make_client()
    asyncio.run(store.upsert_contact(tenant.id, OWNER, "customer"))
    asyncio.run(store.set_opted_out(tenant.id, OWNER, True))
    base = {
        "tenant_id": tenant.id,
        "phone": OWNER,
        "action": "subscribe",
        "csrf": _csrf(TOKEN),
    }
    refused = post(client, "/admin/context/contact", base)
    assert refused.status_code == 303 and "err=" in refused.headers["location"]
    assert asyncio.run(store.contact(tenant.id, OWNER)).opted_out is True

    allowed = post(client, "/admin/context/contact", {**base, "confirm": "subscribe"})
    assert allowed.status_code == 303 and "msg=" in allowed.headers["location"]
    assert asyncio.run(store.contact(tenant.id, OWNER)).opted_out is False


def test_opting_someone_out_needs_no_confirmation():
    client, _service, store, tenant = make_client()
    asyncio.run(store.upsert_contact(tenant.id, OWNER, "customer"))
    response = post(
        client,
        "/admin/context/contact",
        {"tenant_id": tenant.id, "phone": OWNER, "action": "optout", "csrf": _csrf(TOKEN)},
    )
    assert response.status_code == 303 and "msg=" in response.headers["location"]
    assert asyncio.run(store.contact(tenant.id, OWNER)).opted_out is True


# -- hostile pass over the admin page ---------------------------------------

XSS = '<img src=x onerror="alert(1)">'


def test_every_editable_field_is_escaped_on_the_page():
    client, service, store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "notes", XSS, actor="admin", note=XSS))
    asyncio.run(store.upsert_contact(tenant.id, OWNER, "customer"))
    asyncio.run(service.edit_contact_fact(tenant.id, OWNER, "name", XSS, actor="admin", note=XSS))
    asyncio.run(
        store.add_event(
            tenant.id, OWNER, "xss-1", "message", "sms",
            {"direction": "inbound", "text": XSS}, datetime.now(UTC),
        )
    )
    asyncio.run(
        service.edit_thread_message(tenant.id, OWNER, "xss-1", XSS, actor="admin", note=XSS)
    )
    request, _ = asyncio.run(
        store.ensure_request(
            tenant.id, OWNER, "AC not cooling", source="sms", external_id="xss-req"
        )
    )
    asyncio.run(service.edit_job(tenant.id, request.ref, XSS, actor="admin", note=XSS))

    body = client.get("/admin/context").text
    assert XSS not in body
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in body
    assert "<img" not in body.lower()


def test_a_wrong_form_token_is_refused_and_changes_nothing():
    client, service, _store, tenant = make_client()
    response = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": tenant.id,
            "field": "hours",
            "value": "8-5",
            "action": "set",
            "csrf": "123.abc",
        },
    )
    assert response.status_code == 403
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}


def test_an_expired_form_token_is_refused():
    client, service, _store, tenant = make_client()
    import time as time_module

    stale = _csrf(TOKEN, int(time_module.time()) - 4000)
    response = post(
        client,
        "/admin/context/shop",
        {"tenant_id": tenant.id, "field": "hours", "value": "8-5", "action": "set", "csrf": stale},
    )
    assert response.status_code == 403
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}


def test_read_limit_is_enforced_at_the_edge():
    client, *_ = make_client()
    limit = admin_context_module.READ_LIMIT
    codes = [client.get("/admin/context").status_code for _ in range(limit + 2)]
    assert codes[:limit] == [200] * limit
    assert codes[-1] == 429


def test_a_post_for_an_unknown_shop_is_refused():
    client, service, _store, tenant = make_client()
    response = post(
        client,
        "/admin/context/shop",
        {
            "tenant_id": "some-other-shop",
            "field": "hours",
            "value": "8-5",
            "action": "set",
            "csrf": _csrf(TOKEN),
        },
    )
    assert response.status_code == 404
    assert asyncio.run(service.shop_memory(tenant.id)).fields == {}


def test_the_subscribe_confirmation_box_only_appears_when_it_is_needed():
    client, _service, store, tenant = make_client()
    asyncio.run(store.upsert_contact(tenant.id, OWNER, "customer"))
    subscribed = client.get("/admin/context").text
    assert "type SUBSCRIBE to re-subscribe" not in subscribed

    asyncio.run(store.set_opted_out(tenant.id, OWNER, True))
    opted_out = client.get("/admin/context").text
    assert "type SUBSCRIBE to re-subscribe" in opted_out
    assert "Mark subscribed" in opted_out


# -- concurrency: admin edits and replies on the same thread ----------------


async def test_admin_edit_during_a_reply_keeps_both():
    store = InMemoryContactMemoryStore()
    admin = MemoryAdminService(store, InMemoryMemoryAdminStore())
    agent = SmsChatAgent(settings(), store, model=SlowModel(delay=0.05), memory_admin=admin)
    tenant = shop()
    reply = asyncio.create_task(
        agent.handle(
            tenant,
            sender=OWNER,
            text="what are your hours?",
            event_id="concurrent-1",
            occurred_at=datetime.now(UTC),
        )
    )
    await asyncio.sleep(0.01)
    await admin.edit_contact_fact(tenant.id, OWNER, "name", "Dana", actor="mani")
    result = await reply
    assert result.reply == "ok"
    contact = await store.contact(tenant.id, OWNER)
    assert contact is not None and contact.facts.get("name") == "Dana"
    outbound = [
        event
        for event in await store.timeline(tenant.id, OWNER, limit=20)
        if event.payload.get("direction") == "outbound"
    ]
    assert len(outbound) == 1


async def test_pausing_during_a_reply_lets_it_finish_and_stops_the_next():
    store = InMemoryContactMemoryStore()
    admin = MemoryAdminService(store, InMemoryMemoryAdminStore())
    agent = SmsChatAgent(settings(), store, model=SlowModel(delay=0.05), memory_admin=admin)
    tenant = shop()
    in_flight = asyncio.create_task(
        agent.handle(
            tenant,
            sender=OWNER,
            text="first",
            event_id="pause-race-1",
            occurred_at=datetime.now(UTC),
        )
    )
    await asyncio.sleep(0.01)
    await admin.set_paused(tenant.id, True, actor="mani")
    first = await in_flight
    assert first.reply == "ok"

    second = await send(agent, tenant, "second", event_id="pause-race-2")
    assert second.status == "ignored" and not second.reply


async def test_two_shops_with_the_same_caller_number_keep_separate_memory():
    store = InMemoryContactMemoryStore()
    agent = SmsChatAgent(settings(), store, model=OfflineChatModel())
    first = shop("shop-a")
    second = shop("shop-b")
    await send(agent, first, "my name is Dana", event_id="iso-1")
    await send(agent, second, "my name is Lee", event_id="iso-2")
    a = await store.contact(first.id, OWNER)
    b = await store.contact(second.id, OWNER)
    assert a.facts["name"] == "Dana"
    assert b.facts["name"] == "Lee"
    assert len(await store.timeline(first.id, OWNER, limit=10)) == 2
    assert len(await store.timeline(second.id, OWNER, limit=10)) == 2


# -- same-origin check behind the ingress -----------------------------------


def test_a_proxied_form_post_from_the_admin_is_accepted():
    """Host is the internal address; X-Forwarded-Host carries the public one."""
    client, service, _store, tenant = make_client()
    response = client.post(
        "/admin/context/shop",
        data={
            "tenant_id": tenant.id,
            "field": "hours",
            "value": "8-5",
            "action": "set",
            "csrf": _csrf(TOKEN),
        },
        headers={
            "origin": "https://shop.example.com",
            "host": "10.0.0.7:8000",
            "x-forwarded-host": "shop.example.com",
        },
    )
    assert response.status_code == 303
    assert asyncio.run(service.shop_memory(tenant.id)).fields["hours"] == "8-5"


def test_an_origin_with_a_port_matches_the_forwarded_host():
    from starlette.requests import Request

    from app.api.origin import same_origin

    scope = {
        "type": "http",
        "method": "POST",
        "headers": [
            (b"origin", b"https://shop.example.com:443"),
            (b"host", b"10.0.0.7:8000"),
            (b"x-forwarded-host", b"shop.example.com"),
        ],
    }
    assert same_origin(Request(scope)) is True


def test_the_public_host_counts_whichever_header_carries_it():
    from starlette.requests import Request

    from app.api.origin import same_origin

    def request_with(headers):
        return Request(
            {"type": "http", "method": "POST", "headers": [(k, v) for k, v in headers]}
        )

    public_in_forwarded = request_with(
        [
            (b"origin", b"https://shop.example.com"),
            (b"host", b"10.0.0.7:8000"),
            (b"x-forwarded-host", b"shop.example.com"),
        ]
    )
    public_in_host = request_with(
        [
            (b"origin", b"https://shop.example.com"),
            (b"host", b"shop.example.com"),
            (b"x-forwarded-host", b"servicering-hvac3--latest.internal:8000"),
        ]
    )
    foreign = request_with(
        [
            (b"origin", b"https://evil.example"),
            (b"host", b"shop.example.com"),
            (b"x-forwarded-host", b"shop.example.com"),
        ]
    )
    assert same_origin(public_in_forwarded) is True
    assert same_origin(public_in_host) is True
    assert same_origin(foreign) is False


def test_admin_edit_logs_the_real_old_value_outside_the_recent_window():
    """The old value comes from the item itself, not from a recent-page scan."""
    from app.sms_chat.memory_admin import InMemoryMemoryAdminStore, MemoryAdminService
    from app.unified_sms.store import InMemoryContactMemoryStore

    store = InMemoryContactMemoryStore()
    admin_store = InMemoryMemoryAdminStore()
    service = MemoryAdminService(store, admin_store)
    tenant_id = "demo"

    async def build():
        oldest = None
        for index in range(120):
            request, _created = await store.ensure_request(
                tenant_id,
                "+15550000001",
                f"job number {index}",
                source="sms",
                external_id=f"seed-{index}",
            )
            oldest = oldest or request
        await service.edit_job(tenant_id, oldest.ref, "edited job")
        await store.add_event(
            tenant_id,
            "+15550000001",
            "evt-old",
            "message",
            "sms",
            {"text": "the original text"},
        )
        for index in range(510):
            await store.add_event(
                tenant_id,
                "+15550000001",
                f"filler-{index}",
                "message",
                "sms",
                {"text": "filler"},
            )
        await service.edit_thread_message(
            tenant_id, "+15550000001", "evt-old", "rewritten text"
        )
        return await admin_store.changelog(tenant_id, limit=10)

    changes = asyncio.run(build())
    job = next(item for item in changes if item.scope == "job")
    thread = next(item for item in changes if item.scope == "thread")
    assert job.old_value == "job number 0"
    assert job.new_value == "edited job"
    assert thread.old_value == "the original text"
    assert thread.new_value == "rewritten text"


async def test_shop_edit_is_not_applied_when_the_log_write_fails():
    """A failed log write must leave the shop exactly as it was."""
    _agent, _store, admin, admin_store = make_agent()
    await admin.edit_shop("shop-a", "hours", "8-5", expected_version=0)
    admin_store.fail_log = True
    with pytest.raises(MemoryAdminError):
        await admin.edit_shop("shop-a", "hours", "9-6", expected_version=1)
    memory = await admin.shop_memory("shop-a")
    assert memory.fields["hours"] == "8-5"
    assert memory.version == 1


async def test_two_writers_on_the_same_shop_field_cannot_both_win():
    _agent, _store, admin, _admin_store = make_agent()
    await admin.edit_shop("shop-a", "hours", "8-5", expected_version=0)
    results = await asyncio.gather(
        admin.edit_shop("shop-a", "hours", "9-6", expected_version=1),
        admin.edit_shop("shop-a", "hours", "10-7", expected_version=1),
        return_exceptions=True,
    )
    wins = [item for item in results if not isinstance(item, BaseException)]
    losses = [item for item in results if isinstance(item, ConflictFailure)]
    assert len(wins) == 1 and len(losses) == 1
    memory = await admin.shop_memory("shop-a")
    assert memory.version == 2
    assert memory.fields["hours"] == wins[0].fields["hours"]


async def test_a_purge_logs_that_it_destroyed_the_consent_record():
    """The one row left after a purge has to say what else went with it."""
    from app.sms_chat.consent import InMemoryConsentStore

    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    admin_store = InMemoryMemoryAdminStore()
    admin = MemoryAdminService(store, admin_store, consent)
    agent = SmsChatAgent(settings(), store, model=OfflineChatModel(), consent=consent)
    tenant = shop()
    await send(agent, tenant, "my name is Dana", event_id="purge-log-1")
    await send(agent, tenant, "STOP", event_id="purge-log-2")
    await admin.purge_contact(tenant.id, OWNER, actor="mani", note="asked to delete")
    log = await admin.changelog(tenant.id, limit=5)
    assert log[0].field == "purge"
    assert "consent records 1" in log[0].old_value


async def test_a_hidden_job_is_not_offered_to_the_assistant():
    """The page promises hiding takes the job out of the AI's open jobs. It must."""
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()
    keep, _ = await store.ensure_request(
        tenant.id, OWNER, "AC not cooling", source="sms", external_id="open-1"
    )
    gone, _ = await store.ensure_request(
        tenant.id, "+13175550199", "old job, settled", source="sms", external_id="open-2"
    )
    await admin.hide_job(tenant.id, gone.ref)

    requests = await store.requests(tenant.id, limit=10)
    context = build_chat_context(tenant, sender=OWNER, requests=requests)
    refs = [job.ref for job in context.open_jobs]
    assert keep.ref in refs
    assert gone.ref not in refs


async def test_showing_a_hidden_job_again_puts_it_back_and_logs_it():
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()
    request, _ = await store.ensure_request(
        tenant.id, OWNER, "AC not cooling", source="sms", external_id="show-1"
    )
    await admin.hide_job(tenant.id, request.ref, actor="mani")
    await admin.unhide_job(tenant.id, request.ref, actor="mani", note="hid it by mistake")

    after = await store.request_by_ref(tenant.id, request.ref)
    assert after.status == "pending_staff_review"
    log = await admin.changelog(tenant.id, limit=3)
    assert log[0].field == "status"
    assert log[0].old_value == "hidden" and log[0].new_value == "pending_staff_review"


async def test_showing_a_hidden_job_rolls_back_when_the_log_write_fails():
    _agent, store, admin, admin_store = make_agent()
    tenant = shop()
    request, _ = await store.ensure_request(
        tenant.id, OWNER, "AC not cooling", source="sms", external_id="show-2"
    )
    await admin.hide_job(tenant.id, request.ref)
    admin_store.fail_log = True
    with pytest.raises(MemoryAdminError):
        await admin.unhide_job(tenant.id, request.ref)
    after = await store.request_by_ref(tenant.id, request.ref)
    assert after.status == "hidden"


async def test_hiding_a_job_puts_it_back_when_the_log_write_fails():
    _agent, store, admin, admin_store = make_agent()
    tenant = shop()
    request, _ = await store.ensure_request(
        tenant.id, OWNER, "AC not cooling", source="sms", external_id="hide-1"
    )
    admin_store.fail_log = True
    with pytest.raises(MemoryAdminError):
        await admin.hide_job(tenant.id, request.ref)
    after = await store.request_by_ref(tenant.id, request.ref)
    assert after.status == "pending_staff_review"


async def test_deleting_a_thread_message_restores_it_when_the_log_write_fails():
    _agent, store, admin, admin_store = make_agent()
    tenant = shop()
    await store.add_event(
        tenant.id,
        OWNER,
        "evt-keep",
        "message",
        "sms",
        {"direction": "inbound", "text": "my gate code is 1234"},
    )
    admin_store.fail_log = True
    with pytest.raises(MemoryAdminError):
        await admin.delete_thread_message(tenant.id, OWNER, "evt-keep")
    restored = await store.event_by_id(tenant.id, "evt-keep")
    assert restored is not None
    assert restored.payload["text"] == "my gate code is 1234"


def test_an_admin_write_cannot_reach_another_shop():
    """A posted tenant_id that is not this shop is refused, not redirected."""
    client, _service, store, tenant = make_client()
    response = post(
        client,
        "/admin/context/contact",
        {
            "tenant_id": "someone-elses-shop",
            "phone": OWNER,
            "field": "name",
            "value": "Injected",
            "action": "set",
            "csrf": _csrf(TOKEN),
        },
    )
    assert response.status_code == 404
    assert asyncio.run(store.contact("someone-elses-shop", OWNER)) is None
    assert asyncio.run(store.contact(tenant.id, OWNER)) is None


def test_the_same_phone_in_two_shops_stays_separate_through_the_admin():
    _client, service, store, tenant = make_client()
    asyncio.run(service.edit_contact_fact(tenant.id, OWNER, "name", "Dana"))
    asyncio.run(service.edit_contact_fact("shop-b", OWNER, "name", "Lee"))
    assert asyncio.run(store.contact(tenant.id, OWNER)).facts["name"] == "Dana"
    assert asyncio.run(store.contact("shop-b", OWNER)).facts["name"] == "Lee"


async def test_the_reported_status_is_what_happened_not_what_was_attempted():
    """A dry run or a failed send must never be reported as a reply sent."""
    agent, _store, _admin, _admin_store = make_agent()
    tenant = shop()
    stopped = await send(agent, tenant, "STOP", event_id="status-1")
    assert stopped.status == "dry_run"
    started = await send(agent, tenant, "START", event_id="status-2")
    assert started.status == "dry_run"

    async def failing_send(tenant, phone, reply, key):
        return "failed"

    store = InMemoryContactMemoryStore()
    live = SmsChatAgent(
        settings(sms_chat_auto_reply=True, sms_chat_dry_run=False),
        store,
        model=OfflineChatModel(),
        send=failing_send,
    )
    failed = await send(live, tenant, "STOP", event_id="status-3")
    assert failed.status == "failed"


def test_the_postgres_store_can_purge_its_log():
    """The service purges log rows through the store; the durable store must do it.

    Without this the purge button deleted a contact and then raised AttributeError,
    leaving the deletion done and unlogged.
    """
    from app.sms_chat.memory_admin import PostgresMemoryAdminStore

    class Cursor:
        def __init__(self, rows):
            self._rows = rows

        async def fetchall(self):
            return self._rows

    class Conn:
        def __init__(self):
            self.calls = []

        async def execute(self, sql, params=None):
            self.calls.append((sql, params))
            return Cursor([("c1",), ("c2",)])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    conn = Conn()

    async def connect(dsn, **kwargs):
        return conn

    store = PostgresMemoryAdminStore("postgresql://unused", connect=connect)
    removed = asyncio.run(store.purge_log("shop-a", OWNER))
    assert removed == 2
    sql, params = conn.calls[0]
    assert "DELETE FROM sms_memory_changes" in sql
    assert params == ("shop-a", OWNER)


async def test_purge_deletes_a_thread_longer_than_one_page():
    from app.sms_chat.consent import InMemoryConsentStore

    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    admin = MemoryAdminService(store, InMemoryMemoryAdminStore(), consent)
    tenant = shop()
    for index in range(520):
        await store.add_event(
            tenant.id,
            OWNER,
            f"bulk-{index}",
            "message",
            "sms",
            {"text": f"m{index}"},
            datetime.now(UTC),
        )
    removed = await admin.purge_contact(tenant.id, OWNER, actor="mani")
    assert removed["messages"] == 520
    assert await store.timeline(tenant.id, OWNER, limit=10) == []


async def test_pause_logs_the_state_it_moved_from():
    _agent, _store, admin, _admin_store = make_agent()
    tenant = shop()
    await admin.set_paused(tenant.id, True, actor="mani")
    log = await admin.changelog(tenant.id, limit=5)
    assert log[0].field == "agent_paused"
    assert log[0].old_value == "replying" and log[0].new_value == "paused"


async def test_deleting_a_message_logs_the_text_it_destroyed():
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()
    await store.add_event(
        tenant.id,
        OWNER,
        "del-1",
        "message",
        "sms",
        {"text": "call me at the shop"},
        datetime.now(UTC),
    )
    await admin.delete_thread_message(tenant.id, OWNER, "del-1", actor="mani")
    log = await admin.changelog(tenant.id, limit=5)
    assert log[0].field == "del-1" and log[0].old_value == "call me at the shop"


async def test_a_purge_whose_audit_row_fails_says_the_deletion_stands():
    from app.sms_chat.consent import InMemoryConsentStore

    store = InMemoryContactMemoryStore()
    admin_store = InMemoryMemoryAdminStore()
    admin = MemoryAdminService(store, admin_store, InMemoryConsentStore())
    tenant = shop()
    await store.update_facts(tenant.id, OWNER, {"name": "Dana"})
    admin_store.fail_log = True
    try:
        await admin.purge_contact(tenant.id, OWNER, actor="mani")
    except Exception as exc:
        assert "deletion stands" in str(exc)
    else:  # pragma: no cover - the call must raise
        raise AssertionError("purge should have reported the failed audit row")
    assert await store.contact(tenant.id, OWNER) is None or not (
        await store.contact(tenant.id, OWNER)
    ).facts


async def test_an_admin_opt_out_lands_in_the_consent_ledger():
    """The ledger is the compliance record; a human flipping the switch must show there."""
    from app.sms_chat.consent import InMemoryConsentStore

    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    admin = MemoryAdminService(store, InMemoryMemoryAdminStore(), consent)
    tenant = shop()
    await admin.set_opt_out(tenant.id, OWNER, True, actor="mani", note="asked by phone")
    row = await consent.get(tenant.id, OWNER)
    assert row is not None and row.opted_out is True
    assert row.history[-1]["event"] == "stop" and "mani" in row.history[-1]["note"]
    await admin.set_opt_out(tenant.id, OWNER, False, actor="mani", note="said it was fine")
    row = await consent.get(tenant.id, OWNER)
    assert row.opted_out is False and row.history[-1]["event"] == "start"
    assert [item["event"] for item in row.history] == ["stop", "start"]


async def test_flipping_the_switch_to_its_current_state_does_not_touch_the_ledger():
    from app.sms_chat.consent import InMemoryConsentStore

    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    admin = MemoryAdminService(store, InMemoryMemoryAdminStore(), consent)
    tenant = shop()
    await admin.set_opt_out(tenant.id, OWNER, False, actor="mani")
    assert await consent.get(tenant.id, OWNER) is None


async def test_a_failed_ledger_write_says_the_switch_still_moved():
    class BrokenConsent:
        async def record(self, *args, **kwargs):
            raise RuntimeError("ledger down")

    store = InMemoryContactMemoryStore()
    admin = MemoryAdminService(store, InMemoryMemoryAdminStore(), BrokenConsent())
    tenant = shop()
    try:
        await admin.set_opt_out(tenant.id, OWNER, True, actor="mani")
    except Exception as exc:
        assert "consent ledger could not be updated" in str(exc)
    else:  # pragma: no cover - the call must raise
        raise AssertionError("a failed ledger write must be reported")
    assert (await store.contact(tenant.id, OWNER)).opted_out is True


def test_a_chat_reply_keeps_the_characters_that_change_its_meaning():
    """The report formatter turns "It's $250" into "It s 250"; a chat reply must not."""
    from app.sms_chat.model import chat_reply_text

    assert (
        chat_reply_text("It's $250 for the visit.", 600, missing="x") == "It's $250 for the visit."
    )
    assert chat_reply_text("Use ref #12 @ 50% off", 600, missing="x") == "Use ref #12 @ 50% off"
    assert chat_reply_text("\u201cquoted\u201d and it\u2019s fine", 600, missing="x") == (
        '"quoted" and it\'s fine'
    )
    assert chat_reply_text("  lots   of\nspace  ", 600, missing="x") == "lots of space"
    assert chat_reply_text("ok \U0001f44d done", 600, missing="x") == "ok done"
    assert chat_reply_text("   ", 600, missing="fallback") == "fallback"


def test_a_long_chat_reply_is_cut_honestly():
    from app.sms_chat.model import chat_reply_text

    long = "word " * 200
    out = chat_reply_text(long, 120, missing="x")
    assert len(out) <= 120 and out.endswith("...")


async def test_the_agent_sends_the_reply_it_was_given():
    """A price in the reply reaches the customer with its dollar sign."""
    sent: list[str] = []

    async def fake_send(tenant, phone, reply, key):
        sent.append(reply)
        return "accepted"

    store = InMemoryContactMemoryStore()
    agent = SmsChatAgent(
        settings(sms_chat_auto_reply=True, sms_chat_dry_run=False),
        store,
        model=FixedModel("It's $250 for the visit."),
        send=fake_send,
    )
    result = await send(agent, shop(), "how much?", event_id="money-1")
    assert sent == ["It's $250 for the visit."] and result.status == "replied"


async def test_the_owner_texting_their_own_number_is_not_filed_as_a_customer():
    agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    await send(agent, tenant, "what are your hours?", event_id="role-owner-1")
    assert (await store.contact(tenant.id, OWNER)).role == "owner"
    await send(agent, tenant, "what are your hours?", event_id="role-cust-1", sender="+15125550123")
    assert (await store.contact(tenant.id, "+15125550123")).role == "customer"


def test_a_provider_retry_answers_a_text_that_was_stored_but_never_answered():
    """Stored, acked, then the reply dies: the retry must answer, not stay silent."""
    client, store, tenant, signed = make_webhook_client()
    agent = client.app.state.sms_chat_agent
    original = agent.process
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("model down")
        return await original(*args, **kwargs)

    agent.process = flaky
    request = signed(inbound_event("wh-retry", text="are you open?"))

    first = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert first.status_code == 200 and first.json().get("queued") is True
    events = asyncio.run(store.timeline(tenant.id, OWNER, limit=10))
    assert [item for item in events if item.payload.get("direction") == "outbound"] == []

    retry = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert retry.json().get("retried") is True
    events = asyncio.run(store.timeline(tenant.id, OWNER, limit=10))
    outbound = [item for item in events if item.payload.get("direction") == "outbound"]
    assert len(outbound) == 1 and outbound[0].payload.get("text")

    third = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert third.json().get("duplicate") is True
    events = asyncio.run(store.timeline(tenant.id, OWNER, limit=10))
    assert len([item for item in events if item.payload.get("direction") == "outbound"]) == 1


async def test_a_long_text_message_can_be_edited_without_being_cut_down():
    """A real text can be 1600 characters; the admin must be able to edit all of it."""
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()
    long_text = "the boiler is making a noise " * 40  # ~1160 characters
    await store.add_event(
        tenant.id, OWNER, "long-1", "message", "sms", {"text": long_text}, datetime.now(UTC)
    )
    await admin.edit_thread_message(
        tenant.id, OWNER, "long-1", long_text.strip() + " please", actor="mani"
    )
    event = await store.event_by_id(tenant.id, "long-1")
    assert event.payload["text"].endswith("please")
    assert len(event.payload["text"]) > 1000


async def test_an_over_long_message_edit_is_refused_with_a_clear_reason():
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()
    await store.add_event(
        tenant.id, OWNER, "long-2", "message", "sms", {"text": "short"}, datetime.now(UTC)
    )
    try:
        await admin.edit_thread_message(tenant.id, OWNER, "long-2", "x" * 1700, actor="mani")
    except Exception as exc:
        assert "1600 characters" in str(exc)
    else:  # pragma: no cover - the call must raise
        raise AssertionError("an over-long edit must be refused")
    assert (await store.event_by_id(tenant.id, "long-2")).payload["text"] == "short"


# -- the thread list shows each entry as what it really is -------------------


def test_a_call_entry_in_the_thread_shows_its_summary_and_no_edit_box():
    """A call record holds a summary, not message text: no blank message box."""
    client, _service, store, tenant = make_client()
    asyncio.run(store.upsert_contact(tenant.id, OWNER, "customer"))
    asyncio.run(
        store.add_event(
            tenant.id,
            OWNER,
            "call-1",
            "call",
            "voice",
            {
                "call_id": "c-1",
                "summary": "Caller asked about a boiler service on Friday",
                "end_reason": "customer_hangup",
            },
            datetime.now(UTC),
        )
    )
    body = client.get("/admin/context").text
    assert "Caller asked about a boiler service on Friday" in body
    assert "Read-only: this is a call entry, not a text message." in body
    assert 'maxlength="1600"' not in body
    assert 'value="edit"' not in body
    assert 'value="delete"' in body


def test_a_message_entry_in_the_thread_keeps_the_full_edit_box():
    client, _service, store, tenant = make_client()
    asyncio.run(store.upsert_contact(tenant.id, OWNER, "customer"))
    asyncio.run(
        store.add_event(
            tenant.id, OWNER, "msg-1", "message", "sms", {"text": "my boiler leaks"},
            datetime.now(UTC),
        )
    )
    body = client.get("/admin/context").text
    assert 'maxlength="1600"' in body
    assert ">my boiler leaks</textarea>" in body
    assert 'value="edit"' in body


def test_editing_a_call_entry_is_refused_instead_of_writing_fake_text():
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()

    async def build():
        await store.add_event(
            tenant.id, OWNER, "call-2", "call", "voice", {"summary": "asked about a service"},
            datetime.now(UTC),
        )
        return await store.event_by_id(tenant.id, "call-2")

    asyncio.run(build())
    with pytest.raises(ValidationFailure) as refused:
        asyncio.run(admin.edit_thread_message(tenant.id, OWNER, "call-2", "made up text"))
    assert "not a message" in str(refused.value)
    event = asyncio.run(store.event_by_id(tenant.id, "call-2"))
    assert "text" not in event.payload
    assert event.payload["summary"] == "asked about a service"


def test_deleting_a_call_entry_logs_its_summary_as_the_old_value():
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()

    async def build():
        await store.add_event(
            tenant.id, OWNER, "call-3", "call", "voice", {"summary": "asked about a service"},
            datetime.now(UTC),
        )
        await admin.delete_thread_message(tenant.id, OWNER, "call-3", actor="mani")
        return await admin.changelog(tenant.id, limit=5)

    log = asyncio.run(build())
    assert log[0].scope == "thread" and log[0].action == "delete"
    assert log[0].old_value == "asked about a service"


def test_a_long_message_edit_logs_the_whole_text_not_the_first_500():
    """The log must be able to show what the admin replaced, at message size."""
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()
    original = ("the boiler is knocking every morning " * 40).strip()  # ~1500 characters
    rewritten = ("replaced with a new pump on Friday " * 40).strip()
    assert len(original) > 1000 and len(rewritten) > 1000

    async def build():
        await store.add_event(
            tenant.id, OWNER, "long-log-1", "message", "sms", {"text": original},
            datetime.now(UTC),
        )
        await admin.edit_thread_message(tenant.id, OWNER, "long-log-1", rewritten, actor="mani")
        return await admin.changelog(tenant.id, limit=5)

    log = asyncio.run(build())
    entry = next(record for record in log if record.scope == "thread")
    assert entry.old_value == original
    assert entry.new_value == rewritten


def test_deleting_a_long_message_logs_the_whole_text():
    _agent, store, admin, _admin_store = make_agent()
    tenant = shop()
    long_text = ("the gate code is 1234 and the dog is friendly " * 34).strip()
    assert 500 < len(long_text) <= 1600

    async def build():
        await store.add_event(
            tenant.id, OWNER, "long-log-2", "message", "sms", {"text": long_text},
            datetime.now(UTC),
        )
        await admin.delete_thread_message(tenant.id, OWNER, "long-log-2", actor="mani")
        return await admin.changelog(tenant.id, limit=5)

    log = asyncio.run(build())
    entry = next(record for record in log if record.scope == "thread")
    assert entry.old_value == long_text


def test_the_consent_ledger_shows_who_changed_it_and_why():
    from app.sms_chat.consent import InMemoryConsentStore

    client, _service, _store, tenant = make_client()
    consent = InMemoryConsentStore()
    client.app.state.sms_chat_consent = consent

    async def build():
        await consent.record_opt_in(
            tenant.id, OWNER, source="sms", wording="Reply STOP to opt out"
        )
        await consent.record(tenant.id, OWNER, "stop", note="client texted STOP")
        await consent.record(
            tenant.id, OWNER, "start", note="admin mani: client asked to come back by phone"
        )

    asyncio.run(build())
    body = client.get("/admin/context").text
    assert "client texted STOP" in body
    assert "admin mani: client asked to come back by phone" in body
    assert "Reply STOP to opt out" in body
    assert "&middot; stop" in body and "&middot; start" in body


def test_a_retry_answers_again_when_the_earlier_send_failed():
    """A reply whose send failed is not an answer: a retry must try again."""
    from app.sms_chat.agent import _outbound_event_id

    _agent, store, _admin, _admin_store = make_agent()
    tenant = shop()
    attempts = {"n": 0}
    sent: list[str] = []

    async def flaky_send(tenant, phone, reply, key):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("provider down")
        sent.append(reply)
        return "accepted"

    agent = SmsChatAgent(
        settings(sms_chat_auto_reply=True, sms_chat_dry_run=False),
        store,
        model=OfflineChatModel(),
        send=flaky_send,
    )

    async def build():
        await agent.handle(tenant, sender=OWNER, text="are you open?", event_id="e-fail")
        await agent.process(tenant, sender=OWNER, text="are you open?", event_id="e-fail")
        return await store.event_by_id(tenant.id, _outbound_event_id("e-fail"))

    event = asyncio.run(build())
    assert attempts["n"] == 2 and sent, "the second attempt must actually send"
    assert event.payload["status"] == "accepted"


def test_the_webhook_retries_after_a_failed_send_and_not_after_a_good_one():
    from app.sms_chat.agent import _outbound_event_id

    client, store, tenant, signed = make_webhook_client()
    request = signed(inbound_event("wh-decide", text="are you open?"))
    payload = {
        "direction": "inbound",
        "from": OWNER,
        "to": "+18885550100",
        "text": "are you open?",
    }

    async def seed(status: str):
        await store.add_event(tenant.id, OWNER, "wh-decide", "message", "sms", payload)
        await store.add_event(
            tenant.id,
            OWNER,
            _outbound_event_id("wh-decide"),
            "message",
            "sms",
            {"direction": "outbound", "to": OWNER, "text": "yes we are", "status": status},
        )

    asyncio.run(seed("failed"))
    retried = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert retried.json().get("retried") is True

    asyncio.run(store.delete_event(tenant.id, _outbound_event_id("wh-decide")))
    asyncio.run(seed("accepted"))
    duplicate = client.post(
        "/webhooks/sms-chat", content=request["content"], headers=request["headers"]
    )
    assert duplicate.json().get("duplicate") is True


def test_the_thread_shows_what_happened_to_an_outbound_reply():
    """'We replied' and 'the client received it' are different things."""
    client, _service, store, tenant = make_client()
    asyncio.run(store.upsert_contact(tenant.id, OWNER, "customer"))

    async def build():
        await store.add_event(
            tenant.id, OWNER, "out-1", "message", "sms",
            {"direction": "outbound", "text": "we can come Tuesday", "status": "delivered"},
            datetime.now(UTC),
        )
        await store.add_event(
            tenant.id, OWNER, "out-2", "message", "sms",
            {"direction": "outbound", "text": "second try", "status": "undelivered:40003"},
            datetime.now(UTC),
        )
        await store.add_event(
            tenant.id, OWNER, "in-1", "message", "sms",
            {"direction": "inbound", "text": "are you open?"},
            datetime.now(UTC),
        )

    asyncio.run(build())
    body = client.get("/admin/context").text
    assert "delivery: delivered" in body
    assert "<strong>delivery: undelivered:40003</strong>" in body
    # An inbound text has no delivery status to show.
    assert body.count("delivery:") == 2


def test_the_thread_flags_an_urgent_client_text():
    """Nothing pages the owner on a client text, so the thread marks the urgent ones."""
    client, _service, store, tenant = make_client()
    asyncio.run(store.upsert_contact(tenant.id, OWNER, "customer"))

    async def build():
        await store.add_event(
            tenant.id, OWNER, "in-urgent", "message", "sms",
            {"direction": "inbound", "text": "I can smell gas near the furnace"},
            datetime.now(UTC),
        )
        await store.add_event(
            tenant.id, OWNER, "in-calm", "message", "sms",
            {"direction": "inbound", "text": "what time do you open tomorrow"},
            datetime.now(UTC),
        )
        await store.add_event(
            tenant.id, OWNER, "out-calm", "message", "sms",
            {"direction": "outbound", "text": "we open at eight", "status": "delivered"},
            datetime.now(UTC),
        )

    asyncio.run(build())
    body = client.get("/admin/context").text
    assert "<strong>urgent wording: smell gas</strong>" in body
    # Only the message carrying the words is flagged, and the shop's own reply never is.
    assert body.count("urgent wording:") == 1


def test_the_jobs_list_shows_whose_job_it_is_and_can_be_undone():
    """An owner needs to know whose job it is, and a mis-click must be reversible."""
    client, service, store, tenant = make_client()
    request = asyncio.run(
        store.ensure_request(
            tenant.id, OWNER, "AC not cooling", source="sms", external_id="job-page-1"
        )
    )[0]

    body = client.get("/admin/context").text
    assert "<th>Client</th>" in body
    assert request.ref in body
    assert 'value="show"' not in body

    asyncio.run(service.hide_job(tenant.id, request.ref, actor="mani"))
    hidden = client.get("/admin/context").text
    assert 'value="show"' in hidden



def test_a_paused_shop_says_plainly_that_texts_get_no_reply():
    client, _service, store, tenant = make_client()
    asyncio.run(store.set_paused(tenant.id, True))
    body = client.get("/admin/context").text
    assert "incoming" in body and "get no reply at all" in body


def test_a_write_with_no_shop_named_is_refused_instead_of_editing_the_first_shop():
    """A form that lost its shop field must not edit, or purge, another shop.

    The write path used to fall back to the first shop when no tenant was named,
    which is a wrong-shop edit on a multi-shop deployment.
    """
    client, service, _store, tenant = make_client()
    asyncio.run(service.edit_shop(tenant.id, "notes", "untouched"))
    response = post(
        client,
        "/admin/context/shop",
        {
            "field": "notes",
            "value": "overwritten",
            "action": "set",
            "csrf": admin_context_module._csrf(TOKEN),
        },
    )
    assert response.status_code == 400
    memory = asyncio.run(service.shop_memory(tenant.id))
    assert "overwritten" not in str(memory)
