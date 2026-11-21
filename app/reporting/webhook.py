"""Webhook call-report sink: POST each finished `CallReport` to a URL.

Deliberately simple and defensive: one POST plus one retry on transport
errors and 5xx, an HMAC-SHA256 body signature (`X-Report-Signature:
sha256=<hex>`), and an SSRF guard that only allows public https targets by
default. The guard resolves the host (A and AAAA) and refuses if ANY
resolved address is non-global — loopback, RFC1918 private, link-local
(including 169.254.0.0/16 cloud-metadata space), multicast, reserved, or
otherwise not globally routable — so DNS names that resolve inward are
blocked, not just literal-IP URLs. The connection is then pinned to a
validated address: the request URL is rewritten to the literal IP while
the Host header and TLS SNI keep the original hostname, so DNS rebinding
between validation and connect cannot redirect the send. URLs with
credentials are refused outright, redirects are never followed (a
redirect response is a delivery failure), and at most a small bounded
prefix of the response body is read since only the status matters.

Dry-run (the default) logs the would-be delivery instead of touching the
network, so setting a URL alone never sends. Every failure is logged and
swallowed — reporting must never break the call flow. The secret,
signature, URL userinfo, and query string are never logged; only
scheme://host/path appears in logs.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable, Sequence
from urllib.parse import urlsplit

import httpx

from app.reporting.report import CallReport

logger = logging.getLogger(__name__)

# httpx logs every request line (full URL incl. query string) at INFO, and
# httpcore can surface URLs in its own records. Report URLs may carry secret
# query tokens, so keep both at WARNING.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

SIGNATURE_HEADER = "X-Report-Signature"
_MAX_ATTEMPTS = 2  # one attempt plus one retry
_RETRY_BACKOFF_SECONDS = 0.25
_MAX_RESPONSE_PREFIX_BYTES = 4096  # status is all we need; body is ignored
_BLOCKED_HOSTNAMES = {"localhost"}
_BLOCKED_HOSTNAME_SUFFIXES = (".localhost", ".local", ".internal")

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
AddressResolver = Callable[[str], Awaitable[Sequence[IpAddress]]]


def _signature_hex(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


async def _resolve_host_addresses(host: str) -> list[IpAddress]:
    """Resolve a hostname to all A/AAAA addresses via the system resolver."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [ipaddress.ip_address(info[4][0]) for info in infos]


def _is_blocked_hostname(host: str) -> bool:
    return host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_HOSTNAME_SUFFIXES)


