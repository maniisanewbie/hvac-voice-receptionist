# Project Rules

## Documentation Sources

Use the following as the authoritative documentation sources for this project.
Before implementing, modifying, or debugging an integration, consult the relevant official documentation first. Do not rely on remembered API syntax or outdated examples.

### OpenAI
- Realtime API: https://platform.openai.com/docs/api-reference/realtime
- OpenAI API Reference: https://platform.openai.com/docs/api-reference
- OpenAI Models: https://platform.openai.com/docs/models
- OpenAI API Quickstart: https://platform.openai.com/docs/quickstart

### PydanticAI
- Documentation: https://ai.pydantic.dev/

### FastAPI
- Documentation: https://fastapi.tiangolo.com/
- Tutorial: https://fastapi.tiangolo.com/tutorial/

### Pydantic
- Documentation: https://docs.pydantic.dev/latest/

### uv
- Documentation: https://docs.astral.sh/uv/

### Telnyx
- Documentation: https://developers.telnyx.com/
- API Reference: https://developers.telnyx.com/api
- Voice API: https://developers.telnyx.com/docs/voice
- Call Control: https://developers.telnyx.com/docs/voice/programmable-voice
- Telnyx Python SDK: https://github.com/team-telnyx/telnyx-python

## Integration Rules

- Official documentation takes precedence over model memory.
- Verify the current API before writing integration code.
- Check the installed package/version in this project before using an API.
- If documentation and existing code disagree, investigate the version difference instead of guessing.
- Do not invent endpoints, SDK classes, event names, parameters, or authentication flows.
- For realtime voice, verify the exact current model name, transport, session protocol, events, audio formats, and authentication from the current OpenAI documentation.
- For Telnyx, verify the current Call Control, webhook, media streaming, and authentication APIs before implementing telephony.
- Keep telephony, realtime voice, and agent reasoning as separate layers in the architecture.
- When implementing an integration, mention which official documentation was consulted so the implementation can be audited.

## Project Conventions

- Dependency management: `uv` only (`uv add`, `uv add --dev`). No `pip`/`requirements.txt`.
- Python 3.12, async where I/O occurs, type hints throughout.
- Configuration via `pydantic-settings` (`app/core/config.py`); never hard-code credentials or commit `.env`.
- Layers: `app/voice/` (realtime voice boundary, provider-agnostic) -> `app/api/` (FastAPI transport) -> `app/agent/` (PydanticAI orchestration) -> OpenAI (reasoning). The voice layer must not call the reasoning model.
  `app/telephony/` holds carrier/SIP adapters, `app/tenants/` the tenant
  domain, `app/calls/` channel-agnostic call orchestration,
  `app/scheduling/` the work-calendar boundary (pending appointment
  requests), and `app/reporting/` the end-of-call report sinks.
- Run the app: `uv run uvicorn app.main:app --reload`

## Current Implementation (Built Specs)

> **Maintenance rule:** this section is the living spec of what exists. Whenever
> code is added, changed, or removed, update this section in the same change so
> it never drifts from the codebase.

**Product:** a realtime voice AI receptionist for HVAC companies. Callers reach
it by browser or by phone: an OpenAI GPT-Live voice model handles
speech-to-speech; a PydanticAI agent (OpenAI `gpt-5.4-mini`)
does the reasoning, triage, and call intake; the web UI shows the live transcript and
intake record. The deployment is multi-tenant: each tenant is one HVAC company
with its own business profile, phone numbers, voice, transfer target, and
optionally its own OpenAI credentials.

### Structured call memory

Call intake now distinguishes unknown, deferred and declined fields. Backend and
voice instructions avoid repeating deferred questions; new supplied values clear
the deferral. Optional Postgres snapshots use CALL_STATE_DATABASE_URL and a
(tenant, channel/provider-session) key, never caller ID. Database failures are
bounded and leave the current in-memory call intact. No Mem0, embeddings or
cross-call caller recognition is enabled. Local Postgres and fake model tests
cover corrections, restart restore, tenant isolation and failure paths.

### Data flow

**Browser:** browser mic -> `WS /ws/voice` (FastAPI) -> `OpenAILiveVoiceSession`
(PCM16 audio relayed to GPT-Live) -> provider `VoiceEvent`s -> `VoiceAgentBridge`
-> on each client `delegation`, transcript snapshot -> `process_user_message` ->
PydanticAI agent (OpenAI) -> reply text -> `session.commentary.append` (tied to
the delegation) -> spoken audio back to the browser.

**Phone (direct SIP):** a carrier number (Telnyx) routes the call over TLS/SRTP
straight to `sip.api.openai.com`; audio never touches this server. OpenAI POSTs
a signed `live.transport.incoming` webhook to `POST /webhooks/openai[/{tenant_id}]`
-> `PhoneCallService` verifies the Standard Webhooks signature, dedupes on the
session id, resolves the tenant (URL path > dialed number > default), and
returns 200 immediately. In a background task: `live.sessions.accept` ->
`live.sideband.connect(session_id=...)` -> the same `VoiceAgentBridge` + agent
over the sideband -> `live.sessions.refer` (transfer) / `.hangup` (end).

### Prompt mode is per shop

`PROMPT_MODE` is the deployment default, not the last word: a tenant may carry
`mode` (`"product"` for a real line, `"demo"` for a pitch line), and the shop's
own value wins (`app/agent/prompts.py: prompt_mode_for`). Both the voice
instructions and the reasoning agent's instructions resolve it per call, so one
deployment can host a real shop and a demo line at once. The reasoning agent is
built once per process, so its instructions come from a per-run callable
(`app/agent/agent.py`), never from the constructor.

A shop's `greeting` is used only when it names a virtual assistant; on every
channel, including the phone path, a greeting that drops that line is replaced
by the standard one and the miss is logged by shop id. The same rule is enforced
when a shop is created from the admin page, which refuses the greeting and says
what to add instead of silently playing a different one.

