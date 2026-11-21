"""Append-only JSON-lines sink shared by call reporting and the local calendar."""

from pathlib import Path


def append_jsonl(path: Path, line: str) -> None:
    """Append one JSON line, creating parent directories as needed.

    Blocking file I/O — async callers should use `asyncio.to_thread`.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")

