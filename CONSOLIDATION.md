# Consolidation, 13 Dec 2026

A day of removing things, not adding them. The rule was that behaviour must not
change: same routes, same responses, same texts, same panel. Branch
`consolidation`, off `52c7ef3` (the deployed build). No deploy, no merge to main,
no dependency changes. Every commit stands alone and can be reverted on its own.

Suite: 1423 passed, 49 skipped before and after. No test was deleted or weakened.

## 1. One text path (`e9ed4f3`)

The tree carries three SMS stacks: `app/unified_sms` (live), `app/owner_sms` and
`app/sms_chat`. Only unified_sms runs on this deployment (`UNIFIED_SMS_ENABLED=true`;
`OWNER_SMS_ENABLED` and `SMS_CHAT_ENABLED` are unset).

The two legacy stacks are not unreachable, though: each still mounts its own
webhook (`POST /webhooks/owner-sms`, `POST /webhooks/sms-chat`) and each is
reached by an env flag. Deleting them would delete an API surface a flag can
still reach, and ~20 test assertions across three files cover those endpoints.
So the code stays and startup now refuses the accident instead: `lifespan` logs
the live stack and `assert_one_text_path` raises if two stacks are enabled at
once. A deployment that has not moved to unified_sms is untouched, because one
stack on its own is still allowed.

What would make deletion possible later: turning the two legacy flags into
deleted code plus deleted endpoints in one deliberate change, with the tests for
those endpoints retired at the same time.

## 2. One declaration per name (`09db941`)

The `smtp_*` duplicate was fixed before this branch. A scan of every class in
`app/` for a field declared twice, and of every module for a top-level name
defined twice, found one survivor: `CALLBACK_RE` in `app/unified_sms/agent.py`
was declared twice and the second silently won. The dead declaration is gone;
the survivor is commented. Behaviour is identical to before.

## 3. No callers (`6e0cde1`)

Found with an AST pass over `app/` and `tests/` (definitions, `Name` and
`Attribute` references, and string mentions), not from the review's list alone.
Removed, none with a caller anywhere: `_numbers_table`, `_verifications_table`,
`_owners` (`app/api/routes/admin_network.py`), `wait_ready`
(`app/reporting/recordings.py`), `is_quiet` (`app/unified_sms/customer_texts.py`),
`store_for_dsn` (`app/unified_sms/store.py`).

## Kept on purpose

- **Six functions that only tests call.** `replay_report`
  (`app/reporting/report.py`), `probe_target` (`app/core/db_probe.py`),
  `verification_status` and `list_verifications`
  (`app/telephony/provisioning.py`), `segments`
  (`app/unified_sms/customer_texts.py`), `voice_known` (`app/voice/provider.py`).
  They are dead in production but their tests are the only thing keeping them
  alive. Deleting them means deleting those tests too, so it needs a decision
  rather than a cleanup commit.
- **The two legacy SMS stacks and their webhooks.** See 1.
- **`apply_owner_tone`, `OwnerSmsStore`, `memory_admin`, `normalise_keyword`,
  `ESCALATION_RE`.** Live code imports them: the voice path applies an owner's
  tone change, the panel's memory editor uses the admin service, and the unified
  agent uses the keyword normaliser. The modules around them look like legacy
  but these pieces are load-bearing.

## The one thing left alone because fixing it would change behaviour

`_extract_callback` in `app/unified_sms/agent.py` pulls a phone number out of a
customer's text. Since the shadowing described in 2, it has been running on the
owner-command pattern (`^callback <name>$`), so a sentence like "call me back at
317-555-0100" does not record a callback number. Restoring the number pattern
would change what a customer text stores and what the owner sees, so it is a
deliberate change, not a consolidation. It is a one-line fix whenever it is
wanted.
