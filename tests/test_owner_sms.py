"""Owner SMS: disposable Postgres, local signature keys and mocked transports only."""

import asyncio
import base64
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.api.routes.owner_sms import router, verified
from app.core.config import Settings
from app.owner_sms import OwnerSmsWorker, date_window, owner_reply
from app.owner_sms_intents import OwnerIntent, RequestDraft, basic_intent, parse_intent
from app.owner_sms_store import OwnerSmsStore, binding_for
from app.reporting.outbox import ReportOutbox
from app.reporting.sms import SmsCallReporter, send_owner_sms
from app.reporting.sms_text import report_reference
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry, TenantConfigError
from tests.test_dashboard import _call_report

HTTP_CLIENT = httpx.AsyncClient


def shop(identity=None, **route):
    identity = identity or uuid4().hex
    values = dict(
        enabled=True,
        number="+15555550100",
        owner_number="+15555550101",
        messaging_profile_id="synthetic-profile-" + identity,
    )
    values.update(route)
    return Tenant(id=identity, business={"name": "Synthetic Shop"}, owner_sms=values)


def config(dsn=None, **values):
    result = dict(
        _env_file=None,
        call_state_database_url=dsn,
        owner_sms_enabled=True,
        sms_outbound_enabled=True,
        owner_sms_dry_run=False,
        owner_sms_api_key="synthetic-sms-key",
    )
    result.update(values)
    return Settings(**result)


@pytest.fixture(autouse=True)
def no_live_sms(monkeypatch):
    import app.reporting.sms as module

    def forbidden(**kwargs):
        pytest.fail("A real HTTP transport must never be constructed")

    monkeypatch.setattr(module, "AsyncClient", forbidden)


def transport(monkeypatch, response):
    import app.reporting.sms as module

    monkeypatch.setattr(
        module,
        "AsyncClient",
        lambda **kw: HTTP_CLIENT(transport=httpx.MockTransport(response), **kw),
    )


@pytest.fixture
async def dsn():
    value = os.getenv("LOCAL_TEST_POSTGRES_DSN")
    if not value:
        pytest.skip("disposable local Postgres required")
    assert "@127.0.0.1:55432/" in value
    await ReportOutbox(value).initialize()
    await OwnerSmsStore(value).initialize()
    return value


@pytest.mark.parametrize(
    "values,expected",
    [
        ({"owner_sms_enabled": False}, "disabled"),
        ({"owner_sms_dry_run": True}, "dry_run"),
        ({"owner_sms_api_key": None}, "held_configuration"),
        ({}, "held_storage"),
    ],
)
async def test_default_safety_gates_never_construct_http(values, expected):
    assert await send_owner_sms(config(**values), shop(), "key", "hello") == expected


def test_number_binding_validation_and_cross_shop_collisions():
    with pytest.raises(ValidationError):
        shop(owner_number="15555550101")
    with pytest.raises(ValidationError):
        shop(owner_number="+15555550100")
    with pytest.raises(TenantConfigError):
        InMemoryTenantRegistry([shop("a"), shop("b")])
    with pytest.raises(TenantConfigError):
        InMemoryTenantRegistry(
            [shop("a"), shop("b", number="+15555550102", owner_number="+15555550100")]
        )
    assert Settings(_env_file=None).owner_sms_model == "gpt-6-luna"


@pytest.mark.parametrize(
    "message,period",
    [
        ("calls", "four_weeks"),
        ("calls over the month", "four_weeks"),
        ("calls last 4 weeks", "four_weeks"),
        ("calls last 28 days", "four_weeks"),
        ("calls today", "today"),
        ("calls yesterday", "yesterday"),
        ("calls this week", "week"),
    ],
)
def test_periods_are_explicit_and_default_to_rolling_28_days(message, period):
    intent = basic_intent(message)
    assert intent.period == period
    now = datetime(2026, 11, 22, 12, 3, tzinfo=UTC)
    start, end = date_window(shop(), "four_weeks", now)
    assert end == now and end - start == timedelta(days=28)


