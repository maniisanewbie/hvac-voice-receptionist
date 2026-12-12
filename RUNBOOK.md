# RUNBOOK — deploy the HVAC voice receptionist

Written for the shop owner's technical friend. This guide gets the app
running in Docker and connects a real phone number to it. No code changes
needed; everything is environment variables and portal settings.

## What you need first

- **Docker** on a machine that can stay on (a small VPS or a box in the
  office). Any recent version works.
- **A Telnyx number** with SIP trunking enabled for the business.
- **An OpenAI project API key** (`sk-proj-...`) with GPT-Live SIP access —
  the key, the webhook, and the SIP trunk must all live in the *same*
  OpenAI project or calls fail with `session_id_not_found`.
- A **public HTTPS URL** for the app (see "Going live" — a tunnel is fine
  for a pilot).

## Get the code and configure it

```bash
git clone <repo-url> hvac && cd hvac
cp .env.example .env
```

Open `.env` and fill in:

- `REALTIME_VOICE_API_KEY` — the OpenAI project key. **Required.**
- `OPENAI_WEBHOOK_SECRET` — created in "Going live" step 3; leave blank
  until then and phone calls will be rejected (which is what you want
  until the webhook exists).
- `BUSINESS_NAME`, `BUSINESS_SERVICE_AREA`, `BUSINESS_HOURS`,
  `BUSINESS_TIMEZONE` — what the receptionist tells callers.
- `BUSINESS_TRANSFER_TARGET_URI` — where "let me get a human" calls go,
  e.g. `tel:+15551234567`. Optional but recommended.
- `OWNER_DASHBOARD_TOKEN` — any long random string
  (`openssl rand -hex 24`). Enables the owner's `/owner` page.
- `WEBHOOK_ONLY=true` — recommended once live; it turns off the browser
  page and health routes so only the webhooks and `/owner` are exposed.

Every setting and its default is documented in `.env.example`; blanks keep
the defaults.

## Build and run

```bash
docker build -t hvac-receptionist .
docker run -d --name hvac --env-file .env -p 8000:8000 \
  -v hvac-data:/app/reports hvac-receptionist
```

Check that it came up:

```bash
curl http://localhost:8000/health          # {"status":"ok"}
docker logs hvac --tail 50
```

(`GET /health` is not registered when `WEBHOOK_ONLY=true` — check the logs
instead, or leave it off until the phone path works.)

Before going live, run the environment check inside the container — it
prints a plain-language list of what's missing or unwritable and exits
nonzero until it's clean:

```bash
docker run --rm --env-file .env hvac-receptionist python -m app.preflight --env
```

For a deeper check (OpenAI key auth, a billable voice probe) run the
fuller preflight — see `README.md` ("Check readiness"):

```bash
docker run --rm --env-file .env hvac-receptionist python -m app.preflight --auth
```

## Going live

1. **Public URL.** The OpenAI webhook must reach the app over HTTPS.
   For a pilot, a tunnel is fine:

   ```bash
   cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8000
   ```

   The URL changes on every tunnel restart — update the OpenAI webhook
   each time. (A looping `Unauthorized: Tunnel not found` in the logs
   means the quick tunnel expired; restart it.)

2. **Telnyx portal** (per the Telnyx GPT-Live guide linked in `README.md`):

   - Create an **FQDN SIP connection**: FQDN `sip.api.openai.com`, port
     `5061`, DNS record type **A**, transport **TLS**, **SRTP Mandatory**,
     codecs **Opus, PCMU, PCMA**.
   - Assign the business number to that connection and set the number's
     **Translated Number** to the OpenAI project id (`proj_...`).

   Call audio goes straight from Telnyx to OpenAI; this server only
   receives webhooks and steers the call.

