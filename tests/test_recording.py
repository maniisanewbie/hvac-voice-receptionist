"""Call recording: record_start helper, webhook wiring, saved-event parsing."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from app.telephony.recording import (
    command_id_for,
    parse_recording_saved,
    start_call_recording,
)
from tests.telnyx_signing import PUBLIC_KEY, call_event

CALL_CONTROL_ID = "v3:test-leg-id"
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


async def test_record_start_posts_channels_and_format_with_bearer() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        seen["json"] = json.loads(request.read())
        return httpx.Response(200, json={"data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok = await start_call_recording(
            CALL_CONTROL_ID,
            api_key="key-1",
            channels="dual",
            recording_format="mp3",
            client=client,
        )
    assert ok is True
    assert seen["url"].endswith(f"/calls/{CALL_CONTROL_ID}/actions/record_start")
    assert seen["authorization"] == "Bearer key-1"
    assert seen["json"] == {
        "channels": "dual",
        "format": "mp3",
        "max_length": 1800,
        "command_id": command_id_for("record_start", CALL_CONTROL_ID),
    }


async def test_record_start_bounds_the_file_to_the_call_cap() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["json"] = json.loads(request.read())
        return httpx.Response(200, json={"data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await start_call_recording(
            CALL_CONTROL_ID, api_key="key-1", max_length_seconds=900, client=client
        )
    assert seen["json"]["max_length"] == 900


async def test_record_start_rejection_returns_false() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"errors": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok = await start_call_recording(CALL_CONTROL_ID, api_key="key-1", client=client)
    assert ok is False


async def test_record_start_network_error_returns_false() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok = await start_call_recording(CALL_CONTROL_ID, api_key="key-1", client=client)
    assert ok is False


# -- saved-event parsing -----------------------------------------------------


def _saved_payload(**payload_overrides) -> dict:
    payload = {
        "call_control_id": CALL_CONTROL_ID,
        "recording_urls": {"mp3": "https://api.telnyx.com/v2/recordings/r1.mp3"},
        "duration_millis": 12345,
    }
    payload.update(payload_overrides)
    return {"data": {"event_type": "call.recording.saved", "payload": payload}}


def test_parse_recording_saved_prefers_authenticated_mp3() -> None:
    saved = parse_recording_saved(_saved_payload())
    assert saved is not None
    assert saved.call_control_id == CALL_CONTROL_ID
    assert saved.recording_url == "https://api.telnyx.com/v2/recordings/r1.mp3"
    assert saved.duration_millis == 12345


def test_parse_recording_saved_falls_back_to_public_urls() -> None:
    saved = parse_recording_saved(
        _saved_payload(
            recording_urls=None,
            public_recording_urls={"wav": "https://example.test/r1.wav"},
        )
    )
    assert saved is not None
    assert saved.recording_url == "https://example.test/r1.wav"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data": {"event_type": "call.answered", "payload": {}}},
        {"data": {"event_type": "call.recording.saved", "payload": {}}},
        "not-a-dict",
    ],
)
def test_parse_recording_saved_ignores_other_events(payload) -> None:
    assert parse_recording_saved(payload) is None


# -- webhook wiring -----------------------------------------------------------


@pytest.fixture
def recorded(monkeypatch):
    calls: list[dict] = []

    async def fake(
        call_control_id: str, *, api_key: str, channels: str, recording_format: str
    ) -> bool:
        calls.append(
            {
                "call_control_id": call_control_id,
                "api_key": api_key,
                "channels": channels,
                "recording_format": recording_format,
            }
        )
        return True

    monkeypatch.setattr("app.api.routes.webhooks.start_call_recording", fake)
    return calls


def test_answered_event_starts_recording_when_enabled(monkeypatch, recorded, tmp_path) -> None:
    # Recording needs the notice clip: without one the caller would be recorded
    # in silence, so the recording is not started (see app/voice/notice.py).
    notice = tmp_path / "notice.pcm"
    notice.write_bytes(b"\x00\x00" * 100)
    with TestClient(app) as client:
        monkeypatch.setattr(
            app.state,
            "settings",
            _settings(
                telnyx_api_key="key-1",
                recording_enabled=True,
                recording_notice_file=str(notice),
            ),
        )
        response = call_event(client, ANSWERED)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert recorded == [
        {
            "call_control_id": CALL_CONTROL_ID,
            "api_key": "key-1",
            "channels": "dual",
            "recording_format": "mp3",
        }
    ]


def test_recording_default_off_stays_pure_ack(monkeypatch, recorded) -> None:
    with TestClient(app) as client:
        monkeypatch.setattr(app.state, "settings", _settings(telnyx_api_key="key-1"))
        response = call_event(client, ANSWERED)
    assert response.status_code == 200
    assert recorded == []


def test_recording_enabled_without_a_notice_clip_records_nothing(monkeypatch, recorded) -> None:
    """RECORDING_ENABLED with no readable notice must not record the caller."""
    with TestClient(app) as client:
        monkeypatch.setattr(
            app.state,
            "settings",
            _settings(telnyx_api_key="key-1", recording_enabled=True),
        )
        response = call_event(client, ANSWERED)
    assert response.status_code == 200
    assert recorded == []


def test_recording_enabled_without_api_key_stays_pure_ack(monkeypatch, recorded) -> None:
    with TestClient(app) as client:
        monkeypatch.setattr(app.state, "settings", _settings(recording_enabled=True))
        response = call_event(client, ANSWERED)
    assert response.status_code == 200
    assert recorded == []


def test_recording_saved_event_acks_and_never_starts_recording(
    monkeypatch, recorded
) -> None:
    with TestClient(app) as client:
        monkeypatch.setattr(
            app.state,
            "settings",
            _settings(telnyx_api_key="key-1", recording_enabled=True),
        )
        response = call_event(client, _saved_payload())
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert recorded == []


async def test_redelivered_answer_reuses_the_same_command_ids() -> None:
    from app.telephony.loopback import start_loopback_playback

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), **json.loads(request.read())})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for _ in range(2):
            await start_call_recording(CALL_CONTROL_ID, api_key="k", client=client)
            await start_loopback_playback(
                CALL_CONTROL_ID, api_key="k", media_url="clip", client=client
            )
        await start_call_recording("v3:other-leg", api_key="k", client=client)
    assert seen[0]["command_id"] == seen[2]["command_id"]
    assert seen[1]["command_id"] == seen[3]["command_id"]
    assert seen[0]["command_id"] != seen[1]["command_id"]
    assert seen[4]["command_id"] != seen[0]["command_id"]
