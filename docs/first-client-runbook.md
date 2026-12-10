# First client runbook: from "yes" to a live shop

Checklist for putting a real shop on the receptionist. Written 2026-12-10 from
what the demo line actually took, so every step here has been done at least
once. Work top to bottom: each step assumes the one before it.

**Who** means who does it:

- **us** - the assistant, working on Manikandan's accounts with his approval.
- **Mani** - Manikandan himself (decisions, money, anything needing his login).
- **Owner** - the shop owner, usually one phone call or one text to them.
- **Telnyx** - the carrier, waiting on their side.

**Cost** is what we were actually charged where we have a bill, and marked
"confirm" where we do not. Money moves only with Mani's approval.

## Before you start

- A decision from the owner: their shop name, service area, hours, timezone,
  services, the greeting, the number they want missed calls forwarded from, and
  the mobile that should get the text summaries. Nothing else is needed from
  them.
- The admin token for `/admin/shops`. It cannot be read back from the secret
  store, so if it is lost the shop cannot be created until it is rotated.

## 1. Buy the number

- **Who:** us (Mani approves the spend). Telnyx portal, Numbers, Buy number.
- **Cost:** toll-free quoted $2.00/month and we were charged $1.78 for the one
  bought on 2026-12-10. A local number is cheaper; confirm the price on the
  buy page before committing, since it varies by rate centre.
- **Why a dedicated number:** the shop's number is the routing key. A number
  shared with another shop cannot be told apart.
- **If skipped:** nothing else in this list has anything to point at.
- **Pick the kind on purpose:** toll-free needs carrier verification (step 5)
  before it can text. A local number skips that wait but is tied to one area
  code, which matters if the shop advertises a different one.

## 2. Assign the voice connection

- **Who:** us. Telnyx, the number's voice settings, connection `openai-sip`.
- **Cost:** $0 to assign. Calls are billed per minute by Telnyx and by OpenAI;
  the measured all-in figure on the toll-free trial was about $0.067 per
  minute including the model.
- **What it does:** `openai-sip` sends the call to OpenAI's SIP endpoint, which
  hands it to the app as a `live.transport.incoming` webhook. That is the only
  path by which a call reaches the receptionist.
- **If skipped:** the number rings into nothing (or the carrier's own default),
  and the app never sees the call. This is the single most common way a new
  number looks "broken".

## 3. Give the shop its own messaging profile

- **Who:** us. Telnyx, Messaging, create a profile named after the shop, then
  attach the number to it.
- **Cost:** $0.10/month to enable SMS on the number (about $1.10/month
  recurring with a toll-free number), plus roughly $0.013-0.016 per text
  all-in.
- **Why per shop:** the profile id is what the app uses to send as that shop.
  One profile shared by two shops means texts go out from the wrong line.
- **If skipped:** the shop can take calls but cannot text anyone, and the owner
  gets no summaries. Note the profile id; step 6 asks for it.

## 4. Create the shop in the admin

- **Who:** us, at `/admin/shops` on the live app.
- **Cost:** $0. No deploy, no restart: the shop is served within about five
  seconds of saving.
- **What to enter:** business name (the shop id is made from it), service area,
  hours, timezone, services, greeting, the shop's number from step 1, the
  owner's mobile, and the messaging profile id from step 3.
- **What it creates:** a shop record with its own number, owner number, context
  form, clients, jobs and call log, listed alongside the demo shop on the same
  page, with a switcher on the memory admin.
- **If skipped:** calls and texts to the new number reach the app with no shop
  to answer them. On a deployment with one shop that means the wrong shop
  answers; with two or more the call is refused as not in service, which is
  safe but is still a lost call.

## 5. File toll-free verification (toll-free numbers only)

- **Who:** us to file, Telnyx and the carrier registry to approve.
- **Cost:** $0.
- **What to send:** the shop's legal business name, address and a contact, and
  a sample of the message the shop will send (the appointment summary). The
  form asks for the business identity, not the product pitch.
- **Time:** days, not minutes. The Dec 2 request for the old 888 shows as
  verified in the portal; the request filed for the new number sat at
  "Waiting For Vendor", so plan on a wait and do not promise texting before it
  clears.
- **If skipped:** toll-free texts are filtered or blocked by carriers. Calls
  still work. Do not promise texting to the owner before this clears.
- **Local numbers:** skip this step.

## 6. Wire the profile's inbound webhook

- **Who:** us. Telnyx, the messaging profile, Inbound settings.
- **Cost:** $0.
- **Point it at:** the app's SMS webhook, `https://<app-host>/webhooks/sms-chat`
  for the client-facing agent. Owner summaries use `/webhooks/owner-sms` on
  their own profile.
- **If skipped:** the shop can send texts but nothing the caller or owner texts
  back ever arrives. This is silent: no error anywhere, just an empty inbox.
- **Reply path:** the SMS reply path ships off (`SMS_CHAT_AUTO_REPLY` unset,
  dry run on). A text that arrives is stored and shown in the admin, and is not
  answered. Turn it on deliberately, one shop at a time.

## 7. Owner's own OpenAI project (only if the shop brings its own key)

- **Who:** us, with the key from the shop or from Mani.
- **Cost:** the shop's own OpenAI spend, not ours.
- **What changes:** the tenant needs `openai_api_key` and
  `openai_webhook_secret` (as `env:` references), and its OpenAI webhook must
  point at `/webhooks/openai/<shop-id>`, not the shared `/webhooks/openai`.
- **If skipped, when the shop does have its own project:** the call is refused
  with a log line saying to configure the per-tenant webhook. Nothing answers.
- **If the shop uses our platform key:** skip this step entirely.

## 8. Forward the shop's calls

- **Who:** the Owner. Send them the exact code from
  [carrier-call-forwarding.md](carrier-call-forwarding.md).
- **Cost:** whatever their carrier charges, usually nothing for conditional
  forwarding. Their phone bill is theirs.
- **What to ask for:** forwarding on no-answer (and busy, if they want it), so
  their phone still rings first and the assistant catches what they miss.
- **If skipped:** the number is live but nobody calls it. Undo is one code
  (`*73`, `##61#`), which is what makes the trial safe to try.

## 9. Acceptance: one real text, one real call

- **Who:** us, with the Owner's phone.
- **Cost:** about $0.07 for the call minute, cents for the texts.
- **Text:** the Owner texts the shop number from their mobile. Check the
  message appears on `/admin/context?tenant_id=<shop-id>` under the contact,
  and that the consent line is recorded. With the reply path off, the expected
  result is "stored, not answered".
- **Call:** a mobile calls the shop number and talks for a minute. Check the
  call log and the report for that shop, and that the greeting and business
  details are the shop's own, not the demo's.
- **Unclaimed numbers:** with two or more shops, a call to a number no shop
  owns is refused rather than answered as the first shop. If a call is refused
  in testing, look for "No shop owns called number" in the logs: the number is
  missing from step 4 or the carrier is sending a number nobody claimed.
- **If skipped:** the shop looks live in the admin and is not live in the
  world. Every step above can be individually correct and still fail end to
  end, which is exactly what this step catches.

## What is still manual

- Buying the number, creating the messaging profile and filing verification
  are portal work with Mani's login. There is no self-serve signup, by design.
- The admin token has to be rotated if it is lost; it cannot be read back.
- Changing the shops file (as opposed to adding a shop on the page) needs a
  rebuild and an image-only redeploy, because the file ships inside the image.
