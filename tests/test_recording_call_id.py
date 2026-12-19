"""The SIP Call-ID is what makes a recording lookup exact.

The carrier records the Call-ID it was sent, and OpenAI forwards the same
header in `n.incoming`, so when the app has it the lookup is by that value
instead of by two numbers and a time window.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx

from app.telephony.recordings_api import find_recording
from app.telephony.sip import SipHeader, sip_call_id

KEY = "synthetic-key"
WINDOW = dict(
    started_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
    ended_at=datetime(2026, 12, 10, 9, 5, tzinfo=UTC),
)


def headers(*pairs: tuple[str, str]) -> list[SipHeader]:
    return [SipHeader(name=name, value=value) for name, value in pairs]


def test_the_call_id_is_read_from_the_inbound_headers():
    parsed = headers(("From", "<sip:+15555550123@telnyx.example>"), ("Call-ID", "abc123@1.2.3.4"))
    assert sip_call_id(parsed) == "abc123@1.2.3.4"


def test_a_header_parameter_is_not_part_of_the_call_id():
    parsed = headers(("Call-ID", "abc123@1.2.3.4 ;tag=xyz"))
    assert sip_call_id(parsed) == "abc123@1.2.3.4"


def test_no_call_id_header_is_none():
    assert sip_call_id(headers(("From", "<sip:+15555550123@telnyx.example>"))) is None


async def test_the_lookup_filters_by_call_id_and_attaches_one_match():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "the-call",
                        "sip_call_id": "abc123@1.2.3.4",
                        "recording_started_at": "2026-12-10T09:00:04.000Z",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await find_recording(
            KEY,
            from_number="+15555550123",
            to_number="+13175587752",
            sip_call_id="abc123@1.2.3.4",
            client=client,
            **WINDOW,
        )

    assert found == "the-call"
    assert "filter%5Bsip_call_id%5D=abc123%401.2.3.4" in seen["url"]


async def test_a_call_id_that_returns_two_recordings_attaches_nothing():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "first",
                        "sip_call_id": "abc123@1.2.3.4",
                        "recording_started_at": "2026-12-10T09:00:04.000Z",
                    },
                    {
                        "id": "second",
                        "sip_call_id": "abc123@1.2.3.4",
                        "recording_started_at": "2026-12-10T09:01:04.000Z",
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await find_recording(
            KEY,
            from_number="+15555550123",
            to_number="+13175587752",
            sip_call_id="abc123@1.2.3.4",
            client=client,
            **WINDOW,
        )

    assert found is None


async def test_without_a_call_id_the_numbers_and_window_still_decide():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "the-call",
                        "recording_started_at": "2026-12-10T09:00:04.000Z",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await find_recording(
            KEY,
            from_number="+15555550123",
            to_number="+13175587752",
            client=client,
            **WINDOW,
        )

    assert found == "the-call"
