"""Deterministic two-segment SMS handoffs from the stored call report.

Formatting only. This module has no network client, credentials or send action.
"""

import hashlib
import re
import unicodedata

from app.reporting.report import CallReport

SUMMARY_SMS_LIMIT = 306  # Two concatenated GSM-7 segments, 153 characters each.
ALERT_LIMIT = 160  # One GSM-7 segment: the owner alert that carries a link.

# Words that make a call worth hearing rather than reading. Kept short and
# literal so the rule is predictable; the urgency and first-time signals in
# `wants_recording_link` do the rest.
COMPLAINT_WORDS = (
    "complain",
    "angry",
    "furious",
    "refund",
    "damage",
    "broke",
    "rude",
    "no show",
    "never showed",
    "overcharg",
    "lawsuit",
    "attorney",
    "unhappy",
    "terrible",
    "worst",
    "still waiting",
)


# Letters NFKD leaves alone. Without this they vanish from an owner text.
_LETTER_FOLD = str.maketrans(
    {
        "ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE",
        "ß": "ss", "đ": "d", "Đ": "D", "ł": "l", "Ł": "L", "þ": "th",
        "Þ": "Th", "ð": "d", "Ð": "D", "ħ": "h", "Ħ": "H",
    }
)


def sms_text(value: str | None, limit: int, *, missing: str = "not given") -> str:
    if limit < 4:
        raise ValueError("SMS field limit must be at least four characters")
    value = (value or missing).replace("\u2019", "'")
    # Fold accents to their letters rather than dropping them: a shop called
    # "Müller & Søn" must not arrive as "Muller Sn". NFKD plus dropping the
    # combining marks keeps ø and æ, which have no decomposition, so the table
    # below covers the letters NFKD cannot reach.
    decomposed = unicodedata.normalize("NFKD", value)
    without_marks = "".join(c for c in decomposed if not unicodedata.combining(c))
    normalized = without_marks.translate(_LETTER_FOLD)
    normalized = normalized.replace("&", " and ")
    normalized = " ".join(re.sub(r"[^a-zA-Z0-9 .,:+()/?!'-]", " ", normalized).split())
    if not normalized:
        normalized = "see full report"
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3].rstrip() + "..."


def call_reference(call_id: str) -> str:
    return hashlib.sha256(call_id.encode()).hexdigest()[:8]


def report_reference(report: CallReport) -> str:
    return call_reference(report.call_id)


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
        f"{sms_text(intake.caller_name, 24, missing='no name given')}. "
        f"Callback {sms_text(callback, 22)} (unverified). "
    )
    tail = f" {booking_status(report)} Ref {report_reference(report)}. STOP to opt out."
    address = f"Address: {sms_text(intake.service_address, 50)}."
    issue = f"Issue: {sms_text(intake.issue_summary or intake.urgency_reason, 145)}."
    details = f"{issue} {address}" if intake.urgency == "emergency" else f"{address} {issue}"
    if intake.appointment:
        details += f" Requested: {sms_text(intake.appointment.preferred_window, 35)}."
    available = SUMMARY_SMS_LIMIT - len(head) - len(tail)
    assert available >= 30
    return head + sms_text(details, available) + tail


def wants_recording_link(report: CallReport) -> bool:
    """Whether this call is worth a recording link in the owner's text.

    Urgent and emergency calls, complaints, and a first-time caller get the
    link. A routine job does not: the text already carries what the shop
    needs, and one segment is the budget.
    """
    intake = report.intake
    if (intake.urgency or "") in {"urgent", "emergency"}:
        return True
    if report.caller_is_new:
        return True
    text = " ".join(
        filter(None, (intake.issue_summary, intake.message_for_staff, report.summary))
    ).lower()
    return any(word in text for word in COMPLAINT_WORDS)


def alert_sms(report: CallReport, link: str) -> str:
    """One segment: what matters first, the recording link last."""
    intake = report.intake
    flag = {"emergency": "EMERGENCY", "urgent": "URGENT"}.get(intake.urgency or "", "")
    if not flag and report.caller_is_new:
        flag = "NEW CALLER"
    head = " ".join(
        part
        for part in (
            flag,
            sms_text(report.business_name, 18),
            sms_text(intake.caller_name, 16, missing="no name given"),
        )
        if part
    )
    room = ALERT_LIMIT - len(link) - 1
    if intake.urgency == "emergency":
        # Reserve the link and use the rest for the issue, not the address.
        head = f"{flag} {sms_text(report.business_name, 18)}"
        issue_room = room - len(head) - 2
        if issue_room >= 4:
            issue = sms_text(intake.issue_summary or intake.urgency_reason, issue_room)
            return f"{head}. {issue} {link}"
    candidates = [
        f"{head}. {sms_text(intake.service_address, 30)}: "
        f"{sms_text(intake.issue_summary, 60)}.",
        f"{head}. {sms_text(intake.issue_summary, 60)}.",
        f"{head}. {sms_text(intake.issue_summary, 24)}.",
        f"{sms_text(head, max(8, room - 1))}.",
    ]
    for body in candidates:
        if len(body) <= room:
            return f"{body} {link}"
    return link
