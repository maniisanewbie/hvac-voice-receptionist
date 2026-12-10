"""The clients screen: real customers, real empty state, an honest failure."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api.routes.admin_clients import router
from app.tenants.registry import InMemoryTenantRegistry
from app.unified_sms.models import Contact, StaffRequest
from app.unified_sms.store import InMemoryContactMemoryStore
from tests.test_customer_texts import shop

TOKEN = "operator-token"


class Store(InMemoryContactMemoryStore):
    def __init__(self, contacts, requests=()):
        super().__init__()
        self._contacts = list(contacts)
        self._requests = list(requests)
        self.fail = False

    async def contacts(self, tenant_id, limit=50):
        if self.fail:
            raise RuntimeError("database is down")
        return [c for c in self._contacts if c.tenant_id == tenant_id][:limit]

    async def requests(self, tenant_id, limit=100):
        return [r for r in self._requests if r.tenant_id == tenant_id][:limit]


def contact(phone: str, name: str | None = None, opted_out: bool = False) -> Contact:
    facts = {"name": name} if name else {}
    return Contact(
        tenant_id="shop-a", phone=phone, facts=facts, opted_out=opted_out,
        updated_at=datetime(2026, 12, 10, 9, 30, tzinfo=UTC),
    )


def app_with(store, tenants=True) -> FastAPI:
    app = FastAPI()
    app.state.settings = SimpleNamespace(owner_dashboard_token=SecretStr(TOKEN))
    app.state.tenants = InMemoryTenantRegistry([shop()] if tenants else [])
    app.state.unified_sms_store = store
    app.include_router(router)
    return app


async def get(app, path="/admin/clients"):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        return await client.get(path)


async def test_each_customer_is_listed_with_what_we_know() -> None:
    job = StaffRequest(
        request_id="req-12345678", ref="REQ1", tenant_id="shop-a", phone="+13175550142",
        description="Furnace blowing cold air", status="confirmed",
    )
    store = Store([contact("+13175550142", "Dana"), contact("+13175550999")], [job])
    page = await get(app_with(store))
    assert page.status_code == 200
    assert "Dana" in page.text and "+13175550142" in page.text
    assert "no name yet" in page.text  # the second number, honestly unnamed
    assert ">1<" in page.text  # one open job on Dana's row
    assert "/admin/context?tenant_id=shop-a" in page.text
    assert 'data-label=""' not in page.text


async def test_an_opted_out_number_says_so() -> None:
    page = await get(app_with(Store([contact("+13175550142", "Dana", opted_out=True)])))
    assert "opted out" in page.text


async def test_the_empty_state_says_how_a_customer_appears() -> None:
    page = await get(app_with(Store([])))
    assert "No customers yet" in page.text
    assert "first time it" in page.text


async def test_a_broken_memory_shows_what_to_do_instead_of_a_500() -> None:
    store = Store([])
    store.fail = True
    page = await get(app_with(store))
    assert page.status_code == 200
    assert "did not answer just now" in page.text
    assert "try again in a minute" in page.text


async def test_the_screen_is_behind_the_admin_token() -> None:
    app = app_with(Store([]))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as anon:
        refused = await anon.get("/admin/clients")
    assert refused.status_code in {401, 403}


async def test_the_tab_row_links_the_five_screens_and_two_utilities() -> None:
    page = await get(app_with(Store([])))
    for href in (
        "/admin",
        "/admin/queue",
        "/admin/shops",
        "/admin/money",
        "/admin/health",
        "/admin/consoles",
        "/admin/changelog",
    ):
        assert f'href="{href}"' in page.text, href
    # The eleven-area nav is retired: these are no longer destinations.
    for gone in ("/admin/numbers", "/admin/verifications", "/admin/clients"):
        assert f'href="{gone}"' not in page.text, gone


@pytest.mark.parametrize("path", ["/admin/clients", "/admin/clients?tenant_id=shop-a"])
async def test_the_shop_can_be_chosen(path: str) -> None:
    page = await get(app_with(Store([contact("+13175550142", "Dana")])), path)
    assert page.status_code == 200


async def test_it_reads_the_real_store_within_its_own_limit() -> None:
    """The real store refuses a limit above 100; the page must ask for a legal one."""
    real = InMemoryContactMemoryStore()
    await real.upsert_contact("shop-a", "+13175550142", "customer")
    page = await get(app_with(real))
    assert page.status_code == 200
    assert "+13175550142" in page.text
    assert "did not answer" not in page.text
