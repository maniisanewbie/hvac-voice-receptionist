"""Free regression tests for shop workflows and after-hours admission."""

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pydantic_ai import RunContext
from starlette.websockets import WebSocketDisconnect

from app.agent.prompts import RECEPTIONIST_INSTRUCTIONS, call_context_instructions
from app.agent.tools.receptionist import defer_shop_question, record_shop_intake
from app.api.websocket.voice import get_agent_dependencies, get_tenant, router
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.core.workflow import CoveragePolicy, HoursWindow, IntakeQuestion
from app.tenants.models import Tenant
from app.voice.openai_live import build_live_instructions
from tests.test_openai_sip import sign
from tests.test_phone_calls import incoming_payload, make_service, make_tenant
from tests.test_reporting import make_deps


@pytest.mark.parametrize(
    "local,covered",
    [
        ("2026-11-23T07:59:59-05:00", True),
        ("2026-11-23T08:00:00-05:00", False),
        ("2026-11-23T16:59:59-05:00", False),
        ("2026-11-23T17:00:00-05:00", True),
        ("2026-11-22T12:00:00-05:00", True),
    ],
)
def test_after_hours_half_open_boundaries(local, covered):
    policy = CoveragePolicy(
        mode="after_hours", business_hours={0: [{"start": "08:00", "end": "17:00"}]}
    )
    assert policy.covers("America/New_York", now=datetime.fromisoformat(local)) is covered


@pytest.mark.parametrize(
    "local,covered",
    [
        ("2026-11-23T21:59:59-05:00", True),
        ("2026-11-23T22:00:00-05:00", False),
        ("2026-11-24T05:59:59-05:00", False),
        ("2026-11-24T06:00:00-05:00", True),
    ],
)
def test_overnight_business_shift(local, covered):
    policy = CoveragePolicy(
        mode="after_hours", business_hours={0: [{"start": "22:00", "end": "06:00"}]}
    )
    assert policy.covers("America/New_York", now=datetime.fromisoformat(local)) is covered


@pytest.mark.parametrize("instant", ["2026-11-01T05:30:00+00:00", "2026-11-01T06:30:00+00:00"])
def test_both_repeated_dst_hours_use_local_business_hours(instant):
    policy = CoveragePolicy(
        mode="after_hours", business_hours={6: [{"start": "01:00", "end": "02:00"}]}
    )
    assert not policy.covers("America/New_York", now=datetime.fromisoformat(instant))


def test_holiday_is_fully_covered_and_invalid_schedules_fail_closed():
    policy = CoveragePolicy(
        mode="after_hours",
        business_hours={0: [{"start": "08:00", "end": "17:00"}]},
        closed_dates=["2026-11-23"],
    )
    assert policy.covers("America/New_York", now=datetime(2026, 11, 23, 15, tzinfo=UTC))
    with pytest.raises(ValidationError):
        CoveragePolicy(mode="after_hours")
    with pytest.raises(ValidationError):
        CoveragePolicy(business_hours={8: []})
    with pytest.raises(ValidationError):
        HoursWindow(start="08:00", end="08:00")
    with pytest.raises(ValidationError):
        HoursWindow(start="08:00+01:00", end="09:00")
    with pytest.raises(ValueError):
        policy.covers("UTC", now=datetime(2026, 11, 23))


@pytest.mark.parametrize("mode,accepted", [("always", True), ("disabled", False)])
async def test_phone_coverage_gate_runs_before_accept(mode, accepted):
    service, provider = make_service(
        [make_tenant("default", coverage={"mode": mode})],
        default_tenant_id="default",
        call_log_path=None,
    )
    body = incoming_payload("coverage-" + mode)
    try:
        await service.receive_webhook(body, sign(body))
        import asyncio

        for _ in range(100):
            if provider.accepted or provider.rejected:
                break
            await asyncio.sleep(0.005)
        assert bool(provider.accepted) is accepted
        assert bool(provider.rejected) is not accepted
        if not accepted:
            assert provider.rejected[0][2] == 480
            assert not provider.voices
    finally:
        await service.aclose()


def test_browser_cannot_bypass_disabled_coverage():
    app = FastAPI()
    app.include_router(router)
    app.state.settings = Settings()
    tenant = Tenant(
        id="shop-a", business=BusinessProfile(name="Shop A"), coverage={"mode": "disabled"}
    )
    app.dependency_overrides[get_tenant] = lambda: tenant
    app.dependency_overrides[get_agent_dependencies] = lambda: None
    with TestClient(app) as client, pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect("/ws/voice"):
            pytest.fail("Disabled shop must not create a voice session")
    assert error.value.code == 1008


async def test_shop_questions_choices_corrections_and_deferred_answers():
    deps = make_deps(Settings(realtime_voice_api_key="fake", call_log_path=None))
    deps.business = BusinessProfile(
        name="Shop A",
        services=("Furnace repair",),
        tone="Calm and brief",
        custom_script="Ask whether the tenant or landlord is calling.",
        intake_questions=(
            IntakeQuestion(
                key="customer_type", question="Tenant or landlord?", choices=("tenant", "landlord")
            ),
        ),
    )
    ctx = RunContext(deps=deps, model=deps.agent.model, usage=None, prompt="synthetic")
    assert "not configured" in (await record_shop_intake(ctx, "private_field", "unknown")).lower()
    assert "choose" in await record_shop_intake(ctx, "customer_type", "invented option")
    await defer_shop_question(ctx, "customer_type", "later")
    assert deps.intake.custom_deferred == {"customer_type": "later"}
    await record_shop_intake(ctx, "customer_type", "tenant")
    await record_shop_intake(ctx, "customer_type", "landlord")
    assert deps.intake.custom_answers == {"customer_type": "landlord"}
    assert not deps.intake.custom_deferred
    await defer_shop_question(ctx, "customer_type", "declined")
    assert not deps.intake.custom_deferred
    prompt = call_context_instructions(deps)
    assert "Furnace repair" in prompt and "landlord is calling" in prompt
    assert "shop answer customer_type: landlord" in prompt
    assert "Calm and brief" in build_live_instructions(deps.business)
    assert "never the safety" in RECEPTIONIST_INSTRUCTIONS
    other = make_deps(Settings(realtime_voice_api_key="fake", call_log_path=None))
    assert "landlord is calling" not in call_context_instructions(other)
    assert not other.intake.custom_answers


def test_invalid_workflow_and_single_shop_configuration():
    with pytest.raises(ValidationError):
        BusinessProfile(
            name="A",
            intake_questions=[
                {"key": "same", "question": "One?"},
                {"key": "same", "question": "Two?"},
            ],
        )
    with pytest.raises(ValidationError):
        IntakeQuestion(key="bad key", question="Question?")
    with pytest.raises(ValidationError):
        IntakeQuestion(key="type", question="Question?", choices=["same", "same"])
    settings = Settings(
        business_services=["Repair"],
        business_custom_script="Collect model number",
        business_intake_questions=[{"key": "model", "question": "What model?"}],
        business_coverage={"mode": "disabled"},
    )
    from app.tenants.registry import load_tenant_registry

    registry = load_tenant_registry(settings)
    assert registry._by_id["default"].business.services == ("Repair",)
    assert registry._by_id["default"].coverage.mode == "disabled"
