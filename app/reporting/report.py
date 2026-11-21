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

from pydantic import BaseModel

from app.agent.intake import CallIntake, IntakeField
from app.core.jsonl import append_jsonl
from app.telephony.call import CallChannel
from app.tenants.models import ReportingConfig, Tenant

if TYPE_CHECKING:
    from app.agent.dependencies import AgentDependencies
    from app.core.config import Settings

logger = logging.getLogger(__name__)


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


class CallReporter(Protocol):
    """Destination for finished call reports (JSONL today; webhook/CRM later)."""

    async def report(self, report: CallReport) -> None:
        """Deliver one call report."""
        ...


class NoCallReporter:
    """Reporting disabled: no destination is configured."""

    async def report(self, report: CallReport) -> None:
        return None


class JsonlCallReporter:
    """Appends each call report as one JSON line to a local file.

    The file contains caller PII; keep it out of version control and restrict
    access like any other customer-data store.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    async def report(self, report: CallReport) -> None:
        await asyncio.to_thread(append_jsonl, self._path, report.model_dump_json())


class CompositeCallReporter:
    """Fans each report out to several sinks; one sink's failure doesn't stop the rest."""

    def __init__(self, reporters: list[CallReporter]) -> None:
        self._reporters = reporters

    async def report(self, report: CallReport) -> None:
        for reporter in self._reporters:
            try:
                await reporter.report(report)
            except Exception as exc:
                logger.warning("Call report sink failed (%s)", type(exc).__name__)


def reporter_for(tenant: Tenant | None, settings: Settings) -> CallReporter:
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
        from app.reporting.email import EmailCallReporter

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
            to=list(config.to),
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
    """Dispatch the finished call's report; sink failures are logged, never raised."""
    call = deps.call
    appointment = deps.intake.appointment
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
        intake=deps.intake,
        missing_for_booking=deps.intake.missing_for_booking(),
        appointment_calendar_ref=appointment.calendar_ref if appointment else None,
    )
    # The call log is the dashboard's always-on history; it is independent of
    # the opt-in report sinks and survives restarts like they do.
    if deps.settings.call_log_path is not None:
        try:
            await asyncio.to_thread(
                append_jsonl, deps.settings.call_log_path, report.model_dump_json()
            )
        except Exception as exc:
            logger.warning("Call log append failed (%s)", type(exc).__name__)
    try:
        await deps.reporter.report(report)
    except Exception as exc:
        logger.warning("Call report delivery failed (%s)", type(exc).__name__)

