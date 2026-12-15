"""OpenAI direct-SIP adapter: webhook parsing and GPT-Live call control.

Implements the OpenAI "Telephony and SIP" guide
(https://platform.openai.com/docs/guides/voice-sip?api=live): signed
`live.transport.incoming` webhooks carry `data.session_id`; the app then
accepts/rejects, attaches a sideband, and drives `/refer` and `/hangup` through
`client.live.sessions`. The carrier (e.g. Telnyx) is configured only in its own
portal — this adapter never calls a telephony API.

Call-control requests use a no-retry client (`max_retries=0`) so a REFER is
never sent twice: the SDK's default retries would resend 5xx/timeouts.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    InvalidWebhookSignatureError,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
)

from app.core.config import Settings
from app.telephony.call import SipCallControl, TransferState
from app.telephony.sip import SipHeader
from app.tenants.models import Tenant, openai_api_key_for
from app.voice.openai_live import OpenAILiveSidebandSession, build_sip_accept_session
from app.voice.session import SteerableVoiceSession

logger = logging.getLogger(__name__)

CALL_CONTROL_TIMEOUT_SECONDS = 10.0
TRANSFER_DELAY_SECONDS = 6.0

INCOMING_CALL_EVENT_TYPES = frozenset({"live.transport.incoming", "live.call.incoming"})

# A REFER answered with these statuses (or timing out) has an unknown outcome:
# it may have reached OpenAI, so it is never retried.
_UNKNOWN_OUTCOME_HTTP = frozenset({408, 409, 429})


class InvalidWebhookError(Exception):
    """Webhook signature missing, stale, or mismatched."""


class MalformedWebhookError(ValueError):
    """Payload is not valid JSON or lacks required fields."""


@dataclass(frozen=True, slots=True)
class IncomingSipCall:
    """A verified `live.transport.incoming` (or legacy `live.call.incoming`) event."""

    event_id: str
    session_id: str
    sip_headers: tuple[SipHeader, ...] = ()
    media_security: str | None = None


class _SipHeaderModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    value: str


class _IncomingCallData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: str | None = None
    session_id: str | None = None
    sip_headers: list[_SipHeaderModel] = Field(default_factory=list)
    sip_media_security: str | None = None

    @field_validator("sip_headers", mode="before")
    @classmethod
    def _skip_bad_entries(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return []
        return [entry for entry in value if isinstance(entry, dict)]


class _IncomingCallEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = ""
    type: str = ""
    data: _IncomingCallData | None = None


def parse_incoming_call(payload: bytes) -> IncomingSipCall | None:
    """Parse a webhook body into an `IncomingSipCall`.

    Returns None for non-incoming-call event types whatever the shape of their
    `id`/`data` (other event types are acknowledged, not rejected, so OpenAI
    does not redeliver them), and for `live.transport.incoming` events whose
    `data.type` is not "sip". Raises `MalformedWebhookError` for invalid JSON,
    a non-object top level, or an incoming-call event without a non-blank
    `data.session_id`.
    """
    try:
        raw = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise MalformedWebhookError("Webhook payload is not valid JSON.") from exc
    if not isinstance(raw, dict):
        raise MalformedWebhookError("Webhook payload is not a JSON object.")
    if raw.get("type") not in INCOMING_CALL_EVENT_TYPES:
        return None
    try:
        event = _IncomingCallEvent.model_validate(raw)
    except ValidationError as exc:
        raise MalformedWebhookError("Malformed incoming-call webhook.") from exc
    data = event.data
    if data is not None and data.type is not None and data.type != "sip":
        return None
    session_id = data.session_id if data is not None else None
    if not session_id or not session_id.strip():
        raise MalformedWebhookError("Incoming-call webhook is missing data.session_id.")
    headers = tuple(
        SipHeader(name=h.name, value=h.value) for h in (data.sip_headers if data else [])
    )
    return IncomingSipCall(
        event_id=event.id,
        session_id=session_id.strip(),
        sip_headers=headers,
        media_security=data.sip_media_security if data else None,
    )


def api_error_code(exc: APIStatusError) -> str | None:
    """The OpenAI error code string from the response body, if present."""
    body = exc.body
    if isinstance(body, dict):
        code = body.get("code")
        if isinstance(code, str):
            return code
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            return error["code"]
    return None


def _is_session_gone(exc: APIStatusError) -> bool:
    # Only "session_id_not_found" means the call has ended; other 404s are not
    # assumed to (per the Telnyx GPT-Live guide's error table).
    return api_error_code(exc) == "session_id_not_found"


class OpenAISipCallControl:
    """`SipCallControl` over `client.live.sessions` for one accepted SIP call.

    `client` must already be the no-retry client so transient failures surface
    instead of being resent. A REFER is sent at most once per call.
    """

    def __init__(
        self,
        client: AsyncOpenAI,
        session_id: str,
        *,
        transfer_target_uri: str | None,
        on_transfer_failed: Callable[[], Awaitable[None]] | None = None,
        transfer_delay_seconds: float = TRANSFER_DELAY_SECONDS,
    ) -> None:
        self._client = client
        self._session_id = session_id
        self._target = transfer_target_uri
        self._on_transfer_failed = on_transfer_failed
        self._delay = transfer_delay_seconds
        self._state: TransferState = "none"
        self._ended = False
        # One hang-up request at a time; a concurrent second call returns
        # without sending, and the flag clears when the request settles so a
        # failed attempt can still be retried by the caller that owns the retry.
        self._hangup_in_flight = False
        self._refer_lock = asyncio.Lock()
        self._refer_sent = False
        self._scheduled: asyncio.Task[None] | None = None

    @property
    def can_transfer(self) -> bool:
        return self._target is not None and self._state != "failed"

    @property
    def transfer_state(self) -> TransferState:
        return self._state

    async def transfer_to_staff(self) -> None:
        """Schedule the REFER after a short delay so the model can say goodbye."""
        if self._target is None:
            raise RuntimeError("No transfer target configured for this call.")
        if self._state != "none":
            return
        self._state = "scheduled"
        self._scheduled = asyncio.create_task(self._delayed_transfer())

    async def _delayed_transfer(self) -> None:
        try:
            await asyncio.sleep(self._delay)
            await self.transfer_now()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Scheduled transfer failed (%s)", type(exc).__name__)

    async def transfer_now(self) -> TransferState:
        """Send the REFER now, at most once; returns the resulting state."""
        if self._target is None or self._refer_sent or self._ended:
            return self._state
        async with self._refer_lock:
            if self._refer_sent or self._ended:
                return self._state
            self._refer_sent = True
            try:
                await self._client.live.sessions.refer(self._session_id, target_uri=self._target)
            except asyncio.CancelledError:
                # Cancellation does not prove the request failed to arrive.
                self._state = "unknown"
                raise
            except APIStatusError as exc:
                if _is_session_gone(exc):
                    # The session is gone; nothing to transfer and later
                    # hang-ups are no-ops. Not a failure worth alerting on.
                    self._ended = True
                    self._state = "failed"
                elif exc.status_code < 500 and exc.status_code not in _UNKNOWN_OUTCOME_HTTP:
                    self._state = "failed"
                    await self._notify_transfer_failed()
                else:
                    self._state = "unknown"
                logger.warning(
                    "REFER failed: status=%s code=%s request_id=%s",
                    exc.status_code,
                    api_error_code(exc),
                    exc.request_id,
                )
            except (APITimeoutError, APIConnectionError):
                # Never retried: the REFER may have reached OpenAI.
                self._state = "unknown"
                logger.warning("REFER result unknown (transport error)")
            else:
                self._state = "requested"
                logger.info("REFER sent for session %s", self._session_id)
            return self._state

    async def _notify_transfer_failed(self) -> None:
        if self._on_transfer_failed is None:
            return
        with contextlib.suppress(Exception):
            await self._on_transfer_failed()

    async def hang_up(self) -> bool:
        """Hang up the call; never raises.

        Returns True when the line is released (the request succeeded, or the
        session is already gone) and False when it is not. The ended flag is set
        only on a release: setting it before the request went out made every
        later attempt a no-op, so a failed hang-up was never retried and the
        carrier kept the leg up and billing.
        """
        if self._ended:
            return True
        if self._hangup_in_flight:
            return False
        self._hangup_in_flight = True
        try:
            await self._client.live.sessions.hangup(self._session_id)
        except APIStatusError as exc:
            if _is_session_gone(exc):
                # Nothing is billing on a session the provider no longer has.
                self._ended = True
                logger.debug("Hangup skipped; session already gone")
                return True
            logger.warning(
                "Hangup failed: status=%s code=%s request_id=%s",
                exc.status_code,
                api_error_code(exc),
                exc.request_id,
            )
            return False
        except Exception as exc:
            logger.warning("Hangup failed: %s", type(exc).__name__)
            return False
        else:
            self._ended = True
            return True
        finally:
            self._hangup_in_flight = False

    async def aclose(self) -> None:
        """Cancel a scheduled-but-unsent transfer (state returns to none)."""
        task = self._scheduled
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if not self._refer_sent:
                self._state = "none"
        self._scheduled = None


class OpenAISipProvider:
    """Telephony adapter for OpenAI direct SIP.

    Caches one `AsyncOpenAI` per API key value (tenants may share or bring
    their own) plus a no-retry `with_options` copy for call control.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._clients: dict[str, AsyncOpenAI] = {}
        self._no_retry: dict[str, AsyncOpenAI] = {}

    def _key_for(self, tenant: Tenant | None) -> str:
        api_key = openai_api_key_for(tenant, self._settings)
        if api_key is None:
            raise RuntimeError(
                "REALTIME_VOICE_API_KEY is not configured; phone calls cannot be answered."
            )
        return api_key.get_secret_value()

    def _client_for(self, tenant: Tenant | None) -> AsyncOpenAI:
        key = self._key_for(tenant)
        client = self._clients.get(key)
        if client is None:
            client = AsyncOpenAI(api_key=key)
            self._clients[key] = client
        return client

    def _call_control_client_for(self, tenant: Tenant | None) -> AsyncOpenAI:
        client = self._client_for(tenant)
        key = self._key_for(tenant)
        no_retry = self._no_retry.get(key)
        if no_retry is None:
            no_retry = client.with_options(max_retries=0, timeout=CALL_CONTROL_TIMEOUT_SECONDS)
            self._no_retry[key] = no_retry
        return no_retry

    def verify_webhook(
        self, payload: bytes, headers: Any, *, secret: SecretStr, tenant: Tenant | None
    ) -> None:
        """Verify the Standard Webhooks signature; raises `InvalidWebhookError`."""
        client = self._client_for(tenant)
        try:
            client.webhooks.verify_signature(payload, headers, secret=secret.get_secret_value())
        except (InvalidWebhookSignatureError, ValueError) as exc:
            raise InvalidWebhookError(str(exc)) from exc

    async def accept(self, tenant: Tenant, session_id: str, *, session: Any = None) -> None:
        """Accept the incoming SIP call with a client-delegated live session.

        `session` replaces the default accept body, for calls that need a fixed
        message instead of the receptionist (a shop whose trial ended).
        """
        client = self._call_control_client_for(tenant)
        body = session if session is not None else build_sip_accept_session(self._settings, tenant)
        await client.live.sessions.accept(session_id, session=body)

    async def reject(self, tenant: Tenant | None, session_id: str, status_code: int) -> None:
        client = self._call_control_client_for(tenant)
        await client.live.sessions.reject(session_id, status_code=status_code)

    def attach(self, tenant: Tenant, session_id: str) -> SteerableVoiceSession:
        """Attach a sideband voice session to an accepted call."""
        return OpenAILiveSidebandSession(self._client_for(tenant), session_id)

    def call_control(
        self,
        tenant: Tenant,
        session_id: str,
        *,
        on_transfer_failed: Callable[[], Awaitable[None]] | None = None,
    ) -> SipCallControl:
        return OpenAISipCallControl(
            self._call_control_client_for(tenant),
            session_id,
            transfer_target_uri=tenant.transfer_target_uri,
            on_transfer_failed=on_transfer_failed,
        )

    async def aclose(self) -> None:
        for client in self._clients.values():
            with contextlib.suppress(Exception):
                await client.close()
        self._clients.clear()
        self._no_retry.clear()

