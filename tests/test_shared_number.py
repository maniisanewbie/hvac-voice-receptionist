"""One shared texting number: which shop gets a text, and what happens when none does.

The rules under test: a client of exactly one shop belongs to that shop, a
client of two is held as ambiguous, an unknown number is held as unassigned,
an owner of one shop routes to it, and an owner of two is asked which shop
instead of being guessed at. Nothing unmatched is ever auto-replied.
"""

from __future__ import annotations

import asyncio
import base64
import json as jsonlib
import time as time_module

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import admin_context as admin_context_module
from app.api.routes.admin_context import router as admin_context_router
from app.api.routes.admin_inbox import router as admin_inbox_router
from app.api.routes.sms_chat import router as sms_chat_router
from app.core.config import Settings
from app.sms_chat.agent import SmsChatAgent
from app.sms_chat.consent import InMemoryConsentStore
from app.sms_chat.model import OfflineChatModel
from app.sms_inbox import AMBIGUOUS, ASSIGNED, UNASSIGNED, InMemorySmsInbox
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from app.unified_sms.store import InMemoryContactMemoryStore

SHARED = "+18885550100"
SHARED_PROFILE = "shared-profile"
CLIENT_ONE = "+13175550101"  # a client of shop a only
CLIENT_BOTH = "+13175550102"  # a client of both shops
STRANGER = "+13175550103"  # nobody's client
OWNER_A = "+13175550111"  # owner of shop a only
OWNER_BOTH = "+13175550112"  # owner number of shops b and c
TOKEN = "test-admin-token"


def shop(tenant_id: str, call_number: str, owner: str) -> Tenant:
    return Tenant.model_validate(
        {
            "id": tenant_id,
            "business": {"name": f"{tenant_id.title()} Heating", "timezone": "America/Chicago"},
            "greeting": "Thanks for calling.",
            "phone_numbers": [call_number],
            "owner_sms": {"enabled": True, "number": call_number, "owner_number": owner,
                          "messaging_profile_id": "profile-" + tenant_id},
        }
    )


def settings(**overrides) -> Settings:
    values = dict(
        _env_file=None,
        sms_chat_enabled=True,
        sms_shared_number=SHARED,
        sms_shared_profile_id=SHARED_PROFILE,
        unified_sms_allow_ephemeral=True,
        unified_sms_dry_run=True,
        owner_dashboard_token=TOKEN,
    )
    values.update(overrides)
    return Settings(**values)


def make_app(*, auto_reply: bool = True, dry_run: bool = True, sent: list | None = None):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    admin_context_module._HITS.clear()
    key = Ed25519PrivateKey.generate()
    public_b64 = base64.b64encode(
        key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )
    ).decode()
    store = InMemoryContactMemoryStore()
    consent = InMemoryConsentStore()
    inbox = InMemorySmsInbox()
    a = shop("a", "+15125550001", OWNER_A)
    b = shop("b", "+15125550002", OWNER_BOTH)
    c = shop("c", "+15125550003", OWNER_BOTH)
    asyncio.run(store.upsert_contact("a", CLIENT_ONE, "customer"))
    asyncio.run(store.upsert_contact("a", CLIENT_BOTH, "customer"))
    asyncio.run(store.upsert_contact("b", CLIENT_BOTH, "customer"))

    outbox: list[tuple] = sent if sent is not None else []

    async def fake_send(tenant, phone, body, key):
        outbox.append((getattr(tenant, "id", None), phone, body, key))
        return "sent"

    chat_settings = settings(sms_chat_auto_reply=auto_reply, sms_chat_dry_run=dry_run)
    agent = SmsChatAgent(
        chat_settings,
        store,
        model=OfflineChatModel(),
        consent=consent,
        send=fake_send,
    )
    app = FastAPI()
    app.state.settings = settings(
        sms_chat_auto_reply=auto_reply,
        sms_chat_dry_run=dry_run,
        unified_sms_public_key=public_b64,
    )
    app.state.tenants = InMemoryTenantRegistry([a, b, c], default_tenant_id="a")
    app.state.unified_sms_store = store
    app.state.sms_chat_agent = agent
    app.state.sms_chat_consent = consent
    app.state.sms_inbox = inbox
    app.include_router(sms_chat_router)
    app.include_router(admin_inbox_router)
    app.include_router(admin_context_router)
    client = TestClient(app)
    client.cookies.set("admin_token", TOKEN)

    def send_text(event_id: str, sender: str, text: str = "my furnace is dead"):
        event = {
            "data": {
                "id": event_id,
                "event_type": "message.received",
                "occurred_at": "2026-12-10T04:00:00.000Z",
                "payload": {
                    "id": "msg-" + event_id,
                    "direction": "inbound",
                    "type": "SMS",
                    "from": {"phone_number": sender},
                    "to": [{"phone_number": SHARED}],
                    "text": text,
                    "messaging_profile_id": SHARED_PROFILE,
                },
            }
        }
        raw = jsonlib.dumps(event).encode()
        stamp = str(int(time_module.time()))
        signature = key.sign(stamp.encode() + b"|" + raw)
        return client.post(
            "/webhooks/sms-chat",
            content=raw,
            headers={
                "telnyx-signature-ed25519": base64.b64encode(signature).decode(),
                "telnyx-timestamp": stamp,
                "content-type": "application/json",
            },
        )

    return client, store, inbox, outbox, send_text, agent