3. **OpenAI dashboard**: create a webhook endpoint subscribed to
   `live.transport.incoming`, pointing at `https://<your-host>/webhooks/openai`.
   Copy its signing secret into `.env` as `OPENAI_WEBHOOK_SECRET` and
   restart the container (`docker restart hvac`).

   **Two or more shops on one deployment.** The Translated Number in step 2
   replaces the dialled number with the project id, so the project id is the
   only thing left that says whose phone rang. Each shop therefore needs one of:

   - its own OpenAI project, with `openai_project_id: "proj_..."` on the shop
     and its own webhook endpoint at `https://<host>/webhooks/openai/<shop-id>`; or
   - its number dialled straight through, so the DID arrives in `To` and
     `phone_numbers` resolves it; or
   - one shop marked `owns_shared_line: true` to answer calls that carry
     neither, which is right for a single-number deployment.

   A shop with none of those is refused when its call arrives (the log says
   "Cannot tell which shop"), rather than answered as another shop. The
   preflight check reports the same thing before you take a call.

4. **Test call.** Dial the number. Expected: the assistant answers, says
   it's a virtual assistant, asks one question at a time. Watch
   `docker logs hvac -f`. `TEST_CALL.md` has the detailed checklist and
   symptom table.

## Knobs worth knowing

- `PHONE_MAX_CALL_SECONDS` (default 1800): hard cap — the call is hung up
  at the cap, never extended.
- `PHONE_WRAP_UP_SECONDS` (default 45): in the last N seconds before the
  cap the assistant gets one wrap-up instruction so it can recap and say
  goodbye instead of being cut off mid-sentence. `0` disables.
- `PHONE_MIN_VIABLE_CALL_SECONDS` (default 20): if you set a cap below
  this floor, calls are rejected with SIP 486 *before* OpenAI accepts
  them, rather than being answered and immediately cut off.
- `PHONE_MAX_CONCURRENT_CALLS` (default 0 = unlimited): platform-wide
  concurrent-call ceiling; extra calls get a busy rejection.
- `OWNER_DASHBOARD_TOKEN`: enables `GET /owner`. On their phone the owner
  opens `https://<your-host>/owner/login`, pastes the token, and gets a
  read-only page of pending appointment requests and recent calls. The
  token never appears in the URL; unset, the page is a 404.

## Ops

- **Where the data lives.** All runtime state is JSONL files under
  `reports/` inside the container (mount `-v hvac-data:/app/reports` so it
  survives restarts):
  - `reports/call_log.jsonl` (`CALL_LOG_PATH`) — one line per ended call;
    feeds the dashboard.
  - `CALL_REPORT_PATH` / `WORK_CALENDAR_PATH` — per-call reports and the
    pending-appointment queue; opt-in, both contain caller PII. If you
    enable them, these two paths **MUST be set under `/app/reports`**
    (e.g. `CALL_REPORT_PATH=/app/reports/call_reports.jsonl`,
    `WORK_CALENDAR_PATH=/app/reports/work_calendar.jsonl`) so the files
    land in the `hvac-data` volume. Any other path is container-local and
    the data is lost on `docker rm` / recreation.
- **Tenants file in Docker.** `tenants.json` is dockerignored — it does
  not get baked into the image. To use multi-tenant mode, bind-mount it
  and point `TENANTS_FILE` at the mount, e.g. add
  `-v $PWD/tenants.json:/app/tenants.json:ro` to `docker run` and set
  `TENANTS_FILE=/app/tenants.json` in `.env`.
- **Reading them:** `docker exec hvac tail -f reports/call_log.jsonl`, or
  `docker cp hvac:/app/reports .` to pull them out. Each line is one JSON
  object — pipe through `jq` if you have it.
- **Logs:** `docker logs hvac -f`. Logs never contain keys, audio, or
  caller PII.
- **Restarting hangs up live calls** — restart during quiet hours.
- **Rotating keys:** edit `.env` (new `REALTIME_VOICE_API_KEY`,
  `OPENAI_WEBHOOK_SECRET`, or `OWNER_DASHBOARD_TOKEN`), then
  `docker restart hvac`. Webhook secrets must match the OpenAI webhook
  endpoint; rotate them together.
- **Updates:** `git pull && docker build -t hvac-receptionist . &&
  docker rm -f hvac` and re-run the `docker run` command above.

