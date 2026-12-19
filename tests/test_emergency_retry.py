"""Emergency retry: bounded, same-idempotency-key, and never after resolution.

The store here is a double, so these pin the runner's behaviour: what is due,
what gets sent, what is dropped, and that a retry cannot outlive the alert.
"""

from __future__ import annotations

import pytest
from cryptography.exceptions import InvalidTag

from app.core.config import Settings
from app.core.secrets_at_rest import open_sealed, seal
from app.reporting.emergency import (
    MAX_ATTEMPTS,
    backoff_seconds,
    retry_due_alerts,
    should_retry,
)

SECRET = "synthetic-messaging-key"


def settings(**values) -> Settings:
    base = dict(
        _env_file=None,
        emergency_sms_enabled=True,
        emergency_sms_dry_run=False,
        emergency_sms_api_key=SECRET,
        emergency_sms_from="+15555550100",
    )
    base.update(values)
    return Settings(**base)


class FakeStore:
    """Mirrors the row lifecycle: due rows, attempts, and clearing on close."""

    def __init__(self, rows):
        self.rows = rows
        self.finished = []
        self.resolved = []

    async def due(self, *, now, limit=20):
        return [
            r
            for r in self.rows
            if r["resolved_at"] is None and should_retry(r["status"], r["attempts"])
        ]

    async def finish(self, tenant, call_id, status, provider_id, *, attempts=1):
        self.finished.append((call_id, status, attempts))
        for row in self.rows:
            if row["call_id"] == call_id:
                row["status"] = status
                row["attempts"] = attempts
                if not should_retry(status, attempts):
                    row["destination_enc"] = None
                    row["body_enc"] = None
                    row["resolved_at"] = "now"
        return status

    async def resolve(self, tenant, call_id):
        self.resolved.append(call_id)
        for row in self.rows:
            if row["call_id"] == call_id:
                row["destination_enc"] = None
                row["body_enc"] = None
                row["resolved_at"] = "now"


def row(call_id="call-1", *, status="unknown", attempts=1, secret=SECRET):
    return {
        "tenant": "shop-a",
        "call_id": call_id,
        "destination_enc": seal(secret, "+15550002222", purpose="emergency-destination"),
        "body_enc": seal(secret, "URGENT: smell of gas", purpose="emergency-body"),
        "attempts": attempts,
        "status": status,
        "resolved_at": None,
    }


def test_backoff_grows_and_is_capped():
    assert backoff_seconds(1) == 30
    assert backoff_seconds(2) == 60
    assert backoff_seconds(3) == 120
    assert backoff_seconds(4) == 240
    assert backoff_seconds(9) == 600


def test_only_a_retryable_outcome_under_the_cap_is_retried():
    assert should_retry("unknown", 1)
    assert should_retry("failed", MAX_ATTEMPTS - 1)
    assert not should_retry("accepted", 1)
    assert not should_retry("failed", MAX_ATTEMPTS)
    assert not should_retry("disabled", 1)


def test_the_sealed_number_opens_only_with_the_same_secret():
    blob = seal(SECRET, "+15550002222", purpose="emergency-destination")
    assert open_sealed(SECRET, blob, purpose="emergency-destination") == "+15550002222"
    with pytest.raises(InvalidTag):
        open_sealed("another-key", blob, purpose="emergency-destination")
    assert open_sealed(SECRET, None, purpose="emergency-destination") is None


async def test_a_failed_alert_is_retried_then_resolved_and_its_number_dropped():
    store = FakeStore([row()])
    sent = []

    async def post(settings_, *, payload, idempotency):
        sent.append((payload["to"], payload["text"], idempotency))
        return "accepted", "msg-1"

    import app.reporting.emergency as emergency

    original = emergency.post_alert
    emergency.post_alert = post
    try:
        counts = await retry_due_alerts(settings(), store)
    finally:
        emergency.post_alert = original

    assert counts == {"due": 1, "accepted": 1, "still_failing": 0, "dropped": 0}
    assert sent and sent[0][0] == "+15550002222" and "gas" in sent[0][1]
    assert store.rows[0]["destination_enc"] is None
    assert store.rows[0]["body_enc"] is None
    assert store.finished == [("call-1", "accepted", 2)]


async def test_a_resolved_alert_is_never_retried():
    store = FakeStore([row()])
    store.rows[0]["status"] = "accepted"
    store.rows[0]["destination_enc"] = None
    store.rows[0]["body_enc"] = None
    store.rows[0]["resolved_at"] = "earlier"

    async def post(settings_, *, payload, idempotency):
        raise AssertionError("a resolved alert must not be sent again")

    import app.reporting.emergency as emergency

    original = emergency.post_alert
    emergency.post_alert = post
    try:
        counts = await retry_due_alerts(settings(), store)
    finally:
        emergency.post_alert = original

    assert counts["due"] == 0


async def test_an_unreadable_row_is_dropped_instead_of_sent():
    store = FakeStore([row(secret="a-key-the-app-no-longer-has")])
    calls = []

    async def post(settings_, *, payload, idempotency):
        calls.append(payload)
        return "accepted", "msg-2"

    import app.reporting.emergency as emergency

    original = emergency.post_alert
    emergency.post_alert = post
    try:
        counts = await retry_due_alerts(settings(), store)
    finally:
        emergency.post_alert = original

    assert counts == {"due": 1, "accepted": 0, "still_failing": 0, "dropped": 1}
    assert calls == []
    assert store.resolved == ["call-1"]


async def test_a_rejection_stops_the_retries():
    store = FakeStore([row(status="failed", attempts=MAX_ATTEMPTS - 1)])

    async def post(settings_, *, payload, idempotency):
        return "failed", None

    import app.reporting.emergency as emergency

    original = emergency.post_alert
    emergency.post_alert = post
    try:
        await retry_due_alerts(settings(), store)
    finally:
        emergency.post_alert = original

    assert store.rows[0]["status"] == "failed"
    assert store.rows[0]["destination_enc"] is None
    assert store.rows[0]["resolved_at"] is not None
