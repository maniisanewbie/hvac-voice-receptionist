import asyncio
import logging

from groq import AsyncGroq
from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart
from pydantic_ai.models.groq import GroqModel, GroqModelSettings
from pydantic_ai.providers.groq import GroqProvider

from app.agent.dependencies import AgentDependencies
from app.agent.prompts import RECEPTIONIST_INSTRUCTIONS, call_context_instructions
from app.agent.tools import RECEPTIONIST_TOOLS
from app.core.config import Settings

logger = logging.getLogger(__name__)

AGENT_TIMEOUT_SECONDS = 20.0
MAX_HISTORY_MESSAGES = 60
MODEL_CHECK_TIMEOUT_SECONDS = 5.0


def _call_context(ctx: RunContext[AgentDependencies]) -> str:
    return call_context_instructions(ctx.deps)


def create_agent(settings: Settings) -> Agent[AgentDependencies, str]:
    """Build the HVAC receptionist agent backed by the configured Groq model."""
    if settings.groq_api_key is None:
        raise RuntimeError("GROQ_API_KEY is not configured; the reasoning agent cannot be created.")
    model = GroqModel(
        settings.groq_model,
        provider=GroqProvider(api_key=settings.groq_api_key.get_secret_value()),
    )
    model_settings = GroqModelSettings()
    if settings.groq_reasoning_effort is not None:
        model_settings["groq_reasoning_effort"] = settings.groq_reasoning_effort
    return Agent(
        model,
        name="hvac_receptionist_agent",
        instructions=[RECEPTIONIST_INSTRUCTIONS, _call_context],
        deps_type=AgentDependencies,
        output_type=str,
        tools=RECEPTIONIST_TOOLS,
        model_settings=model_settings,
    )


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


async def process_user_message(message: str, dependencies: AgentDependencies) -> str:
    """Route a delegation request through the Groq-backed reasoning agent.

    Runs are serialized per conversation so history stays ordered, and bounded
    by `AGENT_TIMEOUT_SECONDS` so a stalled model call cannot hang the caller.
    """
    conversation = dependencies.conversation
    async with conversation.lock:
        async with asyncio.timeout(AGENT_TIMEOUT_SECONDS):
            result = await dependencies.agent.run(
                message, deps=dependencies, message_history=list(conversation.messages)
            )
        conversation.messages.extend(result.new_messages())
        trim_history(conversation.messages)
    return result.output.strip()


async def check_groq_model(settings: Settings) -> None:
    """Warn at startup when GROQ_MODEL is not available to the configured key.

    Purely diagnostic: failures are logged and never block the application.
    """
    if settings.groq_api_key is None:
        return
    client = AsyncGroq(api_key=settings.groq_api_key.get_secret_value())
    try:
        async with asyncio.timeout(MODEL_CHECK_TIMEOUT_SECONDS):
            models = await client.models.list()
    except Exception as exc:
        logger.warning("Could not verify GROQ_MODEL availability (%s)", type(exc).__name__)
        return
    finally:
        await client.close()
    available = {model.id for model in models.data}
    if settings.groq_model in available:
        logger.info("Groq reasoning model %s is available", settings.groq_model)
    else:
        logger.error(
            "GROQ_MODEL %r is not available for this Groq API key; available models: %s",
            settings.groq_model,
            ", ".join(sorted(available)),
        )
