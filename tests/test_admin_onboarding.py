"""The shop page: search, the spend confirmation, wiring, and verification."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.admin.setup import InMemorySetupStore, PostgresSetupStore, checklist
from app.api.routes import admin_onboarding
from app.api.routes.admin_context import _HITS, _csrf
from app.api.routes.admin_onboarding import router
from app.core.config import Settings
from app.owner_auth import hash_password
from app.telephony.provisioning import Result
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry

TOKEN = "operator-token"
PASSWORD = "synthetic-test-password-only"
TERMS = "1.00 USD upfront + 1.00 USD per month"
COSTS = {"upfront_cost": "1.00", "monthly_cost": "1.00", "currency": "USD"}


@pytest.fixture(autouse=True)
def _clean_quotes(monkeypatch):
    """Isolate quotes and keep the owned-number card off the network."""
    async def fake_owned(*args, **kwargs):
        return Result(ok=True, data={"phone_numbers": []})

    monkeypatch.setattr(admin_onboarding.provisioning, "list_owned_numbers", fake_owned)
    admin_onboarding._OWNED_CACHE.clear()
    admin_onboarding._QUOTES.clear()
    _HITS.clear()
    yield
    admin_onboarding._OWNED_CACHE.clear()
    admin_onboarding._QUOTES.clear()
    _HITS.clear()


def shop(**values):
    data = {
        "id": "shop-a",
        "business": {"name": "Northside Heating", "timezone": "America/New_York"},
        "dashboard_password_hash": hash_password(PASSWORD),
        "owner_sms": {
            "enabled": True,
            "number": "+13175587752",
            "owner_number": "+15550001111",
            "messaging_profile_id": "profile-a",
        },
    }
    data.update(values)
    return Tenant(**data)


class TestOrderStore(PostgresSetupStore):
    __test__ = False

    def __init__(self):
        self.checklist = InMemorySetupStore()
        self.orders = {}

    async def load(self, tenant_id):
        return await self.checklist.load(tenant_id)

    async def record(self, *args, **kwargs):
        return await self.checklist.record(*args, **kwargs)

    async def claim_number_order(self, tenant, number, reference):
        if number in self.orders:
            return False
        self.orders[number] = (tenant, reference, "unconfirmed", "")
        return True

    async def set_number_order_status(self, number, reference, status, provider_id):
        tenant, saved_ref, _, _ = self.orders[number]
        assert saved_ref == reference
        self.orders[number] = (tenant, reference, status, provider_id)

    async def recent_number_orders(self, tenant):
        return [(number, ref, status, pid) for number, (shop, ref, status, pid)
                in self.orders.items() if shop == tenant]


def build(tenant=None, **settings_values):
    tenant = tenant or shop()
    app = FastAPI()
    app.include_router(router)
    values = dict(
        _env_file=None,
        owner_dashboard_token=TOKEN,
        telnyx_api_key="telnyx-key",
        telnyx_voice_connection_id="conn-9",
        public_base_url="https://shop.example.test",
    )
    values.update(settings_values)
    app.state.settings = Settings(**values)
    app.state.tenants = InMemoryTenantRegistry([tenant])
    app.state.setup_store = TestOrderStore()
    return app, tenant


def client_for(app):
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + TOKEN},
    )


def form_for(app, token=TOKEN):
    return {"csrf": _csrf(token)}


async def test_the_page_shows_the_checklist_and_the_forwarding_step_is_the_shops():
    app, tenant = build()
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}")
    assert page.status_code == 200
    assert "Setup checklist" in page.text
    assert "Forwarding is the one step that stays with the shop" in page.text
    assert "Number bought" in page.text and "not done" in page.text


async def test_search_shows_the_price_and_buys_nothing(monkeypatch):
    app, tenant = build()
    bought: list[str] = []

    async def fake_search(key, **kwargs):
        return Result(
            ok=True,
            data={
                "phone_numbers": [
                    {
                        "phone_number": "+13175550142",
                        "cost_information": {
                            "upfront_cost": "1.00",
                            "monthly_cost": "1.00",
                            "currency": "USD",
                        },
                    }
                ]
            },
        )

    async def fake_buy(key, number, **kwargs):
        bought.append(number)
        return Result(ok=True, data={"id": "order-1"})

    monkeypatch.setattr(admin_onboarding.provisioning, "search_numbers", fake_search)
    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", fake_buy)
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}?area_code=317")

    assert page.status_code == 200
    assert "+13175550142" in page.text
    assert "1.00 USD upfront + 1.00 USD per month" in page.text
    assert "to approve this order" in page.text
    assert bought == []


async def test_buying_without_the_exact_amount_buys_nothing(monkeypatch):
    app, tenant = build()
    bought: list[str] = []
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "search_numbers",
        lambda key, **k: _done(
            Result(
                ok=True,
                data={
                    "phone_numbers": [
                        {
                            "phone_number": "+13175550142",
                            "cost_information": COSTS,
                        }
                    ]
                },
            )
        ),
    )

    async def fake_buy(key, number, **kwargs):
        bought.append(number)
        return Result(ok=True, data={"id": "order-1"})

    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", fake_buy)
    async with client_for(app) as client:
        await client.get(f"/admin/shops/{tenant.id}?area_code=317")
        wrong = await client.post(
            f"/admin/shops/{tenant.id}/buy",
            data={
                **form_for(app),
                "number": "+13175550142",
                "quoted": TERMS,
                "confirm_amount": "1",
            },
        )
        missing = await client.post(
            f"/admin/shops/{tenant.id}/buy",
            data={**form_for(app), "number": "+13175550142", "quoted": TERMS},
        )

    assert wrong.status_code == 200 and "Nothing was bought" in wrong.text
    assert missing.status_code == 200 and "Nothing was bought" in missing.text
    assert bought == []


async def test_a_stale_quote_cannot_authorise_a_purchase(monkeypatch):
    app, tenant = build()
    bought: list[str] = []

    async def fake_buy(key, number, **kwargs):
        bought.append(number)
        return Result(ok=True, data={"id": "order-1"})

    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", fake_buy)
    async with client_for(app) as client:
        page = await client.post(
            f"/admin/shops/{tenant.id}/buy",
            data={
                **form_for(app),
                "number": "+13175550142",
                "quoted": TERMS,
                "confirm_amount": TERMS,
            },
        )
    assert "No quote for that number is held here" in page.text
    assert bought == []


async def test_a_quote_lost_to_a_restart_buys_nothing_and_says_so(monkeypatch):
    """A quote lives in this process only: after a restart it is simply gone."""
    app, tenant = build()
    bought: list[str] = []

    async def fake_search(key, **kwargs):
        return Result(
            ok=True,
            data={
                "phone_numbers": [
                    {
                        "phone_number": "+13175550142",
                        "cost_information": dict(COSTS),
                    }
                ]
            },
        )

    async def fake_buy(key, number, **kwargs):
        bought.append(number)
        return Result(ok=True, data={"id": "order-1"})

    monkeypatch.setattr(admin_onboarding.provisioning, "search_numbers", fake_search)
    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", fake_buy)
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}?area_code=317")
        assert TERMS in page.text
        # The restart: the page the operator still has open names a price this
        # process no longer holds. Nothing may be ordered from it.
        admin_onboarding._QUOTES.clear()
        after = await client.post(
            f"/admin/shops/{tenant.id}/buy",
            data={
                **form_for(app),
                "number": "+13175550142",
                "quoted": TERMS,
                "confirm_amount": TERMS,
            },
        )

    assert "Nothing was bought" in after.text
    assert "a restart clears them" in after.text
    assert bought == []


async def test_the_exact_amount_buys_the_number_and_records_the_step(monkeypatch):
    app, tenant = build()
    bought: list[str] = []
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "search_numbers",
        lambda key, **k: _done(
            Result(
                ok=True,
                data={
                    "phone_numbers": [
                        {
                            "phone_number": "+13175550142",
                            "cost_information": COSTS,
                        }
                    ]
                },
            )
        ),
    )

    async def fake_buy(key, number, **kwargs):
        bought.append(number)
        return Result(ok=True, data={"id": "order-1", "status": "success"})

    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", fake_buy)
    async with client_for(app) as client:
        await client.get(f"/admin/shops/{tenant.id}?area_code=317")
        response = await client.post(
            f"/admin/shops/{tenant.id}/buy",
            data={
                **form_for(app),
                "number": "+13175550142",
                "quoted": TERMS,
                "confirm_amount": TERMS,
            },
        )

    assert response.status_code == 200 and "Telnyx confirmed +13175550142" in response.text
    assert bought == ["+13175550142"]
    steps = {row["key"]: row for row in checklist(await app.state.setup_store.load(tenant.id))}
    assert steps["number_bought"]["done"] is True
    assert steps["number_bought"]["actor"] == "admin"


async def test_a_refused_purchase_shows_telnyx_own_message(monkeypatch):
    app, tenant = build()
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "search_numbers",
        lambda key, **k: _done(
            Result(
                ok=True,
                data={
                    "phone_numbers": [
                        {
                            "phone_number": "+13175550142",
                            "cost_information": COSTS,
                        }
                    ]
                },
            )
        ),
    )
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "buy_number",
        lambda key, number, **k: _done(
            Result(ok=False, status_code=422, error="Number is no longer available (10009)")
        ),
    )
    async with client_for(app) as client:
        await client.get(f"/admin/shops/{tenant.id}?area_code=317")
        response = await client.post(
            f"/admin/shops/{tenant.id}/buy",
            data={
                **form_for(app),
                "number": "+13175550142",
                "quoted": TERMS,
                "confirm_amount": TERMS,
            },
        )

    assert "Number is no longer available (10009)" in response.text


async def test_wiring_attaches_the_connection_sets_the_profile_and_wires_the_webhook(
    monkeypatch,
):
    app, tenant = build()
    calls: list[tuple] = []

    async def owned(key, **kwargs):
        return Result(
            ok=True,
            data={"phone_numbers": [{"id": "num-1", "phone_number": "+13175587752"}]},
        )

    async def voice(key, number_id, connection, **kwargs):
        calls.append(("voice", number_id, connection))
        return Result(ok=True, data={})

    async def profile(key, number_id, profile_id, **kwargs):
        calls.append(("profile", number_id, profile_id))
        return Result(ok=True, data={})

    async def webhook(key, profile_id, url, **kwargs):
        calls.append(("webhook", profile_id, url))
        return Result(ok=True, data={})

    monkeypatch.setattr(admin_onboarding.provisioning, "list_owned_numbers", owned)
    monkeypatch.setattr(admin_onboarding.provisioning, "attach_voice_connection", voice)
    monkeypatch.setattr(admin_onboarding.provisioning, "set_messaging_profile", profile)
    monkeypatch.setattr(admin_onboarding.provisioning, "set_profile_webhook", webhook)
    async with client_for(app) as client:
        response = await client.post(
            f"/admin/shops/{tenant.id}/wire", data=form_for(app)
        )

    assert response.status_code == 200 and "wired" in response.text.lower()
    assert calls == [
        ("voice", "num-1", "conn-9"),
        ("profile", "num-1", "profile-a"),
        ("webhook", "profile-a", "https://shop.example.test/webhooks/unified-sms"),
    ]
    steps = {row["key"]: row for row in checklist(await app.state.setup_store.load(tenant.id))}
    assert steps["connection_attached"]["done"] and steps["webhook_wired"]["done"]


async def test_wiring_without_the_connection_setting_says_which_one_is_missing(monkeypatch):
    app, tenant = build(telnyx_voice_connection_id=None)
    async with client_for(app) as client:
        response = await client.post(f"/admin/shops/{tenant.id}/wire", data=form_for(app))
    assert "TELNYX_VOICE_CONNECTION_ID is not set" in response.text


async def test_a_failed_webhook_shows_telnyx_own_message_and_records_the_failure(monkeypatch):
    app, tenant = build()

    async def owned(key, **kwargs):
        return Result(
            ok=True,
            data={"phone_numbers": [{"id": "num-1", "phone_number": "+13175587752"}]},
        )

    monkeypatch.setattr(admin_onboarding.provisioning, "list_owned_numbers", owned)
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "attach_voice_connection",
        lambda *a, **k: _done(Result(ok=True, data={})),
    )
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "set_messaging_profile",
        lambda *a, **k: _done(Result(ok=True, data={})),
    )
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "set_profile_webhook",
        lambda *a, **k: _done(Result(ok=False, error="webhook_url must be https")),
    )
    async with client_for(app) as client:
        response = await client.post(f"/admin/shops/{tenant.id}/wire", data=form_for(app))

    assert "webhook_url must be https" in response.text
    steps = {row["key"]: row for row in checklist(await app.state.setup_store.load(tenant.id))}
    assert steps["webhook_wired"]["status"] == "failed"


async def test_filing_the_verification_records_telnys_status(monkeypatch):
    app, tenant = build()
    seen: dict = {}

    async def verify(key, payload, **kwargs):
        seen.update(payload)
        return Result(ok=True, data={"id": "ver-1", "status": "pending"})

    monkeypatch.setattr(admin_onboarding.provisioning, "file_toll_free_verification", verify)
    async with client_for(app) as client:
        response = await client.post(
            f"/admin/shops/{tenant.id}/verify",
            data={
                **form_for(app),
                "business_name": "Northside Heating",
                "use_case": "customer_care",
            },
        )

    assert "Telnyx status: pending" in response.text
    assert seen["phone_number"] == "+13175587752"
    steps = {row["key"]: row for row in checklist(await app.state.setup_store.load(tenant.id))}
    assert steps["verification_filed"]["status"] == "pending"
    assert steps["verification_filed"]["done"] is False


async def test_a_verification_refusal_shows_the_reason(monkeypatch):
    app, tenant = build()
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "file_toll_free_verification",
        lambda *a, **k: _done(
            Result(ok=False, status_code=422, error="use_case is required")
        ),
    )
    async with client_for(app) as client:
        response = await client.post(
            f"/admin/shops/{tenant.id}/verify", data=form_for(app)
        )
    assert "use_case is required" in response.text
    steps = {row["key"]: row for row in checklist(await app.state.setup_store.load(tenant.id))}
    assert steps["verification_filed"]["status"] == "failed"


async def test_a_write_without_a_fresh_form_token_is_refused():
    app, tenant = build()
    async with client_for(app) as client:
        response = await client.post(
            f"/admin/shops/{tenant.id}/wire", data={"csrf": "1.deadbeef"}
        )
    assert response.status_code == 403


async def test_the_shop_page_needs_the_operator_token():
    app, tenant = build()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        response = await client.get(f"/admin/shops/{tenant.id}")
    assert response.status_code in {403, 404}


def _done(value):
    async def inner(*_a, **_k):
        return value

    return inner()


@pytest.mark.parametrize("area_code", ["", "31", "abcd"])
async def test_a_bad_area_code_never_calls_telnyx(monkeypatch, area_code):
    app, tenant = build()
    called: list[str] = []

    async def fake_search(key, **kwargs):
        called.append(kwargs.get("area_code") or "")
        return Result(ok=True, data={})

    monkeypatch.setattr(admin_onboarding.provisioning, "search_numbers", fake_search)
    async with client_for(app) as client:
        response = await client.get(f"/admin/shops/{tenant.id}?area_code={area_code}")
    assert response.status_code == 200
    assert called == []


async def test_a_failed_checklist_write_does_not_undo_a_bought_number(monkeypatch):
    """The carrier call happened. A bookkeeping blip must not answer 500."""
    app, tenant = build()
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "search_numbers",
        lambda key, **k: _done(
            Result(
                ok=True,
                data={
                    "phone_numbers": [
                        {
                            "phone_number": "+13175550142",
                            "cost_information": COSTS,
                        }
                    ]
                },
            )
        ),
    )

    async def fake_buy(key, number, **kwargs):
        return Result(ok=True, data={"id": "order-1", "status": "success"})

    async def broken_record(*args, **kwargs):
        raise RuntimeError("database is down")

    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", fake_buy)
    monkeypatch.setattr(app.state.setup_store, "record", broken_record)
    async with client_for(app) as client:
        await client.get(f"/admin/shops/{tenant.id}?area_code=317")
        response = await client.post(
            f"/admin/shops/{tenant.id}/buy",
            data={
                **form_for(app),
                "number": "+13175550142",
                "quoted": TERMS,
                "confirm_amount": TERMS,
            },
        )
    assert response.status_code == 200
    assert "Telnyx confirmed +13175550142" in response.text
    assert "checklist entry (number_bought) could not be saved" in response.text


async def test_two_overlapping_buys_order_the_number_once(monkeypatch):
    """A double-click is one purchase, not two charges."""
    import asyncio

    app, tenant = build()
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "search_numbers",
        lambda key, **k: _done(
            Result(
                ok=True,
                data={
                    "phone_numbers": [
                        {
                            "phone_number": "+13175589999",
                            "cost_information": COSTS,
                        }
                    ]
                },
            )
        ),
    )
    calls: list[str] = []

    async def slow_buy(key, number, **kwargs):
        calls.append(number)
        await asyncio.sleep(0.05)
        return Result(ok=True, data={"id": "order-1", "status": "success"})

    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", slow_buy)
    async with client_for(app) as client:
        await client.get(f"/admin/shops/{tenant.id}?area_code=317")
        form = {
            **form_for(app),
            "number": "+13175589999",
            "quoted": TERMS,
            "confirm_amount": TERMS,
        }
        first, second = await asyncio.gather(
            client.post(f"/admin/shops/{tenant.id}/buy", data=form),
            client.post(f"/admin/shops/{tenant.id}/buy", data=form),
        )
    assert calls == ["+13175589999"]
    bodies = [first.text, second.text]
    assert sum("Telnyx confirmed +13175589999" in body for body in bodies) == 1
    # The second one is refused, either as in-flight or because the quote was
    # spent by the first. Both mean the same thing: it did not buy.
    refused = next(body for body in bodies if "Telnyx confirmed +13175589999" not in body)
    assert "already recorded" in refused or "No quote for that number is held here" in refused


async def test_a_number_the_shop_already_owns_is_not_bought_again(monkeypatch):
    tenant = shop(phone_numbers=["+13175589999"])
    app, tenant = build(tenant)
    monkeypatch.setattr(
        admin_onboarding.provisioning,
        "search_numbers",
        lambda key, **k: _done(
            Result(
                ok=True,
                data={
                    "phone_numbers": [
                        {
                            "phone_number": "+13175589999",
                            "cost_information": COSTS,
                        }
                    ]
                },
            )
        ),
    )
    calls: list[str] = []

    async def fake_buy(key, number, **kwargs):
        calls.append(number)
        return Result(ok=True, data={"id": "order-1"})

    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", fake_buy)
    async with client_for(app) as client:
        await client.get(f"/admin/shops/{tenant.id}?area_code=317")
        response = await client.post(
            f"/admin/shops/{tenant.id}/buy",
            data={
                **form_for(app),
                "number": "+13175589999",
                "quoted": TERMS,
                "confirm_amount": TERMS,
            },
        )
    assert calls == []
    assert "already on this shop" in response.text



@pytest.mark.parametrize("state", ("pending", "timeout"))
async def test_number_order_hold_survives_restart_and_refreshed_quote(monkeypatch, state):
    app, tenant = build()
    number = "+13175550142"
    monkeypatch.setattr(admin_onboarding.provisioning, "search_numbers", lambda *a, **k: _done(
        Result(ok=True, data={"phone_numbers": [{"phone_number": number,
            "cost_information": COSTS}]})))
    called = []

    async def buy(key, number, *, reference):
        assert app.state.setup_store.orders[number][1] == reference
        called.append(reference)
        if state == "timeout":
            raise TimeoutError
        return Result(ok=True, data={"status": "pending", "id": "order-pending"})

    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", buy)
    path = f"/admin/shops/{tenant.id}"
    form = {**form_for(app), "number": number, "quoted": TERMS,
            "confirm_amount": TERMS}
    async with client_for(app) as client:
        await client.get(path, params={"area_code": "317"})
        page = await client.post(path + "/buy", data=form)
    assert "Do not retry" in page.text
    assert not (await app.state.setup_store.load(tenant.id)).step("number_bought").done
    assert called[0] in page.text
    expected = "Ownership is not confirmed" if state == "pending" else "outcome is unknown"
    assert expected in page.text

    restarted, _ = build()
    restarted.state.setup_store = app.state.setup_store
    admin_onboarding._QUOTES.clear()
    _HITS.clear()
    async with client_for(restarted) as client:
        page = await client.get(path, params={"area_code": "317"})
        assert called[0] in page.text
        duplicate = await client.post(path + "/buy", data=form)
    assert "already recorded" in duplicate.text
    restarted.state.settings.telnyx_api_key = None
    async with client_for(restarted) as client:
        no_key = await client.get(path)
        assert called[0] in no_key.text
        assert "Search numbers" not in no_key.text
        assert "Purchasing is unavailable" in no_key.text
        denied = await client.post(path + "/buy", data=form)
    assert "Number purchasing is unavailable" in denied.text
    assert len(called) == 1


async def test_number_purchase_controls_and_post_fail_closed_without_durable_store(monkeypatch):
    app, tenant = build()
    app.state.setup_store = InMemorySetupStore()

    async def forbidden(*args, **kwargs):
        pytest.fail("number search or order attempted without durable state")

    monkeypatch.setattr(admin_onboarding.provisioning, "search_numbers", forbidden)
    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", forbidden)
    async with client_for(app) as client:
        path = f"/admin/shops/{tenant.id}"
        page = await client.get(path, params={"area_code": "317"})
        refused = await client.post(path + "/buy", data={
            **form_for(app), "number": "+13175550142",
            "quoted": TERMS, "confirm_amount": TERMS,
        })
    assert "Search numbers" not in page.text
    assert "Purchasing is unavailable" in page.text
    assert "Number purchasing is unavailable" in refused.text



@pytest.mark.parametrize("omitted", ["monthly_cost", "upfront_cost", "currency"])
async def test_incomplete_quote_never_enables_buy(monkeypatch, omitted):
    app, tenant = build()
    number = "+13175550142"
    costs = {"upfront_cost": "1.00", "monthly_cost": "2.00", "currency": "USD"}
    costs.pop(omitted)
    quote = Result(ok=True, data={"phone_numbers": [
        {"phone_number": number, "cost_information": costs},
    ]})
    monkeypatch.setattr(
        admin_onboarding.provisioning, "search_numbers", lambda *a, **k: _done(quote)
    )

    async def forbidden(*args, **kwargs):
        pytest.fail("order submitted on incomplete terms")

    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", forbidden)
    path = f"/admin/shops/{tenant.id}"
    terms = "1.00 USD upfront + 2.00 USD per month"
    async with client_for(app) as client:
        page = await client.get(path, params={"area_code": "317"})
        post = await client.post(path + "/buy", data={
            **form_for(app), "number": number, "quoted": terms, "confirm_amount": terms,
        })
    assert "carrier did not provide both prices and currency" in page.text
    assert "Buy this number" not in page.text
    assert "No quote for that number is held here" in post.text
    assert not app.state.setup_store.orders


@pytest.mark.parametrize(("field", "new_value"), [
    ("upfront_cost", "1.50"), ("monthly_cost", "2.50"), ("currency", "CAD"),
    ("monthly_cost", None), ("phone_number", "+13175550143"),
])
async def test_purchase_rechecks_exact_number_and_every_term(monkeypatch, field, new_value):
    app, tenant = build()
    number = "+13175550142"
    costs = {"upfront_cost": "1.00", "monthly_cost": "2.00", "currency": "USD"}
    seen = []

    async def search(key, **kw):
        seen.append(kw)
        row = {"phone_number": number, "cost_information": costs.copy()}
        if kw.get("number"):
            target = row if field == "phone_number" else row["cost_information"]
            target[field] = new_value
        return Result(ok=True, data={"phone_numbers": [row]})

    async def forbidden(*args, **kwargs):
        pytest.fail("order submitted after terms changed")

    monkeypatch.setattr(admin_onboarding.provisioning, "search_numbers", search)
    monkeypatch.setattr(admin_onboarding.provisioning, "buy_number", forbidden)
    path = f"/admin/shops/{tenant.id}"
    terms = "1.00 USD upfront + 2.00 USD per month"
    async with client_for(app) as client:
        page = await client.get(path, params={"area_code": "317"})
        assert "Buy this number" in page.text
        post = await client.post(path + "/buy", data={
            **form_for(app), "number": number, "quoted": terms, "confirm_amount": terms,
        })
    assert seen == [{"area_code": "317", "limit": 8}, {"number": number, "limit": 8}]
    assert "No order was sent" in post.text
    assert "confirm the current upfront and monthly prices" in post.text
    assert not app.state.setup_store.orders


async def test_a_confirmed_order_the_checklist_lost_still_reads_as_bought():
    """The step write can be lost; the order row still shows the number as bought."""
    app, tenant = build()
    app.state.setup_store.orders["+13175550142"] = (
        tenant.id,
        "servicering-abc123",
        "confirmed",
        "order-9",
    )
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}")

    assert page.status_code == 200
    assert "from the carrier order record, reference servicering-abc123" in page.text
    assert "checklist step for the number purchase was never written" in page.text
    assert "Number bought</strong> &middot; not done" not in page.text


async def test_the_checklist_step_is_not_called_done_without_a_confirmed_order():
    app, tenant = build()
    app.state.setup_store.orders["+13175550142"] = (
        tenant.id,
        "servicering-abc123",
        "unconfirmed",
        "",
    )
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}")

    assert "Number bought</strong> &middot; not done" in page.text
    assert "from the carrier order record" not in page.text


async def test_a_number_with_a_recorded_order_attempt_offers_no_buy_form(monkeypatch):
    app, tenant = build()
    app.state.setup_store.orders["+13175550142"] = (
        tenant.id,
        "servicering-abc123",
        "unconfirmed",
        "",
    )

    async def fake_search(key, **kwargs):
        return Result(
            ok=True,
            data={"phone_numbers": [{"phone_number": "+13175550142", "cost_information": COSTS}]},
        )

    monkeypatch.setattr(admin_onboarding.provisioning, "search_numbers", fake_search)
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}?area_code=317")

    assert "An order attempt for this number is already recorded" in page.text
    assert "servicering-abc123" in page.text
    assert "Buy this number" not in page.text


async def test_a_bought_number_that_matches_the_shop_raises_no_mismatch():
    """The step detail carries the quote in brackets; only the number is compared."""
    app, tenant = build()
    await app.state.setup_store.checklist.record(
        tenant.id,
        "number_bought",
        "done",
        detail="+13175587752 (1.00 USD upfront + 1.00 USD per month)",
    )
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}")

    assert "The setup record says the number bought was" not in page.text


async def test_a_different_bought_number_is_still_flagged():
    app, tenant = build()
    await app.state.setup_store.checklist.record(
        tenant.id,
        "number_bought",
        "done",
        detail="+13175550999 (1.00 USD upfront + 1.00 USD per month)",
    )
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}")

    assert "The setup record says the number bought was +13175550999" in page.text
    assert "configured for +13175587752" in page.text


async def test_the_shop_page_links_to_its_own_memory_editor():
    """The editor stays reachable, from the shop it belongs to."""
    app, tenant = build()
    async with client_for(app) as client:
        page = await client.get(f"/admin/shops/{tenant.id}")
    assert page.status_code == 200
    assert f'href="/admin/context?tenant_id={tenant.id}"' in page.text
