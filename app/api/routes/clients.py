"""Separate client passwords, sessions and server-side report isolation."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from html import escape
from urllib.parse import parse_qsl, quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app.admin.ui import banner as banner_with_next
from app.admin.ui import shell
from app.api.origin import request_hosts
from app.api.origin import same_origin as hostname_same_origin
from app.api.routes.admin_context import _client, _csrf, _csrf_ok, _form
from app.api.routes.dashboard import _read_models, _render
from app.owner_auth import OwnerSessions, verify_password
from app.reporting.report import CallReport
from app.unified_sms.customer_texts import day_text, outcome_text, window_text


def _words(value: str | None) -> str:
    """Delivery states in the owner's words, never a bare internal token."""
    if not value:
        return "unknown"
    text = value.replace("_", " ").strip().lower()
    if text in {"disabled", "sms off"}:
        return "texting off, nobody was texted"
    return text


def _client_key(request: Request) -> str:
    """Who is trying to log in. Behind the ingress the socket peer is the ingress."""
    return _client(request)

logger = logging.getLogger(__name__)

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
    """Refuse a cross-site post without refusing the shop's own sign-in.

    This compared the Origin against `request.url` (scheme and host). Behind a
    TLS-terminating proxy the app sees plain HTTP and a rewritten Host, so that
    comparison refused every real form post: the shop's own sign-in came back
    403 and the portal could not be used at all. The admin panel hit the same
    thing and stopped refusing on it (`app/api/routes/admin_context.py:120-140`).

    The check now matches the Origin's hostname against the hostnames the
    request arrived for, including `X-Forwarded-Host` (`app/api/origin.py`), and
    still refuses a foreign origin. The real protections are unchanged: the
    session cookie is SameSite=strict and every write carries a form token that
    is an HMAC of that session.
    """
    if not hostname_same_origin(request):
        logger.warning(
            "client portal refused a cross-site post: origin %s did not match hosts %s",
            request.headers.get("origin", ""),
            sorted(request_hosts(request)),
        )
        raise HTTPException(403)


def unified_agent(request):
    """The SMS agent, or None when the feature is off in this deployment."""
    settings = getattr(request.app.state, "settings", None)
    agent = getattr(request.app.state, "unified_sms_agent", None)
    if agent is None or not getattr(settings, "unified_sms_enabled", False):
        return None
    return agent


OPEN_JOB_STATUSES = ("pending_staff_review", "confirmed")
JOB_ACTIONS = {"accept": "confirmed", "decline": "declined", "cancel": "cancelled"}
# A job decision that changed nothing needs no separate customer-text note.
JOB_NOTHING_CHANGED = {
    "already_closed": "That job was already closed. Nothing changed.",
    "no_match": "No job matched that code. Nothing changed.",
}
JOB_DECISION_WORDS = {
    "accept": "accepted",
    "decline": "declined",
    "cancel": "cancelled",
}


def _job_banner(done: str, result: str, action: str) -> str:
    """Say the saved job decision first, then what is known about the customer text."""
    if not done or not result:
        return ""
    if result in JOB_NOTHING_CHANGED:
        sentence = JOB_NOTHING_CHANGED[result]
    else:
        word = JOB_DECISION_WORDS.get(action)
        sentence = f"Job {word}. " if word else "Job updated. "
        sentence += outcome_text(result)
    return (
        f"<p class='card'><strong>REQ {escape(done[:12])}</strong>: "
        f"{escape(sentence)}</p>"
    )


def _job_texts(job, events):
    """Outbound customer texts recorded against this job, oldest first."""
    rows = []
    for event in events:
        payload = event.payload or {}
        if event.kind != "message" or payload.get("direction") != "outbound":
            continue
        if payload.get("request_id") != job.request_id:
            continue
        rows.append(
            (
                event.occurred_at,
                str(payload.get("kind") or ""),
                str(payload.get("status") or ""),
                str(payload.get("reason") or ""),
                str(payload.get("text") or ""),
            )
        )
    return sorted(rows, key=lambda row: row[0])