class WebhookCallReporter:
    """`CallReporter` that POSTs each report to an operator-owned endpoint."""

    def __init__(
        self,
        url: str,
        *,
        secret: str | None = None,
        dry_run: bool = True,
        timeout_seconds: float = 5.0,
        allow_insecure_targets: bool = False,
        client: httpx.AsyncClient | None = None,
        resolver: AddressResolver | None = None,
    ) -> None:
        self._url = url
        self._secret = secret
        self._dry_run = dry_run
        self._timeout = timeout_seconds
        self._allow_insecure = allow_insecure_targets
        self._client = client
        self._resolver = resolver or _resolve_host_addresses

    def _safe_target(self) -> tuple[str, str] | None:
        """Validate the configured URL's shape; return (log label, host).

        The label is scheme://host/path only — never the query string or
        userinfo, which could carry a secret. DNS resolution happens later,
        only when a live send is actually attempted.
        """
        try:
            parts = urlsplit(self._url)
        except ValueError:
            logger.warning("Report webhook refused: target URL is unparseable")
            return None
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        if not scheme or not host:
            logger.warning("Report webhook refused: target needs scheme and host")
            return None
        # Credentials in the URL are refused outright — userinfo leaks into
        # logs and auth headers and is never a legitimate report target.
        if parts.username is not None or parts.password is not None:
            logger.warning("Report webhook refused: target URL has credentials")
            return None
        if not self._allow_insecure:
            if scheme != "https":
                logger.warning(
                    "Report webhook refused: scheme %r is not https", scheme
                )
                return None
            if _is_blocked_hostname(host):
                logger.warning(
                    "Report webhook refused: target host is internal (%s)", host
                )
                return None
        # netloc is safe here: userinfo was rejected above.
        return f"{scheme}://{parts.netloc}{parts.path or '/'}", host

    async def _pin_target(
        self, host: str
    ) -> tuple[str, dict[str, str], dict[str, str]] | None:
        """Resolve once, validate, and pin the connection to a checked IP.

        Returns (connect_url, extra_headers, request_extensions). The
        connect URL targets a literal validated IP so the TCP connection
        can never be re-resolved to a different (e.g. rebinding) address;
        the Host header and TLS SNI keep the original hostname so the
        endpoint and certificate verification see the real name. The
        resolver is called at most once — the returned address is the only
        one ever dialed.
        """
        parts = urlsplit(self._url)
        try:
            literal_ip = ipaddress.ip_address(host)
        except ValueError:
            literal_ip = None
        if literal_ip is not None:
            # Literal-IP URL: connect directly; no SNI extension, so
            # certificate verification applies to the IP itself.
            if literal_ip.is_global:
                return self._url, {}, {}
            logger.warning(
                "Report webhook refused: literal target IP is not global"
            )
            return None
        try:
            addresses = await self._resolver(host)
        except Exception as exc:
            logger.warning(
                "Report webhook refused: DNS resolution failed (%s)",
                type(exc).__name__,
            )
            return None
        if not addresses:
            logger.warning("Report webhook refused: host resolved to no addresses")
            return None
        if not all(addr.is_global for addr in addresses):
            logger.warning(
                "Report webhook refused: host resolves to a non-global address "
                "(%d of %d addresses)",
                sum(1 for addr in addresses if not addr.is_global),
                len(addresses),
            )
            return None
        pinned = addresses[0]
        ip_literal = f"[{pinned}]" if pinned.version == 6 else str(pinned)
        try:
            port = parts.port
        except ValueError:
            port = None
        default_port = 443 if parts.scheme == "https" else 80
        connect_netloc = (
            ip_literal if port in (None, default_port) else f"{ip_literal}:{port}"
        )
        connect_url = f"{parts.scheme}://{connect_netloc}{parts.path or '/'}"
        if parts.query:
            connect_url += f"?{parts.query}"
        host_header = host if port in (None, default_port) else f"{host}:{port}"
        return (
            connect_url,
            {"Host": host_header},
            {"sni_hostname": host},
        )

    async def report(self, report: CallReport) -> None:
        checked = self._safe_target()
        if checked is None:
            return
        target, host = checked
        body = report.model_dump_json().encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._secret:
            headers[SIGNATURE_HEADER] = f"sha256={_signature_hex(self._secret, body)}"
        if self._dry_run:
            logger.info(
                "Report webhook dry-run: would POST %s (%d bytes, signature %s)",
                target,
                len(body),
                "present" if self._secret else "absent",
            )
            return
        if not self._secret:
            logger.warning(
                "Report webhook refused: REPORT_WEBHOOK_SECRET is unset and "
                "dry-run is off; failing closed"
            )
            return
        send_url = self._url
        extensions: dict[str, str] = {}
        if not self._allow_insecure:
            pinned = await self._pin_target(host)
            if pinned is None:
                return
            send_url, pin_headers, extensions = pinned
            headers.update(pin_headers)
        await self._deliver(target, send_url, body, headers, extensions)

    async def _deliver(
        self,
        target: str,
        send_url: str,
        body: bytes,
        headers: dict[str, str],
        extensions: dict[str, str],
    ) -> None:
        timeout = httpx.Timeout(self._timeout, connect=self._timeout)
        client = self._client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(follow_redirects=False)
        try:
            for attempt in range(1, _MAX_ATTEMPTS + 1):
                try:
                    # Streamed so only a bounded prefix of the body is ever
                    # read — the status is all we need, and a huge or
                    # malicious body must not be buffered.
                    async with client.stream(
                        "POST",
                        send_url,
                        content=body,
                        headers=headers,
                        timeout=timeout,
                        follow_redirects=False,
                        extensions=extensions,
                    ) as response:
                        read = 0
                        async for chunk in response.aiter_bytes(
                            _MAX_RESPONSE_PREFIX_BYTES
                        ):
                            read += len(chunk)
                            if read >= _MAX_RESPONSE_PREFIX_BYTES:
                                break
                except httpx.HTTPError as exc:
                    detail = type(exc).__name__
                else:
                    if response.is_success:
                        logger.info("Report webhook POST %s succeeded", target)
                        return
                    if response.is_redirect:
                        logger.warning(
                            "Report webhook POST %s got HTTP %d redirect; "
                            "redirects are never followed, giving up",
                            target,
                            response.status_code,
                        )
                        return
                    if not response.is_server_error:
                        logger.warning(
                            "Report webhook POST %s got HTTP %d; giving up",
                            target,
                            response.status_code,
                        )
                        return
                    detail = f"HTTP {response.status_code}"
                if attempt < _MAX_ATTEMPTS:
                    logger.warning(
                        "Report webhook POST %s failed (%s); retrying once",
                        target,
                        detail,
                    )
                    await asyncio.sleep(_RETRY_BACKOFF_SECONDS)
                else:
                    logger.warning(
                        "Report webhook POST %s failed (%s); report dropped",
                        target,
                        detail,
                    )
        finally:
            if owns_client:
                await client.aclose()

