# First client runbook: from "yes" to a live shop

Checklist for putting a real shop on the receptionist. Written 2026-12-10 from
what the demo line actually took. Work top to bottom.

**Calls start the day the number is bought. Only texting waits.** Toll-free
verification is a messaging gate, not a voice gate: Telnyx sells voice
toll-free numbers "pre-provisioned ... for instant use" and its pricing page
puts it at "5 min to first call", while the verification guide only says that
"before you can send your first outbound message from a Toll-Free phone number
you must first 'Verify' the number". So a shop can take calls on day one and
text nobody until verification clears, normally five business days or less.

**Who** means who does it:

- **us** - the assistant, working on Manikandan's accounts with his approval.
- **Mani** - Manikandan himself (decisions, money, anything needing his login).
- **Owner** - the shop owner, usually one phone call or one text to them.
- **Telnyx** - the carrier, waiting on their side.

**Cost** is what we were actually charged where we have a bill, and marked
"confirm" where we do not. Money moves only with Mani's approval.

## The number design

- **One number per shop for calls.** The dialled number is how the app knows
  which shop a call belongs to, so every shop needs its own.
- **One shared number for all texting**, carrying every shop's texts. A text
  does not say which shop it is for, so the app works that out from who sent
  it: a client of exactly one shop belongs to that shop, a client of two shops
  is held as ambiguous, and an unknown sender is held as unassigned until
  somebody assigns it in the admin. Nothing is auto-replied to until a shop is
  known.
- The shared texting number is the one that gets verified, once. The per-shop
  calling numbers are never verified, because they never text.

## Before you start

- From the owner: shop name, service area, hours, timezone, services, the
  greeting, the number their missed calls come from, and the mobile that should
  get the text summaries. Nothing else.
- The admin token for `/admin/shops`. It cannot be read back from the secret
  store, so if it is lost the shop cannot be created until it is rotated.

## Release gate: keep call recording off

Voice can ship without recording. Leave `RECORDING_ENABLED` off and leave both
carrier-side recording and app-triggered recording off. Turning off the app flag
does not prove that the carrier has stopped capturing audio. Do not enable any
recording path until one of the following has been verified for the exact carrier
configuration serving the shop:

- Effective carrier retention covers every recording and every stored copy made
  by that path, including recordings whose links were never opened. Record the
  actual policy and how its enforcement was verified against the shop's approved
  retention period, measured from capture.
- Every saved carrier recording is durably indexed with its carrier ID and
  capture timestamp without requiring anyone to open a link. Verify cleanup by
  capture age, including unopened recordings, process restarts and failed
  deletion attempts. Confirm removal at the carrier, not only that the link
  stopped working.

If recording is ever switched on, the notice clip must be configured too. The
notice plays as its own clip before the greeting, whether or not the shop also has
a pre-recorded greeting, because a notice that only played alongside a recorded
greeting would leave every other caller recorded in silence. The same notice plays
before the trial-ended sentence, since that call is recorded too. `python -m
app.preflight --env` refuses to report READY when `RECORDING_ENABLED` is on
without a readable `RECORDING_NOTICE_FILE`, and startup logs the same error.

