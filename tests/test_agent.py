from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.agent.agent import create_agent, process_user_message, trim_history
from app.agent.dependencies import AgentDependencies
from app.business.profile import BusinessProfile
from app.core.config import Settings


async def test_process_user_message_keeps_history() -> None:
    settings = Settings(groq_api_key="test", realtime_voice_api_key="test")
    agent = create_agent(settings)
    deps = AgentDependencies(
        settings=settings, agent=agent, business=BusinessProfile.from_settings(settings)
    )
    captured: list[list] = []

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        captured.append(list(messages))
        return ModelResponse(parts=[TextPart(content=f"answer {len(captured)}")])

    with agent.override(model=FunctionModel(model_fn)):
        first = await process_user_message("Caller: hello", deps)
        second = await process_user_message("Caller: follow up", deps)

    assert first == "answer 1"
    assert second == "answer 2"
    assert len(captured) == 2
    # Second model call receives the first exchange in its message history.
    history = captured[1]
    assert len(history) >= 2
    assert isinstance(history[0], ModelRequest)
    assert any(
        isinstance(part, UserPromptPart) and part.content == "Caller: hello"
        for message in history
        if isinstance(message, ModelRequest)
        for part in message.parts
    )
    # The second run's messages are the first exchange plus its new request.
    assert len(deps.conversation.messages) == len(history) + 1


def test_agent_applies_configured_reasoning_effort() -> None:
    settings = Settings(groq_api_key="test", groq_reasoning_effort="medium")
    assert create_agent(settings).model_settings == {"groq_reasoning_effort": "medium"}


def test_trim_history_keeps_recent_messages_starting_on_request() -> None:
    messages: list = []
    for i in range(10):
        messages.append(ModelRequest(parts=[UserPromptPart(content=f"q{i}")]))
        messages.append(ModelResponse(parts=[TextPart(content=f"a{i}")]))

    trim_history(messages, limit=5)

    assert len(messages) == 4
    assert isinstance(messages[0], ModelRequest)
    assert messages[0].parts[0].content == "q8"


async def test_process_user_message_strips_output() -> None:
    settings = Settings(groq_api_key="test", realtime_voice_api_key="test")
    agent = create_agent(settings)
    deps = AgentDependencies(
        settings=settings, agent=agent, business=BusinessProfile.from_settings(settings)
    )

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="  Paris.\n")])

    with agent.override(model=FunctionModel(model_fn)):
        assert await process_user_message("Caller: capital of France?", deps) == "Paris."
