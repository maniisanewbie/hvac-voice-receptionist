import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, RedirectResponse

from app.agent.agent import TenantAgents, check_reasoning_model, create_agent
from app.api.routes import voice_gate
from app.api.routes.admin import router as admin_router
from app.api.routes.admin_clients import router as admin_clients_router
from app.api.routes.admin_context import SECURITY_HEADERS
from app.api.routes.admin_context import router as admin_context_router
from app.api.routes.admin_inbox import router as admin_inbox_router
from app.api.routes.admin_money import router as admin_money_router
from app.api.routes.admin_network import router as admin_network_router
from app.api.routes.admin_onboarding import router as admin_onboarding_router
from app.api.routes.admin_shops import router as admin_shops_router
from app.api.routes.clients import router as clients_router
from app.api.routes.dashboard import router as dashboard_router
from app.api.routes.health import router as health_router
from app.api.routes.owner_sms import router as owner_sms_router
from app.api.routes.recording import router as recording_router
from app.api.routes.sms_chat import router as sms_chat_router
from app.api.routes.unified_sms import SECURITY_HEADERS as SMS_TEST_HEADERS
from app.api.routes.unified_sms import router as unified_sms_router
from app.api.routes.voice_gate import router as voice_gate_router
from app.api.routes.webhooks import router as webhooks_router
from app.api.websocket.voice import router as voice_router
from app.calls.phone import PhoneCallService
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.sms_switch import sms_sending_allowed
from app.sms_inbox import InMemorySmsInbox, PostgresSmsInbox
from app.telephony.openai_sip import OpenAISipProvider
from app.tenants.db_registry import DbTenantRegistry
from app.tenants.models import openai_api_key_for, openai_webhook_secret_for
from app.tenants.registry import ReloadingTenantRegistry, load_tenant_registry
from app.tenants.store import PostgresTenantRecordStore
from app.unified_sms.agent import UnifiedSmsAgent
from app.unified_sms.store import InMemoryContactMemoryStore, PostgresContactMemoryStore

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    app.state.settings = settings
    if settings.prompt_mode == "demo":
        # Demo mode is not a silent test flag: it changes what a caller hears.
        logger.warning(
            "PROMPT_MODE=demo: every caller is told this is the demo line and asked to "
            "role-play a customer. Set PROMPT_MODE=product for a shop's real line."
        )
    if settings.call_state_required and settings.call_state_database_url is None:
        raise RuntimeError("CALL_STATE_REQUIRED needs CALL_STATE_DATABASE_URL")
    if settings.call_state_database_url is not None:
        try:
            async with asyncio.timeout(settings.call_state_timeout_seconds):
                await _init_durable_stores(settings.call_state_database_url.get_secret_value())
            app.state.call_state_ready = True
        except Exception as exc:
            # Never claim persistence is active when startup could not initialize it.
            logger.error("Postgres call state unavailable (%s)", type(exc).__name__)
            if settings.call_state_required:
                raise RuntimeError("Required durable call/report storage is unavailable") from None
            app.state.call_state_ready = False
            app.state.call_state_recovery = asyncio.create_task(
                _postgres_recovery(
                    app, settings.call_state_database_url.get_secret_value()
                )
            )

    app.state.tenants = load_tenant_registry(settings)
    app.state.tenant_store = None
    app.state.setup_store = None
    if settings.call_state_database_url is not None:
        # Shops added on the admin page live in the database, next to the shops
        # the server file describes. If the table cannot be reached the app keeps
        # running on the file alone; calls must not depend on the admin page.
        tenant_store = PostgresTenantRecordStore(
            settings.call_state_database_url.get_secret_value()
        )
        try:
            async with asyncio.timeout(settings.call_state_timeout_seconds):
                await tenant_store.initialize()
            app.state.tenant_store = tenant_store
            app.state.tenants = DbTenantRegistry(app.state.tenants, tenant_store)
        except Exception as exc:
            logger.error(
                "Shop records unavailable (%s); using the server file only",
                type(exc).__name__,
            )
    # The shop setup checklist: durable when there is a database, in memory
    # otherwise, so the admin page still renders on a preview deploy.
    from app.admin.setup import InMemorySetupStore, PostgresSetupStore

    setup_store: object = InMemorySetupStore()
    if settings.call_state_database_url is not None:
        candidate = PostgresSetupStore(settings.call_state_database_url.get_secret_value())
        try:
            async with asyncio.timeout(settings.call_state_timeout_seconds):
                await candidate.initialize()
            setup_store = candidate
        except Exception as exc:
            logger.error(
                "Shop setup records unavailable (%s); checklist will not persist",
                type(exc).__name__,
            )
    app.state.setup_store = setup_store
    # The panel's own password: a scrypt hash in the database, so it survives a
    # revision and can be changed from the panel without a redeploy. The deploy
    # token stays the initial password and the fallback until one is stored.
    from app.admin.panel_password import (
        InMemoryPanelStore,
        PanelPassword,
        PostgresPanelStore,
    )

    panel_store: object = InMemoryPanelStore()
    if settings.call_state_database_url is not None:
        panel_candidate = PostgresPanelStore(
            settings.call_state_database_url.get_secret_value()
        )
        try:
            async with asyncio.timeout(settings.call_state_timeout_seconds):
                await panel_candidate.initialize()
            panel_store = panel_candidate
        except Exception as exc:
            logger.error(
                "Panel settings unavailable (%s); a password change will not survive a restart",
                type(exc).__name__,
            )
    def _deploy_token() -> str | None:
        live = getattr(app.state, "settings", None) or settings
        token = live.owner_dashboard_token
        return token.get_secret_value() if token is not None else None

    panel = PanelPassword(panel_store, deploy_token=_deploy_token)
    await panel.initialize()
    app.state.panel_password = panel
    app.state.sms_inbox = None
    app.state.unified_sms_store = None
    app.state.unified_sms_agent = None
    if settings.unified_sms_enabled:
        dsn = (
            settings.call_state_database_url.get_secret_value()
            if settings.call_state_database_url is not None
            else None
        )
        ephemeral_ok = (
            settings.unified_sms_allow_ephemeral
            and settings.unified_sms_dry_run
            and not settings.unified_sms_auto_reply
            and settings.unified_sms_api_key is None
        )
        if dsn is None and not ephemeral_ok:
            raise RuntimeError("Unified SMS requires durable Postgres before real data or sends")
        unified_store = (
            PostgresContactMemoryStore(dsn) if dsn is not None else InMemoryContactMemoryStore()
        )
        # Texts on the shared number that belong to no single shop wait here.
        sms_inbox = PostgresSmsInbox(dsn) if dsn is not None else InMemorySmsInbox()
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            await sms_inbox.initialize()
        app.state.sms_inbox = sms_inbox
        async with asyncio.timeout(settings.call_state_timeout_seconds):
            await unified_store.initialize()
            await unified_store.delete_older_than(settings.unified_sms_retention_days)
        app.state.unified_sms_store = unified_store
        app.state.unified_sms_agent = UnifiedSmsAgent(
            settings, unified_store, model_client=_owner_chat_model(settings)
        )
        await _build_sms_chat(app, settings, unified_store)
    sms_tenants = await app.state.tenants.list_tenants()
    needs_sms_store = settings.owner_sms_enabled or any(
        tenant.owner_sms.enabled
        and (
            tenant.owner_sms.allow_tone_changes
            or tenant.owner_sms.summaries
            or tenant.owner_sms.chat
        )
        for tenant in sms_tenants
    )
    if needs_sms_store:
        if not settings.call_state_database_url:
            raise RuntimeError("Owner SMS requires durable Postgres storage")
        if settings.owner_sms_enabled and not settings.owner_sms_public_key:
            raise RuntimeError("Owner SMS requires its webhook verification public key")
        from app.owner_sms_store import OwnerSmsStore

        async with asyncio.timeout(settings.call_state_timeout_seconds):
            await OwnerSmsStore(settings.call_state_database_url.get_secret_value()).initialize()
    async with contextlib.AsyncExitStack() as resources:
        if settings.call_state_database_url is not None:
            from app.agent.state import close_pools

            resources.push_async_callback(close_pools)
        recovery = getattr(app.state, "call_state_recovery", None)
        if recovery is not None:
            resources.push_async_callback(_stop_task, recovery)
        if settings.recording_enabled:
            from app.reporting import recordings as recording_index
            from app.voice.notice import resolve_recording_notice

            index = recording_index.index_for(settings)
            if index is None:
                index = recording_index.InMemoryRecordingIndex()
            recording_index.set_index(index)
            try:
                async with asyncio.timeout(settings.call_state_timeout_seconds):
                    await index.initialize()
            except Exception as exc:
                logger.warning("Recording index unavailable (%s)", type(exc).__name__)
            if settings.call_state_database_url is None:
                logger.warning(
                    "RECORDING_ENABLED without Postgres: recording links will not "
                    "survive a restart."
                )
            if resolve_recording_notice(settings) is None:
                logger.error(
                    "RECORDING_ENABLED but the notice clip is missing or unreadable; "
                    "add it before taking calls."
                )
            if settings.telnyx_api_key is None:
                logger.error(
                    "RECORDING_ENABLED without TELNYX_API_KEY: recordings cannot be "
                    "found, linked or deleted."
                )
            retention_watch = asyncio.create_task(
                _recording_retention(index, settings)
            )
            resources.push_async_callback(_stop_task, retention_watch)
        if settings.call_state_database_url is not None:
            retention_watch = asyncio.create_task(
                _call_data_retention(
                    settings.call_state_database_url.get_secret_value(), settings
                )
            )
            resources.push_async_callback(_stop_task, retention_watch)
        if settings.unified_sms_enabled and app.state.unified_sms_store is not None:
            retention_watch = asyncio.create_task(
                _unified_sms_retention(
                    app.state.unified_sms_store, settings.unified_sms_retention_days
                )
            )
            resources.push_async_callback(_stop_task, retention_watch)
        if (
            isinstance(app.state.tenants, (ReloadingTenantRegistry, DbTenantRegistry))
            and settings.tenants_reload_interval_seconds > 0
        ):
            tenant_watch = asyncio.create_task(
                app.state.tenants.watch(settings.tenants_reload_interval_seconds)
            )
            resources.push_async_callback(_stop_task, tenant_watch)
        if settings.realtime_voice_api_key is None:
            logger.warning(
                "REALTIME_VOICE_API_KEY is not configured; the reasoning agent is disabled."
            )
            app.state.agent = None
        else:
            app.state.agent = await resources.enter_async_context(create_agent(settings))
            # One agent per shop on the same model, rebuilt when a shop's prompt
            # changes, so a panel edit reaches the backend reasoning with no restart.
            app.state.agents = TenantAgents(settings, app.state.agent)
            model_check = asyncio.create_task(check_reasoning_model(settings))
            resources.push_async_callback(_stop_task, model_check)

        app.state.phone_calls = None
        tenants = await app.state.tenants.list_tenants()
        has_key = any(t.enabled and openai_api_key_for(t, settings) is not None for t in tenants)
        # In file mode a tenant can gain a key on the next TENANTS_FILE reload,
        # so the service must exist whenever the agent does.
        if app.state.agent is not None and (has_key or settings.tenants_file is not None):
            provider = OpenAISipProvider(settings)
            resources.push_async_callback(provider.aclose)
            app.state.phone_calls = PhoneCallService(
                settings=settings,
                tenants=app.state.tenants,
                agent=app.state.agent,
                agents=getattr(app.state, "agents", None),
                provider=provider,
                unified_store=app.state.unified_sms_store,
                claims=_call_claims(settings),
                trial_reservations=_trial_reservations(settings),
            )
            # LIFO cleanup drains calls before closing provider and agent clients.
            resources.push_async_callback(app.state.phone_calls.aclose)
            if not has_key:
                logger.warning(
                    "No enabled tenant has an OpenAI key; phone webhooks will be "
                    "rejected as not_configured until TENANTS_FILE provides one."
                )
            elif not any(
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
        if settings.owner_sms_enabled:
            from app.owner_sms import OwnerSmsWorker

            worker = OwnerSmsWorker(
                settings, app.state.tenants, unified_store=app.state.unified_sms_store
            )
            resources.push_async_callback(_stop_task, asyncio.create_task(worker.run()))
        if (
            settings.emergency_sms_enabled
            and not settings.emergency_sms_dry_run
            and settings.emergency_sms_api_key is not None
            and settings.call_state_database_url is not None
            and sms_sending_allowed(settings)
        ):
            from app.reporting.emergency import EmergencyAlertStore, EmergencyRetrySweep

            alerts = EmergencyAlertStore(
                settings.call_state_database_url.get_secret_value()
            )
            resources.push_async_callback(
                _stop_task, asyncio.create_task(EmergencyRetrySweep(settings, alerts).run())
            )
        if settings.sms_sweep_enabled and getattr(app.state, "sms_chat_agent", None) is not None:
            from app.sms_chat.sweep import UnansweredSweep

            sweep = UnansweredSweep(settings, app.state.tenants, app.state.sms_chat_agent)
            resources.push_async_callback(_stop_task, asyncio.create_task(sweep.run()))
        yield


def _call_claims(settings):
    """The shared call-claim store when Postgres is configured.

    A second replica cannot see another process's in-flight calls, so the dedupe
    and concurrency guards live in Postgres wherever the deployment has it.
    Without a database this returns None and the service keeps its in-process
    guard, which is the single-replica deployment the runbook describes.
    """
    from app.calls.claims import PostgresCallClaims

    if settings.call_state_database_url is None:
        return None
    return PostgresCallClaims(settings.call_state_database_url.get_secret_value())


def _trial_reservations(settings):
    """The shared trial-minute ledger when Postgres is configured.

    A second replica cannot see this process's calls in flight, so the trial's
    total is only enforced across replicas when the reservations are shared.
    Without a database this returns None and the service keeps its in-process
    ledger, which is the single-replica deployment the runbook describes.
    """
    from app.calls.trial_reservations import PostgresTrialReservations

    if settings.call_state_database_url is None:
        return None
    return PostgresTrialReservations(settings.call_state_database_url.get_secret_value())


async def _init_durable_stores(dsn: str) -> None:
    """Run the idempotent schema initializers for the Postgres-backed stores."""
    from app.agent.state import PostgresCallStateStore
    from app.calls.claims import initialize_call_claims
    from app.calls.trial_reservations import initialize_trial_reservations
    from app.owner_sms_store import OwnerSmsStore
    from app.reporting.emergency import EmergencyAlertStore
    from app.reporting.outbox import ReportOutbox

    await PostgresCallStateStore(dsn).initialize()
    await initialize_call_claims(dsn)
    await initialize_trial_reservations(dsn)
    await ReportOutbox(dsn).initialize()
    await OwnerSmsStore(dsn).initialize()
    await EmergencyAlertStore(dsn).initialize()


async def _postgres_recovery(
    app: FastAPI,
    dsn: str,
    *,
    first_delay: float = 5.0,
    max_delay: float = 300.0,
    deadline_seconds: float = 60 * 60,
) -> None:
    """Re-run durable-store setup with backoff until Postgres answers.

    Startup continues without Postgres, so a transient outage would otherwise
    leave the schema uninitialized until the next deploy. Each round first
    runs the staged probe so logs show exactly which stage (dns/tcp/tls/auth)
    fails; the probe logs host and port only, never credentials.
    """
    from app.core.db_probe import format_probe, probe_database

    delay = first_delay
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(delay)
        target, results = await probe_database(dsn)
        logger.warning("%s", format_probe(target, results))
        try:
            await _init_durable_stores(dsn)
        except Exception as exc:
            logger.warning("Postgres call state still unavailable (%s)", type(exc).__name__)
            delay = min(delay * 2, max_delay)
            continue
        app.state.call_state_ready = True
        logger.info("Postgres call state recovered; durable stores initialized")
        return
    logger.error("Postgres call state recovery gave up after %.0f minutes", deadline_seconds / 60)


def _owner_chat_model(settings):
    """Owner-facing chat model, or None to keep the free deterministic path."""
    if not settings.owner_chat_enabled or settings.realtime_voice_api_key is None:
        return None
    from openai import AsyncOpenAI

    from app.unified_sms.owner_chat import OpenAIOwnerModel

    client = AsyncOpenAI(
        api_key=settings.realtime_voice_api_key.get_secret_value(),
        max_retries=0,
        timeout=settings.sms_chat_timeout_seconds,
    )
    return OpenAIOwnerModel(client, settings.owner_chat_model or settings.openai_reasoning_model)


async def _build_sms_chat(app, settings, unified_store) -> None:
    """Admin memory editor plus the conversational agent (offline by default)."""
    from app.sms_chat.agent import SmsChatAgent
    from app.sms_chat.consent import InMemoryConsentStore, PostgresConsentStore
    from app.sms_chat.memory_admin import (
        InMemoryMemoryAdminStore,
        MemoryAdminService,
        PostgresMemoryAdminStore,
    )
    from app.sms_chat.model import OfflineChatModel

    dsn = (
        settings.call_state_database_url.get_secret_value()
        if settings.call_state_database_url is not None
        else None
    )
    durable = isinstance(unified_store, PostgresContactMemoryStore) and dsn is not None
    admin_store = PostgresMemoryAdminStore(dsn) if durable else InMemoryMemoryAdminStore()
    async with asyncio.timeout(settings.call_state_timeout_seconds):
        await admin_store.initialize()
    consent_store = PostgresConsentStore(dsn) if durable else InMemoryConsentStore()
    async with asyncio.timeout(settings.call_state_timeout_seconds):
        await consent_store.initialize()
    service = MemoryAdminService(unified_store, admin_store, consent_store)
    model = OfflineChatModel()
    if settings.sms_chat_enabled and settings.realtime_voice_api_key is not None:
        from openai import AsyncOpenAI

        from app.sms_chat.model import OpenAIChatModel

        client = AsyncOpenAI(
            api_key=settings.realtime_voice_api_key.get_secret_value(),
            max_retries=0,
            timeout=settings.sms_chat_timeout_seconds,
        )
        model = OpenAIChatModel(
            client, settings.sms_chat_model or settings.openai_reasoning_model
        )
    app.state.sms_chat_admin = service
    app.state.sms_chat_consent = consent_store
    app.state.sms_chat_agent = SmsChatAgent(
        settings, unified_store, model=model, memory_admin=service, consent=consent_store
    )


async def _recording_retention_pass(index, settings, *, now=None) -> list[tuple[str, str]]:
    """Delete every recording past the window once; returns (id, status) pairs."""
    api_key = settings.telnyx_api_key
    if api_key is None:
        return []
    from app.telephony.recordings_api import delete_recording

    cutoff = (now or datetime.now(UTC)) - timedelta(days=settings.recording_retention_days)
    try:
        due = await index.due_for_delete(cutoff)
    except Exception as exc:
        logger.warning("Recording retention scan failed (%s)", type(exc).__name__)
        return []
    outcomes: list[tuple[str, str]] = []
    for recording_id in due:
        status = await delete_recording(api_key.get_secret_value(), recording_id)
        if status in {"deleted", "missing"}:
            try:
                await index.mark_deleted(recording_id)
            except Exception as exc:
                logger.warning("Recording retention mark failed (%s)", type(exc).__name__)
        logger.info("Recording retention: %s -> %s", recording_id[:8], status)
        outcomes.append((recording_id, status))
    return outcomes


async def _recording_retention(index, settings) -> None:
    """Daily delete of recordings past the window, logged one by one."""
    if settings.telnyx_api_key is None:
        return
    while True:
        await _recording_retention_pass(index, settings)
        await asyncio.sleep(24 * 60 * 60)


async def _unified_sms_retention(store, days: int) -> None:
    while True:
        await asyncio.sleep(24 * 60 * 60)
        try:
            await store.delete_older_than(days)
        except Exception as exc:
            logger.warning("Unified SMS retention failed (%s)", type(exc).__name__)


async def _call_data_retention(dsn: str, settings) -> None:
    """Daily delete of per-call state and finished reports past their windows."""
    from app.agent.state import PostgresCallStateStore
    from app.reporting.outbox import ReportOutbox

    state_store = PostgresCallStateStore(dsn)
    outbox = ReportOutbox(dsn)
    while True:
        try:
            await state_store.delete_older_than(settings.call_state_retention_days)
            await outbox.delete_older_than(settings.report_retention_days)
            logger.info(
                "Call data retention: kept %d days of call state and %d days of reports",
                settings.call_state_retention_days,
                settings.report_retention_days,
            )
        except Exception as exc:
            logger.warning("Call data retention failed (%s)", type(exc).__name__)
        await asyncio.sleep(24 * 60 * 60)


async def _stop_task(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def create_app() -> FastAPI:
    configure_logging()
    settings = get_settings()
    webhook_only = settings.webhook_only
    app = FastAPI(
        title="voice-ai-agent",
        lifespan=lifespan,
        docs_url=None if webhook_only else "/docs",
        redoc_url=None if webhook_only else "/redoc",
        openapi_url=None if webhook_only else "/openapi.json",
    )
    app.include_router(webhooks_router)
    app.include_router(owner_sms_router)
    app.include_router(unified_sms_router)
    # Token-gated read-only owner dashboard; the route itself 404s until
    # OWNER_DASHBOARD_TOKEN is configured, so it is safe to mount everywhere.
    app.include_router(dashboard_router)
    app.include_router(admin_router)
    app.include_router(admin_context_router)
    app.include_router(admin_shops_router)
    app.include_router(admin_onboarding_router)
    # The owner's recording link. 404s with a plain message while recording is
    # switched off, so it is safe to mount everywhere.
    app.include_router(recording_router)
    app.include_router(admin_clients_router)
    app.include_router(admin_network_router)
    app.include_router(admin_money_router)
    app.include_router(admin_inbox_router)

    @app.middleware("http")
    async def _memory_admin_headers(request: Request, call_next):
        """Security headers on every /admin/context response, errors included.

        The page sets them itself, but a 403, 429 or 404 from the same route is
        still rendered by a browser, so the frame, sniff and referrer rules
        belong on those too.
        """
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/admin"):
            # The owner dashboard renders inline styles only and no scripts, so
            # the same strict policy as the memory admin applies to it too. The
            # referrer rule matters most: a dashboard URL can carry the token.
            for name, value in SECURITY_HEADERS.items():
                response.headers.setdefault(name, value)
        elif path.startswith("/sms-test"):
            for name, value in SMS_TEST_HEADERS.items():
                response.headers.setdefault(name, value)
        return response

    app.include_router(sms_chat_router)
    app.include_router(clients_router)
    # Optional token gate for the browser voice channel; the login routes
    # 404 unless BROWSER_CHANNEL_TOKEN is set.
    app.include_router(voice_gate_router)
    if webhook_only:
        logger.info(
            "WEBHOOK_ONLY: browser voice, health and API docs disabled; "
            "signed webhooks and gated dashboard routes remain mounted."
        )
    else:
        app.include_router(health_router)
        if settings.tenants_file is None:
            app.include_router(voice_router)

            @app.get("/", include_in_schema=False)
            async def index(request: Request) -> Response:
                if voice_gate.expected_token(
                    request
                ) is not None and not voice_gate.is_authenticated(request):
                    return RedirectResponse(url="/voice/login", status_code=303)
                return FileResponse(STATIC_DIR / "index.html")
        else:
            logger.info(
                "TENANTS_FILE is set: the browser channel (GET / and /ws/voice) "
                "is disabled in multi-tenant mode."
            )

    return app


app = create_app()
