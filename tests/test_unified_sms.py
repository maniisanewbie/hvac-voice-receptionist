"""Python-native unified SMS/shared-memory tests. No live SMS or provider calls."""

from __future__ import annotations

import base64
import json
import re
import time
from datetime import UTC, datetime
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent.intake import AppointmentRequest, CallIntake
from app.api.routes.unified_sms import COOKIE_NAME, router
from app.core.config import Settings
from app.reporting.report import CallReport
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry
from app.unified_sms.agent import UnifiedSmsAgent
from app.unified_sms.store import InMemoryContactMemoryStore
from app.unified_sms.voice_context import apply_shared_memory

BUSINESS_NUMBER = "+13175587752"
CUSTOMER_NUMBER = "+13179349201"
OWNER_NUMBER = "+15550001111"


def shop(identity="shop-a", number=BUSINESS_NUMBER, owner=OWNER_NUMBER):
    return Tenant(
        id=identity,
        business={"name": f"Shop {identity[-1].upper()}", "timezone": "America/New_York"},
        owner_sms={
            "enabled": True,
            "number": number,
            "owner_number": owner,
            "messaging_profile_id": f"profile-{identity}",
        },
    )


def config(**values):
    result = dict(
        _env_file=None,
        unified_sms_enabled=True,
        unified_sms_allow_mock=True,
        unified_sms_allow_ephemeral=True,
        unified_sms_auto_reply=False,
        unified_sms_dry_run=True,
        unified_sms_test_customer_number=CUSTOMER_NUMBER,
    )
    result.update(values)
    return Settings(**result)


def make_agent(**settings_values):
    store = InMemoryContactMemoryStore()
    settings = config(**settings_values)
    return store, UnifiedSmsAgent(settings, store), settings


async def sms(agent, tenant, source, text, external_id=""):
    return await agent.handle_message(
        tenant,
        source=source,
        destination=tenant.owner_sms.number,
        text=text,
        external_id=external_id or f"sms-{uuid4().hex}",
    )


def report(call_id, tenant_id="shop-a", intake=None):
    return CallReport(
        call_id=call_id,
        channel="phone",
        tenant_id=tenant_id,
        business_name="Shop A",
        caller_number=CUSTOMER_NUMBER,
        called_number=BUSINESS_NUMBER,
        end_reason="remote",
        billed_seconds=12.0,
        ended_at=datetime(2026, 11, 26, 9, 0, tzinfo=UTC),
        intake=intake or CallIntake(),
        missing_for_booking=[],
        appointment_calendar_ref=None,
    )


async def test_customer_sms_intake_collects_facts_once_and_creates_pending_request():
    store, agent, _ = make_agent()
    tenant = shop()
    result = await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is blowing cold air.")
    assert result.role == "customer"
    assert result.reply == "What is your name?"
    result = await sms(agent, tenant, CUSTOMER_NUMBER, "Alex")
    assert "service address" in result.reply
    result = await sms(agent, tenant, CUSTOMER_NUMBER, "123 Main Street")
    assert "Request received" in result.reply and "Reply to change" in result.reply
    assert result.request_ref
    contact = await store.contact(tenant.id, CUSTOMER_NUMBER)
    assert contact.facts["name"] == "Alex"
    assert contact.facts["service_address"] == "123 Main Street"
    assert "furnace" in contact.facts["issue"].casefold()
    assert contact.facts["callback_phone"] == CUSTOMER_NUMBER
    requests = await store.requests(tenant.id, status="pending_staff_review")
    assert len(requests) == 1
    assert "Alex" in requests[0].description
    assert "123 Main Street" in requests[0].description


async def test_customer_can_send_collected_facts_in_one_message():
    store, agent, _ = make_agent()
    tenant = shop()
    result = await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out.")
    assert result.reply == "What is your name?"
    result = await sms(
        agent,
        tenant,
        CUSTOMER_NUMBER,
        (
            "Name is Test Customer, address 12 Test Street, "
            "callback +13179349201, tomorrow morning is good."
        ),
    )
    assert "Request received" in result.reply and "Reply to change" in result.reply
    contact = await store.contact(tenant.id, CUSTOMER_NUMBER)
    assert contact.facts["name"] == "Test Customer"
    assert contact.facts["service_address"] == "12 Test Street"
    assert contact.facts["callback_phone"] == CUSTOMER_NUMBER