### What the assistant already knows at call start

Two bounded blocks ride in the per-turn call state (`app/agent/prompts.py`), both
loaded once at call start and both silent when there is nothing to say:

- **The caller's own memory** (`app/unified_sms/voice_context.py`): facts and a
  short timeline for that number, shared across SMS and calls. Empty facts are
  hydrated into the intake before the first turn.
- **The shop's own history** (`app/unified_sms/shop_history.py`): open staff
  requests (reference, issue, urgency, age, any unconfirmed held time) and calls
  flagged for the owner in the last day. Capped at 5 requests, 6 flags and 1200
  characters. Another caller's name, number and address stay out of it on
  purpose: the model needs the job, not the other customer's contact details.

Every read is filtered by `tenant_id`, so one shop's records can never surface
on another shop's line.

### Owner alerts are one channel each

The owner's text and the owner's email are resolved separately in
`reporter_for` (`app/reporting/report.py`): a shop waiting on carrier approval
for texting still gets its alerts by email, a shop with both gets one text and
one email, and a shop with neither still gets the plain call report. Neither
channel sends the other's message, so a call can never email the owner twice.
Texting stays behind `SMS_OUTBOUND_ENABLED`, which is off in the image.

A shop created from the admin page arrives with a trial cap (2 days, 30 minutes,
5 minutes a call by default, editable on the form), emergency alerts armed to the
owner's mobile, and an owner email when one is entered: a shop nobody capped can
burn minutes with nothing to stop it.

### Trial admission: the total is held, not just measured

A trial's total is decided in two steps. The saved reports say what earlier
calls spent; the calls in flight are held in the shared ledger
(`app/calls/trial_reservations.py`) at their own per-call cap, and the decision
uses both. The reservation itself is the atomic step: one statement, under a
per-shop advisory lock, that only adds the seconds when the trial still fits
them. So ten calls arriving together, or two replicas admitting the same shop,
cannot each be handed the same remaining minutes. The seconds are released when
the call ends, after its report is written, so saved usage covers the call
before the reservation stops counting.

A usage read that fails falls back to the last good figure, and to the seconds
held by calls in flight when there is no earlier reading: a failed read never
leaves a call on its per-call cap alone while anything is known. When nothing
is known at all (no saved usage, no earlier reading, no reservation) the call is
still answered on its per-call cap, and the admission is logged at ERROR as
unmetered: dropping a paying shop's caller over a database problem is the worse
failure for a receptionist.

### Tenant routing and multitenancy

- `TENANTS_FILE` unset: one implicit tenant (`DEFAULT_TENANT_ID` or "default")
  built from `BUSINESS_*` env vars — single-tenant mode.
- `TENANTS_FILE` set: tenants load from JSON (`tenants.example.json` shows the
  shape). A tenant has `id`, `business`, `enabled`, `phone_numbers` (E.164),
  `voice`, `transfer_target_uri`, `max_concurrent_calls`, and optional
  `openai_api_key` / `openai_webhook_secret` overrides. The file is
  hot-reloaded (see `ReloadingTenantRegistry`); the browser channel is
  disabled in this mode.
- Routing priority for an incoming call: webhook URL path tenant >
  `get_by_phone_number` (To / P-Called-Party-ID) > `get_default()` > reject 404.
  A shared-webhook call (no path tenant) that resolves to a tenant with its
  own `openai_webhook_secret` is rejected 404 — that tenant lives in its own
  OpenAI project and must use `/webhooks/openai/<tenant-id>`.
- Telnyx's per-number "Translated Number" replaces the dialed number with the
  OpenAI `proj_...` id, so `To` usually does NOT carry the DID. Dialed-number
  routing only works if the carrier also sends the DID in another header
  (e.g. `P-Called-Party-ID`); whether Telnyx does is not verified. A
  per-tenant webhook URL (`/webhooks/openai/<tenant-id>`, Mode A) is
  therefore the reliable routing for multi-tenant deployments.

### Layers and modules

- **`app/main.py`** — `create_app()` factory; lifespan loads `Settings` and the
  `TenantRegistry` into `app.state` (tenant config errors fail fast), builds
  the agent only when `REALTIME_VOICE_API_KEY`
  is set, and launches a non-blocking `check_reasoning_model` availability check. An async exit stack owns the agent/provider clients.
  In file mode with `tenants_reload_interval_seconds > 0` it also runs the
  registry's `watch` task (cancelled on shutdown). When an agent exists and
  any enabled tenant has an OpenAI key — or file mode is on, so a tenant can
  gain a key on reload — it also creates `OpenAISipProvider` +
  `PhoneCallService` (`app.state.phone_calls`, None otherwise); shutdown
  drains phone calls then closes the provider and the agent HTTP client,
  including on lifespan failure.
  Serves `app/static/index.html` at `GET /` only in single-tenant mode (file
  mode disables the browser channel); with `WEBHOOK_ONLY` only OpenAI
  webhook routes and the token-gated `GET /owner` dashboard are registered
  (no index, `/ws/voice`, health, or API docs).