### Sending call reports to your own endpoint

Besides (or instead of) the JSONL report file, the app can POST each
finished call report as JSON to an HTTPS endpoint you run — no vendor is
involved, it's a plain signed HTTP POST.

- Set `REPORT_WEBHOOK_URL` to your endpoint. **Dry-run is on by
  default** (`REPORT_WEBHOOK_DRY_RUN=true`): the app logs the would-be
  POST (target, size, whether a signature is attached) and sends nothing.
  Use this to check the wiring first.
- To go live, set `REPORT_WEBHOOK_DRY_RUN=false` **and**
  `REPORT_WEBHOOK_SECRET` — live sends are refused without a secret.
  Every request carries `X-Report-Signature: sha256=<hex>`, an
  HMAC-SHA256 of the raw request body; verify it on your side with the
  same secret before trusting the payload.
- Only `https://` URLs on public hosts are allowed (loopback, private
  ranges, `localhost`/`.local`/`.internal` are refused).
  `REPORT_WEBHOOK_ALLOW_INSECURE_TARGETS=true` lifts that — for local
  testing only. Live sends resolve the host once and connect to the
  validated IP with SNI/Host preserved (DNS pinning), so DNS rebinding
  cannot redirect a validated host inward.
- One attempt plus one retry on network errors and 5xx, then it gives
  up quietly — a dead endpoint never breaks a call.
- Per-tenant `reporting` blocks in `tenants.json` take precedence over
  this platform setting.

## Housekeeping

- The repo currently carries a stray duplicate file at
  `app/api/routes/app/api/routes/dashboard.py`. Nothing imports it and it
  is dead weight; deleting it is deferred by owner policy — it's safe to
  remove in a later cleanup commit.

## Known pilot limits

- **Single instance only.** Webhook dedupe, concurrency caps, and the
  sideband reattach state are in-memory; run exactly one container.
- **Restart loses in-flight calls and unsaved state** (see Ops). The
  dashboard and appointment queue survive because they are read back
  from the JSONL files.
- **Greeting audibility is verified only in the fake-transport test
  suite**, not yet captured on a live call — listen for "the virtual
  assistant" on your first real call.
- **Appointments are requests, never bookings.** Staff confirm each
  pending request with the caller out of band.
- While a dropped sideband is being re-attached (up to ~3 s), call events
  can arrive late; the bounded retry then falls back to transfer/hang-up
  rather than leaving a dead call.


## Per-call memory

Set secret `CALL_STATE_DATABASE_URL` to a restricted Postgres connection string.
Startup creates the call_state table; every backend turn upserts structured
intake, including partial updates when a model fails. Database access is bounded
by CALL_STATE_TIMEOUT_SECONDS. Failures log a PII-free warning and leave the
active call's in-memory state intact, but persistence must not be claimed.
Without a DSN the app is explicitly ephemeral. No SQLite fallback is used.

Restore requires the same tenant and opaque provider session (or browser call
ID). Caller ID is not identity, and never joins records across calls. This is
structured call memory, not Mem0/pgvector or returning-customer recognition.
The process still needs a live voice session to continue a call. Model history
is not persisted. Set the retention policy before customer use; the store has
an explicit delete_older_than(days) operation, not an unapproved deletion timer.
Keep database backups restricted as caller PII.

Unknown, deferred and declined details are separate states. Deferred values
remain missing for booking but must not be repeatedly requested unless the
caller reopens them. Model compliance still needs an authorized voice test.

## Real calendar reservations (disabled by default)

`CALENDAR_SLOT_BOOKING_ENABLED=false` is the safe platform default. Tenant Google
calendar blocks can set `booking_rules` explicitly. Prototype defaults are 08:00
through 17:00, one-hour visits and two hours' notice, every day. These are NOT
verified shop operating rules. Confirm working days, holidays, capacity and rules
before enabling. The existing tentative request flow remains available.

