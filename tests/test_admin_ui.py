"""One look, one nav: every admin screen is built from app.admin.ui."""

from __future__ import annotations

import pytest

from app.admin.ui import (
    ADMIN_TABS,
    ADMIN_UTILITY_TABS,
    CSS,
    admin_shell,
    banner,
    client_shell,
    provider_banner,
    provider_hint,
    provider_sentence,
    shell,
)


def test_shell_carries_the_shared_styles_and_every_tab() -> None:
    page = admin_shell("Shops", "<h1>Shops</h1>", active="shops")
    assert CSS.strip()[:20] in page
    assert 'name="viewport"' in page
    for _key, label, href in ADMIN_TABS:
        assert f'href="{href}"' in page, label
    for _key, label, href in ADMIN_UTILITY_TABS:
        assert f'href="{href}"' in page, label
    assert 'class="tab on" href="/admin"' in page


def test_shell_marks_the_active_tab_once() -> None:
    page = admin_shell("Shops", "<h1>Shops</h1>", active="shops")
    assert page.count('class="tab on"') == 1
    assert 'aria-current="page"' in page


def test_a_retired_area_highlights_nothing() -> None:
    page = admin_shell("Clients", "<h1>Clients</h1>", active="clients")
    assert page.count('class="tab on"') == 0


def test_client_shell_links_the_shop_pages() -> None:
    page = client_shell("Calls", "<h1>Calls</h1>", tenant_id="shop-a", active="calls")
    assert 'href="/client/shop-a"' in page
    assert 'href="/client/shop-a/requests"' in page
    assert "shop-a" in page


def test_shell_without_tabs_is_a_plain_page() -> None:
    page = shell("Sign in", "<h1>Sign in</h1>", brand="ServiceRing")
    assert "<nav" not in page
    assert "Sign in" in page


def test_banner_carries_the_next_step() -> None:
    page = banner("That number is already in use", kind="err", next_step="Search again.")
    assert "already in use" in page
    assert 'class="banner err"' in page
    assert 'class="next">Search again.' in page


def test_banner_escapes_what_it_shows() -> None:
    assert "&lt;script&gt;" in banner("<script>x</script>")


@pytest.mark.parametrize(
    "raw, expected",
    [
        ('{"errors":[{"detail":"Number is already in use"}]}', "Number is already in use"),
        ('{"message":"Insufficient funds"}', "Insufficient funds"),
        ('{"error":{"title":"Not authorised"}}', "Not authorised"),
        ("plain text refusal", "plain text refusal"),
        ("", "The provider did not say what went wrong."),
    ],
)
def test_provider_sentence_reads_the_provider(raw: str, expected: str) -> None:
    sentence, _detail = provider_sentence(raw)
    assert sentence == expected


def test_provider_sentence_keeps_json_away_from_the_sentence() -> None:
    raw = '{"errors":[{"detail":"Bad request","code":"10007"}]}'
    sentence, detail = provider_sentence(raw)
    assert "{" not in sentence and "code" not in sentence
    assert detail == raw


def test_provider_hint_matches_common_refusals() -> None:
    assert "TELNYX_API_KEY" in provider_hint("401 Unauthorized")
    assert "Top up" in provider_hint('{"detail":"insufficient funds"}')
    assert "already in use" in provider_hint('{"detail":"Number is already in use"}')
    assert provider_hint("something new") .startswith("Nothing was changed")


def test_provider_banner_folds_the_raw_response_away() -> None:
    raw = '{"errors":[{"detail":"Number is already in use"}]}'
    page = provider_banner(raw)
    assert "Telnyx refused this: Number is already in use." in page
    assert "<details>" in page and "<pre>" in page
    assert page.index("<details>") > page.index("refused this")
    assert 'class="next"' in page


def test_the_tab_row_wraps_instead_of_scrolling_out_of_view() -> None:
    """At phone width every tab must be visible, not cut off at the edge.

    The row used to scroll sideways with the scrollbar hidden, so the last tab
    was clipped mid-word on a 390px screen and in every screenshot of it.
    """
    rule = CSS.split(".tabs {", 1)[1].split("}", 1)[0]
    assert "flex-wrap:wrap" in rule.replace(" ", "")
    assert "overflow-x" not in rule


def test_no_admin_table_is_rendered_without_a_header_row() -> None:
    """Every table says what its columns are, at every width.

    Today's money and lights blocks once carried their labels only as
    data-label, which the narrow layout shows and the wide one hides, so on a
    desktop the morning screen rendered bare amounts and bare pills.
    """
    from datetime import UTC, datetime

    from app.admin.screens import (
        QueueItem,
        render_consoles,
        render_health,
        render_queue,
        render_today,
    )

    now = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    item = QueueItem("missing_details", "Call missing a name or address", "shop-a",
                     now, "no name captured on a 74s call", "/admin/calls")
    pages = {
        "today": render_today(
            tenants=[], calls=[], items=[item], db_state="up", webhook_missing=[],
            deploy_marker="?", changes=[], now=now, period_calls=[],
            period_source="saved reports",
        ),
        "queue": render_queue([item], now=now),
        "health": render_health(
            tenants=[], calls=[], call_source="jsonl", db_state="up",
            webhook_missing=[], deploy_marker="?", now=now,
        ),
        "consoles": render_consoles(
            [], admin_url="https://example.com/admin", webhook_url="https://example.com/wh"
        ),
    }
    for name, page in pages.items():
        assert page.count("<table") == page.count("<thead>"), name
    for name in ("today", "queue", "health"):
        assert pages[name].count("<table") >= 1, name


def test_a_table_header_and_a_shop_id_cannot_break_mid_word() -> None:
    """Column headers and ids stay whole: "Waiti ng" and "river- city" read as errors."""
    assert "th { color:var(--dim); font-weight:500; white-space:nowrap; }" in CSS
    assert "td code { white-space:nowrap; overflow-wrap:normal; }" in CSS
