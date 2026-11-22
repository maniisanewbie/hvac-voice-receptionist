import pytest
from pydantic import ValidationError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.agent.agent import create_agent, process_user_message, trim_history
from app.agent.dependencies import AgentDependencies
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.telephony.call import CallContext


def make_deps(**call_kwargs: str) -> AgentDependencies:
    settings = Settings(
        realtime_voice_api_key="test",
        business_name="Polar Bear Heating",
        business_assistant_name="Riley",
        business_service_area="Springfield and nearby towns",
    )
    return AgentDependencies(
        settings=settings,
        agent=create_agent(settings),
        business=BusinessProfile.from_settings(settings),
        call=CallContext(channel="phone", **call_kwargs),
    )


def scripted_model(*tool_calls: tuple[str, dict], reply: str = "Okay.") -> FunctionModel:
    """Model that makes the given tool calls once, then replies with text."""

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returned = [
            part
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if tool_calls and not returned:
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name=name, args=args, tool_call_id=f"call_{i}")
                    for i, (name, args) in enumerate(tool_calls)
                ]
            )
        return ModelResponse(parts=[TextPart(content=reply)])

    return FunctionModel(fn)


async def test_agent_registers_receptionist_tools() -> None:
    deps = make_deps()
    seen: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.extend(tool.name for tool in info.function_tools)
        return ModelResponse(parts=[TextPart(content="Hi.")])

    with deps.agent.override(model=FunctionModel(fn)):
        await process_user_message("Caller: hello", deps)

    assert set(seen) == {
        "update_call_intake",
        "record_shop_intake",
        "defer_shop_question",
        "defer_call_intake_fields",
        "set_urgency",
        "flag_safety_emergency",
        "request_appointment",
        "list_appointment_slots",
        "book_appointment_slot",
        "request_human_transfer",
        "leave_message_for_staff",
    }


async def test_model_sees_business_caller_id_and_intake() -> None:
    deps = make_deps(caller_number="+15551234567")
    deps.intake.caller_name = "Dana"
    captured: list[tuple[str, str]] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        captured.append((info.instructions or "", messages[-1].parts[-1].content))
        return ModelResponse(parts=[TextPart(content="Hi.")])

    with deps.agent.override(model=FunctionModel(fn)):
        await process_user_message("Caller: hello", deps)

    instructions, prompt = captured[0]
    assert "Safety first" in instructions
    assert prompt.startswith("Caller: hello\n")
    assert "Polar Bear Heating" in prompt
    assert "Your name is Riley" in prompt
    assert "Springfield and nearby towns" in prompt
    assert "Caller ID (unverified): +15551234567" in prompt
    assert "caller name: Dana" in prompt
    assert "still needed before booking: callback_phone, service_address" in prompt


async def test_update_call_intake_records_details() -> None:
    deps = make_deps()
    model = scripted_model(
        (
            "update_call_intake",
            {
                "caller_name": " Dana Smith ",
                "system_type": "furnace",
                "issue_summary": "No heat since last night",
            },
        )
    )
    with deps.agent.override(model=model):
        await process_user_message("Caller: My furnace stopped. I'm Dana Smith.", deps)

    assert deps.intake.caller_name == "Dana Smith"
    assert deps.intake.system_type == "furnace"
    assert deps.intake.issue_summary == "No heat since last night"
    assert deps.intake.missing_for_booking() == ["callback_phone", "service_address"]


async def test_appointment_requires_contact_details() -> None:
    deps = make_deps()
    with deps.agent.override(
        model=scripted_model(("request_appointment", {"preferred_window": "tomorrow morning"}))
    ):
        await process_user_message("Caller: Book me for tomorrow morning.", deps)

    assert deps.intake.appointment is None


async def test_appointment_request_is_pending_confirmation() -> None:
    deps = make_deps()
    deps.intake.caller_name = "Dana"
    deps.intake.callback_phone = "555 123 4567"
    deps.intake.service_address = "12 Elm Street"
    deps.intake.issue_summary = "AC not cooling"
    with deps.agent.override(
        model=scripted_model(("request_appointment", {"preferred_window": "tomorrow morning"}))
    ):
        await process_user_message("Caller: Tomorrow morning works.", deps)

    assert deps.intake.appointment is not None
    assert deps.intake.appointment.preferred_window == "tomorrow morning"
    assert deps.intake.appointment.status == "not_submitted"


