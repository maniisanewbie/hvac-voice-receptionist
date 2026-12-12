"""Outbound SMS for the chat agent: one attempt, idempotent, receipts recorded.

Uses Telnyx's Idempotency-Key header so a retried request cannot send the same
text twice, and stores the provider status on the outbound event so the admin
can show sent, delivered, undelivered or filtered instead of a hopeful "sent".
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.core.sms_switch import sms_sending_allowed
from app.tenants.models import Tenant

logger = logging.getLogger(__name__)
SEND_URL = "https://api.telnyx.com/v2/messages"

RECEIPT_STATUS = {
    "message.sent": "sent",
    "message.delivered": "delivered",
    "message.finalized": "delivered",
    "message.undelivered": "undelivered",
    "message.filtered": "filtered",
}


def message_key(event_id: str) -> str:
    return f"chat:{event_id}"[:255]


async def send_chat_sms(
    settings: Any,
    tenant: Tenant | None,
    to_number: str,
    body: str,
    key: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> tuple[str, str]:
    """Send one SMS. Returns (status, provider message id).

    With a shared texting number configured every shop sends from that number
    and profile; without one, the shop's own numbers are used as before.
    """
    if not sms_sending_allowed(settings):
        return "disabled", ""
    api_key = getattr(settings, "unified_sms_api_key", None) or getattr(
        settings, "owner_sms_api_key", None
    )
    shared_number = getattr(settings, "sms_shared_number", None)
    shared_profile = getattr(settings, "sms_shared_profile_id", None)
    from_number = shared_number or (tenant.owner_sms.sms_number if tenant else None)
    profile = shared_profile or (tenant.owner_sms.messaging_profile_id if tenant else None)
    if api_key is None or not profile or not from_number:
        return "held_configuration", ""
    headers = {
        "authorization": f"Bearer {api_key.get_secret_value()}",
        "content-type": "application/json",
        "Idempotency-Key": key,
    }
    payload = {
        "from": from_number,
        "to": to_number,
        "text": body,
        "messaging_profile_id": profile,
    }
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=8)
    try:
        response = await http.post(SEND_URL, json=payload, headers=headers)
        if response.status_code in {200, 201, 202}:
            data = response.json().get("data") or {}
            return "accepted", str(data.get("id") or "")
        logger.warning("SMS send refused (%s)", response.status_code)
        return "failed", ""
    except Exception as exc:
        logger.warning("SMS send error (%s)", type(exc).__name__)
        return "failed", ""
    finally:
        if own_client:
            await http.aclose()


def receipt_update(payload: dict[str, Any]) -> tuple[str, str] | None:
    """Map a delivery-receipt payload to (message id, stored status)."""
    event_type = str(payload.get("event_type") or "")
    status = RECEIPT_STATUS.get(event_type)
    if status is None:
        return None
    data = payload.get("payload") or {}
    message_id = data.get("id")
    if not isinstance(message_id, str) or not message_id:
        return None
    error = data.get("errors") or []
    code = ""
    if isinstance(error, list) and error:
        first = error[0] if isinstance(error[0], dict) else {}
        code = str(first.get("code") or "")
    if code and status in {"undelivered", "filtered"}:
        status = f"{status}:{code}"
    return message_id, status
