# Plan: first successful test call

Goal: one real inbound phone call that reaches the receptionist, completes a
two-turn conversation (name + correction), and ends cleanly.

Detailed operator runbook: [TEST_CALL.md](TEST_CALL.md). This file is the
checklist; TEST_CALL.md has the screenshots-level detail and the
symptom-to-fix table.

## Current state (checked 2026-10-21)

- `.env` set: `REALTIME_VOICE_API_KEY`, `OPENAI_WEBHOOK_SECRET`,
  `REALTIME_VOICE_IDLE_TIMEOUT_SECONDS=0`, `PHONE_MAX_CALL_SECONDS=0` — both
  call-end timers disabled, so a call ends only when you hang up (or on
  server shutdown). Groq fully removed — reasoning is OpenAI
  `gpt-5.4-mini` on `REALTIME_VOICE_API_KEY`. **Warning:** GPT-Live bills for
  the whole session; with no idle timeout a forgotten call keeps billing
  until the caller hangs up.
- `.env` unset/blank: `BUSINESS_*` (greeting says "Your HVAC Company" —
  cosmetic), `BUSINESS_TRANSFER_TARGET_URI` (transfer untestable),
  `CALL_REPORT_PATH` / `WORK_CALENDAR_PATH` (no reports/queue — opt-in).
- `TENANTS_FILE` unset -> single-tenant mode, browser channel enabled,
  tenant id `default`.
- Build: ruff clean, pyright 0 errors, 221 tests passing (commit 4b9edb7).

## Phase 0 — Browser smoke call (~5 min, no phone needed)

Cheapest end-to-end proof: mic -> GPT-Live -> agent -> intake.

1. Fill in `BUSINESS_NAME` etc. in `.env` (optional but makes the greeting real).
2. `uv run uvicorn app.main:app --reload`
3. Open http://localhost:8000, click to start, say:
   "My AC is not cooling. My name is Alex." then "Correction: my name is Jordan."
4. **Pass:** greeting plays, transcript bubbles appear, intake panel shows
   caller name Jordan + issue summary after turn 2.
5. **Fail:** an `error` frame about a missing key -> check
   `REALTIME_VOICE_API_KEY`; silence -> check browser mic permission.

## Phase 1 — Preflight (free, then ~cents)

```bash
uv run python -m app.preflight          # config only, no provider calls
uv run python -m app.preflight --auth   # free auth + model access checks
uv run python -m app.preflight --live   # billable reasoning + greeting probe
```

**Pass for `--auth`:** `"openai_key_checks": {"default": "passed"}` and
`"reasoning_access": "passed"`. **Pass for `--live`:** `"reasoning": "passed"`
and `"voice_greeting": "passed"`. A `401` here means replace
`REALTIME_VOICE_API_KEY` — do not continue until `--auth` passes.

## Phase 2 — Phone call (needs your OpenAI + Telnyx accounts)

Follow TEST_CALL.md steps 0-7 in order. Condensed:

1. Kill any stale uvicorn (`lsof -nP -iTCP -sTCP:LISTEN | grep 8000`).
2. Confirm the key in `.env` belongs to the **same OpenAI project** as the
   `proj_...` used as Telnyx Translated Number, and that project has
   GPT-Live SIP access.
3. `WEBHOOK_ONLY=true uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1`
   — startup log must not say the key was rejected.
4. `cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8000` — copy the
   `https://*.trycloudflare.com` URL; it changes on every restart.
5. Tunnel check: `curl -s -X POST https://<url>/webhooks/openai -d '{}'` must
   return `{"status":"invalid_signature"}`.
6. OpenAI webhook -> `https://<url>/webhooks/openai`, event
   `live.transport.incoming`; if a new signing secret appears, update
   `OPENAI_WEBHOOK_SECRET` and restart the server.
7. Telnyx: FQDN SIP connection to `sip.api.openai.com:5061`, TLS, SRTP
   Mandatory, Opus+PCMU/PCMA; assign your number; Translated Number =
   `proj_...`.
8. Call the Telnyx number.

## Success criteria for the phone call

- Server log, in order: `Incoming SIP call: session=live_...` ->
  `Routing call ... to tenant default` -> `Phone conversation ready`.
- Greeting plays and self-discloses as a virtual assistant.
- Turn 1 answers about the AC issue and records "Alex"; turn 2 corrects to
  "Jordan" and the assistant uses Jordan afterwards. The AI keeps speaking
  and replying for as long as the line is open — no idle or duration cap.
- Your hangup logs `Phone call ended: ... reason=remote` (the only normal
  end reason now that the timers are off).

If any check fails, use the symptom table in TEST_CALL.md before retrying —
each row maps a symptom to the exact fix.

## After the first call (optional hardening)

- Set `CALL_REPORT_PATH` / `WORK_CALENDAR_PATH` to see the end-of-call report
  and the pending-appointment queue (both contain caller PII; gitignored).
- Set `BUSINESS_TRANSFER_TARGET_URI=tel:+1...` to test human transfer.
- Move to `TENANTS_FILE` when onboarding a second HVAC company; note the
  browser channel turns off in that mode.
