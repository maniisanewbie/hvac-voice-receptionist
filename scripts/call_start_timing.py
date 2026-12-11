"""Print the start-of-call critical path, offline, with modelled latencies.

Answers "what sits between the carrier answering and the first audio out".
Every step below is simulated: this measures the shape of the path and what
each step costs, not the real network. The same phase names are logged by a
real call as `call_timing phase=... elapsed_ms=...`, so a live call's numbers
can be aggregated with `python -m app.latency_report <log>`.

Run from the repo root: .venv/bin/python scripts/call_start_timing.py
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.voice.session import SessionEvent  # noqa: E402
from tests.test_phone_calls import (  # noqa: E402
    FakeVoice,
    incoming_payload,
    make_service,
    make_tenant,
    sign,
    wait_call,
)


@dataclass
class Latency:
    """Modelled per-step cost, in seconds. Not measured from a live call."""

    tenant_lookup: float = 0.015  # shop lookup by dialled number
    accept: float = 0.250  # HTTPS accept + session config
    memory_preload: float = 0.200  # one contact read (a known caller reads the timeline too)
    attach: float = 0.300  # sideband websocket connect
    first_event: float = 0.150  # server's first event after connect
    greeting_send: float = 0.030  # commentary append


class SlowStore:
    def __init__(self, delay: float) -> None:
        self.delay = delay

    async def contact(self, tenant_id: str, phone: str):
        await asyncio.sleep(self.delay / 2)
        return None

    async def timeline(self, tenant_id: str, phone: str, limit: int = 0):
        await asyncio.sleep(self.delay / 2)
        return []


async def run(latency: Latency, *, memory: bool = True) -> dict[str, float]:
    service, provider = make_service([make_tenant("default")], default_tenant_id="default")
    if memory:
        service._unified_store = SlowStore(latency.memory_preload)

    registry = service._tenants
    original_list = registry.list_tenants

    async def slow_list():
        await asyncio.sleep(latency.tenant_lookup)
        return await original_list()

    registry.list_tenants = slow_list

    original_accept = provider.accept

    async def slow_accept(tenant, session_id, *, session=None):
        await asyncio.sleep(latency.accept)
        await original_accept(tenant, session_id, session=session)

    provider.accept = slow_accept

    original_start = FakeVoice.start

    async def slow_start(self):
        await asyncio.sleep(latency.attach)
        await original_start(self)

    FakeVoice.start = slow_start
    original_greeting = FakeVoice.send_greeting

    async def slow_greeting(self, text, *, event_id):
        await asyncio.sleep(latency.greeting_send)
        await original_greeting(self, text, event_id=event_id)

    FakeVoice.send_greeting = slow_greeting

    session_id = "live_timing"
    try:
        body = incoming_payload(session_id)
        await service.receive_webhook(body, sign(body))
        for _ in range(2000):
            voice = provider.voices.get(session_id)
            if voice is not None and voice.started:
                break
            await asyncio.sleep(0.002)
        else:
            raise AssertionError("sideband never started")
        await asyncio.sleep(latency.first_event)
        await voice.queue.put(SessionEvent(kind="started"))
        for _ in range(2000):
            if voice.greetings:
                break
            await asyncio.sleep(0.002)
        await voice.queue.put(SessionEvent(kind="ended", detail="hangup"))
        await wait_call(service, session_id)
    finally:
        FakeVoice.start = original_start
        FakeVoice.send_greeting = original_greeting
        registry.list_tenants = original_list

    return {s["phase"]: s["elapsed_ms"] for s in service._timing.samples}


PHASES = [
    "accept",
    "memory_preload",
    "attach",
    "first_event",
    "greeting_send",
    "answer_to_accept",
    "answer_to_attach",
    "answer_to_first_event",
    "answer_to_greeting",
]


def main() -> None:
    latency = Latency()
    with_memory = asyncio.run(run(latency, memory=True))
    print(f"{'phase':<22}{'ms':>10}")
    for phase in PHASES:
        if phase in with_memory:
            print(f"{phase:<22}{with_memory[phase]:>10.1f}")
    print(
        "\nanswer_to_greeting = modelled answer -> greeting command sent.\n"
        "It excludes the model's own time to first audio, which only a live\n"
        "call can measure."
    )


if __name__ == "__main__":
    main()
