"""One job list: the page and the owner's text reply read the same feed."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.requests_feed import board_reply, feed
from tests.test_sms_chat import make_client, shop

NOW = datetime.now(UTC)


class FakeUnified:
    def __init__(self, rows):
        self.rows = rows

    async def requests(self, tenant_id, *, limit=50):
        return self.rows[:limit]


class FakeOwner:
    def __init__(self, rows):
        self.rows = rows

    async def owner_requests(self, tenant, *, limit=50):
        return self.rows[:limit]


def text_job(ref: str, description: str, minutes_ago: int):
    return SimpleNamespace(
        ref=ref,
        source="sms",
        phone="+13175550100",
        description=description,
        created_at=NOW - timedelta(minutes=minutes_ago),
        status="pending_staff_review",
    )


def call_job(ref: str, description: str, minutes_ago: int):
    return SimpleNamespace(
        ref=ref,
        source="voice",
        phone="+13175550101",
        description=description,
        created_at=NOW - timedelta(minutes=minutes_ago),
        status="pending_staff_review",
    )


def owner_job(ref: str, description: str, minutes_ago: int):
    return (
        ref,
        {"kind": "request", "contact_name": "Dana", "description": description},
        "pending",
        NOW - timedelta(minutes=minutes_ago),
    )


def test_the_feed_carries_owner_text_and_client_text_and_calls_newest_first():
    tenant = shop()
    unified = FakeUnified([text_job("t1", "no heat", 30), call_job("c1", "burst pipe", 5)])
    owner = FakeOwner([owner_job("o1", "order filters", 10)])
    rows = asyncio.run(feed(tenant, unified, owner, limit=10))
    assert [row.ref for row in rows] == ["c1", "o1", "t1"]
    assert [row.origin for row in rows] == ["call", "owner text", "client text"]
    assert rows[1].client == "Dana"


def test_the_same_call_is_not_counted_twice():
    tenant = shop()
    unified = FakeUnified([call_job("c1", "burst pipe", 5), call_job("c2", "burst pipe", 5)])
    rows = asyncio.run(feed(tenant, unified, None, limit=10))
    assert len(rows) == 1


def test_the_text_reply_counts_the_same_rows_the_page_shows():
    tenant = shop()
    unified = FakeUnified([text_job("t1", "no heat", 30), call_job("c1", "burst pipe", 5)])
    owner = FakeOwner([owner_job("o1", "order filters", 10)])
    rows = asyncio.run(feed(tenant, unified, owner, limit=50))
    reply = asyncio.run(
        board_reply(
            tenant,
            unified,
            owner,
            start=NOW - timedelta(days=1),
            end=NOW + timedelta(minutes=1),
            sms_text=lambda text, limit: (text or "")[:limit],
        )
    )
    assert reply.startswith(f"{len(rows)} jobs on the board.")
    stats = asyncio.run(
        board_reply(
            tenant,
            unified,
            owner,
            start=NOW - timedelta(days=1),
            end=NOW + timedelta(minutes=1),
            stats=True,
        )
    )
    assert stats.startswith(f"{len(rows)} jobs")


def test_the_admin_page_shows_an_owner_texted_job_next_to_the_others():
    client, _service, store, tenant = make_client()
    asyncio.run(
        store.ensure_request(
            tenant.id,
            "+13175550100",
            "no heat upstairs",
            source="sms",
        )
    )
    client.app.state.owner_sms_store = FakeOwner([owner_job("own12345", "order filters", 10)])
    body = client.get("/admin/context").text
    assert "order filters" in body
    assert "created by owner text" in body
    assert "no heat upstairs" in body
    assert "owner text" in body and "client text" in body
