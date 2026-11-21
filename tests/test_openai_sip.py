import asyncio
import base64
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock

import httpx2
import pytest
from openai import (
    APITimeoutError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
)
from pydantic import SecretStr

from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.telephony.openai_sip import (
    IncomingSipCall,
    InvalidWebhookError,
    MalformedWebhookError,
    OpenAISipCallControl,
    OpenAISipProvider,
    parse_incoming_call,
)
from app.telephony.sip import SipHeader
from app.tenants.models import Tenant

SECRET = "whsec_" + base64.b64encode(b"test-secret-key-32-bytes-padding!"[:32]).decode()


def sign(body: bytes, secret: str = SECRET, ts: int | None = None, msg_id: str = "evt_1") -> dict:
    ts = ts or int(time.time())
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signature = base64.b64encode(
        hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    ).decode()
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{signature}",
    }


def incoming_payload(**data_overrides) -> bytes:
    data = {
        "type": "sip",
        "session_id": "live_abc",
        "sip_headers": [{"name": "From", "value": "<sip:+15555550123@x.com>"}],
        "sip_media_security": "srtp",
    }
    data.update(data_overrides)
    return json.dumps(
        {"object": "event", "id": "evt_1", "type": "live.transport.incoming", "data": data}
    ).encode()


def test_parse_transport_incoming() -> None:
    call = parse_incoming_call(incoming_payload())
    assert isinstance(call, IncomingSipCall)
    assert call.event_id == "evt_1"
    assert call.session_id == "live_abc"
    assert call.sip_headers == (SipHeader(name="From", value="<sip:+15555550123@x.com>"),)
    assert call.media_security == "srtp"


def test_parse_legacy_call_incoming() -> None:
    payload = json.dumps(
        {
            "object": "event",
            "id": "evt_2",
            "type": "live.call.incoming",
            "data": {"session_id": "live_legacy"},
        }
    ).encode()
    call = parse_incoming_call(payload)
    assert call is not None and call.session_id == "live_legacy"
    assert call.sip_headers == ()


def test_parse_non_sip_transport_ignored() -> None:
    call = parse_incoming_call(incoming_payload(type="websocket"))
    assert call is None


def test_parse_other_event_ignored() -> None:
    payload = json.dumps({"type": "live.session.ended", "data": {}}).encode()
    assert parse_incoming_call(payload) is None


def test_parse_missing_session_id() -> None:
    with pytest.raises(MalformedWebhookError):
        parse_incoming_call(incoming_payload(session_id="  "))


def test_parse_bad_json() -> None:
    with pytest.raises(MalformedWebhookError):
        parse_incoming_call(b"{nope")


def make_provider() -> OpenAISipProvider:
    return OpenAISipProvider(Settings(realtime_voice_api_key="test"))


def make_tenant(**overrides) -> Tenant:
    return Tenant(id="t1", business=BusinessProfile(name="B"), **overrides)


async def test_verify_webhook_valid() -> None:
    provider = make_provider()
    body = incoming_payload()
    provider.verify_webhook(body, sign(body), secret=SecretStr(SECRET), tenant=None)
    await provider.aclose()


async def test_verify_webhook_tampered() -> None:
    provider = make_provider()
    body = incoming_payload()
    headers = sign(body)
    with pytest.raises(InvalidWebhookError):
        provider.verify_webhook(body + b"x", headers, secret=SecretStr(SECRET), tenant=None)
    await provider.aclose()


async def test_verify_webhook_stale() -> None:
    provider = make_provider()
    body = incoming_payload()
    headers = sign(body, ts=int(time.time()) - 400)
    with pytest.raises(InvalidWebhookError):
        provider.verify_webhook(body, headers, secret=SecretStr(SECRET), tenant=None)
    await provider.aclose()


async def test_verify_webhook_missing_headers() -> None:
    provider = make_provider()
    with pytest.raises(InvalidWebhookError):
        provider.verify_webhook(incoming_payload(), {}, secret=SecretStr(SECRET), tenant=None)
    await provider.aclose()


class FakeSessionsAPI:
    def __init__(self) -> None:
        self.refer = AsyncMock()
        self.hangup = AsyncMock()
        self.accept = AsyncMock()
        self.reject = AsyncMock()


class FakeLiveResource:
    def __init__(self) -> None:
        self.sessions = FakeSessionsAPI()


class FakeClient:
    def __init__(self) -> None:
        self.live = FakeLiveResource()


def api_error(status: int, code: str = "bad") -> Exception:
    req = httpx2.Request("POST", "http://api.test")
    resp = httpx2.Response(status, request=req)
    cls = {400: BadRequestError, 404: NotFoundError, 500: InternalServerError}.get(
        status, BadRequestError
    )
    return cls("err", response=resp, body={"code": code})


async def test_delayed_transfer_sends_one_refer() -> None:
    client = FakeClient()
    control = OpenAISipCallControl(
        client, "live_1", transfer_target_uri="tel:+15555550199", transfer_delay_seconds=0
    )
    await control.transfer_to_staff()
    assert control.transfer_state == "scheduled"
    await asyncio.sleep(0.05)

    client.live.sessions.refer.assert_awaited_once_with("live_1", target_uri="tel:+15555550199")
    assert control.transfer_state == "requested"
    assert await control.transfer_now() == "requested"
    assert client.live.sessions.refer.await_count == 1


