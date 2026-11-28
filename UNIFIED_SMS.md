# Unified SMS and shared contact memory

This branch adds a Python-native unified SMS layer to the existing FastAPI
receptionist. The standalone Node prototype remains outside this repository and
is not imported, required, or deployed by this app.

## What is built

- One tenant-scoped contact memory keyed by shop and phone number.
- Incoming voice calls load the matching contact's prior SMS/call facts and
  a bounded recent timeline, so the agent does not re-ask what SMS already
  collected. The caller's current words still win.
- Finished voice/browser calls and SMS messages write to the same contact
  timeline.
- Customer SMS intake asks one missing question at a time and reuses known
  voice-call facts instead of asking again.
- Every captured lead becomes a `pending_staff_review` request. The agent does
  not confirm a booking, dispatch a technician, place an order, or spend money.
- Owner messages are identified only by the provisioned owner number for the
  resolved shop. Customers cannot use owner controls.
- Owner controls: `summary today`, `pending`, `done REF`, `pause`, `resume`,
  and `draft text +15551234567: message` followed by `confirm CODE`.
- Duplicate inbound provider deliveries are ignored by event id.
- Emergency phrases such as gas smell or carbon monoxide get the safety script
  and an urgent staff-review request.
- A private test page at `/sms-test` shows a phone-style inbox and chat for
  the configured test customer and owner, alongside pending staff-review leads
  and shared timeline events. A signed webhook is mounted at
  `/webhooks/unified-sms`.

## Safety gates

All unified SMS features default off. The production path fails closed unless
Postgres is configured. An ephemeral in-memory store is allowed only for a
controlled preview with all of these true:

- `UNIFIED_SMS_ALLOW_EPHEMERAL=true`
- `UNIFIED_SMS_DRY_RUN=true`
- `UNIFIED_SMS_AUTO_REPLY=false`
- `UNIFIED_SMS_API_KEY` unset

The page requires `UNIFIED_SMS_VIEWER_TOKEN` and sets the token in an HttpOnly,
Secure, SameSite=Strict cookie after sign-in. The token is never accepted in a
URL. `UNIFIED_SMS_ALLOW_MOCK=true` enables local page messages only; those do
not call Telnyx or send a carrier SMS. The inbox defaults to the configured
test customer number; selecting the owner conversation runs owner commands
through the same local mock endpoint.

`UNIFIED_SMS_TEST_CUSTOMER_NUMBER` restricts the controlled test to one
customer number. Signed webhook messages from any other customer number are
acknowledged and ignored. Owner messages still match only the tenant's
provisioned `owner_sms.owner_number`.

Carrier auto-replies require `UNIFIED_SMS_AUTO_REPLY=true`, dry-run off, a
separate `UNIFIED_SMS_API_KEY`, a provisioned shop SMS number and durable
Postgres. Outbound sends use a durable claim before HTTP and do not retry an
uncertain outcome. No real SMS is part of the default test deploy.

## Retention and isolation

Unified contacts, events, staff requests, drafts and outbound claims are
deleted after `UNIFIED_SMS_RETENTION_DAYS` days (default 28). Retention runs at
startup and once per day. Every table and query is scoped by tenant id. The
tenant registry still rejects duplicate shop SMS numbers and shared messaging
profiles for enabled shops.

The test page is an internal operator console, not a client login. Per-client
owner access remains the password-protected `/client/{tenant_id}` routes from
`SHOP_FEATURES.md`; the legacy `/owner` token remains an internal all-shop
operator credential and must not be given to a client.

## Controlled free test configuration

For a free Render preview with no carrier sends and no real customer data:

```dotenv
WEBHOOK_ONLY=true
TENANTS_FILE=/etc/render/tenants.json
UNIFIED_SMS_ENABLED=true
UNIFIED_SMS_ALLOW_MOCK=true
UNIFIED_SMS_ALLOW_EPHEMERAL=true
UNIFIED_SMS_AUTO_REPLY=false
UNIFIED_SMS_DRY_RUN=true
UNIFIED_SMS_API_KEY=
UNIFIED_SMS_VIEWER_TOKEN=<long random token, shared only through the vault>
UNIFIED_SMS_TEST_CUSTOMER_NUMBER=+13179349201
UNIFIED_SMS_RETENTION_DAYS=28
```

The tenant file uses the existing `owner_sms` route for the shop SMS number and
owner number. For a unified-only ephemeral preview, set `owner_sms.enabled` to
true and `owner_sms.summaries`, `owner_sms.chat`, and
`owner_sms.allow_tone_changes` to false; this provides the two-number binding
without activating the legacy owner-SMS store requirement. Keep
`REALTIME_VOICE_API_KEY`, `OPENAI_WEBHOOK_SECRET`, `UNIFIED_SMS_PUBLIC_KEY`,
`OWNER_SMS_ENABLED`, and all live send gates unset or off for the preview. Do
not point a Telnyx messaging profile at the webhook until a separate real-SMS
test is approved.

## Tests

`tests/test_unified_sms.py` covers customer intake, SMS-to-voice memory
hydration, voice-to-SMS memory reuse, owner controls, drafts, idempotency,
tenant isolation, emergency handling, model-backed owner answers with a fake
model, persistence across agent instances, token protection, signed webhooks,
and the two-number restriction.
The wider suite remains the regression gate.
