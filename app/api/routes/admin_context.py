"""Dark, token-protected admin editor for everything the SMS AI remembers.

Every remembered part is editable here: shop fields, per-contact facts, thread
history, jobs, opt-out state and the shop's pause switch. Writes go through
`MemoryAdminService`, which validates input, version-checks shop edits, logs
every change and rolls back a memory write if the log write fails.

Safety rails on every request: the admin token cookie (constant-time compare,
never in a URL), same-origin check, a CSRF field derived from the session
cookie, a per-client rate limit, HTML escaping on every rendered value, and a
typed confirmation for every delete.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections import defaultdict, deque
from datetime import UTC, datetime
from html import escape
from typing import Any
from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.admin.ui import admin_shell
from app.admin.ui import banner as ui_banner
from app.api.origin import request_hosts, same_origin
from app.api.routes.admin import COOKIE_NAME, _expected_token, _is_authenticated, session_token
from app.requests_feed import feed
from app.sms_chat.agent import ESCALATION_RE
from app.sms_chat.memory_admin import (
    MAX_THREAD_CHARS,
    ConflictFailure,
    MemoryAdminError,
    ValidationFailure,
    event_content,
)
from app.tenants.models import Tenant

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_BODY = 16384
READ_LIMIT = 120
WRITE_LIMIT = 60
WINDOW_SECONDS = 60
CONFIRM_WORD = "DELETE"
# Re-subscribing someone who texted STOP can put the shop on the wrong side of
# the consent rules, so it takes a typed confirmation of its own.
CONFIRM_SUBSCRIBE_WORD = "SUBSCRIBE"
_LOG_LIMIT = 50
_HITS: dict[str, deque[float]] = defaultdict(deque)
_MAX_CLIENTS = 2000

# The page carries inline CSS only, so the policy can forbid every script.
SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "content-security-policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
}


def _e(value: Any) -> str:
    return escape("" if value is None else str(value), quote=True)


FORM_TTL_SECONDS = 1800

# Delivery statuses an owner has to do something about, rather than a status that
# means the reply reached the phone company.
DELIVERY_TROUBLE = {"failed", "undelivered", "filtered", "held_configuration"}


def _csrf(token: str, ts: int | None = None) -> str:
    """Form token = timestamp plus an HMAC of that timestamp under the session.

    Binding the timestamp makes a form both CSRF-proof and stale-proof: an old
    tab cannot overwrite a newer edit.
    """
    stamp = int(time.time()) if ts is None else int(ts)
    mac = hmac.new(
        token.encode(), f"admin-context-csrf|{stamp}".encode(), hashlib.sha256
    ).hexdigest()[:24]
    return f"{stamp}.{mac}"


def _csrf_ok(token: str, supplied: str, *, now: float | None = None) -> bool:
    try:
        stamp_text, mac = supplied.split(".", 1)
        stamp = int(stamp_text)
    except (AttributeError, ValueError):
        return False
    current = time.time() if now is None else now
    if abs(current - stamp) > FORM_TTL_SECONDS:
        return False
    expected = _csrf(token, stamp).split(".", 1)[1]
    return hmac.compare_digest(mac, expected)


def _rate_ok(key: str, limit: int) -> bool:
    now = time.monotonic()
    if len(_HITS) > _MAX_CLIENTS:
        for existing, bucket in list(_HITS.items()):
            if not bucket or now - bucket[-1] > WINDOW_SECONDS:
                _HITS.pop(existing, None)
    hits = _HITS[key]
    while hits and now - hits[0] > WINDOW_SECONDS:
        hits.popleft()
    if len(hits) >= limit:
        return False
    hits.append(now)
    return True


def _client(request: Request) -> str:
    """Rate-limit key: the client address the ingress saw, not a spoofable header.

    Azure Container Apps appends the peer address as the last X-Forwarded-For
    hop, so the last entry is the one we cannot be talked out of. Without the
    header (tests, direct calls) fall back to the socket peer.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    if hops:
        return hops[-1]
    return request.client.host if request.client else "unknown"


def _same_origin(request: Request) -> bool:
    return same_origin(request)


def refuse_other_origins(request: Request) -> None:
    """Record a form post whose Origin does not match the request's hosts.

    This used to refuse the post. On Azure Container Apps the ingress rewrites
    both Host and X-Forwarded-Host to the internal name, so the browser's Origin
    never matches and every real form post was refused: the admin login itself
    returned "Cross-origin form post refused" on the first deploy of this guard.
    The comparison cannot be relied on to tell a real post from a forged one on
    this platform, so it records what it saw and lets the write through.

    What actually protects these writes is unchanged: the session cookie is
    SameSite=strict, so another site's form carries no cookie at all, and the
    form token is an HMAC of that session cookie, so another site cannot forge
    one. Re-enabling a refusal needs the app to know its own public hostname
    rather than reading it from a header the ingress rewrites.
    """
    if not same_origin(request):
        logger.warning(
            "admin write: origin %s did not match request hosts %s",
            request.headers.get("origin", ""),
            sorted(request_hosts(request)),
        )


