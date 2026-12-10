"""The shop page: buy a number, wire it, verify it, and show what is left.

Every action here is a Telnyx call wrapped so the operator sees the provider's
own words. Buying spends money, so it is the only action that needs a
confirmation naming the exact quoted amount, and it refuses when that amount no
longer matches a fresh quote.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from app.admin.setup import checklist
from app.api.routes.admin_context import (
    CSS,
    SECURITY_HEADERS,
    _client,
    _csrf_ok,
    _e,
    _form,
    _rate_ok,
    _same_origin,
    _session,
)
from app.core.phone import normalize_e164
from app.telephony import provisioning

logger = logging.getLogger(__name__)
router = APIRouter()

WRITE_LIMIT = 20
QUOTE_TTL_SECONDS = 600
# (tenant, number) -> (quoted amount, when). A quote older than the TTL cannot
# authorise a purchase; the page must search again so the price is current.
_QUOTES: dict[tuple[str, str], tuple[str, float]] = {}


def _page(body: str, *, title: str = "Shop setup") -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>{CSS}</style></head>
<body>{body}</body></html>"""


def _setup_store(request: Request) -> Any:
    store = getattr(request.app.state, "setup_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Shop setup store is not configured")
    return store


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
        return f'<div class="banner">{_e(success or "Done.")}</div>'
    return f'<div class="banner err">Telnyx said: {_e(result.message)}</div>'


def _steps_html(rows: list[dict[str, Any]]) -> str:
    items = []
    for row in rows:
        mark = "done" if row["done"] else ("manual" if row["manual"] else "todo")
        label = "done" if row["done"] else ("the shop does this" if row["manual"] else "not done")
        detail = f'<br><span class="muted">{_e(row["detail"])}</span>' if row["detail"] else ""
        who = (
            f'<br><span class="muted">{_e(row["actor"])} {_e(row["at"][:16])}</span>'
            if row["actor"]
            else ""
        )
        items.append(
            f'<li data-state="{mark}"><strong>{_e(row["label"])}</strong> &middot; '
            f"{label}{detail}{who}</li>"
        )
    return f"<ul>{''.join(items)}</ul>"


async def _shop_page(
    request: Request,
    tenant_id: str,
    *,
    result: provisioning.Result | None = None,
    success: str = "",
    choices: list[dict[str, str]] | None = None,
    message: str = "",
) -> HTMLResponse:
    _token, csrf = _session(request)
    tenant = await _tenant(request, tenant_id)
    setup = await _setup_store(request).load(tenant.id)
    rows = checklist(setup)
    numbers = ""
    if choices is not None:
        if not choices:
            numbers = '<p class="muted">No numbers came back for that search.</p>'
        for choice in choices:
            numbers += (
                f'<div class="card"><strong>{_e(choice["number"])}</strong>'
                f'<br>{_e(choice["place"])}'
                f'<br>Now: {_e(choice["upfront"])} &middot; Monthly: {_e(choice["monthly"])}'
                f"<form method='post' action='/admin/shops/{_e(tenant.id)}/buy'>"
                f"<input type='hidden' name='csrf' value='{_e(csrf)}'>"
                f"<input type='hidden' name='number' value='{_e(choice['number'])}'>"
                f"<input type='hidden' name='quoted' value='{_e(choice['upfront'])}'>"
                f"<p><label class='muted'>Type the amount you are approving, exactly "
                f"as quoted ({_e(choice['upfront'])})</label>"
                "<input type='text' name='confirm_amount' maxlength='40' "
                "placeholder='1.00 USD'></p>"
                "<button type='submit'>Buy this number</button></form></div>"
            )
    body = f"""<h1>{_e(tenant.business.name)}</h1>
<p class="muted"><a href="/admin/shops">All shops</a> &middot;
<a href="/admin/context?tenant_id={_e(tenant.id)}">Context form</a></p>
{_banner(result, success)}
{f'<div class="banner err">{_e(message)}</div>' if message else ''}
<div class="card"><h2>Setup checklist</h2>{_steps_html(rows)}
<p class="muted">Forwarding is the one step that stays with the shop: their phone
system has to point at the new number, and no API can do that for them.</p></div>
<div class="card"><h2>Buy a number</h2>
<form method="get" action="/admin/shops/{_e(tenant.id)}">
<p><label class="muted">Area code</label>
<input type="text" name="area_code" maxlength="3" value="">
<button type="submit">Search numbers</button></p></form>
<p class="muted">Searching is free. Nothing is bought until you type the amount and
confirm it.</p>{numbers}</div>
<div class="card"><h2>Wire this shop</h2>
<form method="post" action="/admin/shops/{_e(tenant.id)}/wire">
<input type="hidden" name="csrf" value="{_e(csrf)}">
<button type="submit">Attach the voice connection, set the profile and wire the
webhook</button></form>
<p class="muted">Number on file: {_e(tenant.owner_sms.number or "none")} &middot;
profile: {_e(tenant.owner_sms.messaging_profile_id or "none")}</p></div>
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
status; it cannot speed it up.</p></div>"""
    return HTMLResponse(_page(body), headers=dict(SECURITY_HEADERS))


