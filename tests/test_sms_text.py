"""No network calls, just stored-fact SMS formatting."""

import pytest

from app.agent.intake import AppointmentRequest, CallIntake
from app.reporting.sms_text import booking_status, summary_sms
from tests.test_dashboard import _call_report


def test_summary_contains_facts_and_never_drops_booking_qualification_or_opt_out():
    report = _call_report(
        "shop-a",
        intake=CallIntake(
            caller_name="Jamie Test",
            callback_phone="+15555550123",
            service_address="123 Synthetic Lane",
            issue_summary="No heating",
            urgency="urgent",
            appointment=AppointmentRequest(
                preferred_window="Tuesday morning", status="pending_confirmation"
            ),
        ),
    )
    body = summary_sms(report)
    assert len(body) <= 306 and body.isascii()
    for text in (
        "Jamie Test",
        "+15555550123",
        "unverified",
        "123 Synthetic Lane",
        "No heating",
        "URGENT",
        "pending staff confirmation",
        "STOP to opt out",
    ):
        assert text in body
    assert "Booking confirmed" not in body


@pytest.mark.parametrize(
    "status,ref,report_ref,expected",
    [
        ("not_submitted", None, None, "No booking submitted"),
        ("pending_confirmation", "ref", "ref", "pending staff confirmation"),
        ("unknown", "ref", "ref", "uncertain"),
        ("submission_failed", None, None, "failed"),
        ("confirmed", None, None, "uncertain"),
        ("confirmed", "ref", "wrong", "uncertain"),
        ("confirmed", "ref", "ref", "confirmed in stored record"),
    ],
)
def test_booking_wording_follows_stored_state_not_optimism(status, ref, report_ref, expected):
    intake = CallIntake(
        appointment=AppointmentRequest(
            preferred_window="Requested time", status=status, calendar_ref=ref
        )
    )
    report = _call_report("shop-a", intake=intake).model_copy(
        update={"appointment_calendar_ref": report_ref}
    )
    assert expected in booking_status(report)


def test_extreme_unicode_and_long_fields_stay_two_segments_with_honest_qualification():
    report = _call_report(
        "shop-a",
        intake=CallIntake(
            caller_name="漢字[]{}^" * 200,
            callback_phone="+15555550123" * 200,
            service_address="Very long synthetic address " * 200,
            issue_summary="A very long synthetic problem []{}^漢字" * 200,
            urgency="emergency",
            appointment=AppointmentRequest(
                preferred_window="A long preferred window " * 100, status="unknown"
            ),
        ),
    ).model_copy(update={"business_name": "Long synthetic brand " * 200})
    text = summary_sms(report)
    assert len(text) <= 306 and text.isascii()
    assert all(char not in text for char in "[]{}^\\|~")
    assert "see full report" in text
    assert "uncertain" in text and "STOP to opt out" in text
    assert "unverified" in text


def test_unknown_is_not_invented_and_free_text_is_not_used_as_a_generated_summary():
    report = _call_report("shop-a", intake=CallIntake()).model_copy(
        update={"summary": "Invented promise: technician booked at 9"}
    )
    text = summary_sms(report)
    assert "not given" in text and "UNCLASSIFIED" in text
    assert "No booking submitted" in text
    assert "technician booked" not in text
