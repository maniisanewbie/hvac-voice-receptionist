"""Admin accept/decline/cancel on a job, and what the customer was told."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.routes import clients as clients_module
from app.api.routes.admin_context import _csrf
from app.api.routes.clients import cookie_name, router
from app.owner_auth import hash_password
from app.tenants.registry import InMemoryTenantRegistry
from tests.test_customer_texts import (
    CUSTOMER_NUMBER,
    DAYTIME,
    intake,
    make_agent,
    request_for,
    shop,
    sms,
)

PASSWORD = "synthetic-test-password-only"


class _StubLegacyRequests:
    """The 28-day call-request list, stubbed: this file is about jobs."""

    def __init__(self, _dsn):
        pass

    async def requests(self, *_args, **_kwargs):
        return 0, []


class _FrozenDatetime(datetime):
    """Pin the route's clock so quiet hours are not what a test trips over."""

    moment = DAYTIME

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls.moment.replace(tzinfo=None)
        return cls.moment.astimezone(tz)


def build(monkeypatch, *, tenant=None, at=None, **settings_values):
    tenant = tenant or shop(dashboard_password_hash=hash_password(PASSWORD))
    store, agent, settings = make_agent(
        call_state_database_url="postgresql://stub/stub", **settings_values
    )
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.tenants = InMemoryTenantRegistry([tenant])
    app.state.unified_sms_agent = agent
    app.state.unified_sms_store = store
    monkeypatch.setattr(clients_module, "unified_agent", lambda request: agent)
    _FrozenDatetime.moment = at or DAYTIME
    monkeypatch.setattr(clients_module, "datetime", _FrozenDatetime)
    import app.owner_sms_store as legacy

    monkeypatch.setattr(legacy, "OwnerSmsStore", _StubLegacyRequests)
    return tenant, store, agent, app


async def logged_in(app, tenant):
    client = AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver")
    response = await client.post(
        f"/client/{tenant.id}/login", data={"password": PASSWORD}, follow_redirects=False
    )
    assert response.status_code == 303
    return client


async def texts(store, tenant, request):
    events = await store.timeline(tenant.id, request.phone, limit=100)
    return [
        event.payload
        for event in events
        if event.kind == "message"
        and (event.payload or {}).get("request_id") == request.request_id
    ]


async def post_job(client, tenant, ref, action, *, token=None):
    if token is None:
        token = _csrf(client.cookies.get(cookie_name(tenant)))
    return await client.post(
        f"/client/{tenant.id}/jobs/{ref}/{action}",
        data={"token": token},
        follow_redirects=False,
    )


async def test_admin_accept_texts_the_customer_the_window_and_logs_it(monkeypatch):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)

    response = await post_job(client, tenant, request.ref, "accept")

    assert response.status_code == 303
    assert "result=dry_run" in response.headers["location"]
    updated = await store.request_by_ref(tenant.id, request.ref)
    assert updated.status == "confirmed"
    sent = [text for text in await texts(store, tenant, request) if text.get("kind") == "confirmed"]
    assert len(sent) == 1
    assert sent[0]["status"] == "dry_run"
    assert "Northside Heating" in sent[0]["text"]


async def test_admin_decline_and_cancel_both_name_the_shop_number(monkeypatch):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    first = await request_for(store, tenant)
    client = await logged_in(app, tenant)

    declined = await post_job(client, tenant, first.ref, "decline")
    assert declined.status_code == 303 and "result=dry_run" in declined.headers["location"]
    assert (await store.request_by_ref(tenant.id, first.ref)).status == "declined"
    sent = [
        text for text in await texts(store, tenant, first) if text.get("kind") == "declined"
    ]
    assert len(sent) == 1 and "558-7752" in sent[0]["text"]

    other_caller = "+13179349299"
    await sms(agent, tenant, other_caller, "No hot water at all.")
    await sms(agent, tenant, other_caller, "Priya")
    await sms(agent, tenant, other_caller, "9 Second Street, Indianapolis")
    second = (await store.requests(tenant.id, status="pending_staff_review"))[0]
    cancelled = await post_job(client, tenant, second.ref, "cancel")
    assert "result=dry_run" in cancelled.headers["location"]
    assert (await store.request_by_ref(tenant.id, second.ref)).status == "cancelled"
    sent = [
        text for text in await texts(store, tenant, second) if text.get("kind") == "cancelled"
    ]
    assert len(sent) == 1 and "558-7752" in sent[0]["text"]