def _session(request: Request) -> tuple[str, str]:
    """Return (token, csrf) or raise the right HTTP error."""
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    if not _is_authenticated(request, expected):
        logger.warning("memory admin refused: no valid session cookie")
        raise HTTPException(status_code=403)
    token = session_token(request)
    if not token:
        logger.warning("memory admin refused: token mismatch")
        raise HTTPException(status_code=403)
    return token, _csrf(token)


def _stamp(moment: datetime) -> str:
    """A time an operator reads: no microseconds, no offset."""
    return moment.astimezone(UTC).strftime("%d %b %Y %H:%M UTC")


def _memory_off_page(title: str) -> HTMLResponse:
    """Memory admin is off: a page saying so, never a JSON blob in the nav."""
    body = admin_shell(
        title,
        f"<h1>{title}</h1>"
        "<p class='muted'>Contact memory is switched off on this deployment, so there "
        "is nothing to show here yet. It fills up once the memory service is "
        "configured.</p>"
        "<p class='muted'><a href='/admin/shops'>Back to Shops</a></p>",
        active="shops",
    )
    return HTMLResponse(body, headers=dict(SECURITY_HEADERS))


async def _service(request: Request) -> Any:
    service = getattr(request.app.state, "sms_chat_admin", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Admin memory is not configured")
    return service


async def _tenants(request: Request) -> list[Tenant]:
    return await request.app.state.tenants.list_tenants()


def _pick(tenants: list[Tenant], wanted: str | None) -> Tenant | None:
    if wanted:
        return next((item for item in tenants if item.id == wanted), None)
    return tenants[0] if tenants else None


async def _form(request: Request) -> dict[str, str]:
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status_code=413)
    return dict(parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True))




CONTEXT_FIELDS = (
    ("Business name", "name"),
    ("Service area", "service_area"),
    ("Hours", "hours"),
    ("Timezone", "timezone"),
    ("Services offered", "services"),
    ("Greeting", "greeting"),
    ("Extra instructions", "instructions"),
)


def _context_defaults(tenant: Any) -> dict[str, str]:
    """What the assistant would say for each field with no admin override."""
    business = tenant.business
    return {
        "name": business.name,
        "service_area": business.service_area,
        "hours": business.hours,
        "timezone": str(business.timezone),
        "services": ", ".join(business.services),
        "greeting": tenant.greeting or "",
        "instructions": tenant.instructions or business.custom_script,
    }


def _context_form(memory: Any, csrf: str, tenant: Any) -> str:
    """The labelled form: one row per placeholder the assistant fills."""
    defaults = _context_defaults(tenant)
    rows = []
    for label, key in CONTEXT_FIELDS:
        override = memory.fields.get(key, "")
        shown = override or defaults.get(key, "")
        source = "set here" if override else "from the shop profile"
        reset = (
            '<button name="action" value="reset" type="submit">Reset to default</button>'
            if override
            else ""
        )
        rows.append(
            f"""<tr><td><label for="ctx-{_e(key)}">{_e(label)}</label>
<span class="muted">{_e(source)}</span></td><td>
<form method="post" action="/admin/context/shop" class="row">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="tenant_id" value="{_e(tenant.id)}">
<input type="hidden" name="version" value="{_e(memory.version)}">
<input type="hidden" name="field" value="{_e(key)}">
<input class="grow" id="ctx-{_e(key)}" type="text" name="value" value="{_e(shown)}"
 placeholder="{_e("" if shown else "not set yet")}" maxlength="500">
<input type="text" name="note" placeholder="reason" maxlength="200">
<button name="action" value="set" type="submit">Save</button>{reset}
</form></td></tr>"""
        )
    return f"""
<h2>Shop memory: the context the assistant speaks
<span class="muted">version {_e(memory.version)}</span></h2>
<div class="card">
<table><tr><th>Field</th><th>Value</th></tr>{"".join(rows)}</table>
<p class="muted">A value saved here overrides the shop profile for the AI on the next call or
text, with no redeploy. Reset to default removes the override and the profile value applies
again. Every save and reset is logged below with its time and old and new value.</p>
</div>"""


def _shop_section(memory: Any, csrf: str, tenant: Any) -> str:
    form = _context_form(memory, csrf, tenant)
    tenant_id = tenant.id
    rows = []
    for field in sorted(memory.fields):
        value = memory.fields[field]
        rows.append(
            f"""<tr><td><code>{_e(field)}</code></td><td>
<form method="post" action="/admin/context/shop" class="row">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="tenant_id" value="{_e(tenant_id)}">
<input type="hidden" name="field" value="{_e(field)}">
<input type="hidden" name="version" value="{_e(memory.version)}">
<input class="grow" type="text" name="value" value="{_e(value)}" maxlength="500">
<input type="text" name="note" placeholder="reason" maxlength="200">
<button name="action" value="set" type="submit">Save</button>
<input type="text" name="confirm" placeholder="type DELETE" size="12">
<button class="danger" name="action" value="delete" type="submit">Delete</button>
</form></td></tr>"""
        )
    if not rows:
        rows.append('<tr><td colspan="2" class="muted">No shop fields set yet.</td></tr>')
    return form + f"""
<h2>Shop memory: other fields <span class="muted">version {_e(memory.version)}</span></h2>
<div class="card">
<table><tr><th>Field</th><th>Value</th></tr>{"".join(rows)}</table>
<form method="post" action="/admin/context/shop" class="row" style="margin-top:.6rem">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="tenant_id" value="{_e(tenant_id)}">
<input type="hidden" name="version" value="{_e(memory.version)}">
<input class="grow" type="text" name="field" placeholder="new field name" maxlength="41">
<input class="grow" type="text" name="value" placeholder="value" maxlength="500">
<input type="text" name="note" placeholder="reason" maxlength="200">
<button name="action" value="set" type="submit">Add field</button>
</form>
<p class="muted">Field names: lowercase letters, digits, underscore. These values override the
tenant profile for the AI and are read on the next call or text.</p>
</div>"""


