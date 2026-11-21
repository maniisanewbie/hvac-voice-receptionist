# Pilot architecture — HVAC voice receptionist

Written 2026-10-29 after the first live call and the S1 reliability pack.
Replaces the planned Fusion/Opus review (attempted, undelivered); grounded in
the current repo, not aspirational scope.

## 1. Current state (verified)

Proven by the first live call (2026-10-29, 20.5s carrier-capped):
- Telnyx webhook -> tenant routing -> SIP accept -> OpenAI gpt-live bridge
  works end to end with real two-way audio (`app/calls/phone.py`,
  `app/calls/bridge.py`).
- The agent asked a relevant intake question from the caller's audio.
- Both legs cleared normally; CDR + billing records reconciled.

Not proven by that call:
- Greeting audibility (recording starts post-answer; greeting not captured).
- Full intake within a call (cap ended it at the first question).
- Booking request flow on a live call (covered only by fake-transport tests).

What exists in code:
- Intake model with required-for-booking fields and urgency/safety typing
  (`app/agent/intake.py`).
- Agent tools: update_call_intake, set_urgency, flag_safety_emergency,
  request_appointment, request_human_transfer, leave_message_for_staff
  (`app/agent/tools/receptionist.py`).
- Prompt playbook: safety-first, one question per reply, digit-by-digit
  phone read-back, pending-confirmation language (`app/agent/prompts.py`).
- Work calendar protocol + LocalWorkCalendar JSONL queue with calendar_ref
  (`app/scheduling/calendar.py`); appointments are requests, never bookings.
- Per-call reporting incl. intake (`app/reporting/report.py`).
- Tenancy, transfer path, browser channel, 229-test fake-transport suite.

Shipped in S1 (2026-10-29, 229 tests green):
- Delegation replay on reattach (in-flight delegations are re-answered).
- Bounded reattach: 2 attempts with backoff, then transfer/hang-up fallback.
- SIP 486 pre-accept when PHONE_MAX_CALL_SECONDS < MIN_VIABLE_CALL_SECONDS.
- Single-hang-up guard in teardown (fallback already ended the call).

## 2. Target pilot architecture

One process, one phone number, one owner:
1. Reliable full intake -> appointment request on every answered call.
2. Degraded-mode behavior: reattach (S1), wrap-up before cap (S2), transfer
   or polite hang-up on unrecoverable loss, never a silent dead call.
3. Owner visibility: read-only dashboard over the JSONL queue + call reports
   (S3). Staff confirm appointments out of band; the system never books.
4. Handoff: container + env contract + runbook so the owner can host it (S4).

## 3. Build sequence and acceptance

### S2 — intake completion + graceful close (next)
- `PHONE_WRAP_UP_SECONDS` (default 45, 0 disables): when the remaining call
  budget enters the wrap-up window, send one wrap-up instruction so the agent
  recaps and closes; the hard cap still wins (no floor extends a cap).
- End-of-call report marks intake completeness (missing required fields
  listed) and the appointment calendar_ref when submitted.
- Acceptance: fake-transport tests prove (a) wrap-up instruction fires once
  before cap expiry and the call still ends at the cap, (b) a scripted full
  call drives intake to complete, submits the appointment with calendar_ref,
  and recaps before ending, (c) incomplete intake at call end is reported as
  incomplete with a staff message when the caller leaves one.
- Full suite + ruff green; publish to main.

### S3 — owner dashboard (read-only)
- Token-gated page: call list (time, caller, duration, end reason), intake
  summaries, pending appointment requests from the JSONL queue.
- Acceptance: rendered page visually verified; pending requests match the
  JSONL records; no auth bypass on the token; read-only (no mutation routes).

### S4 — deployment handoff
- Dockerfile + .env contract + runbook (start, tunnel/webhook setup, number
  config, cap knobs, log inspection). No hosting launched, no new accounts.
- Acceptance: clean-checkout build passes preflight; runbook steps verified
  against the repo by following them literally.

## 4. Key risks

- Sideband reattach gap: while attaching, call events are unconsumed; a
  remote hang-up in the gap is learned late. Accepted for the pilot (bounded
  by 2 attempts + fallback); note in the runbook.
- Hard cap: still a hard hang-up if the caller overruns the wrap-up window;
  mitigated, not eliminated (S2).
- Greeting audibility unverified on live calls; verified only in fake
  transport. Next live call (needs user approval) should capture it.
- Single-instance state: in-memory intake/seen-delegations die with the
  process; acceptable for a single-number pilot, called out for handoff (S4).
- Prompt-driven intake speed: one-question-per-turn is polite but slow on
  short calls; S2 tests should keep the required-field order tight.

## 5. NOT building for the pilot

No CRM/dispatch integration, no real calendar booking, no outbound calls,
no multi-number routing, no billing/metering features, no hosted deployment,
no dashboard write actions, no call recording pipeline beyond carrier
recording already used for testing.

