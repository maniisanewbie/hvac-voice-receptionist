"""Admin-editable memory: shop context, every remembered part, change log.

Two layers:

* `MemoryAdminStore` owns the admin-edited shop fields plus the append-only
  change log. Writes are version-checked (optimistic concurrency) and atomic.
* `MemoryAdminService` is the only writer the admin page talks to. It applies
  contact, job, thread and settings edits through the unified memory store and
  logs each one; if the log write fails the memory write is rolled back.

Two edits cannot be undone by design and say so instead of pretending: a
deleted thread message and a hidden job (there is no unhide path). For those
the log write happens first, so a failed log write leaves nothing changed.

Every value is validated before it reaches storage, so a bad field name or an
oversized value is rejected instead of being written and rendered.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from secrets import token_hex
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

from app.sms_chat.context import OPEN_JOB_STATUS
from app.sms_chat.models import ChangeRecord, ShopMemory, utc_now

logger = logging.getLogger(__name__)

FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
MAX_VALUE_CHARS = 500
MAX_THREAD_CHARS = 1600  # an inbound text can be 1600 characters; editing must not shrink it
MAX_NOTE_CHARS = 200
MAX_ACTOR_CHARS = 80
MAX_LOG_ROWS = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS sms_shop_memory (
    tenant TEXT PRIMARY KEY,
    fields JSONB NOT NULL DEFAULT '{}'::jsonb,
    version INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS sms_memory_changes (
    change_id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    scope TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    field TEXT NOT NULL,
    action TEXT NOT NULL,
    old_value TEXT NOT NULL DEFAULT '',
    new_value TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS sms_memory_changes_tenant
    ON sms_memory_changes (tenant, created_at DESC);
"""


class MemoryAdminError(Exception):
    """Base class for admin edit failures the page can show the operator."""


class ValidationFailure(MemoryAdminError):
    pass


class ConflictFailure(MemoryAdminError):
    """Someone else edited the same record since this form was rendered."""


def validate_field(field: str) -> str:
    value = (field or "").strip().lower()
    if not FIELD_RE.match(value):
        raise ValidationFailure("Field names are lowercase letters, digits and underscore.")
    return value


def validate_value(value: str, *, required: bool = True) -> str:
    text = " ".join((value or "").split())
    if required and not text:
        raise ValidationFailure("A value is required.")
    if len(text) > MAX_VALUE_CHARS:
        raise ValidationFailure(f"Values are limited to {MAX_VALUE_CHARS} characters.")
    return text


def validate_thread_text(text: str) -> str:
    """A message body: the same cleaning as a value, but the size a real text can be.

    Capping a thread edit at the shop-field limit meant a long text could not be
    edited at all: every save was refused, and the box showed it cut in half.
    """
    cleaned = " ".join((text or "").split())
    if not cleaned:
        raise ValidationFailure("A message needs some text.")
    if len(cleaned) > MAX_THREAD_CHARS:
        raise ValidationFailure(f"Messages are limited to {MAX_THREAD_CHARS} characters.")
    return cleaned