def _thread_row(event: Any, phone: str, tenant: Tenant, csrf: str) -> str:
    """One entry of a contact's history, shown as what it actually is.

    A message gets the editable text box. A call or a request has no message
    text: it shows its own content as plain text and offers only Delete, so an
    admin never sees a blank "message" and never attaches a made-up text to a
    call record.
    """
    kind = str(getattr(event, "kind", "") or "")
    content = event_content(event)
    payload = getattr(event, "payload", None) or {}
    direction = str(payload.get("direction") or "") if isinstance(payload, dict) else ""
    status = str(payload.get("status") or "") if isinstance(payload, dict) else ""
    head = f'<tr><td class="muted">{_e(_stamp(event.occurred_at))}<br>{_e(kind)}'
    if direction == "inbound" and kind == "message":
        # Nothing pages the owner when a client texts, so the thread itself has to make
        # the urgent ones obvious: the same words the SMS agent escalates on are shown
        # here, next to the message, instead of the owner having to read every row.
        hits = sorted({match.group(0).lower() for match in ESCALATION_RE.finditer(content)})
        if hits:
            head += f'<br><strong>urgent wording: {_e(", ".join(hits))}</strong>'
    if direction == "outbound" and status:
        # The delivery status is stored on every outbound message. Showing it is the
        # difference between "we replied" and "the client received it": undelivered,
        # filtered and failed are the ones an owner has to act on.
        shown = f"delivery: {_e(status)}"
        if status.split(":", 1)[0] in DELIVERY_TROUBLE:
            shown = f"<strong>{shown}</strong>"
        head += f"<br>{shown}"
    head += "</td><td>"

    hidden = (
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="tenant_id" value="{_e(tenant.id)}">'
        f'<input type="hidden" name="phone" value="{_e(phone)}">'
        f'<input type="hidden" name="event_id" value="{_e(event.event_id)}">'
    )
    delete_row = (
        '<input type="text" name="note" placeholder="reason" maxlength="200">'
        '<input type="text" name="confirm" placeholder="type DELETE" size="12">'
        '<button class="danger" name="action" value="delete" type="submit">Delete</button>'
    )
    if kind == "message":
        body = (
            '<form method="post" action="/admin/context/thread" class="row">'
            f"{hidden}"
            f'<textarea class="grow" name="text" rows="3" maxlength="{MAX_THREAD_CHARS}">'
            f"{_e(content)}</textarea>"
            '<input type="text" name="note" placeholder="reason" maxlength="200">'
            '<button name="action" value="edit" type="submit">Save</button>'
            '<input type="text" name="confirm" placeholder="type DELETE" size="12">'
            '<button class="danger" name="action" value="delete" type="submit">Delete</button>'
            "</form>"
        )
    else:
        label = kind or "recorded"
        body = (
            f'<p class="grow" style="white-space:pre-wrap;margin:0 0 .2rem">'
            f"{_e(content) or '(nothing recorded)'}</p>"
            f'<p class="muted" style="margin:0 0 .3rem">'
            f"Read-only: this is a {_e(label)} entry, not a text message.</p>"
            '<form method="post" action="/admin/context/thread" class="row">'
            f"{hidden}{delete_row}</form>"
        )
    return f"{head}{body}</td></tr>"


