"""Money: what one shop has cost, from our own call records.

The carrier and the model provider own the invoices; this page never invents a
bill. It counts the minutes and the messages we recorded and multiplies them by
the published rates, and it says plainly that the result is an estimate. The one
figure that is exact is the price quoted when a number was bought, because that
is the amount the operator typed to approve the charge.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.admin.ui import admin_shell, banner
from app.api.routes.admin import _load_calls
from app.api.routes.admin_context import SECURITY_HEADERS, _client, _e, _rate_ok, _session
from app.reporting.report import CallReport

logger = logging.getLogger(__name__)
router = APIRouter()

READ_LIMIT = 60
# Published rates at the time of writing. Estimates only; the invoices are the truth.
VOICE_PER_MIN_USD = 0.067
RECORDING_PER_MIN_USD = 0.002
SMS_PER_PART_USD = 0.004


def _money(value: float) -> str:
    return f"${value:,.2f}" if value >= 0.01 else f"${value:,.4f}"


def _shop_calls(calls: list[CallReport], tenant_id: str) -> list[CallReport]:
    return [call for call in calls if call.tenant_id == tenant_id]


def estimate(calls: list[CallReport], *, recording_on: bool) -> dict[str, Any]:
    """Count what we recorded and price it at the published rates."""
    minutes = sum((call.billed_seconds or 0.0) for call in calls) / 60
    alerts = sum(
        1 for call in calls if call.delivery_status.get("sms") in {"accepted", "dry_run"}
    )
    emails = sum(
        1 for call in calls if call.delivery_status.get("email") in {"accepted", "dry_run"}
    )
    recording_minutes = minutes if recording_on else 0.0
    return {
        "calls": len(calls),
        "minutes": minutes,
        "voice": minutes * VOICE_PER_MIN_USD,
        "recording_minutes": recording_minutes,
        "recording": recording_minutes * RECORDING_PER_MIN_USD,
        "alerts": alerts,
        "emails": emails,
        "texts": (alerts * SMS_PER_PART_USD),
    }


def _table(rows: list[tuple[str, str, str]]) -> str:
    """One row per item. Stacked on a phone, the label becomes the row's own heading."""
    body = "".join(
        f'<tr><td data-label="{_e(label)}"><strong>{_e(amount)}</strong>'
        f'<br><span class="muted">{_e(basis)}</span></td>'
        f'<td class="item">{_e(label)}</td></tr>'
        for label, amount, basis in rows
    )
    return (
        "<table><thead><tr><th>Amount</th><th>Item</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


@router.get("/admin/money", include_in_schema=False)
async def money_page(request: Request, tenant_id: str = "") -> HTMLResponse:
    _session(request)
    if not _rate_ok(f"read:{_client(request)}", READ_LIMIT):
        raise HTTPException(status_code=429)
    tenants = await request.app.state.tenants.list_tenants()
    if not tenants:
        raise HTTPException(status_code=404, detail="No shops configured")
    chosen = next((item for item in tenants if item.id == tenant_id), tenants[0])
    settings = request.app.state.settings
    problem = ""
    try:
        async with asyncio.timeout(6):
            calls, source = await _load_calls(settings)
    except Exception as exc:
        logger.warning("Money page could not read calls (%s)", type(exc).__name__)
        calls, source, problem = [], "unavailable", (
            "The call records did not answer just now, so these figures are incomplete."
        )
    scoped = _shop_calls(calls, chosen.id)
    recording_on = bool(getattr(settings, "recording_enabled", False))
    totals = estimate(scoped, recording_on=recording_on)
    purchase = ""
    setup_store = getattr(request.app.state, "setup_store", None)
    if setup_store is not None:
        try:
            setup = await setup_store.load(chosen.id)
            step = setup.step("number_bought")
            purchase = step.detail or ""
        except Exception:
            purchase = ""
    rows = [
        ("Calls", f"{totals['calls']}", "every ended call we recorded"),
        ("Billed minutes", f"{totals['minutes']:.1f}", "from the carrier's own duration"),
        ("Voice, estimated", _money(totals["voice"]),
         f"{_money(VOICE_PER_MIN_USD)} a minute"),
        ("Recording, estimated", _money(totals["recording"]),
         f"{_money(RECORDING_PER_MIN_USD)} a minute"
         + ("" if recording_on else ", recording is switched off")),
        ("Owner alert texts", f"{totals['alerts']}", "accepted or dry run, from the call record"),
        ("Texts, estimated", _money(totals["texts"]), f"{_money(SMS_PER_PART_USD)} a message"),
        ("Owner alert emails", f"{totals['emails']}", "no per-message charge from us"),
    ]
    if purchase and "(" in purchase and purchase.endswith(")"):
        number, _, price = purchase.partition(" (")
        rows.append(
            ("Number bought", price.rstrip(")"),
             f"{number}, the amount typed to approve the charge")
        )
    elif purchase:
        rows.append(
            ("Purchase record", purchase,
             "what the shop was bought for; the live number is on the shop page")
        )
    total = totals["voice"] + totals["recording"] + totals["texts"]
    options = "".join(
        f'<option value="{_e(item.id)}"{" selected" if item.id == chosen.id else ""}>'
        f"{_e(item.business.name)}</option>"
        for item in tenants
    )
    switcher = (
        '<form method="get" action="/admin/money" class="row">'
        f'<label for="tenant_id">Shop</label>'
        f'<select id="tenant_id" name="tenant_id">{options}</select>'
        '<button type="submit">Show</button></form>'
        if len(tenants) > 1
        else ""
    )
    problem_banner = banner(
        problem, kind="err", next_step="Try again in a minute; nothing was charged."
    )
    body = f"""<h1>Money</h1>
<p class="muted">What {_e(chosen.business.name)} has used, counted from our own call records.
The carrier and the model provider hold the invoices; the amounts here are estimates at the
published rates, not a bill.</p>
{switcher}
{problem_banner if problem else ""}
{_table(rows)}
<p class="muted">Estimated total this period: <strong>{_money(total)}</strong>, from
{_e(source)} call records. The exact charges are on the Telnyx and OpenAI dashboards.</p>
<p class="muted">Checked {_e(datetime.now(UTC).strftime("%d %b, %Y %I:%M %p UTC"))}.</p>"""
    return HTMLResponse(
        admin_shell("Money", body, active="money", subtitle=chosen.id),
        headers=dict(SECURITY_HEADERS),
    )
