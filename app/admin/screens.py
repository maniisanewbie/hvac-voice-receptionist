"""Today, Queue, Health and Consoles: the screens an operator opens first.

The panel is five screens, in the order a day uses them: Today answers "is
anything broken", Queue holds everything waiting for a person, Shops and Money
and Health are where you go when Today sends you. Two utilities sit outside
that list: Consoles, the external links with the ids to copy, and the change
log.

The queue is derived, never stored. A row exists because the underlying thing
is still wrong, and it disappears when that changes: a missing address is
cleared by the address arriving, not by a done button that goes stale and lies.
Rows older than seven days fold away, because an unresolved row nobody has
touched in a week is a decision about the product, not a task.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any

from app.admin.ui import admin_shell, banner
from app.reporting.emergency import (
    alert_confirmed_sent,
    alert_outcome_text,
    alert_short_text,
    recorded_alert_status,
)

QUEUE_DECAY_DAYS = 7
QUIET_SHOP_HOURS = 48
SHORT_CALL_SECONDS = 30.0


def e(value: Any) -> str:
    return escape(str(value), quote=True)


@dataclass(frozen=True)
class QueueItem:
    """One thing waiting for a person, with the single place to go next."""

    kind: str
    label: str
    shop: str
    since: datetime
    line: str
    href: str

    def age(self, now: datetime) -> str:
        delta = now - self.since
        hours = delta.total_seconds() / 3600
        if hours <= 0:
            # A clock skew or a record stamped ahead of us is not "minus 64 min".
            return "just now"
        if hours < 1:
            return f"{int(delta.total_seconds() // 60)} min"
        if hours < 48:
            return f"{int(hours)} h"
        return f"{int(hours // 24)} d"


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _call_when(call: Any) -> datetime | None:
    return _aware(getattr(call, "ended_at", None))


def report_duration(call: Any) -> float | None:
    duration = getattr(call, "billed_seconds", None)
    return duration if duration is not None and math.isfinite(duration) and duration >= 0 else None


def report_length(call: Any) -> str:
    duration = report_duration(call)
    return "Unknown" if duration is None else f"{duration:.0f}s"


def build_queue(
    tenants: Iterable[Any],
    calls: Iterable[Any],
    now: datetime,
    *,
    texts_without_shop: Iterable[Any] = (),
    unfinished_requests: Iterable[Any] = (),
    phone_freshness: dict[str, datetime | None] | None = None,
    trial_usage: dict[str, tuple[float | None, str]] | None = None,
) -> list[QueueItem]:
    """Every unresolved exception, oldest first, with the seven-day fold."""
    shops = {tenant.id: tenant for tenant in tenants}
    horizon = now - timedelta(days=QUEUE_DECAY_DAYS)
    items: list[QueueItem] = []

    def fresh(when: datetime | None) -> bool:
        return when is not None and when >= horizon

    calls = list(calls)
    for call in calls:
        when = _call_when(call)
        if not fresh(when):
            continue
        intake = getattr(call, "intake", None)
        name = getattr(intake, "caller_name", "") or ""
        address = getattr(intake, "service_address", "") or ""
        shop = call.tenant_id or "no shop"
        href = f"/admin/calls?call={e(call.call_id)}"
        billed = report_duration(call)
        hazard = getattr(intake, "safety_hazard", "") or ""
        if hazard and not address:
            items.append(
                QueueItem(
                    "emergency",
                    "Emergency with no address",
                    shop,
                    when,
                    f"{hazard.replace('_', ' ')} reported, nothing to send a technician to",
                    href,
                )
            )
        alert = recorded_alert_status(intake)
        if (getattr(intake, "urgency", "") == "emergency" or hazard) and not alert_confirmed_sent(
            alert
        ):
            items.append(
                QueueItem(
                    "emergency_alert",
                    "Emergency call, owner alert not confirmed sent",
                    shop,
                    when,
                    alert_outcome_text(alert),
                    href,
                )
            )
        if not name or not address:
            missing = " and ".join(
                part
                for part, value in (("name", name), ("address", address))
                if not value
            )
            items.append(
                QueueItem(
                    "missing_details",
                    "Call missing a name or address",
                    shop,
                    when,
                    f"no {missing} captured"
                    + (f" on a {billed:.0f}s call" if billed is not None else "; duration unknown"),
                    href,
                )
            )
        if billed is not None and billed < SHORT_CALL_SECONDS and not hazard:
            items.append(
                QueueItem(
                    "short_call",
                    "Call under 30 seconds",
                    shop,
                    when,
                    f"ended after {billed:.0f}s "
                    f"({getattr(call, 'end_reason', '') or 'no reason recorded'})",
                    href,
                )
            )

    for tenant in shops.values():
        if not tenant.enabled:
            continue
        checked = phone_freshness is not None and tenant.id in phone_freshness
        if not checked:
            stamps = [_call_when(c) for c in calls if c.tenant_id == tenant.id
                      and c.channel == "phone"]
            newest = max((t for t in stamps if t is not None), default=None)
        else:
            newest = phone_freshness.get(tenant.id)
        has_line = bool(tenant.phone_numbers or getattr(tenant.owner_sms, "number", None))
        if has_line and newest is None:
            scope = "the retained reports checked" if checked else "the recent view"
            items.append(
                QueueItem(
                    "no_saved_reports", "Assigned line with no reports in this view",
                    tenant.id, now,
                    f"No saved phone report in {scope}. "
                    "Check the report source and the line; carrier traffic is not verified.",
                    f"/admin/shops/{e(tenant.id)}",
                )
            )
        elif has_line and newest is not None and newest < now - timedelta(hours=QUIET_SHOP_HOURS):
            evidence = "Last saved phone report" if checked else "Last phone report in this view"
            items.append(
                QueueItem(
                    "quiet_shop", "Last saved report over 48 hours ago", tenant.id, newest,
                    f"{evidence}: {newest.strftime('%d %b %H:%M')} UTC. "
                    "Check the line and report pipeline; carrier traffic is not verified.",
                    f"/admin/shops/{e(tenant.id)}",
                )
            )
        trial = tenant.trial
        result = (trial_usage or {}).get(tenant.id)
        if trial is not None and now < trial.ends_at and result is not None:
            seconds, reason = result
            if seconds is None:
                items.append(
                    QueueItem(
                        "trial_usage_unavailable", "Trial usage unavailable", tenant.id, now,
                        f"{reason} The total cap is not enforced when usage is unknown. "
                        "Phone calls still have a per-call cap and trial expiry.",
                        f"/admin/shops/{e(tenant.id)}",
                    )
                )
            elif seconds >= 0.8 * trial.max_minutes * 60:
                items.append(
                    QueueItem(
                        "near_plan", "Saved trial usage is at least 80% of the cap", tenant.id,
                        now, f"{seconds / 60:.1f} of {trial.max_minutes:g} minutes in saved phone "
                        "and browser reports. Ongoing or unsaved calls are not included; "
                        "a strict total cap is not enforced across both channels.",
                        f"/admin/shops/{e(tenant.id)}",
                    )
                )

    if "" in (trial_usage or {}):
        _, reason = trial_usage[""]
        items.append(QueueItem("trial_usage_unavailable", "Trial usage unavailable", "All shops",
                               now, reason, "/admin/shops"))

    for request in unfinished_requests:
        when = _aware(getattr(request, "created_at", None) or getattr(request, "when", None))
        if not fresh(when):
            continue
        urgency = str(getattr(request, "urgency", "") or "routine")
        items.append(
            QueueItem(
                "unfinished_request",
                "Request with no decision",
                str(getattr(request, "tenant_id", "") or "no shop"),
                when,
                f"{urgency} request, "
                f"{str(getattr(request, 'issue_summary', '') or 'no summary')[:80]}",
                f"/admin/shops/{e(str(getattr(request, 'tenant_id', '') or ''))}",
            )
        )

    for text in texts_without_shop:
        when = _aware(
            getattr(text, "created_at", None)
            or getattr(text, "received_at", None)
            or getattr(text, "when", None)
        )
        if not fresh(when):
            continue
        items.append(
            QueueItem(
                "text_no_shop",
                "Text that matched no shop",
                "no shop",
                when,
                str(getattr(text, "preview", "") or getattr(text, "body", "") or "text waiting"),
                "/admin/inbox",
            )
        )

    return sorted(items, key=lambda item: item.since)


def queue_counts(items: Iterable[QueueItem]) -> dict[str, tuple[str, int]]:
    """Label and count per kind, in the order the queue shows them."""
    counts: dict[str, tuple[str, int]] = {}
    for item in items:
        label, seen = counts.get(item.kind, (item.label, 0))
        counts[item.kind] = (label, seen + 1)
    return counts


# ------------------------------------------------------------------ the screens


def _verdict(tenants: int, calls_today: int | None, items: list[QueueItem], db_state: str) -> str:
    shop_word = "shop" if tenants == 1 else "shops"
    report_word = "report" if calls_today == 1 else "reports"
    # The count is a UTC day, not the shop's day: name it, because the operator
    # reads this line first and a shop west of UTC has calls from yesterday
    # evening inside it.
    reports = (f"{calls_today} call {report_word} since midnight UTC"
               if calls_today is not None else "call report totals unavailable")
    snapshot = f"{tenants} {shop_word}, {reports}"
    if db_state == "down":
        return (
            f"{snapshot}. "
            "The database is down, so call state is not being saved: fix that first."
        )
    if not items:
        return f"{snapshot}, no flagged items."
    plural = "s" if len(items) != 1 else ""
    verb = "need" if len(items) != 1 else "needs"
    return (
        f"{snapshot}, "
        f"{len(items)} thing{plural} {verb} you."
    )


def _today_by_shop(tenants: list[Any], calls: list[Any], now: datetime) -> str:
    from app.api.routes.admin_money import estimate_voice

    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = []
    for tenant in tenants:
        today = [
            call
            for call in calls
            if call.tenant_id == tenant.id and (_call_when(call) or now) >= midnight
        ]
        named = sum(1 for call in today if getattr(call.intake, "caller_name", ""))
        addressed = sum(1 for call in today if getattr(call.intake, "service_address", ""))
        minutes = estimate_voice(today)
        duration = f"{minutes:.1f} min" if minutes is not None else "Unavailable"
        flag = " <span class='pill off'>no reports</span>" if not today else ""
        link = f'<a href="/admin/shops/{e(tenant.id)}">{e(tenant.id)}</a>{flag}'
        rows.append(
            "<tr>"
            f'<td data-label="Shop">{link}</td>'
            f'<td data-label="Call reports">{len(today)}</td>'
            f'<td data-label="With caller name">{named}</td>'
            f'<td data-label="With address">{addressed}</td>'
            f'<td data-label="Reported phone time">{duration}</td>'
            "</tr>"
        )
    if not rows:
        return "<p class='muted'>No shops configured yet.</p>"
    return (
        "<table><thead><tr><th>Shop</th><th>Call reports</th><th>With caller name</th>"
        "<th>With address</th><th>Reported phone time</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        "<p class='muted'>These counts use saved call reports since midnight UTC. A call can reach"
        " the carrier without a report, so no reports does not prove the line was quiet.</p>"
    )


def _deploy_marker_line(deploy_marker: str, build_commit: str = "") -> str:
    """One line an operator can act on: the value when set, plain words when not.

    The build commit answers "which build is this" when the deploy marker does
    not, so the wording never claims the page cannot say and then says it.
    """
    marker_set = deploy_marker not in ("", "?")
    if build_commit:
        built = f"Built from commit <code>{e(build_commit)}</code>."
        if marker_set:
            return f"Deploy marker <code>DEPLOY_BUMP={e(deploy_marker)}</code>. {built}"
        return f"{built} Deploy marker not set on this build."
    if marker_set:
        return (
            f"Deploy marker <code>DEPLOY_BUMP={e(deploy_marker)}</code>. "
            "Build commit not baked into this image."
        )
    return (
        "Deploy marker not set on this build, and no build commit was baked in: "
        "this page cannot say which build it is."
    )


def _held_greeting_line(shops: list[str]) -> str:
    """Name the shops whose own greeting was held back, on the page they open."""
    if not shops:
        return ""
    names = ", ".join(e(shop) for shop in shops)
    return (
        f"<strong>Greeting held back for {names}.</strong> The shop's own greeting "
        "does not say the caller is speaking with a virtual assistant, so the "
        "standard greeting plays instead."
    )


def _prompt_mode_line(prompt_mode: str) -> str:
    """Say it plainly when every caller is being told this is a demo line.

    Demo mode is not a test flag with no effect: it changes what the caller
    hears, so it belongs on the screen an operator opens first.
    """
    if prompt_mode != "demo":
        return ""
    return (
        "<strong>Demo mode.</strong> Every caller is told this is the demo line and "
        "asked to role-play a customer. Set <code>PROMPT_MODE=product</code> for a "
        "shop's real line."
    )


def _lights(
    db_state: str,
    webhook_missing: list[str],
    last_call: datetime | None,
    now: datetime,
) -> str:
    def pill(ok: bool, yes: str, no: str) -> str:
        kind = "on" if ok else "off"
        return f"<span class='pill {kind}'>{e(yes if ok else no)}</span>"

    age = "never"
    if last_call is not None:
        minutes = int((now - last_call).total_seconds() // 60)
        # A clock skew or a record from the future must not read as a negative age.
        age = "just now" if minutes <= 0 else f"{minutes} min ago"
    rows = [
        ("App", pill(True, "up", "down")),
        ("Database", pill(db_state == "up", "up", db_state.replace("_", " "))),
        (
            "Phone webhook",
            pill(
                not webhook_missing,
                "configured for every shop",
                "missing for " + ", ".join(webhook_missing),
            ),
        ),
        ("Newest call record", e(age)),
    ]
    return (
        "<table><thead><tr><th>Check</th><th>State</th></tr></thead><tbody>"
        + "".join(
            f'<tr><td data-label="Check">{e(k)}</td>'
            f'<td data-label="State">{v}</td></tr>'
            for k, v in rows
        )
        + "</tbody></table>"
    )


def render_today(
    *,
    tenants: list[Any],
    calls: list[Any],
    items: list[QueueItem],
    db_state: str,
    webhook_missing: list[str],
    deploy_marker: str,
    changes: list[tuple[str, str, datetime, str]] | None,
    now: datetime,
    inbox_error: str = "",
    inbox_off: bool = False,
    period_calls: list[Any] | None = None,
    period_source: str = "source unavailable",
    recent_source: str = "",
    recording_on: bool = False,
    prompt_mode: str = "product",
    build_commit: str = "",
    held_greetings: list[str] | None = None,
) -> str:
    """The morning screen: one page, six blocks, read in about twenty seconds."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    calls_today = [c for c in period_calls or [] if (_call_when(c) or now) >= midnight]
    last_call = max((_call_when(c) for c in calls if _call_when(c)), default=None)
    counts = queue_counts(items)
    queue_rows = "".join(
        f'<tr><td data-label="Type"><a href="/admin/queue#{e(kind)}">{e(label)}</a></td>'
        f'<td data-label="Waiting">{count}</td></tr>'
        for kind, (label, count) in sorted(counts.items(), key=lambda row: -row[1][1])
    )
    queue_block = (
        "<table><thead><tr><th>Type</th><th>Waiting</th></tr></thead>"
        f"<tbody>{queue_rows}</tbody></table>"
        if queue_rows
        else "<p class='muted'>Nothing waiting.</p>"
    )
    if inbox_error:
        queue_block = banner(
            inbox_error,
            kind="err",
            next_step="The queue below is real, but texts with no shop are not in it.",
        ) + queue_block
    elif inbox_off:
        queue_block += (
            "<p class='muted'>Texts to the shared number are switched off on this "
            "deployment, so texts with no shop are not part of this queue.</p>"
        )
    from app.api.routes.admin_money import VOICE_PER_MIN_USD, estimate_voice

    def voice(rows: list[Any]) -> str:
        minutes = estimate_voice(rows)
        return "Unavailable" if minutes is None else f"${minutes * VOICE_PER_MIN_USD:.2f}"

    money_block = '<p class="muted">Period estimates unavailable.</p>'
    shop_block = (
        f'<p class="muted">Saved report totals unavailable: {e(period_source)}. '
        'Calls can reach the carrier without a report.</p>'
    )
    if period_calls is not None:
        # A header row, not only data-label: at desktop width the labels were
        # hidden and the morning screen showed two bare amounts.
        money_block = (
            '<table><thead><tr><th>Amount</th><th>Item</th></tr></thead><tbody>'
            f'<tr><td data-label="Today, voice estimate">{voice(calls_today)}</td>'
            '<td class="item">Today, voice estimate</td></tr>'
            f'<tr><td data-label="Month to date, voice estimate">{voice(period_calls)}</td>'
            '<td class="item">Month to date, voice estimate</td></tr>'
            '</tbody></table>'
        )
        shop_block = (
            f'<p class="muted">Source: {e(period_source)}.</p>'
            + _today_by_shop(tenants, calls_today, now)
        )
    recording_note = " Recording is switched off now." if not recording_on else ""
    money_block += (
        '<p class="muted">Voice estimate from saved reports only, not total spend. '
        f'Text and recording spend are unavailable.{recording_note} '
        'See <a href="/admin/money">Money</a>.</p>'
    )
    verdict = _verdict(len(tenants), len(calls_today) if period_calls is not None else None,
                       items, db_state)
    recent = [row for row in changes or [] if row[2] >= now - timedelta(hours=24)]
    changes_block = (
        "".join(
            f'<li>{e(when.strftime("%d %b %H:%M"))} UTC: <strong>{e(what)}</strong> '
            f'in {e(shop)} by {e(actor)}</li>'
            for shop, actor, when, what in recent
        )
        or ("<li class='muted'>Recent memory changes could not be read in time.</li>"
            if changes is None else
            "<li class='muted'>No contact-memory changes logged in the last 24 hours.</li>")
    )
    trial_note = ""
    if any(t.enabled and t.trial and now < t.trial.ends_at for t in tenants):
        trial_note = banner(
            "Trial total caps are not enforced across phone and browser. "
            "When usage is unavailable, only the phone per-call cap and expiry still apply.",
            kind="err", next_step="Do not start a capped pilot yet. See Queue or the Shop page.",
        )
    if any(item.shop == "All shops" and item.kind == "trial_usage_unavailable" for item in items):
        trial_note += '<p class="muted">Too many active trials to check on this page.</p>'
    prompt_mode_line = _prompt_mode_line(prompt_mode)
    held_greeting_line = _held_greeting_line(held_greetings or [])
    body = f"""
<h1>Today</h1>
<p class="muted">{e(now.strftime("%A %d %B, %H:%M"))} UTC. Read-only, as of page load.</p>
<div class="card"><strong>{e(verdict)}</strong></div>
{trial_note}
<h2>Waiting for you</h2>
<p class="muted">Call flags use the recent report list. Shop freshness uses the retained set
only if there are at most 12 shops and at most 50 reports for that shop. Otherwise it uses the
recent list.</p>
{f'<p class="muted">Recent report source: {e(recent_source)}.</p>' if recent_source else ""}
{queue_block}
<h2>Since midnight UTC, by shop</h2>
{shop_block}
<h2>Money now</h2>
{money_block}
<h2>Lights</h2>
{_lights(db_state, webhook_missing, last_call, now)}
<p class="muted">{_deploy_marker_line(deploy_marker, build_commit)}
{prompt_mode_line}
{held_greeting_line}
Detail behind the lights: <a href="/admin/health">Health</a>.
The full call log: <a href="/admin/calls">Calls</a>.</p>
<h2>Memory changes in the last 24 hours</h2>
<p class="muted">Contact and shop memory edits only. Shop setup, carrier actions and
sign-ins are not logged here.</p>
<ul class="list">{changes_block}</ul>
"""
    return admin_shell("Today", body, active="today")