def _contact_section(
    tenant: Tenant, contacts: list[Any], threads: dict[str, list[Any]], csrf: str
) -> str:
    if not contacts:
        return '<h2>Clients and threads</h2><p class="muted">No contacts stored yet.</p>'
    blocks = []
    for contact in contacts:
        facts = (
            "".join(
                f"""<tr><td><code>{_e(field)}</code></td><td>
<form method="post" action="/admin/context/contact" class="row">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="tenant_id" value="{_e(tenant.id)}">
<input type="hidden" name="phone" value="{_e(contact.phone)}">
<input type="hidden" name="field" value="{_e(field)}">
<input class="grow" type="text" name="value" value="{_e(contact.facts[field])}" maxlength="500">
<input type="text" name="note" placeholder="reason" maxlength="200">
<button name="action" value="set_fact" type="submit">Save</button>
<input type="text" name="confirm" placeholder="type DELETE" size="12">
<button class="danger" name="action" value="delete_fact" type="submit">Delete</button>
</form></td></tr>"""
                for field in sorted(contact.facts)
            )
            or '<tr><td colspan="2" class="muted">No facts stored.</td></tr>'
        )
        messages = (
            "".join(
                _thread_row(event, contact.phone, tenant, csrf)
                for event in threads.get(contact.phone, [])
            )
            or '<tr><td colspan="2" class="muted">No messages stored.</td></tr>'
        )
        state = "opted out" if contact.opted_out else "subscribed"
        flip = "subscribe" if contact.opted_out else "optout"
        label = "Mark subscribed" if contact.opted_out else "Mark opted out"
        # The confirmation box only matters in the re-subscribe direction.
        subscribe_confirm = (
            '<input type="text" name="confirm" placeholder="type SUBSCRIBE to re-subscribe"'
            ' size="26">'
            if contact.opted_out
            else ""
        )
        blocks.append(
            f"""<details class="card"><summary>{_e(contact.phone)} &middot; {_e(state)}
 &middot; {_e(getattr(contact, "role", "") or "contact")}
 &middot; {len(contact.facts)} facts</summary>
<h3>Opt-out state: {_e(state)}</h3>
<form method="post" action="/admin/context/contact" class="row">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="tenant_id" value="{_e(tenant.id)}">
<input type="hidden" name="phone" value="{_e(contact.phone)}">
<input type="text" name="note" placeholder="reason" maxlength="200">
{subscribe_confirm}
<button name="action" value="{_e(flip)}" type="submit">{_e(label)}</button>
</form>
<h3>Facts the AI remembers</h3>
<table><tr><th>Field</th><th>Value</th></tr>{facts}</table>
<form method="post" action="/admin/context/contact" class="row" style="margin-top:.5rem">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="tenant_id" value="{_e(tenant.id)}">
<input type="hidden" name="phone" value="{_e(contact.phone)}">
<input class="grow" type="text" name="field" placeholder="field" maxlength="41">
<input class="grow" type="text" name="value" placeholder="value" maxlength="500">
<input type="text" name="note" placeholder="reason" maxlength="200">
<button name="action" value="set_fact" type="submit">Add fact</button>
</form>
<h3>Thread history</h3>
<table>{messages}</table>
</details>"""
        )
    return f"<h2>Clients and threads ({len(contacts)})</h2>{''.join(blocks)}"


def _consent_history(row: Any) -> str:
    """The last few ledger events for one number: when, what, and why.

    The page showed only a count, so the one thing an owner needs when a
    compliance question comes up, who changed this person's consent and when,
    could not be read here at all.
    """
    history = list(getattr(row, "history", None) or [])[-5:]
    if not history:
        return '<span class="muted">no events</span>'
    items = []
    for entry in reversed(history):
        if not isinstance(entry, dict):
            continue
        when = str(entry.get("at") or "")[:19]
        event = str(entry.get("event") or "")
        note = str(entry.get("note") or "")
        line = f"{_e(when)} &middot; {_e(event)}"
        if note:
            line += f" &middot; {_e(note)}"
        items.append(f"<li>{line}</li>")
    if not items:
        return '<span class="muted">no events</span>'
    return '<ul style="margin:.2rem 0 0;padding-left:1rem">' + "".join(items) + "</ul>"


def _consent_section(tenant: Tenant, rows: list[Any], csrf: str) -> str:
    if not rows:
        return (
            '<h2>Consent ledger</h2><p class="muted">No consent records yet. '
            "A record appears the first time a client texts in.</p>"
        )
    body = "".join(
        f'<tr><td data-label="Number">{_e(row.phone)}</td>'
        f'<td data-label="State">{_e("opted out" if row.opted_out else "subscribed")}</td>'
        f'<td data-label="Opt-in source">{_e(row.opt_in_source or "not recorded")}</td>'
        f'<td data-label="Wording shown">{_e(row.opt_in_wording or "")}</td>'
        f'<td data-label="Opted in">{_e(row.opt_in_at or "")}</td>'
        f'<td data-label="Events">{_e(len(row.history))}{_consent_history(row)}</td>'
        f'<td><form method="post" action="/admin/context/purge" class="row">'
        f'<input type="hidden" name="csrf" value="{_e(csrf)}">'
        f'<input type="hidden" name="tenant_id" value="{_e(tenant.id)}">'
        f'<input type="hidden" name="phone" value="{_e(row.phone)}">'
        f'<input type="text" name="note" placeholder="reason" maxlength="200">'
        f'<input type="text" name="confirm" placeholder="type DELETE" size="12">'
        f'<button class="danger" name="action" value="purge" type="submit">'
        f"Clear saved memory</button></form></td></tr>"
        for row in rows
    )
    return (
        '<h2>Consent ledger</h2>'
        '<p class="muted">Clear saved memory removes this number\'s saved facts, its stored '
        "text thread (the conversational memory, not the separate outbound SMS log), its "
        "consent row and this shop's change-log rows for that number. It does not delete "
        "the person. Saved call reports, job requests, the outbound SMS log with each "
        "text's delivery status, any pending outbound draft, the shared contact list and "
        "anything the carrier holds are untouched, so it is not a full erasure.</p>"
        '<div class="card"><table>'
        "<tr><th>Number</th><th>State</th><th>Opt-in source</th><th>Wording shown</th>"
        f"<th>Opted in</th><th>Events</th><th>Clear</th></tr>{body}</table>"
        '<p class="muted">Kept five years, as the record-keeping rule requires. Clearing '
        "saved memory removes the facts, the thread, the consent row and the change-log rows "
        "for that number together, and says so when the store cannot confirm one of them. "
        "The client is not deleted, and the separate outbound SMS log keeps the texts the "
        "shop sent, including drafts it has not sent yet.</p></div>"
    )


