"""Restart persistence: a fresh app instance reads the same JSONL files."""

import contextlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from app.agent.intake import CallIntake
from app.core.config import Settings
from app.core.jsonl import append_jsonl
from app.main import app
from app.reporting.report import CallReport

TOKEN = "restart-test-token"
AUTH = {"headers": {"Cookie": f"owner_token={TOKEN}"}}


def _settings(reports_dir: Path) -> Settings:
    return Settings(
        owner_dashboard_token=TOKEN,
        call_log_path=reports_dir / "call_log.jsonl",
        work_calendar_path=reports_dir / "work_calendar.jsonl",
    )


@contextlib.contextmanager
def _instance(settings: Settings) -> Iterator[TestClient]:
    """One 'operator run' of the app against a given reports directory."""
    with TestClient(app) as client:
        app.state.settings = settings
        yield client


def _report(call_id: str, caller_number: str) -> CallReport:
    return CallReport(
        call_id=call_id,
        channel="phone",
        tenant_id="default",
        business_name="Acme HVAC",
        caller_number=caller_number,
        called_number="+15555550100",
        end_reason="remote",
        billed_seconds=42.0,
        ended_at=datetime(2026, 10, 29, 15, 30, tzinfo=UTC),
        intake=CallIntake(caller_name="Jordan"),
        missing_for_booking=[],
        appointment_calendar_ref=None,
    )


def test_second_instance_reads_first_instance_call_log(tmp_path: Path) -> None:
    reports_dir = tmp_path / "reports"
    settings = _settings(reports_dir)

    # Instance 1 records an ended call. A full browser call needs a live
    # OpenAI session, so the call-log line is written through the same
    # `append_jsonl` sink `report_call` uses (synthetic writer).
    with _instance(settings) as client1:
        append_jsonl(
            settings.call_log_path,
            _report("call-1", "+15551111111").model_dump_json(),
        )
        assert client1.get("/owner", **AUTH).status_code == 200

    # Between restarts a corrupt line lands in the file (crashed write).
    append_jsonl(settings.call_log_path, "{truncated-json")

    # Instance 2: a fresh app lifespan against the SAME directory.
    with _instance(settings) as client2:
        append_jsonl(
            settings.call_log_path,
            _report("call-2", "+15552222222").model_dump_json(),
        )
        response = client2.get("/owner", **AUTH)

    assert response.status_code == 200
    body = response.text
    assert "Recent calls (2)" in body
    assert "+15551111111" in body  # instance 1's call survived the restart
    assert "+15552222222" in body  # instance 2's own append also present
    assert "1 corrupt record(s) skipped." in body

    # Nothing truncated: both valid lines plus the corrupt one remain on disk.
    lines = settings.call_log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3


def test_interleaved_writers_keep_every_line(tmp_path: Path) -> None:
    # Two independently opened append handles, like two app instances (or a
    # straggler plus its replacement) writing to the same JSONL file.
    path = tmp_path / "reports" / "shared.jsonl"
    path.parent.mkdir(parents=True)
    with (
        path.open("a", encoding="utf-8") as writer_a,
        path.open("a", encoding="utf-8") as writer_b,
    ):
        for i in range(10):
            writer_a.write(json.dumps({"writer": "a", "n": i}) + "\n")
            writer_a.flush()
            writer_b.write(json.dumps({"writer": "b", "n": i}) + "\n")
            writer_b.flush()

    records = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 20
    assert sum(r["writer"] == "a" for r in records) == 10
    assert sum(r["writer"] == "b" for r in records) == 10
    assert sorted(r["n"] for r in records if r["writer"] == "a") == list(range(10))
    assert sorted(r["n"] for r in records if r["writer"] == "b") == list(range(10))

