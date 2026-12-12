"""Numbers and verifications: the carrier account as a whole, not one shop.

The account holds numbers that belong to shops and numbers that do not. This
page puts every one of them in a single list with its state, and every
toll-free verification request with the status the carrier gives it. Both are
read live from Telnyx; when Telnyx refuses, the page says what it said and what
to do next rather than showing an empty table.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import RedirectResponse

from app.api.routes.admin_context import _e, _session

logger = logging.getLogger(__name__)
router = APIRouter()

READ_LIMIT = 30


def _when(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return "not given"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).strftime(
            "%d %b, %I:%M %p UTC"
        )
    except ValueError:
        return value


def _number_state(item: dict[str, Any]) -> str:
    status = item.get("status")
    health = (item.get("health") or {}).get("connection") if item.get("health") else None
    parts = [str(status or "unknown")]
    if health:
        parts.append(f"connection {health}")
    if item.get("connection_id"):
        parts.append("attached")
    elif item.get("connection_name"):
        parts.append(str(item["connection_name"]))
    return " · ".join(parts)


def _numbers_table(items: list[dict[str, Any]], owners: dict[str, str]) -> str:
    if not items:
        return (
            '<p class="muted">The account holds no numbers yet. Buy one from a shop page and '
            "it appears here.</p>"
        )
    rows = []
    for item in items:
        number = item.get("phone_number") or ""
        owner = owners.get(number)
        rows.append(
            f"""<tr>
<td data-label="Number"><strong>{_e(number)}</strong>
<br><span class="muted">{_e(item.get("phone_number_type") or "number")}</span></td>
<td data-label="Shop">{_e(owner) if owner else "no shop uses it"}</td>
<td data-label="State">{_e(_number_state(item))}</td>
<td data-label="Bought">{_e(_when(item.get("created_at")))}</td>
</tr>"""
        )
    return (
        "<table><thead><tr><th>Number</th><th>Shop</th><th>State</th><th>Bought</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )


def _verifications_table(items: list[dict[str, Any]]) -> str:
    if not items:
        return (
            '<p class="muted">No verification request has been filed. File one from a shop '
            "page once its number is bought.</p>"
        )
    rows = []
    for item in items:
        rows.append(
            f"""<tr>
<td data-label="Number"><strong>{_e(item.get("phone_number") or "not given")}</strong>
<br><span class="muted">{_e(item.get("business_name") or "business name not given")}</span></td>
<td data-label="Status">{_e(str(item.get("status") or "unknown").replace("_", " "))}</td>
<td data-label="Why">
{_e(item.get("reason") or item.get("rejection_reason") or "no reason given")}</td>
<td data-label="Filed">{_e(_when(item.get("created_at")))}</td>
</tr>"""
        )
    return (
        "<table><thead><tr><th>Number</th><th>Status</th><th>Why</th><th>Filed</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )


async def _owners(request: Request) -> dict[str, str]:
    """Which shop uses which number, from our own tenant records."""
    owners: dict[str, str] = {}
    try:
        for tenant in await request.app.state.tenants.list_tenants():
            numbers = list(tenant.phone_numbers)
            for sms_number in (tenant.owner_sms.number, tenant.owner_sms.text_number):
                if sms_number and sms_number not in numbers:
                    numbers.append(sms_number)
            for number in numbers:
                owners[number] = tenant.id
    except Exception as exc:
        logger.warning("Shop list unavailable for numbers page (%s)", type(exc).__name__)
    return owners


@router.get("/admin/numbers", include_in_schema=False)
async def numbers_page(request: Request) -> Response:
    """Retired: a shop's numbers are on the shop's own page."""
    _session(request)
    return RedirectResponse("/admin/shops", status_code=307)


@router.get("/admin/verifications", include_in_schema=False)
async def verifications_page(request: Request) -> Response:
    """Retired: a shop's verification is on the shop's own page."""
    _session(request)
    return RedirectResponse("/admin/shops", status_code=307)