def _job_section(tenant: Tenant, requests: list[Any], csrf: str) -> str:
    def row(item: Any) -> str:
        hidden = str(item.status) == "hidden"
        # A job without a client or a date is not something an owner can act on:
        # "AC not cooling" with no name and no day is a note, not a job.
        who = _e(str(getattr(item, "phone", "") or "no number"))
        when = _e(item.created_at.strftime("%d %b %H:%M") if item.created_at else "")
        source = _e(str(getattr(item, "origin", "") or getattr(item, "source", "") or ""))
        undo = (
            '<button name="action" value="show" type="submit">Show again</button>'
            if hidden
            else f'<input type="text" name="confirm" placeholder="type {CONFIRM_WORD}" size="12">'
            '<button class="danger" name="action" value="hide" type="submit">Hide</button>'
        )
        if str(getattr(item, "source", "")) == "owner_text":
            # Created in the owner's own text thread; shown here so both lists agree.
            return f"""<tr><td><code>{_e(item.ref)}</code><br>
<span class="muted">{_e(item.status)}</span></td>
<td class="muted">{who}<br>{when}<br>{source}</td><td>{_e(item.description)}
<span class="muted">(created by owner text, edit in that thread)</span></td></tr>"""
        return f"""<tr><td><code>{_e(item.ref)}</code><br><span class="muted">{_e(item.status)}
{_e(item.urgency)}</span></td><td class="muted">{who}<br>{when}<br>{source}</td><td>
<form method="post" action="/admin/context/job" class="row">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="tenant_id" value="{_e(tenant.id)}">
<input type="hidden" name="ref" value="{_e(item.ref)}">
<input class="grow" type="text" name="description" value="{_e(item.description)}"
  maxlength="500">
<input type="text" name="note" placeholder="reason" maxlength="200">
<button name="action" value="edit" type="submit">Save</button>
{undo}
</form></td></tr>"""

    rows = "".join(row(item) for item in requests)
    if not rows:
        rows = '<tr><td colspan="3" class="muted">No jobs stored.</td></tr>'
    return (
        '<h2>Jobs and orders</h2><div class="card"><table>'
        f"<tr><th>Ref</th><th>Client</th><th>Description</th></tr>{rows}</table>"
        '<p class="muted">Hiding keeps the record and takes it out of the AI\'s open jobs. '
        "Show again puts it back. The change log keeps the reason either way.</p></div>"
    )


def _settings_section(tenant: Tenant, paused: bool, csrf: str) -> str:
    action = "resume" if paused else "pause"
    label = "Resume AI replies" if paused else "Pause AI replies"
    state = "paused" if paused else "replying"
    return f"""<h2>Settings</h2><div class="card">
<p>AI replies for this shop: <strong>{_e(state)}</strong></p>
<form method="post" action="/admin/context/settings" class="row">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<input type="hidden" name="tenant_id" value="{_e(tenant.id)}">
<input type="text" name="note" placeholder="reason" maxlength="200">
<button name="action" value="{_e(action)}" type="submit">{_e(label)}</button>
</form>
<p class="muted">STOP/START still work while paused. While a shop is paused, incoming
texts are still saved to the thread above but get no reply at all.</p>
</div>"""


def _log_section(records: list[Any]) -> str:
    rows = (
        "".join(
            f"<tr><td class='muted'>{_e(_stamp(record.created_at))}</td><td>{_e(record.scope)}</td>"
            f"<td>{_e(record.subject)}</td><td><code>{_e(record.field)}</code></td>"
            f"<td>{_e(record.action)}</td><td>{_e(record.old_value)} &rarr; "
            f"{_e(record.new_value)}</td><td>{_e(record.actor)}</td><td>{_e(record.note)}</td></tr>"
            for record in records
        )
        or '<tr><td colspan="8" class="muted">No memory changes logged yet.</td></tr>'
    )
    return (
        '<h2>Memory change log</h2><div class="card"><table>'
        "<tr><th>When</th><th>Part</th><th>Subject</th><th>Field</th><th>Action</th>"
        f"<th>Old &rarr; new</th><th>By</th><th>Reason</th></tr>{rows}</table></div>"
    )


def _page(
    tenants: list[Tenant],
    tenant: Tenant,
    *,
    memory: Any,
    contacts: list[Any],
    threads: dict[str, list[Any]],
    requests: list[Any],
    paused: bool,
    records: list[Any],
    consent: list[Any],
    csrf: str,
    message: str = "",
    error: str = "",
) -> str:
    banner = ""
    if message:
        banner += f'<div class="banner ok">{_e(message)}</div>'
    if error:
        banner += f'<div class="banner err">{_e(error)}</div>'
    options = "".join(
        f'<option value="{_e(item.id)}"{" selected" if item.id == tenant.id else ""}>'
        f"{_e(item.business.name)} ({_e(item.id)})</option>"
        for item in tenants
    )
    return admin_shell(
        "What the AI remembers",
        f"""
<h1>What the AI remembers</h1>
<p class="muted">Everything the assistant knows about this shop, editable. Every change is
logged with who made it and when.</p>
<form method="get" action="/admin/context" class="row">
<label class="muted" for="tenant_id">Shop</label>
<select id="tenant_id" name="tenant_id">{options}</select>
<button type="submit">Switch</button>
</form>
{banner}
<p class="muted">Shop <code>{_e(tenant.id)}</code> &middot;
checked {_e(_stamp(datetime.now(UTC)))}</p>
{_shop_section(memory, csrf, tenant)}
{_contact_section(tenant, contacts, threads, csrf)}
{_consent_section(tenant, consent, csrf)}
{_job_section(tenant, requests, csrf)}
{_settings_section(tenant, paused, csrf)}
{_log_section(records)}
""",
        active="shops",
        subtitle=tenant.id,
    )


