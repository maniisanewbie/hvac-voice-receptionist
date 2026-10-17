from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.groq import GroqModel
from pydantic_ai.models.openai import OpenAIResponsesModel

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
        isinstance(part, UserPromptPart) and part.content.startswith("Caller: hello\n")
        for message in history
        if isinstance(message, ModelRequest)
        for part in message.parts
    )
    # The second run's messages are the first exchange plus its new request.
    assert len(deps.conversation.messages) == len(history) + 1


async def test_instructions_stay_static_and_call_state_rides_the_user_turn() -> None:
    settings = Settings(groq_api_key="test", realtime_voice_api_key="test")
    agent = create_agent(settings)
    deps = AgentDependencies(
        settings=settings, agent=agent, business=BusinessProfile.from_settings(settings)
    )
    instructions: list[str | None] = []
    prompts: list[str] = []

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        instructions.append(info.instructions)
        prompts.append(messages[-1].parts[-1].content)
        return ModelResponse(parts=[TextPart(content="ok")])

    with agent.override(model=FunctionModel(model_fn)):
        await process_user_message("Caller: hello", deps)
        deps.intake.caller_name = "Dana"
        await process_user_message("Caller: it's Dana", deps)

    # Identical instructions every turn keep Groq's cacheable prefix intact.
    assert instructions[0] == instructions[1]
    assert "Dana" not in (instructions[1] or "")
    assert "<call_state>" in prompts[1] and "caller name: Dana" in prompts[1]


def test_groq_agent_applies_configured_reasoning_effort() -> None:
    settings = Settings(
        reasoning_provider="groq", groq_api_key="test", groq_reasoning_effort="medium"
    )
    agent = create_agent(settings)
    assert isinstance(agent.model, GroqModel)
    assert agent.model_settings == {"groq_reasoning_effort": "medium"}


def test_openai_is_default_reasoning_provider_without_storage() -> None:
    agent = create_agent(Settings(realtime_voice_api_key="test"))
    assert isinstance(agent.model, OpenAIResponsesModel)
    assert agent.model.model_name == "gpt-5.4-mini"
    assert agent.model_settings == {"openai_store": False, "openai_reasoning_effort": "none"}


def test_missing_reasoning_key_names_the_setting() -> None:
    import pytest

    with pytest.raises(RuntimeError, match="REALTIME_VOICE_API_KEY"):
        create_agent(Settings(groq_api_key="test"))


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


async def test_model_check_reports_rejected_key_loudly(monkeypatch, caplog) -> None:
    import httpx
    from openai import AuthenticationError

    from app.agent.agent import check_reasoning_model

    request = httpx.Request("GET", "https://api.openai.com/v1/models")

    class Client:
        def __init__(self, **kwargs) -> None:
            self.models = self

        async def list(self):
            raise AuthenticationError(
                "PRIVATE_PROVIDER_MESSAGE",
                response=httpx.Response(401, request=request),
                body=None,
            )

        async def close(self) -> None:
            pass

    monkeypatch.setattr("app.agent.agent.AsyncOpenAI", Client)
    await check_reasoning_model(Settings(realtime_voice_api_key="test"))
    (record,) = [r for r in caplog.records if r.name == "app.agent.agent"]
    assert record.levelname == "ERROR"
    assert "REALTIME_VOICE_API_KEY was rejected" in record.getMessage()
    assert "PRIVATE" not in record.getMessage()
