from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from app.agent.intake import AppointmentSlot, CallIntake
from app.core.alert_routes import EmergencyRouting
from app.core.timing import TimingRecorder
from app.reporting.report import CallReporter, NoCallReporter
from app.scheduling.calendar import NoWorkCalendar, WorkCalendar
from app.telephony.call import CallContext, CallControl, NoCallControl

if TYPE_CHECKING:
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelMessage

    from app.business.profile import BusinessProfile
    from app.core.config import Settings
    from app.tenants.models import Tenant
    from app.unified_sms.store import ContactMemoryStore


@dataclass
class AvailabilityCache:
    """Fresh availability snapshot for one call, filled by prefetch at call start."""

    start: datetime
    end: datetime
    slots: list[AppointmentSlot]
    fetched_monotonic: float


@dataclass
class ConversationState:
    """Per-call conversation history shared across agent turns."""

    messages: list[ModelMessage] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    state_loaded: bool = False
    state_persisted: bool = False
    state_save_task: asyncio.Task[None] | None = None
    timings: TimingRecorder = field(default_factory=TimingRecorder)
    delegation_replies: dict[str, str] = field(default_factory=dict)
    # The caller's own words, in order, as the bridge heard them. Bounded by the
    # intake writer; read at call end so details the model never handed off are
    # still recorded.
    caller_words: list[str] = field(default_factory=list)
    availability_cache: AvailabilityCache | None = None


@dataclass
class AgentDependencies:
    """Dependency container injected into each agent run, one per call.

    `agent` is shared across calls; `conversation` and `intake` belong to this
    call only. `call` and `call_control` come from the telephony layer.
    `calendar` receives pending appointment requests; `reporter` receives the
    finished-call report — both default to no-ops until configured.
    """

    settings: Settings
    agent: Agent[AgentDependencies, str]
    business: BusinessProfile
    call: CallContext = field(default_factory=lambda: CallContext(channel="browser"))
    call_control: CallControl = field(default_factory=NoCallControl)
    calendar: WorkCalendar = field(default_factory=NoWorkCalendar)
    reporter: CallReporter = field(default_factory=NoCallReporter)
    unified_store: ContactMemoryStore | None = None
    # The shop this call belongs to, when the caller knows it: the finished-call
    # customer text needs the shop name and timezone.
    tenant: Tenant | None = None
    # Bounded SMS/voice history for the caller, loaded once at call start.
    unified_memory: str = ""
    # Bounded history of this shop's own open requests and flagged calls,
    # loaded once at call start. Empty means the shop has nothing recorded.
    shop_history: str = ""
    conversation: ConversationState = field(default_factory=ConversationState)
    emergency_routing: EmergencyRouting = field(default_factory=EmergencyRouting)
    intake: CallIntake = field(default_factory=CallIntake)