def _redirect(tenant_id: str, message: str = "", error: str = "") -> RedirectResponse:
    query = f"tenant_id={quote(tenant_id)}"
    if message:
        query += f"&msg={quote(message)}"
    if error:
        query += f"&err={quote(error)}"
    return RedirectResponse(url=f"/admin/context?{query}", status_code=303)


async def _render(request: Request, tenant: Tenant, *, message: str = "", error: str = "") -> str:
    service = await _service(request)
    store = request.app.state.unified_sms_store
    memory = await service.shop_memory(tenant.id)
    contacts = await store.contacts(tenant.id, limit=50) if store else []
    threads = {}
    for contact in contacts:
        threads[contact.phone] = await store.timeline(tenant.id, contact.phone, limit=20)
    owner_store = getattr(request.app.state, "owner_sms_store", None)
    if owner_store is None:
        settings = getattr(request.app.state, "settings", None)
        dsn = getattr(settings, "call_state_database_url", None) if settings else None
        if dsn is not None:
            from app.owner_sms_store import OwnerSmsStore

            owner_store = OwnerSmsStore(dsn.get_secret_value())
    requests = await feed(tenant, store, owner_store, limit=50)
    paused = await store.is_paused(tenant.id) if store else False
    records = await service.changelog(tenant.id, limit=_LOG_LIMIT)
    consent_store = getattr(request.app.state, "sms_chat_consent", None)
    consent = await consent_store.list(tenant.id, limit=50) if consent_store else []
    _token, csrf = _session(request)
    return _page(
        await _tenants(request),
        tenant,
        memory=memory,
        contacts=contacts,
        threads=threads,
        requests=requests,
        paused=paused,
        records=records,
        consent=consent,
        csrf=csrf,
        message=message,
        error=error,
    )


@router.get("/admin/context", include_in_schema=False)
async def admin_context_page(request: Request) -> HTMLResponse:
    _session(request)
    if not _rate_ok(f"read:{_client(request)}", READ_LIMIT):
        raise HTTPException(status_code=429)
    if getattr(request.app.state, "sms_chat_admin", None) is None:
        return _memory_off_page("Memory admin")
    tenant = _pick(await _tenants(request), request.query_params.get("tenant_id"))
    if tenant is None:
        raise HTTPException(status_code=404, detail="No shops configured")
    html = await _render(
        request,
        tenant,
        message=request.query_params.get("msg", ""),
        error=request.query_params.get("err", ""),
    )
    return HTMLResponse(html, headers=dict(SECURITY_HEADERS))


@router.get("/admin/changelog", include_in_schema=False)
async def changelog_page(
    request: Request, tenant_id: str = "", actor: str = ""
) -> HTMLResponse:
    """The audit trail as a page: newest first, filtered by shop and by who changed it."""
    _session(request)
    if not _rate_ok(f"read:{_client(request)}", READ_LIMIT):
        raise HTTPException(status_code=429)
    if getattr(request.app.state, "sms_chat_admin", None) is None:
        return _memory_off_page("Change log")
    service = await _service(request)
    tenants = await _tenants(request)
    chosen = next((item for item in tenants if item.id == tenant_id), None)
    ids = [chosen.id] if chosen is not None else [item.id for item in tenants]
    records: list[Any] = []
    problem = ""
    for tenant_key in ids:
        try:
            records.extend(await service.changelog(tenant_key, limit=_LOG_LIMIT))
        except Exception as exc:
            logger.warning("Change log unavailable (%s)", type(exc).__name__)
            problem = "The change log did not answer just now. Nothing was changed."
    wanted = actor.strip().lower()
    if wanted:
        records = [item for item in records if wanted in str(item.actor).lower()]
    records.sort(key=lambda item: item.created_at, reverse=True)
    options = '<option value="">Every shop</option>' + "".join(
        f'<option value="{_e(item.id)}"{" selected" if chosen and item.id == chosen.id else ""}>'
        f"{_e(item.business.name)}</option>"
        for item in tenants
    )
    actors = sorted({str(item.actor) for item in records if item.actor})
    rows = "".join(
        f"""<tr>
<td data-label="When">{_e(item.created_at.strftime("%d %b, %I:%M %p UTC"))}</td>
<td data-label="Shop"><code>{_e(item.tenant_id)}</code> {_e(item.scope)}</td>
<td data-label="Subject">{_e(item.subject)}</td>
<td data-label="Field"><code>{_e(item.field)}</code> {_e(item.action)}</td>
<td data-label="Change">{_e(item.old_value)} &rarr; {_e(item.new_value)}</td>
<td data-label="By">{_e(item.actor)}</td>
<td data-label="Reason">{_e(item.note)}</td>
</tr>"""
        for item in records
    ) or ('<tr><td colspan="7" class="muted">No contact-memory changes logged yet.</td></tr>')
    problem_banner = ui_banner(
        problem, kind="err", next_step="Try again in a minute; the log is append-only."
    )
    summary = (
        f"{len(records)} change(s) shown, from the latest {_LOG_LIMIT} memory records "
        "loaded per shop"
    )
    if actors:
        summary += f", actors: {_e(', '.join(actors))}"
    body = f"""<h1>Memory change log</h1>
<p class="muted">Edits to contact and shop memory, newest first, with who made them and what
they replaced. It is not a full audit trail: shop setup, carrier actions and sign-ins are not
recorded here. The Who filter only searches the recent records loaded.</p>
<form method="get" action="/admin/changelog" class="row">
<label for="tenant_id">Shop</label>
<select id="tenant_id" name="tenant_id">{options}</select>
<label for="actor">Who</label>
<input id="actor" type="text" name="actor" maxlength="40" value="{_e(actor)}"
 placeholder="anyone">
<button type="submit">Show</button></form>
{problem_banner}
<p class="muted">{summary}</p>
<div class="card"><table><thead><tr><th>When</th><th>Shop</th><th>Subject</th><th>Field</th>
<th>Change</th><th>By</th><th>Reason</th></tr></thead><tbody>{rows}</tbody></table></div>"""
    return HTMLResponse(
        admin_shell("Change log", body, active="log"), headers=dict(SECURITY_HEADERS)
    )


