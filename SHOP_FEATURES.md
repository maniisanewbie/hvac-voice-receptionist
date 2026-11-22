# Shop workflows, coverage, owner alerts and client access

These features are code-ready, not live-service certification. Keep the service suspended until an explicit test-window approval. Calendar behavior is unchanged by this work.

## Shop-specific workflow

Each tenant's `business` block accepts:

- `services`: up to 30 nonempty service descriptions, at most 200 characters each.
- `tone`: a short voice preference, at most 300 characters.
- `custom_script`: reception wording/workflow notes, at most 4,000 characters.
- `intake_questions`: up to 30 ordered questions. Each has a unique `key`, a `question`, an optional `required` flag (default true), and optional exact `choices`.

The agent is instructed to ask required shop questions one at a time after urgent safety advice, record corrections, and respect explicit refusals/later requests. Tools reject unknown keys, invalid choices and oversized answers. Answers and deferrals survive the existing call-state storage and appear in the report/dashboard. Script and tone settings do not grant permission to quote prices, diagnose hazards, invent availability or claim an unconfirmed booking. Prompt instructions are not a proof of real-model compliance; adversarial and ordinary live conversation checks are still needed.

```json
{
  "services": ["Furnace repair", "Heat-pump maintenance"],
  "tone": "Calm, direct and friendly",
  "custom_script": "For repair calls, ask which equipment needs service before optional details.",
  "intake_questions": [
    {"key": "division", "question": "Is this heating or cooling?", "choices": ["heating", "cooling"]},
    {"key": "customer_type", "question": "Have we helped you before?", "required": false}
  ]
}
```

Single-shop equivalents are `BUSINESS_SERVICES`, `BUSINESS_TONE`, `BUSINESS_CUSTOM_SCRIPT`, and `BUSINESS_INTAKE_QUESTIONS`. Lists/objects use JSON in environment settings.

## Coverage and routing

A tenant's `coverage.mode` is `always` (default), `after_hours` or `disabled`. This is an admission rule, not a job that switches the server on/off. In-progress calls are not ended merely because a business-hours boundary passes.

```json
{
  "mode": "after_hours",
  "business_hours": {
    "0": [{"start": "08:00", "end": "17:00"}],
    "1": [{"start": "08:00", "end": "17:00"}],
    "2": [{"start": "08:00", "end": "17:00"}],
    "3": [{"start": "08:00", "end": "17:00"}],
    "4": [{"start": "08:00", "end": "17:00"}]
  },
  "closed_dates": ["2026-12-25"],
  "rejection_code": 480
}
```

Weekdays are Monday=0 through Sunday=6. Hours use the shop's IANA timezone, with start included and end excluded. An end earlier than its start is an overnight business shift. Missing weekdays mean closed. `closed_dates` means the business is closed all day, so after-hours AI coverage applies all day. Equal start/end or an empty after-hours schedule is invalid. DST conversion uses the configured timezone. The existing free tests exercise both occurrences of the repeated fall-back hour.

Phone calls outside coverage receive SIP 480 (or configured 486) before the application accepts a paid voice session. The browser voice endpoint also rejects before session creation. This does not guarantee zero carrier charges. Configure and test the carrier/PBX's business-hours ring group, failover or voicemail separately; rejecting SIP is not itself a transfer to the shop. Existing per-number tenant routing, transfer target and concurrency controls still apply. Single-shop coverage uses `BUSINESS_COVERAGE` JSON.

## Emergency owner SMS, disabled by default

The emergency tool starts the alert attempt during the call, rather than waiting for the call-end report. It is a secondary notification, never a substitute for immediate safety advice, emergency services or a staffed dispatch process.

**Do not enable real sends without explicit owner approval of recipients, sending identity, message scope and current costs.** No messaging credential or real recipient is included in the examples. The code needs all of these before a live attempt:

1. Global `EMERGENCY_SMS_ENABLED=true` and `EMERGENCY_SMS_DRY_RUN=false`.
2. The selected tenant's `emergency_alerts.enabled=true` with a canonical E.164 `default_to`.
3. A separate `EMERGENCY_SMS_API_KEY` plus `EMERGENCY_SMS_FROM`. An optional `EMERGENCY_SMS_MESSAGING_PROFILE_ID` can select the approved messaging profile.
4. Working Postgres call-state storage and the `emergency_alerts` table, initialized at normal application startup.

Defaults are globally disabled and dry-run, with every tenant route disabled. Voice and loopback keys are never reused for SMS. A missing recipient, messaging key, sender or durable store holds the send. Dry-run never opens an HTTP connection.

Tenant routing shape, with synthetic example numbers only:

```json
{
  "enabled": false,
  "default_to": "+15555550199",
  "division_field": "division",
  "by_division": {"heating": "+15555550198", "cooling": "+15555550197"}
}
```

