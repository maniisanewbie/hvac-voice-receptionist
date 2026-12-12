"""The shop page: buy a number, wire it, verify it, and show what is left.

Every action here is a Telnyx call wrapped so the operator sees the provider's
own words. Buying spends money, so it is the only action that needs a
confirmation naming both quoted prices and currency. It checks the live quote again
before sending an order.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from app.admin.screens import report_length
from app.admin.setup import PostgresSetupStore, ShopSetup, checklist
from app.admin.ui import admin_shell, banner, provider_banner
from app.api.routes.admin_context import (
    SECURITY_HEADERS,
    _client,
    _csrf_ok,
    _e,
    _form,
    _rate_ok,
    _session,
    refuse_other_origins,
)
from app.core.phone import normalize_e164
from app.telephony import provisioning
from app.tenants.models import Tenant

logger = logging.getLogger(__name__)
router = APIRouter()

WRITE_LIMIT = 20
QUOTE_TTL_SECONDS = 600
# (tenant, number) -> (quoted amount, when). A quote older than the TTL cannot
# authorise a purchase; the page must search again so the price is current.
_QUOTES: dict[tuple[str, str], tuple[str, float]] = {}


def _quote_terms(choice: dict[str, str]) -> str:
    if "not quoted" in (choice["upfront"], choice["monthly"]):
        return ""
    return f"{choice['upfront']} upfront + {choice['monthly']} per month"


def _page(body: str, *, title: str = "Shop setup") -> str:
    return admin_shell(title, body, active="shops")


def _setup_store(request: Request) -> Any:
    store = getattr(request.app.state, "setup_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Shop setup store is not configured")
    return store



def _order_store(request: Request) -> PostgresSetupStore | None:
    store = getattr(request.app.state, "setup_store", None)
    return store if isinstance(store, PostgresSetupStore) else None


def _purchase_store(request: Request) -> PostgresSetupStore | None:
    key = getattr(request.app.state.settings, "telnyx_api_key", None)
    return _order_store(request) if key is not None else None


def _api_key(request: Request) -> str:
    key = getattr(request.app.state.settings, "telnyx_api_key", None)
    if key is None:
        raise HTTPException(status_code=503, detail="TELNYX_API_KEY is not configured")
    return key.get_secret_value()


async def _tenant(request: Request, tenant_id: str):
    tenant = await request.app.state.tenants.get(tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="No such shop")
    return tenant


def _banner(result: provisioning.Result | None, success: str = "") -> str:
    if result is None:
        return ""
    if result.ok:
        return banner(success or "Done.", next_step="The checklist above shows what is left.")
    return provider_banner(result.message)


def _when(stamp: str) -> str:
    """A setup step's time in words the operator reads, not an ISO stamp."""
    try:
        moment = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return stamp
    return moment.astimezone(UTC).strftime("%d %b, %I:%M %p UTC").replace(" 0", " ")


def _steps_html(rows: list[dict[str, Any]]) -> str:
    items = []
    for row in rows:
        mark = "done" if row["done"] else ("manual" if row["manual"] else "todo")
        label = "done" if row["done"] else ("the shop does this" if row["manual"] else "not done")
        detail = f'<br><span class="muted">{_e(row["detail"])}</span>' if row["detail"] else ""
        who = (
            f'<br><span class="muted">{_e(row["actor"])} {_e(_when(row["at"]))}</span>'
            if row["actor"]
            else ""
        )
        items.append(
            f'<li data-state="{mark}"><strong>{_e(row["label"])}</strong> &middot; '
            f"{label}{detail}{who}</li>"
        )
    return f"<ul>{''.join(items)}</ul>"


def _join_notes(*notes: str) -> str:
    """Several failed saves read as separate sentences, not one run-on."""
    return " ".join(note.strip() for note in notes if note and note.strip())


def _note_line(note: str) -> str:
    """A bookkeeping problem is a muted note, never a red "nothing happened"."""
    if not note:
        return ""
    return f'<p class="muted" data-note="bookkeeping">{_e(note)}</p>'


def _readable(value: str) -> str:
    """An operator reads "pending staff review", not "pending_staff_review"."""
    return value.replace("_", " ")


