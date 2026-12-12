# voice-ai-agent

Owner summaries, simple owner-SMS questions/requests, rolling 28-day shop context,
and isolated client request review are documented in [OWNER_SMS_DESIGN.md](OWNER_SMS_DESIGN.md).
They reuse this app and its stored reports. SMS/model sends remain off by default;
confirmed SMS requests still need staff action, not calendar/vendor fulfillment.
Unified customer/owner SMS, shared voice/SMS contact memory, pending staff-review
leads, and the token-gated test console are documented in
[UNIFIED_SMS.md](UNIFIED_SMS.md). They are off, dry-run and mock-disabled by
default; the separate Node prototype is not part of this repo.

A realtime voice AI receptionist for HVAC companies. Callers talk to an OpenAI
GPT-Live voice model; a PydanticAI agent (OpenAI `gpt-5.4-mini`) does the
reasoning, triage, and call intake. Two channels:

- **Browser** — the built-in web UI at `GET /` relays audio over WebSocket.
- **Phone** — direct SIP: the carrier (e.g. Telnyx) sends calls over TLS/SRTP
  straight to OpenAI; this app answers via signed webhooks and steers the call
  over a sideband connection. Call audio never passes through this server.

Multi-tenant: each tenant is one HVAC company with its own business profile,
phone numbers, transfer target, and (optionally) OpenAI credentials.

Shop-specific scripts/intake, after-hours admission, disabled-by-default emergency
SMS, and separate client logins are documented in [SHOP_FEATURES.md](SHOP_FEATURES.md).
That guide separates automated checks from the live checks still required. The
legacy `/owner` token is an internal all-shop operator credential, not a client login.

## Run locally

```bash
cp .env.example .env   # fill in keys
uv sync
uv run uvicorn app.main:app --reload
```

Then open http://localhost:8000 for the browser client.

## Check readiness before a phone call

For the prepared single-demo test, use [NEXT_TEST_CHECKLIST.md](NEXT_TEST_CHECKLIST.md).
It includes the free configuration check, required durable-storage startup, marked
pending test events, inactive greeting selection, and deploy/stop/rollback steps.
A push or a passing local check is not approval to deploy or dial.

Run from the project directory:

```bash
uv run python -m app.preflight
uv run python -m app.preflight --auth
uv run python -m app.preflight --live
```

