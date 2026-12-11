import asyncio
import os
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from pydantic_ai import RunContext
from pydantic_ai.models.function import FunctionModel

from app.agent.agent import process_user_message
from app.agent.state import PostgresCallStateStore, state_key
from app.agent.tools.receptionist import defer_call_intake_fields, update_call_intake
from tests.test_receptionist import make_deps, scripted_model


def ctx(deps):
    return RunContext(deps=deps, model=deps.agent.model, usage=None, prompt="test")


async def test_later_is_not_forgotten_or_satisfied():
    deps = make_deps()
    deps.intake.caller_name = "Dana"
    await defer_call_intake_fields(ctx(deps), ["callback_phone"], "later")
    assert "callback_phone" in deps.intake.missing_for_booking()
    assert "callback_phone" not in deps.intake.next_fields()
    assert "do not ask again" in deps.intake.describe()
    await update_call_intake(ctx(deps), callback_phone="5551234567")
    assert "callback_phone" not in deps.intake.deferred_fields
    assert deps.intake.callback_phone == "5551234567"


async def test_decline_does_not_erase_existing_detail():
    deps = make_deps()
    deps.intake.callback_phone = "5551234567"
    await defer_call_intake_fields(ctx(deps), ["callback_phone", "service_address"], "declined")
    assert deps.intake.deferred_fields == {"service_address": "declined"}


def test_provider_session_key_survives_dependency_rebuild():
    first = make_deps().call
    first = replace(first, provider_session_id="session-123")
    assert state_key(first) == state_key(replace(first, call_id="another-generated-id"))
    assert state_key(first) != state_key(replace(first, provider_session_id="other-session"))


async def test_failure_keeps_in_memory_state_and_no_false_persistence(monkeypatch):
    deps = make_deps()
    deps.settings.call_state_database_url = SecretStr("postgresql://fake")
    monkeypatch.setattr(PostgresCallStateStore, "load", AsyncMock(side_effect=OSError))
    monkeypatch.setattr(PostgresCallStateStore, "save", AsyncMock(side_effect=OSError))
    with deps.agent.override(model=scripted_model(
        ("update_call_intake", {"caller_name": "Dana"}),
    )):
        await process_user_message("Caller: Dana.", deps)
    assert deps.intake.caller_name == "Dana"
    assert not deps.conversation.state_persisted


async def test_timed_out_model_preserves_partial_tool_state(monkeypatch):
    deps = make_deps()
    deps.settings.call_state_database_url = SecretStr("postgresql://fake")
    saved = AsyncMock()
    monkeypatch.setattr(PostgresCallStateStore, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(PostgresCallStateStore, "save", saved)
    monkeypatch.setattr("app.agent.agent.AGENT_TIMEOUT_SECONDS", 0.01)

    async def slow(messages, info):
        deps.intake.caller_name = "Dana"
        await asyncio.sleep(1)

    with deps.agent.override(model=FunctionModel(slow)), pytest.raises(TimeoutError):
        await process_user_message("Caller: Dana.", deps)
    if deps.conversation.state_save_task is not None:
        await deps.conversation.state_save_task
    assert saved.call_args.args[-1].caller_name == "Dana"
    assert deps.conversation.state_persisted


async def test_persistence_disabled_does_not_connect(monkeypatch):
    deps = make_deps()
    deps.settings.call_state_database_url = None
    connect = AsyncMock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr("psycopg.AsyncConnection.connect", connect)
    with deps.agent.override(model=scripted_model()):
        await process_user_message("Caller: Hello.", deps)
    connect.assert_not_called()


@pytest.mark.skipif(not os.getenv("LOCAL_TEST_POSTGRES_DSN"), reason="local Postgres required")
async def test_real_postgres_restart_tenant_isolation_and_correction():
    dsn = os.environ["LOCAL_TEST_POSTGRES_DSN"]
    store = PostgresCallStateStore(dsn)
    await store.initialize()
    identity = uuid4().hex
    deps = make_deps()
    deps.settings.call_state_database_url = SecretStr(dsn)
    deps.call = replace(deps.call, tenant_id="shop-a", provider_session_id=identity)
    with deps.agent.override(model=scripted_model(
        ("update_call_intake", {"caller_name": "Dana"}),
        ("defer_call_intake_fields", {"fields": ["callback_phone"], "status": "later"}),
    )):
        await process_user_message("Caller: Dana. I'll give my number later.", deps)
    if deps.conversation.state_save_task is not None:
        await deps.conversation.state_save_task
    second = make_deps()
    second.settings.call_state_database_url = SecretStr(dsn)
    second.call = replace(second.call, tenant_id="shop-a", provider_session_id=identity)
    with second.agent.override(model=scripted_model(
        ("update_call_intake", {"caller_name": "Dina"}),
    )):
        await process_user_message("Caller: Actually my name is Dina.", second)
    if second.conversation.state_save_task is not None:
        await second.conversation.state_save_task
    assert second.intake.caller_name == "Dina"
    assert second.intake.deferred_fields == {"callback_phone": "later"}
    restored = await PostgresCallStateStore(dsn).load("shop-a", state_key(second.call))
    assert restored == second.intake
    assert await store.load("shop-b", state_key(second.call)) is None
    assert await store.load("shop-a", "phone:different-call") is None
    with pytest.raises(ValueError):
        await store.delete_older_than(0)