async def test_voice_call_and_sms_share_contact_memory_and_do_not_reask():
    store, agent, _ = make_agent()
    tenant = shop()
    call = report(
        "call-1",
        intake=CallIntake(
            caller_name="Alex",
            callback_phone=CUSTOMER_NUMBER,
            service_address="123 Main Street",
            issue_summary="Furnace is out",
            appointment=AppointmentRequest(preferred_window="today", status="pending_confirmation"),
        ),
    )
    request = await agent.record_call(tenant.id, call)
    assert request is not None
    followup = await sms(agent, tenant, CUSTOMER_NUMBER, "Can someone still come today?")
    assert "Request received" in followup.reply and "Reply to change" in followup.reply
    assert "What is your name" not in followup.reply
    assert "service address" not in followup.reply
    timeline = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    assert {item.kind for item in timeline} >= {"call", "message", "request"}


async def test_voice_call_starts_with_shared_sms_memory():
    store, agent, _ = make_agent()
    tenant = shop()
    await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out.")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Alex")
    await sms(agent, tenant, CUSTOMER_NUMBER, "123 Main Street")

    intake = CallIntake()
    context = await apply_shared_memory(store, tenant.id, CUSTOMER_NUMBER, intake)

    assert intake.caller_name == "Alex"
    assert intake.callback_phone == CUSTOMER_NUMBER
    assert intake.service_address == "123 Main Street"
    assert "furnace" in intake.issue_summary.casefold()
    assert "name: Alex" in context
    assert "service address: 123 Main Street" in context
    assert "furnace is out" in context.casefold()


async def test_voice_call_memory_never_replaces_current_call_facts():
    store, agent, _ = make_agent()
    tenant = shop()
    await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out.")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Alex")
    intake = CallIntake(caller_name="Current Caller", callback_phone="+15550002222")

    await apply_shared_memory(store, tenant.id, CUSTOMER_NUMBER, intake)

    assert intake.caller_name == "Current Caller"
    assert intake.callback_phone == "+15550002222"


async def test_voice_call_without_shared_memory_starts_empty():
    store, _, _ = make_agent()
    intake = CallIntake()

    context = await apply_shared_memory(store, "shop-a", CUSTOMER_NUMBER, intake)

    assert context == ""
    assert intake.missing_for_booking()


async def test_owner_can_get_summary_pending_requests_and_close_one():
    _, agent, _ = make_agent()
    tenant = shop()
    await sms(agent, tenant, CUSTOMER_NUMBER, "My AC stopped working.")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Alex")
    created = await sms(agent, tenant, CUSTOMER_NUMBER, "123 Main Street")
    owner = await sms(agent, tenant, OWNER_NUMBER, "summary today")
    assert "calls" in owner.reply and "SMS" in owner.reply and "1 new requests" in owner.reply
    owner = await sms(agent, tenant, OWNER_NUMBER, "pending")
    assert created.request_ref in owner.reply
    owner = await sms(agent, tenant, OWNER_NUMBER, f"done {created.request_ref}")
    assert owner.reply == f"Ref {created.request_ref} marked done."
    owner = await sms(agent, tenant, OWNER_NUMBER, "pending")
    assert "No pending" in owner.reply


async def test_owner_can_pause_and_resume_customer_auto_replies():
    _, agent, _ = make_agent()
    tenant = shop()
    owner = await sms(agent, tenant, OWNER_NUMBER, "pause")
    assert "paused" in owner.reply.casefold()
    customer = await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out.")
    assert "paused for staff review" in customer.reply
    owner = await sms(agent, tenant, OWNER_NUMBER, "resume")
    assert "resumed" in owner.reply.casefold()
    customer = await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out again.")
    assert "What is your name" in customer.reply or "pending" in customer.reply


async def test_owner_stop_opts_out_and_nothing_is_sent_afterwards():
    store, agent, _ = make_agent()
    tenant = shop()
    stopped = await sms(agent, tenant, OWNER_NUMBER, "STOP")
    assert "not get further texts" in stopped.reply
    contact = await store.contact(tenant.id, OWNER_NUMBER)
    assert contact is not None and contact.opted_out
    after = await sms(agent, tenant, OWNER_NUMBER, "summary today")
    assert after.reply is None and after.skipped == "opted_out"


async def test_owner_stop_works_in_any_case_and_while_paused():
    store, _agent, _ = make_agent()
    tenant = shop()
    await store.set_paused(tenant.id, True)
    for word in ("Stop", "stop.", " STOP "):
        store2, agent2, _ = make_agent()
        tenant2 = shop()
        await store2.set_paused(tenant2.id, True)
        result = await sms(agent2, tenant2, OWNER_NUMBER, word)
        assert "not get further texts" in result.reply, word
        contact = await store2.contact(tenant2.id, OWNER_NUMBER)
        assert contact.opted_out, word


