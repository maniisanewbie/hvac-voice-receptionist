"""Every admin write that can fail says so on the page, never as a bare 500."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api.routes.admin_inbox import router as inbox_router
from app.api.routes.admin_shops import router as shops_router
from app.sms_inbox import UNASSIGNED, InMemorySmsInbox
from app.tenants.registry import InMemoryTenantRegistry
from app.tenants.store import InMemoryTenantRecordStore
from tests.test_customer_texts import shop

TOKEN = "operator-token"


class BrokenStore:
    """A memory that accepts nothing, the way a dead database behaves."""

    async def upsert_contact(self, *a, **k):
        raise RuntimeError("connection refused")

    async def add_event(self, *a, **k):
        raise RuntimeError("connection refused")


class HealthyStore(BrokenStore):
    async def upsert_contact(self, *a, **k):
        return None

    async def add_event(self, *a, **k):
        return None


def app_with(store) -> FastAPI:
    app = FastAPI()
    app.state.settings = SimpleNamespace(
        owner_dashboard_token=SecretStr(TOKEN), sms_shared_number="+13175550000"
    )
    app.state.tenants = InMemoryTenantRegistry([shop()])
    app.state.unified_sms_store = store
    app.state.tenant_store = InMemoryTenantRecordStore()
    app.state.sms_inbox = InMemorySmsInbox()
    app.include_router(inbox_router)
    app.include_router(shops_router)
    return app


async def seed(app) -> None:
    await app.state.sms_inbox.add("inbox-1", "+13175550901", "my heat is out", UNASSIGNED)


async def post(app, path, data):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        page = await client.get("/admin/inbox")
        csrf = page.text.split('name="csrf" value="')[1].split('"')[0]
        return await client.post(
            path, data={**data, "csrf": csrf}, headers={"origin": "https://testserver"}
        )


async def test_a_dead_memory_on_assign_lands_on_the_page_with_what_to_do() -> None:
    app = app_with(BrokenStore())
    await seed(app)
    response = await post(app, "/admin/inbox/assign", {"item_id": "inbox-1", "tenant_id": "shop-a"})
    assert response.status_code == 303
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert "could not be saved as a client" in query["err"][0]
    assert "Nothing was changed" in query["err"][0]
    # the text is still waiting, so a retry can work
    assert (await app.state.sms_inbox.get("inbox-1")).status == UNASSIGNED


async def test_the_page_renders_that_error_as_a_banner() -> None:
    app = app_with(BrokenStore())
    await seed(app)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        page = await client.get("/admin/inbox?err=That+number+could+not+be+saved+just+now.")
    assert "could not be saved just now" in page.text
    assert 'class="banner err"' in page.text


async def test_a_healthy_assign_moves_the_text() -> None:
    app = app_with(HealthyStore())
    await seed(app)
    response = await post(app, "/admin/inbox/assign", {"item_id": "inbox-1", "tenant_id": "shop-a"})
    assert response.status_code == 303
    assert "msg=" in response.headers["location"]
    assert (await app.state.sms_inbox.get("inbox-1")).status == "assigned"

# Shop creation's invalid input is covered where it belongs: tests/test_admin_shops.py
# exercises every refused field, the duplicate number, the duplicate name and the
# missing store, each asserting the form comes back with a banner and nothing written.


class StuckInbox(InMemorySmsInbox):
    """An inbox that saves the contact but cannot move the text."""

    async def assign(self, *_a, **_k):
        raise RuntimeError("connection refused")


async def test_an_assign_that_moves_nothing_says_what_did_change() -> None:
    """The contact row is written before the text is moved, so the page must not
    claim nothing changed: the number now routes to that shop."""
    app = app_with(HealthyStore())
    app.state.sms_inbox = StuckInbox()
    await app.state.sms_inbox.add("inbox-1", "+13175550901", "my heat is out", UNASSIGNED)

    response = await post(app, "/admin/inbox/assign", {"item_id": "inbox-1", "tenant_id": "shop-a"})
    assert response.status_code == 303
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert "now saved as a client of that shop" in query["err"][0]
    assert "still waiting here" in query["err"][0]
    assert "Nothing was changed" not in query["err"][0]
    assert (await app.state.sms_inbox.get("inbox-1")).status == UNASSIGNED