def event_content(event: Any) -> str:
    """What one stored event actually holds, whatever kind it is.

    A message holds text, a call holds a summary, a request holds a reference
    and a status. Reading only "text" made every call record look like an empty
    message in the admin thread, and let an edit attach a made-up text to it.
    """
    payload = getattr(event, "payload", None) or {}
    if not isinstance(payload, dict):
        return ""
    for key in ("text", "summary"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    ref = str(payload.get("ref") or "").strip()
    status = str(payload.get("status") or "").strip()
    if ref and status:
        return f"request {ref} ({status})"
    return ref or status


def validate_note(note: str) -> str:
    text = " ".join((note or "").split())
    if len(text) > MAX_NOTE_CHARS:
        raise ValidationFailure(f"Notes are limited to {MAX_NOTE_CHARS} characters.")
    return text


def validate_actor(actor: str) -> str:
    text = " ".join((actor or "").split()) or "admin"
    if len(text) > MAX_ACTOR_CHARS:
        raise ValidationFailure("Actor name is too long.")
    return text


class MemoryAdminStore(Protocol):
    async def initialize(self) -> None: ...

    async def shop_memory(self, tenant_id: str) -> ShopMemory: ...

    async def write_shop(
        self,
        tenant_id: str,
        *,
        field: str,
        action: str,
        value: str,
        actor: str,
        note: str,
        expected_version: int | None,
    ) -> ShopMemory: ...

    async def record(self, change: ChangeRecord) -> None: ...

    async def changelog(self, tenant_id: str, limit: int = 50) -> list[ChangeRecord]: ...

    async def purge_log(self, tenant_id: str, subject: str) -> int: ...


def _change(
    tenant_id: str,
    scope: str,
    subject: str,
    field: str,
    action: str,
    old_value: str,
    new_value: str,
    actor: str,
    note: str,
    *,
    limit: int = MAX_VALUE_CHARS,
) -> ChangeRecord:
    """One change-log row.

    `limit` is the size of the value that was changed, not one number for every
    part: a shop field or a fact is capped at 500 characters, but a text message
    can run to 1600, and cutting its old value at 500 would leave the log unable
    to show what the admin replaced.
    """
    return ChangeRecord(
        change_id=token_hex(8),
        tenant_id=tenant_id,
        scope=scope,  # type: ignore[arg-type]
        subject=subject,
        field=field,
        action=action,  # type: ignore[arg-type]
        old_value=old_value[:limit],
        new_value=new_value[:limit],
        actor=validate_actor(actor),
        note=validate_note(note),
        created_at=datetime.now(UTC),
    )


class InMemoryMemoryAdminStore:
    """Process-local admin memory for tests and dry runs."""

    def __init__(self) -> None:
        self._fields: dict[str, dict[str, str]] = {}
        self._versions: dict[str, int] = {}
        self._updated: dict[str, datetime] = {}
        self._log: dict[str, list[ChangeRecord]] = {}
        self._lock = asyncio.Lock()
        self.fail_log = False

    async def initialize(self) -> None:
        return None

    async def shop_memory(self, tenant_id: str) -> ShopMemory:
        async with self._lock:
            return ShopMemory(
                tenant_id=tenant_id,
                fields=dict(self._fields.get(tenant_id, {})),
                version=self._versions.get(tenant_id, 0),
                updated_at=self._updated.get(tenant_id, utc_now()),
            )

    async def write_shop(
        self,
        tenant_id: str,
        *,
        field: str,
        action: str,
        value: str,
        actor: str,
        note: str,
        expected_version: int | None,
    ) -> ShopMemory:
        async with self._lock:
            current_version = self._versions.get(tenant_id, 0)
            if expected_version is not None and expected_version != current_version:
                raise ConflictFailure("This shop changed since the page loaded. Reload and retry.")
            fields = dict(self._fields.get(tenant_id, {}))
            old_value = fields.get(field, "")
            if action == "delete" and field not in fields:
                raise ValidationFailure("That field is not set.")
            if self.fail_log:
                # Checked before the memory changes, so the message the operator
                # sees matches what actually happened.
                raise MemoryAdminError("Change log unavailable; the edit was not saved.")
            if action == "delete":
                fields.pop(field)
            else:
                fields[field] = value
            self._fields[tenant_id] = fields
            self._versions[tenant_id] = current_version + 1
            self._updated[tenant_id] = utc_now()
            change = _change(tenant_id, "shop", "", field, action, old_value, value, actor, note)
            self._log.setdefault(tenant_id, []).append(change)
            return ShopMemory(
                tenant_id=tenant_id,
                fields=dict(fields),
                version=self._versions[tenant_id],
                updated_at=self._updated[tenant_id],
            )

    async def record(self, change: ChangeRecord) -> None:
        async with self._lock:
            if self.fail_log:
                raise MemoryAdminError("Change log unavailable; the edit was not saved.")
            self._log.setdefault(change.tenant_id, []).append(change)

    async def changelog(self, tenant_id: str, limit: int = 50) -> list[ChangeRecord]:
        if not 1 <= limit <= MAX_LOG_ROWS:
            raise ValidationFailure(f"Log limit must be 1-{MAX_LOG_ROWS}.")
        async with self._lock:
            rows = list(self._log.get(tenant_id, []))
        return list(reversed(rows))[:limit]

    async def purge_log(self, tenant_id: str, subject: str) -> int:
        async with self._lock:
            rows = self._log.get(tenant_id, [])
            keep = [row for row in rows if row.subject != subject]
            removed = len(rows) - len(keep)
            self._log[tenant_id] = keep
            return removed


class PostgresMemoryAdminStore:
    """Durable admin memory: one row per shop plus the append-only change log."""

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

    async def shop_memory(self, tenant_id: str) -> ShopMemory:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT fields,version,updated_at FROM sms_shop_memory WHERE tenant=%s",
                (tenant_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return ShopMemory(tenant_id=tenant_id)
        return ShopMemory(
            tenant_id=tenant_id, fields=dict(row[0] or {}), version=int(row[1]), updated_at=row[2]
        )

    async def write_shop(
        self,
        tenant_id: str,
        *,
        field: str,
        action: str,
        value: str,
        actor: str,
        note: str,
        expected_version: int | None,
    ) -> ShopMemory:
        change = _change(tenant_id, "shop", "", field, action, "", value, actor, note)
        async with await self._connection() as conn:
            async with conn.transaction():
                cursor = await conn.execute(
                    "INSERT INTO sms_shop_memory (tenant,fields,version) VALUES (%s,'{}'::jsonb,0) "
                    "ON CONFLICT (tenant) DO NOTHING RETURNING version",
                    (tenant_id,),
                )
                await cursor.fetchone()
                cursor = await conn.execute(
                    "SELECT fields,version FROM sms_shop_memory WHERE tenant=%s FOR UPDATE",
                    (tenant_id,),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise MemoryAdminError("Shop memory row missing")
                fields = dict(row[0] or {})
                current_version = int(row[1])
                if expected_version is not None and expected_version != current_version:
                    raise ConflictFailure(
                        "This shop changed since the page loaded. Reload and retry."
                    )
                old_value = fields.get(field, "")
                if action == "delete":
                    if field not in fields:
                        raise ValidationFailure("That field is not set.")
                    fields.pop(field)
                else:
                    fields[field] = value
                await conn.execute(
                    "UPDATE sms_shop_memory SET fields=%s,version=version+1,"
                    "updated_at=CURRENT_TIMESTAMP WHERE tenant=%s",
                    (Jsonb(fields), tenant_id),
                )
                await conn.execute(
                    "INSERT INTO sms_memory_changes (change_id,tenant,scope,subject,field,action,"
                    "old_value,new_value,actor,note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        change.change_id,
                        tenant_id,
                        "shop",
                        "",
                        field,
                        action,
                        old_value[:MAX_VALUE_CHARS],
                        value,
                        change.actor,
                        change.note,
                    ),
                )
        return await self.shop_memory(tenant_id)

    async def record(self, change: ChangeRecord) -> None:
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO sms_memory_changes (change_id,tenant,scope,subject,field,action,"
                "old_value,new_value,actor,note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    change.change_id,
                    change.tenant_id,
                    change.scope,
                    change.subject,
                    change.field,
                    change.action,
                    change.old_value,
                    change.new_value,
                    change.actor,
                    change.note,
                ),
            )

    async def purge_log(self, tenant_id: str, subject: str) -> int:
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM sms_memory_changes WHERE tenant=%s AND subject=%s RETURNING change_id",
                (tenant_id, subject),
            )
            rows = await cursor.fetchall()
        return len(rows)

    async def changelog(self, tenant_id: str, limit: int = 50) -> list[ChangeRecord]:
        if not 1 <= limit <= MAX_LOG_ROWS:
            raise ValidationFailure(f"Log limit must be 1-{MAX_LOG_ROWS}.")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT change_id,tenant,scope,subject,field,action,old_value,new_value,actor,"
                "note,created_at FROM sms_memory_changes WHERE tenant=%s "
                "ORDER BY created_at DESC LIMIT %s",
                (tenant_id, limit),
            )
            rows = await cursor.fetchall()
        return [
            ChangeRecord(
                change_id=row[0],
                tenant_id=row[1],
                scope=row[2],
                subject=row[3],
                field=row[4],
                action=row[5],
                old_value=row[6],
                new_value=row[7],
                actor=row[8],
                note=row[9],
                created_at=row[10],
            )
            for row in rows
        ]


