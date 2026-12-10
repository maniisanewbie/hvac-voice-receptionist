"""Numbers, verifications, money and the change log page: real data, real refusals."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.agent.intake import CallIntake
from app.api.routes.admin_context import router as context_router
from app.api.routes.admin_money import VOICE_PER_MIN_USD
from app.api.routes.admin_money import router as money_router
from app.api.routes.admin_network import router as network_router
from app.reporting.report import CallReport
from app.sms_chat.memory_admin import ChangeRecord
from app.telephony import provisioning
from app.tenants.registry import InMemoryTenantRegistry
from tests.test_customer_texts import BUSINESS_NUMBER, shop

TOKEN = "operator-token"
SHOP_NUMBER = "+13175550001"


def settings(tmp_path, **overrides):
    base = {
        "owner_dashboard_token": SecretStr(TOKEN),
        "telnyx_api_key": SecretStr("telnyx-key"),
        "call_state_database_url": None,
        "call_log_path": tmp_path / "calls.jsonl",
        "recording_enabled": False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def app_with(settings_obj, tenants=None, admin=None) -> FastAPI:
    app = FastAPI()
    app.state.settings = settings_obj
    app.state.tenants = InMemoryTenantRegistry(tenants if tenants is not None else [shop()])
    app.state.sms_chat_admin = admin
    app.state.setup_store = None
    app.include_router(network_router)
    app.include_router(money_router)
    app.include_router(context_router)
    return app


async def get(app, path):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        return await client.get(path)


def number_row(number=BUSINESS_NUMBER, created="2026-12-10T06:44:00Z"):
    return {
        "phone_number": number,
        "status": "active",
        "phone_number_type": "local",
        "created_at": created,
        "connection_id": "conn-9",
    }


# -- numbers -----------------------------------------------------------------


async def test_numbers_lists_each_one_and_says_which_shop_uses_it(monkeypatch, tmp_path):
    async def fake(key, **kwargs):
        rows = [number_row(), number_row("+13175559999")]
        return provisioning.Result(ok=True, data={"data": rows})

    monkeypatch.setattr(provisioning, "list_owned_numbers", fake)
    page = await get(app_with(settings(tmp_path)), "/admin/numbers")
    assert page.status_code == 200
    assert BUSINESS_NUMBER in page.text and "+13175559999" in page.text
    assert "shop-a" in page.text
    assert "no shop uses it" in page.text  # the second number belongs to nobody yet


async def test_a_refused_number_list_shows_what_telnyx_said(monkeypatch, tmp_path):
    async def fake(key, **kwargs):
        return provisioning.Result(ok=False, error='{"errors":[{"detail":"Unauthorized"}]}')

    monkeypatch.setattr(provisioning, "list_owned_numbers", fake)
    page = await get(app_with(settings(tmp_path)), "/admin/numbers")
    assert page.status_code == 200
    assert "Telnyx refused this: Unauthorized" in page.text
    assert "TELNYX_API_KEY" in page.text  # the hint, not just the error
    assert "<details>" in page.text  # the raw response is there, folded away
    assert page.text.count("Unauthorized") == 2  # once in the sentence, once in the raw


async def test_numbers_without_a_key_says_what_to_set(tmp_path):
    page = await get(app_with(settings(tmp_path, telnyx_api_key=None)), "/admin/numbers")
    assert page.status_code == 200
    assert "TELNYX_API_KEY" in page.text


# -- verifications -----------------------------------------------------------


async def test_verifications_lists_status_and_reason(monkeypatch, tmp_path):
    async def fake(key, **kwargs):
        return provisioning.Result(
            ok=True,
            data={
                "data": [
                    {
                        "phone_number": "+13175550001",
                        "business_name": "River City Heating",
                        "status": "rejected",
                        "rejection_reason": "Use case does not match the website",
                        "created_at": "2026-12-09T10:00:00Z",
                    }
                ]
            },
        )

    monkeypatch.setattr(provisioning, "list_verifications", fake)
    page = await get(app_with(settings(tmp_path)), "/admin/verifications")
    assert "rejected" in page.text
    assert "Use case does not match the website" in page.text
    assert "cannot speed it up" in page.text


async def test_a_refused_verification_list_is_shown_not_swallowed(monkeypatch, tmp_path):
    async def fake(key, **kwargs):
        return provisioning.Result(ok=False, error='{"errors":[{"detail":"Not found"}]}')

    monkeypatch.setattr(provisioning, "list_verifications", fake)
    page = await get(app_with(settings(tmp_path)), "/admin/verifications")
    assert "Telnyx refused this: Not found" in page.text


# -- money -------------------------------------------------------------------


def write_calls(path, rows: list[CallReport]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(row.model_dump_json() + "\n")


def call(minutes: float, *, sms="accepted", email="dry_run", tenant="shop-a") -> CallReport:
    return CallReport(
        call_id=f"call-{minutes}-{sms}-{email}",
        channel="phone",
        tenant_id=tenant,
        business_name="River City Heating & Air",
        caller_number="+13179349201",
        called_number=SHOP_NUMBER,
        end_reason="completed",
        billed_seconds=minutes * 60,
        ended_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        intake=CallIntake(issue_summary="No heat"),
        missing_for_booking=[],
        appointment_calendar_ref=None,
        delivery_status={"sms": sms, "email": email},
    )


async def test_money_counts_the_minutes_we_recorded_and_prices_them(tmp_path):
    config = settings(tmp_path)
    write_calls(config.call_log_path, [call(1.0), call(0.5), call(2.0, tenant="other-shop")])
    page = await get(app_with(config), "/admin/money")
    assert page.status_code == 200
    assert ">2<" in page.text  # the other shop's call is not counted
    assert "1.5" in page.text  # billed minutes
    assert f"${1.5 * VOICE_PER_MIN_USD:.4f}" in page.text or "0.10" in page.text
    assert "estimate" in page.text.lower()
    assert "Telnyx and OpenAI dashboards" in page.text


async def test_money_says_recording_is_off_when_it_is_off(tmp_path):
    page = await get(app_with(settings(tmp_path)), "/admin/money")
    assert "recording is switched off" in page.text


async def test_money_says_so_when_there_is_nothing_yet(tmp_path):
    page = await get(app_with(settings(tmp_path)), "/admin/money")
    assert "<strong>0</strong>" in page.text
    assert "$0.00" in page.text


# -- change log page ---------------------------------------------------------


class Admin:
    def __init__(self, records):
        self.records = records
        self.fail = False

    async def changelog(self, tenant_id, limit=50):
        if self.fail:
            raise RuntimeError("log is down")
        return [row for row in self.records if row.tenant_id == tenant_id][:limit]


def record(field: str, actor: str, when: datetime, tenant_id: str = "shop-a") -> ChangeRecord:
    return ChangeRecord(
        change_id=f"change-{field}-{tenant_id}", tenant_id=tenant_id, scope="shop",
        subject="+13179349201", field=field, action="set",
        old_value="old", new_value="new", actor=actor, note="", created_at=when,
    )


async def test_the_change_log_is_a_page_newest_first(tmp_path):
    admin = Admin([
        record("name", "you", datetime(2026, 12, 10, 8, 0, tzinfo=UTC)),
        record("hours", "you", datetime(2026, 12, 10, 9, 0, tzinfo=UTC)),
    ])
    page = await get(app_with(settings(tmp_path), admin=admin), "/admin/changelog")
    assert page.status_code == 200
    assert page.text.index("<code>hours</code>") < page.text.index("<code>name</code>")
    assert "2 change(s)" in page.text


async def test_the_change_log_filters_by_actor(tmp_path):
    admin = Admin([
        record("name", "you", datetime(2026, 12, 10, 8, 0, tzinfo=UTC)),
        record("hours", "instinct", datetime(2026, 12, 10, 9, 0, tzinfo=UTC)),
    ])
    page = await get(app_with(settings(tmp_path), admin=admin), "/admin/changelog?actor=you")
    assert "name" in page.text
    assert "hours" not in page.text
    assert "1 change(s)" in page.text


async def test_the_change_log_filters_by_shop(tmp_path):
    admin = Admin([
        record("name", "you", datetime(2026, 12, 10, 8, 0, tzinfo=UTC)),
        record("name", "you", datetime(2026, 12, 10, 9, 0, tzinfo=UTC), tenant_id="other-shop"),
    ])
    page = await get(app_with(settings(tmp_path), admin=admin), "/admin/changelog?tenant_id=shop-a")
    assert "1 change(s)" in page.text


async def test_a_broken_log_shows_what_to_do(tmp_path):
    admin = Admin([])
    admin.fail = True
    page = await get(app_with(settings(tmp_path), admin=admin), "/admin/changelog")
    assert page.status_code == 200
    assert "did not answer just now" in page.text
    assert "append-only" in page.text


@pytest.mark.parametrize(
    "path", ["/admin/numbers", "/admin/verifications", "/admin/money", "/admin/changelog"]
)
async def test_every_new_screen_is_behind_the_token(path, tmp_path):
    app = app_with(settings(tmp_path), admin=Admin([]))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as anon:
        refused = await anon.get(path)
    assert refused.status_code in {401, 403}


async def test_the_number_charge_shows_the_amount_that_was_typed(tmp_path):
    """The one exact figure on the page: what the operator approved for the number."""
    from app.admin.setup import InMemorySetupStore

    config = settings(tmp_path)
    app = app_with(config)
    store = InMemorySetupStore()
    await store.record("shop-a", "number_bought", "done", detail="+13175550142 (1.00 USD)")
    app.state.setup_store = store
    page = await get(app, "/admin/money")
    assert "1.00 USD" in page.text
    assert "+13175550142" in page.text
    assert "typed to approve the charge" in page.text
