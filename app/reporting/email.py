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
import json
import logging
import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.reporting.emergency import alert_outcome_text, recorded_alert_status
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
    alert = recorded_alert_status(intake)
    if (
        alert not in {"not_requested", "not_recorded"}
        or intake.urgency == "emergency"
        or intake.safety_hazard
    ):
        lines.append(f"Owner alert: {alert_outcome_text(alert)}")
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
            settings = SimpleNamespace(
                smtp_host=self._host,
                smtp_port=self._port,
                smtp_starttls=True,
                smtp_username=self._username,
                smtp_password=self._password,
            )
            with _open_smtp(settings) as smtp:
                smtp.login(self._username, _smtp_password(settings))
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


def deliverable_recipients(to: list[str], settings: Any) -> list[str]:
    """Drop carrier email-to-SMS gateway addresses while texting is switched off.

    An email to 3175550100@txt.att.net lands on a phone as a text, so it has to
    obey the same switch as every other text. Ordinary addresses are untouched.
    """
    from app.core.sms_switch import (
        is_blocked_recipient,
        is_carrier_gateway,
        sms_sending_allowed,
    )

    # A re-registered gateway domain is a stranger's inbox, so it is dropped in
    # both switch states, not only while texting is off.
    allowed = [address for address in to if not is_blocked_recipient(address)]
    if len(allowed) != len(to):
        logger.warning("Dropped %d blocked recipient(s)", len(to) - len(allowed))
    if sms_sending_allowed(settings):
        return allowed
    kept = [address for address in allowed if not is_carrier_gateway(address)]
    if len(kept) != len(to):
        logger.warning(
            "Held %d carrier gateway recipient(s): texting is switched off",
            len(to) - len(kept),
        )
    return kept


def email_reporter_from_settings(settings: Any) -> EmailCallReporter | None:
    """Platform-level email reporter from env settings; None when unconfigured.

    Dry-run is on unless REPORT_EMAIL_DRY_RUN=false; requesting live delivery
    without a full SMTP username + password raises (preflight flags it), the
    same fail-closed rule as the webhook reporter.
    """
    if settings.report_email_to is None:
        return None
    to = deliverable_recipients(split_recipients(settings.report_email_to), settings)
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

# -- owner alerts by email ------------------------------------------------
# The alert channel beside the text message: same facts, one shop address,
# dry run by default, and the attempt logged so the admin sees the result.

ACCEPTED = "accepted"
DRY_RUN = "dry_run"
DISABLED = "disabled"
FAILED = "failed"
PARTIAL = "partial"


def alert_email(report: CallReport, link: str | None) -> tuple[str, str]:
    """Subject and plain-text body: the same facts the alert text carries."""
    intake = report.intake
    flag = {"emergency": "EMERGENCY", "urgent": "URGENT"}.get(intake.urgency or "", "")
    if not flag and report.caller_is_new:
        flag = "New caller"
    subject_bits = [part for part in (flag, report.business_name) if part]
    subject = " - ".join(subject_bits) + ": " + (intake.issue_summary or "a call")
    lines = [
        f"{flag + ': ' if flag else ''}{report.business_name} needs a person.",
        "",
        f"Customer: {intake.caller_name or 'name not given'}",
        f"Callback: {intake.callback_phone or report.caller_number or 'not given'}",
        f"Address: {intake.service_address or 'not given'}",
        f"Issue: {intake.issue_summary or 'not given'}",
    ]
    if intake.urgency:
        lines.append(f"Urgency: {intake.urgency}")
    if intake.safety_hazard:
        lines.append(f"Safety: {intake.safety_hazard}")
    if intake.message_for_staff:
        lines.append(f"Message for the shop: {intake.message_for_staff}")
    if report.summary:
        lines += ["", report.summary]
    if link:
        lines += ["", f"Recording of the call: {link}", "This link works for one day."]
    lines += ["", f"Call ended {report.ended_at.strftime('%a %d %b, %I:%M %p UTC')}."]
    return subject, "\n".join(lines)


