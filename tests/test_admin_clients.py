"""The client list is part of a shop's record now, not a page of its own."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api.routes.admin_clients import router
from app.tenants.registry import InMemoryTenantRegistry
from tests.test_customer_texts import shop

TOKEN = "operator-token"


def app_with(tenants=True) -> FastAPI:
    app = FastAPI()
    app.state.settings = SimpleNamespace(owner_dashboard_token=SecretStr(TOKEN))
    app.state.tenants = InMemoryTenantRegistry([shop()] if tenants else [])
    app.include_router(router)
    return app


async def get(app, path, **kwargs):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        return await client.get(path, **kwargs)


@pytest.mark.parametrize(
    ("path", "where"),
    [
        ("/admin/clients", "/admin/shops"),
        ("/admin/clients?tenant_id=shop-a", "/admin/shops/shop-a"),
    ],
)
async def test_the_old_client_page_sends_you_to_the_shop(path: str, where: str) -> None:
    page = await get(app_with(), path, follow_redirects=False)
    assert page.status_code == 307
    assert page.headers["location"] == where


async def test_the_old_client_page_still_needs_a_login() -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app_with()), base_url="https://testserver"
    ) as client:
        page = await client.get("/admin/clients", follow_redirects=False)
    # Refused before the redirect: the old URL does not become a way in.
    assert page.status_code == 403
    assert "location" not in page.headers
