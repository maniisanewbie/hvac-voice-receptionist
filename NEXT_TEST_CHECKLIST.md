# Next controlled test, deploy and rollback checklist

This is a preparation checklist, not permission to deploy, resume a service,
change live settings, generate audio, create an event, or dial. Passing local
tests does not prove the hosted call or a confirmed customer booking.

## 1. Settle the one test before opening a paid window

- Obtain a fresh yes for one exact destination, a maximum length, the active
  service window, and the expected effects: paid voice/reasoning, one bounded
  summary attempt, a real tentative Google event, and private report relay.
  Earlier dial approvals and the one greeting-generation approval are spent.
- Separately get a listening yes before selecting the new Gleam opening. The
  code/push request does not approve that clip. Otherwise retain the old clip.
- Verify the intended calendar against the owner's current calendar settings.
  Agree to a clearly marked test event and its cleanup, or an approved test
  calendar. Do not treat a guessed address or a prior writer grant as consent
  to a new calendar audience. No new invitations or report recipients.
- This test exercises a PENDING request, not a confirmed slot. Keep confirmed
  slot booking off. Real contractor rules and a separate approval are needed
  before testing confirmed reservations.
- Use synthetic caller details, agreed before the dial. A new business name
  needs its own matching greeting, not the existing Demo HVAC Co / Alex clip.

## 2. Pin the exact source and keep unrelated work off

- Pin the final Git commit, not a moving branch or an old Render image.
- For a code-only push while the service must stay off, use Render's documented
  `[skip render]` marker on the pushed head commit and verify the service stays
  suspended. Do not silently edit live auto-deploy settings to make a push safe.
- The former five-minute health-ping workflow is manual-only. Do not restore a
  scheduled trigger or run it outside an approved active window.
- Private greeting execution ledgers are excluded from Git and Docker context.
  Only the candidate audio, its review metadata, and the old rollback PCM ship.
- Build the normal frozen production image. No source patching at startup.
- Keep the service suspended until the approved window. No free-host upgrade,
  database upgrade, keep-warm job, audio generation, or automatic test dial.
- Verify the database's current Free plan, availability and expiry. The last
  recorded expiry was December 22, 2026; that is a reminder to recheck, not a
  promise of its current state. Keep its public network access disabled.
- Check current key validity before a future test. `python -m app.preflight
  --auth` is a read-only authentication check; `--live` is billable and is not
  authorized by this checklist. Do not run a paid smoke probe before the dial.

## 3. Prepare the approved configuration

Preserve the actual business timezone, currently
`America/Indiana/Indianapolis`, unless the owner changes the test plan.
Use the verified intended calendar ID, never an example copied from a test.

Required for this summary/calendar test:

| Setting | Purpose |
| --- | --- |
| `CALL_STATE_DATABASE_URL` | Existing private Postgres DSN |
| `CALL_STATE_REQUIRED=true` | Startup fails rather than answer without initialized durable tables |
| `CALL_SUMMARY_ENABLED=true` | One durable summary attempt per call |
| `CALL_SUMMARY_MODEL=gpt-6-luna` | Prepared summary model, subject to current access check |
| `CALL_SUMMARY_MAX_INPUT_BYTES=4096` | Saved-fact input limit |
| `CALL_SUMMARY_MAX_OUTPUT_TOKENS=1024` | Output token limit |
| `CALL_SUMMARY_TIMEOUT_SECONDS=8` | Summary timeout; uncertain attempts are not retried |
| `OWNER_DASHBOARD_TOKEN` | Separate private owner-report access token |
| `GOOGLE_CALENDAR_ID` and one credential source | Verified approved test calendar |
| `CALENDAR_TEST_MODE=true` | `[TEST] PENDING` events, transparent to busy-time checks |
| `CALENDAR_SLOT_BOOKING_ENABLED=false` | No confirmed-slot promise |
| `PHONE_MAX_CALL_SECONDS` | No greater than the newly approved maximum |
| `BROWSER_MAX_SESSION_SECONDS` | Also bounded, even for a phone test |
| `PHONE_MAX_CONCURRENT_CALLS=1` | Limits overlapping phone sessions, not sequential callers |
| `BROWSER_MAX_CONCURRENT_SESSIONS=1` | Limits overlapping browser sessions |
| `BROWSER_CHANNEL_TOKEN` | Separate protection for the paid browser route |
| `PHONE_WRAP_UP_SECONDS` | Shorter than the call cap; never extend the cap |