def test_local_days_cover_dst_and_draft_answers_are_not_accidental_commands():
    tenant = shop().model_copy(
        update={"business": shop().business.model_copy(update={"timezone": "America/New_York"})}
    )
    start, end = date_window(tenant, "today", datetime(2026, 11, 1, 16, tzinfo=UTC))
    assert end - start == timedelta(hours=25)
    draft = RequestDraft(kind="job_order").model_dump(exclude_none=True)
    intent = basic_intent("John Call", draft)
    assert intent.action == "request_draft" and intent.draft.contact_name == "John Call"
    assert intent.draft.kind == "job_order"
    assert basic_intent("DISCARD DRAFT", draft).action == "cancel_draft"


async def test_consent_is_required_and_atomic_budget_is_one_attempt(monkeypatch, dsn):
    tenant, settings = shop(daily_outbound_parts=5), config(dsn)
    store = OwnerSmsStore(dsn)
    assert await send_owner_sms(settings, tenant, "before-opt-in", "hello") == "held_consent"
    await store.subscribe(tenant, True)
    attempts = []

    def respond(request):
        attempts.append(request)
        assert str(request.url) == "https://api.telnyx.com/v2/messages"
        body = json.loads(request.content)
        assert body["from"] == tenant.owner_sms.number
        assert body["to"] == tenant.owner_sms.owner_number
        return httpx.Response(200, json={"data": {"id": "synthetic-provider-id"}})

    transport(monkeypatch, respond)
    results = await asyncio.gather(
        *(send_owner_sms(settings, tenant, "same", "x" * 200) for _ in range(16))
    )
    assert len(attempts) == 2 and "accepted" in results
    intro = json.loads(attempts[0].content)["text"]
    assert "Synthetic Shop Assistant" in intro and "any name you prefer" in intro
    assert "HELP" in intro and "STOP" in intro
    assert await send_owner_sms(settings, tenant, "next", "x" * 200) == "accepted"
    assert await send_owner_sms(settings, tenant, "over", "hi") == "held_budget"
    assert len(attempts) == 3
    await store.subscribe(tenant, False)
    assert await send_owner_sms(settings, tenant, "stopped", "hi") == "opted_out"


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("timeout", "unknown"),
        ("bad-json", "unknown"),
        ("rejected", "failed"),
        ("redirect", "unknown"),
    ],
)
async def test_uncertain_delivery_never_retries(monkeypatch, dsn, mode, expected):
    tenant, settings = shop(), config(dsn)
    await OwnerSmsStore(dsn).subscribe(tenant, True)
    attempts = []

    def respond(request):
        attempts.append(request)
        if "Save this contact" in json.loads(request.content)["text"]:
            return httpx.Response(200, json={"data": {"id": "synthetic-intro"}})
        if mode == "timeout":
            raise httpx.ReadTimeout("synthetic timeout")
        if mode == "bad-json":
            return httpx.Response(200, text="not json")
        return httpx.Response(
            403 if mode == "rejected" else 302, headers={"location": "https://example.invalid/"}
        )

    transport(monkeypatch, respond)
    assert await send_owner_sms(settings, tenant, "one", "hello") == expected
    assert await send_owner_sms(settings, tenant, "one", "hello") == expected
    assert len(attempts) == 2


async def test_opt_out_replay_ordering_clears_drafts_and_confirmation(dsn):
    tenant, store = shop(allow_tone_changes=True), OwnerSmsStore(dsn)
    now = datetime.now(UTC)
    assert await store.consent(tenant, "start", uuid4().hex, True, now)
    await store.save_draft(tenant, {"kind": "purchase_draft", "description": "filters"})
    nonce = await store.propose_tone(tenant, "calm")
    assert await store.consent(tenant, "stop", uuid4().hex, False, now + timedelta(seconds=1))
    assert not (await store.contact(tenant))[0]
    assert not await store.draft(tenant) and not await store.confirm_tone(tenant, nonce)
    assert not await store.consent(tenant, "old-start", uuid4().hex, True, now)
    assert not await store.consent(
        tenant, "equal-start", uuid4().hex, True, now + timedelta(seconds=1)
    )
    assert await store.consent(tenant, "new-start", uuid4().hex, True, now + timedelta(seconds=2))
    assert (await store.contact(tenant))[0]


