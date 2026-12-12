"""A shop's texting number is its own number, not its voice number.

The product texts on a toll-free line while calls ring on a local one. These
tests hold the four things that separation has to mean: an inbound text to the
texting number reaches the shop, an inbound text to the voice number does not
become that shop's SMS, a text to any other number is still dropped, and
outbound texts leave from the texting number.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.reporting.sms import SmsCallReporter
from app.sms_chat.send import send_chat_sms
from app.tenants.models import Tenant
from app.unified_sms.store import InMemoryContactMemoryStore
from tests.test_sms_switch import settings
from tests.test_unified_sms import (
    config,
    make_test_app,
    signature_keys,
    signed_message,
)

VOICE = "+13175587752"
TEXTING = "+18776900871"
OWNER = "+918939928333"
CUSTOMER = "+13179349201"
OTHER = "+15550009999"


def shop(text_number: str | None = TEXTING) -> Tenant:
    owner_sms = {
        "enabled": True,
        "number": VOICE,
        "owner_number": OWNER,
        "messaging_profile_id": "servicering-owner-alerts",
    }
    if text_number is not None:
        owner_sms["text_number"] = text_number
    return Tenant(
        id="demo",
        business={"name": "River City Heating & Air", "timezone": "America/Indiana/Indianapolis"},
        phone_numbers=(VOICE,),
        owner_sms=owner_sms,
    )


def webhook(destination: str, text: str = "START", event_id: str = "event-1"):
    keys = signature_keys()
    store = InMemoryContactMemoryStore()
    tenant = shop()
    app = make_test_app(config(unified_sms_public_key=keys[1]), tenant, store)
    client = TestClient(app, base_url="https://testserver")
    now = datetime.now(UTC).isoformat()
    payload = {
        "data": {
            "id": event_id,
            "event_type": "message.received",
            "occurred_at": now,
            "payload": {
                "id": f"message-{event_id}",
                "direction": "inbound",
                "type": "SMS",
                "from": {"phone_number": CUSTOMER},
                "to": [{"phone_number": destination}],
                "text": text,
                "messaging_profile_id": "servicering-owner-alerts",
                "received_at": now,
            },
        }
    }
    raw, headers = signed_message(keys, payload)
    response = client.post("/webhooks/unified-sms", content=raw, headers=headers)
    return response, store


def messages(store: InMemoryContactMemoryStore) -> list:
    return [event for event in store._events.values() if event.kind == "message"]


def test_the_texting_number_and_the_voice_number_are_different():
    tenant = shop()
    assert tenant.owner_sms.number == VOICE
    assert tenant.owner_sms.sms_number == TEXTING


def test_a_shop_without_a_texting_number_still_texts_on_its_own_number():
    tenant = shop(text_number=None)
    assert tenant.owner_sms.sms_number == VOICE


def test_an_inbound_text_to_the_texting_number_reaches_the_shop():
    response, store = webhook(TEXTING, "START")
    assert response.status_code == 200
    assert messages(store), response.json()


def test_an_inbound_text_to_the_voice_number_is_not_stored_as_that_shops_sms():
    response, store = webhook(VOICE, "START")
    assert response.status_code == 200
    assert messages(store) == []


def test_an_inbound_text_to_any_other_number_is_still_dropped():
    response, store = webhook(OTHER, "START")
    assert response.status_code == 200
    assert messages(store) == []


def test_an_owner_alert_is_sent_from_the_texting_number():
    reporter = SmsCallReporter(shop(), settings())
    assert reporter._sender == TEXTING


class Recorder:
    """Stands in for the HTTP client and keeps what would have been sent."""

    def __init__(self) -> None:
        self.posts: list[dict] = []

    async def post(self, url, **kwargs):
        self.posts.append({"url": url, **kwargs})

        class Response:
            status_code = 200

            def json(self):
                return {"data": {"id": "provider-message-id"}}

            text = ""

        return Response()


@pytest.mark.asyncio
async def test_a_chat_reply_leaves_from_the_texting_number():
    recorder = Recorder()
    status, _ = await send_chat_sms(
        settings(sms_outbound_enabled=True),
        shop(),
        CUSTOMER,
        "We can be there at 2pm.",
        "chat:1",
        client=recorder,
    )
    assert status == "accepted"
    assert recorder.posts[0]["json"]["from"] == TEXTING


def test_the_owner_may_not_be_the_texting_number():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        shop(text_number=OWNER)
