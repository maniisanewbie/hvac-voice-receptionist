"""Admin provisioning: search, buy, wire, verify, and the provider's own errors."""

from __future__ import annotations

import json

import httpx

from app.telephony.provisioning import (
    attach_voice_connection,
    buy_number,
    file_toll_free_verification,
    list_verifications,
    number_choices,
    search_numbers,
    set_messaging_profile,
    set_profile_webhook,
    verification_status,
)

KEY = "telnyx-key"


def transport(handler):
    return httpx.MockTransport(handler)


async def test_search_numbers_returns_the_quoted_price_for_each_number():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "data": {
                    "phone_numbers": [
                        {
                            "phone_number": "+13175550142",
                            "cost_information": {
                                "upfront_cost": "1.00",
                                "monthly_cost": "1.00",
                                "currency": "USD",
                            },
                            "region_information": {"region_name": "Indiana"},
                        },
                        {"phone_number": "+13175550143"},
                    ]
                }
            },
        )

    async with httpx.AsyncClient(transport=transport(handler)) as client:
        result = await search_numbers(KEY, area_code="317", client=client)

    assert result.ok
    assert "filter%5Bnational_destination_code%5D=317" in seen["url"]
    choices = number_choices(result)
    assert choices[0] == {
        "number": "+13175550142",
        "upfront": "1.00 USD",
        "monthly": "1.00 USD",
        "place": "Indiana",
    }
    assert choices[1]["upfront"] == "not quoted"


async def test_buying_orders_exactly_one_number():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = request.read().decode()
        return httpx.Response(200, json={"data": {"id": "order-1", "status": "pending"}})

    async with httpx.AsyncClient(transport=transport(handler)) as client:
        result = await buy_number(KEY, "+13175550142", client=client)

    assert result.ok and result.data["id"] == "order-1"
    assert seen["method"] == "POST" and seen["path"].endswith("/number_orders")
    assert json.loads(seen["body"]) == {"phone_numbers": [{"phone_number": "+13175550142"}]}


async def test_a_refused_purchase_shows_telnyx_own_words():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "errors": [
                    {
                        "code": "10009",
                        "title": "Invalid",
                        "detail": "Number is no longer available",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=transport(handler)) as client:
        result = await buy_number(KEY, "+13175550142", client=client)

    assert result.ok is False
    assert result.status_code == 422
    assert result.error == "Number is no longer available (10009)"


async def test_attaching_the_connection_and_the_profile_use_the_number_id():
    seen: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.read().decode()))
        return httpx.Response(200, json={"data": {"id": "num-1"}})

    async with httpx.AsyncClient(transport=transport(handler)) as client:
        voice = await attach_voice_connection(KEY, "num-1", "conn-9", client=client)
        messaging = await set_messaging_profile(KEY, "num-1", "profile-9", client=client)

    assert voice.ok and messaging.ok
    assert seen[0][:2] == ("PATCH", "/v2/phone_numbers/num-1/voice")
    assert json.loads(seen[0][2]) == {"connection_id": "conn-9"}
    assert seen[1][:2] == ("PATCH", "/v2/phone_numbers/num-1/messaging")
    assert json.loads(seen[1][2]) == {"messaging_profile_id": "profile-9"}


async def test_the_webhook_goes_on_the_messaging_profile():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = request.read().decode()
        return httpx.Response(200, json={"data": {"id": "profile-9"}})

    async with httpx.AsyncClient(transport=transport(handler)) as client:
        result = await set_profile_webhook(
            KEY, "profile-9", "https://shop.example/webhooks/unified-sms", client=client
        )

    assert result.ok
    assert seen["path"] == "/v2/messaging_profiles/profile-9"
    assert "webhooks/unified-sms" in seen["body"]


async def test_filing_and_reading_a_verification_keeps_the_payload_and_status():
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(
                200, json={"data": {"id": "ver-1", "status": "pending"}}
            )
        return httpx.Response(
            200, json={"data": {"id": "ver-1", "status": "approved"}}
        )

    payload = {"phone_number": "+18885550142", "use_case": "customer_care"}
    async with httpx.AsyncClient(transport=transport(handler)) as client:
        filed = await file_toll_free_verification(KEY, payload, client=client)
        status = await verification_status(KEY, "ver-1", client=client)
        listed = await list_verifications(KEY, client=client)

    assert filed.ok and filed.data["status"] == "pending"
    assert status.ok and status.data["status"] == "approved"
    assert listed.ok
    assert seen == [
        ("POST", "/v2/verification_requests"),
        ("GET", "/v2/verification_requests/ver-1"),
        ("GET", "/v2/verification_requests"),
    ]


async def test_a_network_failure_is_reported_not_raised():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    async with httpx.AsyncClient(transport=transport(handler)) as client:
        result = await buy_number(KEY, "+13175550142", client=client)

    assert result.ok is False and "Telnyx" in result.error


async def test_a_plain_text_error_body_is_passed_through():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden: missing numbers scope")

    async with httpx.AsyncClient(transport=transport(handler)) as client:
        result = await buy_number(KEY, "+13175550142", client=client)

    assert result.error == "Forbidden: missing numbers scope"


async def test_exact_number_quote_sends_full_prefix_and_disables_best_effort():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["filter[phone_number][starts_with]"] == "+13175550142"
        assert request.url.params["filter[best_effort]"] == "false"
        return httpx.Response(200, json={"data": {"phone_numbers": []}})

    async with httpx.AsyncClient(transport=transport(handler)) as client:
        assert (await search_numbers(KEY, number="+13175550142", client=client)).ok
