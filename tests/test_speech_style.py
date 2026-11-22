import pytest

from app.agent.speech_style import clean_spoken_reply


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Okay. What is the service address?", "What is the service address?"),
        ("Okay, got it. What is it doing?", "What is it doing?"),
        ("Certainly! What is the callback number?", "What is the callback number?"),
        ("Absolutely, we can take a request.", "we can take a request."),
        ("Thanks for sharing. When did it start?", "When did it start?"),
        (
            "Sure. Leave the building now and call 911 from outside.",
            "Leave the building now and call 911 from outside.",
        ),
        (
            "Okay, your callback is 5 5 5 1 2 3 4. Is that right?",
            "your callback is 5 5 5 1 2 3 4. Is that right?",
        ),
        (
            "Got it. Is the address 42 Pine Street, apartment 3?",
            "Is the address 42 Pine Street, apartment 3?",
        ),
        (
            "Okay. This is a pending request, not a confirmed appointment.",
            "This is a pending request, not a confirmed appointment.",
        ),
        ("Yes, the request was recorded.", "Yes, the request was recorded."),
        ("No, a technician is not booked yet.", "No, a technician is not booked yet."),
        (
            "I understand this is stressful. Please leave the building now.",
            "I understand this is stressful. Please leave the building now.",
        ),
        (
            "Sorry about that. What is the corrected number?",
            "Sorry about that. What is the corrected number?",
        ),
        ("Okay.", "Okay."),
        ("  Got it.  ", "Got it."),
        ("Is Okay Heating the company you meant?", "Is Okay Heating the company you meant?"),
        ("Okay to enter is not confirmed.", "Okay to enter is not confirmed."),
        ("", ""),
    ],
)
def test_stock_lead_ins_only(text: str, expected: str) -> None:
    assert clean_spoken_reply(text) == expected