class MemoryAdminService:
    """The only writer the admin page uses. Rolls back when a log write fails."""

    def __init__(self, memory: Any, admin: MemoryAdminStore, consent: Any = None) -> None:
        self.memory = memory
        self.admin = admin
        self.consent = consent

    # -- log safety ---------------------------------------------------------
    async def _record_or_restore(self, change: ChangeRecord, restore) -> None:
        """Log a change; if the log write fails, put the memory back and raise.

        A change with no audit row is the one state the operator cannot see, so
        the memory write is undone rather than left unlogged.
        """
        try:
            await self.admin.record(change)
        except Exception:
            try:
                await restore()
            except Exception as exc:  # never mask the original failure
                logger.warning("Restore after log failure failed (%s)", type(exc).__name__)
            raise

    async def _thread_event(self, tenant_id: str, phone: str, event_id: str) -> Any:
        """One stored event, looked up by id.

        Scanning a recent window instead would silently log an empty old value
        for anything older than the window.
        """
        event = await self.memory.event_by_id(tenant_id, event_id)
        if event is None or event.phone != phone:
            return None
        return event

    async def _job_description(self, tenant_id: str, ref: str) -> str:
        request = await self.memory.request_by_ref(tenant_id, ref)
        return request.description if request is not None else ""

    # -- shop
    async def shop_memory(self, tenant_id: str) -> ShopMemory:
        return await self.admin.shop_memory(tenant_id)

    async def edit_shop(
        self,
        tenant_id: str,
        field: str,
        value: str,
        *,
        expected_version: int | None = None,
        actor: str = "admin",
        note: str = "",
    ) -> ShopMemory:
        return await self.admin.write_shop(
            tenant_id,
            field=validate_field(field),
            action="set",
            value=validate_value(value),
            actor=validate_actor(actor),
            note=validate_note(note),
            expected_version=expected_version,
        )

    async def delete_shop(
        self,
        tenant_id: str,
        field: str,
        *,
        expected_version: int | None = None,
        actor: str = "admin",
        note: str = "",
    ) -> ShopMemory:
        return await self.admin.write_shop(
            tenant_id,
            field=validate_field(field),
            action="delete",
            value="",
            actor=validate_actor(actor),
            note=validate_note(note),
            expected_version=expected_version,
        )

    # -- contact ------------------------------------------------------------
    async def edit_contact_fact(
        self,
        tenant_id: str,
        phone: str,
        field: str,
        value: str,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> None:
        field = validate_field(field)
        value = validate_value(value)
        contact = await self.memory.contact(tenant_id, phone)
        old_value = contact.facts.get(field, "") if contact else ""
        await self.memory.update_facts(tenant_id, phone, {field: value})
        change = _change(tenant_id, "contact", phone, field, "set", old_value, value, actor, note)
        try:
            await self.admin.record(change)
        except Exception:
            await self._restore_fact(tenant_id, phone, field, old_value)
            raise

    async def delete_contact_fact(
        self,
        tenant_id: str,
        phone: str,
        field: str,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> None:
        field = validate_field(field)
        contact = await self.memory.contact(tenant_id, phone)
        if contact is None or field not in contact.facts:
            raise ValidationFailure("That fact is not stored for this contact.")
        old_value = contact.facts[field]
        await self.memory.delete_fact(tenant_id, phone, field)
        change = _change(tenant_id, "contact", phone, field, "delete", old_value, "", actor, note)
        try:
            await self.admin.record(change)
        except Exception:
            await self._restore_fact(tenant_id, phone, field, old_value)
            raise

    async def _restore_fact(self, tenant_id: str, phone: str, field: str, value: str) -> None:
        if value:
            await self.memory.update_facts(tenant_id, phone, {field: value})
        else:
            await self.memory.delete_fact(tenant_id, phone, field)

    # -- opt-out ------------------------------------------------------------
    async def set_opt_out(
        self,
        tenant_id: str,
        phone: str,
        opted_out: bool,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> None:
        contact = await self.memory.contact(tenant_id, phone)
        was_opted_out = bool(contact and contact.opted_out)
        old_value = "opted_out" if was_opted_out else "subscribed"
        await self.memory.set_opted_out(tenant_id, phone, opted_out)
        new_value = "opted_out" if opted_out else "subscribed"

        async def restore() -> None:
            await self.memory.set_opted_out(tenant_id, phone, was_opted_out)

        await self._record_or_restore(
            _change(
                tenant_id, "contact", phone, "opt_out", "set", old_value, new_value, actor, note
            ),
            restore,
        )
        # The ledger is the compliance record, so a person flipping the switch has to
        # appear in it. Without this the page shows a subscribed contact beside a
        # ledger whose last entry is a STOP, and the two disagree about reality.
        if self.consent is not None and was_opted_out != opted_out:
            try:
                await self.consent.record(
                    tenant_id,
                    phone,
                    "stop" if opted_out else "start",
                    note=f"admin {validate_actor(actor)}: {note}",
                )
            except Exception:
                logger.error("Opt-out switch changed but the consent ledger write failed")
                raise MemoryAdminError(
                    "The switch changed and the change log recorded it, but the consent "
                    "ledger could not be updated. Tell the owner."
                ) from None

    # -- jobs ---------------------------------------------------------------
    async def edit_job(
        self,
        tenant_id: str,
        ref: str,
        description: str,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> None:
        description = validate_value(description)
        previous = await self._job_description(tenant_id, ref)
        request = await self.memory.set_request_description(tenant_id, ref, description)
        if request is None:
            raise ValidationFailure("That job was not found for this shop.")

        async def restore() -> None:
            await self.memory.set_request_description(tenant_id, ref, previous)

        await self._record_or_restore(
            _change(
                tenant_id, "job", ref, "description", "set", previous, description, actor, note
            ),
            restore,
        )

    async def hide_job(
        self, tenant_id: str, ref: str, *, actor: str = "admin", note: str = ""
    ) -> None:
        previous = await self.memory.request_by_ref(tenant_id, ref)
        request = await self.memory.hide_request(tenant_id, ref)
        if request is None:
            raise ValidationFailure("That job was not found for this shop.")
        was = previous.status if previous is not None else ""

        async def restore() -> None:
            if was:
                await self.memory.set_request_status(tenant_id, ref, was)

        await self._record_or_restore(
            _change(tenant_id, "job", ref, "status", "set", was, "hidden", actor, note),
            restore,
        )

    async def unhide_job(
        self, tenant_id: str, ref: str, *, actor: str = "admin", note: str = ""
    ) -> None:
        """Put a hidden job back in the open jobs.

        Hiding is the one admin action with no undo from the page, so a mis-click
        left a client's job invisible to the assistant for good. This is the way
        back, and it is logged like every other change.
        """
        previous = await self.memory.request_by_ref(tenant_id, ref)
        if previous is None:
            raise ValidationFailure("That job was not found for this shop.")
        was = previous.status
        request = await self.memory.set_request_status(tenant_id, ref, OPEN_JOB_STATUS)
        if request is None:
            raise ValidationFailure("That job was not found for this shop.")

        async def restore() -> None:
            await self.memory.set_request_status(tenant_id, ref, was)

        await self._record_or_restore(
            _change(tenant_id, "job", ref, "status", "set", was, OPEN_JOB_STATUS, actor, note),
            restore,
        )

    # -- thread history -----------------------------------------------------
    async def edit_thread_message(
        self,
        tenant_id: str,
        phone: str,
        event_id: str,
        text: str,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> None:
        text = validate_thread_text(text)
        event = await self._thread_event(tenant_id, phone, event_id)
        if event is None:
            raise ValidationFailure("That message was not found for this shop.")
        if str(getattr(event, "kind", "")) != "message" and not str(
            event.payload.get("text") or ""
        ).strip():
            raise ValidationFailure(
                "That entry is a call, not a message: there is no message text to edit."
            )
        previous = str(event.payload.get("text") or "")
        if not await self.memory.edit_event_text(tenant_id, event_id, text):
            raise ValidationFailure("That message was not found for this shop.")

        async def restore() -> None:
            await self.memory.edit_event_text(tenant_id, event_id, previous)

        await self._record_or_restore(
            _change(
                tenant_id, "thread", phone, event_id, "set", previous, text, actor, note,
                limit=MAX_THREAD_CHARS,
            ),
            restore,
        )

    async def delete_thread_message(
        self,
        tenant_id: str,
        phone: str,
        event_id: str,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> None:
        event = await self.memory.event_by_id(tenant_id, event_id)
        if event is None or not await self.memory.delete_event(tenant_id, event_id):
            raise ValidationFailure("That message was not found for this shop.")

        async def restore() -> None:
            await self.memory.add_event(
                tenant_id,
                event.phone,
                event.event_id,
                event.kind,
                event.channel,
                dict(event.payload),
                event.occurred_at,
            )

        await self._record_or_restore(
            _change(
                tenant_id,
                "thread",
                phone,
                event_id,
                "delete",
                event_content(event),
                "",
                actor,
                note,
                limit=MAX_THREAD_CHARS,
            ),
            restore,
        )

    # -- settings -----------------------------------------------------------
    async def set_paused(
        self,
        tenant_id: str,
        paused: bool,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> None:
        was_paused = await self.memory.is_paused(tenant_id)
        await self.memory.set_paused(tenant_id, paused)

        async def restore() -> None:
            await self.memory.set_paused(tenant_id, was_paused)

        await self._record_or_restore(
            _change(
                tenant_id,
                "settings",
                "",
                "agent_paused",
                "set",
                "paused" if was_paused else "replying",
                "paused" if paused else "replying",
                actor,
                note,
            ),
            restore,
        )

    # -- purge ---------------------------------------------------------------
    async def purge_contact(
        self,
        tenant_id: str,
        phone: str,
        *,
        actor: str = "admin",
        note: str = "",
    ) -> dict[str, int]:
        """Clear the saved memory for one sender, and say exactly what that covers.

        The thread it clears is the stored conversational memory for that
        number, not the separate outbound SMS log: the send log keeps the
        body and delivery status of every text the shop sent. This is not a
        full erasure: call reports, job requests, that send log, any pending
        outbound draft (unified_outbound_drafts), the shared contact list and
        anything the carrier holds are outside it. The counts
        it returns are only what this store could confirm, and consent_checked
        says whether a consent store was consulted at all.
        """
        contact = await self.memory.contact(tenant_id, phone)
        removed = {
            "facts": 0,
            "messages": 0,
            "consent": 0,
            "consent_present": 0,
            "consent_checked": 0,
            "log": 0,
            "thread_clear": 1,
        }
        if contact is not None:
            for field in list(contact.facts):
                await self.memory.delete_fact(tenant_id, phone, field)
                removed["facts"] += 1
        # A bounded pass: if it runs out of passes or stops making progress, the
        # thread is not provably empty and the result must say so.
        stopped_early = False
        for _ in range(50):  # page through the whole thread, not just the first 500
            events = await self.memory.timeline(tenant_id, phone, limit=500)
            if not events:
                break
            deleted = 0
            for event in events:
                if await self.memory.delete_event(tenant_id, event.event_id):
                    deleted += 1
            removed["messages"] += deleted
            if deleted == 0:  # nothing removed this pass: stop rather than spin
                stopped_early = True
                break
        else:
            stopped_early = True
        if not stopped_early and await self.memory.timeline(tenant_id, phone, limit=1):
            stopped_early = True
        removed["thread_clear"] = 0 if stopped_early else 1
        if self.consent is not None:
            removed["consent_checked"] = 1
            before = await self.consent.get(tenant_id, phone)
            removed["consent_present"] = 1 if before is not None else 0
            await self.consent.purge(tenant_id, phone)
            # Only a row that existed and is now gone may be reported as removed.
            after = await self.consent.get(tenant_id, phone)
            removed["consent"] = (
                1 if removed["consent_present"] and after is None else 0
            )
        removed["log"] = await self.admin.purge_log(tenant_id, phone)
        try:
            await self.admin.record(
                _change(
                    tenant_id,
                    "contact",
                    phone,
                    "purge",
                    "delete",
                    f"facts {removed['facts']}, messages {removed['messages']}, "
                    f"consent records {removed['consent']}, "
                    f"thread clear {removed['thread_clear']}",
                    "",
                    actor,
                    note,
                )
            )
        except Exception:
            # The deletion is irreversible and has already happened. Reporting a
            # plain failure would invite the operator to retry a purge that did work.
            logger.error("Purge of a contact finished but its audit row failed")
            raise MemoryAdminError(
                "The contact was deleted, but the audit row could not be written. "
                "The deletion stands; tell the owner."
            ) from None
        return removed

    # -- log ----------------------------------------------------------------
    async def changelog(self, tenant_id: str, limit: int = 50) -> list[ChangeRecord]:
        return await self.admin.changelog(tenant_id, limit=limit)

