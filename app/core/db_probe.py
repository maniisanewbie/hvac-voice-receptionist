"""Staged Postgres reachability probe: DNS, TCP, TLS, auth.

Used by startup recovery to say exactly which stage fails and how long each
stage takes. Logs host and port only. Never logs connection strings,
credentials, or query payloads (same PII rule as app.agent.state).
"""
from __future__ import annotations

import asyncio
import socket
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import psycopg
from psycopg.conninfo import conninfo_to_dict


@dataclass
class StageResult:
    stage: str
    ok: bool
    elapsed_ms: int
    error: str | None = None


def probe_target(dsn: str) -> str:
    """Return 'host:port' for logs, with credentials stripped."""
    parts = conninfo_to_dict(dsn)
    return f"{parts.get('host', '?')}:{parts.get('port', '5432')}"


async def _timed(stage: str, run: Callable[[], Awaitable[None]], timeout: float) -> StageResult:
    start = time.monotonic()
    try:
        await asyncio.wait_for(run(), timeout=timeout)
    except Exception as exc:
        return StageResult(stage, False, int((time.monotonic() - start) * 1000), type(exc).__name__)
    return StageResult(stage, True, int((time.monotonic() - start) * 1000))


async def probe_database(dsn: str, *, stage_timeout: float = 4.0) -> tuple[str, list[StageResult]]:
    """Probe dns -> tcp -> tls -> auth, stopping at the first failure.

    The tls stage only proves a TLS handshake completes; certificate identity
    is checked by the auth stage under the DSN's own sslmode.
    """
    parts = conninfo_to_dict(dsn)
    host = parts.get("host", "?")
    port = int(parts.get("port", "5432"))

    async def dns() -> None:
        await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)

    async def tcp() -> None:
        _, writer = await asyncio.open_connection(host, port)
        writer.close()
        await writer.wait_closed()

    async def tls() -> None:
        context = ssl._create_unverified_context()  # handshake reachability only
        _, writer = await asyncio.open_connection(host, port, ssl=context, server_hostname=host)
        writer.close()
        await writer.wait_closed()

    async def auth() -> None:
        conn = await psycopg.AsyncConnection.connect(
            dsn, connect_timeout=max(1, int(stage_timeout))
        )
        try:
            await conn.execute("SELECT 1")
        finally:
            await conn.close()

    results: list[StageResult] = []
    for stage, run in (("dns", dns), ("tcp", tcp), ("tls", tls), ("auth", auth)):
        result = await _timed(stage, run, stage_timeout)
        results.append(result)
        if not result.ok:
            break  # later stages cannot pass once an earlier one fails
    return f"{host}:{port}", results


def format_probe(target: str, results: list[StageResult]) -> str:
    parts = []
    for result in results:
        if result.ok:
            parts.append(f"{result.stage}=OK({result.elapsed_ms}ms)")
        else:
            parts.append(f"{result.stage}=FAIL({result.error},{result.elapsed_ms}ms)")
    return f"Postgres probe {target} " + " ".join(parts)
