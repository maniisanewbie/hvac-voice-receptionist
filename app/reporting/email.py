"""Email delivery of finished call reports (SMTP, no vendor SDK).

The free delivery channel for pilots: any SMTP mailbox works (a Gmail with an
app password is the expected setup). Each ended call becomes one plain-text
email to the shop; the recipient can also be a carrier email-to-SMS gateway
address (e.g. 3175550100@txt.att.net) so the owner gets a text.

Dry-run is ON by default: with a recipient set but dry-run on, the app logs
the would-be email and sends nothing. Live sends require an SMTP password —
configuring a recipient alone never sends traffic.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

from app.reporting.report import CallReport

logger = logging.getLogger(__name__)

DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 465
SMTP_TIMEOUT_SECONDS = 15.0


def _field(value: str | None) -> str:
    return value if value else "not given"


def build_message(
    report: CallReport,
    *,
    to: list[str],
    sender: str,
) -> EmailMessage:
    """One plain-text email per ended call, intake fields included."""
    intake = report.intake
    caller = intake.caller_name or report.caller_number or "Caller"
    issue = intake.issue_summary or "service request"
    urgent = intake.urgency in ("emergency", "urgent")
    subject_prefix = "URGENT service request" if urgent else "New service request"

    lines = [
        f"Business: {report.business_name}",
        f"Ended: {report.ended_at.isoformat()}",
        f"Duration: {report.billed_seconds:.0f}s" if report.billed_seconds else "Duration: n/a",
        f"End reason: {_field(report.end_reason)}",
        "",
        f"Caller: {_field(intake.caller_name)}",
        f"Callback: {_field(intake.callback_phone)}",
        f"Service address: {_field(intake.service_address)}",
        f"System: {_field(intake.system_type)}",
        f"Issue: {_field(intake.issue_summary)}",
        f"Urgency: {_field(intake.urgency)}"
        + (f" — {intake.urgency_reason}" if intake.urgency_reason else ""),
    ]
    if intake.appointment is not None:
        lines.append(f"Preferred window: {intake.appointment.preferred_window}")
        if report.appointment_calendar_ref:
            lines.append(f"Calendar reference: {report.appointment_calendar_ref}")
    if report.summary:
        lines += ["", "Summary:", report.summary]
    if intake.message_for_staff:
        lines.append(f"Message for staff: {intake.message_for_staff}")
    if report.missing_for_booking:
        lines.append("")
        lines.append("Still missing for booking: " + ", ".join(report.missing_for_booking))
    lines += ["", f"Call ID: {report.call_id}"]

    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(to)
    message["Subject"] = f"{subject_prefix}: {caller} — {issue}"[:160]
    message.set_content("\n".join(lines))
    return message


class EmailCallReporter:
    """Sends each call report as one email via SMTP; dry-run logs instead."""

    def __init__(
        self,
        *,
        to: list[str],
        username: str,
        password: str | None,
        sender: str | None = None,
        host: str = DEFAULT_SMTP_HOST,
        port: int = DEFAULT_SMTP_PORT,
        dry_run: bool = True,
    ) -> None:
        if not dry_run and not password:
            raise ValueError("Live email delivery requires an SMTP password")
        self._to = to
        self._username = username
        self._password = password
        self._sender = sender or username
        self._host = host
        self._port = port
        self._dry_run = dry_run

    async def report(self, report: CallReport) -> str:
        message = build_message(report, to=self._to, sender=self._sender)
        if self._dry_run:
            logger.info(
                "[dry-run] Would email call report %s to %s (%s)",
                report.call_id,
                ", ".join(self._to),
                message["Subject"],
            )
            return "dry_run"

        def _send() -> None:
            with smtplib.SMTP_SSL(
                self._host,
                self._port,
                timeout=SMTP_TIMEOUT_SECONDS,
                context=ssl.create_default_context(),
            ) as smtp:
                smtp.login(self._username, self._password or "")
                refused = smtp.send_message(message)
                if refused:
                    # Some recipients may already have accepted it. The outbox
                    # records unknown and must not blindly resend everyone.
                    raise smtplib.SMTPRecipientsRefused(refused)

        await asyncio.to_thread(_send)
        logger.info("SMTP accepted call report %s", report.call_id)
        return "accepted"


def split_recipients(raw: str) -> list[str]:
    """Comma-separated env recipient list, blanks dropped."""
    return [part.strip() for part in raw.split(",") if part.strip()]


def email_reporter_from_settings(settings: Any) -> EmailCallReporter | None:
    """Platform-level email reporter from env settings; None when unconfigured.

    Dry-run is on unless REPORT_EMAIL_DRY_RUN=false; requesting live delivery
    without a full SMTP username + password raises (preflight flags it), the
    same fail-closed rule as the webhook reporter.
    """
    if settings.report_email_to is None:
        return None
    to = split_recipients(settings.report_email_to)
    if not to:
        return None
    username = settings.smtp_username or ""
    password = (
        settings.smtp_password.get_secret_value() if settings.smtp_password is not None else None
    )
    dry_run = settings.report_email_dry_run
    if not dry_run and not (username and password):
        raise ValueError(
            "Live email delivery (REPORT_EMAIL_DRY_RUN=false) requires "
            "SMTP_USERNAME and SMTP_PASSWORD"
        )
    return EmailCallReporter(
        to=to,
        username=username,
        password=password,
        sender=settings.report_email_from,
        host=settings.smtp_host or DEFAULT_SMTP_HOST,
        port=settings.smtp_port,
        dry_run=dry_run,
    )
