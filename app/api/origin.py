"""One same-origin check for every browser form post.

Behind the Container Apps ingress the request's `Host` header is the internal
address while `X-Forwarded-Host` carries the public one, so comparing the
Origin header against `Host` alone refuses the admin's own form posts. The
comparison here is hostname against the forwarded host, which is what the
browser actually sent.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import Request


def request_host(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    host = forwarded.split(",")[0].strip()
    return host.split(":")[0].strip().lower()


def same_origin(request: Request) -> bool:
    """True when the Origin header names the host this request arrived for."""
    origin = request.headers.get("origin")
    if not origin:
        return True
    host = request_host(request)
    if not host:
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    return bool(parts.hostname) and parts.hostname.lower() == host
