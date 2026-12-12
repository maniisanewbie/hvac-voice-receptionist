"""Add a shop: the admin page writes a real shop record.

Phase 2 of the admin plan. A shop added here runs beside the existing one on the
same app: its own number, its own owner number, its own context form, clients,
jobs and call log. There is no signup, no pricing and no billing here.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from app.admin.ui import admin_shell
from app.api.routes.admin_context import (
    SECURITY_HEADERS,
    _client,
    _csrf,
    _csrf_ok,
    _e,
    _form,
    _rate_ok,
    _same_origin,
    _session,
)
from app.core.phone import normalize_e164
from app.tenants.models import Tenant
from app.voice.openai_live import greeting_discloses

logger = logging.getLogger(__name__)
router = APIRouter()

WRITE_LIMIT = 20
SLUG_RE = re.compile(r"[^a-z0-9]+")

# A new shop is a trial until someone says otherwise: without a cap, one added
# shop can burn minutes with nothing to stop it. These are the pilot numbers the
# shop offer already uses (two days, thirty minutes, five minutes a call).
DEFAULT_TRIAL_DAYS = "2"
DEFAULT_TRIAL_MINUTES = "30"
DEFAULT_TRIAL_CALL_MINUTES = "5"

FIELDS = (
    ("name", "Business name", "River City Heating & Air"),
    ("service_area", "Service area", "Round Rock and north Austin"),
    ("hours", "Hours", "Mon-Sat 8am-6pm, emergency line any time"),
    ("timezone", "Timezone", "America/Chicago"),
    ("services", "Services offered, comma separated", "AC repair, furnace repair"),
    (
        "greeting",
        "Greeting the assistant opens with",
        "Hi, you have reached River City Heating and Air.",
    ),
    ("shop_number", "The shop's phone number", "+15125550142"),
    ("owner_number", "The owner's own mobile", "+15125550199"),
    ("owner_email", "The owner's email for call alerts (optional)", "owner@shop.com"),
    (
        "instructions",
        "This shop's own instructions for the assistant (optional)",
        "We cover north Austin. Ask for the gate code on gated communities.",
    ),
    ("trial_days", "Trial length in days", DEFAULT_TRIAL_DAYS),
    ("trial_minutes", "Trial minutes in total", DEFAULT_TRIAL_MINUTES),
    ("trial_call_minutes", "Longest single call in the trial, minutes", DEFAULT_TRIAL_CALL_MINUTES),
    ("messaging_profile_id", "Telnyx messaging profile id (optional)", ""),
)



def _slug(name: str) -> str:
    return SLUG_RE.sub("-", name.strip().lower()).strip("-")[:61]


def _store(request: Request) -> Any:
    store = getattr(request.app.state, "tenant_store", None)
    if store is None:
        raise HTTPException(
            status_code=503,
            detail="Shops are configured from the server file on this deployment",
        )
    return store


def _no_store_page() -> HTMLResponse:
    """No shop store: say so instead of offering a form that cannot succeed."""
    body = _page(
        "<h1>Add a shop</h1>"
        "<p class='muted'>Shops are configured from the server file on this deployment, "
        "so this form cannot save anything yet. Nothing was changed.</p>"
        "<p class='muted'>Set the shop store, then this page will add shops. Until then "
        "<a href='/admin/shops'>the shops list</a> shows what the server file holds.</p>"
    )
    return HTMLResponse(body, status_code=200, headers=dict(SECURITY_HEADERS))


def _page(body: str, *, title: str = "Shops") -> str:
    return admin_shell(title, body, active="shops")


def _texts_cell(route: Any, allowed: bool) -> str:
    """What texting looks like for this shop, switch included."""
    if not route.enabled:
        return "texts off for this shop"
    if not allowed:
        return "texts off: the platform switch is off"
    return "texts on"


def _shop_rows(tenants: list[Tenant], *, sms_allowed: bool = True) -> str:
    rows = []
    for tenant in tenants:
        route = tenant.owner_sms
        # The shop name opens the shop. The memory editor is one link inside that
        # page, not the first thing a shop row does.
        voice = ", ".join(tenant.phone_numbers) or "no voice number"
        rows.append(
            f"""<tr>
