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

from app.admin.ui import client_shell, shell
from app.core.config import Settings, get_settings
from app.reporting.emergency import alert_outcome_text, recorded_alert_status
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


def _minutes(seconds: float | None) -> str:
    if not seconds:
        return ""
    whole = round(seconds)
    return f"{whole // 60}m {whole % 60:02d}s" if whole >= 60 else f"{whole}s"


def _render_call(call: CallReport) -> str:
    """One call as the owner reads it: who, what, how urgent, and what happened."""
    intake = call.intake
    when = call.ended_at.strftime("%a %d %b, %I:%M %p UTC").replace(" 0", " ")
    who = intake.caller_name or "New caller"
    urgency = intake.urgency or "not given"
    pill = {"emergency": "off", "urgent": "off"}.get(urgency, "")
    facts = [
        ("Number", intake.callback_phone or call.caller_number),
        ("Address", intake.service_address),
        ("System", intake.system_type),
        ("Safety", intake.safety_hazard),
        ("Message for staff", intake.message_for_staff),
        ("Wanted", intake.appointment.preferred_window if intake.appointment else None),
    ]
    rows = "".join(
        f"<div><strong>{_e(label)}:</strong> {_e(value)}</div>"
        for label, value in facts
        if value
    )
    answers = "".join(
        f"<div><strong>{_e(key.replace('_', ' ').capitalize())}:</strong> {_e(value)}</div>"
        for key, value in intake.custom_answers.items()
    )
    outcome = {
        "transferred": "Caller asked for a person, and the call was passed on.",
        "completed": "The assistant finished the call with the caller.",
    }.get(call.end_reason or "", "The call ended.")
    if intake.appointment is not None:
        outcome += " A visit was requested and is on the jobs screen."
    if intake.custom_deferred:
        answers += (
            '<div class="muted">Deferred shop questions: '
            + ", ".join(f"{_e(k)}: {_e(v)}" for k, v in intake.custom_deferred.items())
            + "</div>"
        )
    if call.delivery_status:
        channels = " · ".join(
            f"{name}: {value}" for name, value in sorted(call.delivery_status.items())
        )
        answers += f'<div class="muted">Owner alert: {_e(channels)}</div>'
    alert = recorded_alert_status(intake)
    if alert not in {"not_requested", "not_recorded"} or (
        intake.urgency == "emergency" or intake.safety_hazard
    ):
        answers += f'<div class="muted">Owner alert: {_e(alert_outcome_text(alert))}</div>'
    summary = call.summary or ""
    summary_html = f"<div class='muted'>{_e(summary)}</div>" if summary else ""
    return (
        "<li class='card'>"
        f"<strong>{_e(who)}</strong> "
        f'<span class="pill {pill}">{_e(str(urgency).replace("_", " "))}</span>'
        f'<div class="muted">{_e(when)} &middot; {_e(_minutes(call.billed_seconds))} '
        f"&middot; {_e(intake.issue_summary or 'no reason recorded')}</div>"
        f"{rows}{answers}{summary_html}"
        f'<div class="muted">{_e(outcome)}</div>'
        "</li>"
    )


# A quiet page is not proof the phone was quiet: a call cut off before it could be
# saved leaves nothing here. The carrier's call log is the only record of a ring.
_SAVED_ONLY = (
    "<p class='muted'>Calls appear here once they end and their report is saved. "
    "A call cut off before that, or one the carrier routed elsewhere, does not "
    "appear: the carrier's own call log is the record that the phone rang.</p>"
)


def _render_tenant_sections(
    calls: list[CallReport],
    pending: list[PendingAppointmentRequest],
    *,
    scoped: bool = False,
) -> str:
    call_groups = _by_tenant(calls)
    pending_groups = _by_tenant(pending)
    tenant_ids = sorted({*call_groups, *pending_groups})
    if not tenant_ids:
        return (
            "<p class='empty'>No calls or pending requests recorded yet.</p>"
            f"{_SAVED_ONLY}"
        )
    sections = []
    for tenant_id in tenant_ids:
        tenant_calls = call_groups.get(tenant_id, [])
        tenant_pending = pending_groups.get(tenant_id, [])
        shown = tenant_calls[-MAX_CALLS_SHOWN:][::-1]
        # The heading counts every call; the list stops at MAX_CALLS_SHOWN. Saying
        # so keeps an older call from reading as a call that never happened.
        truncated_note = (
            f"<p class='muted'>Showing the newest {len(shown)} of {len(tenant_calls)}. "
            "Older calls are not listed on this page.</p>"
            if len(tenant_calls) > len(shown)
            else ""
        )
        call_items = "".join(_render_call(call) for call in shown)
        call_block = (
            f"<ul class='list'>{call_items}</ul>"
            if call_items
            else f"<p class='empty'>No calls recorded yet.</p>{_SAVED_ONLY}"
        )
        pending_block = (
            _render_pending(tenant_pending)
            if tenant_pending
            else "<p class='empty'>Nothing is waiting for you.</p>"
        )
        heading = "" if scoped else f"<h3>Tenant: {_e(tenant_id)}</h3>"
        sections.append(
            f"{heading}"
            f"<h4>Waiting for you to confirm ({len(tenant_pending)})</h4>{pending_block}"
            f"<h4>Recent calls ({len(tenant_calls)})</h4>{truncated_note}{call_block}"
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
    lead: str | None = None,
) -> str:
    active = "calls" if content_html is None else "jobs"
    title = ("Calls" if active == "calls" else "Jobs and customer texts") if client_tenant_id \
        else "Owner dashboard"
    sign_out = (
        f"<form method='post' action='/client/{_e(client_tenant_id)}/logout'>"
        "<button type='submit'>Sign out</button></form>"
        if client_tenant_id
        else ""
    )
    skipped_note = f"<p class='muted'>{skipped} corrupt record(s) skipped.</p>" if skipped else ""
    section = (
        _render_tenant_sections(calls, pending, scoped=client_tenant_id is not None)
        if content_html is None
        else content_html
    )
    # The calls lead describes calls; a page that shows jobs says what it shows.
    lead = lead or (
        "Every call this shop took, newest first. Recordings stay private: the "
        "shop's own alert text carries the link when a call needs a person."
    )
    body = f"""<h1>{title}</h1>
<p class="muted">{lead}</p>
{skipped_note}
{section}
{sign_out}"""
    if client_tenant_id:
        return client_shell(title, body, tenant_id=client_tenant_id, active=active)
    return shell(title, body, brand="ServiceRing")


def _login_page() -> str:
    return shell(
        "Sign in",
        """<h1>Sign in</h1>
<p class="muted">The owner token for this line.</p>
<form method="post" action="/owner/login">
<label for="token">Token</label>
<input id="token" type="password" name="token" autocomplete="off" required>
<button class="primary" type="submit">Sign in</button>
</form>""",
        brand="ServiceRing",
    )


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