def render_queue(
    items: list[QueueItem], *, now: datetime, inbox_error: str = "", inbox_off: bool = False,
    source: str = "", scope_line: str = "", embed: bool = False,
) -> str:
    """Everything waiting for a person, oldest first, grouped by kind.

    `scope_line` names the shop the page is scoped to, so a per-shop queue can
    never be mistaken for the whole estate.
    """
    source_note = f'<p class="muted">Report source: {e(source)}.</p>' if source else ""
    if not items and not inbox_error and not inbox_off:
        empty = (
            "<h1>Queue</h1>"
            + scope_line
            + "<p class='muted'>Nothing is waiting. Rows appear here on their own"
            " from recent saved reports, unassigned texts and unfinished requests."
            " This is not a carrier traffic check.</p>" + source_note
        )
        if embed:
            return empty.replace("<h1>Queue</h1>", "<h2>Queue</h2>", 1)
        return admin_shell("Queue", empty, active="queue")
    blocks: list[str] = []
    if not items:
        blocks.append("<p class='muted'>Nothing else is waiting.</p>")
    for kind, (label, count) in queue_counts(items).items():
        rows = "".join(
            f'<tr><td data-label="Shop"><code>{e(item.shop)}</code></td>'
            f'<td data-label="Waiting">{e(item.age(now))}</td>'
            f'<td data-label="What happened">{e(item.line)}<br>'
            f'<a href="{item.href}">Open</a></td></tr>'
            for item in items
            if item.kind == kind
        )
        blocks.append(
            f'<h2 id="{e(kind)}">{e(label)} ({count})</h2>'
            "<table><thead><tr><th>Shop</th><th>Waiting</th><th>What happened</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
        )
    if inbox_error:
        blocks.insert(0, banner(inbox_error, kind="err", next_step="Rows below are still real."))
    elif inbox_off:
        blocks.insert(
            0,
            "<p class='muted'>Texts to the shared number are switched off on this "
            "deployment, so texts with no shop are not listed here.</p>",
        )
    body = (
        "<h1>Queue</h1>" + scope_line + "<p class='muted'>Call flags use saved reports, "
        "not carrier traffic."
        " Shop freshness uses the retained set only if there are at most 12 shops and at most "
        "50 reports for that shop. Otherwise it uses the recent list. Rows are derived from "
        "available records and"
        " fold away after"
        f" {QUEUE_DECAY_DAYS} days.</p>" + source_note + "".join(blocks)
    )
    if embed:
        return body.replace("<h1>Queue</h1>", "<h2>Queue</h2>", 1)
    return admin_shell("Queue", body, active="queue")


