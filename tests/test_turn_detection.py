"""Turn-detection config in the session builders (server_vad defaults)."""

import pytest

from app.core.config import Settings
from app.voice.openai_live import (
    build_session_config,
    build_sip_accept_session,
    build_turn_detection,
)
from tests.test_openai_live import make_tenant


def make_settings(**overrides) -> Settings:
    return Settings(realtime_voice_api_key="test", **overrides)


def test_build_turn_detection_defaults() -> None:
    settings = make_settings()
    assert build_turn_detection(settings) == {
        "type": "server_vad",
        "interrupt_response": True,
        "create_response": True,
        "threshold": 0.5,
        "prefix_padding_ms": 300,
        "silence_duration_ms": 400,
    }


def test_build_turn_detection_semantic_vad_omits_vad_knobs() -> None:
    settings = make_settings(realtime_turn_detection_type="semantic_vad")
    detection = build_turn_detection(settings)
    assert detection == {
        "type": "semantic_vad",
        "interrupt_response": True,
        "create_response": True,
    }


def test_build_turn_detection_knobs_override() -> None:
    settings = make_settings(
        realtime_turn_detection_threshold=0.7,
        realtime_turn_detection_prefix_padding_ms=200,
        realtime_turn_detection_silence_ms=400,
    )
    detection = build_turn_detection(settings)
    assert detection["threshold"] == 0.7
    assert detection["prefix_padding_ms"] == 200
    assert detection["silence_duration_ms"] == 400


@pytest.mark.parametrize("build", [build_session_config, build_sip_accept_session])
def test_session_builders_include_turn_detection(build) -> None:
    settings = make_settings()
    config = build(settings, make_tenant(settings))
    turn_detection = config["audio"]["input"]["turn_detection"]
    assert turn_detection["type"] == "server_vad"
    assert turn_detection["silence_duration_ms"] == 400


def test_session_config_keeps_pcm_format_with_turn_detection() -> None:
    settings = make_settings()
    config = build_session_config(settings, make_tenant(settings))
    assert config["audio"]["format"] == {"type": "audio/pcm", "rate": 24000}