- **`app/core/config.py`** — `Settings` (pydantic-settings, `.env` file,
  `extra="ignore"`). Blank env values fall back to field defaults;
  `IanaTimezone` validates IANA names. Env vars:
  `OPENAI_REASONING_MODEL`
  (default `gpt-5.4-mini`, authenticated with `REALTIME_VOICE_API_KEY`),
  `OPENAI_REASONING_EFFORT` (default `none`),
  `REALTIME_VOICE_API_KEY`, `REALTIME_VOICE_MODEL` (default `gpt-live-1`),
  `REALTIME_VOICE_VOICE` (default `marin`),
  `REALTIME_VOICE_IDLE_TIMEOUT_SECONDS` (default `30.0`, `0` disables),
  `OPENAI_WEBHOOK_SECRET`, `TENANTS_FILE`, `TENANTS_RELOAD_INTERVAL_SECONDS`
  (default `5.0`, `0` disables hot reload), `DEFAULT_TENANT_ID`,
  `WEBHOOK_ONLY` (default off; exposes only OpenAI webhook routes),
  `BUSINESS_TRANSFER_TARGET_URI`, `PHONE_MAX_CALL_SECONDS` (default `1800`,
  `0` disables), `PHONE_MIN_VIABLE_CALL_SECONDS` (default `20`; a nonzero
  call cap below this floor is rejected SIP 486 at admission, before accept —
  the configured cap is never extended), `PHONE_WRAP_UP_SECONDS` (default
  `45`, `0` disables; in the last window before the call cap the assistant
  gets one wrap-up instruction so it can recap and say goodbye — the cap
  itself is never extended),
  `PHONE_MAX_CONCURRENT_CALLS` (default `0` = unlimited
  platform-wide phone-call cap), `BUSINESS_NAME`, `BUSINESS_ASSISTANT_NAME`,
  `BUSINESS_SERVICE_AREA`, `BUSINESS_HOURS`, `BUSINESS_TIMEZONE`,
  `CALL_REPORT_PATH` (JSONL call-report sink; platform fallback for
  per-tenant `reporting`), `WORK_CALENDAR_PATH` (JSONL pending-appointment
  queue; platform fallback for per-tenant `calendar`), `OWNER_DASHBOARD_TOKEN`
  (shared read-only token for `GET /owner`; unset disables the page with
  404), `CALL_LOG_PATH` (JSONL ended-call log the dashboard reads; default
  `reports/call_log.jsonl`, contains caller PII). Report-webhook delivery is
  configured by `REPORT_WEBHOOK_URL` (off when unset),
  `REPORT_WEBHOOK_SECRET` (required for live sends),
  `REPORT_WEBHOOK_DRY_RUN` (default on; logs instead of sending),
  `REPORT_WEBHOOK_TIMEOUT_SECONDS` (default `5`, range `0.5`–`30`), and
  `REPORT_WEBHOOK_ALLOW_INSECURE_TARGETS` (default off; local-testing escape
  hatch for the HTTPS/public-target guard). Both timeout
  settings reject negative and non-finite values; zero still disables them.
  Reporting and the work calendar are opt-in: unconfigured means reports do
  not fire and appointment requests stay in the intake.

- **`app/core/phone.py`** — `normalize_e164` (strict `+E164`, or
  `allow_missing_plus` for bare 11-15 digit carrier strings).

- **`app/core/logging.py`** — `configure_logging()` with a single INFO format.
  Rule: never log API keys, auth headers, raw audio, or caller PII.

- **`app/business/profile.py`** — `BusinessProfile`, a frozen pydantic model
  (`name`, `assistant_name`, `service_area`, `hours`, `timezone: IanaTimezone`)
  with `from_settings` and `local_now`.

- **`app/tenants/`** — `models.py`: `Tenant`, `TenantsFile`, `TenantId` slug,
  `ReportingConfig` / `CalendarConfig` (per-tenant overrides: `{"type":
  "jsonl", "path}` / `{"type": "local", "path"}`), `openai_api_key_for` /
  `openai_webhook_secret_for` (tenant value else platform env — same
  resolution pattern used by `reporter_for` / `calendar_for`). `registry.py`: `TenantRegistry` protocol,
  `InMemoryTenantRegistry` (rejects duplicate ids, a number on two tenants,
  unknown default), `ReloadingTenantRegistry` (file mode: delegates to a
  current in-memory registry swapped atomically; `reload_if_changed` stats
  mtime/size, skips unchanged or already-failed content by sha256, keeps the
  old registry and logs the `TenantConfigError` message on any failure, and
  `watch(interval)` polls until cancelled; tenants hot-reload without
  restart), `load_tenant_registry` (legacy mode returns
  `InMemoryTenantRegistry`, file mode returns `ReloadingTenantRegistry`;
  `TenantConfigError` on failure, secrets never appear in messages).

- **`app/voice/session.py`** — provider-agnostic boundary. `VoiceEvent` union:
  `TranscriptEvent`, `AudioOutputEvent`, `DelegationRequestEvent`,
  `SessionEvent` (started/ended/error), `UsageEvent`. `VoiceSession` protocol
  (`start`, `send_response`, `events`, `close`) carries no audio;
  `AudioVoiceSession` adds `send_audio`; `SteerableVoiceSession` adds
  `send_instruction`. `VoiceSessionFactory = Callable[[Settings, Tenant],
  AudioVoiceSession]`. `VoiceSessionError` wraps failures in user-safe
  messages.

- **`app/voice/openai_live.py`** — the only module that speaks the OpenAI Live
  WebSocket protocol (the Live REST call control — accept/reject/refer/
  hangup — lives in `app/telephony/openai_sip.py`). `build_session_config` (primary WebSocket: model, audio/pcm 24
  kHz, voice, client delegation); `build_sip_accept_session` (SIP accept body:
  no `audio.format`, media is negotiated by SIP); `build_initial_input` seeds
  both transports with a developer greeting in `session.input`, including the
  virtual-assistant disclosure, before the session starts. `map_server_event` translates Live events;
  every case checks both the class and the `type` literal because the SDK
  misparses sideband-only event types (reflected audio, DTMF) as
  `SessionStartedEvent`. `_LiveSessionBase` shares send_response/_observe/
  events/_finalize between `OpenAILiveVoiceSession` (owns its client) and
  `OpenAILiveSidebandSession` (attaches to an accepted SIP session via a
  shared client it never closes). Connect/start timeout 15 s, close 5 s.
  Initial sideband connection retries transient network/429/5xx failures up to
  three times inside that deadline; attaching never sends a greeting or
  `session.start`. App commentary/instructions carry unique event IDs; a
  matching provider rejection raises `VoiceSessionError` to trigger recovery,
  while unrelated errors remain nonterminal. The last 256 update IDs are kept.
  Sideband
  `close` only detaches the socket; REST call control owns hanging up the SIP
  conversation, preventing cleanup from cancelling a requested transfer.

