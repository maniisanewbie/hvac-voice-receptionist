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


def _hostnames(value: str) -> set[str]:
    names = set()
    for part in value.split(","):
        name = part.strip().split(":")[0].strip().lower()
        if name:
            names.add(name)
    return names


def request_hosts(request: Request) -> set[str]:
    """Every hostname this request could legitimately have arrived for.

    Proxies differ: some keep the public name in `Host` and set
    `X-Forwarded-Host` to the internal address, others do the opposite. Both
    are candidates, and an attacker cannot make their own origin match either.
    """
    names = _hostnames(request.headers.get("host", ""))
    names |= _hostnames(request.headers.get("x-forwarded-host", ""))
    return names


def same_origin(request: Request) -> bool:
    """True when the Origin header names the host this request arrived for."""
    origin = request.headers.get("origin")
    if not origin:
        return True
    allowed = request_hosts(request)
    if not allowed:
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    return bool(parts.hostname) and parts.hostname.lower() in allowed
