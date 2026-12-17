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
    CONFIRM_WORD,
    SECURITY_HEADERS,
    _client,
    _csrf,
    _csrf_ok,
    _e,
    _form,
    _rate_ok,
    _session,
    refuse_other_origins,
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
    ("shop_number", "The shop's phone number (calls ring here)", "+15125550142"),
    ("text_number", "The number texts arrive on (optional, blank uses the phone number)", ""),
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


def _state_cell(tenant: Tenant, now: datetime) -> str:
    """Whether this shop can actually answer a call, in words.

    "Enabled" is a config flag and reads as fine even when the shop has no
    number or its trial has ended, and either of those means a caller gets
    nothing useful. The row says the state a caller would meet.
    """
    if not tenant.enabled:
        return '<span class="pill off">disabled</span>'
    if not tenant.phone_numbers:
        return '<span class="pill off">enabled, no number</span>'
    if tenant.trial is not None and now >= tenant.trial.ends_at:
        return '<span class="pill off">enabled, trial ended</span>'
    return '<span class="pill on">answering calls</span>'


def _trial_cell(tenant: Tenant, now: datetime) -> str:
    """The trial in one phrase, so the list answers "is this shop live"."""
    trial = tenant.trial
    if trial is None:
        return "no trial set"
    if now >= trial.ends_at:
        return f"ended {trial.ends_at:%d %b %Y}"
    return f"{trial.max_minutes:g} min to {trial.ends_at:%d %b %Y}"