async def test_transfer_to_staff_without_target_raises() -> None:
    control = OpenAISipCallControl(FakeClient(), "live_1", transfer_target_uri=None)
    with pytest.raises(RuntimeError):
        await control.transfer_to_staff()
    assert not control.can_transfer


async def test_transfer_client_error_fails_and_notifies() -> None:
    client = FakeClient()
    client.live.sessions.refer.side_effect = api_error(400, "invalid_uri")
    calls = []

    async def on_failed() -> None:
        calls.append(1)

    control = OpenAISipCallControl(
        client,
        "live_1",
        transfer_target_uri="tel:+15555550199",
        on_transfer_failed=on_failed,
    )
    assert await control.transfer_now() == "failed"
    assert calls == [1]
    assert not control.can_transfer
    assert client.live.sessions.refer.await_count == 1


async def test_transfer_timeout_and_5xx_are_unknown() -> None:
    client = FakeClient()
    client.live.sessions.refer.side_effect = APITimeoutError(
        request=httpx2.Request("POST", "http://x")
    )
    calls = []
    control = OpenAISipCallControl(
        client,
        "live_1",
        transfer_target_uri="tel:+15555550199",
        on_transfer_failed=lambda: calls.append(1) or asyncio.sleep(0),
    )
    assert await control.transfer_now() == "unknown"
    assert calls == []

    client2 = FakeClient()
    client2.live.sessions.refer.side_effect = api_error(503, "upstream")
    control2 = OpenAISipCallControl(client2, "live_2", transfer_target_uri="tel:+15555550199")
    assert await control2.transfer_now() == "unknown"
    assert client2.live.sessions.refer.await_count == 1


async def test_transfer_session_not_found_ends_call() -> None:
    client = FakeClient()
    client.live.sessions.refer.side_effect = api_error(404, "session_id_not_found")
    calls = []
    control = OpenAISipCallControl(
        client,
        "live_1",
        transfer_target_uri="tel:+15555550199",
        on_transfer_failed=lambda: calls.append(1) or asyncio.sleep(0),
    )
    assert await control.transfer_now() == "failed"
    assert calls == []
    await control.hang_up()
    assert client.live.sessions.hangup.await_count == 0


async def test_aclose_cancels_scheduled_transfer() -> None:
    client = FakeClient()
    control = OpenAISipCallControl(
        client, "live_1", transfer_target_uri="tel:+15555550199", transfer_delay_seconds=60
    )
    await control.transfer_to_staff()
    await control.aclose()
    assert control.transfer_state == "none"
    assert client.live.sessions.refer.await_count == 0


async def test_hang_up_idempotent_and_swallows_errors() -> None:
    client = FakeClient()
    control = OpenAISipCallControl(client, "live_1", transfer_target_uri=None)
    await control.hang_up()
    await control.hang_up()
    assert client.live.sessions.hangup.await_count == 1

    client2 = FakeClient()
    client2.live.sessions.hangup.side_effect = api_error(500, "boom")
    control2 = OpenAISipCallControl(client2, "live_2", transfer_target_uri=None)
    await control2.hang_up()  # must not raise
    client2.live.sessions.hangup.side_effect = api_error(404, "session_id_not_found")
    control3 = OpenAISipCallControl(client2, "live_3", transfer_target_uri=None)
    await control3.hang_up()  # swallowed silently


def test_parse_other_event_shapes_ignored() -> None:
    assert (
        parse_incoming_call(json.dumps({"type": "batch.completed", "data": ["x"]}).encode()) is None
    )
    assert (
        parse_incoming_call(
            json.dumps({"type": "response.completed", "id": 5, "data": "x"}).encode()
        )
        is None
    )


def test_parse_array_payload_malformed() -> None:
    with pytest.raises(MalformedWebhookError):
        parse_incoming_call(b"[1, 2, 3]")


async def test_refer_404_other_code_fails_and_notifies() -> None:
    client = FakeClient()
    client.live.sessions.refer.side_effect = api_error(404, "other")
    calls = []

    async def on_failed() -> None:
        calls.append(1)

    control = OpenAISipCallControl(
        client,
        "live_1",
        transfer_target_uri="tel:+15555550199",
        on_transfer_failed=on_failed,
    )
    assert await control.transfer_now() == "failed"
    assert calls == [1]
    await control.hang_up()
    assert client.live.sessions.hangup.await_count == 1


async def test_hangup_404_other_code_does_not_raise() -> None:
    client = FakeClient()
    client.live.sessions.hangup.side_effect = api_error(404, "other")
    control = OpenAISipCallControl(client, "live_1", transfer_target_uri=None)
    await control.hang_up()


async def test_transfer_now_after_hangup_sends_no_refer() -> None:
    client = FakeClient()
    control = OpenAISipCallControl(client, "live_1", transfer_target_uri="tel:+15555550199")
    await control.hang_up()
    assert await control.transfer_now() == "none"
    assert client.live.sessions.refer.await_count == 0


async def test_cancelled_inflight_refer_has_unknown_outcome() -> None:
    client = FakeClient()
    entered = asyncio.Event()

    async def refer(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    client.live.sessions.refer.side_effect = refer
    control = OpenAISipCallControl(
        client, "live_cancel", transfer_target_uri="tel:+15555550199", transfer_delay_seconds=0
    )
    await control.transfer_to_staff()
    await entered.wait()
    await control.aclose()
    assert control.transfer_state == "unknown"
    await control.transfer_now()
    assert client.live.sessions.refer.call_count == 1