@router.get("/admin/context/log", include_in_schema=False)
async def admin_context_log(request: Request) -> JSONResponse:
    _session(request)
    if not _rate_ok(f"read:{_client(request)}", READ_LIMIT):
        raise HTTPException(status_code=429)
    if getattr(request.app.state, "sms_chat_admin", None) is None:
        return _memory_off_page("Memory admin")
    tenant = _pick(await _tenants(request), request.query_params.get("tenant_id"))
    if tenant is None:
        raise HTTPException(status_code=404, detail="No shops configured")
    service = await _service(request)
    records = await service.changelog(tenant.id, limit=_LOG_LIMIT)
    return JSONResponse(
        {"tenant_id": tenant.id, "changes": [item.model_dump(mode="json") for item in records]},
        headers={"cache-control": "no-store"},
    )


async def _guard(request: Request) -> tuple[dict[str, str], Any]:
    token, _csrf_value = _session(request)
    if not _rate_ok(f"write:{_client(request)}", WRITE_LIMIT):
        raise HTTPException(status_code=429, detail="Too many edits; wait a minute")
    form = await _form(request)
    supplied = form.get("csrf", "")
    if not supplied or not _csrf_ok(token, supplied):
        logger.warning("memory admin refused: stale or missing form token")
        raise HTTPException(status_code=403, detail="Stale or missing form token")
    if not _same_origin(request):
        # A cross-site write is already stopped twice over before this point:
        # the session cookie is SameSite=strict, and the form token is an HMAC
        # of that session, so another site can neither send the cookie nor
        # forge the token. The ingress rewrites Host and X-Forwarded-Host, so
        # this comparison cannot be relied on to refuse a legitimate edit; it
        # records what it saw instead.
        logger.warning(
            "memory admin: origin %s did not match request hosts %s",
            request.headers.get("origin", ""),
            sorted(request_hosts(request)),
        )
    return form, await _service(request)


def _require_confirm(form: dict[str, str]) -> None:
    if form.get("confirm", "").strip().upper() != CONFIRM_WORD:
        raise ValidationFailure(f"Type {CONFIRM_WORD} to confirm a delete.")


def _require_subscribe_confirm(form: dict[str, str]) -> None:
    if form.get("confirm", "").strip().upper() != CONFIRM_SUBSCRIBE_WORD:
        raise ValidationFailure(
            f"Type {CONFIRM_SUBSCRIBE_WORD} to re-subscribe someone who opted out."
        )


