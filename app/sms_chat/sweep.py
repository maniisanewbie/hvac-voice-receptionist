"""Answer stored texts that never got a reply.

The webhook acknowledges first and works after, so a crash between storing the
inbound row and sending the answer leaves a client in silence with the text
sitting in the timeline. This sweep finds those rows and answers them through
the same agent path the webhook uses. The outbound event id is derived from the
inbound event id, so a sweep that races a slow webhook cannot double-text.

Nothing here bypasses a gate: a paused shop, an opted-out contact, a disabled
reply switch and the dry-run flag all still refuse.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from app.sms_chat.agent import _outbound_event_id

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 300.0
DEFAULT_GRACE_SECONDS = 120.0
DEFAULT_LOOKBACK_HOURS = 24.0
DEFAULT_EVENTS = 300
DEFAULT_TIMELINE = 20


def _inbound(event) -> bool:
    return event.kind == "message" and event.payload.get("direction") == "inbound"


def _outbound(event) -> bool:
    return event.kind == "message" and event.payload.get("direction") == "outbound"


def unanswered(events) -> object | None:
    """The newest inbound message that has no outbound message after it."""
    newest = None
    for event in events:
        if _inbound(event) and (newest is None or event.occurred_at > newest.occurred_at):
            newest = event
    if newest is None:
        return None
    if any(_outbound(event) and event.occurred_at >= newest.occurred_at for event in events):
        return None
    return newest


class UnansweredSweep:
    """One pass over every shop's recent threads, answering silent texts."""

    def __init__(self, settings, tenants, agent, *, now=None) -> None:
        self.settings = settings
        self.tenants = tenants
        self.agent = agent
        # A clock passed in for tests, kept under its own name: assigning it to
        # `_now` used to shadow the method of the same name, so every pass
        # raised TypeError on its first line and the sweep never answered
        # anything while its loop logged the failure forever.
        self._clock = now

    def _now(self) -> datetime:
        clock = self._clock
        if clock is None:
            return datetime.now(UTC)
        return clock() if callable(clock) else clock

    @property
    def grace(self) -> timedelta:
        seconds = float(
            getattr(self.settings, "sms_sweep_grace_seconds", DEFAULT_GRACE_SECONDS)
        )
        return timedelta(seconds=seconds)

    @property
    def lookback(self) -> timedelta:
        hours = float(
            getattr(self.settings, "sms_sweep_lookback_hours", DEFAULT_LOOKBACK_HOURS)
        )
        return timedelta(hours=hours)

    async def sweep_once(self) -> list[tuple[str, str, str]]:
        """Answer every silent text inside the grace window. Returns (shop, phone, status)."""
        store = self.agent.store
        now = self._now()
        answered: list[tuple[str, str, str]] = []
        for tenant in await self.tenants.list_tenants():
            if not tenant.enabled:
                continue
            try:
                if await store.is_paused(tenant.id):
                    continue
                events = await store.recent_events(tenant.id, limit=DEFAULT_EVENTS)
            except Exception as exc:
                logger.warning("Sweep skipped %s (%s)", tenant.id, type(exc).__name__)
                continue
            threads: dict[str, list] = {}
            for event in events:
                threads.setdefault(event.phone, []).append(event)
            for phone, items in threads.items():
                silent = unanswered(items)
                if silent is None:
                    continue
                age = now - silent.occurred_at
                if age < self.grace or age > self.lookback:
                    continue
                if any(item.event_id == _outbound_event_id(silent.event_id) for item in items):
                    continue
                text = str(silent.payload.get("text") or "").strip()
                if not text:
                    continue
                try:
                    contact = await store.contact(tenant.id, phone)
                except Exception as exc:
                    logger.warning(
                        "Sweep contact read failed for %s (%s)", tenant.id, type(exc).__name__
                    )
                    continue
                if contact is not None and getattr(contact, "opted_out", False):
                    continue
                try:
                    result = await self.agent.process(
                        tenant, sender=phone, text=text, event_id=silent.event_id
                    )
                except Exception as exc:
                    logger.warning("Sweep reply failed for %s (%s)", tenant.id, type(exc).__name__)
                    answered.append((tenant.id, phone, "failed"))
                    continue
                answered.append((tenant.id, phone, result.status))
        return answered

    async def run(self) -> None:
        interval = float(
            getattr(self.settings, "sms_sweep_interval_seconds", DEFAULT_INTERVAL_SECONDS)
        )
        while True:
            try:
                await self.sweep_once()
            except Exception as exc:  # a bad pass must not kill the loop
                logger.warning("Unanswered sweep pass failed (%s)", type(exc).__name__)
            await asyncio.sleep(interval)