async def _record_step(
    request: Request,
    tenant_id: str,
    step: str,
    status: str,
    *,
    detail: str = "",
    actor: str = "admin",
) -> str:
    """Save a checklist step. Never raise: the carrier call already happened.

    A bookkeeping write that fails must not turn a bought number, an attached
    connection or a filed verification into an error page. It returns what to
    tell the operator instead.
    """
    try:
        await _setup_store(request).record(
            tenant_id, step, status, detail=detail, actor=actor
        )
        return ""
    except Exception as exc:
        logger.warning(
            "Checklist step %s not saved for %s (%s)", step, tenant_id, type(exc).__name__
        )
        return (
            f"The carrier call went through, but the checklist entry ({step}) could not "
            "be saved. The shop page may show that step as not done."
        )


# The last good answer from the carrier, per shop, so a hanging or failing
# Telnyx does not cost the operator a ten second page and does not lose the one
# record that survives a restart.
_OWNED_CACHE: dict[str, tuple[float, list[dict[str, Any]], str]] = {}
OWNED_TIMEOUT_SECONDS = 3.0


async def _owned_numbers_html(request: Request, tenant: Tenant) -> str:
    """The numbers the carrier says this account owns, read live and cached."""
    configured = tenant.owner_sms.number or ""
    cached = _OWNED_CACHE.get(tenant.id)
    rows: list[dict[str, Any]] = []
    stale = ""
    problem = ""
    try:
        async with asyncio.timeout(OWNED_TIMEOUT_SECONDS):
            listed = await provisioning.list_owned_numbers(_api_key(request))
            verdict = None
            if configured:
                verdict = await provisioning.list_owned_numbers(
                    _api_key(request), number=configured
                )
        payload = listed.data if isinstance(listed.data, dict) else {}
        raw = payload.get("phone_numbers")
        if not listed.ok:
            problem = f"Telnyx would not list this account's numbers: {listed.message}"
        elif not isinstance(raw, list):
            # A 200 whose body we cannot read is not "you own nothing".
            problem = (
                "Telnyx answered, but the list of numbers could not be read. Nothing "
                "here is being claimed about what the account owns."
            )
        else:
            rows = [item for item in raw if isinstance(item, dict) and item.get("phone_number")]
            owned_verdict = None
            if verdict is not None:
                vpayload = verdict.data if isinstance(verdict.data, dict) else {}
                vraw = vpayload.get("phone_numbers")
                if verdict.ok and isinstance(vraw, list):
                    owned_verdict = any(
                        isinstance(item, dict)
                        and str(item.get("phone_number")) == configured
                        for item in vraw
                    )
            _OWNED_CACHE[tenant.id] = (
                time.monotonic(),
                rows,
                "" if owned_verdict is None else owned_verdict,
            )
    except HTTPException:
        return (
            '<p class="muted">No carrier key on this deployment, so the numbers Telnyx '
            "holds cannot be listed here.</p>"
        )
    except Exception as exc:
        logger.warning("Owned numbers unavailable for %s (%s)", tenant.id, type(exc).__name__)
        problem = "The carrier did not answer just now."

    if problem:
        if cached is None:
            return (
                f'<p class="muted">{_e(problem)} Nothing is being claimed about what the '
                "account owns.</p>"
            )
        rows, _verdict = cached[1], cached[2]
        stale = (
            f" Showing the last list that was read, {_e(_ago(time.monotonic() - cached[0]))}."
        )
        problem = problem + stale

    if not rows:
        return (
            (banner(problem, kind="err") if problem else "")
            + '<p class="muted">Telnyx returned no numbers for this account.</p>'
        )

    cells = "".join(_owned_row(item, configured) for item in rows)
    cached_verdict = (_OWNED_CACHE.get(tenant.id) or (0.0, [], ""))[2]
    if configured and cached_verdict is True:
        say = f"Telnyx confirms the account owns {_e(configured)}, the number this shop uses."
    elif configured and cached_verdict is False:
        say = (
            f"Telnyx does not list {_e(configured)} as owned on this account, so this "
            "shop's number may not be live."
        )
    elif configured:
        say = f"This shop is configured for {_e(configured)}; ownership could not be checked."
    else:
        say = "This shop has no number yet."
    others = [
        str(item["phone_number"])
        for item in rows
        if configured and str(item["phone_number"]) != configured
    ]
    extra = (
        " The account also owns " + ", ".join(_e(n) for n in others)
        + ": if one of those was just bought, put it on the shop and re-wire."
        if others
        else ""
    )
    return (
        (banner(problem, kind="err") if problem else "")
        + "<table><thead><tr><th>Number</th><th>Carrier status</th></tr></thead>"
        f"<tbody>{cells}</tbody></table><p>{say}{extra}</p>"
        + (
            '<p class="muted">The carrier returns up to 50 numbers per page; this is the '
            "first page.</p>"
            if len(rows) >= 50
            else ""
        )
    )


