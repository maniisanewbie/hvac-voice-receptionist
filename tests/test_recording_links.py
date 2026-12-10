"""Recording links: the short code, the page, and the owner alert rule."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.agent.intake import CallIntake
from app.api.routes.recording import router
from app.core.config import Settings
from app.reporting import recordings
from app.reporting.sms import SmsCallReporter
from app.reporting.sms_text import ALERT_LIMIT, alert_sms, summary_sms, wants_recording_link
from app.telephony.recordings_api import (
    delete_recording,
    download_url,
    find_recording,
)
from tests.test_dashboard import _call_report

BASE = "https://shop.example.test"
KEY = "telnyx-key"


def report(**intake):
    return _call_report(
        "shop-a",
        intake=CallIntake(**intake),
    ).model_copy(
        update={
            "caller_number": "+15555550123",
            "called_number": "+13175587752",
            "billed_seconds": 180.0,
            "ended_at": datetime.now(UTC),
        }
    )


def settings(**values):
    base = dict(
        _env_file=None,
        recording_enabled=True,
        telnyx_api_key=KEY,
        public_base_url=BASE,
    )
    base.update(values)
    return Settings(**base)


# -- the Telnyx client ------------------------------------------------------


async def test_find_recording_filters_by_both_numbers_and_the_window():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "the-call",
                        "duration_millis": 181000,
                        "recording_started_at": "2026-12-10T09:00:04.000Z",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await find_recording(
            KEY,
            from_number="+15555550123",
            to_number="+13175587752",
            started_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
            ended_at=datetime(2026, 12, 10, 9, 5, tzinfo=UTC),
            client=client,
        )
    assert found == "the-call"
    assert "filter%5Bfrom%5D=%2B15555550123" in seen["url"]
    assert "filter%5Bto%5D=%2B13175587752" in seen["url"]
    assert "filter%5Bcreated_at%5D%5Bgte%5D" in seen["url"]


async def test_two_calls_from_one_number_attach_nothing():
    """The closest duration is a guess, and a wrong guess saves the wrong audio."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "short",
                        "duration_millis": 5000,
                        "recording_started_at": "2026-12-10T09:00:02.000Z",
                    },
                    {
                        "id": "the-call",
                        "duration_millis": 181000,
                        "recording_started_at": "2026-12-10T09:01:00.000Z",
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await find_recording(
            KEY,
            from_number="+15555550123",
            to_number="+13175587752",
            started_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
            ended_at=datetime(2026, 12, 10, 9, 5, tzinfo=UTC),
            client=client,
        )
    assert found is None


async def test_find_recording_returns_none_when_telnyx_has_nothing():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (
            await find_recording(
                KEY,
                from_number="+15555550123",
                to_number="+13175587752",
                started_at=datetime.now(UTC) - timedelta(minutes=5),
                ended_at=datetime.now(UTC),
                client=client,
            )
            is None
        )


async def test_download_url_prefers_mp3_and_survives_a_deleted_recording():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/gone"):
            return httpx.Response(404, json={"errors": []})
        return httpx.Response(
            200,
            json={"data": {"download_urls": {"wav": "https://s3/x.wav", "mp3": "https://s3/x.mp3"}}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await download_url(KEY, "rec-1", client=client) == "https://s3/x.mp3"
        assert await download_url(KEY, "gone", client=client) is None


async def test_delete_recording_reports_deleted_missing_and_failed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/gone"):
            return httpx.Response(404, json={})
        if request.url.path.endswith("/bad"):
            return httpx.Response(500, json={})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await delete_recording(KEY, "rec-1", client=client) == "deleted"
        assert await delete_recording(KEY, "gone", client=client) == "missing"
        assert await delete_recording(KEY, "bad", client=client) == "failed"


# -- the index --------------------------------------------------------------


async def test_a_code_is_twelve_hex_characters_and_survives_the_sms_sanitiser():
    from app.reporting.sms_text import sms_text

    index = recordings.InMemoryRecordingIndex()
    link = await index.ensure_link("shop-a", "call-1")
    # 12 characters, not 8: an 8-character code is short enough to guess.
    assert len(link.code) == 12 and all(c in "0123456789abcdef" for c in link.code)
    assert sms_text(link.code, 12) == link.code


async def test_a_second_call_keeps_the_same_code_and_can_learn_the_recording_id():
    index = recordings.InMemoryRecordingIndex()
    first = await index.ensure_link("shop-a", "call-1")
    again = await index.ensure_link("shop-a", "call-1", recording_id="rec-9")
    assert again.code == first.code and again.recording_id == "rec-9"
    assert (await index.by_code(first.code)).recording_id == "rec-9"


async def test_deleting_a_recording_marks_every_link_that_pointed_at_it():
    index = recordings.InMemoryRecordingIndex()
    await index.ensure_link("shop-a", "call-1", recording_id="rec-9")
    await index.ensure_link("shop-a", "call-2", recording_id="rec-9")
    assert await index.mark_deleted("rec-9") == 2
    link = await index.ensure_link("shop-a", "call-1", recording_id="rec-9")
    assert link.deleted_at is not None and link.usable is False


async def test_due_for_delete_lists_only_expired_live_recordings():
    index = recordings.InMemoryRecordingIndex()
    await index.ensure_link("shop-a", "old", recording_id="rec-old", ttl_seconds=300)
    await index.ensure_link("shop-a", "new", recording_id="rec-new", ttl_seconds=86400)
    link = await index.by_code((await index.ensure_link("shop-a", "old")).code)
    index._rows[("shop-a", "old")] = recordings.RecordingLink(
        **{**link.__dict__, "expires_at": datetime.now(UTC) - timedelta(days=1)}
    )
    assert await index.due_for_delete(datetime.now(UTC)) == ["rec-old"]


# -- the page ---------------------------------------------------------------


def build(index=None, **values):
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings(**values)
    recordings.set_index(index or recordings.InMemoryRecordingIndex())
    return app


async def get(app, path):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://shop.example.test"
    ) as client:
        return await client.get(path, follow_redirects=False)


async def test_the_page_mints_a_fresh_link_for_a_stored_recording(monkeypatch):
    index = recordings.InMemoryRecordingIndex()
    link = await index.ensure_link("shop-a", "call-1", recording_id="rec-9")
    app = build(index)

    async def fake_download(key, recording_id):
        assert (key, recording_id) == (KEY, "rec-9")
        return "https://s3.example/fresh.mp3"

    monkeypatch.setattr("app.api.routes.recording.download_url", fake_download)
    response = await get(app, f"/r/{link.code}")

    assert response.status_code == 302
    assert response.headers["location"] == "https://s3.example/fresh.mp3"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "no-store" in response.headers["cache-control"]


async def test_the_page_finds_the_recording_when_the_id_was_not_known_yet(monkeypatch):
    index = recordings.InMemoryRecordingIndex()
    link = await index.ensure_link(
        "shop-a",
        "call-1",
        from_number="+15555550123",
        to_number="+13175587752",
        started_at=datetime.now(UTC) - timedelta(minutes=4),
        ended_at=datetime.now(UTC),
    )
    app = build(index)

    async def fake_find(key, **kwargs):
        assert kwargs["from_number"] == "+15555550123"
        return "rec-found"

    monkeypatch.setattr("app.api.routes.recording.find_recording", fake_find)
    monkeypatch.setattr(
        "app.api.routes.recording.download_url",
        lambda key, rid: _async("https://s3.example/found.mp3"),
    )
    response = await get(app, f"/r/{link.code}")

    assert response.status_code == 302
    assert (await index.by_code(link.code)).recording_id == "rec-found"


def _async(value):
    async def inner(*_args, **_kwargs):
        return value

    return inner()


async def test_a_deleted_recording_says_so_instead_of_a_dead_link():
    index = recordings.InMemoryRecordingIndex()
    link = await index.ensure_link("shop-a", "call-1", recording_id="rec-9")
    await index.mark_deleted("rec-9")
    response = await get(build(index), f"/r/{link.code}")

    assert response.status_code == 410
    assert "This recording has been deleted" in response.text
    assert "30 days" not in response.text
    assert "location" not in response.headers


async def test_an_expired_link_and_an_unknown_code_are_clear():
    index = recordings.InMemoryRecordingIndex()
    link = await index.ensure_link("shop-a", "call-1", recording_id="rec-9")
    index._rows[("shop-a", "call-1")] = recordings.RecordingLink(
        **{**link.__dict__, "expires_at": datetime.now(UTC) - timedelta(hours=1)}
    )
    app = build(index)

    expired = await get(app, f"/r/{link.code}")
    assert expired.status_code == 410 and "expired" in expired.text

    unknown = await get(app, "/r/abcd1234")
    assert unknown.status_code == 404 and "not one we issued" in unknown.text

    junk = await get(app, "/r/../../etc/passwd")
    assert junk.status_code == 404


async def test_the_page_is_closed_while_recording_is_off():
    index = recordings.InMemoryRecordingIndex()
    link = await index.ensure_link("shop-a", "call-1", recording_id="rec-9")
    response = await get(build(index, recording_enabled=False), f"/r/{link.code}")

    assert response.status_code == 404
    assert "switched off" in response.text


async def test_a_call_with_no_recording_says_so_rather_than_redirecting(monkeypatch):
    index = recordings.InMemoryRecordingIndex()
    link = await index.ensure_link("shop-a", "call-1")
    app = build(index)

    async def fake_download(key, recording_id):
        return None

    monkeypatch.setattr("app.api.routes.recording.download_url", fake_download)
    response = await get(app, f"/r/{link.code}")
    assert response.status_code == 404 and "No recording" in response.text


# -- the owner alert rule ---------------------------------------------------


def test_urgent_and_emergency_calls_earn_a_link_and_routine_jobs_do_not():
    assert wants_recording_link(report(urgency="urgent"))
    assert wants_recording_link(report(urgency="emergency"))
    assert not wants_recording_link(report(urgency="routine", issue_summary="No heat"))


def test_a_first_time_caller_or_a_complaint_earns_a_link():
    first = report(urgency="routine", issue_summary="No heat").model_copy(
        update={"caller_is_new": True}
    )
    assert wants_recording_link(first)
    complaint = report(urgency="routine", issue_summary="The tech never showed up again")
    assert wants_recording_link(complaint)


def test_the_alert_leads_with_what_matters_and_stays_one_segment():
    urgent = report(
        urgency="urgent",
        caller_name="Alexandra Montgomery",
        service_address="412 Maple Street, Indianapolis, Indiana",
        issue_summary="No heat since last night and the house is freezing cold",
    )
    link = BASE + "/r/abcd1234"
    text = alert_sms(urgent, link)

    assert len(text) <= ALERT_LIMIT
    assert text.startswith("URGENT ")
    assert text.endswith(link)
    assert text.count("\n") == 0


def test_a_long_shop_name_still_leaves_the_link_intact():
    long_name = report(
        urgency="emergency",
        caller_name="Bartholomew",
        service_address="9911 North Michigan Road, Suite 400, Indianapolis",
        issue_summary="Gas smell in the basement and everyone is out of the house now",
    ).model_copy(update={"business_name": "Northside Heating and Cooling Specialists"})
    text = alert_sms(long_name, BASE + "/r/abcd1234")
    assert len(text) <= ALERT_LIMIT
    assert BASE + "/r/abcd1234" in text


async def test_no_link_is_created_or_texted_while_recording_is_off(monkeypatch):
    index = recordings.InMemoryRecordingIndex()
    recordings.set_index(index)
    sent: list[str] = []

    async def fake_send(settings_, tenant, key, text):
        sent.append(text)
        return "dry_run"

    monkeypatch.setattr("app.reporting.sms.send_owner_sms", fake_send)
    tenant = _tenant()
    reporter = SmsCallReporter(tenant, settings(recording_enabled=False))
    urgent = report(urgency="emergency", issue_summary="Gas smell")

    assert await reporter._recording_link(urgent) is None
    await reporter.report(urgent)
    assert sent and "/r/" not in sent[0]


async def test_the_owner_alert_carries_the_link_when_recording_is_on(monkeypatch):
    index = recordings.InMemoryRecordingIndex()
    recordings.set_index(index)
    sent: list[str] = []

    async def fake_send(settings_, tenant, key, text):
        sent.append(text)
        return "dry_run"

    monkeypatch.setattr("app.reporting.sms.send_owner_sms", fake_send)
    tenant = _tenant()
    reporter = SmsCallReporter(tenant, settings())
    urgent = report(urgency="emergency", issue_summary="Gas smell")

    link = await reporter._recording_link(urgent)
    await reporter.report(urgent)

    assert link is not None and link.startswith(BASE + "/r/")
    assert len(link.rsplit("/", 1)[-1]) == 12
    assert sent and link in sent[0] and len(sent[0]) <= ALERT_LIMIT


async def test_a_routine_job_keeps_the_full_summary_and_gets_no_link(monkeypatch):
    index = recordings.InMemoryRecordingIndex()
    recordings.set_index(index)
    sent: list[str] = []

    async def fake_send(settings_, tenant, key, text):
        sent.append(text)
        return "dry_run"

    monkeypatch.setattr("app.reporting.sms.send_owner_sms", fake_send)
    tenant = _tenant()
    reporter = SmsCallReporter(tenant, settings())
    routine = report(urgency="routine", issue_summary="Wants an annual service")

    assert await reporter._recording_link(routine) is None
    await reporter.report(routine)
    assert sent and "/r/" not in sent[0] and "STOP to opt out" in sent[0]


def _tenant():
    from app.tenants.models import Tenant

    return Tenant(
        id="shop-a",
        business={"name": "Northside Heating", "timezone": "America/New_York"},
        owner_sms={
            "enabled": True,
            "number": "+13175587752",
            "owner_number": "+15550001111",
            "messaging_profile_id": "profile-a",
        },
    )


# -- the retention job ------------------------------------------------------


async def test_the_retention_pass_deletes_old_recordings_and_logs_each(monkeypatch):
    from app.main import _recording_retention_pass

    index = recordings.InMemoryRecordingIndex()
    old = await index.ensure_link("shop-a", "old", recording_id="rec-old", ttl_seconds=300)
    index._rows[("shop-a", "old")] = recordings.RecordingLink(
        **{**old.__dict__, "expires_at": datetime.now(UTC) - timedelta(days=31)}
    )
    await index.ensure_link("shop-a", "new", recording_id="rec-new", ttl_seconds=86400)
    deleted: list[str] = []

    async def fake_delete(key, recording_id):
        deleted.append(recording_id)
        return "deleted" if recording_id == "rec-old" else "failed"

    monkeypatch.setattr(
        "app.telephony.recordings_api.delete_recording", fake_delete
    )
    outcomes = await _recording_retention_pass(index, settings())

    assert outcomes == [("rec-old", "deleted")]
    assert deleted == ["rec-old"]
    assert (await index.by_code(old.code)).deleted_at is not None
    assert await index.due_for_delete(datetime.now(UTC)) == []


async def test_the_retention_pass_does_nothing_without_a_telnyx_key():
    from app.main import _recording_retention_pass

    index = recordings.InMemoryRecordingIndex()
    await index.ensure_link("shop-a", "old", recording_id="rec-old", ttl_seconds=300)
    assert await _recording_retention_pass(index, settings(telnyx_api_key=None)) == []


async def test_the_route_never_offers_a_padded_window_as_a_duration(monkeypatch):
    """The stored window is padded around the call, so it cannot be a duration."""
    from app.api.routes import recording as route
    from app.telephony import recordings_api

    seen: dict[str, object] = {}

    async def fake_find(key, **kwargs):
        seen.update(kwargs)
        return "rec-right"

    monkeypatch.setattr(recordings_api, "find_recording", fake_find)
    monkeypatch.setattr(route, "find_recording", fake_find)
    index = recordings.InMemoryRecordingIndex()
    recordings.set_index(index)
    link = await index.ensure_link(
        "shop-a", "call-1", from_number="+13175550142", to_number="+13175550001",
        started_at=datetime(2026, 12, 10, 13, 0, tzinfo=UTC),
        ended_at=datetime(2026, 12, 10, 13, 4, tzinfo=UTC),
    )
    app = build(index)
    await get(app, f"/r/{link.code}")
    assert "expected_seconds" not in seen
    assert seen.get("from_number") == "+13175550142"


async def test_an_ambiguous_lookup_plays_nothing_and_saves_no_id(monkeypatch):
    """Two recordings in the window: no playback, and nothing persisted."""
    from app.api.routes import recording as route
    from app.telephony import recordings_api

    async def fake_find(key, **kwargs):
        return None

    monkeypatch.setattr(recordings_api, "find_recording", fake_find)
    monkeypatch.setattr(route, "find_recording", fake_find)
    index = recordings.InMemoryRecordingIndex()
    recordings.set_index(index)
    link = await index.ensure_link(
        "shop-a", "call-1", from_number="+13175550142", to_number="+13175550001",
        started_at=datetime(2026, 12, 10, 13, 0, tzinfo=UTC),
        ended_at=datetime(2026, 12, 10, 13, 4, tzinfo=UTC),
    )
    app = build(index)
    response = await get(app, f"/r/{link.code}")
    assert response.status_code == 404
    assert "will not guess" in response.text
    assert (await index.by_code(link.code)).recording_id is None



def test_emergency_text_budgets_for_the_qualifying_detail_first():
    call = report(
        urgency="emergency",
        service_address="9911 North Michigan Road, Suite 400, Indianapolis",
        issue_summary="No heat since last night and two children under five are inside",
    )
    text = alert_sms(call, BASE + "/r/abcd1234")
    assert "two children under five are inside" in text
    assert "9911" not in text
    assert len(text) <= ALERT_LIMIT
    summary = summary_sms(call)
    assert "no name given" in summary
    assert summary.index("two children under five") < summary.index("Address:")


async def test_a_recording_outside_the_window_is_not_a_candidate():
    """If the server ignores the time filter, the window is still enforced here."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "last-week",
                        "duration_millis": 181000,
                        "recording_started_at": "2026-12-03T09:00:00.000Z",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await find_recording(
            KEY,
            from_number="+15555550123",
            to_number="+13175587752",
            started_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
            ended_at=datetime(2026, 12, 10, 9, 5, tzinfo=UTC),
            client=client,
        )
    assert found is None


async def test_a_recording_with_no_start_time_is_not_a_candidate():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "no-clock"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await find_recording(
            KEY,
            from_number="+15555550123",
            to_number="+13175587752",
            started_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
            ended_at=datetime(2026, 12, 10, 9, 5, tzinfo=UTC),
            client=client,
        )
    assert found is None
