import asyncio

import pytest

from app.core.timing import TimingRecorder
from app.latency_report import summarize


def test_monotonic_duration_and_error_no_content(caplog):
    moments = iter([10.0, 10.125, 11.0, 11.25])
    recorder = TimingRecorder(clock=lambda: next(moments))
    with recorder.measure("state_save"):
        pass
    with pytest.raises(ValueError), recorder.measure("backend_reasoning_and_tools"):
        raise ValueError("sensitive content not logged")
    assert recorder.samples == [
        {"phase": "state_save", "elapsed_ms": 125.0, "outcome": "ok"},
        {"phase": "backend_reasoning_and_tools", "elapsed_ms": 250.0, "outcome": "error"},
    ]
    assert "sensitive content" not in caplog.text


def test_cancellation_is_measured_and_reraised():
    recorder = TimingRecorder()
    with pytest.raises(asyncio.CancelledError), recorder.measure("transcript_settle"):
        raise asyncio.CancelledError()
    assert recorder.samples[0]["outcome"] == "error"


def test_bounded_and_no_negative_elapsed():
    recorder = TimingRecorder(clock=lambda: 0)
    for _ in range(300):
        recorder.record("state_save", 1)
    assert len(recorder.samples) == 256
    assert all(sample["elapsed_ms"] == 0 for sample in recorder.samples)


def test_offline_aggregation():
    text = "\n".join(
        [
            "unrelated private transcript text",
            "call_timing phase=state_save elapsed_ms=100.000 outcome=ok",
            "call_timing phase=state_save elapsed_ms=200.000 outcome=error",
        ]
    )
    assert summarize(text) == {
        "state_save": {"count": 2, "errors": 1, "p50_ms": 150.0, "p95_ms": 200.0}
    }