Recording-to-call identity is unproven as well. A recording is found afterwards
by the two numbers and a padded time window, and that window is a search filter,
not a duration and not an identity. The lookup now attaches a recording only when
exactly one matches and plays nothing when a caller dialled twice inside the
window, because choosing the closest duration is a guess that would save another
caller's audio against this call. The window itself is re-checked against each
recording's own start time, because the time filter is a query parameter this
app has not seen the carrier honour; a recording that cannot be placed inside
the window, or that carries no start time, is not a candidate. Telnyx documents an exact `filter[sip_call_id]`
on the recordings list endpoint
(https://developers.telnyx.com/api-reference/call-recordings/list-all-call-recordings),
but the SIP Call-ID OpenAI forwards has not been verified to be the value Telnyx
stores, and the app does not keep it on the call. Until that identifier is
verified end to end on a real call, treat every recording link as unproven and
keep playback off.

Pinned ids bypass the selector. Any recording id stored on a link before this
build is used as-is: the playback route does not re-check it, because a pinned
id short-circuits the lookup. Those ids were written by the old closest-duration
guess, so they are not proof that the audio belongs to that call. Before
playback is enabled, every pinned id must be revalidated against an exact
call-to-recording identifier, or invalidated, meaning the recording is deleted
at the carrier or the link is made permanently unusable. This build does
neither: it only stops new guesses. Revalidating or invalidating existing rows
needs a separately approved pass with its own evidence, and no migration, reset,
lookup or deletion is part of this release.

The current cleanup is not proof of either condition: it can only select rows
with a known carrier recording ID, which may be filled only after someone opens
a link, and uses link expiry rather than capture time. Do not promise that
unopened recordings are removed on schedule. Passing this gate does not itself
authorize enabling recording, testing with live calls, or deleting live audio.

## Release gate: capped trials

Do not promise a firm cross-channel trial cap or start a capped pilot until both
phone and browser sessions produce durable, trustworthy duration records and the
trial window can be read under the intended database role at expected volume.
Browser teardown currently does not record billed duration, and browser voice
admission does not apply the phone trial cap. Do not infer browser billing from
wall time. Verify both channels and reconcile saved usage with provider records
before making any cap claim.

The candidate's phone admission and operator Queue use the same tenant-scoped
durable report calculation. An unreadable, over-limit, out-of-retention or
incomplete read is unknown, not zero. With unknown usage, the existing phone
fallback still applies the per-call cap and the calendar expiry; it cannot
enforce the aggregate budget. Saved reports also exclude in-flight calls. If a
strict cap is required, verify shared reservations or another enforced aggregate
budget before launch. No live admission behavior was changed as part of this work.

## Phase A - calls on day one

### A1. Buy the shop's call number

- **Who:** us (Mani approves the spend). Telnyx, Numbers, Buy number.
- **Cost:** published at $1.00 per number per month on Telnyx's toll-free
  pricing page; we were charged $1.78 for the one bought on 2026-12-10, so
  check the buy page rather than quoting the list price. A local number is
  priced separately and needs no documents.
- **What to buy:** a toll-free or local number in the shop's area. Either works
  for voice. Local avoids the toll-free verification entirely, at the cost of
  10DLC brand and campaign work later (Phase B2).
- **If skipped:** nothing else here has anything to point at.

### A2. Assign the voice connection

- **Who:** us. Telnyx, the number's voice settings, connection `openai-sip`.
- **Cost:** $0 to assign. Calls are billed per minute by Telnyx and by OpenAI.
  On a local number a 20-second test call is about two cents; the arithmetic is
  in A5. The toll-free trial line measured about $0.067 per minute all-in, which
  is a dearer inbound rate than a local number and is kept here as its own
  number, not as the figure to budget on.
- **If skipped:** the number rings into nothing and the app never sees the
  call. This is the most common way a new number looks "broken". Our own
  877-690-0871 is in exactly that state today: active, connection "-", so it
  cannot take calls yet.

### A3. Create the shop in the admin

- **Who:** us, at `/admin/shops` on the live app.
- **Cost:** $0. No deploy, no restart: the shop is served within about five
  seconds of saving.
- **What to enter:** business name (the shop id is made from it), service area,
  hours, timezone, services, greeting, the shop's call number from A1, the
  owner's mobile. The messaging profile id can wait for Phase B.
- **If skipped:** calls reach the app with no shop to answer them. With one
  shop configured the wrong shop answers; with two or more the call is refused
  as not in service, which is safe but still a lost call.

### A4. The owner forwards their calls

- **Who:** the Owner. Send the exact code from
  [carrier-call-forwarding.md](carrier-call-forwarding.md).
- **Cost:** whatever their carrier charges, usually nothing for conditional
  forwarding.
- **What to ask for:** forwarding on no-answer (and busy if they want it), so
  their phone rings first and the assistant catches what they miss.
- **If skipped:** the number is live and nobody calls it. Undo is one code
  (`*73`, `##61#`), which is what makes the trial safe to try.

### A5. Call test

- **Who:** us, with the Owner's phone.
- **Cost:** about two cents for a 20-second call on a local number, worked out
  rather than measured:
  - OpenAI voice, GPT-Live: 20 s = 0.3333 min x $0.05/min = **$0.0167**. The rate
    is OpenAI's published active rate for the model, read from their pricing
    page, not a line from our billing page. GPT-Live bills per second.
  - Telnyx inbound leg: **$0.0032**. Telnyx bills in 60/60 increments, so a
    20-second call is charged as a full minute; $0.0032/min is their published
    US inbound floor. Our account's exact per-number rate has not been read, so
    this leg is the estimate.
  - Total: **$0.0199**, about 2 cents, 84% of it OpenAI. For the full one-minute
    test this step describes, about **5.3 cents**; each further minute adds about
    the same (OpenAI $0.05 + Telnyx $0.0032).
  - Not included: the number's monthly fee (roughly $1/month, charged whether or
    not anyone calls) and call recording (~$0.002/min, off today).
