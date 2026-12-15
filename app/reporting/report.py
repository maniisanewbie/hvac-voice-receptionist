"""Call-end reporting: hand each finished call's record to configured sinks.

Unlike `app.calls.summary.log_call_summary` (PII-free logs), a `CallReport` is
the business-facing record of the call and intentionally contains caller
details. Reporting is opt-in: without a tenant `reporting` block or a
platform `CALL_REPORT_PATH`, `reporter_for` returns the no-op reporter and no
report leaves the process — nothing fires for test calls until configured.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field

from app.agent.intake import CallIntake, IntakeField
from app.core.jsonl import append_jsonl
from app.telephony.call import CallChannel
from app.tenants.models import ReportingConfig, Tenant

if TYPE_CHECKING:
    from app.agent.dependencies import AgentDependencies
    from app.core.config import Settings

logger = logging.getLogger(__name__)
_REPORT_LOCKS: WeakValueDictionary[tuple[int, str, str], asyncio.Lock] = WeakValueDictionary()


class CallReport(BaseModel):
    """Business-facing record of one ended call; carries caller PII by design."""

    call_id: str
    channel: CallChannel
    tenant_id: str | None
    business_name: str
    caller_number: str | None
    called_number: str | None
    end_reason: str | None
    billed_seconds: float | None
    ended_at: datetime
    intake: CallIntake
    # Required-for-booking fields still empty at call end; [] means complete.
    missing_for_booking: list[IntakeField]
    # Work-calendar reference of the submitted appointment request, if any.
    appointment_calendar_ref: str | None
    summary: str | None = None
    summary_status: str = "not_generated"
    # Set by contact memory at call end: None means it could not be known.
    caller_is_new: bool | None = None
    state_source: str = "ephemeral"
    timing_samples: list[dict[str, str | float]] = Field(default_factory=list)
    delivery_status: dict[str, str] = Field(default_factory=dict)


class CallReporter(Protocol):
    """Destination for finished call reports (JSONL today; webhook/CRM later)."""

    async def report(self, report: CallReport) -> str:
        """Deliver one call report."""
        ...


class NoCallReporter:
    """Reporting disabled: no destination is configured."""

    async def report(self, report: CallReport) -> str:
        return "disabled"


class JsonlCallReporter:
    """Appends each call report as one JSON line to a local file.

    The file contains caller PII; keep it out of version control and restrict
    access like any other customer-data store.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    async def report(self, report: CallReport) -> str:
        await asyncio.to_thread(append_jsonl, self._path, report.model_dump_json())
        return "saved"


class CompositeCallReporter:
    """Fans each report out to several sinks; one sink's failure doesn't stop the rest."""

    def __init__(self, reporters: list[CallReporter]) -> None:
        self._reporters = reporters

    async def report(self, report: CallReport) -> str:
        statuses = []
        for reporter in self._reporters:
            try:
                statuses.append(await reporter.report(report))
            except Exception as exc:
                logger.warning("Call report sink failed (%s)", type(exc).__name__)
                statuses.append("unknown")
        return "accepted" if all(s in ("accepted", "saved") for s in statuses) else "unknown"


def reporter_for(tenant: Tenant | None, settings: Settings) -> CallReporter:
    """Every alert channel this shop has turned on, plus the platform sinks.

    The owner-text route and the owner-email route are resolved separately: a
    shop still waiting on carrier approval for texting still gets its alerts by
    email, and a shop that wants neither still gets the plain call report.
    """
    base = _base_reporter_for(tenant, settings)
    owner_reports: list[CallReporter] = []
    if tenant is not None and tenant.owner_sms.enabled and tenant.owner_sms.summaries:
        from app.reporting.sms import SmsCallReporter

        owner_reports.append(SmsCallReporter(tenant, settings))
    if (
        tenant is not None
        and getattr(tenant, "owner_email", None) is not None
        and tenant.owner_email.enabled
        and tenant.owner_email.alerts
    ):
        from app.reporting.email import OwnerEmailReporter

        owner_reports.append(OwnerEmailReporter(tenant, settings))
    if not owner_reports:
        return base
    if isinstance(base, NoCallReporter):
        return owner_reports[0] if len(owner_reports) == 1 else CompositeCallReporter(owner_reports)
    return CompositeCallReporter([base, *owner_reports])