- **`app/voice/audio.py`** — `SAMPLE_RATE = 24000`, `AudioFormat.PCM16`,
  `AudioFrame`, `AudioStream` type alias.

- **`app/voice/buffers.py`** — `AudioBuffer` stub; framing/pacing/backpressure
  not implemented yet.

- **`app/calls/bridge.py`** — `VoiceAgentBridge` consumes voice events and runs
  the agent per `DelegationRequestEvent`. Collects labeled transcript segments
  (`Caller:`/`Assistant:`, max 30 segments and 12,000 characters), waits for caller-transcript settle
  (0.3 s quiet, 1.5 s cap), runs `process_user_message`, and sends the reply
  back via `send_response`. If the agent takes longer than
  `HOLD_AFTER_SECONDS` (4 s), one `HOLD_MESSAGE` commentary ("One moment…") is
  sent for the same delegation so the caller never sits in silence; a hold
  already being sent always lands before the reply/fallback (never cancelled
  mid-send), and an unsent one is cancelled. Fallbacks
  for empty input, timeout, and agent failure. A per-call lock serializes transcript capture and reasoning;
  delegations are tracked in two shared per-call structures: `in_flight`
  (id -> captured caller request, `None` until the transcript snapshot) and
  `seen` (last 256 completed ids — the dedupe set, shared across sideband
  reconnects). A delegation enters `in_flight` on receipt and graduates to
  `seen` only when its turn completes; cancellation (a dropped socket)
  leaves it in flight, and `replay_delegations()` re-issues the stored
  request on the next bridge so the caller's question is still answered.
  Pending delegations are capped at 8.
  Response delivery and turn hooks have 5-second deadlines; failed delivery
  stops the bridge so phone fallback can run. Agent errors log exception types
  without provider payloads. Idle watchdog ends the session after
  `realtime_voice_idle_timeout_seconds` without transcript/delegation activity
  (emits `SessionEvent("ended", "idle_timeout")`). Shared unchanged by the
  browser and SIP-sideband channels.

- **`app/calls/summary.py`** — `log_call_summary(deps)`: PII-free call outcome
  (channel, tenant, urgency, hazard, booking progress).

- **`app/calls/claims.py`** — `CallClaims`: who owns an in-flight call session,
  so two processes cannot both answer it. `PostgresCallClaims` (used whenever
  `CALL_STATE_DATABASE_URL` is set) puts the claim in a `call_claims` table
  keyed by session id: the primary key is the dedupe, `released_at` keeps a
  finished session answering "seen" to a retried webhook, and rows older than
  `CLAIM_TTL_SECONDS` (1 h) are pruned. `InProcessCallClaims` is the
  single-replica deployment. A shared store that raises is logged at ERROR and
  the call is answered on this process's own guard, which still rejects a
  duplicate here; the fallback is per call, never sticky, so a recovered
  database takes the guard back. A duplicate landing on *another* replica while
  the store is down cannot be seen. `initialize_call_claims` is bounded to 1 s
  so a database that is not answering cannot fail startup.

- **`app/calls/trial_reservations.py`** — `TrialReservations`: the trial minutes
  held for calls in flight, so a trial's total cannot be handed out twice.
  `PostgresTrialReservations` (when `CALL_STATE_DATABASE_URL` is set) reserves in
  one `INSERT … SELECT` guarded by `pg_advisory_xact_lock(hashtext(tenant))` in
  the same transaction: the lock is what makes the summed live reservations safe
  to read, and the insert only happens when saved usage + live reservations +
  the request still fit `max_minutes`. Rows carry `expires_at`
  (`RESERVATION_TTL_SECONDS`, 15 min) so a process that dies mid-call cannot
  hold minutes for ever, and are deleted when the call ends, after its report is
  written. `InProcessTrialReservations` is the single-replica deployment and the
  fallback: when the shared store cannot answer, the call is still answered,
  still capped per call, and its seconds are held in this process's ledger (a
  second replica cannot see them), logged at ERROR.

- **`app/reporting/`** — `report.py`: `CallReport` (call_id, channel,
  tenant, business, caller/called numbers, end reason, billed seconds,
  ended_at, full `CallIntake` — contains caller PII by design — plus
  `missing_for_booking`, the required-for-booking fields still empty at
  call end, and `appointment_calendar_ref`, the work-calendar reference of
  a submitted appointment request), `CallReporter`
  protocol, `JsonlCallReporter` (appends one JSON line per call),
  `CompositeCallReporter` (fans out to every configured platform sink),
  `NoCallReporter`, `reporter_for` (tenant `reporting` block else every
  configured platform sink — `REPORT_WEBHOOK_URL` and/or
  `CALL_REPORT_PATH` — else no-op), `report_call` (builds the report, appends
  it to the `CALL_LOG_PATH` JSONL call log for the owner dashboard, and
  dispatches to the reporter; sink failures are logged, never raised).
  `webhook.py`: `WebhookCallReporter`, an operator-owned HTTPS POST sink
  with `X-Report-Signature: sha256=<hex>` HMAC over the raw body. It is
  dry-run by default, fails closed for live sends without
  `REPORT_WEBHOOK_SECRET`, never follows redirects, retries once on
  transport errors/5xx, bounds response-body reads, and blocks non-public
  or credential-bearing targets by default (hostname suffixes plus DNS
  A/AAAA resolution; `REPORT_WEBHOOK_ALLOW_INSECURE_TARGETS` is the test
  escape hatch). Reporting is opt-in and
  off until configured, so test calls produce no reports.