Slot tools require offset-aware dates, fetch every calendar page (bounded),
exclude busy and all-day events, and require a previously offered caller-chosen
slot. Booking rechecks availability and uses deterministic Google event IDs for
safe retries after uncertain responses. One-process locks serialize our writes;
Google Calendar does not atomically lock against human/other-app edits between
our availability check and insert. This is a single-crew pilot, not a dispatcher.
An uncertain insert remains unknown until reconciled, never falsely confirmed.
No live calendar is written by tests. Tests use fake Google sessions.

## Summaries and report delivery

Final intake is written to Postgres and read back before model summary generation.
CALL_SUMMARY_ENABLED defaults false. With it true, the existing OpenAI Responses
backend uses configurable CALL_SUMMARY_MODEL (default gpt-6-luna). The model
orders exact stored facts, not unrestricted prose; every field/value must match
that snapshot. Unknown values stay unknown, and invalid output/timeouts use a
complete deterministic summary. Persistence failure never sends stale DB facts
to a model: it renders current in-memory facts and labels persistence_failed.
No additional vendor or API key is required. No model quality claims have been
validated with paid calls. GPT-5 nano is cheaper but deprecated; configurable
for evaluation, not the new default. Official pricing checked 2026-11-21:
https://developers.openai.com/api/docs/pricing . At 1,000 input/300 output
standard tokens, Luna is $0.00025 and nano $0.00017, not a fixed per-call fee.
Actual billable tokens (including reasoning) and retries can differ.

Reports are persisted before network delivery. report_outbox records per-sink
pending/sending/accepted/saved/failed/unknown/dry_run/disabled states. SMTP
accepted does not mean inbox delivery or that staff read it. Outbox failure
holds external sends. Explicit replay_report retries only pending/failed items
whose destination fingerprint still matches; uncertain and accepted sends are
never replayed automatically. A sending item after a crash requires manual
reconciliation. There is deliberately no automatic email replay at startup.
Store initialization and delivery must be verified on the selected host before
claiming real report delivery. Database retention applies to reports/outbox too;
no deletion timer has been authorized or enabled.

## Clean startup and future host migration (do not deploy without approval)

The normal image command is `python -m app.entrypoint`, one Uvicorn worker,
listening on PORT (default 8000). No source rewriting, app copy to /tmp, chdir,
or dynamic endpoint injection is needed. The previous runtime command's Telnyx
ack route and SIP store=true setting already exist in tracked code. The only
remaining adaptation was a mounted base64 greeting: point
PHONE_GREETING_FIXTURE_BASE64_FILE at that mounted secret file. It is bounded,
validated and decoded in memory; a broken clip falls back to the model greeting.
Tenant raw fixtures take precedence. Do not log or commit secret file contents.

`compose.yaml` is a future-host template, not a running deployment. Caddy handles
TLS and WebSocket upgrades for APP_DOMAIN. App/db/proxy have restart policies;
Postgres and Caddy have named persistent volumes. Before running: configure DNS,
private .env (chmod 600), APP_DOMAIN, POSTGRES_PASSWORD and the app's matching
CALL_STATE_DATABASE_URL (URL-encode password characters), initialize reports/
owned by uid 10001 if overriding the default named reports volume. Separately
mount any tenant/fixture secret files needed.
Do not publish the Postgres port. The app healthcheck is TCP liveness only so it
also works in webhook-only mode; it is not proof of configured phone service.
Use preflight and an authorized later integration test for readiness.

A local rootless Docker daemon was attempted in this environment. Base-image
extraction fails on subordinate UID/GID mapping before any application image can
be built. This is an environment restriction, not a successful Docker build.
Compose YAML and
entrypoint behavior were inspected and Python startup was tested, but the actual
container image/Compose deployment must be built and smoke-tested before moving
traffic. Live platform startup settings have NOT been changed. When approved,
remove the Render Docker command override only as part of the verified rollout,
not by resuming the old patched container.

## Server timing diagnostics (not voice latency)

