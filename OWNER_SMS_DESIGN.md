# Owner SMS, implementation and activation checklist

Built on the existing FastAPI app, tenant registry, stored call reports, Postgres connection boundary and report outbox. This does not replace the voice engine or change calendar booking code.

## The simple flow

1. An operator provisions one shop number, one dedicated messaging profile and one owner number. The owner texts START once to opt in. No contact is subscribed by default.
2. The first attempted outbound SMS is a short introduction suggesting `[Shop name] Assistant` as an optional saved contact name. Owners choose any contact name they want; there is no fixed personal agent name. The introduction is durable and deduplicated for that shop/number/owner/profile binding. It counts against the same SMS budget. After a call, the owner gets a short summary from stored intake facts. It includes the callback as unverified, honest booking status, an eight-character Ref, and STOP instructions. No model is needed to format this SMS.
3. The owner replies with a question: calls today, calls yesterday, calls this week, calls over the last four weeks, Ref plus its code, show requests, how many orders, or settings. Optional natural-language parsing uses the small model below. Queries and answers stay inside the already-bound shop.
4. For a new service booking/job/order request, the bot asks one missing question at a time. The owner gets a preview and a one-use CONFIRM code, valid for ten minutes. Confirmation saves a staff request. It does not book a calendar, dispatch a technician, place a vendor order, spend money, or confirm availability.
5. Full request details are available in that shop's password-protected client dashboard, under Staff requests. DISCARD DRAFT clears an unfinished draft. STOP and the provider's standard opt-out keywords unsubscribe immediately. START/UNSTOP resume only this provisioned binding in the app.

A confirmed purchase draft is still only a draft for staff. This is not an unrestricted shopping or general-purpose personal assistant.

## Four-week context

The default is the rolling last 28 days ending at the question's timestamp, not the current calendar month. Today/yesterday/this week use the shop's timezone, including DST.

The read layer searches and counts every matching record before applying the SMS display limit. It covers stored call reports, call-booking requests with a submitted/failed/unknown/confirmed stored status, and owner-SMS staff requests. Calls and their JSON tenant identifier must both match. SMS requests have a tenant-scoped primary key. Names, phones, addresses and work descriptions can be searched through the typed parser or client request page.

An SMS lists only a few recent matches, identifies that limitation and preserves its qualification. The client request page shows full fields for up to 50 matching requests, with a search over the entire four-week window. Recorded timestamps are shown because requested times are preserved verbatim, not guessed or converted by a model.

The model selects a bounded intent and literal search text. Database queries and deterministic formatters supply the facts. We do not paste unlimited monthly transcripts into each prompt. No outside POS, accounting, vendor-order or CRM data is connected, and call/request counts are not completed-job, revenue, payment or fulfilled-order metrics. Older history remains subject to the existing storage policy but is outside SMS context.

## Model and cost

Default: `OWNER_SMS_MODEL=gpt-6-luna`, using the existing OpenAI/PydanticAI Responses integration and the resolved shop's OpenAI key. This was the lowest-priced non-deprecated OpenAI option verified for this existing integration on November 22, 2026. It is a candidate, not a claim that live conversation quality has been proved.

Official standard rates: $0.10/million input tokens and $0.50/million output tokens. Example, not a bill or measured usage: 2,000 input + 250 output tokens costs $0.000325 per parsed turn; ten such turns cost $0.00325, excluding SMS/carrier/number/registration/tax charges. Deterministic summaries, confirmations, consent handling and disabled-model fallback do not require an LLM request. A model call has one request, no retries, an eight-second default timeout and a 512-output-token limit; inference is off by default.

Cheaper legacy GPT-5 nano is marked deprecated by its model page, which recommends Luna for new cost-sensitive work. GPT-4.1 nano is marked shut down. Current Google pricing lists Gemini 3.1 Flash-Lite at $0.25/$1.50 and 3.5 Flash-Lite at $0.30/$2.50 per million input/output tokens. Older search snippets for cheaper Google models were not used as current availability evidence. Google's free tier has different data-use terms; no free-tier customer-PII processing was added.

