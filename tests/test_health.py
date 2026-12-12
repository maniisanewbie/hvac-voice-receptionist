from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.main import app


def test_app_imports() -> None:
    assert isinstance(app, FastAPI)


async def test_health() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    # A source checkout has no baked-in commit, and that reads as null rather
    # than a guessed build.
    assert body.get("build") in (None, "")


async def test_health_reports_the_build_the_image_was_made_from() -> None:
    """One request tells an operator which commit a live container is running."""
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        app.state.settings = SimpleNamespace(build_commit="9015f60")
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "build": "9015f60"}


def test_ready_missing_config_is_503_without_secrets() -> None:
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        response = client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_configured", "scope": "phone_configuration"}


def test_ready_checks_enabled_tenants_and_shutdown() -> None:
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from app.core.config import Settings
    from app.tenants.registry import load_tenant_registry

    with TestClient(app) as client:
        app.state.settings = Settings(
            realtime_voice_api_key="PRIVATE",
            openai_webhook_secret="PRIVATE",
        )
        app.state.tenants = load_tenant_registry(app.state.settings)
        app.state.phone_calls = SimpleNamespace(closing=False)
        response = client.get("/ready")
        assert response.status_code == 200
        assert response.json()["status"] == "configured"
        assert "PRIVATE" not in response.text
        app.state.phone_calls.closing = True
        assert client.get("/ready").status_code == 503



def test_a_build_that_could_not_name_its_commit_reports_nothing() -> None:
    """The Dockerfile's "unknown" default is not a build, so it must not be reported as one."""
    from app.core.config import Settings

    settings = Settings(build_commit="unknown")
    assert settings.build_commit == ""
    assert Settings(build_commit="  ").build_commit == ""
    assert Settings(build_commit="9015f60").build_commit == "9015f60"