async def test_owner_start_resumes_after_a_stop():
    store, agent, _ = make_agent()
    tenant = shop()
    await sms(agent, tenant, OWNER_NUMBER, "STOP")
    resumed = await sms(agent, tenant, OWNER_NUMBER, "start")
    assert "resumed" in resumed.reply.casefold()
    contact = await store.contact(tenant.id, OWNER_NUMBER)
    assert not contact.opted_out


async def test_customer_cannot_use_owner_controls():
    store, agent, _ = make_agent()
    tenant = shop()
    result = await sms(agent, tenant, CUSTOMER_NUMBER, "pause agent")
    assert "Only the shop owner" in result.reply
    assert not await store.is_paused(tenant.id)


async def test_owner_outbound_text_requires_confirmation_and_dry_run_never_sends():
    store, agent, _ = make_agent()
    tenant = shop()
    draft = await sms(
        agent,
        tenant,
        OWNER_NUMBER,
        f"draft text {CUSTOMER_NUMBER}: We received your request and will call shortly.",
    )
    assert "CONFIRM" in draft.reply
    code = re.search(r"CONFIRM ([A-Z0-9]+)", draft.reply).group(1)
    confirmed = await sms(agent, tenant, OWNER_NUMBER, f"confirm {code}")
    assert "nothing was sent" in confirmed.reply
    saved = await store.draft(tenant.id, code)
    assert saved.status == "confirmed_not_sent_local"


async def test_duplicate_telnyx_sms_delivery_is_idempotent():
    store, agent, _ = make_agent()
    tenant = shop()
    first = await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out.", "external-1")
    duplicate = await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out.", "external-1")
    assert not first.duplicate
    assert duplicate.duplicate
    assert duplicate.skipped == "duplicate"
    timeline = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    assert len([event for event in timeline if event.kind == "message"]) == 2


async def test_shop_a_memory_is_isolated_from_shop_b():
    store, agent, _ = make_agent()
    first = shop("shop-a")
    second = shop("shop-b", number="+13175589999", owner="+15550002222")
    await sms(
        agent, first, CUSTOMER_NUMBER, "My name is Alex and my furnace is out at 123 Main Street."
    )
    other = await sms(agent, second, CUSTOMER_NUMBER, "Can you come today?")
    assert "What is your name" in other.reply or "What HVAC problem" in other.reply
    assert await store.contact(second.id, CUSTOMER_NUMBER) != await store.contact(
        first.id, CUSTOMER_NUMBER
    )


async def test_emergency_sms_gets_safety_script_and_urgent_staff_request():
    store, agent, _ = make_agent()
    tenant = shop()
    result = await sms(
        agent, tenant, CUSTOMER_NUMBER, "I smell gas near my furnace at 123 Main Street."
    )
    assert "leave the building now and call 911" in result.reply.casefold()
    assert "urgent" in result.reply.casefold()
    request = (await store.requests(tenant.id))[0]
    assert request.urgency == "emergency"


class FakeQuestionModel:
    def __init__(self):
        self.calls = []

    async def answer(self, question, context):
        self.calls.append((question, context))
        assert "Alex" in context
        return "Alex reported a furnace issue at 123 Main Street. It is pending staff review."


async def test_owner_natural_language_question_can_use_model_with_shared_context():
    model = FakeQuestionModel()
    store = InMemoryContactMemoryStore()
    settings = config()
    agent = UnifiedSmsAgent(settings, store, model_client=model)
    tenant = shop()
    await sms(
        agent, tenant, CUSTOMER_NUMBER, "My name is Alex and my furnace is out at 123 Main Street."
    )
    answer = await sms(agent, tenant, OWNER_NUMBER, "What did Alex need?")
    assert answer.reply == (
        "Alex reported a furnace issue at 123 Main Street. It is pending staff review."
    )
    assert len(model.calls) == 1


async def test_lowercase_name_phrases_are_captured_and_title_cased():
    store, agent, _ = make_agent()
    tenant = shop()
    result = await sms(
        agent, tenant, CUSTOMER_NUMBER, "my name is alex and my furnace is out at 123 Main Street."
    )
    assert "Request received" in result.reply and "Reply to change" in result.reply
    contact = await store.contact(tenant.id, CUSTOMER_NUMBER)
    assert contact.facts["name"] == "Alex"


async def test_voice_completion_reuses_existing_pending_sms_request():
    store, agent, _ = make_agent()
    tenant = shop()
    first = await sms(
        agent, tenant, CUSTOMER_NUMBER, "my name is alex and my furnace is out at 123 Main Street."
    )
    call = report(
        "call-followup",
        intake=CallIntake(issue_summary="It is getting louder now."),
    )
    request = await agent.record_call(tenant.id, call)
    assert request.request_id == first.request_id
    assert len(await store.requests(tenant.id, status="pending_staff_review")) == 1
    timeline = await store.timeline(tenant.id, CUSTOMER_NUMBER)
    assert any(
        item.kind == "request" and item.payload.get("no_duplicate_request") for item in timeline
    )


