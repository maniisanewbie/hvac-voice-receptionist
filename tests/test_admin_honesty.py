"""The screens an operator trusts: off is not an error, and held alerts are named."""

from __future__ import annotations

from datetime import UTC, datetime

from app.admin.screens import render_health, render_queue, render_today
from app.api.routes.admin import _held_recipients
from app.core.config import Settings
from app.tenants.models import Tenant


def settings(**values) -> Settings:
    base = {"_env_file": None, "sms_outbound_enabled": values.pop("sms_outbound_enabled", False)}
    base.update(values)
    return Settings(**base)


def shop(tenant_id="shop-a", address=None) -> Tenant:
    data = {"id": tenant_id, "business": {"name": "Northside Heating"}}
    if address:
        data["owner_email"] = {"enabled": True, "address": address}
    return Tenant(**data)


NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)


def test_an_off_inbox_is_a_muted_line_not_a_red_error() -> None:
    today = render_today(
        tenants=[], calls=[], items=[], db_state="up", webhook_missing=[],
        deploy_marker="?", changes=[], now=NOW, inbox_off=True,
    )
    assert "switched off on this deployment" in today
    assert "banner err" not in today

    queue = render_queue([], now=NOW, inbox_off=True)
    assert "switched off on this deployment" in queue
    assert "banner err" not in queue


def test_a_real_read_failure_is_still_red() -> None:
    queue = render_queue([], now=NOW, inbox_error="Could not read the inbox just now.")
    assert "Could not read the inbox just now." in queue
    assert "banner err" in queue


def test_held_owner_addresses_are_named_while_texting_is_off() -> None:
    tenants = [shop("shop-a", "2025503595@student.annauniv.edu")]
    assert _held_recipients(tenants, settings()) == []

    tenants = [shop("shop-b", "3175550100@txt.att.net")]
    held = _held_recipients(tenants, settings())
    assert held == ["shop-b 3175550100@txt.att.net"]
    health = render_health(
        tenants=tenants, calls=[], call_source="jsonl", db_state="up",
        webhook_missing=[], deploy_marker="?", now=NOW, held_recipients=held,
    )
    assert "3175550100@txt.att.net" in health


def test_nothing_is_held_once_texting_is_on() -> None:
    tenants = [shop("shop-b", "3175550100@txt.att.net")]
    assert _held_recipients(tenants, settings(sms_outbound_enabled=True)) == []


async def test_the_health_route_shows_a_held_alert(tmp_path) -> None:
    """The route, not the renderer: the row is only useful if it reaches the page."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api.routes.admin import router
    from app.tenants.registry import InMemoryTenantRegistry

    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings(
        owner_dashboard_token="operator-token", call_log_path=tmp_path / "c.jsonl",
        call_state_database_url=None,
    )
    app.state.tenants = InMemoryTenantRegistry(
        [shop("shop-b", "3175550100@txt.att.net")]
    )
    app.state.sms_inbox = None
    app.state.sms_chat_admin = None
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://testserver",
        headers={"Authorization": "Bearer operator-token"},
    ) as client:
        page = await client.get("/admin/health")
    assert page.status_code == 200
    assert "3175550100@txt.att.net" in page.text
    assert "Owner alerts held" in page.text


def test_the_headline_count_says_which_midnight_it_counts_from() -> None:
    """The first number on the page is a UTC-day count, and must say so.

    A shop west of UTC has yesterday evening's calls inside a UTC day, so an
    unqualified "since midnight" would read as the shop's own day and be wrong.
    """
    today = render_today(
        tenants=[], calls=[], items=[], db_state="up", webhook_missing=[],
        deploy_marker="?", changes=[], now=NOW, period_calls=[], period_source="saved reports",
    )
    assert "0 call reports since midnight UTC" in today
    assert "Since midnight UTC, by shop" in today
