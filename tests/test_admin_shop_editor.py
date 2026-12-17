"""Editing a shop from the admin page.

A shop the deployment file describes is edited by writing a row into the shop
table; the registry merges that row over the file's shop field by field. These
tests pin the parts that are easy to get wrong: which fields a save writes, what
a blank field does, the two number guards, the locked settings, and delete.
"""

from __future__ import annotations

import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import admin_context as admin_context_module
from app.api.routes.admin_context import router as admin_context_router
from app.api.routes.admin_shops import router as admin_shops_router
from app.core.config import Settings
from app.sms_chat.memory_admin import InMemoryMemoryAdminStore, MemoryAdminService
from app.tenants.db_registry import DbTenantRegistry
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from app.tenants.store import InMemoryTenantRecordStore
from app.unified_sms.store import InMemoryContactMemoryStore

TOKEN = "test-admin-token"
ORIGIN = "http://testserver"


def shop(tenant_id: str = "demo", name: str = "Demo Heating", number: str = "+15125550100"):
    return Tenant.model_validate(
        {
            "id": tenant_id,
            "business": {
                "name": name,
                "service_area": "Round Rock",
                "hours": "Mon-Fri 8-5",
                "timezone": "America/Chicago",
                "services": ["AC repair"],
            },
            "greeting": "Thanks for calling Demo Heating.",
            "instructions": "Be warm and brief.",
            "voice": "cedar",
            "phone_numbers": [number],
            "owner_sms": {
                "enabled": False,
                "number": number,
                "owner_number": "+15125550199",
            },
        }
    )


def make_client(*, with_store: bool = True, token: str | None = TOKEN, extra_shops=None):
    admin_context_module._HITS.clear()
    store = InMemoryTenantRecordStore()
    shops = [shop()]
    if extra_shops:
        shops.extend(extra_shops)
    base = InMemoryTenantRegistry(shops, default_tenant_id="demo")
    app = FastAPI()
    app.state.settings = (
        Settings(_env_file=None)
        if token is None
        else Settings(_env_file=None, owner_dashboard_token=token)
    )
    app.state.tenants = DbTenantRegistry(base, store) if with_store else base
    app.state.tenant_store = store if with_store else None
    app.state.unified_sms_store = InMemoryContactMemoryStore()
    app.state.sms_chat_admin = MemoryAdminService(
        app.state.unified_sms_store, InMemoryMemoryAdminStore()
    )
    app.include_router(admin_context_router)
    app.include_router(admin_shops_router)
    client = TestClient(app, follow_redirects=False)
    if token:
        client.cookies.set("admin_token", token)
    return client, store, app


def csrf_of(client: TestClient, tenant_id: str = "demo") -> str:
    page = client.get(f"/admin/shops/{tenant_id}/edit")
    assert page.status_code == 200, page.text
    marker = 'name="csrf" value="'
    start = page.text.index(marker) + len(marker)
    return page.text[start : page.text.index('"', start)]


def edit_values(**overrides: str) -> dict[str, str]:
    values = {
        "name": "Demo Heating",
        "service_area": "Round Rock",
        "hours": "Mon-Fri 8-5",
        "timezone": "America/Chicago",
        "services": "AC repair",
        "greeting": "Thanks for calling Demo Heating.",
        "instructions": "Be warm and brief.",
        "voice": "cedar",
        "shop_number": "+15125550100",
        "owner_number": "+15125550199",
    }
    values.update(overrides)
    return values


def post(client: TestClient, tenant_id: str = "demo", **overrides: str):
    data = edit_values(**overrides)
    data["csrf"] = csrf_of(client, tenant_id)
    return client.post(f"/admin/shops/{tenant_id}", data=data, headers={"origin": ORIGIN})


def stored(store: InMemoryTenantRecordStore, tenant_id: str = "demo") -> dict:
    return asyncio.run(store.get(tenant_id)) or {}


def merged(app: FastAPI, tenant_id: str = "demo") -> Tenant:
    return asyncio.run(app.state.tenants.get(tenant_id))


# ------------------------------------------------------------------ access


def test_the_edit_form_404s_without_a_configured_token():
    client, _store, _app = make_client(token=None)
    assert client.get("/admin/shops/demo/edit").status_code == 404


def test_the_edit_form_403s_without_the_cookie():
    client, _store, _app = make_client()
    client.cookies.clear()
    assert client.get("/admin/shops/demo/edit").status_code == 403


def test_saving_without_a_valid_csrf_token_is_refused():
    client, store, _app = make_client()
    data = edit_values(hours="Mon-Fri 9-6")
    data["csrf"] = "1.deadbeef"
    response = client.post("/admin/shops/demo", data=data, headers={"origin": ORIGIN})
    assert response.status_code == 403
    assert stored(store) == {}


