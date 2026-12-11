"""The client list, retired as its own page.

Every number a shop has talked to now sits on that shop's page
(/admin/shops/<id>), because a client list is a property of one shop. This
module keeps the old URL answering: it refuses a caller with no session, then
sends them to the shop.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from fastapi.responses import RedirectResponse

from app.api.routes.admin_context import _session

router = APIRouter()


@router.get("/admin/clients", include_in_schema=False)
async def clients_page(request: Request, tenant_id: str = "") -> Response:
    """Retired: a client list is part of one shop's record, not its own page."""
    _session(request)
    if tenant_id:
        return RedirectResponse(f"/admin/shops/{tenant_id}", status_code=307)
    return RedirectResponse("/admin/shops", status_code=307)