<td data-label="Shop"><a href="/admin/shops/{_e(tenant.id)}">
{_e(tenant.business.name)}</a>
<br><span class="muted"><code>{_e(tenant.id)}</code></span></td>
<td data-label="Numbers" class="muted">{_e(voice)}
<br>texts from {_e(route.number or "no texting number")}
<br>owner {_e(route.owner_number or "not set")}</td>
<td data-label="Texts" class="muted">{_texts_cell(route, sms_allowed)}</td>
</tr>"""
        )
    if not rows:
        rows.append('<tr><td colspan="3" class="muted">No shops yet.</td></tr>')
    return "".join(rows)


def _form_page(values: dict[str, str], csrf: str, error: str = "") -> str:
    banner = f'<div class="banner err">{error}</div>' if error else ""
    inputs = []
    for key, label, placeholder in FIELDS:
        value = _e(values.get(key, ""))
        inputs.append(
            f"""<p><label class="muted" for="f-{key}">{label}</label>
<input id="f-{key}" type="text" name="{key}" value="{value}"
 placeholder="{placeholder}" maxlength="500"></p>"""
        )
    return _page(
        f"""<h1>Add a shop</h1>
<p class="muted">A shop gets its own number, its own owner alerts and its own clients.
The tabs above move between the admin screens.</p>
{banner}
<div class="card"><form method="post" action="/admin/shops">
<input type="hidden" name="csrf" value="{csrf}">
{"".join(inputs)}
<button type="submit">Create shop</button>
</form>
<p class="muted">The shop id is made from the business name. The shop's phone number and
the owner's mobile must be in full international form, like +15125550142. Each shop needs
its own number and its own carrier verification before it can text anyone.</p></div>""",
        title="Add a shop",
    )


def _build(values: dict[str, str]) -> Tenant:
    name = values.get("name", "").strip()
    if not name:
        raise ValueError("A business name is required.")
    shop_number = normalize_e164(values.get("shop_number", "").strip())
    if shop_number is None:
        raise ValueError("The shop's phone number must be a full international number.")
    owner_number = normalize_e164(values.get("owner_number", "").strip())
    if owner_number is None:
        raise ValueError("The owner's mobile must be a full international number.")
    if owner_number == shop_number:
        raise ValueError("The owner's mobile cannot be the shop's own number.")
    services = [item.strip() for item in values.get("services", "").split(",") if item.strip()]
    greeting = values.get("greeting", "").strip()
    if greeting and not greeting_discloses(greeting):
        raise ValueError(
            "The greeting has to tell the caller they are speaking with the virtual "
            'assistant, or it will not be used. Add a line such as "this is Ava, the '
            'virtual assistant" and save again.'
        )
    owner_sms: dict[str, Any] = {
        "enabled": False,
        "number": shop_number,
        "owner_number": owner_number,
    }
    profile = values.get("messaging_profile_id", "").strip()
    if profile:
        owner_sms["messaging_profile_id"] = profile
    shop: dict[str, Any] = {
        "id": _slug(name),
        "mode": "product",
        "business": {
            "name": name,
            "service_area": values.get("service_area", "").strip(),
            "hours": values.get("hours", "").strip(),
            "timezone": values.get("timezone", "").strip() or "America/Chicago",
            "services": services,
        },
        "greeting": greeting,
        "phone_numbers": [shop_number],
        "owner_sms": owner_sms,
        # Every new shop hears about its own calls from day one. Texting stays
        # off until the carrier approves it, so the email is the route that
        # actually works, and the emergency route is armed for when it does.
        "emergency_alerts": {"enabled": True, "default_to": owner_number},
    }
    instructions = values.get("instructions", "").strip()
    if instructions:
        shop["instructions"] = instructions
    owner_email = values.get("owner_email", "").strip().lower()
    if owner_email:
        shop["owner_email"] = {"enabled": True, "address": owner_email}
    days = _number(values.get("trial_days"), DEFAULT_TRIAL_DAYS, "trial days", 1, 90)
    minutes = _number(values.get("trial_minutes"), DEFAULT_TRIAL_MINUTES, "trial minutes", 1, 10000)
    per_call = _number(
        values.get("trial_call_minutes"), DEFAULT_TRIAL_CALL_MINUTES, "minutes per call", 1, 120
    )
    started = datetime.now(UTC)
    shop["trial"] = {
        "started_at": started.isoformat(),
        "ends_at": (started + timedelta(days=days)).isoformat(),
        "max_minutes": minutes,
        "max_call_seconds": per_call * 60,
    }
    return Tenant.model_validate(shop)


def _number(value: str | None, default: str, label: str, low: float, high: float) -> float:
    """A positive number from the form, or the default when it is left blank."""
    text = (value or "").strip() or default
    try:
        number = float(text)
    except ValueError as exc:
        raise ValueError(f"The {label} must be a number.") from exc
    if not low <= number <= high:
        raise ValueError(f"The {label} must be between {low:g} and {high:g}.")
    return number


@router.get("/admin/shops", include_in_schema=False)
async def admin_shops_page(request: Request) -> HTMLResponse:
    _session(request)
    tenants = await request.app.state.tenants.list_tenants()
    from app.core.sms_switch import sms_sending_allowed

    allowed = sms_sending_allowed(request.app.state.settings)
    add_shop = (
        '<p><a href="/admin/shops/new">Add a shop</a></p>'
        if getattr(request.app.state, "tenant_store", None) is not None
        else '<p class="muted">Shops are configured from the server file on this '
        "deployment, so they cannot be added here.</p>"
    )
    inbox = getattr(request.app.state, "sms_inbox", None)
    waiting = await inbox.open_count() if inbox is not None else 0
    inbox_link = (
        f'&middot; <a href="/admin/inbox">Texts with no shop ({waiting})</a>'
        if inbox is not None
        else ""
    )
    body = f"""<h1>Shops</h1>
