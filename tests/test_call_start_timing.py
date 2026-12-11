"""Start-of-call timings: the dead air between the answer and the first audio.

These assert the measurement exists and stays free of caller content, and that
the contact-memory read does not sit in series with the sideband connect.
"""

import asyncio

from app.latency_report import summarize
from app.voice.session import SessionEvent
from tests.test_phone_calls import (
    FakeVoice,
    incoming_payload,
    make_service,
    make_tenant,
    sign,
    wait_call,
)

PHASES = {
    "accept",
    "memory_preload",
    "attach",
    "first_event",
    "greeting_send",
    "answer_to_accept",
    "answer_to_attach",
    "answer_to_first_event",
    "answer_to_greeting",
}


class EmptyStore:
    async def contact(self, tenant_id: str, phone: str):
        return None

    async def timeline(self, tenant_id: str, phone: str, limit: int = 0):
        return []


class BlockingStore:
    """A contact store that only answers once the sideband has connected."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.calls = 0

    async def contact(self, tenant_id: str, phone: str):
        self.calls += 1
        await self.started.wait()
        return None

    async def timeline(self, tenant_id: str, phone: str, limit: int = 0):
        return []


async def _run_call(session_id: str, *, store=None):
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    if store is not None:
        service._unified_store = store
    body = incoming_payload(session_id)
    result = await service.receive_webhook(body, sign(body))
    assert result.status == "accepted"
    for _ in range(500):
        voice = provider.voices.get(session_id)
        if voice is not None and voice.started:
            break
        await asyncio.sleep(0.002)
    else:
        raise AssertionError("sideband never started")
    await voice.queue.put(SessionEvent(kind="started"))
    for _ in range(500):
        if voice.greetings:
            break
        await asyncio.sleep(0.002)
    await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
    await wait_call(service, session_id)
    return service, voice


async def test_start_of_call_phases_are_recorded(caplog) -> None:
    caplog.set_level("INFO")
    service, voice = await _run_call("live_timing", store=EmptyStore())

    recorded = {sample["phase"] for sample in service._timing.samples}
    assert PHASES <= recorded
    # The cumulative marks cover the same path the individual steps do.
    totals = {s["phase"]: s["elapsed_ms"] for s in service._timing.samples}
    assert totals["answer_to_accept"] >= totals["accept"]
    assert totals["answer_to_attach"] >= totals["answer_to_accept"]
    assert totals["answer_to_greeting"] >= totals["answer_to_attach"]
    assert voice.greetings, "the greeting command is the moment audio starts"


async def test_timing_lines_carry_no_caller_or_shop_content(caplog) -> None:
    caplog.set_level("INFO")
    await _run_call("live_timing_privacy", store=EmptyStore())

    timing_lines = [r.getMessage() for r in caplog.records if "call_timing" in r.getMessage()]
    assert timing_lines, "the phases are logged for offline aggregation"
    for line in timing_lines:
        assert "+15555550123" not in line
        assert "default HVAC" not in line
        assert line.startswith("call_timing phase=")


async def test_contact_memory_does_not_hold_the_sideband_connect() -> None:
    """The store read and the connect overlap; neither waits out the other.

    The store answers only once `voice.start()` has finished. If the read were
    awaited before the connect, the connect would never run, the store would
    never answer, and no greeting would ever be sent.
    """
    store = BlockingStore()
    original_start = FakeVoice.start

    async def start_then_release(self) -> None:
        await original_start(self)
        store.started.set()

    FakeVoice.start = start_then_release
    try:
        service, voice = await asyncio.wait_for(
            _run_call("live_overlap", store=store), timeout=5.0
        )
    finally:
        FakeVoice.start = original_start

    assert voice.greetings, "the greeting still went out after the overlapped read"
    preloads = [s for s in service._timing.samples if s["phase"] == "memory_preload"]
    assert len(preloads) == 1, "the read ran once, before the greeting"
    assert store.started.is_set(), "the connect ran while the read was pending"


async def test_the_logged_phases_aggregate_offline(caplog) -> None:
    """The lines a live call leaves behind are what `app.latency_report` reads."""
    caplog.set_level("INFO")
    await _run_call("live_timing_report", store=EmptyStore())

    lines = "\n".join(r.getMessage() for r in caplog.records if "call_timing" in r.getMessage())
    summary = summarize(lines)
    for phase in ("accept", "attach", "first_event", "answer_to_greeting"):
        assert phase in summary, phase
        assert summary[phase]["count"] >= 1
        assert summary[phase]["p50_ms"] >= 0
