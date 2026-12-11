# ServiceRing demo runbook (Mike demo, Sat Dec 5 ~4 AM IST)

> **Historical.** Written for the Dec 5 demo. Sections A-C describe that day and
> some of it is now out of date (the trial window ended Dec 6; the old
> `--remove-env-vars` rollback is superseded). For how the app runs today, read
> "Current state" first and treat the rest as a record.

## Current state (as of Dec 10)
- Live app: `servicering-hvac3`, resource group `servicering-rg`, koreacentral.
- Image tag is the commit id (`servicering-hvac:<sha7>`), never `latest`. Deploy is
  image-only: `az containerapp update -n servicering-hvac3 -g servicering-rg --image ...`
  Do not edit env vars in the portal Containers blade; it blanks secret values.
- Rollback: `scripts/release/rollback.sh` (one command, walks the tag ladder and
  health-checks). `LAST_GOOD` in that script is the last tag known healthy.
- SMS reply path ships OFF: `SMS_CHAT_AUTO_REPLY` unset (defaults off) and
  `SMS_CHAT_DRY_RUN` unset (defaults on, so nothing is texted).
- Keep recording off. See the [recording retention gate](first-client-runbook.md#release-gate-keep-call-recording-off).
- Health: `GET /health` returns 200; check it after every deploy. The same response
  carries `build`, the short commit the image was built from, so it answers "what is
  running" without opening the cloud console.
- Chat transcript dry run, no network, $0: `python -m app.sms_chat.dryrun --demo`

Onboarding a real shop (buy the number through acceptance): see
[first-client-runbook.md](first-client-runbook.md).

## Numbers
- +1 (317) 558-7752 = demo line (River City casual AI persona), connected to the
  Telnyx voice connection `openai-sip`
- +1 (877) 690-0871 = the toll-free client line, still on the Telnyx account
  (console checked 2026-12-10 6:10 PM IST: both numbers present, balance $4.60,
  $4.50 spent this month, auto-recharge off, toll-free verification still
  Waiting For Vendor). No shop record claims it, so nothing routes to it yet.
  An earlier note here said the toll-free was 888 676 3285 and had been
  released; that was wrong and is superseded by the console reading above.
- Admin dashboard: https://servicering-hvac3.gentlebeach-c40c14f7.koreacentral.azurecontainerapps.io/admin (owner dashboard token)

## Limits live now
- Per-call cap: 300 s (PHONE_MAX_CALL_SECONDS=300) on every call
- Idle watchdog: 30 s of silence ends the call (code default, no env override)
- Trial caps: feature deployed, not enabled on any tenant (admin Trial column shows "none")

## A. 888 business-name swap (after Manikandan picks the name)
1. Edit app/deploy/tenants.prod.json -> client tenant -> business.name
2. Commit to main, push, wait for CI green (builds servicering-hvac:<sha7>)
3. az containerapp update -n servicering-hvac3 -g servicering-rg --image serviceringacr.azurecr.io/servicering-hvac:<sha7> --set-env-vars DEPLOY_BUMP=<sha7>
   (`DEPLOY_BUMP` is what the Health screen shows; without it the page says
   "not set on this build" and nothing can prove which commit is live)
4. Verify: az containerapp logs show -n servicering-hvac3 -g servicering-rg --tail 30 (startup complete, durable stores initialized)
(No secret shortcut: TENANTS_JSON env is legacy/unused; tenant config ships in the image.)

## B. Trial on the client tenant (LIVE since Dec 4 12:54 IST, user OK 12:53)
- 30 total trial minutes (tenant-wide, all callers, counted from Dec 4 07:24 UTC), 5-min per-call cap, window ends Dec 6 07:24 UTC.
- Cost ceiling: 30 min x $0.067/min = $2.01 (toll-free rate incl. OpenAI).
- New calls after the cap/window hear: "Thanks for calling. We cannot take calls on this line right now. Please contact the shop directly." The caller is the shop's customer, so the message never mentions the trial, the cap or a bill; the trial state is on the portal for the shop.
- To extend or end a trial: edit the trial block (started_at/ends_at/max_minutes), push to main, redeploy.

## C. Rollback
Use the script, not a hand-typed command:
```
scripts/release/rollback.sh            # rolls back one step on the ladder
scripts/release/rollback.sh <sha7>     # rolls back to a specific image tag
```
It updates the image only, then polls `/health`. The old hand-typed variant
(`--remove-env-vars REALTIME_VOICE_MODEL` alongside `--image`) is retired: env
edits on a live container app are how secret values get blanked by accident.
:785a218 remains the last pre-Dec-4 image if you ever need it by name.
