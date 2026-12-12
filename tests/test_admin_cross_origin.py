"""A cross-site form post is recorded, not refused, on this platform.

The guard used to refuse. On Azure Container Apps the ingress rewrites Host and
X-Forwarded-Host to the internal name, so a real browser's Origin never matches
and every form post, the admin login included, came back "Cross-origin form post
refused". These tests pin the behaviour that replaced it: the write goes through,
and the mismatch is logged so it is visible. What stops another site is the
SameSite=strict session cookie and the HMAC form token, neither of which another
site can produce.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import admin_context as admin_context_module
from app.api.routes.admin import router as admin_router
from app.api.routes.admin_context import _csrf
from app.api.routes.admin_context import router as admin_context_router
from app.api.routes.admin_inbox import router as admin_inbox_router
from app.api.routes.admin_onboarding import router as admin_onboarding_router
from app.api.routes.admin_shops import router as admin_shops_router
from app.core.config import Settings
from app.tenants.db_registry import DbTenantRegistry
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from app.tenants.store import InMemoryTenantRecordStore

TOKEN = "test-admin-token"
SAME = "http://testserver"
OTHER = "https://evil.example"


def shop() -> Tenant:
    return Tenant.model_validate(
        {
            "id": "demo",
            "business": {"name": "Demo Heating", "timezone": "America/Chicago"},
            "phone_numbers": ["+15125550100"],
            "owner_sms": {"number": "+15125550100", "owner_number": "+15125550199"},
        }
    )


def make_client() -> tuple[TestClient, InMemoryTenantRecordStore]:
    admin_context_module._HITS.clear()
    store = InMemoryTenantRecordStore()
    app = FastAPI()
    app.state.settings = Settings(_env_file=None, owner_dashboard_token=TOKEN)
    app.state.tenants = DbTenantRegistry(
        InMemoryTenantRegistry([shop()], default_tenant_id="demo"), store
    )
    app.state.tenant_store = store
    for router in (
        admin_context_router,
        admin_shops_router,
        admin_onboarding_router,
        admin_inbox_router,
        admin_router,
    ):
        app.include_router(router)
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("admin_token", TOKEN)
    return client, store


def csrf() -> str:
    return _csrf(TOKEN)


def test_creating_a_shop_from_another_origin_is_allowed_and_logged(caplog):
    client, store = make_client()
    response = client.post(
        "/admin/shops",
        data={
            "csrf": csrf(),
            "name": "Cross Site Heating",
            "shop_number": "+15125550142",
            "owner_number": "+15125550143",
        },
        headers={"origin": OTHER},
    )
    assert response.status_code == 303
    assert "cross-site-heating" in store._rows
    assert "did not match request hosts" in caplog.text


def test_creating_a_shop_from_this_origin_still_works():
    client, store = make_client()
    response = client.post(
        "/admin/shops",
        data={
            "csrf": csrf(),
            "name": "Cross Site Heating",
            "shop_number": "+15125550142",
            "owner_number": "+15125550143",
        },
        headers={"origin": SAME},
    )
    assert response.status_code == 303
    assert "cross-site-heating" in store._rows


def test_buying_a_number_from_another_origin_is_allowed():
    client, _store = make_client()
    response = client.post(
        "/admin/shops/demo/buy",
        data={"csrf": csrf(), "number": "+15125550142", "confirm_amount": "x"},
        headers={"origin": OTHER},
    )
    assert response.status_code != 403


def test_wiring_a_shop_from_another_origin_is_allowed():
    client, _store = make_client()
    response = client.post(
        "/admin/shops/demo/wire", data={"csrf": csrf()}, headers={"origin": OTHER}
    )
    assert response.status_code != 403


def test_filing_a_verification_from_another_origin_is_allowed():
    client, _store = make_client()
    response = client.post(
        "/admin/shops/demo/verify",
        data={"csrf": csrf(), "business_name": "Demo Heating", "use_case": "customer_care"},
        headers={"origin": OTHER},
    )
    assert response.status_code != 403


def test_assigning_a_text_from_another_origin_is_allowed():
    client, _store = make_client()
    response = client.post(
        "/admin/inbox/assign",
        data={"csrf": csrf(), "item_id": "x", "tenant_id": "demo"},
        headers={"origin": OTHER},
    )
    assert response.status_code != 403


def test_signing_in_from_another_origin_still_signs_in():
    """The login form is the post that broke in production; it must go through."""
    client, _store = make_client()
    client.cookies.clear()
    response = client.post(
        "/admin/login", data={"token": TOKEN}, headers={"origin": OTHER}
    )
    assert response.status_code == 303
    assert response.cookies.get("admin_token") == TOKEN


def test_signing_in_from_this_origin_still_works():
    client, _store = make_client()
    client.cookies.clear()
    response = client.post("/admin/login", data={"token": TOKEN}, headers={"origin": SAME})
    assert response.status_code == 303
    assert response.cookies.get("admin_token") == TOKEN