async def test_safety_emergency_sets_emergency_urgency() -> None:
    deps = make_deps()
    with deps.agent.override(
        model=scripted_model(("flag_safety_emergency", {"hazard": "gas_smell"}))
    ):
        await process_user_message("Caller: I smell gas near the furnace.", deps)

    assert deps.intake.safety_hazard == "gas_smell"
    assert deps.intake.urgency == "emergency"


async def test_transfer_without_telephony_takes_a_message() -> None:
    deps = make_deps()
    returns: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_returns = [
            part
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if not tool_returns:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="request_human_transfer",
                        args={"reason": "wants a manager"},
                        tool_call_id="c1",
                    )
                ]
            )
        returns.append(str(tool_returns[0].content))
        return ModelResponse(parts=[TextPart(content="I can take a message.")])

    with deps.agent.override(model=FunctionModel(fn)):
        await process_user_message("Caller: Let me talk to a manager.", deps)

    assert deps.intake.transfer_requested
    assert "Live transfer is not available" in returns[0]


async def test_transfer_uses_call_control_when_available() -> None:
    class FakeCallControl:
        def __init__(self) -> None:
            self.transferred = False

        @property
        def can_transfer(self) -> bool:
            return True

        async def transfer_to_staff(self) -> None:
            self.transferred = True

        async def hang_up(self) -> None:
            return None

    deps = make_deps()
    control = FakeCallControl()
    deps.call_control = control
    with deps.agent.override(
        model=scripted_model(("request_human_transfer", {"reason": "billing question"}))
    ):
        await process_user_message("Caller: Can I talk to someone?", deps)

    assert control.transferred


def test_trim_history_never_orphans_tool_returns() -> None:
    messages: list[ModelMessage] = []
    for i in range(6):
        messages.append(ModelRequest(parts=[UserPromptPart(content=f"q{i}")]))
        messages.append(
            ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id=f"c{i}")])
        )
        messages.append(
            ModelRequest(parts=[ToolReturnPart(tool_name="t", content="ok", tool_call_id=f"c{i}")])
        )
        messages.append(ModelResponse(parts=[TextPart(content=f"a{i}")]))

    trim_history(messages, limit=6)

    first = messages[0]
    assert isinstance(first, ModelRequest)
    assert isinstance(first.parts[0], UserPromptPart)
    assert first.parts[0].content == "q5"


def test_invalid_business_timezone_is_rejected() -> None:
    with pytest.raises(ValidationError, match="Unknown IANA timezone"):
        Settings(business_timezone="Mars/Olympus")


@pytest.mark.parametrize(
    ("backend_text", "spoken_text"),
    [
        ("Okay, got it. What is the furnace doing?", "What is the furnace doing?"),
        (
            "Sure. Leave the building now and call 911 from outside.",
            "Leave the building now and call 911 from outside.",
        ),
        (
            "Got it. Your request is pending staff confirmation, not a reservation.",
            "Your request is pending staff confirmation, not a reservation.",
        ),
        ("Okay. Is your callback 5 5 5 1 2 3 4?", "Is your callback 5 5 5 1 2 3 4?"),
        ("Yes, your message was recorded.", "Yes, your message was recorded."),
    ],
)
async def test_backend_spoken_reply_removes_only_stock_prefixes(
    backend_text: str, spoken_text: str
) -> None:
    deps = make_deps()
    captured: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        captured.append(info.instructions or "")
        return ModelResponse(parts=[TextPart(content=backend_text)])

    with deps.agent.override(model=FunctionModel(fn)):
        assert await process_user_message("Caller: the furnace is broken", deps) == spoken_text

    assert "Do not add stock lead-ins" in captured[0]
    assert "Still confirm callback numbers, addresses" in captured[0]
    assert "Never shorten or soften urgent safety instructions" in captured[0]
