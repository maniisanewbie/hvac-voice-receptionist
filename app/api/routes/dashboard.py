"""Read-only owner dashboard at `GET /owner`.

A single token-gated page for the business owner: pending appointment
requests from the local work-calendar queue on top, then recent calls from
the JSONL call log (`CALL_LOG_PATH`) with each call's intake summary, both
grouped by tenant. There are no mutation routes — staff confirm appointments
out of band.

The page is enabled only when `OWNER_DASHBOARD_TOKEN` is set. Browsers log in
at `POST /owner/login` (form field `token`, constant-time compare); a match
sets an HttpOnly+Secure+SameSite=Strict `owner_token` cookie and redirects
to `GET /owner`. `Authorization: Bearer` works for non-browser clients.
Tokens never appear in URLs. All caller-captured strings are HTML-escaped.
"""

import asyncio
import hmac
import html
import json
import logging
from collections.abc import Callable, Iterable
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ValidationError

from app.core.config import Settings, get_settings
from app.reporting.report import CallReport
from app.scheduling.calendar import PendingAppointmentRequest

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_CALLS_SHOWN = 50
COOKIE_NAME = "owner_token"
UNSCOPED_TENANT = "(no tenant)"


def _expected_token(request: Request) -> str | None:
    settings: Settings = getattr(request.app.state, "settings", None) or get_settings()
    expected = settings.owner_dashboard_token
    return expected.get_secret_value() if expected is not None else None


def _is_authenticated(request: Request, expected: str) -> bool:
    provided = request.cookies.get(COOKIE_NAME)
    if provided is None:
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip() or None
    return provided is not None and hmac.compare_digest(provided, expected)


def _read_models[T: BaseModel](path: Path | None, model: Callable[[str], T]) -> tuple[list[T], int]:
    """Parse a JSONL file into models; returns (records, skipped line count)."""
    if path is None or not path.is_file():
        return [], 0
    records: list[T] = []
    skipped = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(model(line))
        except (ValidationError, json.JSONDecodeError):
            skipped += 1
            logger.warning("Skipping malformed dashboard record in %s", path)
    return records, skipped


def _e(value: object) -> str:
    return html.escape("" if value is None else str(value))


def _by_tenant[T: CallReport | PendingAppointmentRequest](
    items: Iterable[T],
) -> dict[str, list[T]]:
    groups: dict[str, list[T]] = {}
    for item in items:
        groups.setdefault(item.tenant_id or UNSCOPED_TENANT, []).append(item)
    return dict(sorted(groups.items()))


def _render_pending(requests: list[PendingAppointmentRequest]) -> str:
    items = "".join(
        "<li class='card'>"
        f"<strong>{_e(r.caller_name)}</strong> {_e(r.callback_phone)}"
        f"<div class='muted'>{_e(r.created_at.strftime('%Y-%m-%d %H:%M UTC'))}"
        f" &middot; {_e(r.urgency)} &middot; {_e(r.status)}</div>"
        f"<div>{_e(r.issue_summary)}</div>"
        f"<div>Preferred: {_e(r.preferred_window)}</div>"
        f"<div class='muted'>{_e(r.service_address)} &middot; {_e(r.system_type)}"
        f" &middot; {_e(r.business_name)}</div>"
        "</li>"
        for r in requests
    )
    return f"<ul class='list'>{items}</ul>"


