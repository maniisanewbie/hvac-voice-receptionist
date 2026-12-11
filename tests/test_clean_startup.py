import base64
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.config import Settings
from app.entrypoint import main
from app.voice.openai_live import build_sip_accept_session, resolve_greeting_fixture
from tests.test_openai_live import make_tenant


def test_normal_entrypoint_honors_port_one_worker_no_patch(monkeypatch):
    monkeypatch.setenv("PORT", "8123")
    with patch("app.entrypoint.uvicorn.run") as run:
        main()
    run.assert_called_once_with("app.main:app", host="0.0.0.0", port=8123, workers=1)
    assert 'app.entrypoint' in Path("Dockerfile").read_text()


def test_invalid_port_is_rejected(monkeypatch):
    monkeypatch.setenv("PORT", "0")
    with pytest.raises(ValueError):
        main()


def test_base64_fixture_without_runtime_file_writes(tmp_path):
    source = tmp_path / "greeting-base64"
    audio = b"\x00\x01" * 48
    source.write_bytes(base64.b64encode(audio))
    settings = Settings(phone_greeting_fixture_base64_file=source)
    tenant = make_tenant(settings)
    before = set(tmp_path.iterdir())
    assert resolve_greeting_fixture(settings, tenant) == base64.b64encode(audio).decode()
    assert set(tmp_path.iterdir()) == before
    assert build_sip_accept_session(settings, tenant)["store"] is False
    source.write_text("not valid base64?!")
    assert resolve_greeting_fixture(settings, tenant) is None


def test_raw_tenant_fixture_wins_over_global_base64(tmp_path):
    raw = tmp_path / "raw"
    raw.write_bytes(b"\x01\x02")
    settings = Settings(phone_greeting_fixture_base64_file=tmp_path / "absent")
    tenant = make_tenant(settings, greeting_fixture_file=str(raw))
    assert resolve_greeting_fixture(settings, tenant) == "AQI="