def _guard(request: Request, token: str, form: dict[str, str]) -> None:
    if not _rate_ok(f"write:{_client(request)}", WRITE_LIMIT):
        raise HTTPException(status_code=429, detail="Too many edits; wait a minute")
    if not form.get("csrf") or not _csrf_ok(token, form["csrf"]):
        raise HTTPException(status_code=403, detail="Stale or missing form token")
    _same_origin(request)


@router.get("/admin/shops/{tenant_id}", include_in_schema=False)
async def shop_setup_page(
    request: Request, tenant_id: str, area_code: str = ""
) -> HTMLResponse:
    _session(request)
    choices = None
    if area_code:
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
            _QUOTES[(tenant_id, choice["number"])] = (choice["upfront"], now)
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
    quoted, at = _QUOTES.get((tenant.id, number), ("", 0.0))
    if not quoted or time.monotonic() - at > QUOTE_TTL_SECONDS:
        return await _shop_page(
            request,
            tenant.id,
            message="That price is no longer current. Search again and confirm the "
            "amount shown.",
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
    result = await provisioning.buy_number(_api_key(request), number)
    if result.ok:
        _QUOTES.pop((tenant.id, number), None)
        await _setup_store(request).record(
            tenant.id,
            "number_bought",
            "done",
            detail=f"{number} ({quoted})",
            actor="admin",
        )
        return await _shop_page(
            request, tenant.id, result=result, success=f"Ordered {number}."
        )
    return await _shop_page(request, tenant.id, result=result)


@router.post("/admin/shops/{tenant_id}/wire", include_in_schema=False)
async def wire_shop(request: Request, tenant_id: str) -> Response:
    token, _csrf_value = _session(request)
    form = await _form(request)
    _guard(request, token, form)
    tenant = await _tenant(request, tenant_id)
    settings = request.app.state.settings
    key = _api_key(request)
    store = _setup_store(request)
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
        await store.record(
            tenant.id, "connection_attached", "failed", detail=voice.message, actor="admin"
        )
        return await _shop_page(request, tenant.id, result=voice)
    await store.record(tenant.id, "connection_attached", "done", actor="admin")
    messaging = await provisioning.set_messaging_profile(key, number_id, profile)
    if not messaging.ok:
        await store.record(
            tenant.id, "profile_set", "failed", detail=messaging.message, actor="admin"
        )
        return await _shop_page(request, tenant.id, result=messaging)
    await store.record(tenant.id, "profile_set", "done", actor="admin")
    webhook = await provisioning.set_profile_webhook(
        key, profile, f"{base}/webhooks/unified-sms"
    )
    if not webhook.ok:
        await store.record(
            tenant.id, "webhook_wired", "failed", detail=webhook.message, actor="admin"
        )
        return await _shop_page(request, tenant.id, result=webhook)
    await store.record(tenant.id, "webhook_wired", "done", actor="admin")
    return await _shop_page(
        request, tenant.id, result=webhook, success="Number wired and webhook set."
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
    store = _setup_store(request)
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
    await store.record(
        tenant.id,
        "verification_filed",
        status if result.ok else "failed",
        detail=result.message or f"request {result.data.get('id', '')}".strip(),
        actor="admin",
    )
    return await _shop_page(
        request,
        tenant.id,
        result=result,
        success=f"Verification filed, Telnyx status: {status}.",
    )