async def test_request_flow_is_one_question_at_a_time_and_never_real_booking(dsn):
    tenant, store = shop(), OwnerSmsStore(dsn)
    await store.subscribe(tenant, True)
    settings = config(dsn)
    messages = [
        "book a service",
        "John Call",
        "+15555550125",
        "12 Call Road",
        "Customer called about no heat",
        "Tuesday morning",
    ]
    replies = []
    for text in messages:
        replies.append(await owner_reply(tenant, text, settings, store))
    assert "name" in replies[0] and "callback" in replies[1]
    assert "address" in replies[2] and "work" in replies[3]
    assert "window" in replies[4]
    final = replies[5]
    assert len(final) <= 306 and "Tuesday morning" in final
    assert "Not booked, dispatched or purchased." in final
    nonce = re.search(r"CONFIRM ([0-9A-F]{12})", final).group(1)
    other = shop(number="+15555550103", owner_number="+15555550104")
    assert await store.confirm_request(other, nonce) is None
    reply = await owner_reply(tenant, "confirm " + nonce.lower(), settings, store)
    assert "saved for staff action" in reply
    assert await store.confirm_request(tenant, nonce) is None
    now = datetime.now(UTC)
    count, rows = await store.requests(tenant, now - timedelta(days=28), now)
    assert count == 1 and rows[0][2] == "pending_staff"
    assert rows[0][1]["preferred_window"] == "Tuesday morning"
    assert not await store.draft(tenant)


async def test_maximal_draft_never_clips_confirmation_or_disclaimer(dsn):
    tenant, store = shop(), OwnerSmsStore(dsn)
    await store.subscribe(tenant, True)
    draft = RequestDraft(
        contact_name="N" * 80,
        callback_phone="1" * 40,
        service_address="A" * 200,
        description="D" * 300,
        preferred_window="W" * 120,
    )

    async def parser(*args, **kwargs):
        return OwnerIntent(action="request_draft", draft=draft)

    reply = await owner_reply(tenant, "prepare", config(dsn), store, intent_parser=parser)
    assert len(reply) <= 306 and re.search(r"CONFIRM [0-9A-F]{12}", reply)
    assert reply.endswith("Not booked, dispatched or purchased.")


async def test_all_28_day_records_count_before_limit_and_search_is_literal(dsn):
    tenant, foreign = shop(), shop(number="+15555550103", owner_number="+15555550104")
    store, reports = OwnerSmsStore(dsn), ReportOutbox(dsn)
    now = datetime.now(UTC)
    for n in range(65):
        report = _call_report(tenant.id).model_copy(
            update={"call_id": uuid4().hex, "ended_at": now - timedelta(days=27, seconds=n)}
        )
        await reports.enqueue(report, [])
    old = _call_report(tenant.id).model_copy(
        update={"call_id": uuid4().hex, "ended_at": now - timedelta(days=29)}
    )
    await reports.enqueue(old, [])
    for n in range(6):
        await reports.enqueue(
            _call_report(foreign.id).model_copy(
                update={"call_id": uuid4().hex, "ended_at": now - timedelta(seconds=n + 1)}
            ),
            [],
        )
    start, end = now - timedelta(days=28), now
    count, rows = await store.calls(tenant, start, end)
    assert count == 65 and len(rows) == 3
    assert all(row["tenant_id"] == tenant.id for row in rows)
    assert (await store.calls(tenant, start, end, search="%"))[0] == 0
    assert (await store.calls(tenant, start, end, search="Jordan"))[0] == 65
    assert await store.call_detail(tenant, report_reference(old), start=start, end=end) is None
    latest = rows[0]
    ref = report_reference(_call_report(tenant.id).model_validate(latest))
    assert (await store.call_detail(tenant, ref, start=start, end=end))["call_id"] == latest[
        "call_id"
    ]
    assert await store.call_detail(foreign, ref, start=start, end=end) is None
    async with await store._connection() as conn:
        for n in range(25):
            await conn.execute(
                "INSERT INTO owner_sms_requests (tenant,id,details,created_at) "
                "VALUES (%s,%s,%s,%s)",
                (
                    tenant.id,
                    uuid4().hex,
                    Jsonb({"description": "Synthetic filters"}),
                    now - timedelta(days=27, seconds=n),
                ),
            )
    count, rows = await store.requests(tenant, start, end)
    assert count == 25 and len(rows) == 5
    await store.subscribe(tenant, True)
    reply = await owner_reply(tenant, "show requests", config(dsn), store, now=now)
    assert "25 saved requests" in reply and len(reply) <= 306
    assert reply.endswith("Stored request states, not live availability or proof of purchase.")


