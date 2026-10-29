"""Webhook call-report sink: signing, dry-run, fail-closed, SSRF guard, retry."""

import asyncio
import hashlib
import hmac
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.agent.intake import CallIntake
from app.core.config import Settings
from app.reporting.report import (
    CallReport,
    CompositeCallReporter,
    JsonlCallReporter,
    reporter_for,
)
from app.reporting.webhook import SIGNATURE_HEADER, WebhookCallReporter

SECRET = "whsec-test-secret"
URL = "https://reports.example.com/hook?token=hidden"


def make_report() -> CallReport:
    return CallReport(
        call_id="call-1",
        channel="phone",
        tenant_id="default",
        business_name="Acme HVAC",
        caller_number="+15551234567",
        called_number="+15555550100",
        end_reason="remote",
        billed_seconds=42.0,
        ended_at=datetime(2026, 10, 29, 15, 30, tzinfo=UTC),
        intake=CallIntake(caller_name="Jordan"),
        missing_for_booking=[],
        appointment_calendar_ref=None,
    )


def make_reporter(
    handler: Callable[[httpx.Request], httpx.Response],
    **kwargs: object,
) -> WebhookCallReporter:
    kwargs.setdefault("secret", SECRET)
    kwargs.setdefault("dry_run", False)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return WebhookCallReporter(URL, client=client, **kwargs)


async def test_signed_post_reaches_endpoint_and_verifies(caplog) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    reporter = make_reporter(handler)
    with caplog.at_level(logging.INFO):
        await reporter.report(make_report())

    assert len(requests) == 1
    request = requests[0]
    expected = hmac.new(SECRET.encode(), request.content, hashlib.sha256).hexdigest()
    assert request.headers[SIGNATURE_HEADER] == f"sha256={expected}"
    assert request.headers["Content-Type"] == "application/json"
    # Logs mention only the safe target (no query) and never the secret.
    assert SECRET not in caplog.text
    assert expected not in caplog.text
    assert "token=hidden" not in caplog.text
    assert "https://reports.example.com/hook" in caplog.text


async def test_dry_run_logs_without_sending(caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("dry-run must not touch the network")

    reporter = make_reporter(handler, dry_run=True)
    with caplog.at_level(logging.INFO):
        await reporter.report(make_report())

    assert "dry-run" in caplog.text
    assert "signature present" in caplog.text
    assert "token=hidden" not in caplog.text


async def test_live_send_without_secret_fails_closed(caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("unsigned live send must not happen")

    reporter = make_reporter(handler, secret=None)
    with caplog.at_level(logging.WARNING):
        await reporter.report(make_report())

    assert "failing closed" in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "http://reports.example.com/hook",
        "https://127.0.0.1/hook",
        "https://10.1.2.3/hook",
        "https://172.16.0.9/hook",
        "https://192.168.1.10/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://localhost/hook",
        "https://api.localhost/hook",
        "https://nas.local/hook",
        "https://svc.internal/hook",
        "https://[::1]/hook",
    ],
)
async def test_ssrf_guard_blocks_non_public_targets(url: str, caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("blocked target must not receive a request")

    reporter = make_reporter(handler)
    reporter._url = url
    with caplog.at_level(logging.WARNING):
        await reporter.report(make_report())

    assert "refused" in caplog.text


async def test_allow_insecure_targets_sends_to_http_loopback() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    reporter = make_reporter(handler, allow_insecure_targets=True)
    reporter._url = "http://127.0.0.1:9999/hook"
    await reporter.report(make_report())
    assert len(requests) == 1


async def test_retries_once_on_500_then_succeeds() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500 if len(requests) == 1 else 200)

    reporter = make_reporter(handler)
    await reporter.report(make_report())
    assert len(requests) == 2


async def test_gives_up_quietly_after_two_failures(caplog) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    reporter = make_reporter(handler)
    with caplog.at_level(logging.WARNING):
        await reporter.report(make_report())  # must not raise

    assert len(requests) == 2
    assert "report dropped" in caplog.text
    assert SECRET not in caplog.text


async def test_4xx_is_not_retried(caplog) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(422)

    reporter = make_reporter(handler)
    with caplog.at_level(logging.WARNING):
        await reporter.report(make_report())
    assert len(requests) == 1
    assert "giving up" in caplog.text


async def test_timeout_retries_then_swallows(caplog) -> None:
    attempts = 0

    async def sleepy(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(5)
        return httpx.Response(200)

    # MockTransport does not enforce client timeouts, so exercise the timeout
    # path by raising the transport error httpx would raise.
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timed out")

    reporter = make_reporter(handler, timeout_seconds=0.5)
    with caplog.at_level(logging.WARNING):
        await reporter.report(make_report())

    assert calls == 2
    assert "ReadTimeout" in caplog.text
    assert "report dropped" in caplog.text
    assert SECRET not in caplog.text


def test_reporter_for_webhook_only() -> None:
    settings = Settings(report_webhook_url=URL)
    reporter = reporter_for(None, settings)
    assert isinstance(reporter, WebhookCallReporter)


def test_reporter_for_composes_jsonl_and_webhook(tmp_path: Path) -> None:
    settings = Settings(
        call_report_path=tmp_path / "reports.jsonl",
        report_webhook_url=URL,
    )
    reporter = reporter_for(None, settings)
    assert isinstance(reporter, CompositeCallReporter)
    kinds = {type(r) for r in reporter._reporters}
    assert kinds == {JsonlCallReporter, WebhookCallReporter}