Structured `call_timing` logs and each report's bounded `timing_samples` record
monotonic durations in milliseconds, with no transcript or caller identifiers.
Phases: transcript settle, state restore, backend reasoning/tools, state save,
calendar availability/reservation, commentary command and backend-to-commentary
command. The last phase starts AFTER transcript settling and includes durable
state work. It is not a sum of the other samples. Samples can overlap. A
commentary command is the command's completion, NOT first audio or proof that
the caller heard it. Hold commands share the commentary phase. Error samples
remain in aggregates and include timeouts/cancellation. Reattached interrupted
requests are separate attempts; never treat them as unique successful turns.
Only the latest 256 samples are kept per call; logs are needed for longer calls.

Offline inspection: `python -m app.latency_report /path/to/server.log` outputs
count, error count, p50 and nearest-rank p95 per phase. Small samples are not
performance evidence. Local fake-model tests verify clocks and phase wiring;
they do not establish production latency. No tuning of the 4-second hold,
watchdogs or caps is included here. State saving can add up to its configured
2.5-second bound to a turn and should be measured before rollout.

Future paid voice test gate: approved capped call only. Measure caller speech
end to first useful assistant audio using separate channels or synchronized
provider audio timestamps, plus these server phases. Include interrupted and
reconnected attempts and state/model/calendar failures. A mixed mono recording
or a quiet interval alone cannot establish turn latency. Tune one cause at a
time after a representative baseline, and retain truthful booking/error paths.


## Next-test gate and verified local contract

`python -m app.next_test --database --delivery local --booking request` runs a
single-tenant configuration check plus rollback-only Postgres schema/read/write
probe. It never dials, emails or writes to Google Calendar. Pass `--delivery
email` or `--booking reservation` when those are actually in the planned test,
so absent SMTP/slot configuration cannot masquerade as ready. Output separates
configuration, proven checks and still-unverified external behavior. Exit zero
means configuration passed, NOT approval to resume or dial, and never means a
live call passed. Tenant-file mode deliberately blocks this gate rather than
silently validating the wrong tenant. No secrets belong in its output.

The combined local contract test exercises signed phone webhook, scripted model
intake, caller correction/deferment, sideband disconnect/reattach, duplicate
replay, real local Postgres, pending appointment queue and the final report file.
A separate integration test uses real SMTP-over-TLS to a loopback-only test
server and checks outbox acceptance/no duplicate. These do not prove real email
inbox receipt, Google ACLs/event arrival, model compliance, microphone/audio or
carrier behavior. No real model or telephony requests are made by these tests.

Additional safeguards: persist unknown booking intent before a calendar write;
hold ambiguous pending submissions for staff; never switch an uncertain
reservation to another slot; keep report audiences immutable on repeat teardown;
replay a completed but undelivered reply on sideband reattach without rerunning
the backend. A response lost AFTER provider acceptance can still repeat audio:
command success is not a caller-heard receipt. Do not claim exactly-once speech.

Before a real test: choose host and build/run the actual image, provision/mount
Postgres and reports, set the approved current revision and normal startup,
verify current API key/model access, choose pending request vs real reservation,
confirm shop rules and current calendar writer access, select report destination
and verify actual receipt, then obtain fresh exact single-dial approval and an
independent enforceable carrier duration cap. None of these gates is bypassed by
this command. Keep the existing Render service suspended until explicitly told
otherwise. A free local test cannot guarantee that the next paid call will work.

Email reporting uses verified TLS hostname/certificate checks. A partial SMTP
recipient refusal is not counted as accepted for the whole report. The loopback
TLS test trusts its own short-lived test certificate explicitly, without
weakening production verification. SMTP acceptance remains distinct from inbox
receipt. Production-only frozen dependencies and the ordinary entrypoint were
also smoke-tested with local Postgres and no API key. A real local PostgreSQL
server stop/start preserved an isolated saved call; no Docker/host persistence
claim follows from that local restart test.


## Next test: summary and calendar handoff

Keep the service suspended until an explicitly approved test window. Updating
configuration or passing mocked tests is not permission to resume it or dial.

