"""PII-free monotonic timings. These measure server phases, not caller audio."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class TimingRecorder:
    clock: Callable[[], float] = time.monotonic
    samples: list[dict[str, str | float]] = field(default_factory=list)

    def record(self, phase: str, started: float, outcome: str = "ok") -> None:
        elapsed = max(0, (self.clock() - started) * 1000)
        self.samples.append({"phase": phase, "elapsed_ms": round(elapsed, 3), "outcome": outcome})
        del self.samples[:-256]
        logger.info("call_timing phase=%s elapsed_ms=%.3f outcome=%s", phase, elapsed, outcome)

    @contextmanager
    def measure(self, phase: str):
        started = self.clock()
        outcome = "ok"
        try:
            yield
        except BaseException:
            outcome = "error"
            raise
        finally:
            self.record(phase, started, outcome)
