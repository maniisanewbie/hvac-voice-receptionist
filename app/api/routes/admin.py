"""Read-only admin dashboard at `GET /admin` (Manikandan's ops view).

One page across every tenant: the numbers in service and which client each
belongs to, pending appointment requests ("jobs"), recent calls, platform
health, and a per-tenant billed-seconds rollup.

Auth reuses the owner dashboard token (`OWNER_DASHBOARD_TOKEN`): same
constant-time compare, its own HttpOnly+Secure+SameSite=Strict cookie
(`admin_token`) so the owner and admin sessions sign out independently.
The page 404s when no token is configured.

Unlike `/owner` this page never 503s on a down database: it prefers the
persistent report store and falls back to the JSONL call log, saying on the
page which source it used, so it stays useful during a Postgres outage.
Read-only: no mutation routes.
"""

import asyncio
import hmac
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError

from app.admin.panel_password import SESSION_TTL_SECONDS
from app.admin.screens import (
    build_queue,
    render_calls,
    render_consoles,
    render_health,
    render_queue,
    render_today,
)
from app.api.routes.dashboard import (
    _read_models,
)
from app.calls.trial import TrialUsageUnavailable, tenant_trial_usage_seconds
from app.core.config import Settings
from app.owner_auth import OwnerSessions
from app.reporting.report import CallReport
from app.scheduling.calendar import PendingAppointmentRequest
from app.tenants.models import Tenant

logger = logging.getLogger(__name__)

router = APIRouter()

COOKIE_NAME = "admin_token"
MAX_CALLS_SHOWN = 50
_ADMIN_LOGIN_LIMIT = OwnerSessions()


def _expected_token(request: Request) -> str | None:
    settings: Settings = getattr(request.app.state, "settings", None)
    if settings is None:
        return None
    expected = settings.owner_dashboard_token
    return expected.get_secret_value() if expected is not None else None


def _panel(request: Request):
    return getattr(request.app.state, "panel_password", None)


def session_token(request: Request) -> str:
    """The credential that authenticated this request, or "" when none did.

    Two things authenticate: a signed session cookie issued at sign-in, and,
    only while no password has been stored in the database, the deployment's
    own token. Once the owner sets a password from the panel, the deploy token
    stops being a way in, so a rotated password really does end the old one.
    """
    provided = request.cookies.get(COOKIE_NAME)
    if provided is None:
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip() or None
    if not provided:
        return ""
    panel = _panel(request)
    if panel is not None:
        if panel.accepts(provided):
            return provided
        expected = _expected_token(request)
        if (
            expected is not None
            and panel.uses_deploy_token()
            and hmac.compare_digest(provided, expected)
        ):
            return provided
        return ""
    expected = _expected_token(request)
    if expected is not None and hmac.compare_digest(provided, expected):
        return provided
    return ""


def _is_authenticated(request: Request, expected: str) -> bool:
    return session_token(request) != ""


async def _load_calls(settings: Settings) -> tuple[list[CallReport], str]:
    """Recent calls: persistent store first, JSONL fallback. Returns (calls, source)."""
    if settings.call_state_database_url is not None:
        from app.reporting.outbox import ReportOutbox

        try:
            async with asyncio.timeout(3):
                stored = await ReportOutbox(
                    settings.call_state_database_url.get_secret_value()
                ).recent_reports(MAX_CALLS_SHOWN)
        except Exception as exc:
            logger.warning("Admin report store unavailable (%s)", type(exc).__name__)
        else:
            calls, skipped = _decode_report_rows(stored)
            source = "postgres"
            if skipped:
                source += f"; skipped {skipped} unreadable recent report(s)"
            return calls, source
    database_failed = settings.call_state_database_url is not None
    prefix = "Database report read failed; " if database_failed else ""
    path = settings.call_log_path
    try:
        if path is None or not path.is_file():
            return [], prefix + "no local report file available"
        calls, skipped = await asyncio.to_thread(_read_models, path, CallReport.model_validate_json)
    except Exception as exc:
        logger.warning("Could not read the local report file (%s)", type(exc).__name__)
        return [], prefix + "local report file could not be read"
    local = "using local report file; it can reset on deploy"
    if skipped:
        local += "; some entries could not be read"
    return calls, prefix + local


def _decode_report_rows(rows: list[Any]) -> tuple[list[CallReport], int]:
    calls = []
    skipped = 0
    for row in rows:
        try:
            calls.append(CallReport.model_validate(row))
        except ValidationError:
            skipped += 1
    return calls, skipped


