"""Month-to-date activity from saved shop reports, not provider billing."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.admin.screens import report_duration
from app.admin.ui import admin_shell, banner
from app.api.routes.admin import _load_period_calls
from app.api.routes.admin_context import SECURITY_HEADERS, _client, _e, _rate_ok, _session
from app.reporting.report import CallReport

router = APIRouter()

READ_LIMIT = 60
# Published rates at the time of writing. Estimates only; the invoices are the truth.
VOICE_PER_MIN_USD = 0.067


def _money(value: float) -> str:
    return f"${value:,.2f}" if value >= 0.01 else f"${value:,.4f}"


def estimate_voice(calls: list[CallReport]) -> float | None:
    phone = [c for c in calls if c.channel == "phone"]
    durations = [report_duration(c) for c in phone]
    if any(d is None for d in durations):
        return None
    return sum(d for d in durations if d is not None) / 60


def _acceptance(calls: list[CallReport], channel: str, *, local: bool) -> tuple[str, str]:
    mode = "Explicit legacy report statuses only. Dry runs excluded; receipt not verified."
    if not local or not any(channel in c.delivery_status for c in calls):
        return "Unavailable", "Saved outcomes do not identify this channel reliably."
    return str(sum(c.delivery_status.get(channel) == "accepted" for c in calls)), mode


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
    body, shop = await money_body(request, tenant_id)
    return HTMLResponse(
        admin_shell("Money", body, active="money", subtitle=shop),
        headers=dict(SECURITY_HEADERS),
    )


async def money_body(request: Request, tenant_id: str = "") -> tuple[str, str]:
    """The money section for one shop, without the page around it."""
    _session(request)
    if not _rate_ok(f"read:{_client(request)}", READ_LIMIT):
        raise HTTPException(status_code=429)
    tenants = await request.app.state.tenants.list_tenants()
    if not tenants:
        raise HTTPException(status_code=404, detail="No shops configured")
    chosen = next((item for item in tenants if item.id == tenant_id), tenants[0])
    settings = request.app.state.settings
    now = datetime.now(UTC)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    scoped, source = await _load_period_calls(settings, start, now, tenant_id=chosen.id)
    recording_on = bool(getattr(settings, "recording_enabled", False))
    purchase = ""
    setup_store = getattr(request.app.state, "setup_store", None)
    if setup_store is not None:
        try:
            setup = await setup_store.load(chosen.id)
            step = setup.step("number_bought")
            purchase = step.detail or ""
        except Exception:
            purchase = ""
    rows = []
    if scoped is not None:
        minutes = estimate_voice(scoped)
        local = settings.call_state_database_url is None
        rows.extend([
            ("Saved call reports", str(len(scoped)), "Month to date, UTC, in this report source"),
            ("Reported phone minutes", f"{minutes:.1f}" if minutes is not None else "Unavailable",
             "From saved call reports, not verified carrier usage"),
            ("Voice estimate", _money(minutes * VOICE_PER_MIN_USD)
             if minutes is not None else "Unavailable",
             f"${VOICE_PER_MIN_USD:.3f} per reported phone minute"),
            ("Reports with SMS accepted", *_acceptance(scoped, "sms", local=local)),
            ("Reports with email accepted", *_acceptance(scoped, "email", local=local)),
        ])
    rows.extend([
        ("Recording spend", "Unavailable",
         "Recording is switched off now; past recording spend is not known here."
         if not recording_on else "The reports do not establish which calls were recorded."),
        ("Text spend", "Unavailable", "No reliable billed segment count in the saved reports."),
    ])
    if purchase and "(" in purchase and purchase.endswith(")"):
        number, _, price = purchase.partition(" (")
        rows.append(
            ("Approved number quote", price.rstrip(")"),
             f"{number}, terms typed to approve the order, not an invoice")
        )
    elif purchase:
        rows.append(
            ("Purchase record", purchase,
             "what the shop was bought for; the live number is on the shop page")
        )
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
    problem_banner = banner(f"Month-to-date report totals unavailable: {source}.", kind="err")
    # A shop with nothing to bill says so in words. A table of zeroes reads as a
    # broken page; a sentence reads as an answer.
    nothing_note = (
        '<p class="muted">No saved call reports for this shop this month, so there is '
        "nothing to bill yet.</p>"
        if scoped is not None and not scoped
        else ""
    )
    body = f"""<h1>Money</h1>
<p class="muted">{_e(chosen.business.name)}. Month to date, UTC, based on saved reports.
Calls missing from that source are not included. No combined spend total is available.
The exact charges are on the Telnyx and OpenAI dashboards.</p>
{switcher}
{problem_banner if scoped is None else f'<p class="muted">Source: {_e(source)}.</p>'}
{nothing_note}
{_table(rows)}
<p class="muted">Checked {_e(now.strftime("%d %b, %Y %I:%M %p UTC"))}.</p>"""
    return body, chosen.id