def texts(store, tenant_id: str, phone: str) -> list:
    return asyncio.run(store.timeline(tenant_id, phone, limit=20))


def test_a_client_of_one_shop_is_answered_by_that_shop():
    _client, store, inbox, _outbox, send_text, _agent = make_app()
    response = send_text("shared-1", CLIENT_ONE)
    assert response.status_code == 200
    assert "held" not in response.json()
    rows = texts(store, "a", CLIENT_ONE)
    assert [row.payload.get("direction") for row in rows] == ["outbound", "inbound"]
    assert asyncio.run(inbox.list()) == []
    assert texts(store, "b", CLIENT_ONE) == [] and texts(store, "c", CLIENT_ONE) == []


def test_a_client_of_two_shops_is_held_as_ambiguous_and_not_answered():
    _client, store, inbox, outbox, send_text, _agent = make_app()
    response = send_text("shared-2", CLIENT_BOTH)
    assert response.json().get("held") == AMBIGUOUS
    items = asyncio.run(inbox.list())
    assert len(items) == 1
    item = items[0]
    assert item.status == AMBIGUOUS and item.candidates == ["a", "b"]
    assert item.body == "my furnace is dead" and item.from_number == CLIENT_BOTH
    assert texts(store, "a", CLIENT_BOTH) == [] and texts(store, "b", CLIENT_BOTH) == []
    assert outbox == []


def test_an_unknown_sender_is_held_as_unassigned_and_not_answered():
    _client, store, inbox, outbox, send_text, _agent = make_app()
    response = send_text("shared-3", STRANGER)
    assert response.json().get("held") == UNASSIGNED
    items = asyncio.run(inbox.list())
    assert [item.status for item in items] == [UNASSIGNED]
    assert items[0].candidates == []
    assert texts(store, "a", STRANGER) == []
    assert outbox == []


def test_the_owner_of_one_shop_is_routed_to_it():
    _client, store, inbox, _outbox, send_text, _agent = make_app()
    # OWNER_A owns shop a only (shop b's owner number is OWNER_BOTH)
    response = send_text("shared-4", OWNER_A)
    assert "held" not in response.json()
    rows = texts(store, "a", OWNER_A)
    assert [row.payload.get("direction") for row in rows] == ["outbound", "inbound"]
    assert asyncio.run(inbox.list()) == []


def test_the_owner_of_two_shops_is_asked_which_shop():
    _client, store, inbox, outbox, send_text, _agent = make_app(auto_reply=True, dry_run=False)
    response = send_text("shared-5", OWNER_BOTH, "what is on today")
    assert response.json().get("held") == AMBIGUOUS
    items = asyncio.run(inbox.list())
    assert len(items) == 1
    assert items[0].owners == ["b", "c"]
    assert items[0].asked_at is not None
    # Exactly one question, naming both shops, and no content reply anywhere.
    assert len(outbox) == 1
    _tenant, phone, body, _key = outbox[0]
    assert phone == OWNER_BOTH
    assert "B Heating" in body and "C Heating" in body and "Which shop" in body
    assert texts(store, "a", OWNER_BOTH) == []
    assert texts(store, "b", OWNER_BOTH) == [] and texts(store, "c", OWNER_BOTH) == []