_PERIOD_LIMIT = 1000


async def _load_period_calls(
    settings: Settings, start: datetime, end: datetime, *, tenant_id: str | None = None
) -> tuple[list[CallReport] | None, str]:
    """Exact period within the saved source, or unavailable; never a capped sample."""
    try:
        async with asyncio.timeout(3):
            if settings.call_state_database_url is not None:
                from app.reporting.outbox import ReportOutbox

                stored = await ReportOutbox(
                    settings.call_state_database_url.get_secret_value()
                ).reports_in_period(start, end, tenant_id=tenant_id, limit=_PERIOD_LIMIT + 1)
                if len(stored) > _PERIOD_LIMIT:
                    return None, "the period exceeds the safe reporting limit"
                calls, skipped = _decode_report_rows(stored)
                wrong_tenant = tenant_id is not None and any(
                    c.tenant_id != tenant_id for c in calls
                )
                if skipped or wrong_tenant:
                    return None, "at least one relevant database report could not be read"
                return calls, "saved database reports"
            path = settings.call_log_path
            if path is None or not path.is_file():
                return None, "no local report file is available"
            if path.stat().st_size > 8 * 1024 * 1024:
                return None, "the local report file exceeds the safe reporting limit"
            calls, skipped = await asyncio.to_thread(
                _read_models, path, CallReport.model_validate_json
            )
            if skipped:
                return None, "the local report file could not be read in full"
            scoped = {
                (c.tenant_id, c.call_id): c for c in calls
                if (tenant_id is None or c.tenant_id == tenant_id) and start <= c.ended_at < end
            }
            if len(scoped) > _PERIOD_LIMIT:
                return None, "the period exceeds the safe reporting limit"
            return list(scoped.values()), "local report file, which can reset on deploy"
    except Exception as exc:
        logger.warning("Admin period reports unavailable (%s)", type(exc).__name__)
        return None, "the saved report source is unavailable"


async def _postgres_up(settings: Settings) -> bool:
    if settings.call_state_database_url is None:
        return False
    from app.reporting.outbox import ReportOutbox

    try:
        async with asyncio.timeout(3):
            await ReportOutbox(
                settings.call_state_database_url.get_secret_value()
            ).recent_reports(1)
        return True
    except Exception:
        return False


def _db_state(db_up: bool, settings: Settings) -> str:
    if db_up:
        return "up"
    return "not_configured" if settings.call_state_database_url is None else "down"


async def _texts_without_shop(request: Request) -> tuple[list[Any], str, bool]:
    """Unassigned texts, and whether the inbox answered at all.

    An empty list and a dead inbox look identical on a page whose only job is
    to say what needs a person, so the failure is returned, not swallowed.
    """
    inbox = getattr(request.app.state, "sms_inbox", None)
    if inbox is None:
        # The feature is off on this deployment, which is the normal deploy-day
        # state, not a fault. A red banner here would train the operator to
        # ignore the screen that is supposed to be trusted.
        return [], "", True
    try:
        async with asyncio.timeout(2):
            return await inbox.list(limit=50), "", False
    except Exception as exc:
        logger.warning("Unassigned texts unavailable (%s)", type(exc).__name__)
        return [], f"Could not read the inbox just now ({type(exc).__name__}).", False


def _held_recipients(tenants: list[Tenant], settings: Settings) -> list[str]:
    """Owner email addresses held because they would arrive as a text.

    A held recipient means an alert that never arrives, so it belongs on the
    screen an operator checks, not only in a log line.
    """
    from app.core.sms_switch import is_carrier_gateway, sms_sending_allowed

    if sms_sending_allowed(settings):
        return []
    held: list[str] = []
    for tenant in tenants:
        for address in tenant.owner_email.recipients():
            if is_carrier_gateway(address):
                held.append(f"{tenant.id} {address}")
    return held


def _sms_on(settings: Settings) -> bool:
    from app.core.sms_switch import sms_sending_allowed

    return sms_sending_allowed(settings)


def _digits_only_recipients(tenants: list[Tenant]) -> list[str]:
    """Owner addresses that look like a phone: an unlisted gateway leaves a trace.

    The held list only knows the domains we name. This row catches the rest, so
    an unknown carrier domain is visible on the screen an operator opens.
    """
    rows: list[str] = []
    for tenant in tenants:
        for address in tenant.owner_email.recipients():
            local = address.split("@", 1)[0]
            if local.isdigit():
                rows.append(f"{tenant.id} {address}")
    return rows


