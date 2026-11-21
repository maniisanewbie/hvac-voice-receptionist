from collections.abc import AsyncIterator
from dataclasses import dataclass
from enum import StrEnum

SAMPLE_RATE = 24000
"""PCM16 sample rate used for audio exchanged with the voice provider."""


class AudioFormat(StrEnum):
    """Wire format of an audio chunk exchanged with the voice provider."""

    PCM16 = "pcm16"


@dataclass(frozen=True, slots=True)
class AudioFrame:
    """A single chunk of audio on its way to or from the voice provider."""

    data: bytes
    sample_rate: int
    format: AudioFormat = AudioFormat.PCM16


AudioStream = AsyncIterator[AudioFrame]
"""Stream of audio frames; realtime transport is defined by the voice layer."""