- Summary: set `CALL_SUMMARY_ENABLED=true`, `CALL_SUMMARY_MODEL=gpt-6-luna`,
  `CALL_SUMMARY_MAX_INPUT_BYTES=4096`, `CALL_SUMMARY_MAX_OUTPUT_TOKENS=1024`,
  and `CALL_SUMMARY_TIMEOUT_SECONDS=8` only for the approved configuration.
  Postgres must be configured and the new `summary_attempts` table initialized.
  One durable attempt per tenant/call is allowed. SDK retries and validation
  retries are off. A timeout or crash consumes the attempt; it is never
  automatically retried. Oversize input, invalid output or failed storage uses
  a clearly marked deterministic saved-fact fallback. These are request and
  token limits, not a guaranteed dollar price.
- Calendar: with a valid `GOOGLE_CALENDAR_ID` and service-account credential,
  `request_appointment` already writes a real tentative PENDING event.
  `CALENDAR_SLOT_BOOKING_ENABLED=false` disables confirmed slot reservations,
  not pending event creation. Do not tell a caller a pending event is a
  confirmed appointment. For the test calendar, preserve
  `America/Indiana/Indianapolis` as the business timezone. The 8am-5pm, 60-minute
  visit and 120-minute notice defaults are test placeholders, not approved
  contractor operating rules. They apply to the separate, disabled slot path.
- Handoff: set a separate `OWNER_DASHBOARD_TOKEN`. The read-only `/owner` view
  shows the durable summary, summary status, calendar reference and delivery
  state. `/owner/reports?limit=1` returns the newest durable report as JSON
  with owner cookie/Bearer authentication. Tokens never go in URLs. Both
  surfaces read Postgres so a free-host filesystem reset does not erase the
  handoff. If Postgres is unavailable, the read fails visibly instead of
  presenting an empty success. Owner access is sensitive and contains caller
  data; do not share it or the token with callers.
- Reports are saved, not automatically sent to WhatsApp. After the approved
  call, the assistant reads the authenticated owner view and relays the
  relevant summary in the existing private user chat. SMTP stays off on free
  Render. Calendar event creation, real model quality and live report receipt
  remain unverified until the authorized test actually exercises them.

## Conversational delivery, local changes awaiting an approved test

The voice and reasoning prompts now ask for normal conversational pacing, contractions,
short connected phrases, and direct questions instead of repeated acknowledgements or
parroting. Backchannels and latency-masking filler are disabled by instruction. A local
backend cleanup removes only a small set of stock prefixes when a substantive reply
follows. It does not remove yes/no answers, safety details, numbers, appointment status,
or a standalone acknowledgement. Phone and address confirmations remain required.

The code default voice is now `gleam`, an existing GPT-Live built-in listed as a
North American feminine, natural-source voice. It is a candidate, not a proven audible
improvement. The model remains `gpt-live-1`; no premium model or voice generation was
added. Published model pricing does not list a separate built-in-voice surcharge.
Explicit `REALTIME_VOICE_VOICE` or tenant voice settings still win over the code default.
Set the intended voice explicitly during a future approved audition, then start a new
session. Do not infer that a deployed environment has changed from this local default.

The existing prerecorded greeting is untouched. Prompt changes cannot change its
pacing or timbre. A new live voice may sound different from that fixed recording;
consistent whole-call delivery requires a matching greeting clip and a listening check.
No local text/mock test proves that the final audio sounds human or fixes phone-line
quality or model/network latency. Do not claim an audible fix until it has been heard.
No server resume, deployment, dial, audio generation, or paid inference is authorized
by these local edits.

Sources checked for this local change:
- https://developers.openai.com/api/docs/guides/live-conversations
- https://developers.openai.com/api/docs/guides/live-prompting
- https://developers.openai.com/api/docs/models/gpt-live-1

### Later approved greeting recording, November 22

After separate approval for one short paid take, GPT-Live recorded the existing
Demo HVAC Co / Alex opening in Gleam. The 6.4-second candidate and the exact old
recording are under `assets/greetings/`; see that directory's README for the
future explicit selection and rollback paths. The Docker image now includes
those inert assets, but no runtime default or Render setting selects them.
The deployment remains suspended and unchanged. Listening approval is pending.
The successful session finalized at 7.0 billed seconds, with no retries or
reasoning-backend requests. The dashboard's rounded total was still $0.11
immediately afterward. Do not label the calculated $0.00583 as a posted charge.

