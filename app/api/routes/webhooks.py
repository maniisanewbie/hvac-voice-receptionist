"""HTTP endpoints for OpenAI signed webhooks (e.g. `live.transport.incoming`).

Two routes: `POST /webhooks/openai` (resolve the tenant from the call itself)
and `POST /webhooks/openai/{tenant_id}` (pin the tenant in the URL, the
recommended multi-tenant setup with one OpenAI project per tenant).
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse

from app.calls.phone import PhoneCallService

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_WEBHOOK_BYTES = 1_048_576


async def _receive(request: Request, tenant_id: str | None) -> JSONResponse:
    service: PhoneCallService | None = getattr(request.app.state, "phone_calls", None)
    if service is None:
        return JSONResponse({"status": "not_configured"}, status_code=503)

    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_WEBHOOK_BYTES:
                return JSONResponse({"status": "too_large"}, status_code=413)
        except ValueError:
            pass
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WEBHOOK_BYTES:
            return JSONResponse({"status": "too_large"}, status_code=413)
        body.extend(chunk)

    result = await service.receive_webhook(bytes(body), request.headers, tenant_id=tenant_id)
    return JSONResponse({"status": result.status}, status_code=result.http_status)


@router.post("/webhooks/openai")
async def openai_webhook(request: Request) -> JSONResponse:
    return await _receive(request, tenant_id=None)


@router.post("/webhooks/openai/{tenant_id}")
async def openai_tenant_webhook(
    request: Request, tenant_id: Annotated[str, Path()]
) -> JSONResponse:
    return await _receive(request, tenant_id=tenant_id)
