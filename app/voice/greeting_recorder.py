"""One approved GPT-Live greeting take, with no backend, dial, or retries.

A dry run is free. --billable-approved is only an execution interlock, not a
spending grant. The operator must verify the user's source approval first.
An exclusive attempt ledger prevents rerunning the same take after a failure.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import math
import re
import sys
import time
import wave
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

SAMPLE_RATE = 24_000
BYTES_PER_SECOND = SAMPLE_RATE * 2
MAX_SESSION_SECONDS = 10.0
CLOSE_GRACE_SECONDS = 2.0
MAX_AUDIO_BYTES = 15 * BYTES_PER_SECOND


@dataclass
class GreetingTake:
    pcm: bytearray = field(default_factory=bytearray)
    transcript: str = ""
    session_id: str | None = None
    billed_seconds: float | None = None
    finalized: bool = False
    close_reason: str | None = None
    errors: list[str] = field(default_factory=list)


def normalized_words(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def frame_levels(pcm: bytes | bytearray) -> list[float]:
    samples = array("h", pcm[: len(pcm) // 2 * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    size = SAMPLE_RATE // 50  # 20 ms
    return [
        math.sqrt(sum(v * v for v in samples[i : i + size]) / len(samples[i : i + size]))
        for i in range(0, len(samples), size)
    ]


def quiet_tail_seconds(pcm: bytes | bytearray) -> float:
    quiet = 0
    for level in reversed(frame_levels(pcm[-BYTES_PER_SECOND:])):
        if level >= 100:
            break
        quiet += 1
    return quiet * 0.02


def checked_pcm(take: GreetingTake, expected: str) -> tuple[bytes, dict[str, Any]]:
    if not take.finalized:
        raise ValueError("Provider finalization was not confirmed; do not retry automatically")
    if take.errors:
        raise ValueError("Provider reported an error; do not retry automatically")
    if normalized_words(take.transcript) != normalized_words(expected):
        raise ValueError("Recorded transcript differs from the intended greeting")
    if not take.pcm or len(take.pcm) % 2:
        raise ValueError("Missing or invalid PCM16 audio")
    if quiet_tail_seconds(take.pcm) < 0.12:
        raise ValueError("No clean quiet tail; the final word may be cut off")
    levels = frame_levels(take.pcm)
    voiced = [i for i, value in enumerate(levels) if value >= 100]
    if not voiced:
        raise ValueError("Recording is silent")
    start = max(0, voiced[0] - 8) * 960
    end = min(len(take.pcm), (voiced[-1] + 11) * 960)
    pcm = bytes(take.pcm[start:end])
    duration = len(pcm) / BYTES_PER_SECOND
    if not 2.0 <= duration <= 12.0:
        raise ValueError("Unexpected greeting length")
    samples = array("h", pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    clipping = sum(abs(value) >= 32760 for value in samples) / len(samples)
    if clipping > 0.005:
        raise ValueError("Recording contains excessive sample clipping")
    return pcm, {
        "audio_seconds": duration,
        "raw_audio_seconds": len(take.pcm) / BYTES_PER_SECOND,
        "sample_rate": SAMPLE_RATE,
        "channels": 1,
        "sample_width_bytes": 2,
        "clipped_sample_fraction": clipping,
        "leading_trim_seconds": start / BYTES_PER_SECOND,
        "quiet_tail_verified": True,
        "transcript_matches": True,
    }


async def capture_once(
    connection: Any,
    greeting: str,
    *,
    max_seconds: float = MAX_SESSION_SECONDS,
    close_grace: float = CLOSE_GRACE_SECONDS,
) -> GreetingTake:
    """The caller opens exactly one connection. Never reconnect or call a backend."""
    if not 0 < max_seconds <= MAX_SESSION_SECONDS:
        raise ValueError("Session time exceeds the local recording limit")
    take = GreetingTake()
    deadline = time.monotonic() + max_seconds
    nudged = False
    silence_task: asyncio.Task[None] | None = None
    try:
        while time.monotonic() < deadline:
            event = await asyncio.wait_for(connection.recv(), deadline - time.monotonic())
            if event.type == "session.started":
                if nudged:
                    raise ValueError("Unexpected repeated session start")
                take.session_id = event.session.id
                nudged = True
                await connection.session.instructions.append(
                    content=(
                        "Immediately say the following greeting exactly once and in full, "
                        f"then remain silent: {greeting}"
                    ),
                    delegation_id=None,
                    event_id="greeting_recording_once",
                )
                silence_task = asyncio.create_task(feed_silence(connection))
            elif event.type == "session.output_audio.delta":
                take.pcm.extend(base64.b64decode(event.delta, validate=True))
                if len(take.pcm) > MAX_AUDIO_BYTES:
                    raise ValueError("Recording exceeded its local audio limit")
            elif event.type == "session.output_transcript.delta":
                take.transcript += event.delta
            elif event.type == "session.usage.updated":
                take.billed_seconds = event.usage.seconds
            elif event.type == "error":
                take.errors.append(event.error.code)
                break
            elif event.type == "session.closed":
                apply_close(take, event)
                return take
            if (
                normalized_words(take.transcript) == normalized_words(greeting)
                and take.pcm
                and quiet_tail_seconds(take.pcm) >= 0.4
            ):
                break
    except TimeoutError:
        pass
    except Exception as exc:
        take.errors.append(type(exc).__name__)
    finally:
        if silence_task is not None:
            silence_task.cancel()
            try:
                await silence_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                take.errors.append(f"input_{type(exc).__name__}")
        if not take.finalized:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(connection.session.close(), 0.5)
            close_deadline = time.monotonic() + close_grace
            try:
                while time.monotonic() < close_deadline:
                    event = await asyncio.wait_for(
                        connection.recv(), close_deadline - time.monotonic()
                    )
                    if event.type == "session.closed":
                        apply_close(take, event)
                        break
                    if event.type == "session.output_audio.delta":
                        chunk = base64.b64decode(event.delta, validate=True)
                        if len(take.pcm) + len(chunk) <= MAX_AUDIO_BYTES:
                            take.pcm.extend(chunk)
                    elif event.type == "session.output_transcript.delta":
                        take.transcript += event.delta
            except Exception as exc:
                take.errors.append(f"close_{type(exc).__name__}")
    return take


async def feed_silence(connection: Any) -> None:
    """GPT-Live needs an active input stream even before a caller speaks."""
    audio = base64.b64encode(bytes(BYTES_PER_SECOND // 10)).decode()
    while True:
        await connection.session.input_audio.append(audio=audio)
        await asyncio.sleep(0.1)


def apply_close(take: GreetingTake, event: Any) -> None:
    take.finalized = True
    take.billed_seconds = event.usage.seconds
    take.close_reason = event.reason


def recording_session() -> dict[str, Any]:
    return {
        "model": "gpt-live-1",
        "audio": {
            "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
            "output": {"voice": "gleam"},
        },
        "store": False,
        "delegation": {"type": "client"},
        "instructions": (
            "You are recording one short receptionist greeting, not conducting a call. "
            "Wait for the exact greeting in the next instruction update. Say those words "
            "verbatim once, then remain silent. Talk warmly to one person at a normal "
            "conversational pace, with connected phrases and no announcer delivery or "
            "exaggerated pauses. "
            "Add no introduction, acknowledgement, sound effects, or closing words. "
            "Backchannel policy: None. Interruption policy: Stop if interrupted. "
            "Delegation policy: Do not generate <|SpawnThinking|>. No backend is available."
        ),
    }


async def generate(args: argparse.Namespace, config: dict[str, Any], greeting: str) -> None:
    output = Path(args.output)
    ledger = output.with_suffix(".attempt.json")
    if output.exists():
        raise ValueError("Output already exists; refusing another paid take")
    approval = config.get("approval_message_id")
    if not args.billable_approved or not approval:
        raise ValueError("Verified user spending approval is required before generation")
    output.parent.mkdir(parents=True, exist_ok=True)
    metadata = {
        "model": "gpt-live-1",
        "voice": "gleam",
        "expected_text": greeting,
        "approval_message_id": approval,
        "attempts": 1,
        "retries": 0,
        "billing_status": "not_yet_checked",
        "status": "attempt_started",
    }
    with ledger.open("x") as stream:
        json.dump(metadata, stream, indent=2)
    api_key = Path(args.api_key_file).read_text().strip()
    async with AsyncOpenAI(api_key=api_key, max_retries=0, timeout=3.0) as client:
        async with asyncio.timeout(15.0):
            async with client.live.connect(
                max_retries=0,
                websocket_connection_options={"open_timeout": 2.0, "close_timeout": 0.25},
            ) as connection:
                await asyncio.wait_for(connection.session.start(session=recording_session()), 0.5)
                take = await capture_once(connection, greeting)
    metadata.update(
        transcript=take.transcript,
        session_id=take.session_id,
        billed_seconds=take.billed_seconds,
        finalized=take.finalized,
        close_reason=take.close_reason,
        errors=take.errors,
        status="captured_pending_validation",
    )
    ledger.write_text(json.dumps(metadata, indent=2) + "\n")
    pcm, checks = checked_pcm(take, greeting)
    output.write_bytes(pcm)
    wav_path = output.with_suffix(".wav")
    with wave.open(str(wav_path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(SAMPLE_RATE)
        stream.writeframes(pcm)
    metadata.update(checks, status="recorded_locally_for_user_review")
    ledger.write_text(json.dumps(metadata, indent=2) + "\n")
    print(json.dumps(metadata | {"pcm_path": str(output), "wav_path": str(wav_path)}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-file", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--api-key-file")
    parser.add_argument("--billable-approved", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    # Same one-take flow and the same spending interlock, for the short notice
    # that has to be spoken at the start of a recorded call.
    parser.add_argument("--text", help="Record this line instead of the greeting")
    args = parser.parse_args()
    config = json.loads(Path(args.config_file).read_text())
    greeting = args.text or (
        f"Thank you for calling {config['business_name']}. "
        f"This is {config['assistant_name']}, the virtual assistant. "
        "How can I help you today?"
    )
    if len(greeting) > 200:
        raise ValueError("This exceeds the one-take recording limit")
    if args.dry_run:
        print(json.dumps({"text": greeting, "session": recording_session(), "billable": False}))
        return
    if not args.api_key_file:
        parser.error("--api-key-file is required for the approved generation")
    asyncio.run(generate(args, config, greeting))


if __name__ == "__main__":
    main()
