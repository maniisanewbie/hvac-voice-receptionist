from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.preflight import check_phone_configuration

router = APIRouter()


class HealthResponse(BaseModel):
    status: str


@router.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """Minimal public configuration check; detailed diagnostics are CLI-only."""
    state = request.app.state
    configured = False
    if getattr(state, "phone_calls", None) is not None:
        report = check_phone_configuration(state.settings, await state.tenants.list_tenants())
        configured = report.configured and not state.phone_calls.closing
    return JSONResponse(
        {
            "status": "configured" if configured else "not_configured",
            "scope": "phone_configuration",
        },
        status_code=200 if configured else 503,
    )

