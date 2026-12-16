"""Texts on the shared number that no shop could be given, and assigning them.

Nothing here is answered automatically. A person picks the shop, the text joins
that shop's memory, and the sender becomes that shop's client so the next text
from the same number routes on its own.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.admin.ui import admin_shell
from app.admin.ui import banner as ui_banner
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
from app.sms_inbox import AMBIGUOUS, UNASSIGNED

logger = logging.getLogger(__name__)
router = APIRouter()

READ_LIMIT = 60
WRITE_LIMIT = 20
OPEN = (UNASSIGNED, AMBIGUOUS)


def _page(body: str, title: str = "Texts with no shop") -> str:
    return admin_shell(title, body, active="queue")


def _inbox(request: Request) -> Any:
    inbox = getattr(request.app.state, "sms_inbox", None)
    if inbox is None:
        raise HTTPException(status_code=503, detail="The shared-number inbox is not configured")
    return inbox


def _shop_names(tenants: list[Any]) -> dict[str, str]:
    return {tenant.id: tenant.business.name for tenant in tenants}


def _row(item: Any, names: dict[str, str], csrf: str) -> str:
    if item.status == AMBIGUOUS:
        why = "This number is a client of: " + ", ".join(
            names.get(item_id, item_id) for item_id in item.candidates
        )
    else:
        why = "No shop knows this number"
    if item.owners:
        why += " (it is the owner number of " + ", ".join(
            names.get(item_id, item_id) for item_id in item.owners
        ) + ")"
    options = "".join(
        f'<option value="{_e(tenant_id)}">{_e(name)}</option>'
        for tenant_id, name in names.items()
    )
    return f"""<div class="card">
<p><strong>{_e(item.from_number)}</strong>
<span class="muted">&middot; {_e(item.received_at.strftime("%Y-%m-%d %H:%M UTC"))}
&middot; {_e(item.status)}</span></p>
<p>{_e(item.body)}</p>
<p class="muted">{_e(why)}</p>
<form method="post" action="/admin/inbox/assign" class="row">
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="item_id" value="{_e(item.id)}">
<select name="tenant_id" aria-label="Shop">{options}</select>
<button type="submit">Give to this shop</button>
</form>
</div>"""


def _render(
    request: Request,
    items: list[Any],
    tenants: list[Any],
    csrf: str,
    message: str = "",
    error: str = "",
) -> str:
    names = _shop_names(tenants)
    shared = getattr(request.app.state.settings, "sms_shared_number", None) or "not set"
    banner = ""
    if message:
        banner += ui_banner(message)
    if error:
        # Each message above already says what did and did not change; a fixed
        # "nothing was changed" contradicted the half-finished assign.
        banner += ui_banner(error, kind="err", next_step="Read the message above before retrying.")
    body = "".join(_row(item, names, csrf) for item in items)
    if not body:
        body = '<p class="muted">Nothing waiting.</p>'
    return _page(
        f"""<h1>Texts with no shop</h1>
{banner}
<p class="muted">Texts to the shared number <code>{_e(shared)}</code> that could not be
given to one shop. Nothing here has been answered. Giving one to a shop files the text
in that shop's memory and makes this number that shop's client, so the next text from it
routes on its own.</p>
{body}""",
        title="Texts with no shop",
    )


@router.get("/admin/inbox", include_in_schema=False)
async def admin_inbox_page(request: Request) -> HTMLResponse:
    _token, csrf = _session(request)
    if not _rate_ok(f"read:{_client(request)}", READ_LIMIT):
        raise HTTPException(status_code=429)
    inbox = getattr(request.app.state, "sms_inbox", None)
    if inbox is None:
        return HTMLResponse(
            _page(
                "<h1>Texts with no shop</h1>"
                "<p class='muted'>Texts to the shared number are switched off on this "
                "deployment, so there is nothing to sort here. This page fills up once "
                "UNIFIED_SMS_ENABLED is on.</p>"
                "<p class='muted'><a href='/admin/shops'>Back to Shops</a></p>"
            ),
            headers=dict(SECURITY_HEADERS),
        )
    items = await inbox.list(statuses=OPEN, limit=50)
    tenants = await request.app.state.tenants.list_tenants()
    return HTMLResponse(
        _render(
            request,
            items,
            tenants,
            csrf,
            request.query_params.get("msg", ""),
            request.query_params.get("err", ""),
        ),
        headers=dict(SECURITY_HEADERS),
    )


def _fail(message: str) -> RedirectResponse:
    """A write that could not finish says so on the page, with what to do next."""
    return RedirectResponse(
        url="/admin/inbox?err=" + quote(message, safe=""), status_code=303
    )


@router.post("/admin/inbox/assign", include_in_schema=False)
async def admin_inbox_assign(request: Request) -> Response:
    token, _csrf_value = _session(request)
    if not _rate_ok(f"write:{_client(request)}", WRITE_LIMIT):
        raise HTTPException(status_code=429, detail="Too many edits; wait a minute")
    form = await _form(request)
    if not form.get("csrf") or not _csrf_ok(token, form["csrf"]):
        raise HTTPException(status_code=403, detail="Stale or missing form token")
    refuse_other_origins(request)
    inbox = _inbox(request)
    item_id = form.get("item_id", "")
    tenant_id = form.get("tenant_id", "")
    item = await inbox.get(item_id) if item_id else None
    if item is None:
        raise HTTPException(status_code=404, detail="That text is not waiting")
    tenants = await request.app.state.tenants.list_tenants()
    tenant = next((entry for entry in tenants if entry.id == tenant_id), None)
    if tenant is None:
        raise HTTPException(status_code=404, detail="No such shop")
    store = getattr(request.app.state, "unified_sms_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Contact memory is not configured")
    # Make the sender a client of this shop, and file the text in its memory, so
    # this number routes here next time without anyone touching the inbox again.
    try:
        await store.upsert_contact(tenant.id, item.from_number, "customer")
    except Exception as exc:
        logger.warning("inbox assign could not save the contact (%s)", type(exc).__name__)
        return _fail(
            "That number could not be saved as a client just now. Nothing was changed. "
            "Try again in a minute."
        )
    await store.add_event(
        tenant.id,
        item.from_number,
        f"inbox:{item.id}",
        "message",
        "sms",
        {
            "direction": "inbound",
            "from": item.from_number,
            "text": item.body,
            "assigned_from_inbox": True,
        },
        item.received_at,
    )
    try:
        await inbox.assign(item.id, tenant.id)
    except Exception as exc:
        logger.warning("inbox assign could not move the text (%s)", type(exc).__name__)
        # The contact row above is already saved, so the number now routes to
        # that shop. Saying "nothing was changed" would be a wrong statement to
        # the operator: the text is still waiting, the routing has moved.
        return _fail(
            "That number is now saved as a client of that shop, but the text is still "
            "waiting here. Try again in a minute."
        )
    logger.info("inbox text %s assigned to shop %s", item.id, tenant.id)
    return RedirectResponse(
        url=f"/admin/inbox?msg={tenant.business.name}+now+owns+that+number",
        status_code=303,
        headers=dict(SECURITY_HEADERS),
    )
