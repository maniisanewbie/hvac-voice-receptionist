from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.preflight import check_phone_configuration

router = APIRouter()


class HealthResponse(BaseModel):
    status: str
    # The commit this image was built from, so a live container can say what it
    # is running without anyone opening the cloud console. None when the build
    # did not bake one in.
    build: str | None = None


@router.get("/health")
async def health(request: Request) -> HealthResponse:
    settings = getattr(request.app.state, "settings", None)
    build = getattr(settings, "build_commit", "") or None
    return HealthResponse(status="ok", build=build)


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