def _job_card(tenant, job, events, token) -> str:
    zone = ZoneInfo(tenant.business.timezone)
    when = job.created_at.astimezone(zone).strftime("%b %d, %I:%M %p")
    booked = ""
    if job.booked_for is not None:
        booked = (
            f"<div><strong>Booked for:</strong> {escape(day_text(job.booked_for, tenant))}, "
            f"{escape(window_text(job.booked_for, tenant, job.booked_until))} shop time</div>"
        )
    told = _job_texts(job, events)
    if told:
        told_html = "".join(
            f"<div style='margin-top:.5rem' class='muted'>"
            f"{escape(moment.astimezone(zone).strftime('%b %d, %I:%M %p'))} "
            f"&middot; {escape(kind or 'text')} &middot; {escape(_words(status))}"
            f"{' &middot; ' + escape(_words(reason)) if reason and reason != status else ''}"
            f"</div>"
            f"<div class='told' style='white-space:pre-wrap'>{escape(text)}</div>"
            for moment, kind, status, reason, text in told
        )
    else:
        told_html = "<div class='muted'>No text recorded to this customer yet.</div>"
    buttons = ""
    if job.status in OPEN_JOB_STATUSES:
        def button(action: str, label: str) -> str:
            return (
                f"<form method='post' style='display:inline' "
                f"action='/client/{escape(tenant.id)}/jobs/{escape(job.ref)}/{action}'>"
                f"<input type='hidden' name='token' value='{escape(token, quote=True)}'>"
                f"<button>{label}</button></form> "
            )

        buttons = (
            (button("accept", "Accept job") if job.status == "pending_staff_review" else "")
            + button("decline", "Decline")
            + button("cancel", "Cancel")
        )
    return (
        f"<li class='card'><strong>REQ {escape(job.ref)}</strong> "
        f"&middot; {escape(job.status.replace('_', ' '))}"
        f"<div><strong>Customer:</strong> {escape(job.phone)}</div>"
        f"<div><strong>Asked for:</strong> "
        f"{escape(job.description).replace('; ', '<br>')}</div>"
        f"<div><strong>Recorded:</strong> {escape(when)} shop time</div>"
        f"{booked}"
        f"<div><strong>Told the customer</strong></div>{told_html}"
        f"<div>{buttons}</div></li>"
    )


async def _jobs_section(request, tenant, token) -> str:
    """Open jobs with their customer texts, plus the ten most recent closed ones."""
    agent = unified_agent(request)
    if agent is None:
        return ""
    try:
        async with asyncio.timeout(8):
            jobs = await agent.store.requests(tenant.id, limit=100)
            events = {}
            for job in jobs[:40]:
                if job.phone not in events:
                    events[job.phone] = await agent.store.timeline(
                        tenant.id, job.phone, limit=100
                    )
    except Exception:
        return (
            "<h2>Jobs and customer texts</h2>"
            "<p>Job list unavailable right now. Nothing was changed.</p>"
        )
    open_jobs = [job for job in jobs if job.status in OPEN_JOB_STATUSES]
    closed = [job for job in jobs if job.status not in OPEN_JOB_STATUSES][:10]
    cards = "".join(_job_card(tenant, job, events.get(job.phone, []), token) for job in open_jobs)
    closed_cards = "".join(
        _job_card(tenant, job, events.get(job.phone, []), token) for job in closed
    )
    return (
        f"<h2>Open jobs ({len(open_jobs)})</h2>"
        "<p>Accepting texts the customer the day and arrival window. Declining or cancelling "
        "texts them that the shop could not take it, with the shop number. Every text is "
        "subject to the shop's SMS switch, opt-outs, quiet hours and the daily cap, and each "
        "attempt is listed here with its result.</p>"
        f"<ul class='list'>{cards or '<li>No open jobs.</li>'}</ul>"
        f"<h2>Recently closed ({len(closed)})</h2>"
        f"<ul class='list'>{closed_cards or '<li>None.</li>'}</ul>"
    )


@router.get("/client/{tenant_id}/login", include_in_schema=False)
async def login_page(request: Request, tenant_id: str):
    tenant = await configured_tenant(request, tenant_id)
    return _login_response(tenant)


def _login_response(tenant, message: str = "", status: int = 200) -> HTMLResponse:
    note = banner_with_next(message, kind="err") if message else ""
    return HTMLResponse(
        shell(
            "Sign in",
            f"""<h1>Sign in</h1>
<p class="muted">Sign in to see calls and jobs for {escape(tenant.business.name)}.</p>
{note}
<form method="post" action="/client/{escape(tenant.id)}/login">
<label for="password">Password</label>
<input id="password" type="password" name="password" autocomplete="current-password"
 required maxlength="256">
<button class="primary" type="submit">Sign in</button></form>""",
            brand="ServiceRing shop",
            subtitle=tenant.business.name,
        ),
        status_code=status,
        headers={**HEADERS, **({"Retry-After": "300"} if status == 429 else {})},
    )