def _webhook_missing(tenants: list[Tenant], settings: Settings) -> list[str]:
    """Enabled shops with no OpenAI webhook secret of their own or platform-wide."""
    from app.tenants.models import openai_webhook_secret_for

    return [
        tenant.id
        for tenant in tenants
        if tenant.enabled and openai_webhook_secret_for(tenant, settings) is None
    ]


async def _recent_changes(
    request: Request, tenants: list[Tenant], *, hours: int = 24
) -> list[tuple[str, str, datetime, str]]:
    """What changed in the window, so Today can show edits nobody made by phone."""
    service = getattr(request.app.state, "sms_chat_admin", None)
    if service is None:
        return []
    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    rows: list[tuple[str, str, datetime, str]] = []
    for tenant in tenants:
        try:
            async with asyncio.timeout(2):
                records = await service.changelog(tenant.id, limit=20)
        except Exception as exc:
            logger.warning("Change log unavailable for %s (%s)", tenant.id, type(exc).__name__)
            continue
        for record in records:
            when = record.created_at
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            if when < cutoff:
                continue
            rows.append(
                (
                    record.tenant_id,
                    str(record.actor),
                    when,
                    f"{record.field} {record.action} on {record.scope}",
                )
            )
    return sorted(rows, key=lambda row: row[2], reverse=True)[:20]


async def _bounded_recent_changes(request: Request, tenants: list[Tenant]):
    try:
        async with asyncio.timeout(2):
            return await _recent_changes(request, tenants)
    except TimeoutError:
        logger.warning("Recent memory change read timed out")
        return None


async def _trial_read(settings: Settings, tenant: Tenant, now: datetime):
    try:
        seconds = await tenant_trial_usage_seconds(
            settings, tenant.id, tenant.trial.started_at, until=now
        )
        return tenant.id, (seconds, "")
    except TrialUsageUnavailable as exc:
        return tenant.id, (None, str(exc))
    except Exception as exc:
        logger.warning("Queue trial read failed (%s)", type(exc).__name__)
        return tenant.id, (None, "The trial report read did not complete.")


async def _queue_evidence(settings: Settings, tenants: list[Tenant], now: datetime):
    from app.reporting.outbox import ReportOutbox

    async def freshness():
        dsn = settings.call_state_database_url
        if dsn is None or not tenants:
            return None
        try:
            async with asyncio.timeout(3):
                return await ReportOutbox(dsn.get_secret_value()).latest_phone_reports(
                    [t.id for t in tenants if t.enabled]
                )
        except Exception as exc:
            logger.warning("Per-shop report freshness unavailable (%s)", type(exc).__name__)
            return None

    async def trials():
        active = [t for t in tenants if t.enabled and t.trial and now < t.trial.ends_at]
        if len(active) > 4:
            reason = "Too many active trials to check here. Open an individual Shop page."
            return {"": (None, reason)}
        try:
            async with asyncio.timeout(3):
                return dict(await asyncio.gather(*(_trial_read(settings, t, now) for t in active)))
        except TimeoutError:
            return {t.id: (None, "The trial report check timed out.") for t in active}

    latest, usage = await asyncio.gather(freshness(), trials())
    return latest, usage


@dataclass
class _Panel:
    """Everything the five screens read, gathered once per request."""

    tenants: list[Tenant]
    calls: list[CallReport]
    call_source: str
    pending: list[PendingAppointmentRequest]
    db_state: str
    items: list[Any]
    changes: list[tuple[str, str, datetime, str]] | None
    webhook_missing: list[str]
    held_recipients: list[str]
    phone_like_recipients: list[str]
    inbox_error: str
    inbox_off: bool
    deploy_marker: str
    now: datetime