Keep email and external report webhooks off for this private handoff test.
Summary byte/token/time limits are not a guaranteed dollar price. Tentative
Google events are real writes even with confirmed slot booking disabled.
Test mode marks pending events and prevents this adapter from confirming slots;
it does not make the write simulated or authorize cleanup.

The new greeting stays inactive unless explicitly selected after approval:

- Live voice: `REALTIME_VOICE_VOICE=gleam` for the approved candidate test.
- Raw opening: `PHONE_GREETING_FIXTURE_FILE=/app/assets/greetings/demo-hvac-en-gleam.pcm`.
- Do not select the WAV. The raw PCM path wins over the existing base64 mount.
- Keep the old mount and `demo-hvac-en-previous.pcm` for a reversible switch.
- Do not select the Demo opening for a tenant with a different business/name.

Run the free local configuration checks in the intended image/environment:

```sh
python -m app.preflight --env
python -m app.next_test_readiness \
  --planned-max-seconds "$APPROVED_SECONDS" \
  --expected-calendar-id "$VERIFIED_TEST_CALENDAR" \
  --expected-timezone America/Indiana/Indianapolis
```

Add `--include-candidate-greeting` only when that candidate is selected. The
flag verifies its path, hash, profile and voice; it does not record consent.
The readiness check is for this single-demo setup. Review per-tenant routing
separately rather than applying it blindly to a multi-tenant deployment.

## 4. During the approved window, before the one dial

- Recheck for a newer user stop or changed instruction.
- Deploy the pinned commit and inspect the actual deployed revision. Keep the
  active window as short as agreed. Do not confuse saved settings with a deploy.
- Required Postgres startup initializes call state, report outbox and the
  `summary_attempts` table. If it fails, the opted-in required-storage setting
  prevents the server from answering. Resolve the failure before dialing.
- Verify health and the authenticated owner report read. An unauthenticated
  read must be denied. No tokens in URLs, screenshots, reports, or logs.
- Verify Google writer access and the intended calendar without a test write.
- Verify the carrier's supported duration limit independently of the app's
  watchdog. Do not invent a parameter or call a local timer a carrier cap.
  If the supported limit cannot be verified, hold the paid dial and report it.
- Restrict who can reach the test route using supported carrier controls where
  available. Concurrency=1 does not prevent a different caller from connecting
  first or sequentially. Caller-ID matching alone is not authentication.
  If the active-window exposure cannot fit the owner's approval, do not resume.
- Do not open an extra paid browser session as a check. One dial only, no retry
  after a failed, uncertain, or silent result without a fresh yes.

## 5. Verify the result, then shut down

1. Confirm the voice/carrier call actually ended within the approved limit.
   Close the provider session before waiting for the summary or report.
2. Read the protected owner report while the window is still open. Match its
   call/session identity to this test, not merely the newest row. Check corrected
   details, summary status, calendar reference and delivery statuses.
3. Distinguish a generated summary from the clearly labeled saved-fact fallback.
   One failed or uncertain summary attempt stays consumed. Never regenerate it
   just to improve the report.
4. Inspect the exact returned Google event in the approved calendar. It should
   be marked TEST and PENDING, with the right details/date/timezone. A stored
   reference alone is not proof that a useful event landed. Do not call it a
   confirmed booking. Follow only the cleanup action the owner agreed to.
5. Retrieve the recording when supported and approved. Relay the summary and
   actual verified result privately to the owner. A saved report or SMTP
   acceptance is not automatic WhatsApp receipt.
6. Suspend Render at the end of the agreed window, including on failures. If
   the report cannot be read in time, preserve its durable reference and report
   that gap; do not leave the service active while investigating indefinitely.
7. Read actual provider billing. Keep posted charges separate from rate-based
   estimates and rounded totals. No automatic second call or generation.

## Rollback and stop

- A stop means no new dial or generation. End any running call and suspend
  within the already authorized safety scope. Do not delete code or the database.
- For a greeting-only rollback, select
  `/app/assets/greetings/demo-hvac-en-previous.pcm`, or remove the raw override
  to use the unchanged old base64 mount. Change live settings only within the
  approved deployment scope; otherwise prepare this change while suspended.
- For a code failure, keep the service suspended and pin the last verified
  revision for a separately approved rollback. Do not roll source back while
  leaving a partially active test running.
- Preserve Postgres and its additive tables. Do not drop tables, rotate keys,
  open database networking, upgrade plans, or replay ambiguous summary/report
  attempts as part of a rollback.
