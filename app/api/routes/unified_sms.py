"""Token-gated unified SMS test page and signed Telnyx webhook."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from secrets import compare_digest
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.api.origin import request_hosts, same_origin
from app.api.routes.owner_sms import verified
from app.core.phone import normalize_e164
from app.sms_routing import SHOP, UNASSIGNED, TextRoute, resolve_shared_text
from app.tenants.models import Tenant

router = APIRouter()
logger = logging.getLogger(__name__)

# The test page runs its own inline script and talks only to its own API, so
# the policy can be tight without breaking it.
SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "content-security-policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}
STATIC_DIR = Path(__file__).parents[2] / "static"
COOKIE_NAME = "unified_sms_test_token"
MAX_BODY = 16384


def _expected_token(request: Request) -> str | None:
    secret = request.app.state.settings.unified_sms_viewer_token
    return secret.get_secret_value() if secret is not None else None


def _authenticated(request: Request) -> bool:
    expected = _expected_token(request)
    if expected is None:
        return False
    bearer = request.headers.get("authorization", "")
    supplied = bearer.removeprefix("Bearer ") if bearer.startswith("Bearer ") else ""
    supplied = supplied or request.cookies.get(COOKIE_NAME, "")
    return bool(supplied) and compare_digest(supplied, expected)


def _same_origin(request: Request) -> bool:
    return same_origin(request)


def _note_origin(request: Request) -> None:
    """Record an origin the ingress made unmatchable, without refusing.

    Both callers below already require the shared secret: the login form must
    present the viewer token, and the mock endpoint needs that token in a
    SameSite=strict cookie. The public hostname never reaches the app in Host
    or X-Forwarded-Host, so this comparison cannot be used to refuse.
    """
    if not _same_origin(request):
        logger.warning(
            "sms test page: origin %s did not match request hosts %s",
            request.headers.get("origin", ""),
            sorted(request_hosts(request)),
        )


async def _sms_tenants(request: Request) -> list[Tenant]:
    tenants = await request.app.state.tenants.list_tenants()
    return [
        tenant
        for tenant in tenants
        if tenant.enabled and tenant.owner_sms.enabled and tenant.owner_sms.sms_number
    ]


def _tenant_for_destination(tenants: list[Tenant], destination: str) -> Tenant | None:
    matches = [tenant for tenant in tenants if tenant.owner_sms.sms_number == destination]
    return matches[0] if len(matches) == 1 else None


def _shared_texting_number(settings) -> str | None:
    raw = getattr(settings, "sms_shared_number", None)
    return normalize_e164(raw) if raw else None


async def _route_inbound(request: Request, tenants: list[Tenant], destination: str, source: str):
    """Which shop a text belongs to: by number when each shop has its own, by
    sender when every shop shares one.

    With one texting number for the whole deployment the destination says nothing
    about the shop, so the decision is made by who sent it, through the same
    resolver the conversational agent uses: the shop whose registered owner it is,
    or the one shop that already knows this number as a contact. Two matches are
    ambiguous and no match is unassigned; neither is ever guessed into a shop,
    because a wrong attribution shows one shop's calls to another shop's owner.
    """
    settings = request.app.state.settings
    shared = _shared_texting_number(settings)
    if shared is not None and destination == shared:
        store = getattr(request.app.state, "unified_sms_store", None)
        return await resolve_shared_text(tenants, store, source)
    tenant = _tenant_for_destination(tenants, destination)
    return TextRoute(SHOP, tenant=tenant) if tenant is not None else TextRoute(UNASSIGNED)


async def _hold_unmatched(
    request: Request, route, source: str, text: str, event_id: str, occurred_at
) -> None:
    """Keep a text that belongs to no single shop, and never answer it."""
    inbox = getattr(request.app.state, "sms_inbox", None)
    if inbox is None:
        logger.warning("Text from %s has no shop and there is no inbox to hold it", source)
        return
    await inbox.add(
        event_id,
        source,
        text,
        route.kind,
        candidates=route.candidates,
        owners=route.owners,
        received_at=occurred_at,
    )


def _allowed_source(request: Request, tenant: Tenant, source: str) -> bool:
    if tenant.owner_sms.owner_number and source == tenant.owner_sms.owner_number:
        return True
    allowed = request.app.state.settings.unified_sms_test_customer_number
    return allowed is None or source == allowed


def _login_page(error: str = "") -> str:
    message = f'<p class="error">{escape(error)}</p>' if error else ""
    template = (STATIC_DIR / "unified-sms-login.html").read_text(encoding="utf-8")
    return template.replace("__MESSAGE__", message)


def _page() -> str:
    return (STATIC_DIR / "unified-sms.html").read_text(encoding="utf-8")


@router.get("/sms-test/login", include_in_schema=False)
async def login_page(request: Request) -> Response:
    if _expected_token(request) is None:
        raise HTTPException(404)
    return HTMLResponse(_login_page(), headers=dict(SECURITY_HEADERS))


@router.post("/sms-test/login", include_in_schema=False)
async def login(request: Request) -> Response:
    expected = _expected_token(request)
    if expected is None:
        raise HTTPException(404)
    _note_origin(request)
    form = await request.form()
    token = form.get("token")
    if not isinstance(token, str) or not compare_digest(token, expected):
        return HTMLResponse(
            _login_page("That token did not match."),
            status_code=403,
            headers=dict(SECURITY_HEADERS),
        )
    response = RedirectResponse("/sms-test", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=3600,
        secure=True,
        httponly=True,
        samesite="strict",
    )
    return response


@router.get("/sms-test", include_in_schema=False)
async def page(request: Request) -> Response:
    if _expected_token(request) is None:
        raise HTTPException(404)
    if not _authenticated(request):
        return RedirectResponse("/sms-test/login", status_code=303)
    return HTMLResponse(_page(), headers=dict(SECURITY_HEADERS))


@router.get("/sms-test/api/state", include_in_schema=False)
async def state(request: Request) -> Response:
    if not _authenticated(request):
        raise HTTPException(401)
    settings = request.app.state.settings
    store = request.app.state.unified_sms_store
    tenants = await _sms_tenants(request)
    tenant_id = request.query_params.get("tenant_id")
    tenant = next((item for item in tenants if item.id == tenant_id), None) or (
        tenants[0] if tenants else None
    )
    events = [] if tenant is None else await store.recent_events(tenant.id, limit=100)
    requests = (
        []
        if tenant is None
        else await store.requests(tenant.id, status="pending_staff_review", limit=50)
    )
    durable = not settings.unified_sms_allow_ephemeral
    return JSONResponse(
        {
            "storage": "durable Postgres" if durable else "ephemeral test memory",
            "retention_days": settings.unified_sms_retention_days,
            "allow_mock": settings.unified_sms_allow_mock,
            "auto_reply": settings.unified_sms_auto_reply,
            "dry_run": settings.unified_sms_dry_run,
            "webhook_configured": bool(
                settings.unified_sms_public_key or settings.owner_sms_public_key
            ),
            "tenants": [
                {
                    "id": item.id,
                    "business_name": item.business.name,
                    "sms_number": item.owner_sms.sms_number,
                    "text_number": item.owner_sms.text_number,
                    "voice_number": item.owner_sms.number,
                    "owner_number": item.owner_sms.owner_number,
                    "customer_number": settings.unified_sms_test_customer_number,
                }
                for item in tenants
            ],
            "events": [event.model_dump(mode="json") for event in events],
            "requests": [request_.model_dump(mode="json") for request_ in requests],
        },
        headers={"cache-control": "no-store"},
    )


@router.post("/sms-test/api/mock", include_in_schema=False)
async def mock_message(request: Request) -> Response:
    settings = request.app.state.settings
    if not _authenticated(request):
        raise HTTPException(401)
    if not settings.unified_sms_enabled or not settings.unified_sms_allow_mock:
        raise HTTPException(404)
    _note_origin(request)
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(413)
    try:
        data = json.loads(body)
        source = normalize_e164(str(data["from"]), allow_missing_plus=True)
        destination = normalize_e164(str(data["to"]), allow_missing_plus=True)
        text = str(data["text"]).strip()
        tenant_id = str(data.get("tenant_id") or "")
        if source is None or destination is None or not text or len(text) > 1600:
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(422) from None
    tenants = await _sms_tenants(request)
    tenant = next((item for item in tenants if item.id == tenant_id), None)
    if tenant is None or tenant.owner_sms.sms_number != destination:
        raise HTTPException(404)
    if not _allowed_source(request, tenant, source):
        return JSONResponse({"ok": True, "skipped": "not_in_two_number_test"})
    result = await request.app.state.unified_sms_agent.handle_message(
        tenant,
        source=source,
        destination=destination,
        text=text,
        external_id=str(data.get("external_id") or f"mock:{uuid4().hex}")[:128],
        occurred_at=datetime.now(UTC),
        channel="sms",
    )
    return JSONResponse(result.model_dump(mode="json"))


@router.post("/webhooks/unified-sms", include_in_schema=False)
async def unified_sms_webhook(request: Request) -> Response:
    settings = request.app.state.settings
    public_key = settings.unified_sms_public_key or settings.owner_sms_public_key
    if not settings.unified_sms_enabled or not public_key:
        raise HTTPException(404)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY:
            raise HTTPException(413)
    raw = bytes(body)
    if not verified(
        raw,
        request.headers.get("telnyx-signature-ed25519"),
        request.headers.get("telnyx-timestamp"),
        public_key,
    ):
        raise HTTPException(403)
    try:
        data = json.loads(raw)["data"]
        if data["event_type"] != "message.received":
            return {"ok": True}
        payload = data["payload"]
        if payload.get("direction") != "inbound" or payload.get("type") != "SMS":
            return {"ok": True}
        source = normalize_e164(payload["from"]["phone_number"], allow_missing_plus=True)
        destinations = payload["to"]
        destination = (
            normalize_e164(destinations[0]["phone_number"], allow_missing_plus=True)
            if isinstance(destinations, list) and len(destinations) == 1
            else None
        )
        text = payload.get("text")
        event_id, message_id = data["id"], payload["id"]
        if (
            source is None
            or destination is None
            or not isinstance(text, str)
            or not 0 < len(text.strip()) <= 1600
            or not isinstance(event_id, str)
            or not 0 < len(event_id) <= 128
            or not isinstance(message_id, str)
            or not 0 < len(message_id) <= 128
        ):
            return {"ok": True}
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, json.JSONDecodeError):
        raise HTTPException(400) from None
    occurred_raw = payload.get("received_at") or data.get("occurred_at")
    try:
        occurred_at = datetime.fromisoformat(str(occurred_raw).replace("Z", "+00:00"))
        if occurred_at.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError):
        occurred_at = datetime.now(UTC)
    tenants = await _sms_tenants(request)
    route = await _route_inbound(request, tenants, destination, source)
    tenant = route.tenant
    if tenant is None:
        await _hold_unmatched(request, route, source, text.strip(), event_id, occurred_at)
        return {"ok": True, "held": route.kind}
    shared = _shared_texting_number(request.app.state.settings)
    if destination != shared and (
        tenant.owner_sms.messaging_profile_id
        and payload.get("messaging_profile_id") != tenant.owner_sms.messaging_profile_id
    ):
        # A shop's own line has to arrive on that shop's own profile. On the
        # shared number the profile is the deployment's, not any one shop's.
        return {"ok": True}
    if not _allowed_source(request, tenant, source):
        return {"ok": True, "skipped": "not_in_two_number_test"}
    result = await request.app.state.unified_sms_agent.handle_message(
        tenant,
        source=source,
        destination=destination,
        text=text.strip(),
        external_id=event_id,
        occurred_at=occurred_at,
        channel="sms",
    )
    return result.model_dump(mode="json")
