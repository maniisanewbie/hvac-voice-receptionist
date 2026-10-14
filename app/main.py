import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from app.agent.agent import check_reasoning_model, create_agent
from app.api.routes.health import router as health_router
from app.api.routes.webhooks import router as webhooks_router
from app.api.websocket.voice import router as voice_router
from app.calls.phone import PhoneCallService
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.telephony.openai_sip import OpenAISipProvider
from app.tenants.models import openai_api_key_for, openai_webhook_secret_for
from app.tenants.registry import load_tenant_registry

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    app.state.settings = settings
    app.state.tenants = load_tenant_registry(settings)
    async with contextlib.AsyncExitStack() as resources:
        if settings.reasoning_api_key() is None:
            logger.warning(
                "%s is not configured; the reasoning agent is disabled.",
                settings.reasoning_key_name,
            )
            app.state.agent = None
        else:
            app.state.agent = await resources.enter_async_context(create_agent(settings))
            model_check = asyncio.create_task(check_reasoning_model(settings))
            resources.push_async_callback(_stop_model_check, model_check)

        app.state.phone_calls = None
        tenants = await app.state.tenants.list_tenants()
        has_key = any(t.enabled and openai_api_key_for(t, settings) is not None for t in tenants)
        if app.state.agent is not None and has_key:
            provider = OpenAISipProvider(settings)
            resources.push_async_callback(provider.aclose)
            app.state.phone_calls = PhoneCallService(
                settings=settings,
                tenants=app.state.tenants,
                agent=app.state.agent,
                provider=provider,
            )
            # LIFO cleanup drains calls before closing provider and agent clients.
            resources.push_async_callback(app.state.phone_calls.aclose)
            if not any(
                t.enabled and openai_webhook_secret_for(t, settings) is not None for t in tenants
            ):
                logger.warning(
                    "OPENAI_WEBHOOK_SECRET is not configured for any tenant; "
                    "phone webhooks will be rejected as not_configured."
                )
        else:
            logger.warning(
                "Phone calls disabled: configure the reasoning model and an enabled "
                "tenant's OpenAI key."
            )
        yield


async def _stop_model_check(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def create_app() -> FastAPI:
    configure_logging()
    webhook_only = get_settings().webhook_only
    app = FastAPI(
        title="voice-ai-agent",
        lifespan=lifespan,
        docs_url=None if webhook_only else "/docs",
        redoc_url=None if webhook_only else "/redoc",
        openapi_url=None if webhook_only else "/openapi.json",
    )
    app.include_router(webhooks_router)
    if webhook_only:
        logger.info("WEBHOOK_ONLY is set: only OpenAI webhooks are exposed.")
    else:
        app.include_router(health_router)
        app.include_router(voice_router)

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

    return app


app = create_app()
