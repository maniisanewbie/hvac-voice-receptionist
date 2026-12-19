"""Where a call's recording id and its owner link live.

A link is a short random code, not a signed blob, so the owner's text stays
one segment. The row carries what the lookup needs (both numbers and the call
window) so the page can find the audio by itself, and it is deleted together
with the recording. The presigned Telnyx URL is never stored: it dies in
minutes and anyone holding it could open it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from typing import Any

import psycopg

SCHEMA = """
CREATE TABLE IF NOT EXISTS call_recordings (
    tenant TEXT NOT NULL,
    call_id TEXT NOT NULL,
    code TEXT NOT NULL,
    recording_id TEXT,
    from_number TEXT,
    to_number TEXT,
    started_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    deleted_at TIMESTAMPTZ,
    PRIMARY KEY (tenant, call_id)
);
ALTER TABLE call_recordings ADD COLUMN IF NOT EXISTS sip_call_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS call_recordings_code ON call_recordings (code);
CREATE INDEX IF NOT EXISTS call_recordings_created ON call_recordings (created_at);
"""

# Hex only: the SMS sanitiser keeps letters, digits and a few marks, and an
# underscore would be rewritten to a space and break the link.
CODE_BYTES = 6  # 12 hex characters: an 8-character code is guessable enough to matter.


@dataclass(frozen=True)
class RecordingLink:
    tenant_id: str
    call_id: str
    code: str
    recording_id: str | None
    from_number: str | None
    to_number: str | None
    started_at: datetime | None
    ended_at: datetime | None
    expires_at: datetime
    deleted_at: datetime | None
    # The carrier's SIP Call-ID for this call, when it was captured. It is what
    # makes the recording lookup exact instead of a search by numbers and time.
    sip_call_id: str | None = None

    @property
    def usable(self) -> bool:
        return self.deleted_at is None and self.expires_at > datetime.now(UTC)


def _new_code() -> str:
    return token_hex(CODE_BYTES)


class InMemoryRecordingIndex:
    """Test and ephemeral-preview backend."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], RecordingLink] = {}

    async def initialize(self) -> None:
        return None

    async def ensure_link(
        self,
        tenant_id: str,
        call_id: str,
        *,
        recording_id: str | None = None,
        from_number: str | None = None,
        to_number: str | None = None,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
        sip_call_id: str | None = None,
        ttl_seconds: int = 86400,
    ) -> RecordingLink:
        existing = self._rows.get((tenant_id, call_id))
        if existing is not None and existing.expires_at > datetime.now(UTC):
            updated = RecordingLink(
                **{
                    **existing.__dict__,
                    "recording_id": recording_id or existing.recording_id,
                    "from_number": from_number or existing.from_number,
                    "to_number": to_number or existing.to_number,
                    "started_at": started_at or existing.started_at,
                    "ended_at": ended_at or existing.ended_at,
                    "sip_call_id": sip_call_id or existing.sip_call_id,
                }
            )
            self._rows[(tenant_id, call_id)] = updated
            return updated
        link = RecordingLink(
            tenant_id=tenant_id,
            call_id=call_id,
            code=_new_code(),
            recording_id=recording_id,
            from_number=from_number,
            to_number=to_number,
            started_at=started_at,
            ended_at=ended_at,
            sip_call_id=sip_call_id,
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
            deleted_at=None,
        )
        self._rows[(tenant_id, call_id)] = link
        return link

    async def by_code(self, code: str) -> RecordingLink | None:
        for link in self._rows.values():
            if link.code == code:
                return link
        return None

    async def set_recording_id(
        self, tenant_id: str, call_id: str, recording_id: str
    ) -> None:
        link = self._rows.get((tenant_id, call_id))
        if link is not None and link.recording_id != recording_id:
            self._rows[(tenant_id, call_id)] = RecordingLink(
                **{**link.__dict__, "recording_id": recording_id}
            )

    async def mark_deleted(self, recording_id: str) -> int:
        marked = 0
        for key, link in list(self._rows.items()):
            if link.recording_id == recording_id and link.deleted_at is None:
                self._rows[key] = RecordingLink(
                    **{**link.__dict__, "deleted_at": datetime.now(UTC)}
                )
                marked += 1
        return marked

    async def due_for_delete(self, cutoff: datetime) -> list[str]:
        seen: list[str] = []
        for link in self._rows.values():
            if (
                link.recording_id
                and link.deleted_at is None
                and link.expires_at < cutoff
                and link.recording_id not in seen
            ):
                seen.append(link.recording_id)
        return seen