def render_health(
    *,
    tenants: list[Any],
    calls: list[Any],
    call_source: str,
    db_state: str,
    webhook_missing: list[str],
    deploy_marker: str,
    now: datetime,
    held_recipients: list[str] | None = None,
    inbox_off: bool = False,
    phone_like_recipients: list[str] | None = None,
) -> str:
    """The detail behind the three lights: what is up, when it last worked, what deployed."""
    last_call = max((_call_when(c) for c in calls if _call_when(c)), default=None)
    rows = [
        ("App", "up (this page rendered)", True),
        (
            "Database",
            {
                "up": "up",
                "down": "down, call state is not persisting",
                "not_configured": "not configured, call state is in memory only",
            }[db_state],
            db_state == "up",
        ),
        (
            "Phone webhook",
            "signing secret configured for every enabled shop"
            if not webhook_missing
            else "no signing secret for: " + ", ".join(webhook_missing),
            not webhook_missing,
        ),
        (
            "Newest call record",
            last_call.strftime("%d %b %H:%M UTC") if last_call else "never",
            last_call is not None,
        ),
        # Unset is not a fault: nothing in the repo sets it, so a red here would
        # be permanent and would teach the operator to distrust the page.
        (
            "Deploy marker",
            f"DEPLOY_BUMP={deploy_marker}" if deploy_marker != "?" else "not set on this build",
            True,
        ),
        ("Call data source", call_source, True),
        ("Shops in service", str(len([t for t in tenants if t.enabled])), True),
    ]
    phone_like = phone_like_recipients or []
    if phone_like:
        rows.append(
            (
                "Owner addresses that look like a phone",
                "digits-only local part, so an unlisted carrier gateway could hide "
                "here: " + ", ".join(phone_like),
                True,
            )
        )
    held = held_recipients or []
    if held:
        rows.append(
            (
                "Owner alerts held",
                "would arrive as a text: " + ", ".join(held),
                False,
            )
        )
    body = (
        "<h1>Health</h1><p class='muted'>Read-only, as of page load.</p>"
        "<table><thead><tr><th>Check</th><th>State</th></tr></thead><tbody>"
        + "".join(
            f'<tr><td data-label="Check">{e(name)}</td><td data-label="State">'
            f"<span class='pill {'on' if ok else 'off'}'>{e(state)}</span></td></tr>"
            for name, state, ok in rows
        )
        + "</tbody></table>"
        '<p class="muted">The full call log is at <a href="/admin/calls">Calls</a>.'
        " Usage per shop is at <a href=\"/admin/money\">Money</a>.</p>"
    )
    return admin_shell("Health", body, active="health")


