"""Additional read-only context and client review checks, no external services."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.agent.intake import AppointmentRequest, CallIntake
from app.api.routes.clients import router
from app.owner_sms_store import OwnerSmsStore
from app.reporting.outbox import ReportOutbox
from app.tenants.registry import InMemoryTenantRegistry, TenantConfigError
from tests.test_client_portal import FAKE_PASSWORD, HASH
from tests.test_dashboard import _call_report
from tests.test_owner_sms import config, dsn, shop

__all__ = ["dsn"]


async def test_call_booking_requests_are_in_the_same_complete_28_day_context(dsn):
    tenant, store = shop(), OwnerSmsStore(dsn)
    reports = ReportOutbox(dsn)
    now = datetime.now(UTC)
    for status in ("pending_confirmation", "submission_failed", "confirmed", "not_submitted"):
        report = _call_report(
            tenant.id,
            intake=CallIntake(
                caller_name="Synthetic Customer",
                callback_phone="+15555550123",
                issue_summary="Synthetic heating request",
                appointment=AppointmentRequest(preferred_window="Tuesday morning", status=status),
            ),
        ).model_copy(update={"call_id": uuid4().hex, "ended_at": now - timedelta(days=27)})
        await reports.enqueue(report, [])
    foreign = _call_report(
        "foreign-" + uuid4().hex,
        intake=CallIntake(
            appointment=AppointmentRequest(
                preferred_window="Friday", status="pending_confirmation"
            ),
        ),
    ).model_copy(update={"ended_at": now - timedelta(seconds=1)})
    await reports.enqueue(foreign, [])
    count, rows = await store.requests(tenant, now - timedelta(days=28), now)
    assert count == 3 and len(rows) == 3
    assert {row[2] for row in rows} == {"pending_confirmation", "submission_failed", "unknown"}
    assert all(row[1]["kind"] == "call_booking_request" for row in rows)
    assert all(row[1]["recorded_at"] for row in rows)
    assert (await store.requests(tenant, now - timedelta(days=28), now, "Customer"))[0] == 3
    assert (await store.requests(tenant, now - timedelta(days=28), now, "%"))[0] == 0


async def test_client_can_review_full_request_fields_without_foreign_data_or_html(dsn):
    tenant = shop().model_copy(update={"dashboard_password_hash": SecretStr(HASH)})
    foreign = shop(number="+15555550103", owner_number="+15555550104").model_copy(
        update={"dashboard_password_hash": SecretStr(HASH)}
    )
    store = OwnerSmsStore(dsn)
    for owner, description in (
        (tenant, "Synthetic <script>unsafe</script> filters"),
        (foreign, "FOREIGN-PRIVATE-ORDER"),
    ):
        nonce = await store.propose_request(
            owner,
            {
                "kind": "purchase_draft",
                "description": description,
                "contact_name": "Synthetic Customer",
                "callback_phone": "+15555550123",
                "service_address": "123 Synthetic Road",
                "preferred_window": "Tuesday morning",
            },
        )
        assert await store.confirm_request(owner, nonce)
    app = FastAPI()
    app.include_router(router)
    app.state.settings = config(dsn)
    app.state.tenants = InMemoryTenantRegistry([tenant, foreign])
    client = TestClient(app, base_url="https://testserver")
    path = f"/client/{tenant.id}"
    assert client.get(path + "/requests").status_code == 403
    assert (
        client.post(
            path + "/login", data={"password": FAKE_PASSWORD}, follow_redirects=False
        ).status_code
        == 303
    )
    page = client.get(path + "/requests")
    assert page.status_code == 200 and "&lt;script&gt;unsafe&lt;/script&gt;" in page.text
    assert "<script>unsafe" not in page.text and "FOREIGN-PRIVATE-ORDER" not in page.text
    for value in ("Tuesday morning", "123 Synthetic Road", "+15555550123", "Recorded at"):
        assert value in page.text
    assert "Staff requests, last 28 days (1)" in page.text
    assert "no-store" in page.headers["cache-control"]
    data = client.get(path + f"/requests?as_json=true&tenant_id={foreign.id}").json()
    assert data["count"] == 1 and len(data["requests"]) == 1
    assert client.get(path + "/requests?limit=51").status_code == 422
    assert client.get(path + "/requests?search=does-not-match").status_code == 200
    assert client.get(f"/client/{foreign.id}/requests").status_code == 403
    assert "/requests" in client.get(path).text


def test_messaging_profiles_cannot_share_opt_out_state_between_shops():
    a = shop()
    b = shop(
        number="+15555550103",
        owner_number="+15555550104",
        messaging_profile_id=a.owner_sms.messaging_profile_id,
    )
    with pytest.raises(TenantConfigError):
        InMemoryTenantRegistry([a, b])