def test_saving_from_another_origin_is_recorded_not_refused():
    """The ingress rewrites the host headers, so a real post cannot be told from
    a forged one by Origin; the write goes through and the mismatch is logged."""
    client, store, _app = make_client()
    data = edit_values(hours="Mon-Fri 9-6")
    data["csrf"] = csrf_of(client)
    response = client.post(
        "/admin/shops/demo", data=data, headers={"origin": "https://evil.example"}
    )
    assert response.status_code == 303
    assert stored(store)["business"]["hours"] == "Mon-Fri 9-6"


# ------------------------------------------------------------------ the form


def test_the_form_is_prefilled_from_the_merged_view():
    client, store, _app = make_client()
    asyncio.run(
        store.upsert(
            {
                "id": "demo",
                "business": {"name": "Overridden Heating"},
                "owner_sms": {"owner_number": "+15125550188"},
            }
        )
    )
    page = client.get("/admin/shops/demo/edit")
    assert page.status_code == 200
    body = page.text
    assert 'value="Overridden Heating"' in body
    assert 'value="+15125550188"' in body
    assert 'value="Round Rock"' in body
    assert 'value="Mon-Fri 8-5"' in body


def test_the_form_escapes_a_hostile_shop_name():
    client, store, _app = make_client()
    asyncio.run(
        store.upsert(
            {"id": "demo", "business": {"name": "<script>alert(1)</script>"}}
        )
    )
    body = client.get("/admin/shops/demo/edit").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>alert(1)</script>" not in body


def test_the_form_names_the_locked_settings_as_deploy_time():
    client, _store, _app = make_client()
    body = client.get("/admin/shops/demo/edit").text
    assert "Set at deploy time" in body
    for label in ("OpenAI API key", "OpenAI webhook secret", "Owns the shared line"):
        assert label in body
    # Locked settings are never inputs, so they cannot be posted at all.
    assert 'name="openai_api_key"' not in body
    assert 'name="enabled"' not in body


# ------------------------------------------------------------------ saving


def test_a_save_writes_only_the_fields_that_changed():
    client, store, app = make_client()
    response = post(client, hours="Mon-Sat 8-6")
    assert response.status_code == 303
    assert stored(store) == {"id": "demo", "business": {"hours": "Mon-Sat 8-6"}}
    assert merged(app).business.hours == "Mon-Sat 8-6"
    assert merged(app).business.service_area == "Round Rock"


def test_a_blank_field_keeps_what_the_shop_already_has():
    client, store, app = make_client()
    response = post(client, service_area="", hours="Mon-Sat 8-6")
    assert response.status_code == 303
    assert "service_area" not in stored(store).get("business", {})
    assert merged(app).business.service_area == "Round Rock"


def test_the_prompt_and_the_greeting_are_editable():
    client, _store, app = make_client()
    post(client, instructions="Never quote a price.", greeting="River City, hello.")
    assert merged(app).instructions == "Never quote a price."
    assert merged(app).greeting == "River City, hello."


def test_a_locked_setting_sent_in_the_form_is_ignored():
    client, store, app = make_client()
    data = edit_values(hours="Mon-Sat 8-6")
    data["csrf"] = csrf_of(client)
    data["openai_api_key"] = "sk-live-should-not-be-stored"
    data["enabled"] = "false"
    data["owns_shared_line"] = "true"
    response = client.post("/admin/shops/demo", data=data, headers={"origin": ORIGIN})
    assert response.status_code == 303
    row = stored(store)
    assert "openai_api_key" not in row
    assert "enabled" not in row
    assert "owns_shared_line" not in row
    assert merged(app).enabled is True


def test_the_edit_is_live_on_the_shops_page_immediately():
    client, _store, _app = make_client()
    assert "Demo Heating" in client.get("/admin/shops").text
    post(client, name="River City Heating")
    # No waiting for the five second TTL: the save refreshes the registry.
    page = client.get("/admin/shops")
    assert "River City Heating" in page.text
    assert "Demo Heating" not in page.text


# ------------------------------------------------------------------ the number guards


def test_two_shops_cannot_share_a_number():
    other = shop("other", name="Other Heating", number="+15125550177")
    client, store, app = make_client(extra_shops=[other])
    response = post(client, shop_number="+15125550177")
    assert response.status_code == 400
    assert "Other Heating" in response.text
    assert stored(store) == {}
    assert merged(app).phone_numbers == ("+15125550100",)


def test_a_number_used_as_another_shops_owner_mobile_is_refused():
    other = shop("other", name="Other Heating", number="+15125550177")
    client, store, _app = make_client(extra_shops=[other])
    response = post(client, shop_number="+15125550199")
    assert response.status_code == 400
    assert stored(store) == {}


def test_a_blank_shop_number_is_refused():
    client, store, _app = make_client()
    response = post(client, shop_number="")
    assert response.status_code == 400
    assert "phone number is required" in response.text
    assert stored(store) == {}