def render_consoles(tenants: list[Any], *, admin_url: str, webhook_url: str) -> str:
    """Every external console, with the ids for each shop ready to copy."""
    if not tenants:
        return admin_shell(
            "Consoles", "<h1>Consoles</h1><p class='muted'>No shops yet.</p>", active="consoles"
        )
    blocks = []
    for tenant in tenants:
        numbers = ", ".join(tenant.phone_numbers) or "none"
        profile = tenant.owner_sms.messaging_profile_id or "none"
        project = tenant.openai_project_id or "none (calls cannot be told apart)"
        blocks.append(
            f"<h2>{e(tenant.id)}</h2><table><tbody>"
            f'<tr><td data-label="Telnyx number"><code>{e(numbers)}</code></td></tr>'
            f'<tr><td data-label="Telnyx messaging profile">'
            f"<code>{e(profile)}</code></td></tr>"
            f'<tr><td data-label="OpenAI project id"><code>{e(project)}</code></td></tr>'
            f'<tr><td data-label="Webhook URL">'
            f"<code>{e(webhook_url)}/{e(tenant.id)}</code></td></tr>"
            f'<tr><td data-label="Admin page">'
            f"<code>{e(admin_url)}/admin/shops/{e(tenant.id)}</code></td></tr>"
            "</tbody></table>"
        )
    body = (
        "<h1>Consoles</h1>"
        "<p class='muted'>Buying a number, attaching the SIP connection, setting the webhook"
        " and submitting toll-free verification happen in Telnyx, not here. This page holds the"
        " ids you need for each shop so those steps do not start with hunting.</p>"
        + "".join(blocks)
    )
    return admin_shell("Consoles", body, active="consoles")


