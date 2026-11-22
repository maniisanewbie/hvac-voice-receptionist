import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_health_workflow_has_no_automatic_trigger():
    workflow = (ROOT / ".github/workflows/keepalive.yml").read_text()
    assert "workflow_dispatch:" in workflow
    assert not re.search(r"^\s*(schedule|cron|push|pull_request)\s*:", workflow, re.MULTILINE)


def test_private_recording_ledger_does_not_enter_docker_context():
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    assert "assets/greetings/*.attempt.json" in ignored
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY assets/greetings ./assets/greetings" in dockerfile
