"""One shop, one page: its numbers, its verification, its clients, its calls.

The three standalone screens that used to hold this are gone. These tests hold
the shop page to the same promises: it reads the real store, it says which shop
a thing belongs to, and a failure is shown rather than swallowed.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.admin.setup import InMemorySetupStore
from app.agent.intake import CallIntake
from app.api.routes import admin_clients, admin_network
from app.api.routes.admin_onboarding import router
from app.core.config import Settings
from app.owner_auth import hash_password
from app.reporting.report import CallReport
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from app.unified_sms.models import Contact, StaffRequest
from app.unified_sms.store import InMemoryContactMemoryStore

TOKEN = "operator-token"


@pytest.fixture(autouse=True)
def _clean_cache():
    """No cached carrier answer survives a test."""
    from app.api.routes import admin_onboarding

    admin_onboarding._OWNED_CACHE.clear()
    yield
    admin_onboarding._OWNED_CACHE.clear()
PASSWORD = "synthetic-test-password-only"


class Store(InMemoryContactMemoryStore):
    def __init__(self, contacts=(), requests=(), fail=False):
        super().__init__()
        self._contacts = list(contacts)
        self._requests = list(requests)
        self.fail = fail

    async def contacts(self, tenant_id, limit=50):
        if self.fail:
            raise RuntimeError("database is down")
        return [c for c in self._contacts if c.tenant_id == tenant_id][:limit]

    async def requests(self, tenant_id, status=None, limit=50):
        return [r for r in self._requests if r.tenant_id == tenant_id][:limit]


def shop(tenant_id: str = "shop-a", number: str = "+13175587752") -> Tenant:
    return Tenant(
        id=tenant_id,
        business={"name": "Northside Heating", "timezone": "America/New_York"},
        dashboard_password_hash=hash_password(PASSWORD),
        owner_sms={
            "enabled": True,
            "number": number,
            "owner_number": "+15550001111",
            "messaging_profile_id": f"profile-{tenant_id}",
        },
    )


def build(tmp_path: Path, store=None, tenants=None) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.include_router(admin_clients.router)
    app.include_router(admin_network.router)
    app.state.settings = Settings(
        _env_file=None,
        owner_dashboard_token=TOKEN,
        telnyx_api_key="telnyx-key",
        public_base_url="https://shop.example.test",
        call_log_path=tmp_path / "calls.jsonl",
        call_state_database_url=None,
    )
    app.state.tenants = InMemoryTenantRegistry(tenants or [shop()])
    app.state.setup_store = InMemorySetupStore()
    app.state.unified_sms_store = store
    return app


async def page(app, path="/admin/shops/shop-a"):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        return await client.get(path)


def contact(phone="+13175550142", name="Dana", address="18 Elm St") -> Contact:
    facts = {}
    if name:
        facts["name"] = name
    if address:
        facts["service_address"] = address
    return Contact(
        tenant_id="shop-a", phone=phone, facts=facts,
        updated_at=datetime(2026, 12, 10, 9, 30, tzinfo=UTC),
    )


def request_row(ref="REQ1", tenant_id="shop-a") -> StaffRequest:
    return StaffRequest(
        request_id="req-12345678", ref=ref, tenant_id=tenant_id, phone="+13175550142",
        description="Furnace blowing cold air", status="confirmed", urgency="urgent",
    )


def call(tenant_id="shop-a", caller="Jordan", seconds=42.0) -> CallReport:
    intake = CallIntake(caller_name=caller, urgency="urgent", issue_summary="AC not cooling")
    return CallReport(
        call_id=f"call-{tenant_id}-{caller}",
        channel="phone",
        tenant_id=tenant_id,
        business_name="Northside Heating",
        caller_number="+15551234567",
        called_number="+13175587752",
        end_reason="remote",
        billed_seconds=seconds,
        ended_at=datetime(2026, 12, 10, 15, 30, tzinfo=UTC),
        intake=intake,
        missing_for_booking=intake.missing_for_booking(),
        appointment_calendar_ref=None,
    )


def write_calls(path: Path, *reports: CallReport) -> None:
    path.write_text("".join(r.model_dump_json() + "\n" for r in reports), encoding="utf-8")


async def test_the_shop_page_carries_its_clients_and_requests(tmp_path) -> None:
    store = Store([contact(), contact("+13175550999", name=None, address=None)], [request_row()])
    body = (await page(build(tmp_path, store))).text
    assert "Dana" in body and "+13175550142" in body and "18 Elm St" in body
    assert "not given" in body  # the unnamed number, honestly unnamed
    assert "REQ1" in body and "Furnace blowing cold air" in body


async def test_the_shop_page_carries_its_own_calls_and_links_the_change_log(tmp_path) -> None:
    app = build(tmp_path, Store())
    write_calls(app.state.settings.call_log_path, call(), call(tenant_id="client", caller="Casey"))
    body = (await page(app)).text
    assert "Jordan" in body
    assert "Casey" not in body  # another shop's call is not this shop's business
    assert 'href="/admin/changelog?tenant_id=shop-a"' in body
    assert 'href="/admin/calls"' in body


async def test_a_broken_store_is_shown_not_swallowed(tmp_path) -> None:
    body = (await page(build(tmp_path, Store(fail=True)))).text
    assert "did not answer just now" in body
    assert "Nothing below was changed" in body


async def test_no_store_says_so_instead_of_showing_an_empty_list(tmp_path) -> None:
    body = (await page(build(tmp_path, None))).text
    assert "Contact memory is not configured" in body


async def test_the_shop_page_still_works_with_no_clients_and_no_calls(tmp_path) -> None:
    body = (await page(build(tmp_path, Store()))).text
    assert "Nobody has texted this shop yet" in body
    assert "No requests recorded" in body
    assert "No saved calls in this view" in body


async def test_one_shop_cannot_see_another_shops_clients(tmp_path) -> None:
    store = Store([contact()], [request_row()])
    app = build(tmp_path, store, tenants=[shop("shop-a"), shop("shop-b", number="+13175587753")])
    body = (await page(app, "/admin/shops/shop-b")).text
    assert "+13175550142" not in body
    assert "REQ1" not in body


@pytest.mark.parametrize("path", ["/admin/numbers", "/admin/verifications"])
async def test_the_retired_network_screens_redirect(tmp_path, path: str) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=build(tmp_path, Store())),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        response = await client.get(path, follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/admin/shops"


async def test_nothing_on_the_page_is_a_stray_quote(tmp_path) -> None:
    """A lone quote in the markup renders as a visible character to an operator."""
    import re

    body = (await page(build(tmp_path, Store([contact()], [request_row()])))).text
    visible = [text.strip() for text in re.findall(r">([^<]*)<", body)]
    assert '"' not in visible
    assert "'" not in visible


async def test_the_request_details_are_shown_whole(tmp_path) -> None:
    """An address cut mid-word cannot be called back at."""
    long_description = (
        "Name: Marcus Lee; Callback: +13179349288 (unverified); "
        "Address: 88 Oak Ridge Drive, Carmel; No heat since last night"
    )
    job = StaffRequest(
        request_id="req-87654321", ref="REQ9", tenant_id="shop-a", phone="+13179349288",
        description=long_description, status="pending_staff_review",
    )
    body = (await page(build(tmp_path, Store([contact()], [job])))).text
    assert "88 Oak Ridge Drive, Carmel" in body
    assert "No heat since last night" in body


async def test_the_call_issue_is_shown_whole(tmp_path) -> None:
    app = build(tmp_path, Store())
    report = call()
    object.__setattr__(
        report.intake,
        "issue_summary",
        "Furnace short-cycling and the upstairs thermostat reads 61 degrees",
    )
    write_calls(app.state.settings.call_log_path, report)
    body = (await page(app)).text
    assert "the upstairs thermostat reads 61 degrees" in body


async def test_the_live_number_is_the_one_the_page_names(tmp_path) -> None:
    app = build(tmp_path, Store())
    body = (await page(app)).text
    assert "Calls come in on +13175587752" in body
    assert "Texts come in on +13175587752" in body
    assert "The setup record says the number bought was" not in body


async def test_two_different_numbers_are_named_as_a_mismatch(tmp_path) -> None:
    app = build(tmp_path, Store())
    await app.state.setup_store.record(
        "shop-a", "number_bought", "done", detail="+13175550142", actor="you"
    )
    body = (await page(app)).text
    assert "the number bought was +13175550142" in body
    assert "configured for +13175587752" in body
    assert "Calls and texts use +13175587752" in body


async def test_the_page_names_what_the_carrier_says_the_account_owns(tmp_path, monkeypatch):
    """A restart inside the buy window loses our bookkeeping, not the carrier's."""
    from app.telephony import provisioning

    app = build(tmp_path, Store(fail=True))  # the store raises, as a restart looks

    async def owned(key, **kwargs):
        return provisioning.Result(
            ok=True,
            data={
                "phone_numbers": [
                    {"phone_number": "+13175589999", "status": "active"},
                    {"phone_number": "+13175587752", "status": "active"},
                ]
            },
        )

    monkeypatch.setattr(provisioning, "list_owned_numbers", owned)
    body = (await page(app)).text
    assert "Numbers Telnyx says this account owns" in body
    assert "+13175589999" in body
    assert "Telnyx confirms the account owns" in body
    assert "if one of those was just bought" in body