Source pages:
- https://developers.openai.com/api/docs/models/gpt-6-luna
- https://developers.openai.com/api/docs/pricing
- https://developers.openai.com/api/docs/models/gpt-5-nano
- https://developers.openai.com/api/docs/models/gpt-4.1-nano
- https://ai.google.dev/gemini-api/docs/pricing?authuser=002

Mocked structured-output tests prove schema/boundary behavior, not real model accuracy. A real synthetic-data evaluation needs explicit paid-usage approval before claiming production conversation quality.

## Delivery and isolation

- Global send gate defaults off, dry-run defaults on, and each shop route defaults off.
- A separate messaging key is required. Voice credentials cannot silently become SMS credentials.
- Signed raw Ed25519 webhooks have a five-minute replay window and payload limits. Only a configured number/owner/profile tuple enters the queue. Unknown senders get no reply or paid inference.
- Each enabled shop needs a distinct messaging profile because Telnyx opt-outs apply across a profile's numbers. Do not mix unrelated shops/programs on one profile.
- START/STOP state is timestamp-monotonic and event/message deduplicated. STOP clears unfinished drafts and proposals. Provider-level opt-outs remain an additional control.
- The queue worker checks current shop configuration before processing and again after model work, before writes/replies. A changed route holds the message instead of moving it to a new audience.
- Postgres records an immutable outbound attempt before HTTP, serializes each shop's budget claims, and enforces a default 40 outbound parts and ten model requests per UTC day. Unknown outcomes are not automatically retried. A same-key/different-body or recipient binding is held.
- Each text is normalized to GSM-safe ASCII and at most two concatenated segments. Previews may shorten fields; full Unicode fields stay in the private request record/dashboard. Confirmation codes and status qualifications are never clipped by preview text.
- Provider acceptance is not delivery or proof the owner read it. Delivery-receipt reconciliation is not implemented.
- Tone changes are a separately provisioned option, limited to calm/friendly/formal/concise, require a one-use confirmation, and affect new calls only. SMS cannot change recipients, payment routes, safety rules or budgets.

The shipped deployment uses one application process and one sequential SMS worker. Do not scale SMS workers/replicas without adding per-shop conversation ordering/leadership and testing it. Interrupted processing is not replayed automatically; staff can inspect durable inbox/outbox state and ask the owner to send a new message. This is intentionally conservative about duplicate paid sends.

## Not activated

No number purchase, 10DLC/brand/campaign submission, real SMS, paid model call, paid dial, deployment, or Render resume is part of this build. Before a live test:

- Confirm provider/platform eligibility and each customer's registration requirements. An Indian founder must not assume US/Canadian sole-proprietor eligibility.
- Get approved number/profile/owner bindings, consent language and program-specific opt-in evidence. Configure the account's real Ed25519 public key and dedicated messaging key.
- Confirm current number, registration, recurring, carrier and per-segment prices. Two concatenated parts cost two outbound SMS segments.
- Verify the actual provider opt-out/auto-response configuration and that STOP remains active. Custom/provider/carrier responses may themselves send messages. Do not configure them without approval.
- Approve a bounded live test window and charges before changing off/dry-run gates or resuming the server. Verify inbound signature/routing, START, a synthetic summary, questions, STOP, model quality/latency and actual delivery separately.

Provider sources:
- https://telnyx.com/pricing/messaging
- https://telnyx.com/pricing/numbers
- https://developers.telnyx.com/docs/messaging/messages/receiving-webhooks
- https://developers.telnyx.com/docs/messaging/messages/advanced-opt-in-out
- https://developers.telnyx.com/docs/messaging/10dlc/isv-reseller-onboarding
- https://developers.telnyx.com/docs/messaging/10dlc/sole-proprietor

## Free checks

`tests/test_owner_sms.py`, `tests/test_owner_sms_context.py` and `tests/test_sms_text.py` use disposable local Postgres, generated local signature keys, mocked HTTP and a mocked structured model. No real provider credentials are needed. The wider suite remains the regression gate. See the final build report for the exact completed test count and any environment-only limits.