async def test_tone_proposal_revision_binding_expiry_and_inference_caps(dsn):
    tenant, store = shop(allow_tone_changes=True, daily_model_requests=2), OwnerSmsStore(dsn)
    await store.subscribe(tenant, True)
    nonce = await store.propose_tone(tenant, "formal")
    changed = tenant.model_copy(
        update={"owner_sms": tenant.owner_sms.model_copy(update={"owner_number": "+15555550109"})}
    )
    assert binding_for(changed) != binding_for(tenant)
    assert not await store.confirm_tone(changed, nonce)
    assert await store.confirm_tone(tenant, nonce)
    assert not await store.confirm_tone(tenant, nonce)
    assert (await store.tone(tenant.id)) == ("formal", 1)
    nonce = await store.propose_tone(tenant, "calm")
    async with await store._connection() as conn:
        await conn.execute(
            "UPDATE owner_sms_contacts SET expires_at=%s WHERE tenant=%s",
            (datetime.now(UTC) - timedelta(seconds=1), tenant.id),
        )
    assert not await store.confirm_tone(tenant, nonce)
    assert await store.claim_inference(tenant, "a")
    assert not await store.claim_inference(tenant, "a")
    assert await store.claim_inference(tenant, "b")
    assert not await store.claim_inference(tenant, "c")


async def test_worker_rechecks_configuration_after_model_before_writes(dsn):
    tenant, store = shop(allow_tone_changes=True), OwnerSmsStore(dsn)
    await store.subscribe(tenant, True)
    registry = InMemoryTenantRegistry([tenant])

    async def parser(*args, **kwargs):
        registry._by_id[tenant.id] = tenant.model_copy(update={"enabled": False})
        return OwnerIntent(action="tone", tone="friendly")

    message_id = uuid4().hex
    await store.enqueue(
        tenant,
        message_id,
        uuid4().hex,
        tenant.owner_sms.owner_number,
        tenant.owner_sms.number,
        "change tone friendly",
    )
    worker = OwnerSmsWorker(config(dsn), registry, intent_parser=parser)
    # Other tests may have left no queued rows, but only this tenant is resolvable here.
    for _ in range(20):
        if not await worker.once():
            break
    assert (await store.tone(tenant.id))[0] is None
    async with await store._connection() as conn:
        cursor = await conn.execute(
            "SELECT pending FROM owner_sms_contacts WHERE tenant=%s", (tenant.id,)
        )
        assert (await cursor.fetchone())[0] is None
    disabled = OwnerSmsWorker(config(dsn, owner_sms_enabled=False), registry)
    assert not await disabled.once()


def signed_client(dsn):
    private = Ed25519PrivateKey.generate()
    public = base64.b64encode(private.public_key().public_bytes_raw()).decode()
    app, tenant = FastAPI(), shop()
    app.include_router(router)
    app.state.settings = config(dsn, owner_sms_public_key=public)
    app.state.tenants = InMemoryTenantRegistry([tenant])
    return TestClient(app), private, public, tenant


def incoming(tenant, text="calls"):
    return {
        "data": {
            "id": uuid4().hex,
            "event_type": "message.received",
            "occurred_at": datetime.now(UTC).isoformat(),
            "payload": {
                "id": uuid4().hex,
                "direction": "inbound",
                "messaging_profile_id": tenant.owner_sms.messaging_profile_id,
                "type": "SMS",
                "from": {"phone_number": tenant.owner_sms.owner_number},
                "to": [{"phone_number": tenant.owner_sms.number}],
                "text": text,
            },
        }
    }


