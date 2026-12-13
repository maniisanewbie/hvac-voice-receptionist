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

from app.api.routes.admin_context import _session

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