async def test_the_page_says_so_when_the_carrier_will_not_list_numbers(tmp_path, monkeypatch):
    from app.telephony import provisioning

    app = build(tmp_path, Store())

    async def refused(key, **kwargs):
        return provisioning.Result(ok=False, error="Telnyx refused: unauthorized")

    monkeypatch.setattr(provisioning, "list_owned_numbers", refused)
    body = (await page(app)).text
    assert "would not list this account&#39;s numbers" in body or "would not list" in body
    assert "Telnyx refused: unauthorized" in body


async def test_an_unreadable_carrier_body_is_not_you_own_nothing(tmp_path, monkeypatch):
    """A 200 we cannot parse must never be stated as fact."""
    from app.telephony import provisioning

    app = build(tmp_path, Store())

    async def empty_ok(key, **kwargs):
        return provisioning.Result(ok=True, data=None)

    monkeypatch.setattr(provisioning, "list_owned_numbers", empty_ok)
    body = (await page(app)).text
    assert "could not be read" in body
    assert "owns no numbers" not in body
    assert "Nothing is being claimed" in body


async def test_the_verdict_comes_from_a_filtered_question(tmp_path, monkeypatch):
    """With more numbers than one page, the verdict must not come from the page."""
    from app.telephony import provisioning

    app = build(tmp_path, Store())

    async def listed(key, *, number=None, **kwargs):
        if number == "+13175587752":
            return provisioning.Result(
                ok=True, data={"phone_numbers": [{"phone_number": number, "status": "active"}]}
            )
        # a full page that does not contain this shop's number
        return provisioning.Result(
            ok=True,
            data={
                "phone_numbers": [
                    {"phone_number": f"+1317559{i:04d}", "status": "active"} for i in range(50)
                ]
            },
        )

    monkeypatch.setattr(provisioning, "list_owned_numbers", listed)
    body = (await page(app)).text
    assert "Telnyx confirms the account owns +13175587752" in body
    assert "does not list" not in body
    assert "first page" in body


