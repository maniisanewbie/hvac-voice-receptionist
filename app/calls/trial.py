"""Free-trial admission: usage lookup and per-call cap decisions.

A tenant with a `trial` block (app.tenants.models.TrialConfig) gets a
limited trial: total billed minutes and a per-call cap. Over the cap, or
past the end time, calls hear the ended message instead of reaching the
agent. Tenants without the block are unaffected. Caps are never extended.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from app.core.config import Settings
from app.tenants.models import TrialConfig

logger = logging.getLogger(__name__)

TRIAL_LOOKUP_TIMEOUT_SECONDS = 3.0
TRIAL_LOOKUP_REPORT_LIMIT = 500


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
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _sum_billed(calls, tenant_id: str, since: datetime) -> float:
    since = _aware(since)
    return sum(
        call.billed_seconds or 0.0
        for call in calls
        if call.tenant_id == tenant_id and _aware(call.ended_at) >= since
    )


async def tenant_trial_usage_seconds(
    settings: Settings, tenant_id: str, since: datetime
) -> float:
    """Billed seconds for the tenant since `since`; Postgres first, JSONL fallback.

    Raises when neither source answers; the caller applies its fail-safe.
    """
    from app.reporting.report import CallReport

    if settings.call_state_database_url is not None:
        from app.reporting.outbox import ReportOutbox

        try:
            async with asyncio.timeout(TRIAL_LOOKUP_TIMEOUT_SECONDS):
                stored = await ReportOutbox(
                    settings.call_state_database_url.get_secret_value()
                ).recent_reports(TRIAL_LOOKUP_REPORT_LIMIT)
            return _sum_billed(
                [CallReport.model_validate(item) for item in stored], tenant_id, since
            )
        except Exception as exc:
            logger.warning(
                "Trial usage Postgres lookup failed for %s (%s); trying JSONL",
                tenant_id,
                type(exc).__name__,
            )
    from app.api.routes.dashboard import _read_models

    calls, _ = await asyncio.to_thread(
        _read_models, settings.call_log_path, CallReport.model_validate_json
    )
    return _sum_billed(calls, tenant_id, since)
