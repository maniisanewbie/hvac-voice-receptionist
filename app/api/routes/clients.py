"""Separate client passwords, sessions and server-side report isolation."""

import asyncio
from datetime import UTC, datetime, timedelta
from html import escape
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.api.routes.dashboard import _read_models, _render
from app.owner_auth import OwnerSessions, verify_password
from app.reporting.report import CallReport

router = APIRouter()
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
    ),
}


def auth_store(request):
    if not hasattr(request.app.state, "client_sessions"):
        request.app.state.client_sessions = OwnerSessions()
        request.app.state.client_login_slots = asyncio.Semaphore(4)
    return request.app.state.client_sessions


async def configured_tenant(request, tenant_id):
    registry = getattr(request.app.state, "tenants", None)
    if registry is None:
        raise HTTPException(404)
    tenant = await registry.get(tenant_id)
    if tenant is None or not tenant.enabled or tenant.dashboard_password_hash is None:
        raise HTTPException(404)
    return tenant


def cookie_name(tenant):
    return "client_owner_" + tenant.id


def provided_token(request, tenant):
    authorization = request.headers.get("authorization")
    if authorization is not None:
        return authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    return request.cookies.get(cookie_name(tenant), "")


def credential_key(request, tenant):
    generation = getattr(request.app.state.tenants, "session_generation", "")
    return tenant.dashboard_password_hash.get_secret_value() + ":" + generation


def require_session(request, tenant):
    if not auth_store(request).valid(
        provided_token(request, tenant),
        tenant.id,
        credential_key(request, tenant),
    ):
        raise HTTPException(403)


def same_origin(request):
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc:
            raise HTTPException(403)


