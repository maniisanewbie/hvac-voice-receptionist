"""Loopback playback helper: answer-webhook anchoring and failure safety."""

import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from app.telephony import loopback
from tests.telnyx_signing import PUBLIC_KEY, call_event

CALL_CONTROL_ID = "v3:test-leg-id"
MEDIA_URL = "https://api.telnyx.com/v2/media/test-clip.mp3"
ANSWERED = {
    "data": {
        "event_type": "call.answered",
        "payload": {"call_control_id": CALL_CONTROL_ID, "to": "+15551234567"},
    }
}


def _settings(**overrides) -> Settings:
    return Settings(
        realtime_voice_api_key="test", telnyx_call_webhook_public_key=PUBLIC_KEY, **overrides
    )


# -- HTTP layer -------------------------------------------------------------


async def test_playback_start_posts_media_url_with_bearer() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        seen["json"] = json.loads(request.read())
        return httpx.Response(200, json={"data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok = await loopback.start_loopback_playback(
            CALL_CONTROL_ID, api_key="key-1", media_url=MEDIA_URL, client=client
        )

    assert ok is True
    assert seen["url"].endswith(f"/v2/calls/{CALL_CONTROL_ID}/actions/playback_start")
    assert seen["authorization"] == "Bearer key-1"
    assert seen["json"].pop("command_id")
    assert seen["json"] == {"media_url": MEDIA_URL}


@pytest.mark.parametrize("media_name", ["uploaded-clip-id", "b9352808-48b0-454c-b8fd-165aa0ed52de"])
async def test_playback_start_posts_media_storage_name(media_name: str) -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.read()))
        return httpx.Response(200, json={"data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok = await loopback.start_loopback_playback(
            CALL_CONTROL_ID, api_key="test-key", media_url=media_name, client=client
        )

    assert ok is True
    assert seen.pop("command_id")
    assert seen == {"media_name": media_name}


async def test_playback_start_rejection_returns_false(caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"errors": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with caplog.at_level(logging.WARNING):
            ok = await loopback.start_loopback_playback(
                CALL_CONTROL_ID, api_key="key-1", media_url=MEDIA_URL, client=client
            )

    assert ok is False
    assert "422" in caplog.text
    assert "key-1" not in caplog.text
    assert MEDIA_URL not in caplog.text


async def test_playback_start_network_error_returns_false(caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with caplog.at_level(logging.WARNING):
            ok = await loopback.start_loopback_playback(
                CALL_CONTROL_ID, api_key="key-1", media_url=MEDIA_URL, client=client
            )

    assert ok is False
    assert "ConnectError" in caplog.text


# -- Webhook wiring ----------------------------------------------------------


@pytest.fixture
def recorded(monkeypatch):
    calls: list[dict] = []

    async def fake(call_control_id: str, *, api_key: str, media_url: str) -> bool:
        calls.append(
            {"call_control_id": call_control_id, "api_key": api_key, "media_url": media_url}
        )
        return True

    monkeypatch.setattr("app.api.routes.webhooks.start_loopback_playback", fake)
    return calls


def _configured(monkeypatch) -> None:
    # app.state.settings is set during lifespan startup, so patch it only
    # after the TestClient has entered its context.
    monkeypatch.setattr(
        app.state,
        "settings",
        _settings(telnyx_api_key="key-1", telnyx_loopback_playback_url=MEDIA_URL),
    )


def test_answered_event_starts_playback_when_configured(monkeypatch, recorded) -> None:
    with TestClient(app) as client:
        _configured(monkeypatch)
        response = call_event(client, ANSWERED)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert recorded == [
        {"call_control_id": CALL_CONTROL_ID, "api_key": "key-1", "media_url": MEDIA_URL}
    ]


def test_answered_event_without_config_stays_pure_ack(monkeypatch, recorded) -> None:
    with TestClient(app) as client:
        monkeypatch.setattr(app.state, "settings", _settings())
        response = call_event(client, ANSWERED)
    assert response.status_code == 200
    assert recorded == []


def test_other_events_never_start_playback(monkeypatch, recorded) -> None:
    payload = {
        "data": {
            "event_type": "call.initiated",
            "payload": {"call_control_id": CALL_CONTROL_ID},
        }
    }
    with TestClient(app) as client:
        _configured(monkeypatch)
        response = call_event(client, payload)
    assert response.status_code == 200
    assert recorded == []


def test_answered_without_call_control_id_stays_pure_ack(monkeypatch, recorded) -> None:
    payload = {"data": {"event_type": "call.answered", "payload": {}}}
    with TestClient(app) as client:
        _configured(monkeypatch)
        response = call_event(client, payload)
    assert response.status_code == 200
    assert recorded == []


def test_helper_failure_still_acks(monkeypatch) -> None:
    async def failing(call_control_id: str, *, api_key: str, media_url: str) -> bool:
        return False

    monkeypatch.setattr("app.api.routes.webhooks.start_loopback_playback", failing)
    with TestClient(app) as client:
        _configured(monkeypatch)
        response = call_event(client, ANSWERED)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
