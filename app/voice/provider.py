"""Provider-neutral voice registry: model defaults, voices, provider id.

Prompts (``build_live_instructions``) and per-contact memory already carry
no provider identifiers; this module centralizes the remaining provider
specifics so a second provider plugs in here instead of through edits in
``openai_live.py``. The OpenAI transport itself stays in
``openai_live.py``; only the identifiers route through the registry.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class VoiceProvider:
    """A realtime voice provider's identifier surface."""

    id: str
    default_model: str
    default_voice: str
    known_voices: tuple[str, ...]

    def voice_known(self, voice: str) -> bool:
        """True when the voice is a known identifier for this provider.

        Unknown voices pass through (providers add voices without app
        releases); the check exists so config validation can warn.
        """
        return voice in self.known_voices


_PROVIDERS: dict[str, VoiceProvider] = {
    "openai": VoiceProvider(
        id="openai",
        default_model="gpt-live-1",
        default_voice="gleam",
        known_voices=(
            "alloy",
            "ash",
            "ballad",
            "cedar",
            "coral",
            "echo",
            "fable",
            "gleam",
            "marin",
            "nova",
            "onyx",
            "sage",
            "shimmer",
            "verse",
        ),
    ),
}


def get_voice_provider(provider_id: str) -> VoiceProvider:
    """Look up a provider by id; unknown ids fail fast with a clear error."""
    provider = _PROVIDERS.get(provider_id)
    if provider is None:
        known = ", ".join(sorted(_PROVIDERS))
        raise ValueError(f"Unknown voice provider {provider_id!r} (known: {known})")
    return provider


def resolve_model(settings) -> str:
    """Effective realtime model: explicit setting, else provider default."""
    provider = get_voice_provider(settings.voice_provider)
    return settings.realtime_voice_model or provider.default_model


def resolve_voice(settings, tenant) -> str:
    """Effective voice: tenant override, else setting, else provider default."""
    provider = get_voice_provider(settings.voice_provider)
    return tenant.voice or settings.realtime_voice_voice or provider.default_voice