def _sink_write(path: str, row: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


async def send_owner_email(
    settings, tenant, key: str, subject: str, body: str
) -> str:
    """One attempt per recipient, no retries. Returns a status the admin can read.

    Each recipient is tried on its own, so one dead mailbox cannot hide the
    other. The sink row carries a result for every address, which is how a
    bounce becomes visible in the admin instead of disappearing.
    """
    route = getattr(tenant, "owner_email", None)
    if route is None or not route.enabled or not route.alerts:
        return DISABLED
    recipients = route.recipients() if hasattr(route, "recipients") else [route.address]
    recipients = deliverable_recipients(list(recipients), settings)
    if not recipients:
        return DISABLED
    if not getattr(settings, "owner_email_enabled", False):
        return DISABLED
    row = {
        "at": datetime.now(UTC).isoformat(),
        "tenant": tenant.id,
        "key": key,
        "subject": subject,
        "body": body,
    }
    sink = getattr(settings, "owner_email_sink_path", None)
    dry_run = getattr(settings, "owner_email_dry_run", True) or not getattr(
        settings, "smtp_host", None
    )
    results: list[dict[str, str]] = []
    for address in recipients:
        if dry_run:
            results.append({"to": address, "status": DRY_RUN})
            continue
        message = EmailMessage()
        message["From"] = settings.smtp_from or address
        message["To"] = address
        message["Subject"] = subject
        message.set_content(body)
        try:
            await asyncio.to_thread(_deliver, settings, message)
        except Exception as exc:
            logger.warning("Owner email to one address failed (%s)", type(exc).__name__)
            results.append({"to": address, "status": FAILED, "error": str(exc)[:200]})
            continue
        results.append({"to": address, "status": ACCEPTED})
    overall = _overall([item["status"] for item in results])
    if sink:
        await asyncio.to_thread(
            _sink_write, str(sink), {**row, "status": overall, "results": results}
        )
    return overall


class OwnerEmailReporter:
    """Emails the shop's owner alert for each finished call.

    Deliberately independent of the owner-text route: a shop whose texting is
    still waiting on carrier approval has to hear about a call some other way,
    and tying the email to the text route meant neither one worked until the
    approval landed.
    """

    def __init__(self, tenant, settings) -> None:
        self.tenant, self.settings = tenant, settings

    async def report(self, report) -> str:
        if report.tenant_id != self.tenant.id:
            return "held_tenant"
        route = getattr(self.tenant, "owner_email", None)
        if route is None or not route.enabled or not route.alerts:
            return "disabled"
        subject, body = alert_email(report, None)
        status = await send_owner_email(
            self.settings, self.tenant, "summary:" + report.call_id, subject, body
        )
        report.delivery_status["email"] = status
        return status


def _smtp_password(settings) -> str:
    """The SMTP password as a plain string, which is what smtplib takes.

    `smtp_password` is a SecretStr so it cannot be printed or logged by accident;
    the unwrap belongs here, at the one point of use, not in the callers.
    """
    secret = getattr(settings, "smtp_password", None)
    if secret is None:
        return ""
    return secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret)


def _open_smtp(settings):
    """One transport rule for every email path: 465 is TLS, everything else is
    a plain connection upgraded with STARTTLS when it is switched on."""
    host, port = settings.smtp_host, settings.smtp_port
    if port == 465:
        return smtplib.SMTP_SSL(
            host, port, timeout=20, context=ssl.create_default_context()
        )
    smtp = smtplib.SMTP(host, port, timeout=20)
    if getattr(settings, "smtp_starttls", True):
        smtp.starttls(context=ssl.create_default_context())
    return smtp


def _deliver(settings, message: EmailMessage) -> None:
    with _open_smtp(settings) as smtp:
        if getattr(settings, "smtp_username", None):
            smtp.login(settings.smtp_username, _smtp_password(settings))
        smtp.send_message(message)


def _overall(statuses: list[str]) -> str:
    """One word for the call record: did the alert reach anyone?"""
    accepted = statuses.count(ACCEPTED)
    if accepted == len(statuses):
        return ACCEPTED
    if DRY_RUN in statuses:
        return DRY_RUN
    if accepted:
        return PARTIAL
    return FAILED
