"""The panel is built around shops: the shop list is the front door.

Every other screen is a view of one shop, so a page that shows a shop's calls,
queue or money has to say which shop it belongs to, and the landing page has to
be the list of shops rather than a cross-shop dashboard.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry

TOKEN = "test-admin-token"
AUTH_COOKIE = {"Cookie": f"admin_token={TOKEN}"}


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        owner_dashboard_token=TOKEN,
        call_log_path=tmp_path / "calls.jsonl",
        work_calendar_path=tmp_path / "calendar.jsonl",
        call_state_database_url=None,
    )


@contextlib.contextmanager
def _client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(app) as client:
        app.state.settings = settings
        app.state.tenants = InMemoryTenantRegistry(
            [
                Tenant(
                    id="demo",
                    business={"name": "River City Heating & Air"},
                    phone_numbers=("+13175587752",),
                ),
                Tenant(id="client", business={"name": "Placeholder Client"}),
            ]
        )
        yield client


def test_the_landing_page_is_the_shop_list(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        page = client.get("/admin", headers=AUTH_COOKIE)
        assert page.status_code == 200
        body = page.text
        assert "<h1>Shops</h1>" in body
        assert "River City Heating" in body
        assert "Placeholder Client" in body
        # With no shop store the page says so instead of offering a form that
        # cannot save; the store-backed case is covered in the editor tests.
        assert "cannot be added here" in body
        assert "/admin/shops/demo#edit" in body
        # The dashboard is no longer the front door.
        assert "Waiting for you" not in body


def test_the_shop_row_carries_number_enabled_and_trial(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        body = client.get("/admin", headers=AUTH_COOKIE).text
        assert "+13175587752" in body
        assert "enabled" in body
        assert "no trial set" in body
        assert "no number" in body  # the client shop has none


def test_a_shop_that_cannot_answer_says_so_instead_of_enabled(tmp_path: Path) -> None:
    """The pill has to answer "will a caller get anything", not "is a flag set"."""
    with _client(_settings(tmp_path)) as client:
        body = client.get("/admin", headers=AUTH_COOKIE).text
        # The client shop is enabled, has no number and no trial.
        assert "enabled, no number" in body
        # The demo shop has a number and no trial end, so it answers.
        assert "answering calls" in body


def test_an_ended_trial_is_named_on_the_row(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    with TestClient(app) as client:
        app.state.settings = _settings(tmp_path)
        app.state.tenants = InMemoryTenantRegistry(
            [
                Tenant(
                    id="demo",
                    business={"name": "River City Heating & Air"},
                    phone_numbers=("+13175587752",),
                    trial={
                        "started_at": datetime.now(UTC) - timedelta(days=40),
                        "ends_at": datetime.now(UTC) - timedelta(days=5),
                        "max_minutes": 30,
                        "max_call_seconds": 300,
                    },
                )
            ]
        )
        body = client.get("/admin", headers=AUTH_COOKIE).text
        assert "enabled, trial ended" in body
        assert "answering calls" not in body


def test_memory_admin_is_not_glued_to_the_intro_sentence(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        body = client.get("/admin", headers=AUTH_COOKIE).text
        assert 'its queue and its money. <a href="/admin/context"' not in body


def test_the_shop_list_keeps_the_setup_ticks_out(tmp_path: Path) -> None:
    """A manual tick list reads as "broken shop" on a page about which shops exist."""
    with _client(_settings(tmp_path)) as client:
        body = client.get("/admin", headers=AUTH_COOKIE).text
        assert "Number bought" not in body
        assert "not done" not in body


def test_today_still_exists_but_is_not_the_front_door(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        page = client.get("/admin/today", headers=AUTH_COOKIE)
        assert page.status_code == 200
        assert "<h1>Today</h1>" in page.text
        assert "Waiting for you" in page.text


def test_the_only_menu_item_is_the_shop_list(tmp_path: Path) -> None:
    """One level: the shop list. Everything else is inside a shop page."""
    with _client(_settings(tmp_path)) as client:
        body = client.get("/admin", headers=AUTH_COOKIE).text
        assert 'class="tab on" href="/admin"' in body
        for gone in ("/admin/today", "/admin/queue", "/admin/money", "/admin/health"):
            assert f'href="{gone}"' not in body, gone


def test_the_landing_page_still_needs_the_cookie(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        assert client.get("/admin").status_code == 403
        assert client.get("/admin", headers=AUTH_COOKIE).status_code == 200


def test_a_shop_queue_names_the_shop_and_links_back(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        page = client.get("/admin/shops/demo/queue", headers=AUTH_COOKIE)
        assert page.status_code == 200
        assert "River City Heating" in page.text
        assert 'href="/admin"' in page.text


def test_a_shop_calls_page_names_the_shop(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        page = client.get("/admin/shops/demo/calls", headers=AUTH_COOKIE)
        assert page.status_code == 200
        assert "<h1>Calls</h1>" in page.text
        assert "<code>demo</code>" in page.text


def test_a_shop_money_page_says_plainly_when_there_is_nothing_to_bill(tmp_path: Path) -> None:
    (tmp_path / "calls.jsonl").write_text("", encoding="utf-8")
    with _client(_settings(tmp_path)) as client:
        page = client.get("/admin/shops/demo/money", headers=AUTH_COOKIE)
        assert page.status_code == 200
        assert "River City Heating" in page.text
        assert "nothing to bill yet" in page.text


def test_an_unknown_shop_is_a_404_on_every_scoped_page(tmp_path: Path) -> None:
    with _client(_settings(tmp_path)) as client:
        for path in ("queue", "calls", "money"):
            assert client.get(f"/admin/shops/nope/{path}", headers=AUTH_COOKIE).status_code == 404


def test_the_shop_page_carries_its_calls_queue_and_money_inline(tmp_path: Path) -> None:
    """The shop page is the whole shop; nobody has to leave it to see the rest."""
    with _client(_settings(tmp_path)) as client:
        body = client.get("/admin/shops/demo", headers=AUTH_COOKIE).text
        for heading in ("<h2>Calls</h2>", "<h2>Queue</h2>", "<h2>Money</h2>", '<h2 id="edit">'):
            assert heading in body, heading