class PostgresRecordingIndex:
    """Durable backend, one row per call."""

    def __init__(self, dsn: str, *, connect: Any = None) -> None:
        self._dsn = dsn
        self._connect = connect or psycopg.AsyncConnection.connect

    async def _connection(self):
        return await self._connect(
            self._dsn,
            connect_timeout=2,
            options="-c statement_timeout=1500 -c lock_timeout=1000",
        )

    async def initialize(self) -> None:
        async with await self._connection() as conn:
            await conn.execute(SCHEMA)

    @staticmethod
    def _row(row: tuple) -> RecordingLink:
        (
            tenant,
            call_id,
            code,
            recording_id,
            from_number,
            to_number,
            started_at,
            ended_at,
            expires_at,
            deleted_at,
            sip_call_id,
        ) = row
        return RecordingLink(
            tenant_id=tenant,
            call_id=call_id,
            code=code,
            recording_id=recording_id,
            from_number=from_number,
            to_number=to_number,
            started_at=started_at,
            ended_at=ended_at,
            expires_at=expires_at,
            deleted_at=deleted_at,
            sip_call_id=sip_call_id,
        )

    _COLUMNS = (
        "tenant,call_id,code,recording_id,from_number,to_number,"
        "started_at,ended_at,expires_at,deleted_at,sip_call_id"
    )

    async def ensure_link(
        self,
        tenant_id: str,
        call_id: str,
        *,
        recording_id: str | None = None,
        from_number: str | None = None,
        to_number: str | None = None,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
        sip_call_id: str | None = None,
        ttl_seconds: int = 86400,
    ) -> RecordingLink:
        expires = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
        async with await self._connection() as conn:
            cursor = await conn.execute(
                f"SELECT {self._COLUMNS} FROM call_recordings "
                "WHERE tenant=%s AND call_id=%s",
                (tenant_id, call_id),
            )
            row = await cursor.fetchone()
            if row is not None and row[8] > datetime.now(UTC):
                cursor = await conn.execute(
                    "UPDATE call_recordings SET "
                    "recording_id=COALESCE(%s,recording_id),"
                    "from_number=COALESCE(%s,from_number),"
                    "to_number=COALESCE(%s,to_number),"
                    "started_at=COALESCE(%s,started_at),"
                    "ended_at=COALESCE(%s,ended_at),"
                    "sip_call_id=COALESCE(%s,sip_call_id) "
                    f"WHERE tenant=%s AND call_id=%s RETURNING {self._COLUMNS}",
                    (
                        recording_id,
                        from_number,
                        to_number,
                        started_at,
                        ended_at,
                        sip_call_id,
                        tenant_id,
                        call_id,
                    ),
                )
            else:
                cursor = await conn.execute(
                    "INSERT INTO call_recordings "
                    "(tenant,call_id,code,recording_id,from_number,to_number,"
                    "started_at,ended_at,expires_at,sip_call_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (tenant,call_id) DO UPDATE SET "
                    "code=EXCLUDED.code,recording_id=EXCLUDED.recording_id,"
                    "from_number=EXCLUDED.from_number,to_number=EXCLUDED.to_number,"
                    "started_at=EXCLUDED.started_at,ended_at=EXCLUDED.ended_at,"
                    "sip_call_id=COALESCE(EXCLUDED.sip_call_id,call_recordings.sip_call_id),"
                    "expires_at=EXCLUDED.expires_at,deleted_at=NULL "
                    f"RETURNING {self._COLUMNS}",
                    (
                        tenant_id,
                        call_id,
                        _new_code(),
                        recording_id,
                        from_number,
                        to_number,
                        started_at,
                        ended_at,
                        expires,
                        sip_call_id,
                    ),
                )
            saved = await cursor.fetchone()
        if saved is None:
            raise RuntimeError("Recording link was not stored")
        return self._row(saved)

    async def by_code(self, code: str) -> RecordingLink | None:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                f"SELECT {self._COLUMNS} FROM call_recordings WHERE code=%s", (code,)
            )
            row = await cursor.fetchone()
        return self._row(row) if row is not None else None

    async def set_recording_id(
        self, tenant_id: str, call_id: str, recording_id: str
    ) -> None:
        async with await self._connection() as conn:
            await conn.execute(
                "UPDATE call_recordings SET recording_id=%s "
                "WHERE tenant=%s AND call_id=%s",
                (recording_id, tenant_id, call_id),
            )

    async def mark_deleted(self, recording_id: str) -> int:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "UPDATE call_recordings SET deleted_at=CURRENT_TIMESTAMP "
                "WHERE recording_id=%s AND deleted_at IS NULL RETURNING code",
                (recording_id,),
            )
            rows = await cursor.fetchall()
        return len(rows)

    async def due_for_delete(self, cutoff: datetime) -> list[str]:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT DISTINCT recording_id FROM call_recordings "
                "WHERE recording_id IS NOT NULL AND deleted_at IS NULL "
                "AND expires_at < %s LIMIT 200",
                (cutoff,),
            )
            rows = await cursor.fetchall()
        return [row[0] for row in rows if row[0]]


_INDEX: InMemoryRecordingIndex | PostgresRecordingIndex | None = None


def set_index(index: InMemoryRecordingIndex | PostgresRecordingIndex | None) -> None:
    global _INDEX
    _INDEX = index


def get_index() -> InMemoryRecordingIndex | PostgresRecordingIndex | None:
    return _INDEX


def index_for(settings) -> InMemoryRecordingIndex | PostgresRecordingIndex | None:
    """The process-wide index, built once from settings."""
    global _INDEX
    if _INDEX is not None:
        return _INDEX
    dsn = getattr(settings, "call_state_database_url", None)
    if dsn is not None:
        _INDEX = PostgresRecordingIndex(dsn.get_secret_value())
    return _INDEX


async def wait_ready(index, attempts: int = 3) -> bool:
    for _ in range(attempts):
        try:
            await index.initialize()
            return True
        except Exception:
            await asyncio.sleep(0.5)
    return False