- **What to check:** a mobile calls the shop number and talks for a minute.
  The greeting and business details are the shop's own, the call log shows the
  call, and the report lands for that shop.
- **If the call is refused:** look for "No shop owns called number" in the
  logs. The number is either missing from the shop record (A3) or the carrier
  is sending a number nobody claimed.

## What the caller hears first

The first words are short on purpose: the caller should be talking again within
a second of the greeting ending, not listening to an introduction.

1. The recording notice, when call recording is switched on. A fixed legal
   line, unchanged by anything here.
2. The greeting, in the assistant's voice:
   "Thanks for calling <shop>, this is <assistant>, the virtual assistant.
   What's going on?"
3. The caller's answer. The assistant replies in a few words, asks at most one
   question, and stops again.

The greeting wording lives in `build_greeting` in `app/voice/openai_live.py`;
the one-question-at-a-time rule is in the `Opening turns:` paragraph of
`build_live_instructions` in the same file. Changing either changes what every
caller hears.

Check the mode before the first real call: a deployment running `PROMPT_MODE=demo`
tells every caller this is a demo line and asks them to role-play a customer. The
admin Today page says "Demo mode" when it is on, and startup logs a warning.

A shop can have its own greeting wording in its tenant record. It is used only
if it still says the caller is speaking with a virtual assistant; a greeting that
leaves that out is not used, the standard one plays instead, and the miss is
logged with the shop id and named on the admin Today page. That line is what keeps the assistant from answering as
a person, so it is not optional.

If a shop has a pre-recorded greeting clip configured, the clip is what plays
instead, and its wording is fixed at recording time. Re-recording it is a
separate, billable step. The app cannot check a clip's words, so the
virtual-assistant disclosure in that clip is the operator's responsibility; the
check above covers the spoken greeting only.

## Phase B - texting, after the number is verified

### B1. Shared texting number: buy and verify

- **Who:** us to buy and file, Telnyx and the carriers to approve.
- **Cost:** $1.00/month for the number at list, $0.10/month to enable SMS on it
  (about $1.10 recurring), plus roughly $0.013-0.016 per text all-in.
  Verification itself is free.
- **Buy one number for all shops** and verify that one. It carries every shop's
  texts, so there is one request, not one per shop.
- **Filing it:** portal > Messaging > Compliance > Toll Free Verification >
  Submit Verification Request. It asks for the end business (name, website,
  email domain, address, contact person), the expected volume, the use case,
  and the opt-in wording. The business described is the one whose traffic it
  is; the shop's name belongs in the message body, not in the sender identity.
- **Reseller field:** if the Telnyx account's domain does not match the
  business website and email in the request, the request sits at "Waiting For
  Customer" until the Reseller field names us.
- **One request can cover several numbers for the same end business** (above
  five, explain why they are needed). One request describes one business, so a
  shop that ever texts from its own number would need its own request.
- **Overwrite warning:** submitting a new request for an already approved
  number un-verifies it until the new request is approved. Never fold a new
  number into an approved request casually.
- **Timing:** normally five business days or less. Calls are unaffected
  throughout; only outbound texting waits.
- **If skipped:** the shared number takes inbound texts and cannot send. The
  admin still shows what arrived.
- **Known risk, worth a decision before the first shop texts:** Telnyx's
  verification guide lists "Campaign Violation - Single Number Used for
  Multiple Businesses" as a rejection reason, eligible again only if "each
  business is assigned a unique toll-free number". One shared number for many
  shops is the design we chose; it is worth asking Telnyx in writing before a
  second shop starts texting on it.

### B2. Local number instead of toll-free

- **Who:** us, with Mani's approval.
- **Voice:** nothing to file. Telnyx's country requirements list the United
  States as "Not required" for every document category.
- **Texting:** 10DLC brand plus campaign, and unregistered 10DLC traffic is
  blocked outright since 2025-02-03.
- **Cost, passed through at cost with no Telnyx markup:** $4.50 one-time brand
  registration, $15 per campaign review, then $1.50/month for a Low Volume
  Mixed campaign (up to $10/month at standard volume), billed for three months
  up front.
- **Can an Indian sole proprietor qualify:** Telnyx says non-US brands can be
  added and that all 10DLC rules still apply. The sole-proprietor path needs no
  EIN but does need a physical address, a mobile that can receive an SMS for
  the OTP PIN, and a website or social page. Whether The Campaign Registry
  approves a brand whose address is in India is not stated anywhere in
  Telnyx's docs, and brand and campaign are both manually reviewed. The
  documented route for a non-US business is a standard brand using the
  business's own national registration number where the EIN goes.

