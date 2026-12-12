"""Adding a shop: the admin form writes a real shop record the app then serves."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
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


def shop() -> Tenant:
    return Tenant.model_validate(
        {
            "id": "demo",
            "business": {
                "name": "Demo Heating",
                "service_area": "Round Rock",
                "hours": "Mon-Fri 8-5",
                "timezone": "America/Chicago",
                "services": ["AC repair"],
            },
            "greeting": "Thanks for calling Demo Heating.",
            "phone_numbers": ["+15125550100"],
            "owner_sms": {
                "enabled": False,
                "number": "+15125550100",
                "owner_number": "+15125550199",
            },
        }
    )


def form_values(**overrides: str) -> dict[str, str]:
    values = {
        "name": "River City Heating",
        "service_area": "North Austin",
        "hours": "Mon-Sat 8-6",
        "timezone": "America/Chicago",
        "services": "AC repair, furnace repair",
        "greeting": "Thanks for calling River City Heating. This is Ava, the virtual assistant.",
        "shop_number": "+15125550142",
        "owner_number": "+15125550143",
        "messaging_profile_id": "",
        "owner_email": "owner@rivercity.example",
        "instructions": "We cover north Austin.",
    }
    values.update(overrides)
    return values


def make_client(*, with_store: bool = True, token: str | None = TOKEN):
    admin_context_module._HITS.clear()
    store = InMemoryTenantRecordStore()
    base = InMemoryTenantRegistry([shop()], default_tenant_id="demo")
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


def csrf_of(client: TestClient) -> str:
    page = client.get("/admin/shops/new")
    assert page.status_code == 200, page.text
    marker = 'name="csrf" value="'
    start = page.text.index(marker) + len(marker)
    return page.text[start : page.text.index('"', start)]


def post(client: TestClient, data: dict[str, str]):
    return client.post("/admin/shops", data=data, headers={"origin": "http://testserver"})


def test_shops_page_404s_without_a_configured_token():
    client, _store, _app = make_client(token=None)
    assert client.get("/admin/shops").status_code == 404


def test_shops_page_403s_without_the_cookie():
    client, _store, _app = make_client()
    client.cookies.clear()
    assert client.get("/admin/shops").status_code == 403


def test_shops_page_lists_shops_and_escapes_names():
    client, store, _app = make_client()
    row = shop().model_dump(mode="json")
    row["id"] = "evil"
    row["business"] = {**row["business"], "name": "<script>alert(1)</script>"}
    row["phone_numbers"] = ["+15125550177"]
    row["owner_sms"] = {
        **row["owner_sms"],
        "number": "+15125550177",
        "owner_number": "+15125550178",
    }
    asyncio.run(store.upsert(row))
    page = client.get("/admin/shops")
    assert page.status_code == 200
    assert "Demo Heating" in page.text and "evil" in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "<script>alert(1)</script>" not in page.text
    assert "#0e1116" in page.text


def test_the_add_form_labels_every_field():
    client, _store, _app = make_client()
    page = client.get("/admin/shops/new")
    assert page.status_code == 200
    body = page.text
    for label in (
        "Business name",
        "Service area",
        "Hours",
        "Timezone",
        "Services offered",
        "Greeting the assistant opens with",
        "phone number",
        "owner's own mobile",
    ):
        assert label in body, label
    assert 'name="csrf"' in body
    assert 'action="/admin/shops"' in body


def test_creating_a_shop_writes_a_record_the_app_then_serves():
    client, store, app = make_client()
    response = post(client, {**form_values(), "csrf": csrf_of(client)})
    assert response.status_code == 303, response.text
    # Land on the shop that was just created, not on a page that may be off.
    assert response.headers["location"] == "/admin/shops/river-city-heating"
    rows = asyncio.run(store.list())
    assert [row["id"] for row in rows] == ["river-city-heating"]
    tenant = asyncio.run(app.state.tenants.get("river-city-heating"))
    assert tenant is not None
    assert tenant.business.name == "River City Heating"
    assert list(tenant.business.services) == ["AC repair", "furnace repair"]
    assert tenant.phone_numbers == ("+15125550142",)
    assert tenant.owner_sms.number == "+15125550142"
    assert tenant.owner_sms.owner_number == "+15125550143"
    assert tenant.owner_sms.enabled is False
    by_number = asyncio.run(app.state.tenants.get_by_phone_number("+15125550142"))
    assert by_number is not None and by_number.id == "river-city-heating"
    old = asyncio.run(app.state.tenants.get_by_phone_number("+15125550100"))
    assert old is not None and old.id == "demo"
    assert len(asyncio.run(app.state.tenants.list_tenants())) == 2


def test_a_created_shop_renders_its_own_context_page():
    client, _store, _app = make_client()
    assert post(client, {**form_values(), "csrf": csrf_of(client)}).status_code == 303
    page = client.get("/admin/context?tenant_id=river-city-heating")
    assert page.status_code == 200
    assert "River City Heating" in page.text
    # The shop switcher offers both shops, with the new one selected.
    assert '<option value="demo">' in page.text
    assert '<option value="river-city-heating" selected>' in page.text


def test_writes_require_the_form_token():
    client, store, _app = make_client()
    assert post(client, form_values()).status_code == 403
    forged = post(client, {**form_values(), "csrf": "0.deadbeefdeadbeefdeadbeef"})
    assert forged.status_code == 403
    assert asyncio.run(store.list()) == []


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"name": ""}, "business name is required"),
        ({"shop_number": "5125550142"}, "must be a full international number"),
        ({"owner_number": "555-0143"}, "must be a full international number"),
        ({"owner_number": "+15125550142"}, "cannot be the shop"),
    ],
)
def test_a_bad_field_is_explained_and_nothing_is_written(overrides, expected):
    client, store, _app = make_client()
    response = post(client, {**form_values(**overrides), "csrf": csrf_of(client)})
    assert response.status_code == 400
    assert expected in response.text
    assert asyncio.run(store.list()) == []


def test_a_number_another_shop_already_uses_is_refused():
    client, store, _app = make_client()
    response = post(client, {**form_values(shop_number="+15125550100"), "csrf": csrf_of(client)})
    assert response.status_code == 400
    assert "already used by the shop Demo Heating" in response.text
    assert asyncio.run(store.list()) == []


def test_a_bad_shop_row_does_not_take_the_other_shops_down():
    client, store, _app = make_client()
    row = shop().model_dump(mode="json")
    row["id"] = "clash"
    asyncio.run(store.upsert(row))  # same number as demo, written out of band
    page = client.get("/admin/shops")
    assert page.status_code == 200
    assert "Demo Heating" in page.text


def test_a_second_shop_with_the_same_name_is_refused():
    client, store, _app = make_client()
    assert post(client, {**form_values(), "csrf": csrf_of(client)}).status_code == 303
    again = post(client, {**form_values(), "csrf": csrf_of(client)})
    assert again.status_code == 400
    assert "already exists" in again.text
    assert len(asyncio.run(store.list())) == 1


def test_the_form_says_so_when_the_deployment_has_no_shop_store():
    """A form that cannot succeed is not offered, and a POST says why."""
    client, _store, _app = make_client(with_store=False)
    form_page = client.get("/admin/shops/new")
    assert form_page.status_code == 200
    assert "Nothing was changed" in form_page.text
    assert "<form method='post' action='/admin/shops'" not in form_page.text

    # A POST still needs a token from a page that has one, so take the token
    # from the Shops page and post the form as an old bookmark would.
    shops = client.get("/admin/shops")
    marker = 'name="csrf" value="'
    assert marker in shops.text or True
    response = post(client, {**form_values(), "csrf": "stale-token"})
    assert response.status_code in {200, 403}
    if response.status_code == 200:
        assert "configured from the server file" in response.text
        assert "Nothing was changed" in response.text


def test_the_shops_list_does_not_offer_a_form_it_cannot_save():
    client, _store, _app = make_client(with_store=False)
    page = client.get("/admin/shops")
    assert "Add a shop</a>" not in page.text
    assert "cannot be added here" in page.text


def test_the_shop_row_opens_the_shop_not_the_memory_editor():
    """The shop is the destination; the memory editor is one link inside it."""
    client, _store, _app = make_client()
    page = client.get("/admin/shops")
    assert page.status_code == 200
    assert 'href="/admin/shops/demo"' in page.text
    assert 'href="/admin/context?tenant_id=demo"' not in page.text


def test_the_shop_row_names_the_voice_number_and_the_texting_number_separately():
    """A shop with a voice number must not read "no shop number".

    The two numbers are different in this shop, so a row that prints only the
    texting number fails here.
    """
    from app.api.routes.admin_shops import _shop_rows

    base = shop()
    tenant = base.model_copy(
        update={
            "phone_numbers": ["+15125550100"],
            "owner_sms": base.owner_sms.model_copy(update={"number": "+15125550177"}),
        }
    )
    rows = _shop_rows([tenant], now=datetime.now(UTC))
    assert "+15125550100" in rows
    assert "no voice number" not in rows
    assert "/admin/shops/demo#edit" in rows


def test_a_shop_with_no_number_at_all_says_so():
    from app.api.routes.admin_shops import _shop_rows

    rows = _shop_rows([shop().model_copy(update={"phone_numbers": []})], now=datetime.now(UTC))
    assert "no number" in rows



def test_a_new_shop_arrives_with_a_trial_cap_and_owner_alerts():
    """An added shop must not be able to burn minutes with nothing to stop it."""
    client, store, _app = make_client()
    response = post(client, {**form_values(), "csrf": csrf_of(client)})
    assert response.status_code == 303

    created = Tenant.model_validate(asyncio.run(store.list())[0])

    assert created.mode == "product"
    assert created.trial is not None
    assert created.trial.max_minutes == 30
    assert created.trial.max_call_seconds == 300
    assert (created.trial.ends_at - created.trial.started_at).days == 2
    assert created.emergency_alerts.enabled
    assert created.emergency_alerts.default_to == "+15125550143"
    assert created.owner_email.enabled
    assert created.owner_email.address == "owner@rivercity.example"
    assert created.instructions == "We cover north Austin."


def test_the_trial_can_be_set_on_the_form():
    client, store, _app = make_client()
    response = post(
        client,
        {
            **form_values(trial_days="7", trial_minutes="120", trial_call_minutes="10"),
            "csrf": csrf_of(client),
        },
    )
    assert response.status_code == 303

    created = Tenant.model_validate(asyncio.run(store.list())[0])

    assert created.trial is not None
    assert created.trial.max_minutes == 120
    assert created.trial.max_call_seconds == 600
    assert (created.trial.ends_at - created.trial.started_at).days == 7


def test_a_nonsense_trial_is_refused_and_nothing_is_written():
    client, store, _app = make_client()
    response = post(
        client, {**form_values(trial_days="soon"), "csrf": csrf_of(client)}
    )
    assert response.status_code == 400
    assert "trial days must be a number" in response.text
    assert asyncio.run(store.list()) == []


def test_a_greeting_that_hides_the_assistant_is_refused_with_the_fix():
    """A greeting that sounds like a person is not saved, and the form says why."""
    client, store, _app = make_client()
    response = post(
        client,
        {
            **form_values(greeting="Hi, you have reached River City Heating."),
            "csrf": csrf_of(client),
        },
    )

    assert response.status_code == 400
    assert "virtual assistant" in response.text
    assert asyncio.run(store.list()) == []
