"""Telnyx provisioning from the admin page: search, buy, wire, verify.

Every function here is a thin, honest wrapper: it returns the provider's own
status and error text instead of a generic message, it never raises, and none of
them decide to spend money. The caller shows the amount and takes the owner's
confirmation first; buying is a separate call for exactly that reason.

Field names follow developers.telnyx.com as read on 2026-12-10. The toll-free
verification payload is passed through from the caller because its business
fields change with the use case; the response and error text are returned as-is.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

API = "https://api.telnyx.com/v2"
_TIMEOUT = httpx.Timeout(10.0)


@dataclass(frozen=True)
class Result:
    """One provider call: what came back, and what it said if it failed."""

    ok: bool
    status_code: int | None = None
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @property
    def message(self) -> str:
        return self.error or ""


def _error_text(response: httpx.Response) -> str:
    """The provider's own words, never a generic substitute."""
    try:
        body = response.json()
    except Exception:
        text = response.text.strip()
        return text[:300] or f"HTTP {response.status_code}"
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            detail = first.get("detail") or first.get("title")
            code = first.get("code")
            if isinstance(detail, str) and detail:
                return f"{detail} ({code})" if code else detail
        if isinstance(first, str) and first:
            return first
    return f"HTTP {response.status_code}"


async def _call(
    method: str,
    path: str,
    api_key: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> Result:
    owns = client is None
    http = client or httpx.AsyncClient(timeout=_TIMEOUT)
    try:
        response = await http.request(
            method,
            f"{API}{path}",
            params=params,
            json=json,
            headers={"Authorization": f"Bearer {api_key}"},
        )
    except Exception as exc:
        logger.warning("Telnyx %s %s failed: %s", method, path, type(exc).__name__)
        return Result(ok=False, error=f"{type(exc).__name__}: could not reach Telnyx")
    finally:
        if owns:
            await http.aclose()
    if not response.is_success:
        logger.info("Telnyx %s %s -> %s", method, path, response.status_code)
        return Result(
            ok=False, status_code=response.status_code, error=_error_text(response)
        )
    try:
        body = response.json()
    except Exception:
        body = {}
    data = body.get("data") if isinstance(body, dict) else None
    return Result(
        ok=True,
        status_code=response.status_code,
        data=data if isinstance(data, dict) else {},
    )


def _money(amount: Any, currency: Any) -> str | None:
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        return None
    if type(amount) not in (str, int, float):
        return None
    text = str(amount)
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", text):
        return None
    return f"{text} {currency}"


async def search_numbers(
    api_key: str,
    *,
    country_code: str = "US",
    area_code: str | None = None,
    number: str | None = None,
    locality: str | None = None,
    limit: int = 10,
    client: httpx.AsyncClient | None = None,
) -> Result:
    """Find available numbers, with the price Telnyx quotes for each."""
    params: dict[str, Any] = {
        "filter[country_code]": country_code,
        "filter[limit]": limit,
    }
    if number:
        params["filter[phone_number][starts_with]"] = number
        params["filter[best_effort]"] = "false"
    if area_code:
        params["filter[national_destination_code]"] = area_code
    if locality:
        params["filter[locality]"] = locality
    return await _call("GET", "/available_phone_numbers", api_key, params=params, client=client)


def number_choices(result: Result) -> list[dict[str, str]]:
    """Flatten a search into what the page shows: number, price, place."""
    choices = []
    payload = result.data if isinstance(result.data, dict) else {}
    numbers = payload.get("phone_numbers")
    for item in numbers if isinstance(numbers, list) else []:
        if not isinstance(item, dict):
            continue
        number = item.get("phone_number")
        if not isinstance(number, str) or not number:
            continue
        costs = item.get("cost_information")
        costs = costs if isinstance(costs, dict) else {}
        currency = costs.get("currency")
        monthly = _money(costs.get("monthly_cost"), currency)
        upfront = _money(costs.get("upfront_cost"), currency)
        region = item.get("region_information")
        region = region if isinstance(region, dict) else {}
        place = region.get("region_name") or region.get("city") or ""
        choices.append(
            {
                "number": number,
                "upfront": upfront or "not quoted",
                "monthly": monthly or "not quoted",
                "place": str(place),
            }
        )
    return choices


async def buy_number(
    api_key: str,
    number: str,
    *,
    reference: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> Result:
    """Order one number. The optional Telnyx reference lets staff reconcile the order."""
    payload: dict[str, Any] = {"phone_numbers": [{"phone_number": number}]}
    if reference:
        payload["customer_reference"] = reference
    return await _call("POST", "/number_orders", api_key, json=payload, client=client)


async def attach_voice_connection(
    api_key: str,
    phone_number_id: str,
    connection_id: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> Result:
    """Point the number's voice at the openai-sip connection so calls reach us."""
    return await _call(
        "PATCH",
        f"/phone_numbers/{phone_number_id}/voice",
        api_key,
        json={"connection_id": connection_id},
        client=client,
    )


async def set_messaging_profile(
    api_key: str,
    phone_number_id: str,
    messaging_profile_id: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> Result:
    """Put the number on a messaging profile so texting works from it."""
    return await _call(
        "PATCH",
        f"/phone_numbers/{phone_number_id}/messaging",
        api_key,
        json={"messaging_profile_id": messaging_profile_id},
        client=client,
    )


async def set_profile_webhook(
    api_key: str,
    messaging_profile_id: str,
    webhook_url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> Result:
    """Wire the profile's inbound webhook, so an owner START reaches the app."""
    return await _call(
        "PATCH",
        f"/messaging_profiles/{messaging_profile_id}",
        api_key,
        json={"webhook_url": webhook_url},
        client=client,
    )


async def file_toll_free_verification(
    api_key: str,
    payload: dict[str, Any],
    *,
    client: httpx.AsyncClient | None = None,
) -> Result:
    """Submit a toll-free verification. Approval is the carrier's, not ours."""
    return await _call("POST", "/verification_requests", api_key, json=payload, client=client)


async def verification_status(
    api_key: str, request_id: str, *, client: httpx.AsyncClient | None = None
) -> Result:
    """Current status of one verification request, in Telnyx's own words."""
    return await _call("GET", f"/verification_requests/{request_id}", api_key, client=client)


async def list_verifications(
    api_key: str, *, client: httpx.AsyncClient | None = None
) -> Result:
    """Every verification request on the account, newest first."""
    return await _call("GET", "/verification_requests", api_key, client=client)


async def list_owned_numbers(
    api_key: str, *, number: str | None = None, client: httpx.AsyncClient | None = None
) -> Result:
    """The account's own numbers, so a shop's number can be given its record id."""
    params: dict[str, Any] = {"page[size]": 50}
    if number:
        params["filter[phone_number]"] = number
    return await _call("GET", "/phone_numbers", api_key, params=params, client=client)