async def _gather(request: Request, settings: Settings, *, queue_evidence: bool = False) -> _Panel:
    tenants: list[Tenant] = await request.app.state.tenants.list_tenants()
    now = datetime.now(UTC)
    (calls, call_source), (pending, _), db_up, inbox, changes, evidence = await asyncio.gather(
        _load_calls(settings),
        asyncio.to_thread(
            _read_models,
            settings.work_calendar_path,
            PendingAppointmentRequest.model_validate_json,
        ),
        _postgres_up(settings),
        _texts_without_shop(request),
        _bounded_recent_changes(request, tenants),
        _queue_evidence(settings, tenants if queue_evidence else [], now),
    )
    texts, inbox_error, inbox_off = inbox
    latest, trials = evidence
    if queue_evidence and latest is None and settings.call_state_database_url is not None:
        call_source += "; shop freshness limited to this view"
    items = build_queue(
        tenants, calls, now, texts_without_shop=texts, unfinished_requests=pending,
        phone_freshness=latest, trial_usage=trials,
    )
    return _Panel(
        tenants=tenants,
        calls=calls,
        call_source=call_source,
        pending=pending,
        db_state=_db_state(db_up, settings),
        items=items,
        changes=changes,
        webhook_missing=_webhook_missing(tenants, settings),
        held_recipients=_held_recipients(tenants, settings),
        # Only meaningful while texting is off: with it on, a phone-like address
        # is delivered like any other.
        phone_like_recipients=(
            [] if _sms_on(settings) else _digits_only_recipients(tenants)
        ),
        inbox_error=inbox_error,
        inbox_off=inbox_off,
        deploy_marker=os.environ.get("DEPLOY_BUMP", "?"),
        now=now,
    )


def held_greeting_shops(tenants: list) -> list[str]:
    """Shops whose own greeting will not be used because it drops the disclosure."""
    from app.voice.openai_live import greeting_discloses

    held: list[str] = []
    for tenant in tenants:
        if getattr(tenant, "greeting_fixture_file", None):
            # A recorded clip is what plays for this shop, so its greeting text
            # is not used either way and there is nothing to warn about.
            continue
        greeting = (getattr(tenant, "greeting", "") or "").strip()
        if greeting and not greeting_discloses(greeting):
            business = getattr(tenant, "business", None)
            held.append(business.name if business is not None else tenant.id)
    return held


def _authorised(request: Request) -> None:
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    if not _is_authenticated(request, expected):
        raise HTTPException(status_code=403)


@router.get("/admin", include_in_schema=False)
async def admin_home(request: Request) -> HTMLResponse:
    """The front door is the shop list: everything else is a view of one shop."""
    from app.api.routes.admin_shops import admin_shops_page

    return await admin_shops_page(request)


