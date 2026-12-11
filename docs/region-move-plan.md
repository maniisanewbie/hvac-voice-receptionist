# Region move: Korea Central to a US region

Prepared plan only. Nothing here has been executed. Every step is reversible
until step 7 (cleanup).

## Why

The app (`servicering-hvac3`, RG `servicering-rg`, Korea Central) talks to
OpenAI and Telnyx, whose endpoints are in the US. Per caller turn the app
makes several cross-Pacific round trips: Live delegation event delivery,
backend chat completions (possibly more than one with tool calls), Postgres
saves (2+ round trips each), Telnyx REST. At roughly 150-180 ms RTT that is
plausibly 300-700 ms of pure network time per turn. From a US region these
become 5-30 ms each. The phone audio path itself (Telnyx SIP to OpenAI GPT
Live) does not pass through the app, so call audio quality is unaffected.

## Pre-flight checks (run these first, read-only)

1. `az account list-locations -o table` and confirm the target region is
   available to this subscription. Student subscriptions can be restricted to
   specific regions; if only Korea Central is allowed, this plan stops here
   and the alternative is asking Azure support to enable a US region.
2. `az containerapp show -n servicering-hvac3 -g servicering-rg` and record
   the image reference, env vars, secrets, ingress settings, and the current
   CPU/memory allocation (needed for the cost estimate below).
3. Note where the image lives (ACR name or Docker Hub) so it can be pulled
   from the new region.

## Target layout

- Region: East US (or East US 2), near Telnyx US PoPs and OpenAI's primary
  US endpoints. Azure OpenAI is not involved; model access is account-side
  and region-independent.
- New resource group, e.g. `servicering-rg-us`, with its own Container Apps
  environment and a container app `servicering-hvac3-us`.
- Database: Aiven free-plan Postgres in a US region (e.g. `aws-us-east-1`),
  $0/month, same as today.

## Steps

1. Create the Aiven free-plan Postgres in a US region. Note its service URI.
2. Migrate data (the call-state, report-outbox, owner-SMS and emergency
   tables are small):
   `pg_dump "<current Aiven URI>" | psql "<new Aiven URI>"`
   Schema is also recreated idempotently at app startup, so a clean start is
   acceptable if no live state matters; dump/restore keeps continuity.
3. Create the new RG, Container Apps environment, and container app in East
   US with the same image and the same env vars/secrets, changing only
   `CALL_STATE_DATABASE_URL` to the new Aiven URI.
4. Smoke-test the new app directly on its FQDN (health endpoint, then the
   browser test channel if enabled).
5. Cutover: update the Telnyx webhook/connection URL to the new app's FQDN.
   No DNS change is needed; Telnyx calls the URL directly. Keep the old app
   running.
6. Place one real test call to the 317 number and verify end to end: answer,
   delegation latency in logs (`az containerapp logs show --follow` against
   the new app during the call, since history is not retained), call-state
   save in the new database.
7. Cleanup (only after step 6 passes and some soak time): delete the old
   container app and environment in Korea Central, then the old Aiven
   service. If anything fails before this, roll back by pointing the Telnyx
   webhook URL back at the old app, which was left running.

## Rollback

At any point before step 7: repoint the Telnyx webhook URL to the old FQDN.
State written to the new database during the test window is test-call data
only; production state stays in the old database until cutover.

## Cost quote

Steady state after cleanup should cost the same as today:

- Aiven Postgres: $0/month (free plan, both today and after the move). Watch
  the free-plan limits (single node, small storage); the current usage
  already fits them.
- Azure Container Apps (consumption plan), current published rates
  (learn.microsoft.com/azure/container-apps/billing, and the May 2025
  Apps-on-Azure billing blog): active $0.000024/vCPU-s + $0.000003/GiB-s;
  idle (min_replicas >= 1, replica inactive) vCPU drops to $0.000003/vCPU-s,
  memory unchanged; requests $0.40/million. Monthly free grant per
  subscription: 180,000 vCPU-s, 360,000 GiB-s, 2M requests.
  - With scale-to-zero (min_replicas=0): idle cost is $0; only active call
    time is billed, so expect single-digit dollars/month at current call
    volume, same as today.
  - With min_replicas=1 (faster cold start, the latency-relevant knob):
    example at 0.5 vCPU / 1 GiB requested, idle all month:
    0.5 vCPU x $0.000003/s + 1 GiB x $0.000003/s, about 2.59M s/month, comes
    to roughly $11.7/month, minus the free grant (about $5.4 of it) = roughly
    $6/month. Recompute with the real allocation from pre-flight check 2.
  - Regional price variation between Korea Central and East US is possible;
    confirm both in the Azure pricing calculator before executing.
- One-time migration cost: a few cents of bandwidth for the dump/restore;
  both stacks may run in parallel for the test window (free Aiven plan means
  the second database is $0; the second ACA app at min_replicas=0 is ~$0
  while idle).

Total expected delta: $0/month if scale-to-zero stays, about $6-12/month
only if min_replicas=1 is chosen for cold-start latency.

## Open decisions for the owner

- Whether the subscription can deploy to East US at all (pre-flight 1).
- Whether to keep scale-to-zero or pay ~$6-12/month for min_replicas=1 to
  remove cold-start delay on the first call of the day.
- East US vs East US 2 (no material difference for this app; pick whichever
  the subscription allows).