@router.post("/client/{tenant_id}/login", include_in_schema=False)
async def login(request: Request, tenant_id: str):
    same_origin(request)
    tenant = await configured_tenant(request, tenant_id)
    store = auth_store(request)
    if not store.allow_login(tenant.id, _client_key(request)):
        return _login_response(tenant, "Too many attempts. Wait five minutes and try again.", 429)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4096:
            raise HTTPException(413)
    values = parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    passwords = [value for key, value in values if key == "password"]
    if len(passwords) != 1:
        return _login_response(tenant, "That password did not match. Try again.", 403)
    encoded = tenant.dashboard_password_hash.get_secret_value()
    async with request.app.state.client_login_slots:
        valid = await asyncio.to_thread(verify_password, passwords[0], encoded)
    if not valid:
        return _login_response(tenant, "That password did not match. Try again.", 403)
    # Re-read after hashing so a concurrent password rotation/disable wins.
    current = await configured_tenant(request, tenant_id)
    if current.dashboard_password_hash.get_secret_value() != encoded:
        return _login_response(tenant, "That password did not match. Try again.", 403)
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
    end = datetime.now(UTC)
    count, rows, store_error = 0, [], ""
    if not settings.call_state_database_url:
        store_error = (
            "The 28-day request archive is not set up on this deployment, so only the jobs "
            "and texts below are shown."
        )
    else:
        from app.owner_sms_store import OwnerSmsStore

        try:
            async with asyncio.timeout(5):
                count, rows = await OwnerSmsStore(
                    settings.call_state_database_url.get_secret_value()
                ).requests(tenant, end - timedelta(days=28), end, search, limit=limit)
        except Exception:
            store_error = (
                "The request archive did not answer just now, so only the jobs and texts "
                "below are shown. Nothing was changed. Try again in a minute."
            )
    tenant = await configured_tenant(request, tenant_id)
    require_session(request, tenant)
    data = [
        {"id": identity, "details": details, "status": status} for identity, details, status in rows
    ]
    if as_json:
        return JSONResponse({"count": count, "window_days": 28, "requests": data}, headers=HEADERS)
    token = _csrf(provided_token(request, tenant))
    done = request.query_params.get("done") or ""
    result = request.query_params.get("result") or ""
    banner = _job_banner(done, result, request.query_params.get("action") or "")
    jobs_html = await _jobs_section(request, tenant, token)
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
    archive = (
        banner_with_next(store_error, next_step="The jobs below come from the live shop "
                          "inbox and are current.") if store_error else ""
    )
    # With no archive behind the page a count of zero would read as "no requests",
    # which is a different statement from "the archive is not set up".
    heading = (
        "Staff requests, last 28 days"
        if store_error
        else f"Staff requests, last 28 days ({count})"
    )
    shown = (
        "Nothing is listed from the archive; the jobs and texts below are current."
        if store_error
        else f"Showing latest {len(rows)} matches."
    )
    content = (
        f"{banner}"
        f"{archive}"
        f"<h2>{heading}</h2>"
        "<p>Stored requests and call-booking records, not live availability or proof of purchase. "
        "SMS requests need staff action. Requested times are the owner's/caller's words. "
        "Check their recorded date and confirm details before acting.</p>"
        f"<p>Shop timezone: {escape(tenant.business.timezone)}. "
        f"{shown} "
        "Search a name, phone, address or work description to narrow the full 28-day history.</p>"
        "<form method='get'><label>Search "
        f"<input name='search' maxlength='80' value='{escape(search or '', quote=True)}'>"
        "</label> <button>Search</button></form>"
        f"<ul class='list'>{''.join(cards)}</ul>"
        f"{jobs_html}"
    )
    return HTMLResponse(
        _render(
            [],
            [],
            0,
            client_tenant_id=tenant.id,
            content_html=content,
            lead=(
                "Every job and customer text this shop has, newest first. Recordings stay "
                "private: the shop's own alert text carries the link when a call needs a "
                "person."
            ),
        ),
        headers=HEADERS,
    )


@router.get("/client/{tenant_id}/reports", include_in_schema=False)
async def reports(request: Request, tenant_id: str, limit: int = Query(default=20, ge=1, le=50)):
    tenant = await configured_tenant(request, tenant_id)
    require_session(request, tenant)
    data = await scoped_reports(request, tenant, limit)
    current = await configured_tenant(request, tenant_id)
    require_session(request, current)
    return JSONResponse({"reports": data}, headers=HEADERS)


@router.post("/client/{tenant_id}/jobs/{ref}/{action}", include_in_schema=False)
async def change_job(request: Request, tenant_id: str, ref: str, action: str) -> Response:
    """Accept, decline or cancel one job from the admin, then text the customer once."""
    same_origin(request)
    tenant = await configured_tenant(request, tenant_id)
    require_session(request, tenant)
    agent = unified_agent(request)
    if agent is None or action not in JOB_ACTIONS:
        raise HTTPException(404)
    form = await _form(request)
    if not _csrf_ok(provided_token(request, tenant), form.get("token", "")):
        raise HTTPException(403)
    if not ref.replace("-", "").isalnum():
        raise HTTPException(404)
    _updated, outcome, _contact = await agent.change_status(
        tenant, JOB_ACTIONS[action], ref, datetime.now(UTC)
    )
    target = (
        f"/client/{tenant.id}/requests?done={quote(ref)}"
        f"&result={quote(outcome)}&action={quote(action)}"
    )
    return RedirectResponse(target, status_code=303, headers=HEADERS)


@router.post("/client/{tenant_id}/logout", include_in_schema=False)
async def logout(request: Request, tenant_id: str):
    same_origin(request)
    tenant = await configured_tenant(request, tenant_id)
    auth_store(request).revoke(provided_token(request, tenant))
    response = RedirectResponse(f"/client/{tenant.id}/login", status_code=303, headers=HEADERS)
    response.delete_cookie(cookie_name(tenant), path=f"/client/{tenant.id}")
    return response