Only a configured division name selects a recipient; caller-supplied phone numbers cannot set the destination. Unknown divisions use the configured default. Single-shop routing uses `BUSINESS_EMERGENCY_ALERTS` JSON. This is primary-by-division routing, not acknowledged, timed or multi-person escalation.

The SMS contains a bounded business name, emergency reason, an explicitly unverified callback number and a short call reference. It is restricted to a single 160-character GSM-7-compatible text segment. Sender registration, recipient consent, jurisdictional requirements, actual provider segmentation and current message/carrier charges must still be checked before activation.

### Duplicate and failure behavior

A tenant+call database claim commits before the outbound request. There is at most one application attempt per call, even across repeated tools, concurrent requests, process rebuilds or changed recipients. It sends an idempotency key as a second guard, but does not rely on provider idempotency. There are no automatic retries, redirects or fallback paid channels.

- `disabled` / `dry_run`: no live attempt.
- `held_configuration` / `held_storage`: no live attempt.
- `sending`: a durable claim exists; its final outcome may be unknown after interruption.
- `accepted`: the provider returned an acceptance ID, not delivery or a human read.
- `failed`: an explicit client-error response was received.
- `unknown`: timeout, redirect, server error or an unusable response. Do not assume the text failed, and do not automatically retry.

A crash between the claim and the request can lose the alert. This deliberately favors no duplicate spend over guaranteed delivery. A staff member must inspect uncertain cases and approve any separate retry. The HTTP attempt is capped at three seconds; storage operations also use the configured call-state timeout. Provider delivery receipts and acknowledgement escalation are not implemented.

Provider API references used for this implementation:
- https://developers.telnyx.com/api-reference/messages/send-a-message
- https://developers.telnyx.com/docs/messaging/messages/send-message

## Per-client login

The client portal uses `/client/{tenant_id}/login`, `/client/{tenant_id}`, `/client/{tenant_id}/reports` and a POST sign-out action. Each tenant gets its own password hash and tenant-bound session. The legacy `/owner` token remains an internal all-tenant operator credential. **Never give that token to a client.** Client sessions cannot authenticate the operator page or another tenant's page.

To prepare a password hash locally:

```sh
uv run python -m app.owner_auth
```

The command asks twice without echoing the password, then prints only a salted scrypt hash. Store the hash as the tenant's `dashboard_password_hash` in a private tenant configuration, or use `BUSINESS_DASHBOARD_PASSWORD_HASH` for the implicit `default` tenant. Never commit a real password, session token, client hash configuration or messaging credential. Provision real credentials through the approved secret-sharing process, not chat. No actual client account was provisioned by this change.

Passwords are 12 to 256 characters. Hashes use scrypt N=16384, r=8, p=1, random 16-byte salts and constant-time comparison. Plaintext credential configuration is rejected. Login requests have bounded bodies, origin checks, eight attempts per tenant/IP per five minutes and at most four concurrent password hashes per process. Put the app behind HTTPS and a trusted proxy with its own abuse controls. Verify forwarded scheme/IP settings before production: the application checks the request origin and always marks cookies Secure, HttpOnly and SameSite=Strict.

Sessions last one hour and revoke on sign-out, password rotation, tenant disable/removal, process restart or expiry. A successful tenant-configuration reload invalidates all client sessions, even if a disabled shop is then re-enabled with the same password. A failed reload keeps the previous configuration and session generation. Sessions are process-local and capped; use the existing single-worker setup. Multiple workers need shared session/rate-limit storage before rollout. There is no self-service password-reset email, user-management UI or multi-user role system.

Database report queries filter both row ownership and report payload ownership before applying the limit. A local-JSONL fallback filters by tenant before rendering and does not expose foreign or corrupt-record counts. Database errors return 503 rather than silently switching to stale local data. HTML escapes captured caller text. The client page shows only that tenant's call reports, not the operator's separate pending-request queue.

## Free validation and remaining checks

The automated suite uses synthetic callers, fake voice/model/calendar adapters, mocked SMS HTTP responses and a disposable local Postgres instance. No live SMS, paid dial or hosted service activation is part of these tests. The optional database-stop test requires `LOCAL_TEST_PG_CTL` and `LOCAL_TEST_PG_DATA`, plus `LOCAL_TEST_POSTGRES_DSN` pointing to the disposable server on `127.0.0.1:55432`. Never aim that harness at a shared database. Run it serially, not with parallel pytest workers.

Still required before client rollout: a deployed-host/proxy HTTPS client-login smoke check, carrier fallback verification, approved voice/script listening tests, approved controlled live model calls, and separately approved messaging setup and delivery checks. The deployment image has not been verified by the latest local Docker attempt because the container runtime failed while unpacking its base image, before the app build.

Rollback is configuration-first: leave both SMS gates at their safe defaults, switch a tenant's coverage to `disabled` if needed, and remove its client password hash to stop new access and invalidate sessions. The new alert table is additive. Reverting code does not require dropping call/report data. Do not resume the hosted service as part of rollback without approval.