### B3. Give the shared number its messaging profile

- **Who:** us. Telnyx, Messaging, the profile that the shared number is
  attached to.
- **Cost:** $0.10/month to enable SMS on the number; the profile itself is free.
- **Why one profile:** the shared number sends as one sender. Per-shop profiles
  would mean per-shop senders, which is the design we are not using.
- **If skipped:** the number can take calls and nothing else.

### B4. Wire the profile's inbound webhook

- **Who:** us. Telnyx, the messaging profile, Inbound settings.
- **Cost:** $0.
- **Point it at:** `https://<app-host>/webhooks/sms-chat`. Owner summaries use
  `/webhooks/owner-sms` on their own profile if a shop keeps one.
- **If skipped:** texts arrive at Telnyx and never reach the app. Silent: no
  error, just an empty admin.

### B5. Text test, including the unmatched cases

- **Who:** us, with the Owner's phone and a phone that is not a client.
- **Cost:** cents.
- **Client test:** the Owner's mobile texts the shared number; with the reply
  path off the expected result is "stored, not answered", visible on
  `/admin/context?tenant_id=<shop-id>`.
- **Unknown sender:** a phone that is no shop's client texts the shared number.
  The expected result is a row in the admin's unassigned list with the number
  and the text, no auto-reply, and an assign control.
- **Two-shop client:** a number that is a client of two shops must appear as
  ambiguous, with no auto-reply and a choice of shops.
- **If skipped:** the shop looks live in the admin and is not live in the
  world. Every step above can be individually correct and still fail end to
  end, which is exactly what this catches.

## What an alert status on a saved report means

Every report written from this build carries the owner-alert outcome and a
marker saying the outcome was recorded deliberately. The calls page, the queue,
the report email and the summary read both together.

- A row written before that marker existed shows "no saved owner-alert outcome",
  even when the stored text says `not_requested`, because older builds
  serialized the model default on every report. That default was never a
  decision, so it is not read as one.
- An outcome the default could never produce, such as `accepted`, `failed`,
  `disabled` or `held_configuration`, is trusted on its own.
- Historical rows are read, never rewritten. A call saved before the field
  existed is indistinguishable from one where the value was defaulted, and both
  stay unrecorded.

## What a restart does

A restart is safe in the ways that cost money or double-book, and lossy in the
ways that only cost a second attempt. Know which is which before the first real
call.

- **A live call on a clean stop.** Shutdown signals each active call, hangs up at
  the carrier, closes the sideband and writes the call report with
  `end_reason=shutdown`. The caller hears the line end, not silence, and the call
  appears in the shop's list.
- **A live call on a hard kill.** A crash, an OOM kill or a platform kill past
  the grace period skips that teardown: the caller is left on a silent line until
  the carrier times out, and no report is written, so the call is missing from
  the shop's list. The saved call state for that call id stays in Postgres but
  nothing reads it back. Check the carrier's own call log for the window.
- **A booking in flight.** With durable storage configured and working, the
  intent is written to Postgres as `unknown` before the calendar call, so a
  restart in the middle leaves `unknown`, and the shop checks the calendar before
  retrying. Never re-run a booking on the assumption that it failed. Without
  `CALL_STATE_DATABASE_URL` there is no write-ahead record at all: the booking
  tool proceeds as if the intent were saved, so a restart between the calendar
  call and the confirmed write leaves nothing to reconcile and the calendar entry
  is the only trace. That is why slot booking stays off until durable storage is
  verified end to end.
- **Number purchases.** The claim is committed before the carrier call and is
  never freed by a restart, so nothing is ordered twice. The shop page lists
  recent order attempts with their references and statuses; `unconfirmed` means
  the outcome is genuinely unknown, and it is reconciled in Telnyx by reference.
- **The checklist row after a purchase.** Writing the step is a second write
  after the carrier has already answered. A restart between the two leaves a
  confirmed order with the step still reading not done, and so does any other
  failed step write: the helper that saves the step swallows every failure and
  only reports it. The page reads the checklist together with the order rows: a
  confirmed order shows the step as done, labelled as coming from the carrier
  order record with its reference, and the page says the step write did not
  land. The step is not rewritten by that page view, so the record keeps saying
  where the state came from. A number with a recorded order attempt also comes
  back from a search without a buy form, so the only path to a second order for
  it is a person ignoring the reference.
- **The order rows behind that page are the latest ten.** The reconciliation and
  the suppressed buy form both read the shop's ten most recent order attempts. An
  attempt older than those is not on the page: the number can still show a buy
  form, and the checklist can still read not done. The durable claim still
  refuses the order, so nothing is bought twice, but the page reads as though a
  second order were possible. Check Telnyx Number Orders for a shop with a long
  order history before concluding a number was never attempted.
