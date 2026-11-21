# First live call — behavior review

Scope: the sideband reattach path, `PHONE_MAX_CALL_SECONDS`, and
`PHONE_MAX_CONCURRENT_CALLS` in `app/calls/phone.py`. Review only; no changes.

## Sideband reattach (`SIDEBAND_REATTACH_ATTEMPTS = 1`)

On the first live call, if the sideband socket drops without `session.closed`
(events stream just ends), `_run_bridge` returns `sideband_lost` and `_run_call`
makes exactly one reattach attempt to the same session id:

- `voice.close()` detaches the old socket (it never sends `session.close`, so
  the SIP conversation survives), `provider.attach` + `start()` opens a new
  sideband, and `REATTACH_INSTRUCTION` tells the model to recover the turn.
- Per-call state survives correctly: `running.greeting_sent` prevents a second
  greeting nudge on the replayed `session.started`, `running.seen_delegations`
  dedupes replayed delegation ids, and `deps` (intake, call context) is reused
  so the agent keeps call history.
- If the reattach fails or the call ends in `sideband_lost` again, the call
  falls back to `transfer_now()` (or hang-up without a transfer target).

Risks:

- A delegation that was in-flight when the socket dropped is cancelled with
  the old bridge, and its id is already in `seen_delegations`, so a replayed
  `delegation.created` for it is skipped — the caller's question is silently
  never answered by the agent. Mitigated in practice by
  `REATTACH_INSTRUCTION` prompting the model to ask the caller to repeat, but
  the intake state may briefly show an unanswered turn.
- Only one reattach is attempted; a flaky network path between this server and
  OpenAI transfers/hangs up a call that is still healthy at the carrier. No
  backoff between the drop and the reattach attempt.
- The reattach runs inside the same call task; while attaching, nothing
  consumes call events, and a remote hang-up during the gap is only learned
  from the new connection (or not at all if attach fails).

## `PHONE_MAX_CALL_SECONDS` (default 1800, `0` disables)

On the first live call:

- `running.started_at` is stamped at webhook admission in
  `handle_incoming_call`, before accept/attach. The remaining budget is
  computed inside `_run_bridge`, so accept + attach latency consumes the cap —
  deliberate, but a very small value can expire before the conversation starts
  (timeout clamps to `0`, the wait returns immediately, `max_duration`, then
  teardown hangs up a call the caller just heard ring).
- Enforcement is `asyncio.wait(..., timeout=remaining)` racing the bridge and
  the stop event. On expiry the bridge task is cancelled and teardown calls
  `control.hang_up()` because `remote_ended` is false — the SIP call is
  actively ended by us.
- The deadline is per call, not per attachment: a reattach does not restart it
  (covered by `test_reconnecting_does_not_restart_call_duration_limit`).

Risks:

- A caller mid-sentence at the deadline gets a hard hang-up with no warning;
  there is no "wrapping up" instruction before the cap hits.
- Cancelling the bridge task can interrupt an in-flight `send_response`, which
  is caught and logged — safe, but the caller hears the call just end.

## `PHONE_MAX_CONCURRENT_CALLS` (default `0` = unlimited)

On the first live call:

- Checked in `handle_incoming_call` *before* the per-tenant
  `max_concurrent_calls`, counting `len(self._active)` across all tenants.
  The check and the `self._active[session_id] = running` insert happen with no
  `await` between them, so concurrent webhooks cannot overshoot the cap on a
  single event loop.
- Over-cap calls are rejected in a tracked background task with SIP 486
  (Busy Here), never accepted first — good: no billing starts for a rejected
  call.
- A call occupies its slot from admission until `_active.pop` at the end of
  teardown, so slow hang-up/close/report writes briefly keep the slot; that is
  conservative (over-counts) and safe.

Risks:

- The cap counts *admitted* calls, including ones stuck in a slow accept or
  unresponsive sideband attach. A wedged call can hold the only slot until it
  ends or `aclose` forces shutdown; there is no separate "admission pending"
  timeout.
- During `aclose`, `stop` is set on active calls but `receive_webhook` already
  returns 503, so no new slots are taken — consistent.

## Minor observations

- `_run_bridge`'s emit maps any non-`idle_timeout` `ended` detail to `remote`;
  a provider-initiated `session.closed` (error, expiry) is reported the same
  way as a caller hang-up and suppresses our hang-up. Correct for billing,
  slightly lossy for diagnostics.
- `billed_seconds` is kept with `max()` across reattaches, assuming cumulative
  per-connection usage; if OpenAI ever reports per-attachment usage instead,
  the report would undercount.

