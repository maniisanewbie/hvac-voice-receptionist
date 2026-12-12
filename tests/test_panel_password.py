"""The panel's own password: stored hash, signed sessions, change, sign out.

The owner asked for a password he can set and change from the panel, a 30-day
session, a real sign-out, and no reset path that hands the panel to anyone who
reaches the login page. These tests hold that shape.

The session cookie is Secure, and httpx will not send a Secure cookie back over
plain http, so these tests carry the token in a Cookie header the way a browser
over TLS would.
"""

import asyncio
import contextlib
import re
import time
from collections.abc import Iterator
from pathlib import Path

from fastapi.testclient import TestClient

from app.admin.panel_password import InMemoryPanelStore, PanelPassword
from app.core.config import Settings
from app.main import app
from app.owner_auth import verify_password
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry

TOKEN = "deploy-token-1234"
NEW = "a-longer-panel-password"
COOKIE = "admin_token"


def _settings(tmp_path: Path, token: str | None = TOKEN) -> Settings:
    return Settings(
        owner_dashboard_token=token,
        call_log_path=tmp_path / "calls.jsonl",
        work_calendar_path=tmp_path / "calendar.jsonl",
        call_state_database_url=None,
    )


class Browser:
    """One browser tab: holds the cookie it was given, sends it on every request."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.token: str | None = None

    def _headers(self) -> dict[str, str]:
        return {"Cookie": f"{COOKIE}={self.token}"} if self.token else {}

    def get(self, path: str, **kwargs):
        return self.client.get(path, headers=self._headers(), **kwargs)

    def post(self, path: str, data: dict | None = None, **kwargs):
        response = self.client.post(
            path, data=data or {}, headers=self._headers(), follow_redirects=False, **kwargs
        )
        issued = response.cookies.get(COOKIE)
        if issued:
            self.token = issued
        return response

    def sign_in(self, password: str):
        self.token = None
        return self.post("/admin/login", {"token": password})

    def csrf(self) -> str:
        page = self.get("/admin/password")
        assert page.status_code == 200, page.text
        match = re.search(r'name="csrf" value="([^"]+)"', page.text)
        assert match, page.text
        return match.group(1)

    def change(self, current: str, new: str, confirm: str | None = None):
        return self.post(
            "/admin/password",
            {
                "csrf": self.csrf(),
                "current": current,
                "new": new,
                "confirm": new if confirm is None else confirm,
            },
        )


def _token_of() -> str | None:
    token = app.state.settings.owner_dashboard_token
    return token.get_secret_value() if token is not None else None


@contextlib.contextmanager
def _client(settings: Settings) -> Iterator[Browser]:
    with TestClient(app) as client:
        app.state.settings = settings
        app.state.tenants = InMemoryTenantRegistry(
            [Tenant(id="demo", business={"name": "River City Heating & Air"})]
        )
        # A fresh store per test: one test's password change must not decide
        # whether the next one can sign in.
        # The sign-in limiter is per process: clear it so one test's attempts
        # do not lock the next one out.
        from app.api.routes.admin import _ADMIN_LOGIN_LIMIT

        _ADMIN_LOGIN_LIMIT.attempts.clear()
        panel = PanelPassword(InMemoryPanelStore(), deploy_token=_token_of)
        asyncio.run(panel.initialize())
        app.state.panel_password = panel
        yield Browser(client)


def test_login_issues_a_signed_session_not_the_password(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        response = browser.sign_in(TOKEN)
        assert response.status_code == 303
        assert browser.token and browser.token != TOKEN
        assert browser.token.startswith("v1.")
        assert "Max-Age=2592000" in response.headers["set-cookie"]  # 30 days
        assert browser.get("/admin").status_code == 200


def test_changed_password_replaces_the_old_one(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        assert browser.change(TOKEN, NEW).status_code == 303
        # The deploy token was the old password; it must stop working.
        assert browser.sign_in(TOKEN).status_code == 403
        assert browser.sign_in(NEW).status_code == 303
        assert browser.get("/admin").status_code == 200


def test_the_session_that_changed_the_password_survives(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        assert browser.change(TOKEN, NEW).status_code == 303
        assert browser.token
        assert browser.get("/admin").status_code == 200
        assert browser.get("/admin/shops/demo").status_code == 200


def test_the_hash_is_stored_and_the_deploy_token_is_untouched(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        panel = app.state.panel_password
        assert panel.uses_deploy_token()
        assert browser.change(TOKEN, NEW).status_code == 303
        assert not panel.uses_deploy_token()
        assert panel.stored_hash is not None and NEW not in panel.stored_hash
        assert panel.deploy_token == TOKEN
        assert verify_password(NEW, panel.stored_hash)
        # A stored hash outlives the process that wrote it: a second app start
        # on the same store reads the same password back.
        reborn = PanelPassword(panel._store, deploy_token=TOKEN)
        asyncio.run(reborn.initialize())
        assert reborn.verify(NEW)
        assert not reborn.verify(TOKEN)


def test_changing_the_deploy_token_resets_the_password(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        panel = app.state.panel_password
        store = panel._store
        assert browser.change(TOKEN, NEW).status_code == 303
        # Whoever runs the deployment changes the token: that is the recovery
        # path the page promises, so the new token is the password again.
        app.state.settings = _settings(tmp_path, token="a-brand-new-deploy-token")
        reborn = PanelPassword(store, deploy_token=_token_of)
        asyncio.run(reborn.initialize())
        assert reborn.uses_deploy_token()
        assert reborn.verify("a-brand-new-deploy-token")
        assert not reborn.verify(NEW)


def test_wrong_current_password_changes_nothing(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        response = browser.change("not-the-current-one", NEW)
        assert response.status_code == 400
        assert "not the current password" in response.text
        assert app.state.panel_password.uses_deploy_token()
        assert browser.sign_in(TOKEN).status_code == 303


def test_mismatched_repeat_and_short_password_are_refused(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        assert browser.change(TOKEN, NEW, confirm="something-else").status_code == 400
        short = browser.change(TOKEN, "short")
        assert short.status_code == 400
        assert "12 to 256" in short.text
        assert app.state.panel_password.uses_deploy_token()


def test_password_change_needs_the_form_token(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        response = browser.post(
            "/admin/password", {"current": TOKEN, "new": NEW, "confirm": NEW}
        )
        assert response.status_code == 403
        assert app.state.panel_password.uses_deploy_token()


def test_signed_out_session_stops_working(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        stolen = browser.token
        assert browser.post("/admin/logout").status_code == 303
        browser.token = stolen
        assert browser.get("/admin").status_code == 403


def test_expired_and_forged_sessions_are_refused(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        browser.sign_in(TOKEN)
        panel = app.state.panel_password
        browser.token = f"v1.{int(time.time()) - 1}.{'0' * 32}"
        assert browser.get("/admin").status_code == 403
        browser.token = f"v1.{int(time.time()) + 999}.{'0' * 32}"
        assert browser.get("/admin").status_code == 403
        # A real token still works, so the refusal was the forgery, not the guard.
        browser.token = panel.issue()
        assert browser.get("/admin").status_code == 200


def test_there_is_no_reset_path(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as browser:
        for path in (
            "/admin/reset",
            "/admin/forgot-password",
            "/admin/password/reset",
            "/admin/recover",
        ):
            assert browser.get(path).status_code == 404, path
        page = browser.get("/admin/login").text
        assert "no reset link" in page
        assert "forgot" not in page.lower()


def test_login_is_hidden_when_no_password_is_configured(tmp_path: Path) -> None:
    with _client(_settings(tmp_path, token=None)) as browser:
        assert browser.get("/admin/login").status_code == 404
        assert (
            browser.get("/admin/password", follow_redirects=False).status_code == 303
        )