async def test_duplicate_voice_completion_does_not_create_second_request():
    store, agent, _ = make_agent()
    tenant = shop()
    call = report(
        "call-repeat",
        intake=CallIntake(
            caller_name="Alex",
            callback_phone=CUSTOMER_NUMBER,
            service_address="123 Main Street",
            issue_summary="Furnace is out",
        ),
    )
    first = await agent.record_call(tenant.id, call)
    second = await agent.record_call(tenant.id, call)
    assert first.request_id == second.request_id
    assert len(await store.requests(tenant.id, status="pending_staff_review")) == 1


async def test_store_persists_shared_memory_across_agent_instances():
    store, first, _ = make_agent()
    tenant = shop()
    await sms(
        first, tenant, CUSTOMER_NUMBER, "My name is Alex and my furnace is out at 123 Main Street."
    )
    second = UnifiedSmsAgent(config(), store)
    followup = await sms(second, tenant, CUSTOMER_NUMBER, "Can someone come today?")
    assert "Request received" in followup.reply and "Reply to change" in followup.reply
    contact = await store.contact(tenant.id, CUSTOMER_NUMBER)
    assert contact.facts["name"] == "Alex"
    assert contact.facts["service_address"] == "123 Main Street"


def make_test_app(settings, tenant, store):
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.tenants = InMemoryTenantRegistry([tenant])
    app.state.unified_sms_store = store
    app.state.unified_sms_agent = UnifiedSmsAgent(settings, store)
    return app


def test_http_viewer_and_mock_api_are_token_protected_and_expose_shared_timeline():
    store = InMemoryContactMemoryStore()
    settings = config(unified_sms_viewer_token="viewer-key")
    tenant = shop()
    app = make_test_app(settings, tenant, store)
    client = TestClient(app, base_url="https://testserver")
    assert client.get("/sms-test", follow_redirects=False).status_code == 303
    login = client.post("/sms-test/login", data={"token": "viewer-key"}, follow_redirects=False)
    assert login.status_code == 303
    assert login.cookies.get(COOKIE_NAME) == "viewer-key"
    page = client.get("/sms-test")
    assert page.status_code == 200
    assert "Unified HVAC SMS test" in page.text
    response = client.post(
        "/sms-test/api/mock",
        json={
            "tenant_id": tenant.id,
            "from": CUSTOMER_NUMBER,
            "to": BUSINESS_NUMBER,
            "text": "My furnace is out.",
            "external_id": "http-1",
        },
    )
    assert response.status_code == 200
    assert "What is your name" in response.json()["reply"]
    state = client.get("/sms-test/api/state").json()
    assert state["requests"] == []
    assert any(event["payload"].get("text") == "My furnace is out." for event in state["events"])
    assert state["dry_run"] is True
    assert state["auto_reply"] is False


def signed_message(public_private, payload):
    private, _ = public_private
    raw = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    signature = base64.b64encode(private.sign(timestamp.encode() + b"|" + raw)).decode()
    return raw, {
        "telnyx-signature-ed25519": signature,
        "telnyx-timestamp": timestamp,
        "content-type": "application/json",
    }


def signature_keys():
    private = Ed25519PrivateKey.generate()
    public = base64.b64encode(
        private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
    ).decode()
    return private, public


def test_signed_webhook_routes_customer_message_and_stays_local_only():
    keys = signature_keys()
    store = InMemoryContactMemoryStore()
    settings = config(unified_sms_public_key=keys[1], unified_sms_viewer_token="viewer-key")
    tenant = shop()
    app = make_test_app(settings, tenant, store)
    client = TestClient(app, base_url="https://testserver")
    now = datetime.now(UTC).isoformat()
    payload = {
        "data": {
            "id": "event-1",
            "event_type": "message.received",
            "occurred_at": now,
            "payload": {
                "id": "message-1",
                "direction": "inbound",
                "type": "SMS",
                "from": {"phone_number": CUSTOMER_NUMBER},
                "to": [{"phone_number": BUSINESS_NUMBER}],
                "text": "My furnace is out.",
                "messaging_profile_id": "profile-shop-a",
                "received_at": now,
            },
        }
    }
    raw, headers = signed_message(keys, payload)
    assert client.post("/webhooks/unified-sms", content=raw, headers=headers).status_code == 200
    body = client.post("/webhooks/unified-sms", content=raw, headers=headers).json()
    assert body["duplicate"] is True
    timeline = [event for event in store._events.values() if event.kind == "message"]
    assert len(timeline) == 2
    assert all(not event.payload.get("status") == "accepted" for event in timeline)


