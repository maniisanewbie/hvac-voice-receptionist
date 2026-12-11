"""Records for the conversational SMS agent and the admin-edited memory."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ChangeScope = Literal["shop", "contact", "job", "thread", "settings"]
ChangeAction = Literal["set", "delete"]
ChatStatus = Literal[
    "replied",
    "disabled",
    "dry_run",
    "held_configuration",
    "opted_out",
    "duplicate",
    "ignored",
    "failed",
]


def utc_now() -> datetime:
    return datetime.now(UTC)


class JobLine(BaseModel):
    """One job/order record as the AI sees it (staff request or call report)."""

    model_config = ConfigDict(extra="forbid")

    ref: str = ""
    description: str = ""
    urgency: str = "routine"
    status: str = "pending_staff_review"
    source: str = "sms"
    when: datetime | None = None


class ChatContext(BaseModel):
    """Everything the model may use for one turn. Nothing else is passed."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    shop: dict[str, str] = Field(default_factory=dict)
    sender_phone: str = ""
    sender_facts: dict[str, str] = Field(default_factory=dict)
    open_jobs: list[JobLine] = Field(default_factory=list)
    recent_history: list[str] = Field(default_factory=list)
    older_count: int = 0
    rendered: str = ""
    truncated: bool = False

    def field(self, name: str) -> str:
        return (self.shop.get(name) or "").strip()

    @property
    def business_name(self) -> str:
        return self.field("name") or "the shop"


class ChatResult(BaseModel):
    """Outcome of one inbound text."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["client", "unknown"] = "client"
    reply: str = ""
    status: ChatStatus = "replied"
    model: str = "offline"
    opted_out: bool = False
    duplicate: bool = False


class ShopMemory(BaseModel):
    """Admin-edited shop context, versioned for conflict detection."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    fields: dict[str, str] = Field(default_factory=dict)
    version: int = 0
    updated_at: datetime = Field(default_factory=utc_now)


class ChangeRecord(BaseModel):
    """One append-only change-log entry."""

    model_config = ConfigDict(extra="forbid")

    change_id: str = Field(min_length=8, max_length=64)
    tenant_id: str
    scope: ChangeScope
    subject: str = ""
    field: str
    action: ChangeAction
    old_value: str = ""
    new_value: str = ""
    actor: str = "admin"
    note: str = ""
    created_at: datetime = Field(default_factory=utc_now)
