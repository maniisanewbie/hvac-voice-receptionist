"""Free-trial admission: usage lookup and per-call cap decisions.

A tenant with a `trial` block (app.tenants.models.TrialConfig) gets a
limited trial: total billed minutes and a per-call cap. Over the cap, or
past the end time, calls hear the ended message instead of reaching the
agent. Tenants without the block are unaffected. Caps are never extended.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.config import Settings
from app.tenants.models import TrialConfig

TRIAL_LOOKUP_TIMEOUT_SECONDS = 3.0
TRIAL_LOOKUP_REPORT_LIMIT = 1000


@dataclass(frozen=True)
class TrialDecision:
    allowed: bool
    # Per-call cap for an allowed call; None keeps the global setting.
    call_cap_seconds: float | None
    reason: str


def _min_positive(*values: float | None) -> float | None:
    positives = [v for v in values if v is not None and v > 0]
    return min(positives) if positives else None


def decide_trial_call(
    *,
    trial: TrialConfig,
    used_seconds: float | None,
    now: datetime,
    settings_max_seconds: float,
    min_viable_seconds: float,
) -> TrialDecision:
    """Pure admission decision for one call on a trial tenant.

    `used_seconds=None` means the usage lookup failed: never block the call,
    never run uncapped - the trial's per-call cap still applies.
    """
    if now >= trial.ends_at:
        return TrialDecision(False, None, "trial_expired")
    if used_seconds is None:
        return TrialDecision(
            True,
            _min_positive(settings_max_seconds, trial.max_call_seconds),
            "usage_unknown",
        )
    remaining = trial.max_minutes * 60.0 - used_seconds
    if remaining <= 0:
        return TrialDecision(False, None, "trial_minutes_used")
    if remaining < min_viable_seconds:
        # A cap this small is consumed before the greeting; treat as reached.
        return TrialDecision(False, None, "trial_remaining_below_viable")
    return TrialDecision(
        True,
        _min_positive(settings_max_seconds, trial.max_call_seconds, remaining),
        "ok",
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class TrialUsageUnavailable(RuntimeError):
    """Saved records cannot support a reliable trial usage read."""


async def tenant_trial_usage_seconds(
    settings: Settings, tenant_id: str, since: datetime, *, until: datetime | None = None
) -> float:
    """Saved phone usage for one tenant. No reset-prone fallback.

    Browser sessions are counted out of the trial: they are the operator's own
    console, capped separately by `browser_max_session_seconds`, and never a
    client's minutes. Counting them in meant one early browser report with no
    duration disabled the whole shop's trial read until it aged out of
    retention (180 days by default).
    """
    from app.reporting.outbox import ReportOutbox
    from app.reporting.report import CallReport

    dsn = settings.call_state_database_url
    if dsn is None:
        raise TrialUsageUnavailable("No durable report store; a local file can reset on deploy.")
    retention_days = settings.report_retention_days
    end = until or datetime.now(UTC)
    if (end - _aware(since)).total_seconds() >= retention_days * 86400:
        raise TrialUsageUnavailable("The trial starts outside the report retention window.")
    try:
        async with asyncio.timeout(TRIAL_LOOKUP_TIMEOUT_SECONDS):
            stored = await ReportOutbox(dsn.get_secret_value()).reports_in_period(
                _aware(since), end, tenant_id=tenant_id, limit=TRIAL_LOOKUP_REPORT_LIMIT + 1
            )
            if len(stored) > TRIAL_LOOKUP_REPORT_LIMIT:
                raise TrialUsageUnavailable("The trial exceeds the safe reporting limit.")
            reports = [CallReport.model_validate(item) for item in stored]
    except TrialUsageUnavailable:
        raise
    except Exception as exc:
        raise TrialUsageUnavailable("The durable trial report read did not complete.") from exc
    total = 0.0
    for call in reports:
        if call.tenant_id != tenant_id:
            raise TrialUsageUnavailable("A saved report has inconsistent shop attribution.")
        if call.channel != "phone":
            continue
        duration = call.billed_seconds
        if duration is None or not math.isfinite(duration) or duration < 0:
            raise TrialUsageUnavailable(f"At least one saved {call.channel} duration is unknown.")
        total += duration
    if not math.isfinite(total):
        raise TrialUsageUnavailable("The saved durations do not produce a finite total.")
    return total