def test_wrong_signature_and_non_test_customer_do_not_enter_memory():
    keys = signature_keys()
    store = InMemoryContactMemoryStore()
    settings = config(unified_sms_public_key=keys[1])
    tenant = shop()
    client = TestClient(make_test_app(settings, tenant, store), base_url="https://testserver")
    assert client.post("/webhooks/unified-sms", content=b"{}").status_code == 403
    payload = {
        "data": {
            "id": "event-2",
            "event_type": "message.received",
            "payload": {
                "id": "message-2",
                "direction": "inbound",
                "type": "SMS",
                "from": {"phone_number": "+15559999999"},
                "to": [{"phone_number": BUSINESS_NUMBER}],
                "text": "not in the test",
                "messaging_profile_id": "profile-shop-a",
            },
        }
    }
    raw, headers = signed_message(keys, payload)
    assert client.post("/webhooks/unified-sms", content=raw, headers=headers).json() == {
        "ok": True,
        "skipped": "not_in_two_number_test",
    }
    assert store._events == {}


def test_login_works_when_the_ingress_hides_the_public_host():
    """The origin header cannot be matched behind the ingress, so it is logged.

    The token is the actual credential here, so a token-holder still gets in
    and a wrong token is still refused.
    """
    settings = config(unified_sms_viewer_token="viewer-key")
    tenant = shop()
    client = TestClient(
        make_test_app(settings, tenant, InMemoryContactMemoryStore()),
        base_url="https://testserver",
    )
    headers = {
        "origin": "https://public.example",
        "host": "10.0.0.7:8000",
        "x-forwarded-host": "servicering-hvac3--latest.internal",
    }
    ok = client.post(
        "/sms-test/login",
        data={"token": "viewer-key"},
        headers=headers,
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.cookies.get(COOKIE_NAME) == "viewer-key"
    wrong = client.post(
        "/sms-test/login",
        data={"token": "not-the-token"},
        headers=headers,
        follow_redirects=False,
    )
    assert wrong.status_code == 403


def test_the_sms_test_page_carries_a_policy_that_still_allows_its_own_script():
    settings = config(unified_sms_viewer_token="viewer-key")
    client = TestClient(
        make_test_app(settings, shop(), InMemoryContactMemoryStore()), base_url="https://testserver"
    )
    response = client.get("/sms-test/login")
    assert response.status_code == 200
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    policy = response.headers["content-security-policy"]
    assert "script-src 'self' 'unsafe-inline'" in policy
    assert "frame-ancestors 'none'" in policy


async def test_a_customer_text_records_the_callback_number_they_give():
    """A number offered in a sentence used to be dropped: the command pattern
    shadowed the extractor, so the shop called back on the sender's own line."""
    store, agent, _ = make_agent()
    tenant = shop()
    await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out and the heat is gone.")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Name is Dana Cole")
    await sms(agent, tenant, CUSTOMER_NUMBER, "18 Oak Street")
    result = await sms(agent, tenant, CUSTOMER_NUMBER, "Please call me back at +1 555 010 3434.")
    assert result.role == "customer"
    contact = await store.contact(tenant.id, CUSTOMER_NUMBER)
    assert contact.facts["callback_phone"] == "+15550103434"


async def test_a_callback_number_given_before_the_request_is_on_the_owner_alert():
    store, agent, _ = make_agent()
    tenant = shop()
    await sms(agent, tenant, CUSTOMER_NUMBER, "AC not cooling. Call me on (555) 010-7788.")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Name is Dana Cole")
    await sms(agent, tenant, CUSTOMER_NUMBER, "18 Oak Street")
    contact = await store.contact(tenant.id, CUSTOMER_NUMBER)
    assert contact.facts["callback_phone"] == "+15550107788"
    requests = await store.requests(tenant.id, status="pending_staff_review")
    assert requests and "5550107788" in requests[0].description


async def test_an_address_is_not_mistaken_for_a_callback_number():
    store, agent, _ = make_agent()
    tenant = shop()
    await sms(agent, tenant, CUSTOMER_NUMBER, "My furnace is out.")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Name is Dana Cole")
    await sms(agent, tenant, CUSTOMER_NUMBER, "Call me at 18 Oak Street tomorrow")
    contact = await store.contact(tenant.id, CUSTOMER_NUMBER)
    assert contact.facts["callback_phone"] == CUSTOMER_NUMBER
