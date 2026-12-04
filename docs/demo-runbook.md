# ServiceRing demo runbook (Mike demo, Sat Dec 5 ~4 AM IST)

## Numbers
- +1 (888) 676-3285 = client line (real receptionist intake, cedar voice, gpt-live-1.1)
- +1 (317) 558-7752 = demo line (River City casual AI persona)
- Admin dashboard: https://servicering-hvac3.gentlebeach-c40c14f7.koreacentral.azurecontainerapps.io/admin (owner dashboard token)

## Limits live now
- Per-call cap: 300 s (PHONE_MAX_CALL_SECONDS=300) on every call
- Idle watchdog: 30 s of silence ends the call (code default, no env override)
- Trial caps: feature deployed, not enabled on any tenant (admin Trial column shows "none")

## A. 888 business-name swap (after Manikandan picks the name)
1. Edit app/deploy/tenants.prod.json -> client tenant -> business.name
2. Commit to main, push, wait for CI green (builds servicering-hvac:<sha7>)
3. az containerapp update -n servicering-hvac3 -g servicering-rg --image serviceringacr.azurecr.io/servicering-hvac:<sha7>
4. Verify: az containerapp logs show -n servicering-hvac3 -g servicering-rg --tail 30 (startup complete, durable stores initialized)
(No secret shortcut: TENANTS_JSON env is legacy/unused; tenant config ships in the image.)

## B. Trial on the client tenant (LIVE since Dec 4 12:54 IST, user OK 12:53)
- 30 total trial minutes (tenant-wide, all callers, counted from Dec 4 07:24 UTC), 5-min per-call cap, window ends Dec 6 07:24 UTC.
- Cost ceiling: 30 min x $0.067/min = $2.01 (toll-free rate incl. OpenAI).
- New calls after the cap/window hear: "Thanks for calling. This line's trial period has ended."
- To extend or end a trial: edit the trial block (started_at/ends_at/max_minutes), push to main, redeploy.

## C. Rollback (returns to pre-Dec-4 state)
az containerapp update -n servicering-hvac3 -g servicering-rg \
  --image serviceringacr.azurecr.io/servicering-hvac:785a218 \
  --remove-env-vars REALTIME_VOICE_MODEL
(Code default model is gpt-live-1; :785a218 = last pre-merge image.)
