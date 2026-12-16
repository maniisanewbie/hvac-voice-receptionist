"""Signed Telnyx webhook for the conversational SMS agent.

The contract that matters: acknowledge fast, then work. Telnyx retries when the
endpoint takes longer than 2 seconds, so this handler verifies the signature,
stores the inbound row (which is also the duplicate guard), returns 200, and
answers from the stored row in a background task. Delivery receipts are applied
to the outbound row so the admin can show the real status.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.api.routes.owner_sms import verified
from app.core.phone import normalize_e164
from app.sms_chat.agent import _outbound_event_id
from app.sms_chat.send import RECEIPT_STATUS, receipt_update, send_chat_sms
from app.sms_routing import SHOP, resolve_shared_text, shop_names

logger = logging.getLogger(__name__)
router = APIRouter()
MAX_BODY = 16384
_TASKS: set[asyncio.Task] = set()


def _tenant_for(app, tenants, number: str | None):
    if not number:
        return None
    matches = [item for item in tenants if item.owner_sms.sms_number == number]
    return matches[0] if len(matches) == 1 else None


def _shared_number(settings) -> str | None:
    raw = getattr(settings, "sms_shared_number", None)
    return normalize_e164(raw) if raw else None


def _shared_profile(settings) -> str | None:
    return getattr(settings, "sms_shared_profile_id", None)


async def _ask_which_shop(app, tenants, route, phone: str, event_id: str, inbox) -> None:
    """One question to a number that owns more than one shop, then nothing more.

    The owner has to say which shop, so this is the one case where a text with
    no single shop gets an answer. It is sent only when replies are actually
    live; otherwise the row waits in the admin like the others.
    """
    settings = app.state.settings
    names = shop_names(tenants, route.owners)
    if not names:
        return
    body = f"Which shop is this for? {', '.join(names)}. Reply with the shop name."
    if not (getattr(settings, "sms_chat_auto_reply", False) and not getattr(
        settings, "sms_chat_dry_run", True
    )):
        return
    key = f"inbox-ask:{event_id}"
    agent = getattr(app.state, "sms_chat_agent", None)
    sender = getattr(agent, "send", None) if agent is not None else None
    if sender is not None:
        status = await sender(None, phone, body, key)
    else:
        status, _provider_id = await send_chat_sms(settings, None, phone, body, key)
    if status in {"accepted", "sent"} and inbox is not None:
        await inbox.mark_asked(event_id)


async def _hold_unmatched(
    request, tenants, route, phone: str, text: str, event_id: str, occurred_at
) -> JSONResponse:
    """Keep a text that belongs to no single shop. Never answer it."""
    inbox = getattr(request.app.state, "sms_inbox", None)
    if inbox is None:
        logger.warning(
            "Text from %s matches %s and there is no inbox to hold it", phone, route.kind
        )
        return JSONResponse({"ok": True})
    added = await inbox.add(
        event_id,
        phone,
        text,
        route.kind,
        candidates=route.candidates,
        owners=route.owners,
        received_at=occurred_at,
    )
    logger.info(
        "Text from %s held as %s (shops: %s)",
        phone,
        route.kind,
        ",".join(route.candidates) or "none",
    )
    if added and route.needs_owner_choice:
        try:
            await _ask_which_shop(request.app, tenants, route, phone, event_id, inbox)
        except Exception as exc:
            logger.warning("Owner shop question failed (%s)", type(exc).__name__)
    return JSONResponse({"ok": True, "held": route.kind})


async def _answer(app, tenant, phone: str, text: str, event_id: str) -> None:
    try:
        agent = getattr(app.state, "sms_chat_agent", None)
        if agent is None:
            return
        await agent.process(tenant, sender=phone, text=text, event_id=event_id)
    except Exception as exc:  # a failed reply must never crash the worker
        logger.warning(
            "SMS chat background reply failed (%s) for event %s", type(exc).__name__, event_id
        )


@router.post("/webhooks/sms-chat", include_in_schema=False)
async def sms_chat_webhook(request: Request) -> JSONResponse:
    settings = request.app.state.settings
    if not settings.sms_chat_enabled:
        raise HTTPException(status_code=404)
    public_key = settings.unified_sms_public_key or settings.owner_sms_public_key
    if not public_key:
        raise HTTPException(status_code=404)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY:
            raise HTTPException(status_code=413)
    raw = bytes(body)
    if not verified(
        raw,
        request.headers.get("telnyx-signature-ed25519"),
        request.headers.get("telnyx-timestamp"),
        public_key,
    ):
        raise HTTPException(status_code=403)
    try:
        envelope = json.loads(raw)
        data = envelope["data"]
        event_type = data["event_type"]
        payload = data["payload"]
        event_id = data["id"]
        if not isinstance(event_id, str) or not 0 < len(event_id) <= 128:
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=400) from None

    store = getattr(request.app.state, "unified_sms_store", None)
    tenants = await request.app.state.tenants.list_tenants()

    if event_type in RECEIPT_STATUS:
        update = receipt_update({"event_type": event_type, "payload": payload})
        if update is not None and store is not None:
            provider_id, status = update
            to_number = None
            targets = payload.get("to")
            if isinstance(targets, list) and targets and isinstance(targets[0], dict):
                to_number = targets[0].get("phone_number")
            shared = _shared_number(settings)
            candidates = []
            if shared is not None and to_number == shared:
                # A receipt on the shared number names no shop, so try them all:
                # the one holding that provider id is the one that sent it.
                candidates = list(tenants)
            else:
                tenant = _tenant_for(request.app, tenants, to_number)
                candidates = [tenant] if tenant is not None else []
            for tenant in candidates:
                try:
                    await store.apply_receipt(tenant.id, provider_id, status)
                except Exception as exc:
                    logger.warning("Receipt apply failed (%s)", type(exc).__name__)
        return JSONResponse({"ok": True})

    if event_type != "message.received":
        return JSONResponse({"ok": True})
    if payload.get("direction") != "inbound" or payload.get("type") != "SMS":
        return JSONResponse({"ok": True})
    text = payload.get("text")
    try:
        phone = normalize_e164(payload["from"]["phone_number"], allow_missing_plus=True)
        targets = payload["to"]
        destination = (
            normalize_e164(targets[0]["phone_number"], allow_missing_plus=True)
            if isinstance(targets, list) and len(targets) == 1
            else None
        )
    except (KeyError, TypeError, ValueError, IndexError):
        return JSONResponse({"ok": True})
    if phone is None or destination is None or not isinstance(text, str):
        return JSONResponse({"ok": True})
    if not 0 < len(text.strip()) <= 1600:
        return JSONResponse({"ok": True})
    occurred_at = datetime.now(UTC)
    raw_time = payload.get("received_at") or data.get("occurred_at")
    if isinstance(raw_time, str):
        try:
            parsed = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                occurred_at = parsed
        except ValueError:
            pass

    shared = _shared_number(settings)
    if shared is not None and destination == shared:
        # One number carries every shop's texts, so the sender decides the shop.
        route = await resolve_shared_text(tenants, store, phone)
        if route.kind != SHOP or route.tenant is None:
            return await _hold_unmatched(
                request, tenants, route, phone, text.strip(), event_id, occurred_at
            )
        tenant = route.tenant
        # A caller's number is customer data; the log keeps only a stable
        # short digest, which is enough to follow one sender through a log.
        logger.info(
            "Shared number: text from %s routed to shop %s",
            hashlib.sha256(phone.encode()).hexdigest()[:8],
            tenant.id,
        )
    else:
        tenant = _tenant_for(request.app, tenants, destination)
        if tenant is None or store is None:
            return JSONResponse({"ok": True})
        if (
            tenant.owner_sms.messaging_profile_id
            and payload.get("messaging_profile_id")
            and payload.get("messaging_profile_id") != tenant.owner_sms.messaging_profile_id
        ):
            return JSONResponse({"ok": True})
    if store is None:
        return JSONResponse({"ok": True})
    stored = await store.add_event(
        tenant.id,
        phone,
        event_id,
        "message",
        "sms",
        {
            "direction": "inbound",
            "from": phone,
            "to": destination,
            "text": text.strip(),
        },
        occurred_at,
    )
    if not stored:
        # A retry means our first answer never landed. The row is already stored, so
        # returning "duplicate" would leave the customer in permanent silence. If no
        # reply was ever recorded for this text, answer it now, and answer again when
        # the recorded reply says its send failed: nothing reached the customer, so a
        # second attempt cannot text them twice.
        answered = await store.event_by_id(tenant.id, _outbound_event_id(event_id))
        send_failed = answered is not None and str(answered.payload.get("status") or "") == "failed"
        if answered is None or send_failed:
            logger.info(
                "SMS chat retry: the earlier answer failed to send; answering again"
                if send_failed
                else "SMS chat retry: answering a text that was stored but never answered"
            )
            task = asyncio.create_task(_answer(request.app, tenant, phone, text.strip(), event_id))
            _TASKS.add(task)
            task.add_done_callback(_TASKS.discard)
            return JSONResponse({"ok": True, "retried": True})
        return JSONResponse({"ok": True, "duplicate": True})
    task = asyncio.create_task(_answer(request.app, tenant, phone, text.strip(), event_id))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return JSONResponse({"ok": True, "queued": True})
