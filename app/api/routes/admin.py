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
import html
import logging
import os
from datetime import datetime, timezone
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.api.routes.dashboard import (
    _by_tenant,
    _e,
    _read_models,
    _render_call,
    _render_pending,
)
from app.core.config import Settings
from app.reporting.report import CallReport
from app.scheduling.calendar import PendingAppointmentRequest
from app.tenants.models import Tenant

logger = logging.getLogger(__name__)

router = APIRouter()

COOKIE_NAME = "admin_token"
MAX_CALLS_SHOWN = 50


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
        started = started.replace(tzinfo=timezone.utc)
    used_seconds = sum(
        c.billed_seconds or 0.0
        for c in calls
        if c.tenant_id == tenant.id
        and (c.ended_at if c.ended_at.tzinfo else c.ended_at.replace(tzinfo=timezone.utc))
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
    now = datetime.now(timezone.utc)
    for tenant in tenants:
        numbers = ", ".join(tenant.phone_numbers) or "none"
        sms = tenant.owner_sms
        sms_state = (
            f"on -> {sms.owner_number}" if sms.enabled and sms.owner_number else "off"
        )
        persona = "custom" if tenant.instructions else "default"
        rows.append(
            "<tr>"
            f"<td>{_e(tenant.id)}</td>"
            f"<td>{_e(tenant.business.name)}</td>"
            f"<td>{_e(numbers)}</td>"
            f"<td>{_e(sms_state)}</td>"
            f"<td>{_e(tenant.voice or 'default')}</td>"
            f"<td>{_e(persona)}</td>"
            f"<td>{_e(_trial_cell(tenant, calls, now))}</td>"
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


def _render_page(
    tenants: list[Tenant],
    calls: list[CallReport],
    call_source: str,
    pending: list[PendingAppointmentRequest],
    postgres_up: bool,
) -> str:
    pending_groups = _by_tenant(pending)
    all_pending = [req for group in pending_groups.values() for req in group]
    jobs_block = (
        _render_pending(all_pending)
        if all_pending
        else "<p class='empty'>No pending appointment requests.</p>"
    )
    call_groups = _by_tenant(calls)
    call_sections = []
    for tenant_id in sorted(call_groups):
        tenant_calls = call_groups[tenant_id]
        shown = tenant_calls[-MAX_CALLS_SHOWN:][::-1]
        items = "".join(_render_call(call) for call in shown)
        call_sections.append(
            f"<h3>Tenant: {_e(tenant_id)} ({len(tenant_calls)} calls)</h3>"
            f"<ul class='list'>{items}</ul>"
        )
    calls_block = (
        "".join(call_sections)
        if call_sections
        else "<p class='empty'>No calls recorded in the current data source.</p>"
    )
    db_state = "up" if postgres_up else "DOWN (call state is not persisting)"
    deploy_bump = os.environ.get("DEPLOY_BUMP", "?")
    health_block = (
        "<table><tbody>"
        f"<tr><td>Postgres (Aiven)</td><td>{_e(db_state)}</td></tr>"
        f"<tr><td>Deploy marker</td><td>DEPLOY_BUMP={_e(deploy_bump)}</td></tr>"
        f"<tr><td>Call data source</td><td>{_e(call_source)}</td></tr>"
        "</tbody></table>"
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ServiceRing admin</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 0 auto; max-width: 44rem;
  padding: 1rem; line-height: 1.45; color: #1a1a1a;
  overflow-wrap: anywhere; word-wrap: break-word; }}
h1 {{ font-size: 1.4rem; }} h2 {{ font-size: 1.1rem; margin-top: 1.5rem; }}
h3 {{ font-size: 1rem; margin-top: 1.25rem; }} h4 {{ font-size: 0.95rem;
  margin: 0.75rem 0 0.5rem; font-weight: 600; }}
table {{ border-collapse: collapse; width: 100%; }}
td, th {{ border: 1px solid #d4d4d4; padding: 0.35rem 0.5rem; text-align: left;
  font-size: 0.9rem; vertical-align: top; }}
.list {{ list-style: none; padding: 0; margin: 0; }}
.card {{ border: 1px solid #d4d4d4; border-radius: 0.5rem; padding: 0.75rem;
  margin-bottom: 0.75rem; }}
.muted {{ color: #555; font-size: 0.9rem; }}
.empty {{ color: #555; }}
pre {{ white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; }}
</style>
</head>
<body>
<h1>ServiceRing admin</h1>
<p class="muted">Read-only. Data as of page load.</p>
<h2>Numbers and clients</h2>
{_render_numbers(tenants, calls)}
<h2>Jobs (pending appointment requests, {len(all_pending)})</h2>
{jobs_block}
<h2>Health</h2>
{health_block}
<h2>Usage per client</h2>
{_render_costs(calls, call_source)}
<h2>Recent calls</h2>
{calls_block}
</body>
</html>"""


def _login_page() -> str:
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
<form method="post" action="/admin/login">
<label>Password <input type="password" name="token" autocomplete="off" required></label>
<button type="submit">Sign in</button>
</form>
</body>
</html>"""


@router.get("/admin", include_in_schema=False)
async def admin_dashboard(request: Request) -> HTMLResponse:
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    if not _is_authenticated(request, expected):
        raise HTTPException(status_code=403)
    settings: Settings = request.app.state.settings
    tenants: list[Tenant] = await request.app.state.tenants.list_tenants()
    (calls, call_source), (pending, _), postgres_up = await asyncio.gather(
        _load_calls(settings),
        asyncio.to_thread(
            _read_models,
            settings.work_calendar_path,
            PendingAppointmentRequest.model_validate_json,
        ),
        _postgres_up(settings),
    )
    return HTMLResponse(
        _render_page(tenants, calls, call_source, pending, postgres_up),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/admin/login", include_in_schema=False)
async def admin_login_form(request: Request) -> HTMLResponse:
    if _expected_token(request) is None:
        raise HTTPException(status_code=404)
    return HTMLResponse(_login_page())


@router.post("/admin/login", include_in_schema=False)
async def admin_login(request: Request) -> RedirectResponse:
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    # request.form() would pull in python-multipart, which this project avoids.
    body = await request.body()
    provided = dict(parse_qsl(body.decode("utf-8", errors="replace"))).get("token")
    if provided is None or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403)
    response = RedirectResponse(url="/admin", status_code=303)
    response.set_cookie(COOKIE_NAME, provided, httponly=True, secure=True, samesite="strict")
    return response


@router.post("/admin/logout", include_in_schema=False)
async def admin_logout() -> RedirectResponse:
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response