def test_a_number_that_is_not_international_form_is_refused():
    client, store, _app = make_client()
    response = post(client, shop_number="5125550100")
    assert response.status_code == 400
    assert stored(store) == {}


def test_the_owner_mobile_cannot_be_the_shop_number():
    client, store, _app = make_client()
    response = post(client, shop_number="+15125550100", owner_number="+15125550100")
    assert response.status_code == 400
    assert "cannot be the shop's own number" in response.text
    assert stored(store) == {}


def test_changing_the_shop_number_moves_the_texting_number_with_it():
    client, store, app = make_client()
    response = post(client, shop_number="+15125550155")
    assert response.status_code == 303
    row = stored(store)
    assert row["phone_numbers"] == ["+15125550155"]
    assert row["owner_sms"]["number"] == "+15125550155"
    assert merged(app).owner_sms.number == "+15125550155"


# ------------------------------------------------------------------ end to end


def test_a_saved_edit_is_what_the_next_call_uses():
    """The POST, the store, the registry and the call body, in one pass.

    This is the test that says the panel is not cosmetic: after an edit, a call
    the carrier routes to the shop's number gets the shop's new prompt, greeting
    and voice, and the number it used before no longer resolves to it.
    """
    from app.voice.openai_live import build_sip_accept_session

    client, _store, app = make_client()
    response = post(
        client,
        instructions="Never quote a price. Always confirm the address.",
        greeting="Thanks for calling Demo Heating. This is the virtual assistant.",
        voice="nova",
        shop_number="+15125550155",
    )
    assert response.status_code == 303

    # What the call handler does first: find the shop by the number that rang.
    assert asyncio.run(app.state.tenants.get_by_phone_number("+15125550100")) is None
    tenant = asyncio.run(app.state.tenants.get_by_phone_number("+15125550155"))
    assert tenant is not None

    session = build_sip_accept_session(app.state.settings, tenant)
    assert "Never quote a price. Always confirm the address." in session["instructions"]
    assert "Extra instructions from this shop" in session["instructions"]
    greeting = session["input"][0]["content"][0]["text"]
    assert "This is the virtual assistant." in greeting
    assert session["audio"]["output"]["voice"] == "nova"


# ------------------------------------------------------------------ delete


def test_deleting_an_override_shop_removes_it():
    client, store, app = make_client()
    asyncio.run(store.upsert({"id": "spare", "business": {"name": "Spare Heating"}}))
    assert any(t.id == "spare" for t in asyncio.run(app.state.tenants.list_tenants()))
    page = client.get("/admin/shops/spare/edit")
    assert "Delete this shop" in page.text
    response = client.post(
        "/admin/shops/spare/delete",
        data={"csrf": csrf_of(client, "spare"), "confirm": "DELETE"},
        headers={"origin": ORIGIN},
    )
    assert response.status_code == 303
    assert asyncio.run(store.get("spare")) is None
    assert not any(t.id == "spare" for t in asyncio.run(app.state.tenants.list_tenants()))


def test_deleting_a_shop_without_the_typed_word_is_refused():
    client, store, app = make_client()
    asyncio.run(store.upsert({"id": "spare", "business": {"name": "Spare Heating"}}))
    response = client.post(
        "/admin/shops/spare/delete",
        data={"csrf": csrf_of(client, "spare")},
        headers={"origin": ORIGIN},
    )
    assert response.status_code == 400
    assert "Type DELETE to confirm" in response.text
    assert asyncio.run(store.get("spare")) is not None
    assert any(t.id == "spare" for t in asyncio.run(app.state.tenants.list_tenants()))


def test_deleting_a_deployment_file_shop_is_refused():
    client, _store, app = make_client()
    page = client.get("/admin/shops/demo/edit")
    assert "Delete this shop" not in page.text
    response = client.post(
        "/admin/shops/demo/delete",
        data={"csrf": csrf_of(client)},
        headers={"origin": ORIGIN},
    )
    assert response.status_code == 400
    assert "deployment file" in response.text
    assert any(t.id == "demo" for t in asyncio.run(app.state.tenants.list_tenants()))


def test_deleting_without_a_valid_csrf_token_is_refused():
    client, store, _app = make_client()
    asyncio.run(store.upsert({"id": "spare", "business": {"name": "Spare Heating"}}))
    response = client.post(
        "/admin/shops/spare/delete",
        data={"csrf": "1.deadbeef"},
        headers={"origin": ORIGIN},
    )
    assert response.status_code == 403
    assert asyncio.run(store.get("spare")) is not None


# ------------------------------------------------------------------ no store


def test_the_edit_form_says_so_when_there_is_no_shop_store():
    client, _store, _app = make_client(with_store=False)
    page = client.get("/admin/shops/demo/edit")
    assert page.status_code == 200
    assert "cannot save anything yet" in page.text