def render_calls(
    calls: list[Any], *, source: str, now: datetime, focus: str = "", scope_line: str = "",
    embed: bool = False,
) -> str:
    """The call log: the record read most, so it keeps its own page.

    `scope_line` names the shop when the page is scoped to one.
    """
    rows = []
    for call in sorted(calls, key=lambda c: _call_when(c) or now, reverse=True)[:200]:
        when = _call_when(call)
        intake = getattr(call, "intake", None)
        name = getattr(intake, "caller_name", "") or "no name"
        address = getattr(intake, "service_address", "") or "no address"
        highlighted = ' class="card"' if focus and call.call_id == focus else ""
        stamp = e(when.strftime("%d %b %H:%M") if when else "?")
        length = report_length(call)
        alert = recorded_alert_status(intake)
        is_emergency = (
            getattr(intake, "urgency", "") == "emergency"
            or bool(getattr(intake, "safety_hazard", ""))
        )
        alert_cell = (
            alert_short_text(alert)
            if alert not in {"not_requested", "not_recorded"} or is_emergency
            else ""
        )
        rows.append(
            f'<tr{highlighted}><td data-label="When">{stamp}</td>'
            f'<td data-label="Shop">{e(call.tenant_id or "no shop")}</td>'
            f'<td data-label="Caller">{e(name)}</td>'
            f'<td data-label="Address">{e(address)}</td>'
            f'<td data-label="Length">{e(length)}</td>'
            f'<td data-label="Owner alert">{e(alert_cell)}</td>'
            f'<td data-label="Ended">{e(getattr(call, "end_reason", "") or "")}</td></tr>'
        )
    body = (
        "<h1>Calls</h1>" + scope_line + "<p class='muted'>Newest saved reports first. "
        f"Report source: {e(source)}.</p>"
        + (
            "<table><thead><tr><th>When</th><th>Shop</th><th>Caller</th><th>Address</th>"
            "<th>Length</th><th>Owner alert</th><th>Ended</th></tr></thead><tbody>"
            + "".join(rows)
            + "</tbody></table>"
            if rows
            else "<p class='muted'>No calls recorded in the current data source.</p>"
        )
    )
    if embed:
        return body.replace("<h1>Calls</h1>", "<h2>Calls</h2>", 1)
    return admin_shell("Calls", body, active="calls")
