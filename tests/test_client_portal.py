"""Client portal authentication, revocation and cross-shop privacy."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.agent.intake import CallIntake
from app.api.routes.clients import cookie_name, router
from app.core.config import Settings
from app.owner_auth import OwnerSessions, hash_password, verify_password
from app.reporting.outbox import ReportOutbox
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from tests.test_dashboard import _call_report

FAKE_PASSWORD = "synthetic-test-password-only"
HASH = hash_password(FAKE_PASSWORD)


def setup(tmp_path, *, dsn=None):
    a = Tenant(id="shop-a", business={"name": "Shop A"}, dashboard_password_hash=HASH)
    b = Tenant(
        id="shop-b",
        business={"name": "Shop B"},
        dashboard_password_hash=hash_password("another-synthetic-password"),
    )
    app = FastAPI()
    app.include_router(router)
    app.state.settings = Settings(
        call_state_database_url=dsn,
        call_log_path=tmp_path / "calls.jsonl",
        owner_dashboard_token="operator-only-token",
    )
    app.state.tenants = InMemoryTenantRegistry([a, b])
    return app, TestClient(app, base_url="https://testserver"), a, b


def login(client, shop="shop-a", password=FAKE_PASSWORD):
    return client.post(f"/client/{shop}/login", data={"password": password}, follow_redirects=False)


def test_hash_and_plaintext_rejection():
    assert verify_password(FAKE_PASSWORD, HASH)
    assert not verify_password("wrong-password-value", HASH)
    assert not verify_password(FAKE_PASSWORD, "not-a-hash")
    with pytest.raises(ValueError):
        hash_password("short")
    with pytest.raises(ValidationError):
        Tenant(id="shop", business={"name": "A"}, dashboard_password_hash=FAKE_PASSWORD)


def test_client_login_cookie_is_secure_and_cannot_be_a_global_operator_token(tmp_path):
    app, client, a, _b = setup(tmp_path)
    assert client.get("/client/shop-a").status_code == 403
    assert client.get("/client/shop-a?token=operator-only-token").status_code == 403
    assert (
        client.get(
            "/client/shop-a", headers={"Authorization": "Bearer operator-only-token"}
        ).status_code
        == 403
    )
    page = client.get("/client/shop-a/login")
    assert page.status_code == 200 and FAKE_PASSWORD not in page.text and HASH not in page.text
    assert "Sign in to see calls and jobs for Shop A." in page.text
    response = login(client)
    assert response.status_code == 303
    value = response.headers.get_list("set-cookie")[0]
    assert "Secure" in value and "HttpOnly" in value and "SameSite=strict" in value
    assert "Path=/client/shop-a" in value and "Max-Age=3600" in value
    assert FAKE_PASSWORD not in value and HASH not in value
    assert client.get("/client/shop-a").status_code == 200
    token = client.cookies.get(cookie_name(a))
    assert (
        client.get("/client/shop-b", headers={"Authorization": "Bearer " + token}).status_code
        == 403
    )
    assert client.get("/client/shop-a/reports?limit=51").status_code == 422
    assert client.get("/client/missing/login").status_code == 404
    assert "no-store" in client.get("/client/shop-a").headers["cache-control"]
    assert client.get("/client/shop-a").headers["x-frame-options"] == "DENY"
    # The per-client credential is deliberately not accepted by the operator route.
    from app.api.routes.dashboard import router as operator

    app.include_router(operator)
    assert client.get("/owner", headers={"Authorization": "Bearer " + token}).status_code == 403


def test_local_report_filter_and_html_escaping(tmp_path):
    app, client, _a, _b = setup(tmp_path)
    own = _call_report(
        "shop-a",
        intake=CallIntake(
            caller_name="<script>own</script>",
            custom_answers={"division": "<script>heating</script>"},
            custom_deferred={"equipment": "declined"},
            emergency_alert_status="accepted",
        ),
    )
    foreign = _call_report("shop-b", intake=CallIntake(caller_name="FOREIGN-PRIVATE-CALLER"))
    app.state.settings.call_log_path.write_text(
        own.model_dump_json() + "\n" + foreign.model_dump_json() + "\n{corrupt"
    )
    login(client)
    page = client.get("/client/shop-a")
    assert page.status_code == 200
    assert "&lt;script&gt;own&lt;/script&gt;" in page.text
    assert "<script>own</script>" not in page.text
    assert "FOREIGN-PRIVATE-CALLER" not in page.text and "shop-b" not in page.text
    assert "corrupt record" not in page.text
    assert "&lt;script&gt;heating&lt;/script&gt;" in page.text
    assert "<script>heating</script>" not in page.text
    assert "Deferred shop questions: equipment: declined" in page.text
    assert "not proof it was delivered" in page.text
    assert "/client/shop-a/logout" in page.text
    response = client.get("/client/shop-a/reports?tenant_id=shop-b")
    assert len(response.json()["reports"]) == 1
    assert response.json()["reports"][0]["tenant_id"] == "shop-a"


@pytest.mark.parametrize(
    "change", ["rotation", "disabled", "removed", "restart", "logout", "expired", "reenabled"]
)
def test_sessions_are_revoked_on_every_account_lifecycle_change(tmp_path, change):
    app, client, a, b = setup(tmp_path)
    login(client)
    token = client.cookies.get(cookie_name(a))
    assert client.get("/client/shop-a").status_code == 200
    if change == "rotation":
        app.state.tenants = InMemoryTenantRegistry(
            [a.model_copy(update={"dashboard_password_hash": b.dashboard_password_hash}), b]
        )
    elif change == "disabled":
        app.state.tenants = InMemoryTenantRegistry([a.model_copy(update={"enabled": False}), b])
    elif change == "removed":
        app.state.tenants = InMemoryTenantRegistry([b])
    elif change == "reenabled":
        app.state.tenants = InMemoryTenantRegistry([a.model_copy(update={"enabled": False}), b])
        app.state.tenants = InMemoryTenantRegistry([a, b])
    elif change == "restart":
        app.state.client_sessions = OwnerSessions()
    elif change == "logout":
        assert client.post("/client/shop-a/logout", follow_redirects=False).status_code == 303
    else:
        store = app.state.client_sessions
        now = store.clock()
        store.clock = lambda: now + 3601
    assert client.get(
        "/client/shop-a", headers={"Authorization": "Bearer " + token}
    ).status_code in {403, 404}


def test_login_rate_limit_csrf_and_bounded_body(tmp_path):
    _app, client, _a, _b = setup(tmp_path)
    assert (
        client.post(
            "/client/shop-a/login",
            data={"password": FAKE_PASSWORD},
            headers={"Origin": "https://other.invalid"},
        ).status_code
        == 403
    )
    assert (
        client.post("/client/shop-a/login", content="password=" + ("x" * 5000)).status_code == 413
    )
    assert client.post("/client/shop-a/login", content="password=a&password=b").status_code == 403
    for _ in range(6):
        wrong = login(client, password="wrong-password-value")
        assert wrong.status_code == 403 and "That password did not match" in wrong.text
    response = login(client)
    assert response.status_code == 429 and response.headers["retry-after"] == "300"
    assert "Wait five minutes" in response.text


def test_session_and_rate_limit_memory_are_bounded():
    now = [10.0]
    store = OwnerSessions(ttl=5, capacity=2, clock=lambda: now[0])
    first = store.issue("a", HASH)
    store.issue("a", HASH)
    store.issue("a", HASH)
    assert not store.valid(first, "a", HASH) and len(store.sessions) == 2
    for n in range(600):
        store.allow_login("a", str(n))
    assert len(store.attempts) == 512
    now[0] += 6
    store.issue("a", HASH)
    assert len(store.sessions) == 1


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_database_filters_tenant_before_limit_and_includes_no_foreign_data(tmp_path):
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    store = ReportOutbox(dsn)
    await store.initialize()
    _app, client, _a, _b = setup(tmp_path, dsn=dsn)
    base = datetime.now(UTC) - timedelta(days=1)
    own = _call_report("shop-a").model_copy(update={"call_id": uuid4().hex, "ended_at": base})
    await store.enqueue(own, [])
    for n in range(55):
        foreign = _call_report(
            "shop-b", intake=CallIntake(caller_name="FOREIGN-PRIVATE-CALLER")
        ).model_copy(update={"call_id": uuid4().hex, "ended_at": base + timedelta(seconds=n + 1)})
        await store.enqueue(foreign, [])
    login(client)
    response = await asyncio.to_thread(client.get, "/client/shop-a/reports?limit=1")
    assert response.status_code == 200
    assert response.json()["reports"][0]["call_id"] == own.call_id
    assert "FOREIGN-PRIVATE-CALLER" not in response.text
    page = await asyncio.to_thread(client.get, "/client/shop-a")
    assert "FOREIGN-PRIVATE-CALLER" not in page.text


async def test_file_reload_disable_and_reenable_cannot_restore_an_old_session(tmp_path):
    import json

    from app.tenants.registry import ReloadingTenantRegistry

    app, client, a, _b = setup(tmp_path)
    path = tmp_path / "private-tenants.json"
    data = {
        "tenants": [
            {
                "id": "shop-a",
                "business": {"name": "Shop A"},
                "dashboard_password_hash": HASH,
                "enabled": True,
            }
        ]
    }
    path.write_text(json.dumps(data))
    registry = ReloadingTenantRegistry(Settings(_env_file=None, tenants_file=path))
    app.state.tenants = registry
    assert login(client).status_code == 303
    token = client.cookies.get(cookie_name(a))
    first = registry.session_generation
    data["tenants"][0]["enabled"] = False
    path.write_text(json.dumps(data))
    assert await registry.reload_if_changed()
    data["tenants"][0]["enabled"] = True
    path.write_text(json.dumps(data))
    assert await registry.reload_if_changed()
    assert registry.session_generation != first
    assert (
        client.get("/client/shop-a", headers={"Authorization": "Bearer " + token}).status_code
        == 403
    )
    assert login(client).status_code == 303
    assert client.get("/client/shop-a").status_code == 200


async def test_the_login_limiter_keys_on_the_ingress_peer_not_the_socket(tmp_path):
    """Behind the ingress every request has the ingress address; a shared key
    would throttle the whole shop instead of the attacker."""
    from starlette.requests import Request

    from app.api.routes.clients import _client_key

    scope = {
        "type": "http",
        "headers": [(b"x-forwarded-for", b"203.0.113.9, 198.51.100.7")],
        "client": ("10.0.0.1", 4444),
    }
    request = Request(scope)
    assert _client_key(request) == "198.51.100.7"


@pytest.mark.parametrize(
    ("status", "wording"),
    [
        ("disabled", "switched off"),
        ("held_storage", "safe alert tracking is unavailable"),
        ("failed", "rejected the owner alert"),
        ("unknown", "outcome is unknown"),
        ("dry_run", "Test mode"),
    ],
)
def test_the_shop_calls_page_states_an_alert_that_did_not_go_out(
    tmp_path, status, wording
):
    app, client, _a, _b = setup(tmp_path)
    report = _call_report(
        "shop-a",
        intake=CallIntake(
            caller_name="Jordan", urgency="emergency", emergency_alert_status=status
        ),
    )
    app.state.settings.call_log_path.write_text(report.model_dump_json() + "\n")
    login(client)
    page = client.get("/client/shop-a")
    assert page.status_code == 200
    assert "Owner alert:" in page.text
    assert wording in page.text
    assert "not proof it was delivered" not in page.text


def test_a_historical_report_without_the_alert_field_is_not_called_unrequested(tmp_path):
    """Rows saved before the field existed read as unrecorded, never as a decision."""
    import json

    app, client, _a, _b = setup(tmp_path)
    report = _call_report(
        "shop-a", intake=CallIntake(caller_name="Jordan", urgency="emergency")
    )
    payload = json.loads(report.model_dump_json())
    payload["intake"].pop("emergency_alert_status", None)
    app.state.settings.call_log_path.write_text(json.dumps(payload) + "\n")
    login(client)
    page = client.get("/client/shop-a")
    assert page.status_code == 200
    assert "no saved owner-alert outcome" in page.text
    assert "No owner alert was requested" not in page.text


def test_a_routine_call_with_no_alert_shows_no_alert_line(tmp_path):
    app, client, _a, _b = setup(tmp_path)
    report = _call_report("shop-a", intake=CallIntake(caller_name="Jordan", urgency="routine"))
    app.state.settings.call_log_path.write_text(report.model_dump_json() + "\n")
    login(client)
    page = client.get("/client/shop-a")
    assert page.status_code == 200
    assert "Owner alert" not in page.text


def test_a_missing_archive_is_not_shown_as_zero_requests(tmp_path):
    _app, client, shop_a, _ = setup(tmp_path)
    login(client)
    page = client.get(f"/client/{shop_a.id}/requests")

    assert page.status_code == 200
    assert "not set up on this deployment" in page.text
    assert "Staff requests, last 28 days (0)" not in page.text
    assert "latest 0 matches" not in page.text
    assert "Nothing is listed from the archive" in page.text


def test_the_jobs_page_does_not_lead_with_the_calls_description(tmp_path):
    _app, client, shop_a, _ = setup(tmp_path)
    login(client)
    page = client.get(f"/client/{shop_a.id}/requests")

    assert "Every job and customer text this shop has, newest first" in page.text
    assert "Every call this shop took" not in page.text


def test_sign_in_works_behind_a_tls_terminating_proxy(tmp_path):
    """A real sign-in post is not refused as cross-origin behind the ingress.

    The app sees plain HTTP and a rewritten Host there, so comparing the
    Origin against request.url refused the shop's own sign-in. The check now
    matches hostnames, including X-Forwarded-Host.
    """
    _app, client, _a, _b = setup(tmp_path)
    response = client.post(
        "/client/shop-a/login",
        data={"password": "wrong-password-value"},
        headers={
            "Origin": "https://portal.example.com",
            "X-Forwarded-Host": "portal.example.com",
            "X-Forwarded-Proto": "https",
        },
        follow_redirects=False,
    )
    # Reached the password check (the login page with its message), not the
    # cross-origin refusal, which is a bare JSON 403.
    assert response.status_code == 403
    assert "did not match" in response.text


def test_a_foreign_origin_is_still_refused(tmp_path):
    _app, client, _a, _b = setup(tmp_path)
    response = client.post(
        "/client/shop-a/login",
        data={"password": FAKE_PASSWORD},
        headers={"Origin": "https://evil.example.com", "X-Forwarded-Host": "portal.example.com"},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}
