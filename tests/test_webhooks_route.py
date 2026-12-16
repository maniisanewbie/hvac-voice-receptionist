from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.calls.phone import WebhookResult
from app.main import app
from tests.telnyx_signing import PUBLIC_KEY, call_event, headers


class StubService:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, object, str | None]] = []
        self.result = WebhookResult(http_status=200, status="accepted")

    async def receive_webhook(self, payload, headers, *, tenant_id=None):
        self.calls.append((payload, headers, tenant_id))
        return self.result


def test_webhook_phone_disabled_returns_503() -> None:
    with TestClient(app) as client:
        app.state.phone_calls = None
        response = client.post("/webhooks/openai", content=b"{}")
    assert response.status_code == 503
    assert response.json() == {"status": "not_configured"}


def test_webhook_passes_body_headers_and_tenant() -> None:
    service = StubService()
    with TestClient(app) as client:
        app.state.phone_calls = service
        response = client.post(
            "/webhooks/openai/acme",
            content=b'{"type":"x"}',
            headers={"webhook-id": "evt_1"},
        )
    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}
    assert len(service.calls) == 1
    body, headers, tenant_id = service.calls[0]
    assert body == b'{"type":"x"}'
    assert headers.get("webhook-id") == "evt_1"
    assert tenant_id == "acme"


def test_webhook_maps_result_status() -> None:
    service = StubService()
    service.result = WebhookResult(http_status=401, status="invalid_signature")
    with TestClient(app) as client:
        app.state.phone_calls = service
        response = client.post("/webhooks/openai", content=b"{}")
    assert response.status_code == 401
    assert response.json() == {"status": "invalid_signature"}


def test_webhook_oversized_body_413() -> None:
    service = StubService()
    with TestClient(app) as client:
        app.state.phone_calls = service
        response = client.post("/webhooks/openai", content=b"x" * (1_048_576 + 1))
    assert response.status_code == 413
    assert response.json() == {"status": "too_large"}
    assert service.calls == []


async def test_chunked_webhook_stops_reading_at_size_limit() -> None:
    from fastapi import Request

    from app.api.routes.webhooks import MAX_WEBHOOK_BYTES, _receive
    from app.main import create_app

    test_app = create_app()
    service = StubService()
    test_app.state.phone_calls = service
    reads = 0

    async def receive():
        nonlocal reads
        reads += 1
        assert reads <= 2, "The oversized body must not be read to completion"
        return {
            "type": "http.request",
            "body": b"x" * (MAX_WEBHOOK_BYTES // 2 + 1),
            "more_body": True,
        }

    request = Request({"type": "http", "headers": [], "app": test_app}, receive=receive)
    result = await _receive(request, tenant_id=None)
    assert result.status_code == 413
    assert reads == 2
    assert not service.calls



def test_telnyx_webhook_acknowledges_without_logging_payload(caplog) -> None:
    import logging

    with TestClient(app) as client:
        app.state.settings = app.state.settings.model_copy(
            update={"telnyx_call_webhook_public_key": PUBLIC_KEY}
        )
        with caplog.at_level(logging.INFO):
            response = call_event(
                client,
                {
                    "data": {
                        "event_type": "call.initiated",
                        "payload": {"to": "+13175587752", "from": "+13175587752"},
                    }
                },
            )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "call.initiated" in messages
    assert "3175587752" not in messages


def test_telnyx_webhook_tolerates_malformed_body() -> None:
    with TestClient(app) as client:
        app.state.settings = app.state.settings.model_copy(
            update={"telnyx_call_webhook_public_key": PUBLIC_KEY}
        )
        response = client.post(
            "/webhooks/telnyx", content=b"not json", headers=headers(b"not json")
        )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unsigned_telnyx_request_is_refused():
    with TestClient(app) as client:
        app.state.settings = app.state.settings.model_copy(
            update={"telnyx_call_webhook_public_key": PUBLIC_KEY}
        )
        assert client.post("/webhooks/telnyx", content=b"{}").status_code == 403


def test_a_telnyx_hangup_is_not_treated_as_the_end_of_the_call():
    """The OpenAI end event writes the report; a leg hangup only gets acknowledged."""
    started: list[str] = []

    async def fake_record(*args, **kwargs):
        started.append("record")
        return True

    async def fake_play(*args, **kwargs):
        started.append("play")
        return True

    import app.api.routes.webhooks as webhooks_module

    original_record = webhooks_module.start_call_recording
    original_play = webhooks_module.start_loopback_playback
    webhooks_module.start_call_recording = fake_record
    webhooks_module.start_loopback_playback = fake_play
    try:
        with TestClient(app) as client:
            app.state.settings = app.state.settings.model_copy(
                update={
                    "telnyx_call_webhook_public_key": PUBLIC_KEY,
                    "telnyx_api_key": "telnyx-key",
                    "recording_enabled": True,
                    "telnyx_loopback_playback_url": "https://media.example.test/clip.mp3",
                }
            )
            response = call_event(
                client,
                {
                    "data": {
                        "event_type": "call.hangup",
                        "payload": {"call_control_id": "v3:leg-1"},
                    }
                },
            )
    finally:
        webhooks_module.start_call_recording = original_record
        webhooks_module.start_loopback_playback = original_play

    assert response.status_code == 200 and response.json() == {"status": "ok"}
    assert started == []


def _answered(tmp_path, notice_bytes: bytes):
    """Send one call.answered event and report whether recording started."""
    started: list[str] = []

    async def fake_record(*args, **kwargs):
        started.append("record")
        return True

    import app.api.routes.webhooks as webhooks_module

    original_record = webhooks_module.start_call_recording
    webhooks_module.start_call_recording = fake_record
    notice = tmp_path / "notice.pcm"
    notice.write_bytes(notice_bytes)
    try:
        with TestClient(app) as client:
            app.state.settings = app.state.settings.model_copy(
                update={
                    "telnyx_call_webhook_public_key": PUBLIC_KEY,
                    "telnyx_api_key": SecretStr("telnyx-key"),
                    "recording_enabled": True,
                    "recording_notice_file": str(notice),
                }
            )
            call_event(
                client,
                {
                    "data": {
                        "event_type": "call.answered",
                        "payload": {"call_control_id": "v3:leg-2"},
                    }
                },
            )
    finally:
        webhooks_module.start_call_recording = original_record
    return started


def test_a_readable_notice_lets_the_recording_start(tmp_path) -> None:
    assert _answered(tmp_path, b"\x00\x00" * 100) == ["record"]


def test_no_readable_notice_means_no_recording(tmp_path) -> None:
    """A caller must never be recorded with no notice: record nothing instead."""
    assert _answered(tmp_path, b"") == []
