from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal, Protocol

CallChannel = Literal["browser", "phone"]
TransferState = Literal["none", "scheduled", "requested", "failed", "unknown"]


@dataclass(frozen=True, slots=True)
class CallContext:
    """Metadata for one conversation, independent of the provider.

    `caller_number` and `called_number` come from carrier/SIP headers and are
    untrusted: use them as hints (e.g. a suggested callback number), never as
    proof of identity.
    """

    channel: CallChannel
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    caller_number: str | None = None
    called_number: str | None = None
    provider_session_id: str | None = None
    tenant_id: str | None = None
    # The carrier's SIP Call-ID, when the inbound headers carried one. It is a
    # hint for matching the recording, never proof of who is calling.
    sip_call_id: str | None = None


class CallControl(Protocol):
    """Actions on the live call itself, owned by the telephony layer."""

    @property
    def can_transfer(self) -> bool:
        """Whether a live transfer to staff is available for this call."""
        ...

    async def transfer_to_staff(self) -> None:
        """Transfer the caller to a human (e.g. GPT-Live `/refer`)."""
        ...

    async def hang_up(self) -> bool:
        """End the call (e.g. GPT-Live `/hangup`); True when the line is released."""
        ...


class SipCallControl(CallControl, Protocol):
    """Call control for SIP calls, with observable transfer state."""

    @property
    def transfer_state(self) -> TransferState:
        """Lifecycle of the REFER: none -> scheduled -> requested/failed/unknown."""
        ...

    async def transfer_now(self) -> TransferState:
        """Send the transfer immediately (at most once per call)."""
        ...

    async def aclose(self) -> None:
        """Cancel any scheduled-but-unsent transfer."""
        ...


class NoCallControl:
    """Call control for channels without telephony, such as the browser client."""

    @property
    def can_transfer(self) -> bool:
        return False

    async def transfer_to_staff(self) -> None:
        raise RuntimeError("Call transfer is not available on this channel.")

    async def hang_up(self) -> bool:
        return True