## Switching call recording on (at deploy, only with his word)

Recording is built and off. Four steps, in this order, and the first two are
the ones that get forgotten.

1. **Make the notice clip inside the container**, where the OpenAI key already
   lives. This is the one billable take, about a fifth of a cent ($0.001-0.002
   at GPT-Live pricing; the recorder reports the billed seconds). It must
   happen before the flag goes on, because a recorded call without the spoken
   notice is the state that carries legal risk:

   ```bash
   python -m app.voice.greeting_recorder \
     --config-file assets/greetings/notice-config.json \
     --output assets/notices/recording-notice.pcm \
     --api-key-file /run/secrets/openai_key \
     --text "This call is recorded." \
     --billable-approved
   ```

   The config file needs `business_name`, `assistant_name` and
   `approval_message_id` (the message where he approved the spend). The recorder
   refuses to overwrite an existing output and makes one attempt, no retries.
   Copy the printed clip length into `RECORDING_NOTICE_SECONDS`.

2. **Turn on Telnyx "Record Inbound Calls" on the shop's number.** Real calls go
   Telnyx to OpenAI over SIP, so there is no Call Control leg to command and our
   own flag cannot start a recording. It is a Telnyx-side setting on the number
   (portal: the number's Voice settings, or `PATCH /v2/phone_numbers/{id}/voice`).
   $0.002 per minute, storage $0 per minute on Telnyx's own card, kept one year
   unless deleted.

3. **Set the app flags**: `RECORDING_ENABLED=true`,
   `RECORDING_NOTICE_FILE=assets/notices/recording-notice.pcm`,
   `RECORDING_NOTICE_SECONDS=<clip length>`,
   `PUBLIC_BASE_URL=https://<the public host>`, and confirm `TELNYX_API_KEY` is
   present (the lookup, the link and the delete all need it). With the flag off,
   or the clip missing, the app logs an error at startup and records nothing.

4. **Confirm after the first real call**: a recording exists for it in Telnyx
   (Reporting, Recordings), the owner text carried a link if the call was
   urgent, a complaint or a first-time caller, and the link page opens and
   plays. The page mints a fresh Telnyx link on tap; Telnyx's own link expires in
   ten minutes, so never text it.

Rollback: set `RECORDING_ENABLED=false` and turn the number setting off. Existing
links then answer with a plain "switched off" page instead of a dead link.

## Deploying a new image, and rolling it back (learned the hard way, 12 Dec 2026)

Point the container app at a commit tag and save: Container App `servicering-hvac3`
(Resource group `servicering-rg`) -> Containers -> Image tag -> the seven-character
commit tag that `azure-build` wrote -> Save as a new revision. Nothing else on that
blade is changed by a deploy.

**Rollback is by image tag, never by re-activating an older revision.** This app uses
a fixed revision suffix, so every save replaces the revision named
`servicering-hvac3--latest` instead of adding a second one. There is no older revision
left to switch back to. To roll back, set the image tag to the previous tag (for
example `9015f60`) and save again; that creates a fresh revision on the old image.

Verify from outside after either direction: `/health` and `/ready` must answer 200.
While a new revision has no ready replica the ingress answers 503
`{"error":"App replicas are not ready"}` on every route, including `/health`, so a 503
is "not up yet", not "route missing".

On 12 Dec the first attempt at this died in startup with
`ModuleNotFoundError: No module named 'asyncpg'`: `app/sms_inbox.py` and
`app/tenants/store.py` import asyncpg lazily, the image did not contain it, and the
tests could not see it because the dev venv had the package. The Dockerfile now runs
`scripts/check_runtime_imports.py` during the build, which walks every import in
`app/` (function bodies included) and fails the build if this image cannot import one.
If that check fails, the fix belongs in `pyproject.toml`, not in the app.