def post_signed(client, private, data, *, stamp=None):
    raw = json.dumps(data).encode()
    stamp = str(int(time.time()) if stamp is None else stamp)
    signature = base64.b64encode(private.sign(stamp.encode() + b"|" + raw)).decode()
    return client.post(
        "/webhooks/owner-sms",
        content=raw,
        headers={"telnyx-signature-ed25519": signature, "telnyx-timestamp": stamp},
    )


async def test_signed_webhook_dedupe_unknown_senders_stop_and_start(dsn):
    client, private, public, tenant = signed_client(dsn)
    data = incoming(tenant)
    assert post_signed(client, private, data).status_code == 200
    assert post_signed(client, private, data).status_code == 200
    unknown = incoming(tenant)
    unknown["data"]["payload"]["from"]["phone_number"] = "+15555550999"
    assert post_signed(client, private, unknown).status_code == 200
    assert post_signed(client, private, data, stamp=int(time.time()) - 301).status_code == 403
    assert client.post("/webhooks/owner-sms", content=b"{}").status_code == 403
    assert post_signed(client, private, {"data": None}).status_code == 400
    assert client.post("/webhooks/owner-sms", content=b"x" * 16385).status_code == 413
    store = OwnerSmsStore(dsn)
    async with await store._connection() as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM owner_sms_inbox WHERE tenant=%s", (tenant.id,)
        )
        assert (await cursor.fetchone())[0] == 1
    assert not (await store.contact(tenant))[0]
    assert post_signed(client, private, incoming(tenant, "START")).status_code == 200
    assert (await store.contact(tenant))[0]
    assert post_signed(client, private, incoming(tenant, "CANCEL")).status_code == 200
    assert not (await store.contact(tenant))[0]
    invalid = incoming(tenant, "START")
    invalid["data"]["occurred_at"] = "not a timestamp"
    assert post_signed(client, private, invalid).status_code == 400
    raw = b"synthetic"
    signature = base64.b64encode(private.sign(b"0|" + raw)).decode()
    assert verified(raw, signature, "0", public, now=0)
    assert not verified(raw + b"x", signature, "0", public, now=0)


async def test_typed_model_is_mocked_and_cannot_invent_draft_facts():
    def answer(messages, info):
        assert len(info.output_tools) == 1
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {"action": "request_draft", "draft": {"contact_name": "Invented Customer"}},
                )
            ]
        )

    intent = await parse_intent("book a service", config(), model=FunctionModel(answer))
    assert intent.action == "request_draft" and intent.draft.contact_name is None
    with pytest.raises(ValidationError):
        OwnerIntent(action="send_payment", tenant="foreign")


async def test_reporter_rejects_foreign_tenant_and_remembers_accepted_call(monkeypatch, dsn):
    tenant = shop()
    await OwnerSmsStore(dsn).subscribe(tenant, True)
    transport(monkeypatch, lambda request: httpx.Response(200, json={"data": {"id": "fake"}}))
    reporter = SmsCallReporter(tenant, config(dsn))
    assert await reporter.report(_call_report("foreign")) == "held_tenant"
    report = _call_report(tenant.id)
    assert await reporter.report(report) == "accepted"
    assert (await OwnerSmsStore(dsn).contact(tenant))[1] == report.call_id


def test_a_signed_payload_older_than_five_minutes_is_refused():
    """Replaying an old but correctly signed webhook must not be accepted."""
    private = Ed25519PrivateKey.generate()
    raw_key = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    public = base64.b64encode(raw_key).decode()
    raw = b"synthetic-replay"
    signature = base64.b64encode(private.sign(b"0|" + raw)).decode()
    assert verified(raw, signature, "0", public, now=0)
    assert verified(raw, signature, "0", public, now=299)
    assert not verified(raw, signature, "0", public, now=301)
    assert not verified(raw, signature, "0", public, now=-301)
