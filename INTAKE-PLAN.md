# Plan: the backend records caller details, not the model

Branch `intake-plan`, off `52c7ef3`. Plan only, no code.

## Why the name and address are missing

Three pieces that never meet. The voice prompt tells the realtime model to
collect name, callback number, address and problem itself and *not* to delegate
while collecting (`app/voice/openai_live.py:124-128`, `140-142`). The only writer
of those fields is `update_call_intake` (`app/agent/tools/receptionist.py:70-100`),
a tool that exists only inside a delegated turn (`app/calls/bridge.py:194-259`).
The report is built from that intake alone (`app/reporting/report.py:273-290`).
So a caller who gives everything and never triggers a handoff leaves the shop a
report with no name, no address and no problem.

## The fix

**1. Write on every caller turn, in the bridge.** `RealtimeBridge._record_transcript`
(`app/calls/bridge.py:96`) already sees each caller fragment. Add one call there
to a new `record_caller_words(deps, text)`: it appends the fragment to a bounded
per-call list (`deps.conversation.caller_words`, last 40 fragments, capped
characters) and runs deterministic extractors over it:

- phone: digit runs of 10-11 with an optional leading 1, normalised to E.164;
- address: a house number plus street words plus a suffix (St, Ave, Rd, Dr, Ln,
  Blvd, Ct, Way, Pl), or "… Street/Avenue/Road" spelled out;
- name: "my name is X", "this is X", "I'm X", "X here";
- issue: the first caller utterance with a verb about the system, else nothing.

Each extractor writes only into a field that is still empty, so nothing the model
wrote is overwritten. Wrapped in try/except and never awaited on the audio path.

**2. One more pass when the call ends, before the report exists.** Put it at the
top of `_report_call_locked` (`app/reporting/report.py:221`), so every channel
gets it, not just the phone bridge. It re-runs the deterministic extractors over
`deps.conversation.caller_words`, then, only if name, address or issue is still
empty, makes one bounded call to the existing reasoning model with a strict JSON
schema for the missing fields. Timeout and failure leave the report exactly as it
is today; the report is never blocked or lost because extraction failed.

That answers the second question directly: a call that ends with no commit, no
delegation and no summary still saves whatever the caller said, because the
writer runs on the way out, not on the model's decision.

**3. The prompt contract is not touched.** No new instruction, no removed line,
no new question. The model still collects and confirms; the backend now also
records. The one thing that changes meaning is internal: "do not delegate while
collecting" stays true and stops mattering for persistence.

## The test that proves it

`tests/test_intake_writer.py`, three cases, all without a live socket:

1. A bridge is fed caller fragments — "This is Dana", "42 Maple Street,
   Indianapolis", "the furnace won't light, call me back at 317-555-0100" — with
   no `DelegationRequestEvent` at all. The call ends. The `CallReport` carries
   caller_name "Dana", service_address "42 Maple Street", the normalised callback
   number, and an issue summary, and `missing_for_booking()` no longer lists them.
2. A model-written value survives: intake already has caller_name "Dana Reed";
   a later fragment saying "Dana" does not replace it.
3. No invention: a call of "hello" and "thanks, bye" leaves every field empty and
   the report honest about it.

## What a shop sees differently

Reports for calls where the caller gave details now show the name, address and
problem, where today most of them are blank; the "needs booking" queue and the
customer text that quotes the details follow from the same intake, so they fill
in too. Nothing is added to what the shop must read.

## What could change how a call sounds

Nothing in this plan changes a single word the caller hears: the writers are
backend-only and the prompt is untouched. The one way it could leak into the call
is if the end-of-call model call were made synchronously before hang-up; it is
bounded and runs after the line is down, so it cannot delay audio. The other risk
is a wrong extraction — a name taken from a sentence that was not a name — which
is why every extractor is conservative, fills blanks only, and the report keeps
`missing_for_booking()` honest when it finds nothing.


## As built

Two decisions the plan did not cover:

- **A ten-digit number is read as +1.** `normalize_e164` rejects a bare
  10-digit number, and US callers say exactly that. Dropping the callback number
  was worse than assuming the shop's country, so `find_phone` prefixes `+1` when
  the digits are ten and nothing else resolves. One line in
  `app/agent/intake_writer.py` if that assumption is ever wrong.
- **`INTAKE_MODEL_EXTRACTION_ENABLED`, default on.** The end-of-call model pass
  needed a switch: it is the only part of this that spends a request, and the
  test suite must not reach the network. Off means the report is built from the
  deterministic extractors alone.
