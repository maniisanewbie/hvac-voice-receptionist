import asyncio
import base64
import math
from array import array
from types import SimpleNamespace

import pytest

from app.voice.greeting_recorder import (
    GreetingTake,
    capture_once,
    checked_pcm,
    normalized_words,
    recording_session,
)


def speech_pcm() -> bytes:
    samples = array("h", (int(1000 * math.sin(i * 0.1)) for i in range(24000 * 3)))
    samples.extend([0] * 12000)
    return samples.tobytes()


def event(kind, **values):
    return SimpleNamespace(type=kind, **values)


class FakeConnection:
    def __init__(self, events):
        self.events = asyncio.Queue()
        for item in events:
            self.events.put_nowait(item)
        self.close_calls = 0
        self.commentaries = []
        self.input_frames = []
        self.session = SimpleNamespace(
            close=self.close,
            instructions=SimpleNamespace(append=self.append),
            input_audio=SimpleNamespace(append=self.input_audio),
        )

    async def recv(self):
        return await self.events.get()

    async def append(self, **kwargs):
        self.commentaries.append(kwargs)

    async def input_audio(self, **kwargs):
        self.input_frames.append(kwargs)

    async def close(self):
        self.close_calls += 1
        self.events.put_nowait(
            event(
                "session.closed",
                reason="close_requested",
                usage=SimpleNamespace(seconds=4.0),
            )
        )


async def test_capture_one_take_and_confirm_provider_close():
    conn = FakeConnection(
        [
            event("session.started", session=SimpleNamespace(id="mock-recording")),
            event("session.output_transcript.delta", delta="Hello there."),
            event("session.output_audio.delta", delta=base64.b64encode(speech_pcm()).decode()),
        ]
    )
    take = await capture_once(conn, "Hello there.")
    assert take.finalized
    assert take.billed_seconds == 4.0
    assert take.session_id == "mock-recording"
    assert conn.close_calls == 1
    assert len(conn.commentaries) == 1
    assert conn.commentaries[0]["delegation_id"] is None
    pcm, checks = checked_pcm(take, "Hello there.")
    assert pcm
    assert checks["transcript_matches"]
    assert checks["quiet_tail_verified"]
    assert checks["clipped_sample_fraction"] == 0


async def test_watchdog_closes_even_without_audio():
    conn = FakeConnection([event("session.started", session=SimpleNamespace(id="mock"))])
    take = await capture_once(conn, "Hello.", max_seconds=0.01, close_grace=0.05)
    assert take.finalized
    assert conn.close_calls == 1
    with pytest.raises(ValueError, match="transcript differs"):
        checked_pcm(take, "Hello.")


async def test_no_automatic_backend_or_retry_on_provider_error():
    conn = FakeConnection(
        [
            event("session.started", session=SimpleNamespace(id="mock")),
            event("error", error=SimpleNamespace(code="mock_failure")),
        ]
    )
    take = await capture_once(conn, "Hello.")
    assert take.errors == ["mock_failure"]
    assert conn.close_calls == 1
    assert len(conn.commentaries) == 1
    with pytest.raises(ValueError, match="Provider reported an error"):
        checked_pcm(take, "Hello.")


async def test_repeated_start_is_not_another_generation():
    conn = FakeConnection(
        [
            event("session.started", session=SimpleNamespace(id="mock")),
            event("session.started", session=SimpleNamespace(id="mock")),
        ]
    )
    take = await capture_once(conn, "Hello.")
    assert len(conn.commentaries) == 1
    assert take.errors == ["ValueError"]
    assert conn.close_calls == 1


@pytest.mark.parametrize(
    "changes, error",
    [
        ({"finalized": False}, "finalization"),
        ({"transcript": "Wrong greeting."}, "transcript differs"),
        ({"pcm": bytearray(b"\x01")}, "invalid PCM16"),
        ({"pcm": bytearray(array("h", [1000] * 72000).tobytes())}, "quiet tail"),
        ({"pcm": bytearray(b"\x00\x00" * 72000)}, "silent"),
    ],
)
def test_bad_take_is_not_installed(changes, error):
    values = dict(pcm=bytearray(speech_pcm()), transcript="Hello.", finalized=True)
    values.update(changes)
    with pytest.raises(ValueError, match=error):
        checked_pcm(GreetingTake(**values), "Hello.")


def test_same_live_model_voice_no_stored_recording_or_responses_backend():
    session = recording_session()
    assert session["model"] == "gpt-live-1"
    assert session["audio"]["output"]["voice"] == "gleam"
    assert session["audio"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert session["store"] is False
    assert session["delegation"] == {"type": "client"}
    assert "No backend is available" in session["instructions"]
    assert normalized_words("HVAC Co.") == normalized_words("H V A C Co")


async def test_cannot_widen_recording_watchdog():
    with pytest.raises(ValueError, match="exceeds"):
        await capture_once(FakeConnection([]), "Hello.", max_seconds=100)


async def test_paid_path_requires_approval_before_credentials_or_network(tmp_path):
    from app.voice.greeting_recorder import generate

    args = SimpleNamespace(output=str(tmp_path / "take.pcm"), billable_approved=False)
    with pytest.raises(ValueError, match="spending approval"):
        await generate(args, {}, "Hello.")
    assert not list(tmp_path.iterdir())


async def test_existing_attempt_cannot_open_another_paid_take(tmp_path):
    from app.voice.greeting_recorder import generate

    output = tmp_path / "take.pcm"
    output.with_suffix(".attempt.json").write_text("{}")
    args = SimpleNamespace(output=str(output), billable_approved=True)
    with pytest.raises(FileExistsError):
        await generate(args, {"approval_message_id": "mock-approval"}, "Hello.")


def test_recorded_assets_fit_existing_greeting_playback_contract():
    import hashlib
    import json
    from pathlib import Path

    from app.business.profile import BusinessProfile
    from app.core.config import Settings
    from app.tenants.models import Tenant
    from app.voice.openai_live import build_sip_accept_session, resolve_greeting_fixture

    root = Path(__file__).resolve().parents[1] / "assets" / "greetings"
    manifest = json.loads((root / "demo-hvac-en-gleam.json").read_text())
    settings = Settings(phone_greeting_fixture_file=str(root / "demo-hvac-en-gleam.pcm"))
    business = BusinessProfile(name="Demo HVAC Co", assistant_name="Alex")
    tenant = Tenant(id="recorded-demo", business=business)
    audio = resolve_greeting_fixture(settings, tenant)
    assert audio is not None
    raw = base64.b64decode(audio, validate=True)
    assert raw == (root / "demo-hvac-en-gleam.pcm").read_bytes()
    assert len(raw) == 307200
    assert (
        "recorded greeting has already played"
        in build_sip_accept_session(settings, tenant)["input"][0]["content"][0]["text"]
    )
    for filename, digest in manifest["sha256"].items():
        assert hashlib.sha256((root / filename).read_bytes()).hexdigest() == digest
    assert manifest["listening_approval"] == "pending"
    assert manifest["finalized"] is True
    assert manifest["billed_seconds"] == 7.0