- **Price quotes.** Held in process memory for ten minutes. After a restart the
  buy form says nothing was bought and asks for a fresh search. That is the
  intended failure: a quote this process cannot vouch for must not authorise a
  charge.
- **Portal sign-ins, login throttles and admin rate limits.** Also in process
  memory, so a restart signs every client out and clears the throttles. Clients
  sign in again from the normal login page.
- **Cached carrier number list.** Dropped and re-read from Telnyx on the next
  page view.
- **Durable across a restart:** checklist steps (with Postgres configured), call
  state and booking intent, emergency alerts, the report outbox with its
  per-sink claims, job statuses and every customer text event.

One replica is part of this design. With two replicas the in-memory pieces are
per replica: a portal session or a price quote created on one is missing on the
other, a logout only revokes on the replica that served it, and the slot-booking
lock is per process, so two replicas could book the same slot for two callers.
Do not scale past one replica until sessions and quotes move to durable storage
and booking has a cross-replica guard.

## What the calls page does not show

The calls page is a record of what the app saved about the calls it handled. It
is not a record of the phone line, and it is not proof that anyone was told
anything. Before treating an empty or quiet page as "nothing happened", know the
five edges.

- **A call with no saved report is not on the page.** A hard kill mid-call, a
  crash in reporting, or a call the carrier routed somewhere else leaves nothing
  to show. The carrier's own call log is the only record that the phone rang. That
  is the first place to look when a caller says they rang and the page is empty.
- **The page shows the newest 50 calls** (the admin calls table shows up to 200).
  An older call is not lost, it is out of the window; search the shop's records or
  the carrier log rather than concluding it never happened.
- **Only what the app sent is recorded.** An alert a person sent by phone, or a
  text sent from the carrier's portal, does not appear against the call. A call row
  with no alert means the app sent none; it does not mean nobody was told.
- **"accepted" is the carrier taking the message, not the phone showing it.** The
  owner alert records the result of the send, and no delivery receipt is applied
  to it, so nothing on the page proves it reached a handset. The customer-text and
  chat paths do apply the carrier's receipts where it sends them, so their status
  can move past accepted; the owner alert cannot.
- **The queue folds rows after seven days.** A folded row was never resolved, it
  only stopped being a task. Anything still wrong after a week belongs in a
  decision, not in the queue.

## One call, two carriers

A call is one thing to the caller and two systems to us. OpenAI direct SIP carries
the call: it decides whether to accept, holds the sideband the assistant speaks
over, and is the only source of the end signal that writes the report. Telnyx
carries the leg and its events are acknowledged, not acted on beyond the two
below. The app stores no mapping between a Telnyx leg id and the OpenAI session,
so it cannot treat a Telnyx event as the end of a call.

- **`call.answered`** starts the loopback clip (test calls only) and call
  recording, when each is configured. Both commands carry a `command_id` derived
  from the action and the leg id, which Telnyx ignores on a repeat, so a
  redelivered webhook cannot start a second recording or a second playback.
- **`call.hangup`** changes nothing in the app. The caller hanging up reaches us
  as an OpenAI end event; that event is what writes the report. If it is lost, the
  call is ended by `PHONE_MAX_CALL_SECONDS` (or the shop's `max_call_seconds`),
  which hangs up the leg and reports `max_duration`. A call that looks stuck
  therefore ends at the cap rather than never: check the carrier's call log for
  the leg and the calls page for a `max_duration` report before treating it as a
  fault.
- **Who hangs up the leg.** Teardown hangs up the leg on every end reason except
  a caller-ended call, a transfer already requested, and the not-owner, accept
  failure, attach failure and sideband-lost paths, which transfer or hang up
  themselves. A transfer in flight is left alone so the caller is not cut off
  mid-refer.
- **Recording attach is a separate question.** A recording comes back keyed by
  Telnyx ids and is matched to a call by the selector in the recording gate above.
  That match cannot prove the recording belongs to the call when the same caller
  redials, which is why playback stays behind that gate.

## What is still manual

- Buying numbers, creating profiles and filing verification are portal work
  with Mani's login. There is no self-serve signup, by design.
- The admin token has to be rotated if it is lost; it cannot be read back.
- Changing the shops file (as opposed to adding a shop on the page) needs a
  rebuild and an image-only redeploy, because the file ships inside the image.
- Unassigned and ambiguous texts wait for a person. They are never auto-answered.
