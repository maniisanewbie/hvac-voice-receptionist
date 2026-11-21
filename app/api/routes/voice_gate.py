"""Optional token gate for the browser voice channel (`GET /` and `/ws/voice`).

Enabled only when `BROWSER_CHANNEL_TOKEN` is set. Browsers sign in at
`POST /voice/login` (form field `token`, constant-time compare); a match sets
an HttpOnly+Secure+SameSite=Strict `voice_token` cookie and redirects to
`GET /`. `Authorization: Bearer` works for non-browser clients. The token
never appears in URLs or logs. Unset keeps local development open; either
way a keyless deployment stays inert because `/ws/voice` still requires
`REALTIME_VOICE_API_KEY` before any provider call.
"""

import hmac
from collections.abc import Mapping
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.config import Settings, get_settings

router = APIRouter()

COOKIE_NAME = "voice_token"


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


def expected_token(request: Request) -> str | None:
    token = _settings(request).browser_channel_token
    return token.get_secret_value() if token is not None else None


def provided_token(
    cookies: Mapping[str, str], headers: Mapping[str, str]
) -> str | None:
    provided = cookies.get(COOKIE_NAME)
    if provided is None:
        authorization = headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip() or None
    return provided


def tokens_match(provided: str | None, expected: str) -> bool:
    return provided is not None and hmac.compare_digest(provided, expected)


def is_authenticated(request: Request) -> bool:
    expected = expected_token(request)
    return expected is not None and tokens_match(
        provided_token(request.cookies, request.headers), expected
    )


def _login_page() -> str:
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voice demo login</title>
<style>
body { font-family: system-ui, sans-serif; margin: 0 auto; max-width: 24rem;
  padding: 2rem 1rem; line-height: 1.45; }
input, button { font: inherit; padding: 0.5rem; width: 100%; box-sizing: border-box; }
button { margin-top: 0.75rem; }
</style>
</head>
<body>
<h1>Voice demo</h1>
<form method="post" action="/voice/login">
<label>Token <input type="password" name="token" autocomplete="off" required></label>
<button type="submit">Sign in</button>
</form>
</body>
</html>"""


@router.get("/voice/login", include_in_schema=False)
async def voice_login_form(request: Request) -> HTMLResponse:
    if expected_token(request) is None:
        raise HTTPException(status_code=404)
    return HTMLResponse(_login_page())


@router.post("/voice/login", include_in_schema=False)
async def voice_login(request: Request) -> RedirectResponse:
    expected = expected_token(request)
    if expected is None:
        raise HTTPException(status_code=404)
    # Parse the urlencoded body directly: request.form() would pull in the
    # optional python-multipart dependency, which this project does not use.
    body = await request.body()
    provided = dict(parse_qsl(body.decode("utf-8", errors="replace"))).get("token")
    if not tokens_match(provided, expected):
        raise HTTPException(status_code=403)
    response = RedirectResponse(url="/", status_code=303)
    response.set_cookie(
        COOKIE_NAME, provided, httponly=True, secure=True, samesite="strict"
    )
    return response

