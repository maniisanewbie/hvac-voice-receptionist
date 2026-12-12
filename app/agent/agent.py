import asyncio
import contextlib
import hashlib
import logging

import httpx
from openai import AsyncOpenAI
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIResponsesModel, OpenAIResponsesModelSettings
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from app.agent.dependencies import AgentDependencies
from app.agent.prompts import (
    call_context_instructions,
    instructions_for,
    shop_extra_instructions,
    shop_instructions,
)
from app.agent.speech_style import clean_spoken_reply
from app.agent.tools import RECEPTIONIST_TOOLS
from app.core.config import Settings
from app.tenants.models import Tenant

logger = logging.getLogger(__name__)

AGENT_TIMEOUT_SECONDS = 20.0
MAX_HISTORY_MESSAGES = 60
MODEL_CHECK_TIMEOUT_SECONDS = 5.0


def build_turn_prompt(message: str, dependencies: AgentDependencies) -> str:
    """The caller excerpt followed by the current call state.

    Per-turn state (local time, intake) goes in the user turn, not the
    instructions, so the system prompt, tools, and earlier history form a
    stable, prompt-cacheable prefix.
    """
    return f"{message}\n\n<call_state>\n{call_context_instructions(dependencies)}\n</call_state>"


def _model_settings(settings: Settings) -> ModelSettings:
    """Per-request model settings. Cheap, so each agent gets its own."""
    openai_settings = OpenAIResponsesModelSettings(openai_store=False)
    if settings.openai_reasoning_effort is not None:
        openai_settings["openai_reasoning_effort"] = settings.openai_reasoning_effort
    return openai_settings


def _build_model(settings: Settings) -> tuple[Model, ModelSettings]:
    api_key = settings.realtime_voice_api_key
    if api_key is None:
        raise RuntimeError(
            "REALTIME_VOICE_API_KEY is not configured; the reasoning agent cannot be created."
        )
    # Responses API; store=False keeps caller details out of OpenAI's stored
    # responses. https://developers.openai.com/api/docs/models/gpt-5.4-mini
    openai_settings = _model_settings(settings)
    # Keep the TLS session to api.openai.com warm: httpx expires idle
    # keep-alive connections after 5 s by default, and backend turns within
    # a call sit further apart than that, so every delegation would re-do
    # the TCP+TLS handshake. The client lives as long as the process.
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(120.0, connect=10.0),
        limits=httpx.Limits(keepalive_expiry=120.0),
    )
    provider = OpenAIProvider(api_key=api_key.get_secret_value(), http_client=http_client)
    model = OpenAIResponsesModel(settings.openai_reasoning_model, provider=provider)
    return model, openai_settings


def create_agent(
    settings: Settings,
    *,
    tenant: Tenant | None = None,
    model: Model | None = None,
) -> Agent[AgentDependencies, str]:
    """Build the HVAC receptionist agent on the OpenAI reasoning model.

    With a `tenant`, the shop's own prompt is appended to the platform prompt,
    never substituted for it, using the same builder the voice session uses.
    Pass an existing `model` to reuse one HTTP client across shops.
    """
    if model is None:
        model, model_settings = _build_model(settings)
    else:
        # A shared model keeps one HTTP client for the whole process, so a
        # per-shop agent costs no extra connection.
        model_settings = _model_settings(settings)
    # The prompt is baked in per agent, which is safe because a shop gets its
    # own agent (see TenantAgents below): the platform prompt for the mode that
    # applies to this shop, then that shop's own notes appended to it.
    instructions = (
        shop_instructions(tenant, settings)
        if tenant is not None
        else instructions_for(settings.prompt_mode)
    )
    return Agent(
        model,
        name="hvac_receptionist_agent",
        instructions=instructions,
        deps_type=AgentDependencies,
        output_type=str,
        tools=RECEPTIONIST_TOOLS,
        model_settings=model_settings,
    )


class TenantAgents:
    """One backend agent per shop, rebuilt when that shop's own prompt changes.

    Isolation is by construction: the cache key is the shop id plus a
    fingerprint of that shop's prompt text, and the agent is built from that
    shop's text alone. A lookup for one shop can only ever return an object
    keyed to that shop, so two calls running at once for different shops cannot
    share an agent or leak instructions into each other. The model, and so the
    HTTP client, is shared across shops; only the instructions differ, so a new
    shop costs no connection.

    An edit changes the fingerprint, which misses the cache and builds a new
    agent on the next call, with no restart. The old entry for that shop is
    dropped at the same time, so entries cannot pile up.

    Any failure falls back to the startup agent, so a call that cannot resolve a
    tenant, or cannot build a shop agent, behaves exactly as it does today.
    """

    def __init__(self, settings: Settings, fallback: Agent[AgentDependencies, str]) -> None:
        self._settings = settings
        self._fallback = fallback
        self._by_key: dict[tuple[str, str], Agent[AgentDependencies, str]] = {}

    def _instructions(self, tenant: Tenant) -> str:
        return instructions_for(self._settings.prompt_mode) + shop_extra_instructions(tenant)

    def for_tenant(self, tenant: Tenant | None) -> Agent[AgentDependencies, str]:
        if tenant is None:
            return self._fallback
        try:
            key = (tenant.id, hashlib.sha256(self._instructions(tenant).encode()).hexdigest())
            cached = self._by_key.get(key)
            if cached is not None:
                return cached
            agent = create_agent(self._settings, tenant=tenant, model=self._fallback.model)
        except Exception as exc:
            logger.warning(
                "Per-shop agent unavailable for %s (%s); using the platform agent",
                getattr(tenant, "id", "?"),
                type(exc).__name__,
            )
            return self._fallback
        self._by_key = {k: v for k, v in self._by_key.items() if k[0] != tenant.id}
        self._by_key[key] = agent
        return agent


