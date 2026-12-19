"""A browser session always saves a known duration.

Before this, /ws/voice reported with no billed_seconds, so the saved report
carried None and `tenant_trial_usage_seconds` raised for that shop on every
later read. These tests pin the figure the session saves.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

from starlette.websockets import WebSocketState

from app.api.websocket import voice as voice_module
from app.api.websocket.voice import billed_seconds_for_session


def test_the_provider_usage_event_is_the_billed_figure() -> None:
    assert (
        billed_seconds_for_session(
            last_usage_seconds=42.5, elapsed_seconds=50.0, cap_seconds=600.0
        )
        == 42.5
    )


def test_a_session_that_died_before_usage_bills_its_wall_clock() -> None:
    assert (
        billed_seconds_for_session(
            last_usage_seconds=None, elapsed_seconds=12.25, cap_seconds=600.0
        )
        == 12.25
    )


def test_the_wall_clock_fallback_is_capped_at_the_session_cap() -> None:
    assert (
        billed_seconds_for_session(
            last_usage_seconds=None, elapsed_seconds=9000.0, cap_seconds=600.0
        )
        == 600.0
    )


def test_no_cap_still_bills_the_wall_clock() -> None:
    assert (
        billed_seconds_for_session(
            last_usage_seconds=None, elapsed_seconds=30.0, cap_seconds=0.0
        )
        == 30.0
    )


def test_a_zero_or_non_finite_usage_event_falls_back_to_the_wall_clock() -> None:
    for bad in (0.0, -1.0, math.nan, math.inf):
        assert (
            billed_seconds_for_session(
                last_usage_seconds=bad, elapsed_seconds=8.0, cap_seconds=600.0
            )
            == 8.0
        )


def test_a_non_finite_clock_never_reaches_the_report() -> None:
    assert (
        billed_seconds_for_session(
            last_usage_seconds=None, elapsed_seconds=math.nan, cap_seconds=600.0
        )
        == 0.0
    )


async def test_teardown_reports_the_billed_seconds(monkeypatch) -> None:
    seen: dict[str, object] = {}

    async def fake_report_call(deps, *, billed_seconds=None):
        seen["billed_seconds"] = billed_seconds

    monkeypatch.setattr(voice_module, "report_call", fake_report_call)
    monkeypatch.setattr(voice_module, "log_call_summary", lambda deps: None)

    closed: list[bool] = []

    class FakeVoice:
        async def close(self) -> None:
            closed.append(True)

    websocket = SimpleNamespace(client_state=WebSocketState.DISCONNECTED)
    await voice_module._teardown([], FakeVoice(), websocket, SimpleNamespace(), 37.5)

    assert seen["billed_seconds"] == 37.5
    assert closed == [True]
