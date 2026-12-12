"""Raw signed Telnyx inbound SMS. Unknown senders never enter the conversation."""

import asyncio
import base64
import json
import time
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, HTTPException, Request

from app.owner_sms import START_WORDS, STOP_WORDS
from app.owner_sms_store import OwnerSmsStore

router = APIRouter()


def verified(raw, signature, timestamp, public_key, *, now=None):
    try:
        if not public_key or not signature or not timestamp:
            return False
        if len(timestamp) > 16 or abs((time.time() if now is None else now) - int(timestamp)) > 300:
            return False
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        key.verify(base64.b64decode(signature, validate=True), timestamp.encode() + b"|" + raw)
        return True
    except Exception:
        return False


@router.post("/webhooks/owner-sms", include_in_schema=False)
async def owner_sms_webhook(request: Request):
    settings = request.app.state.settings
    if not settings.owner_sms_public_key:
        raise HTTPException(404)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 16384:
            raise HTTPException(413)
    raw = bytes(body)
    if not verified(
        raw,
        request.headers.get("telnyx-signature-ed25519"),
        request.headers.get("telnyx-timestamp"),
        settings.owner_sms_public_key,
    ):
        raise HTTPException(403)
    try:
        data = json.loads(raw)["data"]
        if data["event_type"] != "message.received":
            return {"ok": True}
        payload = data["payload"]
        if payload.get("direction") != "inbound" or payload.get("type") != "SMS":
            return {"ok": True}
        source = payload["from"]["phone_number"]
        destinations = payload["to"]
        if not isinstance(destinations, list) or len(destinations) != 1:
            return {"ok": True}
        destination = destinations[0]["phone_number"]
        text = payload.get("text")
        event_id, message_id = data["id"], payload["id"]
        if (
            not isinstance(text, str)
            or not 0 < len(text.strip()) <= 1600
            or not isinstance(event_id, str)
            or not 0 < len(event_id) <= 128
            or not isinstance(message_id, str)
            or not 0 < len(message_id) <= 128
        ):
            return {"ok": True}
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        raise HTTPException(400) from None
    tenants = await request.app.state.tenants.list_tenants()
    matches = [
        t
        for t in tenants
        if t.enabled
        and t.owner_sms.enabled
        and t.owner_sms.sms_number == destination
        and t.owner_sms.owner_number == source
    ]
    if len(matches) != 1:
        return {"ok": True}
    tenant = matches[0]
    if (
        tenant.owner_sms.messaging_profile_id
        and payload.get("messaging_profile_id") != tenant.owner_sms.messaging_profile_id
    ):
        return {"ok": True}
    if not settings.call_state_database_url:
        raise HTTPException(503)
    store = OwnerSmsStore(settings.call_state_database_url.get_secret_value())
    try:
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            # Opt-out never waits for a model/queue and works even with master sends off.
            if text.strip().upper() in STOP_WORDS | START_WORDS:
                try:
                    occurred_at = datetime.fromisoformat(
                        payload.get("received_at") or data["occurred_at"]
                    )
                    if occurred_at.tzinfo is None or occurred_at > datetime.now(UTC) + timedelta(
                        seconds=30
                    ):
                        raise ValueError("Invalid consent timestamp")
                except (ValueError, KeyError, TypeError):
                    raise HTTPException(400) from None
                subscribed = text.strip().upper() in START_WORDS
                await store.consent(
                    tenant,
                    message_id,
                    event_id,
                    subscribed,
                    occurred_at,
                    queue_ack=settings.owner_sms_enabled,
                )
            elif settings.owner_sms_enabled:
                await store.enqueue(tenant, message_id, event_id, source, destination, text.strip())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503) from None
    return {"ok": True}