def _starts_turn(message: ModelMessage) -> bool:
    return isinstance(message, ModelRequest) and any(
        isinstance(part, UserPromptPart) for part in message.parts
    )


def trim_history(messages: list[ModelMessage], limit: int = MAX_HISTORY_MESSAGES) -> None:
    """Keep only the most recent `limit` messages, starting at a caller turn.

    Bounds prompt size on long calls. Cutting only at a user prompt keeps tool
    calls paired with their returns, so the history stays valid for the next
    run. Call details survive trimming because the intake is re-sent in the
    instructions every turn.
    """
    if len(messages) <= limit:
        return
    del messages[: len(messages) - limit]
    while messages and not _starts_turn(messages[0]):
        del messages[0]


async def restore_call_state(dependencies: AgentDependencies) -> None:
    """Load any saved intake for this call once; safe to call early (call start).

    Preloading at call start moves the Postgres read off the first delegated
    turn, where the caller would otherwise wait for it.
    """
    from app.agent.state import PostgresCallStateStore, state_key

    conversation = dependencies.conversation
    dsn = dependencies.settings.call_state_database_url
    store = PostgresCallStateStore(dsn.get_secret_value()) if dsn else None
    if store is None or conversation.state_loaded:
        return
    call = dependencies.call
    timeout = dependencies.settings.call_state_timeout_seconds
    try:
        with conversation.timings.measure("state_restore"):
            async with asyncio.timeout(timeout):
                restored = await store.load(call.tenant_id, state_key(call))
        if restored is not None and dependencies.intake == type(restored)():
            dependencies.intake = restored
    except Exception as exc:
        logger.warning("Call state restore failed (%s)", type(exc).__name__)
    conversation.state_loaded = True


async def process_user_message(message: str, dependencies: AgentDependencies) -> str:
    """Route a delegation request through the reasoning agent.

    Runs are serialized per conversation so history stays ordered, and bounded
    by `AGENT_TIMEOUT_SECONDS` so a stalled model call cannot hang the caller.
    """
    conversation = dependencies.conversation
    async with conversation.lock:
        await restore_call_state(dependencies)
        try:
            with conversation.timings.measure("backend_reasoning_and_tools"):
                async with asyncio.timeout(AGENT_TIMEOUT_SECONDS):
                    result = await dependencies.agent.run(
                        build_turn_prompt(message, dependencies),
                        deps=dependencies,
                        message_history=list(conversation.messages),
                    )
            conversation.messages.extend(result.new_messages())
            trim_history(conversation.messages)
        finally:
            conversation.state_persisted = False
            from app.agent.state import PostgresCallStateStore, state_key

            dsn = dependencies.settings.call_state_database_url
            store = PostgresCallStateStore(dsn.get_secret_value()) if dsn else None
            call = dependencies.call
            timeout = dependencies.settings.call_state_timeout_seconds
            if store is not None:
                # Persist in the background so the caller's reply is not gated
                # on the state-store round trip. Saves stay ordered per call.
                snapshot = dependencies.intake.model_copy(deep=True)
                previous = conversation.state_save_task

                async def _save_state() -> None:
                    if previous is not None:
                        with contextlib.suppress(Exception):
                            await previous
                    try:
                        with conversation.timings.measure("state_save"):
                            async with asyncio.timeout(timeout):
                                await store.save(call.tenant_id, state_key(call), snapshot)
                        conversation.state_persisted = True
                    except Exception as exc:
                        logger.warning("Call state save failed (%s)", type(exc).__name__)

                conversation.state_save_task = asyncio.create_task(_save_state())
    return clean_spoken_reply(result.output)


async def check_reasoning_model(settings: Settings) -> None:
    """Warn at startup when the reasoning model is not available to the configured key.

    Purely diagnostic: failures are logged and never block the application.
    """
    api_key = settings.realtime_voice_api_key
    if api_key is None:
        return
    client = AsyncOpenAI(api_key=api_key.get_secret_value())
    model_name = settings.openai_reasoning_model
    try:
        async with asyncio.timeout(MODEL_CHECK_TIMEOUT_SECONDS):
            models = await client.models.list()
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        if status_code in (401, 403):
            logger.error(
                "REALTIME_VOICE_API_KEY was rejected by OpenAI (HTTP %s); agent replies and "
                "phone calls will fail until it is replaced with a valid key",
                status_code,
            )
        else:
            logger.warning(
                "Could not verify OPENAI_REASONING_MODEL availability (%s)",
                type(exc).__name__,
            )
        return
    finally:
        await client.close()
    available = {model.id for model in models.data}
    if model_name in available:
        logger.info("Reasoning model %s is available", model_name)
    else:
        logger.error(
            "OPENAI_REASONING_MODEL %r is not available for the configured API key",
            model_name,
        )