async def test_admin_job_action_needs_a_session_and_a_fresh_form_token(monkeypatch):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)

    no_token = await client.post(
        f"/client/{tenant.id}/jobs/{request.ref}/accept", data={}, follow_redirects=False
    )
    assert no_token.status_code == 403
    wrong = await post_job(client, tenant, request.ref, "accept", token="1.deadbeef")
    assert wrong.status_code == 403
    stale = await post_job(client, tenant, request.ref, "accept", token=_csrf("nope"))
    assert stale.status_code == 403
    assert (await store.request_by_ref(tenant.id, request.ref)).status == "pending_staff_review"

    anonymous = AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver")
    token = _csrf(client.cookies.get(cookie_name(tenant)))
    refused = await anonymous.post(
        f"/client/{tenant.id}/jobs/{request.ref}/accept",
        data={"token": token},
        follow_redirects=False,
    )
    assert refused.status_code == 403
    assert (await store.request_by_ref(tenant.id, request.ref)).status == "pending_staff_review"


async def test_admin_page_lists_the_job_and_the_exact_text_the_customer_got(monkeypatch):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)
    await post_job(client, tenant, request.ref, "decline")

    page = await client.get(f"/client/{tenant.id}/requests")

    assert page.status_code == 200
    assert f"REQ {request.ref}" in page.text
    assert "Told the customer" in page.text
    sent = next(
        text for text in await texts(store, tenant, request) if text.get("kind") == "declined"
    )
    assert sent["text"].split("\n")[0] in page.text
    # The owner reads a sentence, not the internal token.
    assert "dry run" in page.text and "dry_run" not in page.text
    # Closed jobs keep their history but lose the buttons.
    assert f"/jobs/{request.ref}/accept" not in page.text
    assert "declined" in page.text


async def test_admin_accept_on_a_closed_job_changes_nothing(monkeypatch):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)
    await post_job(client, tenant, request.ref, "decline")

    again = await post_job(client, tenant, request.ref, "accept")

    assert again.status_code == 303 and "result=already_closed" in again.headers["location"]
    assert (await store.request_by_ref(tenant.id, request.ref)).status == "declined"
    page = await client.get(
        f"/client/{tenant.id}/requests?done={request.ref}&result=already_closed"
    )
    assert "already closed" in page.text
    sent = [
        text for text in await texts(store, tenant, request)
        if text.get("kind") == "confirmed"
    ]
    assert sent == []


async def test_admin_accept_with_customer_texts_off_says_nobody_was_texted(monkeypatch):
    tenant, store, agent, app = build(monkeypatch, unified_sms_auto_reply=False)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)

    response = await post_job(client, tenant, request.ref, "accept")

    assert response.status_code == 303 and "result=reply_switch_off" in response.headers["location"]
    page = await client.get(
        f"/client/{tenant.id}/requests?done={request.ref}&result=reply_switch_off"
    )
    assert "switched off" in page.text
    held = [
        text for text in await texts(store, tenant, request) if text.get("kind") == "confirmed"
    ]
    assert len(held) == 1 and held[0]["status"] == "held"


async def test_admin_accept_outside_quiet_hours_holds_the_text_until_morning(monkeypatch):
    # 3am in the shop's timezone: New York is UTC-5 in winter, UTC-4 in summer.
    night = datetime.now(UTC).replace(hour=8, minute=0, second=0, microsecond=0)
    tenant, store, agent, app = build(monkeypatch, at=night)
    await sms(agent, tenant, CUSTOMER_NUMBER, "No heat since last night.", at=night)
    await sms(agent, tenant, CUSTOMER_NUMBER, "Jordan", at=night)
    await sms(agent, tenant, CUSTOMER_NUMBER, "77 Oak Street, Indianapolis", at=night)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)

    response = await post_job(client, tenant, request.ref, "accept")

    assert "result=held_quiet_hours" in response.headers["location"]
    held = [
        text for text in await texts(store, tenant, request) if text.get("kind") == "confirmed"
    ]
    assert len(held) == 1 and held[0]["status"] == "held"