- **`app/scheduling/`** — `calendar.py`: `PendingAppointmentRequest` (the
  staff-confirmable booking record: caller details, issue, urgency,
  preferred window, `status="pending_confirmation"`), `WorkCalendar`
  protocol (`submit_request`), `LocalWorkCalendar` (JSONL queue — the
  stand-in until a Google Calendar adapter joins), `NoWorkCalendar`,
  `calendar_for` (tenant `calendar` block else `WORK_CALENDAR_PATH` else
  no-op). Booking is always a request, never a confirmed slot.

- **`app/core/jsonl.py`** — `append_jsonl(path, line)`: shared blocking JSONL
  append (creates parent dirs); async callers go through `asyncio.to_thread`.

- **`app/calls/phone.py`** — `PhoneCallService`: `receive_webhook` (503
  shutting_down, 503 not_configured, 401
  invalid_signature with the SDK's reason logged (e.g. signature mismatch,
  timestamp too old, missing header), 400 malformed, 200 ignored/accepted/duplicate) and
  `handle_incoming_call` (TTL dedupe on session id, retaining active calls past
  TTL, plus the shared claim from `app/calls/claims.py` so a retried webhook
  that lands on another replica is a duplicate there too; tenant routing; a
  shared-webhook call resolving to a tenant with its
  own webhook secret is rejected 404 with the platform client; admission
  rejects 404/480/486 as tracked best-effort tasks; platform-wide
  `phone_max_concurrent_calls` cap checked before per-tenant
  `max_concurrent_calls`; a configured `phone_max_call_seconds` below
  `phone_min_viable_call_seconds` is rejected SIP 486 before accept — no
  session starts and no billing accrues — because accept+attach latency
  could consume such a cap before the greeting). Active calls hold a frozen `Tenant`, so
  `TENANTS_FILE` reloads (including tenant removal) affect only new calls;
  per-tenant concurrency counting by tenant id works across reloads. `_run_call`: accept -> attach sideband -> bridge
  raced against a per-call stop event and `phone_max_call_seconds`; end
  reasons remote/idle_timeout/max_duration/shutdown/sideband_lost/
  accept_failed/accept_unknown/not_owner/attach_failed. Control is created
  before accept so cancellation and sideband-constructor failures can clean up.
  An ambiguous accept timeout/5xx attempts sideband attachment without another
  accept; a definite competing decision leaves the other call alone. An accept
  404 (OpenAI returns a bare 404 with no error code for an unknown session,
  verified 2026-10-17) or `session_id_not_found` logs the same-project key
  hint. Live
  unrelated `error` events are logged (type/code/param) but do not end the call — per the
  OpenAI managing-sessions guide they can be a rejected command or a moderation
  cut of one utterance; the session ends via `session.closed` or socket loss.
  A lost sideband (socket drop or delivery failure, `sideband_lost`) is
  re-attached up to twice (`SIDEBAND_REATTACH_ATTEMPTS = 2`, backoff
  `REATTACH_BACKOFF_SECONDS` = 1 s then 2 s, each wait racing the call's
  stop event) to the still-running SIP
  session via `attach(...)` plus `REATTACH_INSTRUCTION`; history
  and intake survive in `deps`, delegation dedupe survives in `_RunningCall`,
  and delegations cut off mid-turn are replayed from
  `in_flight_delegations` on the new bridge.
  The duration limit uses the original admission time across reattachments.
  When the remaining budget enters `phone_wrap_up_seconds`, one
  `WRAP_UP_INSTRUCTION` is sent to the voice session (tracked on
  `_RunningCall.wrap_up_sent` like `greeting_sent`, so exactly once per call
  including across reattach); it waits for the greeting nudge first, so a
  window larger than the budget fires right after the greeting. The hard
  cap still ends the call — wrap-up never extends it.
  Rejected app commentary/instructions also trigger this recovery. If all re-attach attempts fail, the transfer-then-hangup
  fallback runs. Shielded teardown tasks are tracked
  separately and awaited up to `TEARDOWN_TIMEOUT_SECONDS` on shutdown so
  provider clients are never closed under an in-flight hang-up; teardown
  closes control/voice, hangs up owned, non-remote-ended calls unless a
  transfer was requested or has an unknown outcome, and dispatches the
  end-of-call `CallReport` via `report_call` (end reason + billed seconds).
  Sideband close never sends
  a session-close command. SIP Call-ID header values are not logged.
  `aclose` signals calls, waits up to `SHUTDOWN_TIMEOUT_SECONDS`, then
  cancels remaining work and drains teardown tasks. `SipProvider`
  protocol decouples it from OpenAI.

- **`app/agent/`** — PydanticAI agent `hvac_receptionist_agent`,
  `output_type=str`, `deps_type=AgentDependencies`. `_build_model` builds
  `OpenAIResponsesModel(openai_reasoning_model)` via
  `OpenAIProvider` with `openai_store=False` (caller details are not stored by
  OpenAI) and `openai_reasoning_effort`.
  - `agent.py` — `create_agent` (static `RECEPTIONIST_INSTRUCTIONS` only),
    `build_turn_prompt` (caller excerpt + `<call_state>` block from
    `call_context_instructions`; per-turn state rides the user turn so the
    system prompt/tools/history stay a stable, prompt-cacheable prefix),
    `process_user_message` (serializes runs per
    call via `ConversationState.lock`, `AGENT_TIMEOUT_SECONDS = 20`),
    `trim_history` (keeps last 60 messages, cut at a caller turn so tool
    call/return pairs stay intact), `check_reasoning_model` (startup
    diagnostic: model listed for `REALTIME_VOICE_API_KEY`; a 401/403 is
    logged at ERROR naming the key setting to replace, never the payload).
  - `dependencies.py` — `AgentDependencies` (settings, shared agent,
    `BusinessProfile`, `CallContext`, `CallControl`, `WorkCalendar`,
    `CallReporter`, per-call `ConversationState` and `CallIntake`).
  - `prompts.py` — static `RECEPTIONIST_INSTRUCTIONS` (HVAC call flow: safety
    first, triage, intake, appointment request, human transfer, recap; no
    reply text alongside tool calls) plus per-turn `call_context_instructions`
    (business details, local time, caller ID hint, intake state) rendered into
    the user turn's `<call_state>` block.
  - `intake.py` — `CallIntake` model (caller_name, callback_phone,
    service_address, system_type, issue_summary, urgency, safety_hazard,
    appointment, transfer_requested, message_for_staff) with
    `missing_for_booking()` and `describe()`. Booking requires name, phone,
    address, and issue. Appointments are requests only —
    `status="pending_confirmation"`; `AppointmentRequest.calendar_ref` links
    the intake to the work-calendar entry when one was dispatched.
  - `tools/receptionist.py` — `RECEPTIONIST_TOOLS`: `update_call_intake`,
    `set_urgency`, `flag_safety_emergency`, `request_appointment` (refused until
    required fields exist; submits a `PendingAppointmentRequest` to
    `deps.calendar` — a no-op when unconfigured — and stores the returned
    reference on the intake), `request_human_transfer` (uses `CallControl` when
    `can_transfer`, otherwise falls back to a message), `leave_message_for_staff`.
    Tools mutate `CallIntake` and dispatch to the work calendar; return strings
    tell the model what actually happened.

