from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.agent.intake import CallIntake
from app.telephony.call import CallContext, CallControl, NoCallControl

if TYPE_CHECKING:
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelMessage

    from app.business.profile import BusinessProfile
    from app.core.config import Settings


@dataclass
class ConversationState:
    """Per-call conversation history shared across agent turns."""

    messages: list[ModelMessage] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class AgentDependencies:
    """Dependency container injected into each agent run, one per call.

    `agent` is shared across calls; `conversation` and `intake` belong to this
    call only. `call` and `call_control` come from the telephony layer.
    """

    settings: Settings
    agent: Agent[AgentDependencies, str]
    business: BusinessProfile
    call: CallContext = field(default_factory=lambda: CallContext(channel="browser"))
    call_control: CallControl = field(default_factory=NoCallControl)
    conversation: ConversationState = field(default_factory=ConversationState)
    intake: CallIntake = field(default_factory=CallIntake)