def _owned_row(item: dict[str, Any], configured: str) -> str:
    number = str(item["phone_number"])
    mine = " <span class=pill>this shop</span>" if number == configured else ""
    status = str(item.get("status") or "unknown")
    return (
        f'<tr><td data-label="Number"><code>{_e(number)}</code>{mine}</td>'
        f'<td data-label="Carrier status">{_e(status)}</td></tr>'
    )


def _ago(seconds: float) -> str:
    if seconds < 90:
        return "just now"
    minutes = int(seconds // 60)
    return f"{minutes} min ago"


async def _readonly_sections(request: Request, tenant: Tenant) -> str:
    """The read-only record: who has texted, what they asked for, what changed.

    These used to be three separate admin areas. They are properties of one
    shop, so they live on the shop and there is one place to look.
    """
    store = getattr(request.app.state, "unified_sms_store", None)
    contacts: list[Any] = []
    requests: list[Any] = []
    problem = ""
    if store is None:
        problem = "Contact memory is not configured, so the client list is empty."
    else:
        try:
            async with asyncio.timeout(3):
                contacts = await store.contacts(tenant.id, limit=20)
                requests = await store.requests(tenant.id, limit=20)
        except Exception as exc:
            logger.warning("Shop record unavailable for %s (%s)", tenant.id, type(exc).__name__)
            problem = f"The shop record did not answer just now ({type(exc).__name__})."

    people = "".join(
        f"<tr><td data-label=\"Number\"><code>{_e(contact.phone)}</code></td>"
        f"<td data-label=\"Name\">"
        f"{_e(contact.facts.get('name') or 'not given')}</td>"
        f"<td data-label=\"Address\">"
        f"{_e(contact.facts.get('service_address') or 'not given')}</td></tr>"
        for contact in contacts
    ) or '<tr><td class="muted">Nobody has texted this shop yet.</td></tr>'

    jobs = "".join(
        f"<tr><td data-label=\"Ref\"><code>{_e(item.ref)}</code></td>"
        f"<td data-label=\"Details\">{_e(item.description)}</td>"
        f"<td data-label=\"Status\">{_e(_readable(item.status))}</td>"
        f"<td data-label=\"Urgency\">{_e(item.urgency)}</td></tr>"
        for item in requests
    ) or '<tr><td class="muted">No requests recorded.</td></tr>'

    calls = ""
    source = "unavailable"
    try:
        from app.api.routes.admin import _load_calls

        reports, source = await _load_calls(request.app.state.settings)
        mine = [report for report in reports if report.tenant_id == tenant.id][-20:]
        calls = "".join(
            f"<tr><td data-label=\"When\">{_e(report.ended_at.strftime('%d %b %H:%M'))}</td>"
            f"<td data-label=\"Caller\">{_e(report.intake.caller_name or 'no name')}</td>"
            f"<td data-label=\"Issue\">{_e(report.intake.issue_summary or '')}</td>"
            f"<td data-label=\"Length\">{_e(report_length(report))}</td></tr>"
            for report in mine
        ) or '<tr><td class="muted">No saved calls in this view.</td></tr>'
    except Exception as exc:
        logger.warning("Shop calls unavailable for %s (%s)", tenant.id, type(exc).__name__)
        calls = '<tr><td class="muted">The call log did not answer just now.</td></tr>'

    owned_html = await _owned_numbers_html(request, tenant)

    warning = (
        banner(problem, kind="err", next_step="Nothing below was changed.") if problem else ""
    )
    return f"""{warning}
<div class="card"><h2>Numbers Telnyx says this account owns</h2>{owned_html}
<p class="muted">Read straight from the carrier, so a restart cannot lose it. If a
purchase is missing from the checklist above, this is the record to trust.</p></div>
<div class="card"><h2>Who has texted this shop</h2>
<table><thead><tr><th>Number</th><th>Name</th><th>Address</th></tr></thead>
<tbody>{people}</tbody></table>
<p class="muted">Read-only here. A client's details change by the client telling the
assistant, never by editing them on this page.</p></div>
<div class="card"><h2>Requests</h2>
<table><thead><tr><th>Ref</th><th>Details</th><th>Status</th><th>Urgency</th></tr></thead>
<tbody>{jobs}</tbody></table></div>
<div class="card"><h2>Recent calls</h2>
<p class="muted">Report source: {_e(source)}.</p>
<table><thead><tr><th>When</th><th>Caller</th><th>Issue</th><th>Length</th></tr></thead>
<tbody>{calls}</tbody></table>
<p class="muted">Every call: <a href="/admin/calls">the call log</a>. Contact-memory edits
for this shop:
<a href="/admin/changelog?tenant_id={_e(tenant.id)}">its memory change log</a>.</p></div>
"""


async def _trial_card(request: Request, tenant: Tenant) -> str:
    from app.api.routes.admin import _trial_read

    trial = tenant.trial
    if trial is None:
        return ""
    now = datetime.now(UTC)
    if now >= trial.ends_at:
        status = "The configured trial has ended."
    else:
        _, (seconds, reason) = await _trial_read(request.app.state.settings, tenant, now)
        status = (
            f"Saved phone and browser usage: {seconds / 60:.1f} minutes."
            if seconds is not None else f"Usage unavailable. {reason}"
        )
    return (
        '<div class="card"><h2>Trial</h2>'
        f'<p>Configured total: {trial.max_minutes:g} minutes. '
        f'Ends {_e(trial.ends_at.astimezone(UTC).strftime("%d %b %Y, %H:%M UTC"))}.</p>'
        f'<p>{_e(status)}</p><p>Do not start a capped pilot: the total cap is not enforced '
        'across phone and browser.</p></div>'
    )


_ORDER_LABELS = {
    "unconfirmed": "outcome unknown",
    "pending": "pending with Telnyx",
    "confirmed": "confirmed by Telnyx",
    "failed": "Telnyx reports failure",
}


def _bought_number(detail: str) -> str:
    """The number out of a checklist detail like "+13175550142 (1.00 USD upfront ...)".

    The detail carries the quote in brackets, so comparing the whole string to the
    shop's number reported a mismatch after every successful purchase.
    """
    match = re.match(r"\s*(\+\d{7,15})", detail or "")
    return match.group(1) if match else ""


def _order_label(status: str) -> str:
    return _ORDER_LABELS.get(status, "outcome unknown")


def _reconciled_rows(
    rows: list[dict[str, Any]], orders: list[tuple[str, str, str, str]]
) -> tuple[list[dict[str, Any]], str]:
    """Read the checklist with the durable order rows, so a lost step write shows.

    The buy flow writes the order row, then the checklist step. A restart in
    between leaves a confirmed purchase the checklist still calls not done, and
    an operator reading only the checklist could search and try to buy the same
    number again. The step is shown as done from the order row, and the page
    says where that state came from instead of pretending the step was written.
    """
    bought = next((row for row in rows if row["key"] == "number_bought"), None)
    if bought is None or bought["done"]:
        return rows, ""
    confirmed = [order for order in orders if order[2] == "confirmed"]
    if not confirmed:
        return rows, ""
    number, reference, _status, _provider = confirmed[0]
    reconciled = []
    for row in rows:
        if row["key"] != "number_bought":
            reconciled.append(row)
            continue
        reconciled.append(
            {
                **row,
                "done": True,
                "status": "done",
                "detail": f"{number} (from the carrier order record, reference {reference})",
                "actor": "Telnyx order record",
                "at": "",
            }
        )
    note = (
        f"The checklist step for the number purchase was never written, but Telnyx "
        f"confirms order {reference} for {number}. The step is shown as done from the order "
        "record; search again only if the order is wrong."
    )
    return reconciled, note


async def _shop_page(
    request: Request,
    tenant_id: str,
    *,
    result: provisioning.Result | None = None,
    success: str = "",
    choices: list[dict[str, str]] | None = None,
    message: str = "",
    note: str = "",
) -> HTMLResponse:
    _token, csrf = _session(request)
    tenant = await _tenant(request, tenant_id)
    store = _purchase_store(request)
    try:
        setup = await _setup_store(request).load(tenant.id)
        rows = checklist(setup)
    except Exception:
        rows = checklist(ShopSetup(tenant_id=tenant.id))
        message = message or "The setup checklist could not be loaded."
    orders_html = ""
    orders: list[tuple[str, str, str, str]] = []
    history_store = _order_store(request)
    if history_store is not None:
        try:
            orders = await history_store.recent_number_orders(tenant.id)
        except Exception:
            store = None
            orders_html = '<p class="muted">Saved order status could not be loaded.</p>'
        else:
            # The order row is durable and is written before the checklist step.
            # A restart between the carrier's confirmation and that second write
            # leaves a bought number the checklist does not know about, so the
            # checklist is read together with the order rows, never alone.
            rows, reconciled = _reconciled_rows(rows, orders)
            if reconciled:
                note = " ".join(filter(None, (note, reconciled)))
            labels = {
                "unconfirmed": "Outcome unknown", "pending": "Pending with Telnyx",
                "confirmed": "Confirmed by Telnyx", "failed": "Telnyx reports failure",
            }
            if orders:
                items = "".join(
                    f'<li>{_e(number)}: {_e(labels.get(status, "Outcome unknown"))}. '
                    f'Reference <code>{_e(ref)}</code>'
                    + (f' (Telnyx order <code>{_e(provider)}</code>)' if provider else "")
                    + "</li>"
                    for number, ref, status, provider in orders
                )
                orders_html = (
                    f'<h3>Recent order attempts</h3><ul>{items}</ul>'
                    '<p class="muted">Check Telnyx Number Orders by reference before trying '
                    'again. This page does not automatically clear or resubmit an order.</p>'
                )
    numbers = ""
    if choices is not None:
        if not choices:
            numbers = '<p class="muted">No numbers came back for that search.</p>'
        cards = ""
        attempted = {number: (ref, status) for number, ref, status, _p in orders}
        for choice in choices:
            terms = _quote_terms(choice)
            held = attempted.get(choice["number"])
            if held is not None:
                cards += (
                    f'<li class="card"><strong>{_e(choice["number"])}</strong><br>'
                    f'<span class="muted">An order attempt for this number is already '
                    f'recorded ({_e(_order_label(held[1]))}, reference '
                    f'<code>{_e(held[0])}</code>). No second order can be sent for it. '
                    "Check Telnyx Number Orders by reference before doing anything "
                    "else.</span></li>"
                )
                continue
            if not terms:
                cards += (
                    f'<li class="card"><strong>{_e(choice["number"])}</strong><br>'
                    '<span class="muted">Purchase unavailable: the carrier did not '
                    'provide both prices and currency.</span></li>'
                )
                continue
            cards += (
                f'<li class="card"><strong>{_e(choice["number"])}</strong> '
                f'<br><span class="muted">{_e(terms)}</span>'
                f"<form method='post' action='/admin/shops/{_e(tenant.id)}/buy'>"
                f"<input type='hidden' name='csrf' value='{_e(csrf)}'>"
                f"<input type='hidden' name='number' value='{_e(choice['number'])}'>"
                f"<input type='hidden' name='quoted' value='{_e(terms)}'>"
                f"<label for='amt-{_e(choice['number'])}'>Type both prices as shown "
                "to approve this order</label>"
                f"<input id='amt-{_e(choice['number'])}' type='text' "
                "name='confirm_amount' maxlength='100' "
                "autocomplete='off'>"
                "<button class='primary' type='submit'>Buy this number</button></form></li>"
            )
        if cards:
            numbers += f'<ul class="list">{cards}</ul>'
    live_number = tenant.owner_sms.number or "no number yet"
    shared = normalize_e164(getattr(request.app.state.settings, "sms_shared_number", None) or "")
    text_number = shared or tenant.owner_sms.sms_number or "no number yet"
    shared_note = (
        " &mdash; the same number for every shop; a text is matched to a shop by "
        "who sent it, never by the number it was sent to"
        if shared
        else ""
    )
    bought = _bought_number(
        next(
            (row["detail"] for row in rows if row["key"] == "number_bought" and row["detail"]),
            "",
        )
    )
    number_note = ""
    if bought and tenant.owner_sms.number and bought != tenant.owner_sms.number:
        number_note = banner(
            f"The setup record says the number bought was {bought}, but this shop is "
            f"configured for {tenant.owner_sms.number}. Calls and texts use "
            f"{tenant.owner_sms.number}.",
            kind="err",
            next_step=(
                "If the purchase record is the right number, put it on the shop and "
                "re-wire. Until then the configured number is the one that rings."
            ),
        )
    # Each message already says what happened and what to do. Appending a fixed
    # "nothing was bought" line made refusals read as a stutter.
    message_banner = banner(message, kind="err") if message else ""
    buy = (
        f'<form method="get" action="/admin/shops/{_e(tenant.id)}">'
        '<p><label class="muted" for="area-code">Area code</label>'
        '<input id="area-code" type="text" name="area_code" maxlength="3" value="">'
        '<button type="submit">Search numbers</button></p></form>'
        '<p class="muted">Searching is free and does not reserve a number. '
        f'Orders require confirming the upfront and monthly prices.</p>{numbers}'
        if store is not None
        else '<p class="muted">Purchasing is unavailable. It requires a working order '
        'store and a carrier key.</p>'
    )
    trial_card = await _trial_card(request, tenant)
    # This page is the whole shop. Everything about it lives here, so nobody has
    # to leave the shop to see its calls, its queue or its money.
    from app.admin.screens import render_calls, render_queue
    from app.api.routes.admin import _gather
    from app.api.routes.admin_money import money_body
    from app.api.routes.admin_shops import (
        _edit_card,
        _from_deployment_file,
        _state_cell,
        _trial_cell,
        _values_of,
    )

    panel = await _gather(request, request.app.state.settings, queue_evidence=True)
    shop_calls = [call for call in panel.calls if getattr(call, "tenant_id", "") == tenant.id]
    shop_items = [item for item in panel.items if item.shop == tenant.id]
    calls_html = render_calls(
        shop_calls, source=panel.call_source, now=panel.now, embed=True
    )
    queue_html = render_queue(
        shop_items,
        now=panel.now,
        inbox_error=panel.inbox_error,
        inbox_off=panel.inbox_off,
        source=panel.call_source,
        embed=True,
    )
    money_html, _money_shop = await money_body(request, tenant.id)
    money_html = money_html.replace("<h1>Money</h1>", "<h2>Money</h2>", 1)
    state_line = (
        f'<p class="muted">{_state_cell(tenant, panel.now)} '
        f'&middot; {_e(live_number)} &middot; {_e(_trial_cell(tenant, panel.now))}</p>'
    )
    edit_html = _edit_card(
        tenant,
        _values_of(tenant),
        csrf,
        can_delete=not await _from_deployment_file(request, tenant.id),
    )
    body = f"""<h1>{_e(tenant.business.name)}</h1>
{state_line}
{edit_html}
{calls_html}
{queue_html}
{money_html}
<h2>Carrier setup</h2>
<p class="muted">Everything below is a real carrier call; purchases require confirming
both prices.</p>
{_banner(result, success)}
{message_banner}
{_note_line(note)}
{trial_card}
<div class="card"><h2>Setup checklist</h2>{_steps_html(rows)}
<p class="muted">Forwarding is the one step that stays with the shop: their phone
system has to point at the new number, and no API can do that for them.</p></div>
<div class="card"><h2>Buy a number</h2>{buy}{orders_html}</div>
<div class="card"><h2>Wire this shop</h2>
<form method="post" action="/admin/shops/{_e(tenant.id)}/wire">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<button type="submit">Attach the voice connection, set the profile and wire the
webhook</button></form>
<p><strong>Calls come in on {_e(live_number)}</strong></p>
<p><strong>Texts come in on {_e(text_number)}</strong>{shared_note}</p>
<p class="muted">Messaging profile: {_e(tenant.owner_sms.messaging_profile_id or "none")}</p>
{number_note}</div>
<div class="card"><h2>Toll-free verification</h2>
<form method="post" action="/admin/shops/{_e(tenant.id)}/verify">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<p><label class="muted">Business name on the verification</label>
<input type="text" name="business_name" maxlength="120"
 value="{_e(tenant.business.name)}"></p>
<p><label class="muted">Use case</label>
<input type="text" name="use_case" maxlength="80" value="customer_care"></p>
<button type="submit">File the verification</button></form>
<p class="muted">Telnyx and the carrier decide the outcome. The page shows their
status; it cannot speed it up.</p></div>
{await _readonly_sections(request, tenant)}
<p class="muted">Editable shop memory, with its old-and-new log:
<a href="/admin/context?tenant_id={_e(tenant.id)}">contact memory for this shop</a>.</p>"""
    return HTMLResponse(_page(body), headers=dict(SECURITY_HEADERS))


def _guard(request: Request, token: str, form: dict[str, str]) -> None:
    if not _rate_ok(f"write:{_client(request)}", WRITE_LIMIT):
        raise HTTPException(status_code=429, detail="Too many edits; wait a minute")
    if not form.get("csrf") or not _csrf_ok(token, form["csrf"]):
        raise HTTPException(status_code=403, detail="Stale or missing form token")
    refuse_other_origins(request)


@router.get("/admin/shops/{tenant_id}", include_in_schema=False)
async def shop_setup_page(
    request: Request, tenant_id: str, area_code: str = ""
) -> HTMLResponse:
    _session(request)
    choices = None
    if area_code and _purchase_store(request) is not None:
        if not area_code.isdigit() or len(area_code) != 3:
            return await _shop_page(
                request, tenant_id, message="An area code is three digits."
            )
        result = await provisioning.search_numbers(
            _api_key(request), area_code=area_code, limit=8
        )
        if not result.ok:
            return await _shop_page(request, tenant_id, result=result)
        choices = provisioning.number_choices(result)
        now = time.monotonic()
        for choice in choices:
            key = (tenant_id, choice["number"])
            terms = _quote_terms(choice)
            if terms:
                _QUOTES[key] = (terms, now)
            else:
                _QUOTES.pop(key, None)
    return await _shop_page(request, tenant_id, choices=choices)


@router.post("/admin/shops/{tenant_id}/buy", include_in_schema=False)
async def buy_number(request: Request, tenant_id: str) -> Response:
    token, _csrf_value = _session(request)
    form = await _form(request)
    _guard(request, token, form)
    tenant = await _tenant(request, tenant_id)
    number = normalize_e164(form.get("number", "").strip())
    if number is None:
        return await _shop_page(
            request, tenant.id, message="That is not a full international number."
        )
    store = _purchase_store(request)
    if store is None:
        return await _shop_page(request, tenant.id, message="Number purchasing is unavailable.")
    api_key = _api_key(request)
    quoted, at = _QUOTES.get((tenant.id, number), ("", 0.0))
    if not quoted or time.monotonic() - at > QUOTE_TTL_SECONDS:
        return await _shop_page(
            request,
            tenant.id,
            message="Nothing was bought. No quote for that number is held here any "
            "more: quotes expire after ten minutes, and a restart clears them. "
            "Search again and confirm the upfront and monthly prices shown.",
        )
    if form.get("quoted", "").strip() != quoted:
        return await _shop_page(
            request, tenant.id, message="The quote changed. Search again before buying."
        )
    if form.get("confirm_amount", "").strip() != quoted:
        return await _shop_page(
            request,
            tenant.id,
            message=f"Nothing was bought. To approve the spend, type exactly: {quoted}",
        )
    if number in tenant.phone_numbers:
        return await _shop_page(
            request,
            tenant.id,
            message=f"{number} is already on this shop. Nothing was bought.",
        )
    _QUOTES.pop((tenant.id, number), None)
    fresh = await provisioning.search_numbers(api_key, number=number, limit=8)
    choices = provisioning.number_choices(fresh) if fresh.ok else []
    matches = [choice for choice in choices if choice["number"] == number]
    if len(matches) != 1 or _quote_terms(matches[0]) != quoted:
        return await _shop_page(
            request, tenant.id,
            message="No order was sent. The carrier quote changed or could not be verified. "
            "Search again and confirm the current upfront and monthly prices.",
        )
    reference = f"servicering-{uuid.uuid4().hex}"
    try:
        claimed = await store.claim_number_order(tenant.id, number, reference)
    except Exception:
        logger.exception("Could not reserve a durable number order")
        return await _shop_page(
            request, tenant.id, message="No order was sent. The order store did not answer."
        )
    if not claimed:
        return await _shop_page(
            request, tenant.id,
            message="An order attempt for this number is already recorded. No new order was sent. "
            "Check Telnyx Number Orders before taking further action.",
        )
    try:
        result = await provisioning.buy_number(api_key, number, reference=reference)
    except Exception:
        logger.exception("Carrier number order result was not received")
        result = provisioning.Result(ok=False)
    data = result.data
    provider_id = str(data.get("id") or "")
    status = str(data.get("status") or "").lower() if result.ok and provider_id else ""
    state = {"pending": "pending", "success": "confirmed", "failure": "failed"}.get(
        status, "unconfirmed"
    )
    note = ""
    try:
        await store.set_number_order_status(number, reference, state, provider_id)
    except Exception:
        logger.exception("Carrier number order outcome could not be saved")
        note = "The latest outcome could not be saved. The order remains held."
    if state == "confirmed":
        checklist_note = await _record_step(
            request, tenant.id, "number_bought", "done", detail=f"{number} ({quoted})"
        )
        return await _shop_page(
            request, tenant.id, result=result, success=f"Telnyx confirmed {number}.",
            note=" ".join(filter(None, (note, checklist_note))),
        )
    explanation = {
        "pending": "Telnyx accepted the order but it is pending. Ownership is not confirmed.",
        "failed": "Telnyx reports that the order failed.",
        "unconfirmed": "The order outcome is unknown. A charge may already have gone through.",
    }[state]
    return await _shop_page(
        request, tenant.id, result=result if result.error else None, note=note,
        message=f"{explanation} Do not retry. Check Telnyx Number Orders by reference {reference}.",
    )


@router.post("/admin/shops/{tenant_id}/wire", include_in_schema=False)
async def wire_shop(request: Request, tenant_id: str) -> Response:
    token, _csrf_value = _session(request)
    form = await _form(request)
    _guard(request, token, form)
    tenant = await _tenant(request, tenant_id)
    settings = request.app.state.settings
    key = _api_key(request)
    _setup_store(request)  # 503 now if there is no store, before any carrier call
    number = tenant.owner_sms.number
    profile = tenant.owner_sms.messaging_profile_id
    connection = getattr(settings, "telnyx_voice_connection_id", None)
    base = (getattr(settings, "public_base_url", None) or "").rstrip("/")
    failures: list[str] = []
    if connection is None:
        failures.append("TELNYX_VOICE_CONNECTION_ID is not set")
    if not profile:
        failures.append("this shop has no messaging profile id")
    if not base:
        failures.append("PUBLIC_BASE_URL is not set")
    if not number:
        failures.append("this shop has no number")
    if failures:
        return await _shop_page(request, tenant.id, message="; ".join(failures))
    number_id = await _number_id(key, number)
    if number_id is None:
        return await _shop_page(
            request,
            tenant.id,
            message="Telnyx did not return that number on this account yet.",
        )
    voice = await provisioning.attach_voice_connection(key, number_id, connection)
    if not voice.ok:
        note = await _record_step(
            request, tenant.id, "connection_attached", "failed", detail=voice.message
        )
        return await _shop_page(request, tenant.id, result=voice, note=note)
    note = await _record_step(request, tenant.id, "connection_attached", "done")
    messaging = await provisioning.set_messaging_profile(key, number_id, profile)
    if not messaging.ok:
        note = _join_notes(note, await _record_step(
            request, tenant.id, "profile_set", "failed", detail=messaging.message
        ))
        return await _shop_page(request, tenant.id, result=messaging, note=note)
    note = _join_notes(
        note, await _record_step(request, tenant.id, "profile_set", "done")
    )
    webhook = await provisioning.set_profile_webhook(
        key, profile, f"{base}/webhooks/unified-sms"
    )
    if not webhook.ok:
        note = _join_notes(note, await _record_step(
            request, tenant.id, "webhook_wired", "failed", detail=webhook.message
        ))
        return await _shop_page(request, tenant.id, result=webhook, note=note)
    note = _join_notes(
        note, await _record_step(request, tenant.id, "webhook_wired", "done")
    )
    return await _shop_page(
        request,
        tenant.id,
        result=webhook,
        success="Number wired and webhook set.",
        note=note,
    )


async def _number_id(api_key: str, number: str) -> str | None:
    """Telnyx's phone-number record id for a number we already own."""
    result = await provisioning.list_owned_numbers(api_key, number=number)
    if not result.ok:
        return None
    for item in result.data.get("phone_numbers") or []:
        if isinstance(item, dict) and item.get("phone_number") == number:
            value = item.get("id")
            if isinstance(value, str) and value:
                return value
    return None


@router.post("/admin/shops/{tenant_id}/verify", include_in_schema=False)
async def file_verification(request: Request, tenant_id: str) -> Response:
    token, _csrf_value = _session(request)
    form = await _form(request)
    _guard(request, token, form)
    tenant = await _tenant(request, tenant_id)
    _setup_store(request)  # 503 now if there is no store, before any carrier call
    number = tenant.owner_sms.number
    if not number:
        return await _shop_page(request, tenant.id, message="This shop has no number yet.")
    payload = {
        "phone_number": number,
        "business_name": form.get("business_name", "").strip() or tenant.business.name,
        "use_case": form.get("use_case", "").strip() or "customer_care",
    }
    result = await provisioning.file_toll_free_verification(_api_key(request), payload)
    status = str(result.data.get("status") or ("filed" if result.ok else "failed"))
    note = await _record_step(
        request,
        tenant.id,
        "verification_filed",
        status if result.ok else "failed",
        detail=result.message or f"request {result.data.get('id', '')}".strip(),
    )
    return await _shop_page(
        request,
        tenant.id,
        result=result,
        success=f"Verification filed, Telnyx status: {status}.",
        note=note,
    )
