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
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.admin.screens import (
    build_queue,
    render_calls,
    render_consoles,
    render_health,
    render_queue,
    render_today,
)
from app.api.routes.dashboard import (
    _by_tenant,
    _e,
    _read_models,
)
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


def _is_authenticated(request: Request, expected: str) -> bool:
    provided = request.cookies.get(COOKIE_NAME)
    if provided is None:
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip() or None
    return provided is not None and hmac.compare_digest(provided, expected)


async def _load_calls(settings: Settings) -> tuple[list[CallReport], str]:
    """Recent calls: persistent store first, JSONL fallback. Returns (calls, source)."""
    if settings.call_state_database_url is not None:
        from app.reporting.outbox import ReportOutbox

        try:
            async with asyncio.timeout(3):
                stored = await ReportOutbox(
                    settings.call_state_database_url.get_secret_value()
                ).recent_reports(MAX_CALLS_SHOWN)
            return [CallReport.model_validate(item) for item in stored], "postgres"
        except Exception as exc:
            logger.warning("Admin report store unavailable (%s)", type(exc).__name__)
    calls, _ = await asyncio.to_thread(
        _read_models, settings.call_log_path, CallReport.model_validate_json
    )
    return calls, "jsonl (resets on deploy)"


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
                calls = [CallReport.model_validate(item) for item in stored]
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


# Rough per-minute estimate for the trial display (OpenAI realtime + Telnyx +
# backend share), NOT an invoice figure.
TRIAL_COST_PER_MIN_USD = 0.067


def _trial_cell(tenant: Tenant, calls: list[CallReport], now: datetime) -> str:
    if tenant.trial is None:
        return "none"
    trial = tenant.trial
    started = trial.started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    used_seconds = sum(
        c.billed_seconds or 0.0
        for c in calls
        if c.tenant_id == tenant.id
        and (c.ended_at if c.ended_at.tzinfo else c.ended_at.replace(tzinfo=UTC))
        >= started
    )
    used_min = used_seconds / 60.0
    tz = ZoneInfo(str(tenant.business.timezone))
    ends_local = trial.ends_at.astimezone(tz).strftime("%b %d %H:%M %Z")
    est_cost = used_min * TRIAL_COST_PER_MIN_USD
    state = "ended" if now >= trial.ends_at or used_min >= trial.max_minutes else "active"
    return (
        f"{state}: {used_min:.1f}/{trial.max_minutes:.0f} min, ends {ends_local}, "
        f"~${est_cost:.2f} est"
    )


def _render_numbers(tenants: list[Tenant], calls: list[CallReport]) -> str:
    rows = []
    now = datetime.now(UTC)
    for tenant in tenants:
        numbers = ", ".join(tenant.phone_numbers) or "none"
        sms = tenant.owner_sms
        sms_state = (
            f"on -> {sms.owner_number}" if sms.enabled and sms.owner_number else "off"
        )
        persona = "custom" if tenant.instructions else "default"
        rows.append(
            "<tr>"
            f'<td data-label="Shop">{_e(tenant.id)}</td>'
            f'<td data-label="Name">{_e(tenant.business.name)}</td>'
            f'<td data-label="Numbers">{_e(numbers)}</td>'
            f'<td data-label="Owner texts">{_e(sms_state)}</td>'
            f'<td data-label="Voice">{_e(tenant.voice or "default")}</td>'
            f'<td data-label="Instructions">{_e(persona)}</td>'
            f'<td data-label="Trial">{_e(_trial_cell(tenant, calls, now))}</td>'
            "</tr>"
        )
    return (
        "<table><thead><tr><th>Tenant</th><th>Client</th><th>Numbers</th>"
        "<th>Owner SMS</th><th>Voice</th><th>Persona</th><th>Trial</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        "<p class='muted'>Trial est = trial minutes x $"
        f"{TRIAL_COST_PER_MIN_USD}/min, an estimate from call records, not an invoice.</p>"
    )


def _render_costs(calls: list[CallReport], source: str) -> str:
    groups = _by_tenant(calls)
    if not groups:
        return "<p class='empty'>No calls in the current data source.</p>"
    rows = []
    for tenant_id, tenant_calls in groups.items():
        billed = sum(c.billed_seconds or 0.0 for c in tenant_calls)
        rows.append(
            "<tr>"
            f"<td>{_e(tenant_id)}</td>"
            f"<td>{len(tenant_calls)}</td>"
            f"<td>{billed:.0f}s ({billed / 60:.1f} min)</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>Tenant</th><th>Calls</th><th>Billed time"
        "</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        f"<p class='muted'>Source: {_e(source)}. Billed seconds come from call"
        " records, not invoices; dollar costs are on the Telnyx and OpenAI"
        " dashboards.</p>"
    )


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


@dataclass
class _Panel:
    """Everything the five screens read, gathered once per request."""

    tenants: list[Tenant]
    calls: list[CallReport]
    call_source: str
    pending: list[PendingAppointmentRequest]
    db_state: str
    items: list[Any]
    changes: list[tuple[str, str, datetime, str]]
    webhook_missing: list[str]
    held_recipients: list[str]
    phone_like_recipients: list[str]
    inbox_error: str
    inbox_off: bool
    deploy_marker: str
    now: datetime


async def _gather(request: Request, settings: Settings) -> _Panel:
    tenants: list[Tenant] = await request.app.state.tenants.list_tenants()
    (calls, call_source), (pending, _), db_up, inbox, changes = await asyncio.gather(
        _load_calls(settings),
        asyncio.to_thread(
            _read_models,
            settings.work_calendar_path,
            PendingAppointmentRequest.model_validate_json,
        ),
        _postgres_up(settings),
        _texts_without_shop(request),
        _recent_changes(request, tenants),
    )
    texts, inbox_error, inbox_off = inbox
    now = datetime.now(UTC)
    items = build_queue(
        tenants, calls, now, texts_without_shop=texts, unfinished_requests=pending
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


def _authorised(request: Request) -> None:
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    if not _is_authenticated(request, expected):
        raise HTTPException(status_code=403)


@router.get("/admin", include_in_schema=False)
async def admin_today(request: Request) -> HTMLResponse:
    """The morning screen: is anything broken, and what needs a person."""
    _authorised(request)
    settings: Settings = request.app.state.settings
    panel = await _gather(request, settings)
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
            recording_on=settings.recording_enabled,
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/queue", include_in_schema=False)
async def admin_queue(request: Request) -> HTMLResponse:
    _authorised(request)
    panel = await _gather(request, request.app.state.settings)
    return HTMLResponse(
        render_queue(
                panel.items, now=panel.now, inbox_error=panel.inbox_error,
                inbox_off=panel.inbox_off,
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
</style>
</head>
<body>
<h1>ServiceRing admin</h1>
LOGIN_NOTICE
<form method="post" action="/admin/login">
<label>Password <input type="password" name="token" autocomplete="off" required></label>
<button type="submit">Sign in</button>
</form>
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
    from app.api.routes.admin_context import _client, _same_origin

    _same_origin(request)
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
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        return HTMLResponse(
            _login_page("That password did not match. Try again."),
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )
    response = RedirectResponse(url="/admin", status_code=303)
    response.set_cookie(COOKIE_NAME, provided, httponly=True, secure=True, samesite="strict")
    return response


@router.post("/admin/logout", include_in_schema=False)
async def admin_logout() -> RedirectResponse:
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response