def _render_call(call: CallReport) -> str:
    intake = call.intake
    missing = ", ".join(call.missing_for_booking) or "none"
    appointment = (
        f" &middot; appt: {_e(intake.appointment.preferred_window)}" if intake.appointment else ""
    )
    fields = [
        ("name", intake.caller_name),
        ("phone", intake.callback_phone),
        ("address", intake.service_address),
        ("system", intake.system_type),
        ("issue", intake.issue_summary),
        ("urgency", intake.urgency),
        ("hazard", intake.safety_hazard),
        ("staff msg", intake.message_for_staff),
        (
            "owner alert",
            intake.emergency_alert_status + " (not delivery confirmation)"
            if intake.emergency_alert_status == "accepted"
            else intake.emergency_alert_status,
        ),
    ]
    shop = " &middot; ".join(
        f"{_e(key)}: {_e(value)}" for key, value in intake.custom_answers.items()
    )
    deferred = " &middot; ".join(
        f"{_e(key)}: {_e(value)}" for key, value in intake.custom_deferred.items()
    )
    shop_fields = (f"<div>Shop intake: {shop}</div>" if shop else "") + (
        f"<div class='muted'>Deferred shop questions: {deferred}</div>" if deferred else ""
    )
    known = " &middot; ".join(f"{label}: {_e(value)}" for label, value in fields if value)
    return (
        "<li class='card'>"
        f"<strong>{_e(call.ended_at.strftime('%Y-%m-%d %H:%M UTC'))}</strong>"
        f" {_e(call.caller_number)}"
        f"<div class='muted'>{_e(call.end_reason)} &middot;"
        f" {_e(call.billed_seconds)}s &middot; {_e(call.business_name)}{appointment}</div>"
        f"<div>{known or 'No intake captured.'}</div>{shop_fields}"
        f"<div class='muted'>Summary: {_e(call.summary_status)}; "
        f"state: {_e(call.state_source)}</div>"
        f"<pre>{_e(call.summary or 'No summary recorded.')}</pre>"
        f"<div>Calendar reference: {_e(call.appointment_calendar_ref or 'none')}</div>"
        f"<div class='muted'>Delivery: {_e(json.dumps(call.delivery_status))}</div>"
        f"<div class='muted'>missing for booking: {_e(missing)}</div>"
        "</li>"
    )


def _render_tenant_sections(
    calls: list[CallReport], pending: list[PendingAppointmentRequest]
) -> str:
    call_groups = _by_tenant(calls)
    pending_groups = _by_tenant(pending)
    tenant_ids = sorted({*call_groups, *pending_groups})
    if not tenant_ids:
        return "<p class='empty'>No calls or pending requests recorded yet.</p>"
    sections = []
    for tenant_id in tenant_ids:
        tenant_calls = call_groups.get(tenant_id, [])
        tenant_pending = pending_groups.get(tenant_id, [])
        shown = tenant_calls[-MAX_CALLS_SHOWN:][::-1]
        call_items = "".join(_render_call(call) for call in shown)
        call_block = (
            f"<ul class='list'>{call_items}</ul>"
            if call_items
            else "<p class='empty'>No calls recorded yet.</p>"
        )
        pending_block = (
            _render_pending(tenant_pending)
            if tenant_pending
            else "<p class='empty'>No pending appointment requests.</p>"
        )
        sections.append(
            f"<h3>Tenant: {_e(tenant_id)}</h3>"
            f"<h4>Pending appointment requests ({len(tenant_pending)})</h4>{pending_block}"
            f"<h4>Recent calls ({len(tenant_calls)})</h4>{call_block}"
        )
    return "".join(sections)


def _render(
    calls: list[CallReport],
    pending: list[PendingAppointmentRequest],
    skipped: int,
    *,
    client_tenant_id: str | None = None,
    client_requests_enabled: bool = False,
    content_html: str | None = None,
) -> str:
    title = "Client dashboard" if client_tenant_id else "Owner dashboard"
    controls = (
        f"<p>Shop: {_e(client_tenant_id)}</p>"
        f"<form method='post' action='/client/{_e(client_tenant_id)}/logout'>"
        "<button type='submit'>Sign out</button></form>"
        if client_tenant_id
        else ""
    )
    if client_tenant_id and client_requests_enabled:
        controls += (
            f"<p><a href='/client/{_e(client_tenant_id)}/requests'>"
            "Staff requests, last 28 days</a></p>"
        )
    skipped_note = f"<p class='muted'>{skipped} corrupt record(s) skipped.</p>" if skipped else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 0 auto; max-width: 40rem;
  padding: 1rem; line-height: 1.45; color: #1a1a1a;
  overflow-wrap: anywhere; word-wrap: break-word; }}
h1 {{ font-size: 1.4rem; }} h2 {{ font-size: 1.1rem; margin-top: 1.5rem; }}
h3 {{ font-size: 1rem; margin-top: 1.25rem; }} h4 {{ font-size: 0.95rem;
  margin: 0.75rem 0 0.5rem; font-weight: 600; }}
