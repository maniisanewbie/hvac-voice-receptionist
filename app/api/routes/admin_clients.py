"""Clients: every number this shop has talked to, with what we know and what it costs.

The shop's own customers, not the platform's. One row per number, with the facts
the assistant remembered, whether the number opted out, how many jobs are open,
and the last time anything happened. Every row is a link into the memory editor
so the operator can fix a wrong fact without hunting for it.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from app.admin.ui import admin_shell, banner
from app.api.routes.admin_context import (
    SECURITY_HEADERS,
    _client,
    _e,
    _rate_ok,
    _session,
)

logger = logging.getLogger(__name__)
router = APIRouter()

READ_LIMIT = 60
# The contact store refuses anything above 100; asking for more is a failed read.
MAX_ROWS = 100
OPEN_STATUSES = {"pending_staff_review", "confirmed"}


async def _rows(request: Request, tenant_id: str) -> tuple[list[dict[str, Any]], str]:
    """One row per contact, plus a sentence when something could not be read."""
    store = getattr(request.app.state, "unified_sms_store", None)
    if store is None:
        return [], "The customer memory is not configured on this deployment."
    try:
        contacts = await store.contacts(tenant_id, limit=MAX_ROWS)
    except Exception as exc:
        logger.warning("Client list unavailable (%s)", type(exc).__name__)
        return [], "The customer memory did not answer just now. Nothing was changed."
    open_jobs: dict[str, int] = {}
    try:
        for job in await store.requests(tenant_id, limit=100):
            if job.status in OPEN_STATUSES:
                open_jobs[job.phone] = open_jobs.get(job.phone, 0) + 1
    except Exception:
        open_jobs = {}
    rows = []
    for contact in contacts:
        facts = contact.facts or {}
        name = facts.get("name") or facts.get("caller_name") or ""
        rows.append(
            {
                "phone": contact.phone,
                "name": name,
                "facts": len(facts),
                "opted_out": contact.opted_out,
                "open_jobs": open_jobs.get(contact.phone, 0),
                "updated": contact.updated_at,
            }
        )
    rows.sort(key=lambda row: (row["open_jobs"] == 0, -row["updated"].timestamp()))
    return rows, ""


def _table(rows: list[dict[str, Any]], tenant_id: str) -> str:
    if not rows:
        return (
            '<p class="muted">No customers yet. A number appears here the first time it '
            "texts the shop or a call ends with a callback number.</p>"
        )
    body = "".join(
        f"""<tr>
<td data-label="Customer"><strong>{_e(row["name"] or "no name yet")}</strong>
<br><span class="muted"><code>{_e(row["phone"])}</code></span></td>
<td data-label="Last activity">{_e(row["updated"].strftime("%d %b, %I:%M %p UTC"))}</td>
<td data-label="Open jobs">{row["open_jobs"] or "none"}</td>
<td data-label="Remembered">{row["facts"]} fact{"s" if row["facts"] != 1 else ""}</td>
<td data-label="Texts">{"opted out" if row["opted_out"] else "allowed"}</td>
<td class="act"><a href="/admin/context?tenant_id={_e(tenant_id)}">Edit</a></td>
</tr>"""
        for row in rows
    )
    return (
        "<table><thead><tr><th>Customer</th><th>Last activity</th><th>Open jobs</th>"
        "<th>Remembered</th><th>Texts</th><th></th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


@router.get("/admin/clients", include_in_schema=False)
async def clients_page(request: Request, tenant_id: str = "") -> Response:
    """Retired: a client list is part of one shop's record, not its own page."""
    _session(request)
    if tenant_id:
        return RedirectResponse(f"/admin/shops/{tenant_id}", status_code=307)
    return RedirectResponse("/admin/shops", status_code=307)
    if not _rate_ok(f"read:{_client(request)}", READ_LIMIT):
        raise HTTPException(status_code=429)
    tenants = await request.app.state.tenants.list_tenants()
    if not tenants:
        raise HTTPException(status_code=404, detail="No shops configured")
    chosen = next((item for item in tenants if item.id == tenant_id), tenants[0])
    rows, problem = await _rows(request, chosen.id)
    options = "".join(
        f'<option value="{_e(item.id)}"{" selected" if item.id == chosen.id else ""}>'
        f"{_e(item.business.name)}</option>"
        for item in tenants
    )
    switcher = (
        f'<form method="get" action="/admin/clients" class="row">'
        f'<label for="tenant_id">Shop</label>'
        f'<select id="tenant_id" name="tenant_id">{options}</select>'
        f"<button type=\"submit\">Show</button></form>"
        if len(tenants) > 1
        else ""
    )
    problem_banner = banner(
        problem,
        kind="err",
        next_step="The rest of the admin still works; try again in a minute.",
    )
    body = f"""<h1>Clients</h1>
<p class="muted">Every number {_e(chosen.business.name)} has talked to, with what the
assistant remembered and whether the number still accepts texts.</p>
{switcher}
{problem_banner if problem else _table(rows, chosen.id)}"""
    return HTMLResponse(
        admin_shell("Clients", body, active="shops", subtitle=chosen.id),
        headers=dict(SECURITY_HEADERS),
    )