- **`app/telephony/`** — `call.py`: `CallContext` (channel, tenant_id,
  untrusted caller/called numbers, provider session id), `CallControl`,
  `SipCallControl` (`transfer_state`, `transfer_now`, `aclose`),
  `NoCallControl`. `sip.py`: `SipHeader`, case-insensitive header lookup with
  RFC 3261 compact forms, `uri_phone_number` (name-addr/addr-spec, tel:/sip:/
  sips:), `caller_number` (PAI > From), `called_number` (To >
  P-Called-Party-ID), `sip_call_id`. `openai_sip.py`: `parse_incoming_call`
  (validating pydantic models), `OpenAISipCallControl` (no-retry client;
  delayed REFER sent at most once; not-found vs permanent-failure vs unknown
  outcomes; cancellation during an in-flight REFER is unknown), `OpenAISipProvider` (per-key `AsyncOpenAI` cache, no-retry
  `with_options` copies, verify/accept/reject/attach/call_control).

- **`app/preflight.py`** — `uv run python -m app.preflight` checks local phone
  configuration without printing secrets. `--env` runs the deployment
  env-contract check (`check_environment` -> `EnvContractReport`): required
  vars (`REALTIME_VOICE_API_KEY`, `OPENAI_WEBHOOK_SECRET`), dashboard
  enabled/disabled state (token unset is a note, not a failure),
  writability of the JSONL paths (`CALL_LOG_PATH`, `CALL_REPORT_PATH`,
  `WORK_CALENDAR_PATH`), and `TENANTS_FILE` existence, printed as a
  plain-language FIX/note report — the container's optional preflight
  command. Warnings (never blockers) flag
  risky tenant setups: own OpenAI key without own webhook secret (and vice
  versa), tenants on their own OpenAI project needing
  `/webhooks/openai/<id>`, unknown `voice` values (checked against the SDK's
  `BuiltInVoice` literal), and file-mode tenants with no `phone_numbers` that
  are not the default. `--auth` adds a free `GET /v1/models`
  authentication check of each enabled tenant's OpenAI key (`check_openai_keys`;
  reports `failed:<status>:<code>` for expired/revoked keys, never the key)
  and `check_reasoning_access` (free `models.retrieve` of the
  reasoning model).
  Auth/model checks have a 15-second deadline each. `--live [--tenant <id>]`
  also runs those checks and skips billable probes if the selected voice key
  or reasoning access fails. Otherwise it checks two reasoning turns (record a
  fictional caller's name/issue, then correct the name through intake tools),
  plus the GPT-Live greeting; voice probing supplies
  paced silent PCM input and requires caption plus non-silent audio output.
  It does not verify SIP access, webhook reachability, or Telnyx routing.
  Nonzero exit for missing configuration or failed requested probes.

- **`app/api/routes/health.py`** — `GET /health` -> `{"status": "ok"}`.
  `GET /ready` returns `status=configured` (200) or `not_configured` (503),
  `scope=phone_configuration`. Requires a running phone service, all enabled
  tenants' effective keys/secrets, and no shutdown. No tenant details exposed;
  this is configuration readiness, not live provider/carrier verification.

- **`app/api/routes/webhooks.py`** — `POST /webhooks/openai` and
  `POST /webhooks/openai/{tenant_id}`; 503 `not_configured` when phone is
  disabled, 413 `too_large` over `MAX_WEBHOOK_BYTES` (1 MiB), enforced while
  streaming the body even without Content-Length; otherwise the
  `WebhookResult` status (`accepted`, `duplicate`, `ignored`,
  `invalid_signature` (also used for an unknown path tenant so ids cannot be
  enumerated), `malformed`, `not_configured`, `shutting_down`).

- **`app/api/routes/dashboard.py`** — the read-only owner dashboard (S3):
  a token-gated, server-rendered HTML page with, per tenant section,
  pending appointment requests (read from `WORK_CALENDAR_PATH`) and recent
  calls (read from `CALL_LOG_PATH`), each with its intake summary and
  `missing_for_booking`. Enabled only when `OWNER_DASHBOARD_TOKEN` is set.
  Browsers sign in at `POST /owner/login` (urlencoded form field `token`,
  parsed with stdlib `parse_qsl` — `request.form()` would require the
  uninstalled python-multipart); a match sets an HttpOnly + Secure +
  SameSite=Strict `owner_token` cookie and 303-redirects to `GET /owner`.
  `GET /owner` authenticates via that cookie or `Authorization: Bearer`,
  both checked with `hmac.compare_digest`; tokens never appear in URLs.
  Unauthenticated -> 403, failed login -> generic 403, token unset -> 404.
  `GET /owner/login` renders the minimal form. No mutation routes on
  `/owner` — staff confirm appointments out of band. The router is mounted
  in every mode including `WEBHOOK_ONLY` because it 404s on its own until
  configured. Records render grouped under their `tenant_id` (records with
  none land in a `(no tenant)` section); all caller-captured strings are
  HTML-escaped via `html.escape`. Malformed JSONL lines are skipped and
  counted on the page; the page works after a restart since it reads
  files, not memory.

- **`app/api/websocket/voice.py`** — `WS /ws/voice` browser channel
  (registered only in single-tenant mode; file mode does not expose it).
  `?tenant=<id>` selects the tenant (default otherwise; unknown/disabled ->
  WS 1008). Refuses with a JSON `error` + close code 1011 when
  `REALTIME_VOICE_API_KEY` or the tenant's realtime voice key is missing. Per connection: `AgentDependencies`
  (fresh `CallIntake`, `CallContext(channel="browser", tenant_id=...)`,
  `NoCallControl`, tenant-resolved `calendar`/`reporter`), `OpenAILiveVoiceSession` via the injectable
  `session_factory(settings, tenant)`, and `client_to_voice` + `bridge.run`
  until first completion. Teardown is shielded so the Live session always
  closes; `log_call_summary` logs the outcome and `report_call` dispatches
  the end-of-call report to the tenant's reporter.

- **`app/static/index.html`** — self-contained browser client: mic capture via
  AudioWorklet resampling to 24 kHz PCM16, WebSocket to `/ws/voice` (forwards
  `?tenant=` from the page URL), PCM16 playback with jitter buffer
  (`MAX_PLAYBACK_LEAD = 0.5` s), live transcript bubbles, status orb,
  billed-seconds display, and a live "call intake" panel (urgency pill,
  safety banner, appointment status).

- **Deployment handoff (S4)** — `Dockerfile` (python:3.12-slim, uv deps
  from `uv.lock --no-dev --no-install-project`, non-root `appuser`,
  `EXPOSE 8000`, `python -m uvicorn app.main:app`; JSONL state under
  `/app/reports` for volume-mounting) + `.dockerignore` (excludes `.venv`,
  `tests/`, `.git`, `reports/`, `*.jsonl`, `.env`, `tenants.json`).
  `.env.example` is the audited env contract: every `Settings` field
  listed with a comment and a blank placeholder (blanks keep defaults per
  `_blank_means_default`). `RUNBOOK.md` is the operator guide (Docker
  build/run, tunnel + Telnyx FQDN + OpenAI webhook setup, cap knobs,
  `/owner`, JSONL ops, key rotation) written for the owner's technical
  friend; it also documents the known stray file
  `app/api/routes/app/api/routes/dashboard.py` (deletion deferred by
  owner policy). `python -m app.preflight --env` is the container's
  optional preflight command.

### `/ws/voice` wire protocol

- Client -> server: binary frames of mono PCM16 @ 24 kHz (server re-aligns to
  2-byte boundaries).
- Server -> client: binary frames of synthesized PCM16 @ 24 kHz, plus JSON text
  frames: `{"type": "transcript", "role", "text"}`, `{"type": "status", "kind":
  "started"|"thinking"|"error"|"ended", "detail"}`, `{"type": "usage",
  "seconds"}`, `{"type": "intake", "intake": <CallIntake JSON>}` (sent after
  each agent turn), `{"type": "error", "message"}`.

### Tests (`tests/`, pytest + pytest-asyncio, `asyncio_mode = "auto"`)

`conftest.py` blanks configuration env vars, including webhook-only
settings, so tests never use real credentials or the
network. Coverage: `test_health`, `test_config` (incl. new settings defaults),
`test_agent` (history trim, process_user_message), `test_receptionist` (all
tools incl. booking gating and transfer fallback), `test_bridge` (delegation
flow, settle wait, fallbacks, idle timeout), `test_voice_ws` (endpoint wiring,
`?tenant=` resolution and rejection), `test_openai_live` (event mapping incl.
misparsed sideband events, fragmenter, truncation, primary + sideband session
lifecycle), `test_tenants` (legacy + file modes, validation errors, secret
safety, credential fallbacks), `test_sip` (URI/header parsing),
`test_openai_sip` (webhook parse, real signature verification, call control
states), `test_phone_calls` (PhoneCallService end-to-end with fakes: routing,
dedupe, admission, end reasons, transfer fallback, shutdown, bounded
reattach retry, in-flight delegation replay, min-viable-cap rejection,
wrap-up instruction timing/disable, scripted full/incomplete calls driving
the report's `missing_for_booking` and `appointment_calendar_ref`),
`test_webhooks_route` (HTTP surface, streaming 413 limit), `test_dashboard`
(token gate: disabled 404, missing/query-token 403, cookie + Bearer 200,
login redirect/cookie/wrong-token, tenant scoping, XSS escaping, corrupt
lines, GET-only `/owner`), `test_preflight`
(configuration checks, env-contract checks — missing required vars named,
dashboard disabled/enabled notes, unwritable/missing paths — and
live-probe audio pumping), `test_reporting`
(JSONL call report contents, opt-in no-op, sink-failure logging, tenant
resolution), `test_webhook_reporter` (HMAC signature, dry-run default,
fail-closed unsigned live sends, SSRF hostname/DNS guards, bounded
redirect/4xx/5xx/timeout retry behavior, platform-sink composition),
`test_persistence_restart` (fresh dashboard instance rereads valid JSONL
records across a restart, skips corrupt lines without truncating them, and
independent append handles keep interleaved writes), `test_scheduling`
(local work-calendar queue,
`request_appointment` dispatch, tenant resolution), `test_phone_integration`
  (signed HTTP webhook through the app lifespan and real OpenAI SDK,
mock HTTP responses and an actual loopback WebSocket, three tool-using turns
including a caller-name correction, webhook-only routing, lost-connection and
rejected-update recovery, replay dedupe, remote hangup, end-of-call report
file contents, and shutdown cleanup).
Regression coverage includes overlapping/duplicate delegations, response send
failure/timeout, ambiguous accept recovery, cancellation during accept/REFER,
sideband factory failure/retry, active-call dedupe beyond TTL, readiness,
  and ordered client cleanup on normal/failed lifespan exit (`test_lifespan`).

### Official documentation consulted

- OpenAI Telephony and SIP (GPT-Live):
  https://platform.openai.com/docs/guides/voice-sip?api=live
- Telnyx "Connect Telnyx to GPT-Live over SIP":
  https://developers.telnyx.com/docs/voice/sip-trunking/gpt-live-configuration-guide
- Hardening references: OpenAI Live delegation and session lifecycle:
  https://developers.openai.com/api/docs/guides/live-delegation
  https://developers.openai.com/api/docs/guides/live-conversations
- Phone test-call hardening: startup `session.input`, correlated command
  errors, SIP acceptance, and sideband controls (rechecked 2026-10-14 against
  the installed openai 3.22.1 SDK):
  https://developers.openai.com/api/reference/resources/live/subresources/sessions/methods/accept
  https://developers.openai.com/api/docs/guides/voice-server-controls
  Local WebSocket integration-test transport:
  https://websockets.readthedocs.io/en/15.0.1/reference/asyncio/server.html
- FastAPI lifespan and streaming requests:
  https://fastapi.tiangolo.com/advanced/events/
  https://fastapi.tiangolo.com/reference/request/
- PydanticAI agent lifecycle and Pydantic field constraints:
  https://ai.pydantic.dev/agents/
  https://docs.pydantic.dev/latest/concepts/fields/
- OpenAI API reference / Live sessions, prompting, and conversations guides
  (links in module docstrings); installed openai 3.22.1 SDK.

### Not built yet

- Real calendar writes and availability checking: `WorkCalendar` today only
  has the local JSONL queue (`LocalWorkCalendar`); a Google Calendar adapter
  (free/busy lookup, real pending events) is planned behind the same
  protocol. Booking stays "request + pending confirmation" either way.
- Call-report sinks beyond JSONL and the operator webhook: `CallReporter`
  is designed for CRM / email / Slack sinks; `JsonlCallReporter` and
  `WebhookCallReporter` exist. Reports and calendar queues contain caller
  PII and are opt-in (`CALL_REPORT_PATH`, `REPORT_WEBHOOK_URL`,
  `WORK_CALENDAR_PATH`, or per-tenant `reporting`/`calendar` blocks).
- Outbound calls, DTMF handling, audio recording/playback on phone calls.
- Admin UI/API for tenants; DB-backed `TenantRegistry` (in-memory only; file
  mode hot-reloads from `TENANTS_FILE` instead). The `GET /owner` dashboard
  is read-only and platform-scoped (it reads `CALL_LOG_PATH` and
  `WORK_CALENDAR_PATH`, not per-tenant `reporting`/`calendar` paths).
- Authentication for the browser channel (`?tenant=` is unauthenticated;
  the channel is disabled in file mode).
- Trial minutes held in a shared ledger only when `CALL_STATE_DATABASE_URL`
  is set: without it the ledger is in-process, so a second replica cannot see
  the first one's calls in flight (single server instance assumed). The same
  applies to a store that is unreachable at that moment. OpenAI's
  first-decision-wins (`decision_already_made`) still guards double accepts.
- `AudioBuffer` framing/backpressure.

## Verification

Run before considering a task complete:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
uvx pyright@1.1.408 --pythonpath .venv/bin/python app   # expect 0 errors
```

## Operations notes

- First real phone call: follow `TEST_CALL.md` (operator runbook). Keep it in
  sync when setup steps, log lines, or env vars change.
- Quick tunnel for local phone tests:
  `cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8000`. The URL
  changes on every start; a looping `Unauthorized: Tunnel not found` means the
  quick tunnel expired, so restart it and update the OpenAI webhook URL.
- Before a phone test, make sure no stale `uvicorn` with old code is still
  listening (`lsof -nP -iTCP -sTCP:LISTEN`).


### Calendar result truth and optional slots

Appointment state distinguishes not_submitted, submission_failed,
pending_confirmation, unknown and confirmed. Missing or failed calendars never
return a submitted result. Optional real-slot tools are off by default, require
caller selection from checked slots, enforce explicit prototype booking rules,
recheck conflicts and use idempotent event IDs. Tests mock all Google traffic.

### Stored-fact summaries and delivery outbox

End-of-call summaries read the final Postgres snapshot, use the existing
OpenAI Responses backend when explicitly enabled, and validate every output
fact against stored values. Unknowns are explicit. Invalid model output falls
back deterministically. Default summary model is configurable gpt-6-luna;
generation is off until rollout. Postgres report/outbox tables preserve the
report before sending and per-destination delivery outcomes. Explicit replay
never retries accepted or uncertain sends and never changes destinations.

### Immutable startup

Docker now starts app.entrypoint, respects PORT, and keeps one worker. Existing
Telnyx ack and store=true code replaces the old startup patch behavior. Optional
base64 greeting mounts decode in memory with size checks and fallback. No source
files are edited at runtime. compose.yaml/Caddyfile are unlaunched future-host
templates. An unused accidentally nested dashboard source copy was removed.

## Texting is one number for every shop

Every shop texts from the deployment's shared number (`SMS_SHARED_NUMBER`, with
`SMS_SHARED_PROFILE_ID`). Calls still ring each shop's own number. Because the
destination no longer says which shop a text is for, an inbound text is
attributed by who sent it: the shop whose registered owner it is, or the one
shop that already knows the number as a contact. Two matches are ambiguous and
the owner is asked which shop; no match is held in the admin inbox as
unassigned. A text is never guessed into a shop, because a wrong attribution
would show one shop's calls to another shop's owner.

One carrier verification of the shared number therefore covers every shop.