async def test_shop_calls_show_missing_and_nonfinite_lengths_as_unknown(tmp_path, monkeypatch):
    from app.api.routes import admin_onboarding
    from app.telephony.provisioning import Result

    async def owned(*args, **kwargs):
        return Result(ok=True, data={"phone_numbers": []})

    monkeypatch.setattr(admin_onboarding.provisioning, "list_owned_numbers", owned)
    app = build(tmp_path)
    rows = [call(caller="Missing", seconds=None).model_dump_json(),
            call(caller="Invalid", seconds=None).model_dump_json()
            .replace('"billed_seconds":null', '"billed_seconds":Infinity')]
    app.state.settings.call_log_path.write_text("\n".join(rows) + "\n")
    response = await page(app)
    assert response.status_code == 200
    # The shop page carries the call log inline, so each unknown length can
    # appear in more than one section.
    assert response.text.count('data-label="Length">Unknown') >= 2


async def test_shop_shows_configured_trial_terms_and_usage_status(tmp_path, monkeypatch):
    from datetime import timedelta

    from app.api.routes import admin_onboarding
    from app.telephony.provisioning import Result

    async def owned(*args, **kwargs):
        return Result(ok=True, data={"phone_numbers": []})

    monkeypatch.setattr(admin_onboarding.provisioning, "list_owned_numbers", owned)
    now = datetime.now(UTC)
    ends = now + timedelta(days=1)
    tenant = shop().model_copy(update={"trial": None}).model_dump()
    tenant["trial"] = {"started_at": now - timedelta(days=1), "ends_at": ends,
                       "max_minutes": 2, "max_call_seconds": 30}
    app = build(tmp_path, tenants=[Tenant.model_validate(tenant)])
    result = await page(app)
    assert result.status_code == 200
    assert "Configured total: 2 minutes" in result.text
    assert ends.strftime("%d %b %Y, %H:%M UTC") in result.text
    assert "Usage unavailable. No durable report store" in result.text
    assert "Do not start a capped pilot" in result.text


async def test_a_shop_table_outage_still_routes_calls_to_the_last_good_shops():
    """A database that is not answering must not turn calls into errors.

    The registry already kept the last good snapshot for a bad row; an outage
    raised out of the read instead, which failed the incoming-call webhook.
    """
    from app.tenants.db_registry import DbTenantRegistry
    from app.tenants.models import Tenant
    from app.tenants.registry import InMemoryTenantRegistry

    class FlakyStore:
        def __init__(self) -> None:
            self.fail = False

        async def list(self):
            if self.fail:
                raise RuntimeError("the shop table is not answering")
            return []

    tenant = Tenant.model_validate(
        {
            "id": "shop-a",
            "business": {"name": "Shop A", "timezone": "America/Chicago"},
            "phone_numbers": ["+13175587752"],
        }
    )
    store = FlakyStore()
    registry = DbTenantRegistry(InMemoryTenantRegistry([tenant]), store, ttl_seconds=0)

    first = await registry.get_by_phone_number("+13175587752")
    assert first is not None and first.id == "shop-a"

    store.fail = True
    during_outage = await registry.get_by_phone_number("+13175587752")
    assert during_outage is not None and during_outage.id == "shop-a"
    assert [item.id for item in await registry.list_tenants()] == ["shop-a"]