async def test_admin_job_action_is_404_when_the_sms_agent_is_off(monkeypatch):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)
    monkeypatch.setattr(clients_module, "unified_agent", lambda request: None)

    response = await post_job(client, tenant, request.ref, "accept")

    assert response.status_code == 404
    assert (await store.request_by_ref(tenant.id, request.ref)).status == "pending_staff_review"


async def test_admin_job_page_cannot_reach_another_shops_job(monkeypatch):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    other = shop(
        id="shop-b",
        business={"name": "Southside Heating", "timezone": "America/New_York"},
        owner_sms={
            "enabled": True,
            "number": "+13175580001",
            "owner_number": "+15550002222",
            "messaging_profile_id": "profile-b",
        },
        dashboard_password_hash=hash_password(PASSWORD),
    )
    app.state.tenants = InMemoryTenantRegistry([tenant, other])
    client = await logged_in(app, tenant)

    # The job ref is shop-scoped: the other shop's session is refused outright.
    response = await client.post(
        f"/client/shop-b/jobs/{request.ref}/accept",
        data={"token": _csrf(client.cookies.get(cookie_name(tenant)))},
        follow_redirects=False,
    )
    assert response.status_code in {403, 404}
    assert (await store.request_by_ref(tenant.id, request.ref)).status == "pending_staff_review"


@pytest.mark.parametrize(
    ("result", "wording"),
    [
        ("accepted", "Delivery is not confirmed"),
        ("failed", "The carrier rejected the customer text"),
        ("unknown", "Check the message log before retrying"),
        ("held_quiet_hours", "It was not scheduled to retry"),
        ("reply_switch_off", "Customer texts are switched off"),
        ("dry_run", "Test mode, not sent"),
        ("something_the_page_has_never_seen", "Check the message log before retrying"),
    ],
)
async def test_the_job_banner_separates_the_decision_from_the_text(
    monkeypatch, result, wording
):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)

    page = await client.get(
        f"/client/{tenant.id}/requests?done={request.ref}&result={result}&action=accept"
    )

    assert "Job accepted." in page.text
    assert wording in page.text
    # Quiet hours never schedules a retry, so the page must not promise one.
    assert "held until 8am" not in page.text


async def test_the_job_banner_claims_no_decision_when_nothing_changed(monkeypatch):
    tenant, store, agent, app = build(monkeypatch)
    await intake(agent, tenant)
    request = await request_for(store, tenant)
    client = await logged_in(app, tenant)

    page = await client.get(
        f"/client/{tenant.id}/requests?done={request.ref}&result=no_match&action=accept"
    )

    assert "No job matched that code" in page.text
    assert "Job accepted." not in page.text


async def test_a_restart_signs_the_portal_out_and_signing_in_again_works(monkeypatch):
    """Portal sessions live in process memory, so a restart is a fresh sign-in."""
    tenant, _store, _agent, app = build(monkeypatch)
    client = await logged_in(app, tenant)

    restarted = FastAPI()
    restarted.include_router(router)
    restarted.state.settings = app.state.settings
    restarted.state.tenants = app.state.tenants
    async with AsyncClient(
        transport=ASGITransport(app=restarted),
        base_url="https://testserver",
        cookies=client.cookies,
    ) as after:
        stale = await after.get(f"/client/{tenant.id}", follow_redirects=False)
        assert stale.status_code == 403
        fresh = await after.post(
            f"/client/{tenant.id}/login",
            data={"password": PASSWORD},
            follow_redirects=False,
        )
        # The restarted instance issues its own session from the normal form.
        assert fresh.status_code == 303
        assert after.cookies.get(cookie_name(tenant))