def _base_reporter_for(tenant: Tenant | None, settings: Settings) -> CallReporter:
    """Resolve the tenant's reporter, falling back to the platform settings.

    A tenant `reporting` block wins outright. Otherwise every configured
    platform sink is active: `REPORT_WEBHOOK_URL` adds webhook delivery and
    `CALL_REPORT_PATH` adds the JSONL file — both fire when both are set.
    """
    config = tenant.reporting if tenant is not None else None
    if config is not None:
        return _reporter_from_config(config, settings)
    reporters: list[CallReporter] = []
    if settings.report_email_to is not None:
        from app.reporting.email import email_reporter_from_settings

        email_reporter = email_reporter_from_settings(settings)
        if email_reporter is not None:
            reporters.append(email_reporter)
    if settings.report_webhook_url is not None:
        from app.reporting.webhook import WebhookCallReporter

        secret = settings.report_webhook_secret
        reporters.append(
            WebhookCallReporter(
                settings.report_webhook_url,
                secret=secret.get_secret_value() if secret is not None else None,
                dry_run=settings.report_webhook_dry_run,
                timeout_seconds=settings.report_webhook_timeout_seconds,
                allow_insecure_targets=settings.report_webhook_allow_insecure_targets,
            )
        )
    if settings.call_report_path is not None:
        reporters.append(JsonlCallReporter(settings.call_report_path))
    if not reporters:
        return NoCallReporter()
    if len(reporters) == 1:
        return reporters[0]
    return CompositeCallReporter(reporters)


def _reporter_from_config(config: ReportingConfig, settings: Settings) -> CallReporter:
    if config.type == "jsonl":
        return JsonlCallReporter(config.path)
    if config.type == "email":
        from app.reporting.email import EmailCallReporter, deliverable_recipients

        to = deliverable_recipients(list(config.to), settings)
        if not to:
            return NoCallReporter()

        password = (
            settings.smtp_password.get_secret_value()
            if settings.smtp_password is not None
            else None
        )
        dry_run = settings.report_email_dry_run
        if not dry_run and not (settings.smtp_username and password):
            raise ValueError(
                "Tenant email reporting with REPORT_EMAIL_DRY_RUN=false requires "
                "SMTP_USERNAME and SMTP_PASSWORD"
            )
        return EmailCallReporter(
            to=to,
            username=settings.smtp_username or "",
            password=password,
            sender=settings.report_email_from,
            host=settings.smtp_host or "smtp.gmail.com",
            port=settings.smtp_port,
            dry_run=dry_run,
        )
    raise ValueError(f"Unsupported reporting type: {config.type}")


async def report_call(
    deps: AgentDependencies,
    *,
    end_reason: str | None = None,
    billed_seconds: float | None = None,
) -> None:
    """Serialize duplicate teardown in the supported one-worker deployment."""
    key = (id(asyncio.get_running_loop()), deps.call.tenant_id or "", deps.call.call_id)
    lock = _REPORT_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        await _report_call_locked(deps, end_reason=end_reason, billed_seconds=billed_seconds)