@router.get("/client/{tenant_id}/login", include_in_schema=False)
async def login_page(request: Request, tenant_id: str):
    tenant = await configured_tenant(request, tenant_id)
    # A validated tenant id contains only lower-case letters, digits and hyphens.
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Client login</title>
<style>body{{font:16px system-ui,sans-serif;max-width:26rem;margin:3rem auto;
padding:1rem;line-height:1.5}}
input,button{{font:inherit;box-sizing:border-box;width:100%;padding:.7rem;margin:.4rem 0}}
small{{color:#555}}</style><h1>Client dashboard</h1><p>Shop: {tenant.id}</p>
<form method="post" action="/client/{tenant.id}/login">
<label>Password <input type="password" name="password" autocomplete="current-password"
 required maxlength="256"></label>
<button>Sign in</button></form><small>Your session shows this shop's calls only.</small></html>""",
        headers=HEADERS,
    )


@router.post("/client/{tenant_id}/login", include_in_schema=False)
async def login(request: Request, tenant_id: str):
    same_origin(request)
    tenant = await configured_tenant(request, tenant_id)
    store = auth_store(request)
    if not store.allow_login(tenant.id, request.client.host if request.client else "unknown"):
        raise HTTPException(429, headers={"Retry-After": "300"})
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4096:
            raise HTTPException(413)
    values = parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    passwords = [value for key, value in values if key == "password"]
    if len(passwords) != 1:
        raise HTTPException(403)
    encoded = tenant.dashboard_password_hash.get_secret_value()
    async with request.app.state.client_login_slots:
        valid = await asyncio.to_thread(verify_password, passwords[0], encoded)
    if not valid:
        raise HTTPException(403)
    # Re-read after hashing so a concurrent password rotation/disable wins.
    current = await configured_tenant(request, tenant_id)
    if current.dashboard_password_hash.get_secret_value() != encoded:
        raise HTTPException(403)
    token = store.issue(tenant.id, credential_key(request, current))
    response = RedirectResponse(f"/client/{tenant.id}", status_code=303, headers=HEADERS)
    response.set_cookie(
        cookie_name(tenant),
        token,
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=store.ttl,
        path=f"/client/{tenant.id}",
    )
    response.delete_cookie("owner_token", path="/")
    return response


async def scoped_reports(request, tenant, limit):
    settings = request.app.state.settings
    if settings.call_state_database_url:
        from app.reporting.outbox import ReportOutbox

        try:
            async with asyncio.timeout(5):
                return await ReportOutbox(
                    settings.call_state_database_url.get_secret_value()
                ).recent_tenant_reports(tenant.id, limit)
        except Exception:
            raise HTTPException(503, detail="Persistent report store unavailable") from None
    path = settings.call_log_path
    if tenant.reporting is not None and tenant.reporting.type == "jsonl":
        path = tenant.reporting.path
    calls, _ = await asyncio.to_thread(_read_models, path, CallReport.model_validate_json)
    return [call.model_dump(mode="json") for call in calls if call.tenant_id == tenant.id][-limit:][
        ::-1
    ]


@router.get("/client/{tenant_id}", include_in_schema=False)
async def dashboard(request: Request, tenant_id: str):
    tenant = await configured_tenant(request, tenant_id)
    require_session(request, tenant)
    calls = [CallReport.model_validate(item) for item in await scoped_reports(request, tenant, 50)]
    tenant = await configured_tenant(request, tenant_id)
    require_session(request, tenant)
    # _render expects chronological records. No foreign records or aggregate counts enter it.
    return HTMLResponse(
        _render(
            list(reversed(calls)),
            [],
            0,
            client_tenant_id=tenant.id,
            client_requests_enabled=tenant.owner_sms.enabled,
        ),
        headers=HEADERS,
    )


@router.get("/client/{tenant_id}/requests", include_in_schema=False)
async def staff_requests(
    request: Request,
    tenant_id: str,
    search: str | None = Query(default=None, max_length=80),
    limit: int = Query(default=50, ge=1, le=50),
    as_json: bool = False,
):
    tenant = await configured_tenant(request, tenant_id)
    require_session(request, tenant)
    settings = request.app.state.settings
    if not settings.call_state_database_url:
        raise HTTPException(503, detail="Persistent request store is not configured")
    from app.owner_sms_store import OwnerSmsStore

    end = datetime.now(UTC)
    try:
        async with asyncio.timeout(5):
            count, rows = await OwnerSmsStore(
                settings.call_state_database_url.get_secret_value()
            ).requests(tenant, end - timedelta(days=28), end, search, limit=limit)
    except Exception:
        raise HTTPException(503, detail="Persistent request store unavailable") from None
    tenant = await configured_tenant(request, tenant_id)
    require_session(request, tenant)
    data = [
        {"id": identity, "details": details, "status": status} for identity, details, status in rows
    ]
    if as_json:
        return JSONResponse({"count": count, "window_days": 28, "requests": data}, headers=HEADERS)
    cards = []
    for item in data:
        shown = dict(item["details"])
        try:
            shown["recorded_at"] = (
                datetime.fromisoformat(shown["recorded_at"])
                .astimezone(ZoneInfo(tenant.business.timezone))
                .strftime("%b %d, %Y %I:%M %p %Z")
            )
        except (ValueError, KeyError, TypeError):
            shown["recorded_at"] = "unavailable, check the source record"
        if shown.get("kind"):
            shown["kind"] = str(shown["kind"]).replace("_", " ")
        fields = "".join(
            f"<div><strong>{escape(label)}:</strong> "
            f"{escape(str(shown.get(key) or 'not given'))}</div>"
            for key, label in (
                ("kind", "Request type"),
                ("recorded_at", "Recorded at, shop local"),
                ("contact_name", "Customer"),
                ("callback_phone", "Callback, unverified"),
                ("service_address", "Service address"),
                ("description", "Requested work/items"),
                ("preferred_window", "Requested window, as given"),
            )
        )
        cards.append(
            f"<li class='card'><strong>{escape(item['id'][:8])}</strong> "
            f"{escape(str(item['status']).replace('_', ' '))}{fields}</li>"
        )
    content = (
        f"<h2>Staff requests, last 28 days ({count})</h2>"
        "<p>Stored requests and call-booking records, not live availability or proof of purchase. "
        "SMS requests need staff action. Requested times are the owner's/caller's words. "
        "Check their recorded date and confirm details before acting.</p>"
        f"<p>Shop timezone: {escape(tenant.business.timezone)}. "
        f"Showing latest {len(rows)} matches. "
        "Search a name, phone, address or work description to narrow the full 28-day history.</p>"
        "<form method='get'><label>Search "
        f"<input name='search' maxlength='80' value='{escape(search or '', quote=True)}'>"
        "</label> <button>Search</button></form>"
        f"<ul class='list'>{''.join(cards)}</ul>"
        f"<p><a href='/client/{tenant.id}'>Back to calls</a></p>"
    )
    return HTMLResponse(
        _render([], [], 0, client_tenant_id=tenant.id, content_html=content), headers=HEADERS
    )


@router.get("/client/{tenant_id}/reports", include_in_schema=False)
async def reports(request: Request, tenant_id: str, limit: int = Query(default=20, ge=1, le=50)):
    tenant = await configured_tenant(request, tenant_id)
    require_session(request, tenant)
    data = await scoped_reports(request, tenant, limit)
    current = await configured_tenant(request, tenant_id)
    require_session(request, current)
    return JSONResponse({"reports": data}, headers=HEADERS)


@router.post("/client/{tenant_id}/logout", include_in_schema=False)
async def logout(request: Request, tenant_id: str):
    same_origin(request)
    tenant = await configured_tenant(request, tenant_id)
    auth_store(request).revoke(provided_token(request, tenant))
    response = RedirectResponse(f"/client/{tenant.id}/login", status_code=303, headers=HEADERS)
    response.delete_cookie(cookie_name(tenant), path=f"/client/{tenant.id}")
    return response
