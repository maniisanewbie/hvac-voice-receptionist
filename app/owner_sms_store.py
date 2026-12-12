"""Durable owner-SMS inbox, one-attempt outbox and bounded settings proposals."""

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta

from psycopg.types.json import Jsonb

from app.agent.state import PostgresCallStateStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_sms_inbox (
 tenant TEXT NOT NULL, message_id TEXT NOT NULL, event_id TEXT NOT NULL,
 binding TEXT NOT NULL, sender TEXT NOT NULL, destination TEXT NOT NULL, body TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued', created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY (tenant,message_id), UNIQUE(event_id));
CREATE TABLE IF NOT EXISTS owner_sms_outbound (
 tenant TEXT NOT NULL, message_key TEXT NOT NULL, binding TEXT NOT NULL,
 body TEXT NOT NULL, parts INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'sending',
 provider_id TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY (tenant,message_key));
CREATE TABLE IF NOT EXISTS owner_sms_contacts (
 tenant TEXT NOT NULL, binding TEXT NOT NULL, subscribed BOOLEAN NOT NULL DEFAULT FALSE,
 last_call_id TEXT, pending_hash TEXT, pending JSONB, expires_at TIMESTAMPTZ, draft JSONB,
 consent_at TIMESTAMPTZ, draft_updated_at TIMESTAMPTZ,
 PRIMARY KEY (tenant,binding));
CREATE TABLE IF NOT EXISTS owner_sms_settings (
 tenant TEXT PRIMARY KEY, tone TEXT, revision INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS owner_sms_model_attempts (
 tenant TEXT NOT NULL, message_id TEXT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (tenant,message_id));
CREATE TABLE IF NOT EXISTS owner_sms_requests (
 tenant TEXT NOT NULL, id TEXT NOT NULL, details JSONB NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending_staff', revision INTEGER NOT NULL DEFAULT 0,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (tenant,id));
ALTER TABLE owner_sms_contacts ALTER COLUMN subscribed SET DEFAULT FALSE;
ALTER TABLE owner_sms_contacts ADD COLUMN IF NOT EXISTS draft_updated_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS owner_sms_requests_recent ON owner_sms_requests (tenant,created_at);
CREATE INDEX IF NOT EXISTS owner_sms_budget_recent ON owner_sms_outbound (tenant,created_at);
CREATE INDEX IF NOT EXISTS owner_sms_inference_recent
 ON owner_sms_model_attempts (tenant,created_at);
CREATE INDEX IF NOT EXISTS owner_sms_queue ON owner_sms_inbox (created_at)
 WHERE status='queued';
"""


def literal_search(value):
    return "%" + value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"


def binding_for(tenant):
    route = tenant.owner_sms
    raw = f"{tenant.id}:{route.number}:{route.owner_number}:{route.messaging_profile_id}"
    return hashlib.sha256(raw.encode()).hexdigest()


class OwnerSmsStore(PostgresCallStateStore):
    async def initialize(self):
        async with await self._connection() as conn:
            await conn.execute(SCHEMA)

    async def enqueue(self, tenant, message_id, event_id, sender, destination, body):
        async with await self._connection() as conn:
            result = await conn.execute(
                "INSERT INTO owner_sms_inbox "
                "(tenant,message_id,event_id,binding,sender,destination,body) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING message_id",
                (tenant.id, message_id, event_id, binding_for(tenant), sender, destination, body),
            )
            return await result.fetchone() is not None

    async def claim_inbound(self):
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "WITH next AS (SELECT tenant,message_id FROM owner_sms_inbox "
                "WHERE status='queued' ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) "
                "UPDATE owner_sms_inbox i SET status='processing' FROM next n "
                "WHERE i.tenant=n.tenant AND i.message_id=n.message_id "
                "RETURNING i.tenant,i.message_id,i.binding,i.body,i.created_at"
            )
            return await cursor.fetchone()

    async def finish_inbound(self, tenant, message_id, status):
        async with await self._connection() as conn:
            await conn.execute(
                "UPDATE owner_sms_inbox SET status=%s WHERE tenant=%s AND message_id=%s",
                (status, tenant, message_id),
            )

    async def contact(self, tenant):
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT subscribed,last_call_id FROM owner_sms_contacts "
                "WHERE tenant=%s AND binding=%s",
                (tenant.id, binding_for(tenant)),
            )
            row = await cursor.fetchone()
            return row if row else (False, None)

    async def subscribe(self, tenant, subscribed):
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO owner_sms_contacts (tenant,binding,subscribed) VALUES (%s,%s,%s) "
                "ON CONFLICT (tenant,binding) DO UPDATE SET subscribed=EXCLUDED.subscribed, "
                "pending=NULL,pending_hash=NULL,expires_at=NULL,draft=NULL,draft_updated_at=NULL",
                (tenant.id, binding_for(tenant), subscribed),
            )

    async def remember(self, tenant, call_id):
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO owner_sms_contacts (tenant,binding,last_call_id) VALUES (%s,%s,%s) "
                "ON CONFLICT (tenant,binding) DO UPDATE SET last_call_id=EXCLUDED.last_call_id",
                (tenant.id, binding_for(tenant), call_id),
            )

    async def claim_outbound(self, tenant, key, body, parts):
        """One transaction serializes all of a shop's claims and UTC-day budget."""
        lock = int.from_bytes(hashlib.sha256(tenant.id.encode()).digest()[:8], signed=True)
        start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        async with await self._connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock,))
            existing = await conn.execute(
                "SELECT status,binding,body,parts FROM owner_sms_outbound "
                "WHERE tenant=%s AND message_key=%s",
                (tenant.id, key),
            )
            row = await existing.fetchone()
            if row:
                if row[1:] != (binding_for(tenant), body, parts):
                    return "held_configuration_changed"
                return row[0]
            contact = await conn.execute(
                "SELECT subscribed FROM owner_sms_contacts WHERE tenant=%s AND binding=%s",
                (tenant.id, binding_for(tenant)),
            )
            row = await contact.fetchone()
            if not row or not row[0]:
                return "opted_out" if row else "held_consent"
            usage = await conn.execute(
                "SELECT COALESCE(SUM(parts),0) FROM owner_sms_outbound "
                "WHERE tenant=%s AND created_at >= %s",
                (tenant.id, start),
            )
            used = (await usage.fetchone())[0]
            if used + parts > tenant.owner_sms.daily_outbound_parts:
                return "held_budget"
            await conn.execute(
                "INSERT INTO owner_sms_outbound (tenant,message_key,binding,body,parts) "
                "VALUES (%s,%s,%s,%s,%s)",
                (tenant.id, key, binding_for(tenant), body, parts),
            )
            return "claimed"

    async def outbound_body(self, tenant, key):
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT body FROM owner_sms_outbound "
                "WHERE tenant=%s AND message_key=%s AND binding=%s",
                (tenant.id, key, binding_for(tenant)),
            )
            row = await cursor.fetchone()
            return row[0] if row else None

    async def finish_outbound(self, tenant, key, status, provider_id=None):
        async with await self._connection() as conn:
            await conn.execute(
                "UPDATE owner_sms_outbound SET status=%s,provider_id=%s "
                "WHERE tenant=%s AND message_key=%s",
                (status, provider_id, tenant.id, key),
            )

    async def tone(self, tenant_id):
        async with await self._connection() as conn:
            result = await conn.execute(
                "SELECT tone,revision FROM owner_sms_settings WHERE tenant=%s",
                (tenant_id,),
            )
            row = await result.fetchone()
            return row if row else (None, 0)

    async def propose_tone(self, tenant, tone):
        _, revision = await self.tone(tenant.id)
        nonce = secrets.token_hex(6).upper()
        digest = hashlib.sha256(nonce.encode()).hexdigest()
        proposal = Jsonb({"tone": tone, "revision": revision})
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO owner_sms_contacts "
                "(tenant,binding,pending_hash,pending,expires_at) VALUES (%s,%s,%s,%s,%s) "
                "ON CONFLICT (tenant,binding) DO UPDATE SET pending_hash=EXCLUDED.pending_hash, "
                "pending=EXCLUDED.pending,expires_at=EXCLUDED.expires_at",
                (
                    tenant.id,
                    binding_for(tenant),
                    digest,
                    proposal,
                    datetime.now(UTC) + timedelta(minutes=10),
                ),
            )
        return nonce

    async def confirm_tone(self, tenant, nonce):
        if not tenant.owner_sms.allow_tone_changes:
            return False
        async with await self._connection() as conn:
            result = await conn.execute(
                "SELECT pending,pending_hash,expires_at FROM owner_sms_contacts "
                "WHERE tenant=%s AND binding=%s FOR UPDATE",
                (tenant.id, binding_for(tenant)),
            )
            row = await result.fetchone()
            if not row or not row[0] or not row[2] or row[2] <= datetime.now(UTC):
                return False
            if not secrets.compare_digest(
                row[1], hashlib.sha256(nonce.upper().encode()).hexdigest()
            ):
                return False
            proposal = row[0] if isinstance(row[0], dict) else json.loads(row[0])
            if proposal.get("tone") not in {"calm", "friendly", "formal", "concise"}:
                return False
            await conn.execute(
                "INSERT INTO owner_sms_settings (tenant) VALUES (%s) ON CONFLICT DO NOTHING",
                (tenant.id,),
            )
            result = await conn.execute(
                "UPDATE owner_sms_settings SET tone=%s,revision=revision+1 "
                "WHERE tenant=%s AND revision=%s RETURNING revision",
                (proposal["tone"], tenant.id, proposal.get("revision")),
            )
            changed = await result.fetchone() is not None
            await conn.execute(
                "UPDATE owner_sms_contacts SET pending=NULL,pending_hash=NULL,expires_at=NULL "
                "WHERE tenant=%s AND binding=%s",
                (tenant.id, binding_for(tenant)),
            )
            return changed

    async def claim_inference(self, tenant, message_id):
        lock = int.from_bytes(hashlib.sha256(tenant.id.encode()).digest()[:8], signed=True)
        start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        async with await self._connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock,))
            row = await conn.execute(
                "SELECT count(*) FROM owner_sms_model_attempts "
                "WHERE tenant=%s AND created_at >= %s",
                (tenant.id, start),
            )
            if (await row.fetchone())[0] >= tenant.owner_sms.daily_model_requests:
                return False
            row = await conn.execute(
                "INSERT INTO owner_sms_model_attempts (tenant,message_id) VALUES (%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING message_id",
                (tenant.id, message_id),
            )
            return await row.fetchone() is not None

    async def calls(self, tenant, start, end, urgency=None, search=None):
        where = (
            "r.tenant=%s AND r.payload->>'tenant_id'=%s "
            "AND (r.payload->>'ended_at')::timestamptz >= %s "
            "AND (r.payload->>'ended_at')::timestamptz < %s"
        )
        params = [tenant.id, tenant.id, start, end]
        if urgency:
            where += " AND r.payload->'intake'->>'urgency' = ANY(%s)"
            params.append(["urgent", "emergency"] if urgency == "urgent" else [urgency])
        if search:
            where += (
                " AND concat_ws(' ',r.payload->'intake'->>'caller_name',"
                "r.payload->'intake'->>'callback_phone',r.payload->>'caller_number',"
                "r.payload->'intake'->>'service_address',"
                "r.payload->'intake'->>'issue_summary') ILIKE %s"
            )
            params.append(literal_search(search))
        async with await self._connection() as conn:
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cursor = await conn.execute(
                "SELECT count(*) FROM call_reports r WHERE " + where, params
            )
            count = (await cursor.fetchone())[0]
            cursor = await conn.execute(
                "SELECT r.payload FROM call_reports r WHERE "
                + where
                + " ORDER BY (r.payload->>'ended_at')::timestamptz DESC LIMIT 3",
                params,
            )
            return count, [row[0] for row in await cursor.fetchall()]

    async def call_detail(self, tenant, reference=None, call_id=None, *, start=None, end=None):
        where = "tenant=%s AND payload->>'tenant_id'=%s"
        params = [tenant.id, tenant.id]
        if start is not None and end is not None:
            where += (
                " AND (payload->>'ended_at')::timestamptz >= %s"
                " AND (payload->>'ended_at')::timestamptz < %s"
            )
            params.extend([start, end])
        if reference:
            where += " AND left(encode(sha256(convert_to(call_id,'UTF8')),'hex'),8)=%s"
            params.append(reference.lower())
        elif call_id:
            where += " AND call_id=%s"
            params.append(call_id)
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT payload FROM call_reports WHERE "
                + where
                + " ORDER BY (payload->>'ended_at')::timestamptz DESC LIMIT 2",
                params,
            )
            rows = await cursor.fetchall()
            if reference and len(rows) != 1:
                return None
            return rows[0][0] if rows else None

    async def draft(self, tenant):
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT draft FROM owner_sms_contacts WHERE tenant=%s AND binding=%s "
                "AND draft_updated_at >= CURRENT_TIMESTAMP - INTERVAL '28 days'",
                (tenant.id, binding_for(tenant)),
            )
            row = await cursor.fetchone()
            return row[0] if row and row[0] else {}

    async def save_draft(self, tenant, draft):
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO owner_sms_contacts (tenant,binding,draft,draft_updated_at) "
                "VALUES (%s,%s,%s,CURRENT_TIMESTAMP) "
                "ON CONFLICT (tenant,binding) DO UPDATE SET draft=EXCLUDED.draft,"
                "draft_updated_at=EXCLUDED.draft_updated_at,"
                "pending=NULL,pending_hash=NULL,expires_at=NULL",
                (tenant.id, binding_for(tenant), Jsonb(draft)),
            )

    async def propose_request(self, tenant, details):
        nonce = secrets.token_hex(6).upper()
        async with await self._connection() as conn:
            await conn.execute(
                "INSERT INTO owner_sms_contacts "
                "(tenant,binding,pending_hash,pending,expires_at) VALUES (%s,%s,%s,%s,%s) "
                "ON CONFLICT (tenant,binding) DO UPDATE SET pending_hash=EXCLUDED.pending_hash,"
                "pending=EXCLUDED.pending,expires_at=EXCLUDED.expires_at",
                (
                    tenant.id,
                    binding_for(tenant),
                    hashlib.sha256(nonce.encode()).hexdigest(),
                    Jsonb({"kind": "request", "details": details}),
                    datetime.now(UTC) + timedelta(minutes=10),
                ),
            )
        return nonce

    async def confirm_request(self, tenant, nonce):
        from uuid import uuid4

        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT pending,pending_hash,expires_at FROM owner_sms_contacts "
                "WHERE tenant=%s AND binding=%s FOR UPDATE",
                (tenant.id, binding_for(tenant)),
            )
            row = await cursor.fetchone()
            if not row or not row[0] or not row[2] or row[2] <= datetime.now(UTC):
                return None
            if not secrets.compare_digest(
                row[1], hashlib.sha256(nonce.upper().encode()).hexdigest()
            ):
                return None
            proposal = row[0]
            if proposal.get("kind") != "request":
                return None
            identity = uuid4().hex
            await conn.execute(
                "INSERT INTO owner_sms_requests (tenant,id,details) VALUES (%s,%s,%s)",
                (tenant.id, identity, Jsonb(proposal["details"])),
            )
            await conn.execute(
                "UPDATE owner_sms_contacts SET draft=NULL,pending=NULL,"
                "pending_hash=NULL,expires_at=NULL WHERE tenant=%s AND binding=%s",
                (tenant.id, binding_for(tenant)),
            )
            return identity[:8]

    async def requests(self, tenant, start, end, search=None, *, limit=5):
        if not 1 <= limit <= 50:
            raise ValueError("Request limit must be between 1 and 50")
        cte = (
            "WITH requests AS ("
            "SELECT id,details,status,created_at FROM owner_sms_requests WHERE tenant=%s "
            "UNION ALL SELECT left(encode(sha256(convert_to(call_id,'UTF8')),'hex'),8),"
            "jsonb_build_object('kind','call_booking_request','source','call',"
            "'contact_name',payload->'intake'->>'caller_name',"
            "'callback_phone',COALESCE(payload->'intake'->>'callback_phone',"
            "payload->>'caller_number'),"
            "'service_address',payload->'intake'->>'service_address',"
            "'description',payload->'intake'->>'issue_summary',"
            "'preferred_window',payload->'intake'->'appointment'->>'preferred_window'),"
            "CASE WHEN payload->'intake'->'appointment'->>'status'='confirmed' THEN "
            "CASE WHEN NULLIF(payload->'intake'->'appointment'->>'calendar_ref','') "
            "= payload->>'appointment_calendar_ref' THEN 'confirmed_in_stored_record' "
            "ELSE 'unknown' END ELSE payload->'intake'->'appointment'->>'status' END,"
            "(payload->>'ended_at')::timestamptz FROM call_reports "
            "WHERE tenant=%s AND payload->>'tenant_id'=%s "
            "AND payload->'intake'->'appointment'->>'status' <> 'not_submitted') "
        )
        where = "created_at >= %s AND created_at < %s"
        params = [tenant.id, tenant.id, tenant.id, start, end]
        if search:
            where += (
                " AND concat_ws(' ',details->>'contact_name',details->>'callback_phone',"
                "details->>'service_address',details->>'description') ILIKE %s"
            )
            params.append(literal_search(search))
        async with await self._connection() as conn:
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cursor = await conn.execute(
                cte + "SELECT count(*) FROM requests WHERE " + where, params
            )
            count = (await cursor.fetchone())[0]
            cursor = await conn.execute(
                cte + "SELECT id,details || jsonb_build_object('recorded_at',created_at),status "
                "FROM requests WHERE " + where + " ORDER BY created_at DESC,id LIMIT %s",
                [*params, limit],
            )
            return count, await cursor.fetchall()

    async def owner_requests(self, tenant, *, limit=50):
        """Only the owner-texted requests, for the one job list the admin page shows."""
        if not 1 <= limit <= 50:
            raise ValueError("Request limit must be between 1 and 50")
        async with await self._connection() as conn:
            cursor = await conn.execute(
                "SELECT id,details,status,created_at FROM owner_sms_requests WHERE tenant=%s "
                "ORDER BY created_at DESC,id LIMIT %s",
                (tenant.id, limit),
            )
            return await cursor.fetchall()

    async def consent(
        self, tenant, message_id, event_id, subscribed, occurred_at, *, queue_ack=False
    ):
        async with await self._connection() as conn:
            inserted = await conn.execute(
                "INSERT INTO owner_sms_inbox "
                "(tenant,message_id,event_id,binding,sender,destination,body,status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,'consent') "
                "ON CONFLICT DO NOTHING RETURNING message_id",
                (
                    tenant.id,
                    message_id,
                    event_id,
                    binding_for(tenant),
                    tenant.owner_sms.owner_number,
                    tenant.owner_sms.sms_number,
                    "START" if subscribed else "STOP",
                ),
            )
            if await inserted.fetchone() is None:
                return False
            changed = await conn.execute(
                "INSERT INTO owner_sms_contacts (tenant,binding,subscribed,consent_at) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT (tenant,binding) DO UPDATE SET "
                "subscribed=EXCLUDED.subscribed,consent_at=EXCLUDED.consent_at,"
                "pending=NULL,pending_hash=NULL,expires_at=NULL,draft=NULL "
                "WHERE owner_sms_contacts.consent_at IS NULL "
                "OR owner_sms_contacts.consent_at < EXCLUDED.consent_at "
                "OR (owner_sms_contacts.consent_at=EXCLUDED.consent_at "
                "AND EXCLUDED.subscribed=FALSE) RETURNING subscribed",
                (tenant.id, binding_for(tenant), subscribed, occurred_at),
            )
            updated = await changed.fetchone() is not None
            if updated and subscribed and queue_ack:
                await conn.execute(
                    "INSERT INTO owner_sms_inbox "
                    "(tenant,message_id,event_id,binding,sender,destination,body) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'HELP') ON CONFLICT DO NOTHING",
                    (
                        tenant.id,
                        message_id + ":ack",
                        event_id + ":ack",
                        binding_for(tenant),
                        tenant.owner_sms.owner_number,
                        tenant.owner_sms.sms_number,
                    ),
                )
            return updated
