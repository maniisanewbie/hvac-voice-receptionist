"""Caller details reach the report even when the model never hands off.

The realtime model runs the conversation and only reaches the backend through a
delegation, so `update_call_intake` used to be the only writer of a name, an
address or a problem. A caller who gave all three and never triggered a handoff
left the shop a blank report. These tests pin the fix: the backend records the
caller's own words and fills the intake itself.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.agent.agent import create_agent
from app.agent.dependencies import AgentDependencies
from app.agent.intake_writer import (
    MAX_CALLER_WORDS,
    fill_from_conversation,
    record_caller_words,
)
from app.business.profile import BusinessProfile
from app.calls.bridge import VoiceAgentBridge
from app.core.config import Settings
from app.reporting.report import report_call, reporter_for
from app.telephony.call import CallContext
from app.voice.session import TranscriptEvent

FRAGMENTS = (
    "Hi, this is Dana.",
    "It's 42 Maple Street, Indianapolis.",
    "The furnace won't light and it's been two days.",
    "Call me back at 317-555-0100.",
)


def settings(tmp_path: Path, **kwargs) -> Settings:
    return Settings(
        _env_file=None,
        realtime_voice_api_key="synthetic",
        call_report_path=tmp_path / "calls.jsonl",
        call_summary_enabled=False,
        intake_model_extraction_enabled=False,
        **kwargs,
    )


def deps_for(tmp_path: Path, **kwargs) -> AgentDependencies:
    config = settings(tmp_path, **kwargs)
    return AgentDependencies(
        settings=config,
        agent=create_agent(config),
        business=BusinessProfile.from_settings(config),
        call=CallContext(
            channel="phone",
            tenant_id="default",
            caller_number="+15551234567",
            called_number="+15555550100",
        ),
        reporter=reporter_for(None, config),
    )


def hear(deps: AgentDependencies, fragments=FRAGMENTS) -> None:
    """Feed caller fragments the way the bridge does, with no delegation."""
    for text in fragments:
        record_caller_words(deps.conversation, deps.intake, text)


async def test_a_call_with_no_handoff_still_reports_name_address_and_problem(tmp_path):
    deps = deps_for(tmp_path)
    hear(deps)

    # Nothing here delegated: the intake was written from the caller's words.
    await report_call(deps, end_reason="remote", billed_seconds=42.0)

    record = json.loads((tmp_path / "calls.jsonl").read_text().splitlines()[-1])
    intake = record["intake"]
    assert intake["caller_name"] == "Dana"
    assert intake["service_address"] == "42 Maple Street"
    assert intake["issue_summary"].startswith("The furnace won't light")
    assert intake["callback_phone"] == "+13175550100"
    assert record["missing_for_booking"] == []


def test_the_bridge_records_each_caller_fragment_and_ignores_the_assistant():
    deps = deps_for(Path("/tmp/intake-writer-unused"))
    bridge = VoiceAgentBridge(voice=None, deps=deps)  # type: ignore[arg-type]

    bridge._record_transcript(TranscriptEvent(role="user", text="This is Dana"))
    bridge._record_transcript(TranscriptEvent(role="assistant", text="Hi Dana, how can I help?"))
    bridge._record_transcript(TranscriptEvent(role="user", text="42 Maple Street"))

    assert deps.conversation.caller_words == ["This is Dana", "42 Maple Street"]
    assert deps.intake.caller_name == "Dana"
    assert deps.intake.service_address == "42 Maple Street"


def test_a_value_the_model_wrote_is_never_overwritten(tmp_path):
    deps = deps_for(tmp_path)
    deps.intake.caller_name = "Dana Reed"
    deps.intake.service_address = "9 Oak Court"

    hear(deps, ("This is Dana.", "42 Maple Street, Indianapolis", "no heat at all"))

    assert deps.intake.caller_name == "Dana Reed"
    assert deps.intake.service_address == "9 Oak Court"
    # The blank field was still filled.
    assert deps.intake.issue_summary is not None


async def test_nothing_is_invented_when_the_caller_says_nothing(tmp_path):
    deps = deps_for(tmp_path)
    hear(deps, ("hello", "thanks, bye"))

    await report_call(deps, end_reason="remote")

    record = json.loads((tmp_path / "calls.jsonl").read_text().splitlines()[-1])
    intake = record["intake"]
    assert intake["caller_name"] is None
    assert intake["service_address"] is None
    assert intake["issue_summary"] is None
    assert "caller_name" in record["missing_for_booking"]


def test_a_phone_number_is_normalised_and_a_street_number_is_not_one(tmp_path):
    deps = deps_for(tmp_path)
    hear(deps, ("it's 42 Maple Street", "my number is 317 555 0100"))

    assert deps.intake.callback_phone == "+13175550100"
    assert deps.intake.service_address == "42 Maple Street"


def test_the_words_are_bounded(tmp_path):
    deps = deps_for(tmp_path)
    hear(deps, [f"fragment {index}" for index in range(MAX_CALLER_WORDS + 15)])

    assert len(deps.conversation.caller_words) == MAX_CALLER_WORDS
    assert deps.conversation.caller_words[-1] == f"fragment {MAX_CALLER_WORDS + 14}"


async def test_the_end_of_call_pass_asks_the_model_only_for_what_is_missing(tmp_path):
    """A detail the extractors cannot read is offered to one bounded model call."""
    deps = deps_for(tmp_path)
    hear(deps, ("the thing is making a noise",))

    seen: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(str(messages[-1]))
        return ModelResponse(
            parts=[
                TextPart(
                    content=json.dumps(
                        {
                            "caller_name": "Dana",
                            "service_address": "42 Maple Street",
                            "issue_summary": "The furnace is making a noise.",
                        }
                    )
                )
            ]
        )

    filled = await fill_from_conversation(
        deps,
        model=FunctionModel(fn),
        settings=deps.settings.model_copy(update={"intake_model_extraction_enabled": True}),
    )

    assert deps.intake.caller_name == "Dana"
    assert deps.intake.service_address == "42 Maple Street"
    assert set(filled) >= {"caller_name", "service_address"}
    assert seen, "the model should have been asked once"


async def test_a_model_failure_leaves_the_report_as_it_was(tmp_path):
    deps = deps_for(tmp_path)
    hear(deps, ("the thing is making a noise",))

    class Broken:
        async def run(self, *_args, **_kwargs):
            raise TimeoutError("no answer")

    filled = await fill_from_conversation(
        deps,
        model=Broken(),  # type: ignore[arg-type]
        settings=deps.settings.model_copy(update={"intake_model_extraction_enabled": True}),
    )

    assert "caller_name" not in filled
    assert deps.intake.caller_name is None
    # What the deterministic pass could read is still there.
    assert deps.intake.issue_summary == "the thing is making a noise"


@pytest.mark.parametrize("word", ["Stop", "stop.", " STOP "])
def test_a_stop_word_is_not_a_name(word):
    deps = deps_for(Path("/tmp/intake-writer-unused"))
    record_caller_words(deps.conversation, deps.intake, word)
    assert deps.intake.caller_name is None


async def test_the_end_of_call_pass_fills_the_intake_on_its_own(tmp_path):
    """Words on the call record, intake untouched: the report pass writes them.

    This is the safety net for a call whose per-turn hook never ran (an older
    bridge, a reattached session). The report still carries the details.
    """
    deps = deps_for(tmp_path)
    deps.conversation.caller_words.extend(FRAGMENTS)

    await report_call(deps, end_reason="remote")

    record = json.loads((tmp_path / "calls.jsonl").read_text().splitlines()[-1])
    intake = record["intake"]
    assert intake["caller_name"] == "Dana"
    assert intake["service_address"] == "42 Maple Street"
    assert intake["issue_summary"].startswith("The furnace won't light")
