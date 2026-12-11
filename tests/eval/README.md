# Delegation policy eval set

`delegation_policy.jsonl` holds 50 labelled caller utterances for the live
prompt's delegation policy (local-first, delegate at commit points). Each line:
`id`, `utterance`, `delegate` (should the live model hand this turn to the
backend?), `category`.

Not run in CI: judging a turn requires a live GPT-Live session (paid calls).

How to run it later:
1. For each row, start a fresh session (or reset context), speak the utterance
   as the caller (TTS or recorded audio), with no prior conversation.
2. Watch for `session.delegation.created` within ~3 seconds of the turn end.
3. Score both error kinds separately:
   - unnecessary delegation (expected false, delegated): costs 2-4 s of latency;
   - missed delegation (expected true, answered locally): the model may state
     ungrounded availability or prices - the worse failure.
4. Track both rates per prompt revision; re-run after any change to
   `build_live_instructions`.

Notes:
- Emergency utterances are intentionally absent: safety phrasing is covered by
  prompt-content tests, not delegation timing.
- Rows marked intake_* assume the call is still in the collection phase; the
  same words after a booking request would belong to a delegation.