def _shop_rows(tenants: list[Tenant], *, now: datetime) -> str:
    """One row per shop: the front door is the shop list, so this is the panel.

    The setup checklist is deliberately absent: it is a manual tick list, not a
    live state, and a row of "not done" against a working shop reads as broken.
    """
    rows = []
    for tenant in tenants:
        number = ", ".join(tenant.phone_numbers) or "no number"
        enabled = _state_cell(tenant, now)
        rows.append(
            f"""<tr>
<td data-label="Shop"><a href="/admin/shops/{_e(tenant.id)}">
{_e(tenant.business.name)}</a>
<br><span class="muted"><code>{_e(tenant.id)}</code></span></td>
<td data-label="Number" class="muted">{_e(number)}</td>
<td data-label="State">{enabled}</td>
<td data-label="Trial" class="muted">{_e(_trial_cell(tenant, now))}</td>
<td><a href="/admin/shops/{_e(tenant.id)}#edit">Edit this shop</a></td>
</tr>"""
        )
    if not rows:
        rows.append('<tr><td colspan="5" class="muted">No shops yet.</td></tr>')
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
    raw_text = values.get("text_number", "").strip()
    if raw_text:
        text_number = normalize_e164(raw_text)
        if text_number is None:
            raise ValueError("The texting number must be a full international number.")
        if text_number == owner_number:
            raise ValueError("The owner's mobile cannot be the shop texting number.")
        if text_number != shop_number:
            owner_sms["text_number"] = text_number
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
    add_shop = (
        '<p><a class="tab on" href="/admin/shops/new">+ Add a shop</a></p>'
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
<p class="muted">Everything in this panel belongs to a shop. Open one to see its
calls, its queue and its money.</p>
{add_shop}
<div class="card"><table>
<thead><tr><th>Shop</th><th>Number</th><th>State</th><th>Trial</th><th>Edit</th></tr></thead>
<tbody>{_shop_rows(tenants, now=datetime.now(UTC))}</tbody></table>
<p class="muted">Adding a shop gives it its own number, owner number, context, clients and
jobs. It still needs its own carrier verification before it can text anyone.</p>
{inbox_link}</div>"""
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
    refuse_other_origins(request)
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
        if other.owner_sms.text_number:
            taken.add(other.owner_sms.text_number)
        if other.owner_sms.owner_number:
            taken.add(other.owner_sms.owner_number)
        clash = taken & {
            tenant.phone_numbers[0],
            tenant.owner_sms.owner_number or "",
            tenant.owner_sms.text_number or "",
        }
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



# ------------------------------------------------------------------ edit a shop
#
# A shop the deployment file describes can be edited without touching the file:
# the edit is stored as a row in the shop table, and the registry merges that row
# over the file's shop field by field. A field left blank keeps what the shop
# already had, because that is what the merge does with a value that carries no
# answer; the form says so rather than pretending a blank erases anything.

EDIT_FIELDS = (
    ("name", "Business name", "River City Heating & Air", "text"),
    ("service_area", "Service area", "Round Rock and north Austin", "text"),
    ("hours", "Hours", "Mon-Sat 8am-6pm, emergency line any time", "text"),
    ("timezone", "Timezone", "America/Chicago", "text"),
    ("services", "Services offered, comma separated", "AC repair, furnace repair", "text"),
    (
        "greeting",
        "Greeting the assistant opens with",
        "Hi, you have reached River City Heating and Air.",
        "text",
    ),
    (
        "instructions",
        "Prompt: how the assistant talks and what it must not do",
        "Warm, short sentences. Never quote a price.",
        "textarea",
    ),
    ("voice", "Voice", "cedar", "text"),
    ("shop_number", "The shop's phone number (calls ring here)", "+15125550142", "text"),
    (
        "text_number",
        "The number texts arrive on (blank means the phone number above)",
        "+18776900871",
        "text",
    ),
    ("owner_number", "The owner's own mobile", "+15125550199", "text"),
)

# Shown, never posted. Each of these either changes who answers a call, spends
# money, or is a secret: they stay with the deployment, and the form says so.
LOCKED_FIELDS = (
    "OpenAI API key",
    "OpenAI webhook secret",
    "Owns the shared line",
    "Enabled",
    "Trial",
    "Dashboard password",
)


def _values_of(tenant: Tenant) -> dict[str, str]:
    """The merged view of one shop, as the form shows it."""
    return {
        "name": tenant.business.name,
        "service_area": tenant.business.service_area,
        "hours": tenant.business.hours,
        "timezone": tenant.business.timezone,
        "services": ", ".join(tenant.business.services),
        "greeting": tenant.greeting,
        "instructions": tenant.instructions,
        "voice": tenant.voice or "",
        "shop_number": tenant.phone_numbers[0] if tenant.phone_numbers else "",
        "text_number": tenant.owner_sms.text_number or "",
        "owner_number": tenant.owner_sms.owner_number or "",
    }


def _locked_rows(tenant: Tenant) -> str:
    def set_or_unset(value: Any) -> str:
        return "set" if value else "not set"

    values = {
        "OpenAI API key": set_or_unset(tenant.openai_api_key),
        "OpenAI webhook secret": set_or_unset(tenant.openai_webhook_secret),
        "Owns the shared line": "yes" if tenant.owns_shared_line else "no",
        "Enabled": "yes" if tenant.enabled else "no",
        "Trial": (
            f"{tenant.trial.max_minutes:g} minutes, ends {tenant.trial.ends_at:%d %b %Y %H:%M} UTC"
            if tenant.trial is not None
            else "none"
        ),
        "Dashboard password": set_or_unset(tenant.dashboard_password_hash),
    }
    rows = "".join(
        f'<tr><td data-label="Setting">{_e(label)}</td>'
        f'<td data-label="Value" class="muted">{_e(values[label])}</td></tr>'
        for label in LOCKED_FIELDS
    )
    return (
        '<div class="card"><h2>Set at deploy time</h2>'
        f"<table>{rows}</table>"
        '<p class="muted">These are locked here on purpose. The keys are secrets, the '
        "line and the trial change who answers a call and what it costs, and the "
        "dashboard password is a hash. Change them with the deployment, not from this "
        "page.</p></div>"
    )


def _edit_card(
    tenant: Tenant,
    values: dict[str, str],
    csrf: str,
    *,
    error: str = "",
    can_delete: bool = False,
) -> str:
    """The edit form as a block, so the shop page can carry it inline."""
    banner = f'<div class="banner err">{error}</div>' if error else ""
    inputs = []
    for key, label, placeholder, kind in EDIT_FIELDS:
        value = _e(values.get(key, ""))
        if kind == "textarea":
            inputs.append(
                f'<p><label class="muted" for="f-{key}">{label}</label>'
                f'<textarea id="f-{key}" name="{key}" rows="6" maxlength="4000" '
                f'placeholder="{_e(placeholder)}">{value}</textarea></p>'
            )
            continue
        inputs.append(
            f"""<p><label class="muted" for="f-{key}">{label}</label>
<input id="f-{key}" type="text" name="{key}" value="{value}"
 placeholder="{placeholder}" maxlength="500"></p>"""
        )
    delete = (
        f'<div class="card"><h2>Delete this shop</h2>'
        f'<form method="post" action="/admin/shops/{_e(tenant.id)}/delete">'
        f'<input type="hidden" name="csrf" value="{csrf}">'
        f'<input type="text" name="confirm" placeholder="type {CONFIRM_WORD}" size="12"> '
        "<button type=\"submit\">Delete this shop</button></form>"
        '<p class="muted">This shop was added here, so deleting it removes it for good. '
        "Calls to its number stop reaching it as soon as the save lands.</p></div>"
        if can_delete
        else ""
    )
    return f"""<h2 id="edit">Edit this shop</h2>
<p class="muted">A blank field keeps what the shop already has; nothing here erases a
value.</p>
{banner}
<div class="card"><form method="post" action="/admin/shops/{_e(tenant.id)}">
<input type="hidden" name="csrf" value="{csrf}">
{"".join(inputs)}
<button type="submit">Save this shop</button>
</form>
<p class="muted">The shop's phone number and the owner's mobile must be in full
international form, like +15125550142. One number cannot sit on two shops.</p></div>
{_locked_rows(tenant)}
{delete}"""


def _edit_page(
    tenant: Tenant,
    values: dict[str, str],
    csrf: str,
    *,
    error: str = "",
    can_delete: bool = False,
) -> str:
    """The standalone editor, kept for a direct link."""
    return _page(
        f"<h1>Edit {_e(tenant.business.name)}</h1>"
        + _edit_card(
            tenant, values, csrf, error=error, can_delete=can_delete
        ),
        title="Edit a shop",
    )


def _duplicate_number(tenant_id: str, number: str, others: list[Tenant]) -> str | None:
    """The shop that already answers `number`, if any other shop does."""
    for other in others:
        if other.id == tenant_id:
            continue
        taken = set(other.phone_numbers)
        if other.owner_sms.number:
            taken.add(other.owner_sms.number)
        if other.owner_sms.text_number:
            taken.add(other.owner_sms.text_number)
        if other.owner_sms.owner_number:
            taken.add(other.owner_sms.owner_number)
        if number in taken:
            return other.business.name
    return None


def _edit_patch(tenant: Tenant, form: dict[str, str], others: list[Tenant]) -> dict[str, Any]:
    """Only the fields the form actually changed, ready for the store."""
    patch: dict[str, Any] = {}
    business: dict[str, Any] = {}

    name = form.get("name", "").strip()
    if not name:
        raise ValueError("A business name is required.")
    if name != tenant.business.name:
        business["name"] = name

    for key, current in (
        ("service_area", tenant.business.service_area),
        ("hours", tenant.business.hours),
        ("timezone", tenant.business.timezone),
        ("greeting", tenant.greeting),
        ("instructions", tenant.instructions),
    ):
        submitted = form.get(key, "").strip()
        if submitted and submitted != current:
            if key in ("greeting", "instructions"):
                patch[key] = submitted
            else:
                business[key] = submitted

    services = [item.strip() for item in form.get("services", "").split(",") if item.strip()]
    if services and list(tenant.business.services) != services:
        business["services"] = services

    voice = form.get("voice", "").strip()
    if voice and voice != (tenant.voice or ""):
        patch["voice"] = voice

    owner_sms: dict[str, Any] = {}
    raw_shop = form.get("shop_number", "").strip()
    if not raw_shop:
        raise ValueError("The shop's phone number is required; it cannot be blank.")
    shop_number = normalize_e164(raw_shop)
    if shop_number is None:
        raise ValueError("The shop's phone number must be a full international number.")
    current_shop = tenant.phone_numbers[0] if tenant.phone_numbers else ""
    if shop_number != current_shop:
        clash = _duplicate_number(tenant.id, shop_number, others)
        if clash is not None:
            raise ValueError(f"{shop_number} is already used by the shop {clash}.")
        patch["phone_numbers"] = [shop_number]
        # The texting number has always been the shop's own number; keep them in
        # step so a call and a text never land on different lines.
        if tenant.owner_sms.number != shop_number:
            owner_sms["number"] = shop_number

    raw_text = form.get("text_number", "").strip()
    if raw_text:
        text_number = normalize_e164(raw_text)
        if text_number is None:
            raise ValueError("The texting number must be a full international number.")
        if text_number != (tenant.owner_sms.text_number or ""):
            clash = _duplicate_number(tenant.id, text_number, others)
            if clash is not None:
                raise ValueError(f"{text_number} is already used by the shop {clash}.")
            if text_number == shop_number:
                raise ValueError(
                    "The texting number is the same as the phone number; leave it blank."
                )
            owner_sms["text_number"] = text_number

    raw_owner = form.get("owner_number", "").strip()
    if raw_owner:
        owner_number = normalize_e164(raw_owner)
        if owner_number is None:
            raise ValueError("The owner's mobile must be a full international number.")
        if owner_number == shop_number:
            raise ValueError("The owner's mobile cannot be the shop's own number.")
        if owner_number != (tenant.owner_sms.owner_number or ""):
            owner_sms["owner_number"] = owner_number
    if owner_sms:
        patch["owner_sms"] = owner_sms
    if business:
        patch["business"] = business
    return patch


@router.get("/admin/shops/{tenant_id}/edit", include_in_schema=False)
async def admin_shops_edit_page(request: Request, tenant_id: str) -> Response:
    _token, csrf = _session(request)
    if getattr(request.app.state, "tenant_store", None) is None:
        return _no_store_page()
    tenant = await request.app.state.tenants.get(tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404)
    from_file = await _from_deployment_file(request, tenant_id)
    body = _edit_page(
        tenant,
        _values_of(tenant),
        csrf,
        can_delete=not from_file,
    )
    return HTMLResponse(body, headers=dict(SECURITY_HEADERS))


async def _from_deployment_file(request: Request, tenant_id: str) -> bool:
    """Whether the deployment file, not the shop table, is where this shop lives."""
    checker = getattr(request.app.state.tenants, "in_deployment_file", None)
    if checker is None:
        return True
    return bool(await checker(tenant_id))


@router.post("/admin/shops/{tenant_id}", include_in_schema=False)
async def admin_shops_edit(request: Request, tenant_id: str) -> Response:
    token, _csrf_value = _session(request)
    if not _rate_ok(f"write:{_client(request)}", WRITE_LIMIT):
        raise HTTPException(status_code=429, detail="Too many edits; wait a minute")
    form = await _form(request)
    if not form.get("csrf") or not _csrf_ok(token, form["csrf"]):
        raise HTTPException(status_code=403, detail="Stale or missing form token")
    refuse_other_origins(request)
    if getattr(request.app.state, "tenant_store", None) is None:
        return _no_store_page()
    store = _store(request)
    tenants = await request.app.state.tenants.list_tenants()
    tenant = next((item for item in tenants if item.id == tenant_id), None)
    if tenant is None:
        raise HTTPException(status_code=404)
    try:
        patch = _edit_patch(tenant, form, tenants)
    except ValueError as exc:
        return HTMLResponse(
            _edit_page(
                tenant,
                {**_values_of(tenant), **_submitted(form)},
                _csrf(token),
                error=str(exc),
                can_delete=not await _from_deployment_file(request, tenant_id),
            ),
            status_code=400,
            headers=dict(SECURITY_HEADERS),
        )
    if patch:
        # Merge and validate exactly as the registry will, so a shop that could
        # not be loaded is refused here with the reason instead of silently
        # leaving the last good shop in service.
        from app.tenants.db_registry import merge_tenant

        try:
            merge_tenant(tenant, patch)
        except ValidationError as exc:
            detail = "; ".join(
                f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
                for err in exc.errors(include_url=False, include_input=False)
            )
            return HTMLResponse(
                _edit_page(
                    tenant,
                    {**_values_of(tenant), **_submitted(form)},
                    _csrf(token),
                    error=f"That change could not be saved: {detail}",
                    can_delete=not await _from_deployment_file(request, tenant_id),
                ),
                status_code=400,
                headers=dict(SECURITY_HEADERS),
            )
        await store.upsert({"id": tenant_id, **patch})
        refresh = getattr(request.app.state.tenants, "refresh", None)
        if refresh is not None:
            await refresh()
        logger.info("shop edited: %s", tenant_id)
    return RedirectResponse(
        url=f"/admin/shops/{tenant_id}", status_code=303, headers=dict(SECURITY_HEADERS)
    )


def _submitted(form: dict[str, str]) -> dict[str, str]:
    return {key: form.get(key, "") for key, _label, _placeholder, _kind in EDIT_FIELDS}


@router.post("/admin/shops/{tenant_id}/delete", include_in_schema=False)
async def admin_shops_delete(request: Request, tenant_id: str) -> Response:
    token, _csrf_value = _session(request)
    if not _rate_ok(f"write:{_client(request)}", WRITE_LIMIT):
        raise HTTPException(status_code=429, detail="Too many edits; wait a minute")
    form = await _form(request)
    if not form.get("csrf") or not _csrf_ok(token, form["csrf"]):
        raise HTTPException(status_code=403, detail="Stale or missing form token")
    refuse_other_origins(request)
    if getattr(request.app.state, "tenant_store", None) is None:
        return _no_store_page()
    store = _store(request)
    tenant = await request.app.state.tenants.get(tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404)
    if await _from_deployment_file(request, tenant_id):
        return HTMLResponse(
            _edit_page(
                tenant,
                _values_of(tenant),
                _csrf(token),
                error=(
                    "This shop comes from the deployment file, so it cannot be deleted "
                    "here. Deleting it means removing it from the deployment config."
                ),
            ),
            status_code=400,
            headers=dict(SECURITY_HEADERS),
        )
    if form.get("confirm", "").strip().upper() != CONFIRM_WORD:
        # Deleting a shop removes its numbers, trial and keys for good, and there
        # is no undo, so it takes the same typed word as every other delete here.
        return HTMLResponse(
            _edit_page(
                tenant,
                _values_of(tenant),
                _csrf(token),
                error=f"Type {CONFIRM_WORD} to confirm deleting this shop.",
                can_delete=True,
            ),
            status_code=400,
            headers=dict(SECURITY_HEADERS),
        )
    await store.delete(tenant_id)
    refresh = getattr(request.app.state.tenants, "refresh", None)
    if refresh is not None:
        await refresh()
    logger.info("shop deleted: %s", tenant_id)
    return RedirectResponse(url="/admin/shops", status_code=303, headers=dict(SECURITY_HEADERS))
