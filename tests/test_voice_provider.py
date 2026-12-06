"""Provider-neutral voice registry."""

import pytest

from app.core.config import Settings
from app.voice.openai_live import build_sip_accept_session
from app.voice.provider import (
    VoiceProvider,
    get_voice_provider,
    resolve_model,
    resolve_voice,
)
from tests.test_openai_live import make_tenant


def _settings(**overrides) -> Settings:
    return Settings(realtime_voice_api_key="test", **overrides)


def test_openai_provider_registered() -> None:
    provider = get_voice_provider("openai")
    assert provider.id == "openai"
    assert provider.default_model == "gpt-live-1"
    assert provider.voice_known("gleam") is True
    assert provider.voice_known("not-a-voice") is False


def test_unknown_provider_fails_fast() -> None:
    with pytest.raises(ValueError, match="Unknown voice provider"):
        get_voice_provider("acme-voice")


def test_resolve_model_prefers_setting() -> None:
    settings = _settings(realtime_voice_model="gpt-live-9")
    assert resolve_model(settings) == "gpt-live-9"


def test_resolve_voice_prefers_tenant_then_setting() -> None:
    settings = _settings(realtime_voice_voice="sage")
    assert resolve_voice(settings, make_tenant(settings, voice="cedar")) == "cedar"
    assert resolve_voice(settings, make_tenant(settings)) == "sage"


def test_session_builder_rejects_unknown_provider() -> None:
    settings = _settings(voice_provider="acme-voice")
    with pytest.raises(ValueError, match="Unknown voice provider"):
        build_sip_accept_session(settings, make_tenant(settings))


def test_voice_provider_dataclass_frozen() -> None:
    provider = VoiceProvider(
        id="x", default_model="m", default_voice="v", known_voices=("v",)
    )
    with pytest.raises(AttributeError):
        provider.id = "y"