@router.get("/admin/today", include_in_schema=False)
async def admin_today(request: Request) -> HTMLResponse:
    """Every shop at once: is anything broken, and what needs a person.

    Kept for the cross-shop view, but it is not the landing page: the panel is
    built around shops.
    """
    _authorised(request)
    settings: Settings = request.app.state.settings
    panel = await _gather(request, settings, queue_evidence=True)
    month_start = panel.now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    period_calls, period_source = await _load_period_calls(settings, month_start, panel.now)
    return HTMLResponse(
        render_today(
            tenants=panel.tenants,
            calls=panel.calls,
            items=panel.items,
            db_state=panel.db_state,
            webhook_missing=panel.webhook_missing,
            deploy_marker=panel.deploy_marker,
            changes=panel.changes,
            now=panel.now,
            inbox_error=panel.inbox_error,
            inbox_off=panel.inbox_off,
            period_calls=period_calls,
            period_source=period_source,
            recent_source=panel.call_source,
            recording_on=settings.recording_enabled,
            prompt_mode=settings.prompt_mode,
            build_commit=settings.build_commit,
            held_greetings=held_greeting_shops(panel.tenants),
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/queue", include_in_schema=False)
async def admin_queue(request: Request) -> HTMLResponse:
    _authorised(request)
    panel = await _gather(request, request.app.state.settings, queue_evidence=True)
    return HTMLResponse(
        render_queue(
                panel.items, now=panel.now, inbox_error=panel.inbox_error,
                inbox_off=panel.inbox_off, source=panel.call_source,
            ),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/health", include_in_schema=False)
async def admin_health(request: Request) -> HTMLResponse:
    _authorised(request)
    panel = await _gather(request, request.app.state.settings)
    return HTMLResponse(
        render_health(
            tenants=panel.tenants,
            calls=panel.calls,
            call_source=panel.call_source,
            db_state=panel.db_state,
            webhook_missing=panel.webhook_missing,
            deploy_marker=panel.deploy_marker,
            now=panel.now,
            held_recipients=panel.held_recipients,
            phone_like_recipients=panel.phone_like_recipients,
            inbox_off=panel.inbox_off,
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/consoles", include_in_schema=False)
async def admin_consoles(request: Request) -> HTMLResponse:
    _authorised(request)
    panel = await _gather(request, request.app.state.settings)
    base = str(request.base_url).rstrip("/")
    return HTMLResponse(
        render_consoles(panel.tenants, admin_url=base, webhook_url=f"{base}/webhooks/openai"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/calls", include_in_schema=False)
async def admin_calls(request: Request) -> HTMLResponse:
    """The global call log: the record read most, so it keeps its own page."""
    _authorised(request)
    panel = await _gather(request, request.app.state.settings)
    return HTMLResponse(
        render_calls(
            panel.calls,
            source=panel.call_source,
            now=panel.now,
            focus=request.query_params.get("call", ""),
        ),
        headers={"Cache-Control": "no-store"},
    )


def _scope_line(tenant: Tenant) -> str:
    """Say which shop the page belongs to, on every page scoped to one."""
    return (
        f'<p class="muted">Shop <strong>{escape(tenant.business.name)}</strong> '
        f'<code>{escape(tenant.id)}</code>. '
        "<a href=\"/admin\">All shops</a></p>"
    )


async def _one_shop(request: Request, tenant_id: str) -> Tenant:
    tenants = await request.app.state.tenants.list_tenants()
    tenant = next((item for item in tenants if item.id == tenant_id), None)
    if tenant is None:
        raise HTTPException(status_code=404)
    return tenant


@router.get("/admin/shops/{tenant_id}/queue", include_in_schema=False)
async def shop_queue(request: Request, tenant_id: str) -> HTMLResponse:
    _authorised(request)
    tenant = await _one_shop(request, tenant_id)
    panel = await _gather(request, request.app.state.settings, queue_evidence=True)
    items = [item for item in panel.items if item.shop == tenant.id]
    return HTMLResponse(
        render_queue(
            items,
            now=panel.now,
            inbox_error=panel.inbox_error,
            inbox_off=panel.inbox_off,
            source=panel.call_source,
            scope_line=_scope_line(tenant),
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/shops/{tenant_id}/calls", include_in_schema=False)
async def shop_calls(request: Request, tenant_id: str) -> HTMLResponse:
    _authorised(request)
    tenant = await _one_shop(request, tenant_id)
    panel = await _gather(request, request.app.state.settings)
    calls = [call for call in panel.calls if getattr(call, "tenant_id", "") == tenant.id]
    return HTMLResponse(
        render_calls(
            calls,
            source=panel.call_source,
            now=panel.now,
            focus=request.query_params.get("call", ""),
            scope_line=_scope_line(tenant),
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/shops/{tenant_id}/money", include_in_schema=False)
async def shop_money(request: Request, tenant_id: str) -> HTMLResponse:
    _authorised(request)
    await _one_shop(request, tenant_id)
    from app.api.routes.admin_money import money_page

    return await money_page(request, tenant_id)


def _login_page(message: str = "") -> str:
    note = f'<p role="alert">{escape(message)}</p>' if message else ""
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin login</title>
<style>
body { font-family: system-ui, sans-serif; margin: 0 auto; max-width: 24rem;
  padding: 2rem 1rem; line-height: 1.45; }
input, button { font: inherit; padding: 0.5rem; width: 100%; box-sizing: border-box; }
button { margin-top: 0.75rem; }
.note { color: #555; font-size: 0.9rem; }
</style>
</head>
<body>
<h1>ServiceRing admin</h1>
LOGIN_NOTICE
<form method="post" action="/admin/login">
<label>Password <input type="password" name="token" autocomplete="off" required></label>
<button type="submit">Sign in</button>
</form>
<p class="note">There is no reset link and no email recovery. If you are
locked out, whoever runs the deployment sets the password there.</p>
</body>
</html>""".replace("LOGIN_NOTICE", note)


@router.get("/admin/login", include_in_schema=False)
async def admin_login_form(request: Request) -> HTMLResponse:
    if _expected_token(request) is None:
        raise HTTPException(status_code=404)
    return HTMLResponse(_login_page(), headers={"Cache-Control": "no-store"})


@router.post("/admin/login", include_in_schema=False, response_model=None)
async def admin_login(request: Request) -> HTMLResponse | RedirectResponse:
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    from app.api.routes.admin_context import _client, refuse_other_origins

    refuse_other_origins(request)
    if not _ADMIN_LOGIN_LIMIT.allow_login("admin", _client(request)):
        return HTMLResponse(
            _login_page("Too many attempts. Wait five minutes and try again."),
            status_code=429,
            headers={"Retry-After": "300", "Cache-Control": "no-store"},
        )
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 4096:
            raise HTTPException(status_code=413)
        body.extend(chunk)
    tokens = [
        value for key, value in parse_qsl(body.decode("utf-8", errors="replace")) if key == "token"
    ]
    provided = tokens[0] if len(tokens) == 1 else ""
    panel = _panel(request)
    if panel is not None:
        accepted = panel.verify(provided)
    else:
        accepted = bool(provided) and hmac.compare_digest(provided.encode(), expected.encode())
    if not accepted:
        logger.warning("admin sign-in refused: password did not match")
        return HTMLResponse(
            _login_page("That password did not match. Try again."),
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )
    issued = panel.issue() if panel is not None else provided
    response = RedirectResponse(url="/admin", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        issued,
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=SESSION_TTL_SECONDS,
    )
    return response


_PASSWORD_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Panel password</title>
<style>
body { font-family: system-ui, sans-serif; margin: 0 auto; max-width: 26rem;
  padding: 1.5rem 1rem 3rem; line-height: 1.45; }
label { display: block; margin-top: 0.9rem; }
input, button { font: inherit; padding: 0.5rem; width: 100%; box-sizing: border-box; }
button { margin-top: 1rem; }
.note { color: #555; font-size: 0.9rem; }
.bad { color: #a11; }
.ok { color: #1a6; }
</style>
</head>
<body>
<p><a href="/admin">Back to Shops</a></p>
<h1>Panel password</h1>
MESSAGE
<p>Signing in with this password keeps you in for 30 days. Sign out from the
button at the top of any page.</p>
<form method="post" action="/admin/password">
<input type="hidden" name="csrf" value="CSRF">
<label>Current password
<input type="password" name="current" autocomplete="current-password" required></label>
<label>New password
<input type="password" name="new" autocomplete="new-password" required></label>
<label>Repeat the new password
<input type="password" name="confirm" autocomplete="new-password" required></label>
<button type="submit">Change the password</button>
</form>
<p class="note">A password is 12 to 256 characters. There is no reset link and
no email recovery: if you are locked out, whoever runs the deployment sets the
password there, and the deployment's own token works again until you change it
here.</p>
<p class="note">Changing the password signs out every other browser. This one
stays signed in.</p>
</body>
</html>"""


def _password_page(csrf: str, *, message: str = "", kind: str = "ok") -> str:
    note = f'<p class="{kind}">{escape(message)}</p>' if message else ""
    return _PASSWORD_PAGE.replace("MESSAGE", note).replace("CSRF", escape(csrf))


@router.get("/admin/password", include_in_schema=False)
@router.get("/admin/account", include_in_schema=False)
async def admin_password_form(request: Request) -> HTMLResponse:
    from app.api.routes.admin_context import _csrf

    token = session_token(request)
    if not token:
        return RedirectResponse(url="/admin/login", status_code=303)
    saved = request.query_params.get("saved") == "1"
    return HTMLResponse(
        _password_page(
            _csrf(token), message="The new password is saved." if saved else ""
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/admin/password", include_in_schema=False, response_model=None)
async def admin_password_change(request: Request) -> HTMLResponse | RedirectResponse:
    from app.api.routes.admin_context import (
        WRITE_LIMIT,
        _client,
        _csrf,
        _csrf_ok,
        _form,
        _rate_ok,
        refuse_other_origins,
    )

    token = session_token(request)
    if not token:
        return RedirectResponse(url="/admin/login", status_code=303)
    if not _rate_ok(f"write:{_client(request)}", WRITE_LIMIT):
        raise HTTPException(status_code=429, detail="Too many changes; wait a minute")
    form = await _form(request)
    if not form.get("csrf") or not _csrf_ok(token, form["csrf"]):
        raise HTTPException(status_code=403, detail="Stale or missing form token")
    refuse_other_origins(request)
    panel = _panel(request)
    if panel is None:
        raise HTTPException(status_code=404)
    try:
        await panel.change(
            form.get("current", ""), form.get("new", ""), form.get("confirm", "")
        )
    except ValueError as exc:
        return HTMLResponse(
            _password_page(_csrf(token), message=str(exc), kind="bad"),
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    # The browser that changed the password stays signed in: a fresh cookie on
    # the same signing key, so nothing else about this session changes.
    response = RedirectResponse(url="/admin/password?saved=1", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        panel.issue(),
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=SESSION_TTL_SECONDS,
    )
    return response


@router.post("/admin/logout", include_in_schema=False)
async def admin_logout(request: Request) -> RedirectResponse:
    """Sign out for real: clear the cookie and end the sessions signed so far.

    A signed cookie cannot be taken back one at a time without a session list,
    so signing out bumps the stored epoch and every browser has to sign in
    again. On a panel with one operator that is the honest trade.
    """
    panel = _panel(request)
    if panel is not None and session_token(request):
        await panel.end_sessions()
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response
