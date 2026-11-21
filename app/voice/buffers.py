class AudioBuffer:
    """Accumulates audio bytes for a voice session.

    Establishing the boundary only: framing, pacing, and backpressure are
    added when the realtime transport is implemented.
    """

    def __init__(self) -> None:
        self._data = bytearray()

    def append(self, chunk: bytes) -> None:
        self._data.extend(chunk)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)

