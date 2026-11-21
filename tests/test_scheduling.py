"""Work calendar: pending appointment requests, resolution, tool integration."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agent.agent import process_user_message
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.scheduling.calendar import (
    LocalWorkCalendar,
    NoWorkCalendar,
    PendingAppointmentRequest,
    calendar_for,
)
from app.tenants.models import Tenant
from tests.test_receptionist import make_deps, scripted_model


def make_request(**overrides) -> PendingAppointmentRequest:
    fields = {
        "tenant_id": "acme",
        "call_id": "call123",
        "business_name": "Acme HVAC",
        "caller_name": "Jordan",
        "callback_phone": "555 123 4567",
        "service_address": "12 Elm Street",
        "system_type": "central AC",
        "issue_summary": "AC not cooling",
        "urgency": "urgent",
        "preferred_window": "tomorrow morning",
    }
    return PendingAppointmentRequest(**(fields | overrides))


async def test_local_calendar_appends_pending_request(tmp_path: Path) -> None:
    path = tmp_path / "pending.jsonl"
    calendar = LocalWorkCalendar(path)
    request = make_request()

    reference = await calendar.submit_request(request)

    assert reference == request.request_id
    record = json.loads(path.read_text().splitlines()[0])
    assert record["type"] == "pending_appointment"
    assert record["status"] == "pending_confirmation"
    assert record["tenant_id"] == "acme"
    assert record["caller_name"] == "Jordan"
    assert record["callback_phone"] == "555 123 4567"
    assert record["preferred_window"] == "tomorrow morning"
    assert record["urgency"] == "urgent"
    assert "created_at" in record


async def test_no_work_calendar_returns_no_reference() -> None:
    assert await NoWorkCalendar().submit_request(make_request()) is None


async def test_request_appointment_dispatches_to_calendar(tmp_path: Path) -> None:
    path = tmp_path / "pending.jsonl"
    deps = make_deps()
    deps.calendar = LocalWorkCalendar(path)
    deps.intake.caller_name = "Dana"
    deps.intake.callback_phone = "555 123 4567"
    deps.intake.service_address = "12 Elm Street"
    deps.intake.issue_summary = "AC not cooling"

    with deps.agent.override(
        model=scripted_model(("request_appointment", {"preferred_window": "tomorrow morning"}))
    ):
        await process_user_message("Caller: Tomorrow morning works.", deps)

    appointment = deps.intake.appointment
    assert appointment is not None
    assert appointment.status == "pending_confirmation"
    assert appointment.calendar_ref is not None
    record = json.loads(path.read_text().splitlines()[0])
    assert record["request_id"] == appointment.calendar_ref
    assert record["call_id"] == deps.call.call_id
    assert record["caller_name"] == "Dana"
    assert record["issue_summary"] == "AC not cooling"
    assert record["preferred_window"] == "tomorrow morning"


async def test_request_appointment_without_calendar_stays_internal() -> None:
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
    assert deps.intake.appointment.calendar_ref is None


def test_calendar_for_prefers_tenant_over_platform(tmp_path: Path) -> None:
    tenant_path = tmp_path / "tenant.jsonl"
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme HVAC"),
        calendar={"type": "local", "path": str(tenant_path)},
    )
    settings = Settings(work_calendar_path=tmp_path / "platform.jsonl")
    calendar = calendar_for(tenant, settings)
    assert isinstance(calendar, LocalWorkCalendar)
    assert calendar._path == tenant_path


def test_calendar_for_platform_fallback_and_default(tmp_path: Path) -> None:
    tenant = Tenant(id="acme", business=BusinessProfile(name="Acme HVAC"))
    settings = Settings(work_calendar_path=tmp_path / "platform.jsonl")
    assert isinstance(calendar_for(tenant, settings), LocalWorkCalendar)
    assert isinstance(calendar_for(None, settings), LocalWorkCalendar)
    assert isinstance(calendar_for(tenant, Settings()), NoWorkCalendar)


def test_tenant_calendar_config_validation() -> None:
    tenant = Tenant(
        id="acme",
        business=BusinessProfile(name="Acme HVAC"),
        calendar={"type": "local", "path": "cal/acme.jsonl"},
    )
    assert tenant.calendar is not None
    assert tenant.calendar.path == Path("cal/acme.jsonl")
    with pytest.raises(ValidationError):
        Tenant(
            id="acme",
            business=BusinessProfile(name="Acme HVAC"),
            calendar={"type": "pigeon", "path": "x.jsonl"},
        )
    with pytest.raises(ValidationError):
        Tenant(
            id="acme",
            business=BusinessProfile(name="Acme HVAC"),
            calendar={"type": "local"},
        )

