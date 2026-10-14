import asyncio
from contextlib import asynccontextmanager
from importlib import import_module

import pytest

from app.core.config import Settings


@pytest.mark.parametrize("fail_during_lifespan", [False, True])
async def test_shutdown_closes_calls_before_provider_and_agent(monkeypatch, fail_during_lifespan):
    main = import_module("app.main")
    order = []

    @asynccontextmanager
    async def agent_context():
        order.append("agent_open")
        try:
            yield object()
        finally:
            order.append("agent_close")

    async def model_check(settings):
        await asyncio.Event().wait()

    class Provider:
        def __init__(self, settings):
            pass

        async def aclose(self):
            order.append("provider_close")

    class PhoneCalls:
        def __init__(self, **kwargs):
            pass

        async def aclose(self):
            order.append("phone_close")

    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: Settings(
            groq_api_key="test", realtime_voice_api_key="test", openai_webhook_secret="test"
        ),
    )
    monkeypatch.setattr(main, "create_agent", lambda settings: agent_context())
    monkeypatch.setattr(main, "check_reasoning_model", model_check)
    monkeypatch.setattr(main, "OpenAISipProvider", Provider)
    monkeypatch.setattr(main, "PhoneCallService", PhoneCalls)
    try:
        async with main.lifespan(main.create_app()):
            if fail_during_lifespan:
                raise RuntimeError("application failure")
    except RuntimeError:
        assert fail_during_lifespan
    assert order == ["agent_open", "phone_close", "provider_close", "agent_close"]
