"""Telephony boundary: per-call metadata, SIP parsing, and call control.

The phone channel uses direct SIP per the OpenAI "Telephony and SIP" guide
(https://platform.openai.com/docs/guides/voice-sip?api=live) and the Telnyx
"Connect Telnyx to GPT-Live over SIP" guide
(https://developers.telnyx.com/docs/voice/sip-trunking/gpt-live-configuration-guide):

1. A Telnyx number routes calls over TLS/SRTP to `sip.api.openai.com:5061`;
   audio never passes through this server.
2. OpenAI sends a signed `live.transport.incoming` webhook with
   `data.session_id` and the SIP headers.
3. `app.calls.phone.PhoneCallService` verifies the signature, dedupes on the
   session id, resolves a tenant, and answers fast.
4. A background task accepts via `client.live.sessions.accept`, attaches a
   sideband WebSocket (`client.live.sideband.connect`), and runs the shared
   `VoiceAgentBridge` + receptionist agent over it.
5. Transfer and hang-up use `client.live.sessions.refer` / `.hangup`.

Only `call.py` symbols are exported here so `app.calls` and `app.voice` can
import call metadata without pulling in the provider adapters.
"""

from app.telephony.call import (
    CallChannel,
    CallContext,
    CallControl,
    NoCallControl,
    SipCallControl,
    TransferState,
)

__all__ = [
    "CallChannel",
    "CallContext",
    "CallControl",
    "NoCallControl",
    "SipCallControl",
    "TransferState",
]