<p class="muted"><a href="/admin/context">Memory admin</a> {inbox_link}</p>
<div class="card"><table>
<tr><th>Shop</th><th>Numbers</th><th>Texts</th></tr>
{_shop_rows(tenants, sms_allowed=allowed)}</table>
<p class="muted">Adding a shop gives it its own number, owner number, context, clients and
jobs. It still needs its own carrier verification before it can text anyone.</p>
{add_shop}</div>"""
    return HTMLResponse(_page(body), headers=dict(SECURITY_HEADERS))


@router.get("/admin/shops/new", include_in_schema=False)
async def admin_shops_new(request: Request) -> HTMLResponse:
    _token, csrf = _session(request)
    if getattr(request.app.state, "tenant_store", None) is None:
        return _no_store_page()
    return HTMLResponse(_form_page({}, csrf), headers=dict(SECURITY_HEADERS))


@router.post("/admin/shops", include_in_schema=False)
async def admin_shops_create(request: Request) -> Response:
    token, _csrf_value = _session(request)
    if not _rate_ok(f"write:{_client(request)}", WRITE_LIMIT):
        raise HTTPException(status_code=429, detail="Too many edits; wait a minute")
    form = await _form(request)
    if not form.get("csrf") or not _csrf_ok(token, form["csrf"]):
        raise HTTPException(status_code=403, detail="Stale or missing form token")
    _same_origin(request)
    if getattr(request.app.state, "tenant_store", None) is None:
        return _no_store_page()
    store = _store(request)
    try:
        tenant = _build(form)
    except ValidationError as exc:
        detail = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
            for err in exc.errors(include_url=False, include_input=False)
        )
        return HTMLResponse(
            _form_page(form, _csrf(token), f"That shop could not be saved: {detail}"),
            status_code=400,
            headers=dict(SECURITY_HEADERS),
        )
    except ValueError as exc:
        return HTMLResponse(
            _form_page(form, _csrf(token), str(exc)),
            status_code=400,
            headers=dict(SECURITY_HEADERS),
        )
    tenants = await request.app.state.tenants.list_tenants()
    existing = next((item for item in tenants if item.id == tenant.id), None)
    if existing is not None:
        return HTMLResponse(
            _form_page(
                form,
                _csrf(token),
                f'A shop named "{existing.business.name}" already exists. '
                "Open it from All shops, or add this one under a different name.",
            ),
            status_code=400,
            headers=dict(SECURITY_HEADERS),
        )
    for other in tenants:
        taken = set(other.phone_numbers)
        if other.owner_sms.number:
            taken.add(other.owner_sms.number)
        if other.owner_sms.owner_number:
            taken.add(other.owner_sms.owner_number)
        clash = taken & {tenant.phone_numbers[0], tenant.owner_sms.owner_number or ""}
        if clash:
            number = sorted(clash)[0]
            return HTMLResponse(
                _form_page(
                    form,
                    _csrf(token),
                    f"{number} is already used by the shop {other.business.name}.",
                ),
                status_code=400,
                headers=dict(SECURITY_HEADERS),
            )
    await store.upsert(tenant.model_dump(mode="json"))
    refresh = getattr(request.app.state.tenants, "refresh", None)
    if refresh is not None:
        await refresh()
    logger.info("shop created: %s", tenant.id)
    return RedirectResponse(
        url=f"/admin/shops/{tenant.id}",
        status_code=303,
        headers=dict(SECURITY_HEADERS),
    )