async def _handle(request: Request, action) -> RedirectResponse:
    form, service = await _guard(request)
    tenant_id = form.get("tenant_id", "")
    if not tenant_id:
        # A write with no shop named used to fall back to the first shop, so a
        # form that lost its shop field edited, or purged, the wrong shop's
        # memory. The shop is required for every write; reads may default.
        raise HTTPException(status_code=400, detail="Choose a shop first")
    tenant = _pick(await _tenants(request), tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Unknown shop")
    actor = (form.get("actor") or "admin")[:80]
    note = form.get("note", "")
    try:
        message = await action(tenant, form, service, actor, note)
    except (ValidationFailure, ConflictFailure) as exc:
        return _redirect(tenant.id, error=str(exc))
    except MemoryAdminError as exc:
        logger.warning("Memory admin write failed (%s)", type(exc).__name__)
        return _redirect(tenant.id, error=str(exc))
    return _redirect(tenant.id, message=message)


@router.post("/admin/context/shop", include_in_schema=False)
async def admin_context_shop(request: Request) -> RedirectResponse:
    async def action(tenant, form, service, actor, note):
        field = form.get("field", "")
        version = form.get("version", "")
        expected = int(version) if version.isdigit() else None
        if form.get("action") == "reset":
            await service.delete_shop(
                tenant.id, field, expected_version=expected, actor=actor, note=note
            )
            return f"Reset shop field {field} to the shop default."
        if form.get("action") == "delete":
            _require_confirm(form)
            await service.delete_shop(
                tenant.id, field, expected_version=expected, actor=actor, note=note
            )
            return f"Deleted shop field {field}."
        await service.edit_shop(
            tenant.id,
            field,
            form.get("value", ""),
            expected_version=expected,
            actor=actor,
            note=note,
        )
        return f"Saved shop field {field}."

    return await _handle(request, action)


@router.post("/admin/context/contact", include_in_schema=False)
async def admin_context_contact(request: Request) -> RedirectResponse:
    async def action(tenant, form, service, actor, note):
        phone = form.get("phone", "")
        choice = form.get("action")
        if choice == "optout":
            await service.set_opt_out(tenant.id, phone, True, actor=actor, note=note)
            return "Contact marked opted out."
        if choice == "subscribe":
            _require_subscribe_confirm(form)
            await service.set_opt_out(tenant.id, phone, False, actor=actor, note=note)
            return "Contact marked subscribed."
        field = form.get("field", "")
        if choice == "delete_fact":
            _require_confirm(form)
            await service.delete_contact_fact(tenant.id, phone, field, actor=actor, note=note)
            return f"Deleted fact {field}."
        await service.edit_contact_fact(
            tenant.id, phone, field, form.get("value", ""), actor=actor, note=note
        )
        return f"Saved fact {field}."

    return await _handle(request, action)


@router.post("/admin/context/thread", include_in_schema=False)
async def admin_context_thread(request: Request) -> RedirectResponse:
    async def action(tenant, form, service, actor, note):
        phone = form.get("phone", "")
        event_id = form.get("event_id", "")
        if form.get("action") == "delete":
            _require_confirm(form)
            await service.delete_thread_message(tenant.id, phone, event_id, actor=actor, note=note)
            return "Deleted message from the thread."
        await service.edit_thread_message(
            tenant.id, phone, event_id, form.get("text", ""), actor=actor, note=note
        )
        return "Saved message text."

    return await _handle(request, action)


@router.post("/admin/context/job", include_in_schema=False)
async def admin_context_job(request: Request) -> RedirectResponse:
    async def action(tenant, form, service, actor, note):
        ref = form.get("ref", "")
        if form.get("action") == "hide":
            _require_confirm(form)
            await service.hide_job(tenant.id, ref, actor=actor, note=note)
            return f"Job {ref} hidden."
        if form.get("action") == "show":
            await service.unhide_job(tenant.id, ref, actor=actor, note=note)
            return f"Job {ref} is back in the open jobs."
        await service.edit_job(tenant.id, ref, form.get("description", ""), actor=actor, note=note)
        return f"Job {ref} saved."

    return await _handle(request, action)


@router.post("/admin/context/settings", include_in_schema=False)
async def admin_context_settings(request: Request) -> RedirectResponse:
    async def action(tenant, form, service, actor, note):
        paused = form.get("action") == "pause"
        await service.set_paused(tenant.id, paused, actor=actor, note=note)
        return "AI replies paused." if paused else "AI replies resumed."

    return await _handle(request, action)


def _purge_summary(phone: str, removed: dict[str, int]) -> str:
    """What was cleared, what could not be confirmed, and what was never in scope."""
    parts = [
        f"Cleared saved client memory for {phone}: {removed['facts']} facts, "
        f"{removed['messages']} messages and {removed['log']} change-log rows removed."
    ]
    if not removed.get("consent_checked", 1):
        parts.append(
            "Consent was not checked: no consent store is configured here, so this says "
            "nothing about whether a consent row exists."
        )
    elif removed.get("consent"):
        parts.append("Its consent row was removed.")
    elif removed.get("consent_present"):
        parts.append(
            "The consent row could not be confirmed as removed. Check the consent ledger."
        )
    else:
        parts.append("No consent row was saved for that number.")
    if not removed.get("thread_clear", 1):
        parts.append(
            "The message pass stopped before the thread was empty, so messages may still be "
            "saved. Run it again and check the thread before telling anyone it is gone."
        )
    parts.append(
        "The cleared thread is the stored conversational memory, not the separate outbound "
        "SMS log. The client's other records are untouched: saved call reports, job "
        "requests, the outbound SMS log and each text's delivery status, any pending "
        "outbound draft, the shared contact list and anything the carrier holds are not "
        "deleted, so this is not a full erasure."
    )
    return " ".join(parts)


@router.post("/admin/context/purge", include_in_schema=False)
async def admin_context_purge(request: Request) -> RedirectResponse:
    async def action(tenant, form, service, actor, note):
        _require_confirm(form)
        phone = form.get("phone", "")
        removed = await service.purge_contact(tenant.id, phone, actor=actor, note=note)
        return _purge_summary(phone, removed)

    return await _handle(request, action)


@router.post("/admin/context/logout", include_in_schema=False)
async def admin_context_logout() -> RedirectResponse:
    response = RedirectResponse(url="/admin/context", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response