def test_the_owner_question_is_not_sent_while_replies_are_dry_run():
    _client, _store, inbox, outbox, send_text, _agent = make_app(auto_reply=True, dry_run=True)
    send_text("shared-6", OWNER_BOTH)
    items = asyncio.run(inbox.list())
    assert items[0].asked_at is None
    assert outbox == []


def test_the_admin_lists_a_held_text_and_assigning_it_makes_the_shop_own_the_number():
    client, store, inbox, _outbox, send_text, _agent = make_app()
    send_text("shared-7", STRANGER)
    page = client.get("/admin/inbox")
    assert page.status_code == 200
    assert STRANGER in page.text and "my furnace is dead" in page.text
    assert SHARED in page.text
    assert 'action="/admin/inbox/assign"' in page.text

    assign = client.post(
        "/admin/inbox/assign",
        data={"item_id": "shared-7", "tenant_id": "b", "csrf": _csrf_from(page.text)},
        headers={"origin": "http://testserver"},
        follow_redirects=False,
    )
    assert assign.status_code == 303
    items = asyncio.run(inbox.list(statuses=(ASSIGNED,)))
    assert [item.assigned_tenant for item in items] == ["b"]
    assert asyncio.run(inbox.list()) == []
    # The text is now in shop b's memory, and shop b knows the number.
    rows = texts(store, "b", STRANGER)
    assert rows and rows[0].payload.get("assigned_from_inbox") is True
    assert asyncio.run(store.contact("b", STRANGER)) is not None
    # So the next text from that number routes on its own.
    send_text("shared-8", STRANGER, "still broken")
    assert "held" not in send_text("shared-9", STRANGER, "hello again").json()
    assert len(texts(store, "b", STRANGER)) >= 3


def test_assigning_requires_the_form_token_and_a_real_shop():
    client, _store, inbox, _outbox, send_text, _agent = make_app()
    send_text("shared-10", STRANGER)
    no_token = client.post(
        "/admin/inbox/assign",
        data={"item_id": "shared-10", "tenant_id": "b"},
        headers={"origin": "http://testserver"},
    )
    assert no_token.status_code == 403
    page = client.get("/admin/inbox")
    bad_shop = client.post(
        "/admin/inbox/assign",
        data={"item_id": "shared-10", "tenant_id": "nope", "csrf": _csrf_from(page.text)},
        headers={"origin": "http://testserver"},
    )
    assert bad_shop.status_code == 404
    assert asyncio.run(inbox.list())[0].status == UNASSIGNED


def _csrf_from(html: str) -> str:
    marker = 'name="csrf" value="'
    start = html.index(marker) + len(marker)
    return html[start : html.index('"', start)]


def test_the_shops_page_shows_how_many_texts_are_waiting():
    from app.api.routes.admin_shops import router as admin_shops_router

    client, _store, _inbox, _outbox, send_text, _agent = make_app()
    client.app.include_router(admin_shops_router)
    client.app.state.tenant_store = None
    send_text("shared-11", STRANGER)
    page = client.get("/admin/shops")
    assert page.status_code == 200
    assert "Texts with no shop (1)" in page.text


async def test_a_failed_contact_lookup_holds_the_text_instead_of_guessing():
    """A lookup that failed must not read as "not a customer of that shop".

    Otherwise a transient database error on one shop's row can route the text
    to the other shop that happens to know the number, which shows one shop's
    customer to a different owner.
    """
    from app.sms_routing import SHOP, UNASSIGNED, resolve_shared_text

    class FlakyStore:
        def __init__(self, failing: str) -> None:
            self.failing = failing

        async def contact(self, tenant_id: str, _phone: str):
            if tenant_id == self.failing:
                raise RuntimeError("database is not answering")
            return object() if tenant_id == "shop-a" else None

    a = shop("shop-a", "+13175550101", OWNER_A)
    b = shop("shop-b", "+13175550102", "+13175550113")

    held = await resolve_shared_text([a, b], FlakyStore(failing="shop-b"), CLIENT_ONE)
    assert held.kind == UNASSIGNED and held.tenant is None

    confident = await resolve_shared_text([a, b], FlakyStore(failing="shop-b"), OWNER_A)
    assert confident.kind == SHOP and confident.tenant is not None
    assert confident.tenant.id == "shop-a"

    healthy = await resolve_shared_text([a, b], FlakyStore(failing="nobody"), CLIENT_ONE)
    assert healthy.kind == SHOP and healthy.tenant is not None
    assert healthy.tenant.id == "shop-a"
