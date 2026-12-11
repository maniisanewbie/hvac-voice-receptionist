import asyncio
import json
from contextlib import asynccontextmanager
from importlib import import_module

import pytest

from app.core.config import Settings


def _tenants_file(tmp_path) -> str:
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": [{"id": "acme", "business": {"name": "Acme"}}]}))
    return str(path)


def _stub_phone_stack(monkeypatch, main) -> list[str]:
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

    monkeypatch.setattr(main, "create_agent", lambda settings: agent_context())
    monkeypatch.setattr(main, "check_reasoning_model", model_check)
    monkeypatch.setattr(main, "OpenAISipProvider", Provider)
    monkeypatch.setattr(main, "PhoneCallService", PhoneCalls)
    return order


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
        lambda: Settings(realtime_voice_api_key="test", openai_webhook_secret="test"),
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


async def test_file_mode_starts_watch_and_phone_service_without_tenant_key(
    monkeypatch, tmp_path
) -> None:
    main = import_module("app.main")
    order = _stub_phone_stack(monkeypatch, main)
    settings = Settings(
        realtime_voice_api_key="test",
        tenants_file=_tenants_file(tmp_path),
        tenants_reload_interval_seconds=5.0,
    )
    watched = asyncio.Event()

    async def fake_watch(self, interval: float) -> None:
        assert interval == 5.0
        watched.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(main.ReloadingTenantRegistry, "watch", fake_watch)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()
    async with main.lifespan(app):
        await asyncio.wait_for(watched.wait(), 1)
        # Agent exists, no tenant key: file mode still creates the service.
        assert app.state.phone_calls is not None
        assert isinstance(app.state.tenants, main.ReloadingTenantRegistry)
    # The watch task was cancelled cleanly (no exception escapes lifespan).
    assert order == ["agent_open", "phone_close", "provider_close", "agent_close"]


async def test_file_mode_zero_interval_starts_no_watch(monkeypatch, tmp_path) -> None:
    main = import_module("app.main")
    _stub_phone_stack(monkeypatch, main)
    settings = Settings(
        realtime_voice_api_key="test",
        tenants_file=_tenants_file(tmp_path),
        tenants_reload_interval_seconds=0.0,
    )
    watched = asyncio.Event()

    async def fake_watch(self, interval: float) -> None:
        watched.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(main.ReloadingTenantRegistry, "watch", fake_watch)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()
    async with main.lifespan(app):
        await asyncio.sleep(0.05)
        assert not watched.is_set()
        assert app.state.phone_calls is not None


def test_file_mode_disables_browser_channel(monkeypatch, tmp_path) -> None:
    main = import_module("app.main")
    settings = Settings(tenants_file=_tenants_file(tmp_path))
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()

    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        assert client.get("/").status_code == 404
        assert client.get("/health").status_code == 200
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/voice"):
                pass


def test_single_tenant_mode_still_serves_browser_channel(monkeypatch) -> None:
    main = import_module("app.main")
    monkeypatch.setattr(main, "get_settings", lambda: Settings())
    app = main.create_app()

    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        # The WS route exists: it connects and reports the missing agent.
        with client.websocket_connect("/ws/voice") as ws:
            assert ws.receive_json()["type"] == "error"



async def test_startup_says_out_loud_when_demo_mode_is_on(monkeypatch, tmp_path, caplog) -> None:
    """A demo-mode deployment must not be quiet about it: it changes what callers hear."""
    main = import_module("app.main")
    _stub_phone_stack(monkeypatch, main)
    settings = Settings(
        realtime_voice_api_key="test",
        tenants_file=_tenants_file(tmp_path),
        tenants_reload_interval_seconds=0.0,
        prompt_mode="demo",
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    caplog.set_level("WARNING")
    app = main.create_app()
    async with main.lifespan(app):
        pass

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("PROMPT_MODE=demo" in line for line in warnings), warnings


async def test_startup_is_quiet_about_prompt_mode_on_a_real_line(
    monkeypatch, tmp_path, caplog
) -> None:
    main = import_module("app.main")
    _stub_phone_stack(monkeypatch, main)
    settings = Settings(
        realtime_voice_api_key="test",
        tenants_file=_tenants_file(tmp_path),
        tenants_reload_interval_seconds=0.0,
        prompt_mode="product",
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    caplog.set_level("WARNING")
    app = main.create_app()
    async with main.lifespan(app):
        pass

    assert not any("PROMPT_MODE=demo" in r.getMessage() for r in caplog.records)