The first command validates local phone configuration and reports missing
keys/secrets without printing their values. It also states the three settings that
decide what a caller actually gets, so they cannot be missed before a deploy: whether
call recording is on, whether outbound texting is on, and whether the prompts are in
`product` or `demo` mode. `--auth` adds a free
`GET /v1/models` check per enabled tenant's OpenAI key, catching expired or
revoked keys (reported as `failed:<status>:<code>`), plus `reasoning_access`:
that the reasoning model is available to `REALTIME_VOICE_API_KEY`. The optional `--live` command
runs the same checks and makes
small billable requests: it verifies that the receptionist records a fictional
caller's name and problem, then correctly updates the name on a second turn.
It also checks GPT-Live's greeting transcript and non-silent PCM output. It feeds continuous silent input
audio because Live needs an active audio stream even before the caller speaks.
Use `--tenant <id>` to select a tenant for live checks. Exit status is 1 when
configuration or a requested provider check fails. Provider checks can pass
while phone configuration still fails because the webhook secret is missing.
Authentication/model checks have a 15-second deadline each. If the selected
tenant's key or reasoning-model access fails, `--live` skips billable probes;
fix the reported failure and rerun. A `401 invalid_api_key` requires replacing
`REALTIME_VOICE_API_KEY` (or the selected tenant's key) with a valid key from the
same OpenAI project as the SIP destination and webhook.

`GET /health` is a liveness check that also reports `build`: the short commit the
image was built from, baked in by the build (`BUILD_COMMIT`). It is `null` on a source
checkout and on any image built without it, so a missing value means "not recorded",
never a guessed commit. `GET /ready` returns 200 with
`status=configured` only when the phone service is running and every enabled
tenant has the required keys and webhook secret; otherwise 503. It exposes no
tenant details and checks configuration only, not carrier routing or API access.

For a first phone test, run `--live` successfully, then start a single worker
**without `--reload`**. Use phone-only mode when exposing the server publicly:

```bash
WEBHOOK_ONLY=true uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

Expose the server over public HTTPS. Then configure Telnyx and the OpenAI
webhook using the steps below, save the webhook signing secret as
`OPENAI_WEBHOOK_SECRET`, and restart the app. No Telnyx API key is required.
Update `BUSINESS_*` before testing the company greeting; set
`BUSINESS_TRANSFER_TARGET_URI` before testing transfer. Phone-only mode exposes
only `/webhooks/openai` and `/webhooks/openai/<tenant-id>`; use the CLI preflight
because `/ready` is intentionally unavailable in that mode.

An initial call should produce `Phone conversation ready`, a spoken greeting,
and agent replies. Test a second turn with a correction, caller hangup, silence
timeout, and a human transfer separately. Check both the webhook delivery and
the server logs: an HTTP `accepted` response acknowledges queued processing;
it does not prove that OpenAI accepted the call or that the caller heard audio.
The first test conversation can be: "My AC is not cooling. My name is Alex."
Then: "Correction: my name is Jordan." Confirm that the assistant uses the
corrected name. Carrier routing, SRTP audio, and project SIP entitlement still
need this real inbound call; a local test or primary-WebSocket probe cannot
certify those external parts.

## Environment variables

| Variable | Purpose |
|---|---|
| `OPENAI_REASONING_MODEL` | Default `gpt-5.4-mini` (uses `REALTIME_VOICE_API_KEY`). |
| `OPENAI_REASONING_EFFORT` | `none` (default)/`low`/`medium`/`high`/`xhigh`. |
| `REALTIME_VOICE_API_KEY` | Platform OpenAI key for voice, SIP call control, and reasoning. |
| `REALTIME_VOICE_MODEL` | Default `gpt-live-1`. |
| `REALTIME_VOICE_VOICE` | Default `gleam`, a built-in natural-source voice candidate. Explicit environment/tenant settings override it; prerecorded greetings are unchanged. Not yet listening-tested. |
| `REALTIME_VOICE_IDLE_TIMEOUT_SECONDS` | End idle calls (default 30, 0 disables). |
| `OPENAI_WEBHOOK_SECRET` | Standard-Webhooks secret for `live.transport.incoming`. |
| `TENANTS_FILE` | Path to a tenants JSON file (multi-tenant mode). |
| `TENANTS_RELOAD_INTERVAL_SECONDS` | Poll interval for hot-reloading `TENANTS_FILE` (default 5, 0 disables). |
| `WEBHOOK_ONLY` | Disables browser voice, `/ws/voice`, health and API docs. Signed voice/SMS webhooks and gated dashboard/login routes remain mounted. |
| `DEFAULT_TENANT_ID` | Default tenant id (file mode, or renames the legacy tenant). |
| `BUSINESS_TRANSFER_TARGET_URI` | Legacy-mode transfer target (`tel:+E164`/`sip:`/`sips:`). |
| `PHONE_MAX_CALL_SECONDS` | Hard cap per phone call (default 1800, 0 disables). |
| `PHONE_WRAP_UP_SECONDS` | In the last window before the call cap, the assistant gets one wrap-up instruction to recap and say goodbye (default 45, 0 disables). The cap is never extended. |
| `PHONE_MAX_CONCURRENT_CALLS` | Platform-wide cap on concurrent phone calls across all tenants (default 0 = unlimited). |
| `PHONE_MIN_VIABLE_CALL_SECONDS` | A configured call cap below this floor is rejected SIP 486 before accept (default 20). |
| `CALL_REPORT_PATH` | Append one JSON line per finished call (intake + outcome) to this file. Contains caller PII; unset disables reporting. |
| `WORK_CALENDAR_PATH` | Local JSONL queue for pending appointment requests (the stand-in work calendar). |
| `GOOGLE_CALENDAR_ID` | Platform-level Google Calendar for pending appointment requests (per-tenant `calendar` blocks override). |
| `GOOGLE_SERVICE_ACCOUNT_JSON` / `GOOGLE_SERVICE_ACCOUNT_FILE` | Service-account key, as pasted JSON or a file path. Exactly one is required with `GOOGLE_CALENDAR_ID`. |
| `OWNER_DASHBOARD_TOKEN` | Shared read-only token for `GET /owner`. Unset disables the page entirely (404). |
| `CALL_LOG_PATH` | JSONL log of ended calls the owner dashboard reads (default `reports/call_log.jsonl`). Contains caller PII. |
| `UNIFIED_SMS_ENABLED` / `UNIFIED_SMS_ALLOW_MOCK` | Unified SMS/shared-memory feature and local mock-page messages. Both default off. |
| `UNIFIED_SMS_ALLOW_EPHEMERAL` | Allows in-memory preview storage only with dry-run on, auto-reply off and no SMS API key. |
| `UNIFIED_SMS_AUTO_REPLY` / `UNIFIED_SMS_DRY_RUN` / `UNIFIED_SMS_API_KEY` | Customer SMS carrier replies. Auto-reply and dry-run default safe; live sends need a separate SMS key and Postgres. |
| `UNIFIED_SMS_PUBLIC_KEY` | Telnyx Ed25519 webhook public key for `/webhooks/unified-sms`; unset leaves the webhook disabled. |
| `UNIFIED_SMS_VIEWER_TOKEN` | Private `/sms-test` console token, entered through its login form. |
| `UNIFIED_SMS_TEST_CUSTOMER_NUMBER` / `UNIFIED_SMS_RETENTION_DAYS` | Optional one-customer test restriction; memory retention defaults to 28 days. |
| `BUSINESS_NAME` / `BUSINESS_ASSISTANT_NAME` / `BUSINESS_SERVICE_AREA` / `BUSINESS_HOURS` / `BUSINESS_TIMEZONE` | Single-tenant business profile. |

## Tenancy

**Single tenant (default):** leave `TENANTS_FILE` unset; the `BUSINESS_*` env
vars define the one tenant (id `default`, or `DEFAULT_TENANT_ID`).

**Multi-tenant:** set `TENANTS_FILE=tenants.json` (gitignored — it may hold
per-tenant `openai_api_key`/`openai_webhook_secret`). Copy
`tenants.example.json` as a starting point. With several tenants and no
`DEFAULT_TENANT_ID` there is no fallback tenant; set one, or rely on dialed
numbers / per-tenant webhook URLs.

The file is hot-reloaded every `TENANTS_RELOAD_INTERVAL_SECONDS` (default 5 s;
`0` disables): adding, editing, or removing tenants takes effect without a
restart. An invalid or unreadable file is logged and the previous
configuration keeps running; calls already in progress always finish with the
tenant config they started with. In multi-tenant mode the browser channel
(`GET /` and `/ws/voice`) is disabled — only webhooks and health routes are
served. `PHONE_MAX_CONCURRENT_CALLS` optionally caps total concurrent calls
across all tenants (per-tenant `max_concurrent_calls` still applies).
Per-tenant `reporting` and `calendar` blocks override the platform-level
`CALL_REPORT_PATH` / `WORK_CALENDAR_PATH` so each company can have its own
report file and appointment queue.

## OpenAI project setup (required for phone calls)

First, confirm GPT-Live SIP support is enabled for your OpenAI project. Then:

1. In the OpenAI dashboard, create a webhook endpoint subscribed to
   `live.transport.incoming`, pointing at
   `https://<host>/webhooks/openai` — or `https://<host>/webhooks/openai/<tenant-id>`
   for per-tenant routing. Set `OPENAI_WEBHOOK_SECRET` to its signing secret.
   (The deprecated `live.call.incoming` event is also handled.)
2. The API key (`REALTIME_VOICE_API_KEY` or the tenant's `openai_api_key`), the
   webhook, and the SIP trunk must all belong to the **same OpenAI project**,
   or accepts fail with `session_id_not_found`.

## Telnyx portal setup (per the Telnyx GPT-Live guide)

1. Create an **FQDN SIP connection**: FQDN `sip.api.openai.com`, port `5061`,
   DNS record type **A**, transport **TLS**, **SRTP Mandatory**, codecs
   **Opus, PCMU, PCMA**.
2. Assign your phone number to the connection and set the number's
   **Translated Number** to your OpenAI project id (`proj_...`).

   Together these make Telnyx send the call to the OpenAI-facing destination
   `sip:proj_ID@sip.api.openai.com:5061;transport=tls`.

### Routing modes

- **Mode A (recommended for multi-tenant):** one OpenAI project per tenant,
  each with its own webhook pointing at `/webhooks/openai/<tenant-id>` and the
  tenant's own `openai_api_key`/`openai_webhook_secret` in `tenants.json`.
- **Mode B:** one shared project and `/webhooks/openai`. Because the
  Translated Number replaces the dialed number, `To` usually carries
  `proj_...`, so dialed-number routing only works when the carrier also sends
  `P-Called-Party-ID`; otherwise calls land on `DEFAULT_TENANT_ID`. A call on
  this shared route that resolves to a tenant with its own
  `openai_webhook_secret` (Mode A tenant) is rejected with SIP 404 — that
  tenant's calls only arrive via its own `/webhooks/openai/<tenant-id>`
  webhook.

The browser client picks the tenant from the page URL: `/?tenant=<id>`
(single-tenant mode only; the browser channel is disabled in file mode).

## Call reports and the work calendar

When a call ends (phone or browser), the finished intake — caller details,
issue, urgency, appointment request, transfer/message — is dispatched as a
`CallReport` to the tenant's reporting sink. Sinks: a local
JSONL file (`CALL_REPORT_PATH`, or a per-tenant `reporting` block:
`{"type": "jsonl", "path": "..."}`), email to the shop
(`REPORT_EMAIL_TO` + `SMTP_*`, or per-tenant `{"type": "email", "to": [...]}`;
the recipient can be a carrier email-to-SMS gateway address so the owner
gets a text), and an operator-owned webhook (`REPORT_WEBHOOK_URL`). An
email-to-SMS gateway address is recognised by its domain (`txt.att.net`,
`sms.cricketwireless.net`, ...), and it obeys the SMS switch: with
`SMS_OUTBOUND_ENABLED` off, a gateway recipient is held and Health names it.
A numeric local part on an ordinary domain (for example
`2025503595@student.annauniv.edu`) is a normal mailbox. Earlier builds assumed
any digits-only local part was a phone; that assumption is gone, so check any
address you used to rely on. JSONL
paths are relative to the server working directory. **Reporting is opt-in**: with nothing configured, no
report is produced — test calls are safe before you wire it. Report files
contain caller PII; `reports/` and `*.jsonl` are gitignored.

`request_appointment` submits a `PendingAppointmentRequest` to the tenant's
work calendar (`WORK_CALENDAR_PATH`, or per-tenant `calendar`:
`{"type": "local", "path": "..."}`). Booking is always a *request* marked
`pending_confirmation` — the agent never promises a time; staff confirm the
slot with the caller. The `local` calendar appends JSONL queue entries and
needs no external account. The `google` calendar (per-tenant
`{"type": "google", "calendar_id": "...", "service_account_file": "..."}`, or
the platform-level `GOOGLE_CALENDAR_ID` + service-account env vars) creates a
**tentative** event titled `PENDING:` on the contractor's own Google
Calendar, with the full intake in the description and the request/call ids in
private extended properties. Free-text windows like "tomorrow morning" map to
a timed block in the tenant's timezone; a window with no day becomes an
all-day `PENDING (UNSCHEDULED TIME):` entry today so staff see it and set the
real time. Requests also appear in the call report, and
`intake.appointment.calendar_ref` links the two (the Google event id when the
Google calendar handled it).

Google setup (free, no OAuth consent screen): create a Google Cloud service
account, enable the Calendar API, download its JSON key, and have the
contractor share their calendar with the service-account email using "Make
changes to events". A failed insert raises, so the request still lands in the
intake and end-of-call report instead of disappearing.

## Owner dashboard

`GET /owner` is a minimal read-only page for the business owner: per
tenant, pending appointment requests and recent calls (time, caller,
duration, end reason, intake summary, fields still missing for booking).
It renders on a phone and exposes no actions — staff confirm appointments
out of band.

Set `OWNER_DASHBOARD_TOKEN` to any long random string, then open
`https://<host>/owner/login` and paste the token into the form. On success
the server sets an HttpOnly + Secure + SameSite=Strict `owner_token`
cookie and redirects to `GET /owner`; the token never appears in the URL.
Non-browser clients can send `Authorization: Bearer <token>` instead.
Failed logins and unauthenticated requests get a generic 403; with the
token unset the routes return 404. The page reads the ended-call log at
`CALL_LOG_PATH` (default `reports/call_log.jsonl`, written on every call
end) and the appointment queue at `WORK_CALENDAR_PATH`, so history
survives restarts. Both files contain caller PII — protect the token and
keep the files private.

## Deploying

For the Docker image, the `.env` contract, going live (tunnel, Telnyx FQDN
connection, OpenAI webhook), cap knobs, and day-2 ops (volumes, logs, key
rotation), follow [`RUNBOOK.md`](RUNBOOK.md).

## Testing a deployment

For a first real phone call, follow the step-by-step runbook in
[`TEST_CALL.md`](TEST_CALL.md) (key check, server, tunnel, OpenAI webhook,
Telnyx, the call itself, and symptom-based troubleshooting).

- Expose the app over HTTPS for webhooks (e.g. `ngrok http 8000` or a cloud
  tunnel) and use that URL in the OpenAI webhook.
- Checklist: incoming call rings the receptionist; greeting says "the virtual
  assistant"; a full triage conversation works; a transfer reaches staff;
  a duplicate webhook delivery returns `duplicate`; a bad signature returns
  401; hanging up mid-call cleans up (log shows the call summary).

## Troubleshooting

- **`session_id_not_found` on accept:** the API key is in a different OpenAI
  project than the SIP trunk/webhook.
- **No webhook arrives:** wrong webhook URL/event type, or Telnyx isn't
  routing to `sip.api.openai.com`.
- **Call connects but no audio:** check TLS transport, SRTP Mandatory, and
  Opus/PCMU/PCMA codecs on the SIP connection.
- The Telnyx guide's tested configuration also sent the HTTP header
  `OpenAI-Alpha: quicksilver=v3` on the accept/sideband API requests;
  OpenAI's docs and SDK do not require it, so this app does not send it.

## Current limitations

- Appointments are pending requests for staff to confirm — there is no real
  availability checking or confirmed booking yet. The work calendar is a
  local JSONL queue or the contractor's Google Calendar (tentative `PENDING:`
  events); free/busy checking and confirmed booking remain open.
- Call reports go to a local JSONL file, email (SMTP; dry-run until
  credentials and REPORT_EMAIL_DRY_RUN=false), or an operator webhook (all
  opt-in). No CRM/Slack sinks yet. Report files and emails contain caller PII.
- Restarting the server (including `--reload`) hangs up active phone calls.
- Webhook dedupe, `max_concurrent_calls`, and `phone_max_concurrent_calls`
  are tracked per process — run a single worker for now.
- The browser channel is unauthenticated; `?tenant=` selects a tenant freely.
  It is disabled entirely in multi-tenant (`TENANTS_FILE`) mode.

## Call reliability behavior

- Duplicate delegation IDs are ignored across sideband reconnects as well as
  within one connection; transcript snapshots and reasoning turns are serialized,
  with bounded transcript size and pending work.
- The greeting is included in `session.input` at acceptance/startup, so it is
  available before sideband attachment. Attaching never sends another greeting.
- Response delivery has a timeout. Provider errors tied to an app response or
  instruction trigger recovery; unrelated Live errors remain nonterminal.
- A timeout/5xx during accept is treated as uncertain: the app tries attaching
  to the same session without sending another accept. A definite competing
  accept (`decision_already_made`) leaves the other handler's call alone.
- Initial sideband connections retry transient network/429/5xx failures up to
  three attempts within the 15-second startup deadline. A lost sideband is
  re-attached once, preserving intake, history, and delegation dedupe; the caller
  is asked to repeat an interrupted request. Failed recovery uses transfer/hangup
  fallback. Reconnection does not restart the overall call-duration limit.
- In the last `PHONE_WRAP_UP_SECONDS` before the duration cap, the assistant
  gets a single wrap-up instruction so it can recap next steps and say
  goodbye; the hard cap still ends the call on time.
- The end-of-call report lists `missing_for_booking` (required intake fields
  still empty when the call ended) and `appointment_calendar_ref` when an
  appointment request reached the work calendar.
- Sideband cleanup detaches the socket; REST call control owns hangup. Cleanup
  does not send `session.close` after a transfer request. A cancelled in-flight
  transfer has an unknown outcome and is never sent again.
- Shutdown drains phone calls before closing the voice and reasoning clients.

Implementation references: [OpenAI SIP](https://developers.openai.com/api/docs/guides/voice-sip),
[Live delegation](https://developers.openai.com/api/docs/guides/live-delegation),
[Live session lifecycle](https://developers.openai.com/api/docs/guides/live-conversations),
[Sideband controls](https://developers.openai.com/api/docs/guides/voice-server-controls),
[Telnyx SIP setup](https://developers.telnyx.com/docs/voice/sip-trunking/gpt-live-configuration-guide),
[FastAPI lifespan](https://fastapi.tiangolo.com/advanced/events/),
[FastAPI request streaming](https://fastapi.tiangolo.com/reference/request/),
[PydanticAI agents](https://ai.pydantic.dev/agents/), and
[Pydantic field constraints](https://docs.pydantic.dev/latest/concepts/fields/).

## Development

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
uvx pyright@1.1.408 --pythonpath .venv/bin/python app
```

The phone integration test exercises a signed HTTP webhook through the app's
real lifespan, SDK REST calls and an actual local sideband WebSocket. It covers
three tool-using turns including a correction, webhook-only mode, disconnect
and rejected-response recovery, replayed delegation dedupe, remote hangup, and
shutdown cleanup. Provider replies and the reasoning model are scripted; this
test does not call OpenAI or Telnyx.

See `AGENTS.md` for the architecture spec and project rules.

## Sales docs

Call kit, shop list and niche research: [docs/sales/](docs/sales/README.md).

## Prompt modes (product and demo)

One codebase, two system-prompt sets, chosen by `PROMPT_MODE` (default `product`).

- `product`: the real shop receptionist. Prompts are unchanged from before.
- `demo`: same agent, same safety, truthfulness and tool rules, plus a demo layer. It says once that this is a demo line and no technician will be sent, runs a normal intake for whatever scenario the caller plays, and explains the product only with the listed true facts. It greets live instead of playing the recorded product greeting.

Set it per deployment (an env var, no code change). An unknown value fails at startup. Tests: `tests/test_prompt_modes.py`.

Demo mode is not silent: it changes what a caller hears, so a deployment running it
logs a warning at startup and shows "Demo mode" on the admin Today page. A shop's real
line must run `PROMPT_MODE=product`; leaving it on `demo` means every caller is told
this is a demo line and asked to role-play a customer.
