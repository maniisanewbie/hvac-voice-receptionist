"""Deterministic two-segment SMS handoffs from the stored call report.

Formatting only. This module has no network client, credentials or send action.
"""

import hashlib
import re
import unicodedata

from app.reporting.report import CallReport

SUMMARY_SMS_LIMIT = 306  # Two concatenated GSM-7 segments, 153 characters each.


def sms_text(value: str | None, limit: int, *, missing: str = "not given") -> str:
    if limit < 4:
        raise ValueError("SMS field limit must be at least four characters")
    value = value or missing
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    normalized = " ".join(re.sub(r"[^a-zA-Z0-9 .,:+()/?!-]", " ", normalized).split())
    if not normalized:
        normalized = "see full report"
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3].rstrip() + "..."


def report_reference(report: CallReport) -> str:
    return hashlib.sha256(report.call_id.encode()).hexdigest()[:8]


def booking_status(report: CallReport) -> str:
    appointment = report.intake.appointment
    if appointment is None or appointment.status == "not_submitted":
        return "No booking submitted."
    if (
        appointment.status == "confirmed"
        and appointment.calendar_ref
        and appointment.calendar_ref == report.appointment_calendar_ref
    ):
        return "Booking confirmed in stored record."
    if appointment.status == "unknown" or appointment.status == "confirmed":
        return "Booking uncertain: staff must check."
    if appointment.status == "submission_failed":
        return "Booking request failed: staff follow-up."
    return "Request pending staff confirmation."


def summary_sms(report: CallReport) -> str:
    intake = report.intake
    callback = intake.callback_phone or report.caller_number
    head = (
        f"{sms_text(report.business_name, 22)}: "
        f"{sms_text(intake.urgency, 12, missing='unclassified').upper()}. "
        f"{sms_text(intake.caller_name, 24)}. "
        f"Callback {sms_text(callback, 22)} (unverified). "
    )
    tail = f" {booking_status(report)} Ref {report_reference(report)}. STOP to opt out."
    details = (
        f"Address: {sms_text(intake.service_address, 50)}. "
        f"Issue: {sms_text(intake.issue_summary, 90)}."
    )
    if intake.appointment:
        details += f" Requested: {sms_text(intake.appointment.preferred_window, 35)}."
    available = SUMMARY_SMS_LIMIT - len(head) - len(tail)
    assert available >= 30
    return head + sms_text(details, available) + tail