async def _report_call_locked(
    deps: AgentDependencies,
    *,
    end_reason: str | None = None,
    billed_seconds: float | None = None,
) -> None:
    """Dispatch the finished call's report; sink failures are logged, never raised."""
    # Before anything reads the intake: a call that ended without a handoff still
    # gets the details the caller actually said. Bounded, and it cannot fail the
    # report.
    from app.agent.intake_writer import fill_from_conversation

    # The fill can make one model call, and that call's own client waits
    # `call_summary_timeout_seconds` (8 s by default). Bounding the fill by the
    # shorter call-state deadline (2.5 s) cut the request off after it had
    # already spent tokens, so the report stayed unfilled and the money was
    # gone. The deadline now covers the work the fill actually does.
    fill_deadline = deps.settings.call_state_timeout_seconds
    if getattr(deps.settings, "intake_model_extraction_enabled", True):
        fill_deadline = max(
            fill_deadline, deps.settings.call_summary_timeout_seconds + 1.0
        )
    try:
        async with asyncio.timeout(fill_deadline):
            await fill_from_conversation(deps)
    except Exception as exc:
        logger.warning("Intake fill at call end failed (%s)", type(exc).__name__)
    from app.agent.state import PostgresCallStateStore, state_key
    from app.reporting.emergency import with_recorded_alert
    from app.reporting.outbox import ReportOutbox, sink_id, sinks
    from app.reporting.summary import generate_summary, render_facts, stored_facts

    call = deps.call
    intake = deps.intake.model_copy(deep=True)
    state_source = "ephemeral"
    dsn = deps.settings.call_state_database_url
    outbox = ReportOutbox(dsn.get_secret_value()) if dsn else None
    if dsn:
        try:
            async with asyncio.timeout(deps.settings.call_state_timeout_seconds):
                store = PostgresCallStateStore(dsn.get_secret_value())
                # Persist final current facts, then summarize exactly that stored snapshot.
                await store.save(call.tenant_id, state_key(call), intake)
                intake = await store.load(call.tenant_id, state_key(call))
                if intake is None:
                    raise ValueError("Stored final call state missing")
            state_source = "postgres"
        except Exception as exc:
            logger.warning("Final call persistence failed (%s)", type(exc).__name__)
            intake = deps.intake.model_copy(deep=True)
            state_source = "persistence_failed"
    # The call has ended on a build that records this field, so the one outcome
    # it can state is that no alert was ever asked for. Historical rows and
    # hazard calls keep None and read as not recorded.
    intake = with_recorded_alert(intake)
    summary = render_facts(stored_facts(intake))
    summary_status = "deterministic"
    if state_source == "postgres" and deps.settings.call_summary_enabled:
        try:
            # Claim before inference, committed separately. Timeout, crash or restart
            # consumes the attempt too: never spend twice on an uncertain request.
            async with asyncio.timeout(deps.settings.call_state_timeout_seconds):
                claimed = await outbox.claim_summary(call.tenant_id, call.call_id)
            if claimed:
                async with asyncio.timeout(deps.settings.call_summary_timeout_seconds):
                    summary, summary_status = await generate_summary(intake, deps.settings)
            else:
                summary_status = "already_attempted"
        except Exception as exc:
            logger.warning("Summary generation failed (%s)", type(exc).__name__)
            summary_status = "fallback"
    appointment = intake.appointment
    report = CallReport(
        call_id=call.call_id,
        channel=call.channel,
        tenant_id=call.tenant_id,
        business_name=deps.business.name,
        caller_number=call.caller_number,
        called_number=call.called_number,
        end_reason=end_reason,
        billed_seconds=billed_seconds,
        ended_at=datetime.now(UTC),
        intake=intake,
        summary=summary,
        summary_status=summary_status,
        state_source=state_source,
        timing_samples=list(deps.conversation.timings.samples),
        missing_for_booking=intake.missing_for_booking(),
        appointment_calendar_ref=appointment.calendar_ref if appointment else None,
    )
    if deps.unified_store is not None:
        try:
            from app.unified_sms.agent import UnifiedSmsAgent

            async with asyncio.timeout(deps.settings.call_state_timeout_seconds):
                await UnifiedSmsAgent(deps.settings, deps.unified_store).record_call(
                    call.tenant_id or "", report, tenant=getattr(deps, "tenant", None)
                )
        except Exception as exc:
            logger.warning("Unified contact memory update failed (%s)", type(exc).__name__)
    reporters = sinks(deps.reporter)
    # Save the immutable finished report before any external delivery.
    if outbox is not None:
        try:
            async with asyncio.timeout(deps.settings.call_state_timeout_seconds):
                await outbox.enqueue(report, reporters)
                stored = await outbox.read(call.tenant_id, call.call_id)
                if stored is None:
                    raise ValueError("Enqueued report missing")
                report = CallReport.model_validate(stored[0])
                reporters = [sink for sink in reporters if sink_id(sink) in stored[1]]
        except Exception as exc:
            logger.error(
                "Report outbox unavailable (%s); external delivery held", type(exc).__name__
            )
            reporters = []
    for reporter in reporters:
        identity = sink_id(reporter)
        if outbox is not None:
            try:
                if not await outbox.claim(call.tenant_id, call.call_id, identity):
                    continue
            except Exception as exc:
                logger.warning("Report claim failed (%s)", type(exc).__name__)
                continue
        try:
            async with asyncio.timeout(20):
                status = await reporter.report(report)
            status = status if isinstance(status, str) else "unknown"
        except Exception as exc:
            logger.warning("Call report delivery failed (%s)", type(exc).__name__)
            status = "unknown"
        report.delivery_status[identity] = status
        if outbox is not None:
            try:
                await outbox.finish(call.tenant_id, call.call_id, identity, status)
            except Exception as exc:
                logger.warning("Report outcome save failed (%s)", type(exc).__name__)
    if deps.settings.call_log_path is not None:
        try:
            await asyncio.to_thread(
                append_jsonl, deps.settings.call_log_path, report.model_dump_json()
            )
        except Exception as exc:
            logger.warning("Call log append failed (%s)", type(exc).__name__)


async def replay_report(deps: AgentDependencies, call_id: str) -> dict[str, str]:
    """Explicit retry of pending/failed sinks, never uncertain or accepted sends.

    Destination fingerprints must match current configuration; changed recipients
    do not receive old reports. This does not run automatically at startup.
    """
    from app.reporting.outbox import ReportOutbox, sink_id, sinks

    dsn = deps.settings.call_state_database_url
    if not dsn:
        return {}
    outbox = ReportOutbox(dsn.get_secret_value())
    record = await outbox.read(deps.call.tenant_id, call_id)
    if not record:
        return {}
    report = CallReport.model_validate(record[0])
    outcomes = record[1]
    for reporter in sinks(deps.reporter):
        identity = sink_id(reporter)
        if identity not in outcomes or not await outbox.claim(
            deps.call.tenant_id, call_id, identity
        ):
            continue
        try:
            async with asyncio.timeout(20):
                status = await reporter.report(report)
            status = status if isinstance(status, str) else "unknown"
        except Exception:
            status = "unknown"
        await outbox.finish(deps.call.tenant_id, call_id, identity, status)
        outcomes[identity] = status
    return outcomes