.list {{ list-style: none; padding: 0; margin: 0; }}
.card {{ border: 1px solid #d4d4d4; border-radius: 0.5rem; padding: 0.75rem;
  margin-bottom: 0.75rem; }}
.muted {{ color: #555; font-size: 0.9rem; }}
.empty {{ color: #555; }}
pre {{ white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; }}
</style>
</head>
<body>
<h1>{title}</h1>
{controls}
{skipped_note}
{_render_tenant_sections(calls, pending) if content_html is None else content_html}
</body>
</html>"""


def _login_page() -> str:
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Owner login</title>
<style>
body { font-family: system-ui, sans-serif; margin: 0 auto; max-width: 24rem;
  padding: 2rem 1rem; line-height: 1.45; }
input, button { font: inherit; padding: 0.5rem; width: 100%; box-sizing: border-box; }
button { margin-top: 0.75rem; }
</style>
</head>
<body>
<h1>Owner dashboard</h1>
<form method="post" action="/owner/login">
<label>Token <input type="password" name="token" autocomplete="off" required></label>
<button type="submit">Sign in</button>
</form>
</body>
</html>"""


@router.get("/owner", include_in_schema=False)
async def owner_dashboard(request: Request) -> HTMLResponse:
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    if not _is_authenticated(request, expected):
        raise HTTPException(status_code=403)
    settings: Settings = request.app.state.settings

    (calls, skipped_calls), (pending, skipped_pending) = await asyncio.gather(
        asyncio.to_thread(_read_models, settings.call_log_path, CallReport.model_validate_json),
        asyncio.to_thread(
            _read_models,
            settings.work_calendar_path,
            PendingAppointmentRequest.model_validate_json,
        ),
    )
    if settings.call_state_database_url is not None:
        from app.reporting.outbox import ReportOutbox

        try:
            async with asyncio.timeout(5):
                stored = await ReportOutbox(
                    settings.call_state_database_url.get_secret_value()
                ).recent_reports(MAX_CALLS_SHOWN)
                calls = [CallReport.model_validate(item) for item in stored]
        except Exception as exc:
            logger.warning("Owner report store unavailable (%s)", type(exc).__name__)
            raise HTTPException(
                status_code=503, detail="Persistent report store unavailable"
            ) from exc
    return HTMLResponse(
        _render(calls, pending, skipped_calls + skipped_pending),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/owner/reports", include_in_schema=False)
async def owner_reports(
    request: Request, limit: int = Query(default=20, ge=1, le=50)
) -> JSONResponse:
    """Authenticated, read-only summary handoff. Never puts caller data in a URL."""
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    if not _is_authenticated(request, expected):
        raise HTTPException(status_code=403)
    settings: Settings = request.app.state.settings
    if settings.call_state_database_url is None:
        raise HTTPException(status_code=503, detail="Persistent report store not configured")
    from app.reporting.outbox import ReportOutbox

    try:
        async with asyncio.timeout(5):
            records = await ReportOutbox(
                settings.call_state_database_url.get_secret_value()
            ).recent_reports(limit)
    except Exception as exc:
        logger.warning("Owner report read failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Persistent report store unavailable") from exc
    return JSONResponse({"reports": records}, headers={"Cache-Control": "no-store"})


@router.get("/owner/login", include_in_schema=False)
async def owner_login_form(request: Request) -> HTMLResponse:
    if _expected_token(request) is None:
        raise HTTPException(status_code=404)
    return HTMLResponse(_login_page())


@router.post("/owner/login", include_in_schema=False)
async def owner_login(request: Request) -> RedirectResponse:
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    # Parse the urlencoded body directly: request.form() would pull in the
    # optional python-multipart dependency, which this project does not use.
    body = await request.body()
    provided = dict(parse_qsl(body.decode("utf-8", errors="replace"))).get("token")
    if provided is None or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403)
    response = RedirectResponse(url="/owner", status_code=303)
    response.set_cookie(COOKIE_NAME, provided, httponly=True, secure=True, samesite="strict")
    return response
