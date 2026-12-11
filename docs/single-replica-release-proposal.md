# Candidate for a single-replica release

Proposal only. Do not push, redeploy, change scale, or enable a carrier feature from these notes.

- Keep Azure Container Apps in single-revision mode and configure min=1, max=1 on the candidate revision. This stops normal scale-out from splitting process-local portal sessions, quotes/rate limits, phone admission counters and the slot-booking lock (the lock that keeps two bookings in one process from taking the same slot). It does not make those values durable. Single-revision mode may provision the replacement before cutting traffic over: do not treat that transition as a guarantee that there is only ever one process.
- A single replica can still handle multiple concurrent requests, but has no scale-out or running peer to absorb a restart, peak, or failure. Do not count Azure's current HTTP scaler target (10 concurrent requests) as tested capacity, a phone cap, or a service guarantee. Load-test with offline fixtures and choose an explicit admission cap before relying on one replica. Deploy in a quiet window. A restart may end active calls, expire sessions/quotes and reset rate limit/admission counters.
- Build from a reviewed and tagged commit. Record the exact current image and scale settings, the immutable candidate image, and the rollback image/scale values before any rollout. Verify readiness and active image, current revision traffic, configured min/max, and current replicas after cutover. Confirm SMS is off with all dry-run flags preserved. No real call, text, carrier order or configuration change without separate permission. If health is red, restore the recorded image and scale, rather than depending on an old revision staying available.
- Number purchase requires the existing Postgres setup database and the `shop_number_orders` table. Validate startup creates the table using the approved DB role in an isolated test database first. No live migration was attempted. A missing store disables Buy; a failed claim sends no order. A claim is committed before the provider request and remains held even if the process stops. An order reference is shared with Telnyx for lookup; it is not a provider idempotency key. An uncertain, pending or failed order is never automatically retried; reconcile against Telnyx Number Orders using the saved reference before any separately approved action. The branch has no operator reset action.
- Booking write-ahead: the guarantee that an in-flight booking leaves an `unknown` intent to reconcile applies only when durable call-state storage is configured and working. `_save_booking_intent` returns success when `CALL_STATE_DATABASE_URL` is unset, so the tool proceeds without writing anything; a restart between the calendar call and the confirmed write then leaves no intent and no local record, and the calendar entry is the only trace. Keep slot booking off until durable storage is verified and the end-to-end booking path is exercised against it.
- Client-memory purge scope: the admin control clears the saved memory for one number, meaning this shop's saved facts, the stored text thread (the conversational memory, not the separate outbound SMS log), the consent row and its change-log rows. It does not delete the client. Saved call reports, job requests, the outbound SMS log (it keeps each sent body and its delivery status), any pending outbound draft, the shared contact list and anything the carrier holds stay, so it is not a full erasure and must not be described as one. The result reports only what the store confirms: when no consent store is configured the result says consent was not checked rather than that no row existed, a consent row is reported as removed only when a row existed and is gone afterwards, and a bounded message pass that stops early says messages may remain. Full erasure across every copy is a separate reviewed workflow, not this release.
- Approval gate before the purge control is used on real contacts: the consent ledger keeps a five-year required-retention line and also offers a control that removes that number's consent row. Those two statements have not been reconciled. Nothing here changes what the purge deletes, and no view is offered on whether five years is the right period or what it requires; the open question is which wins for a real contact, and it needs an owner decision (and counsel, if the owner wants one) before the control is used on a live number. Until then the control stays an admin tool for test shops.
- Number price confirmation requires the carrier's upfront and monthly prices and currency. The app rechecks the exact number before sending an order and stops if terms change or cannot be verified. The documented order request does not include a price lock, so this is a pre-order check, not an atomic carrier-side price guarantee. Keep portal purchasing off if a guaranteed price ceiling is required.
- Voice webhook: if recording or loopback playback depends on Telnyx Call Control, validate the public signing key before routing events. Do not touch recording, playback or SMS flags under a scale/image-only approval. Recording remains off until the [recording retention gate](first-client-runbook.md#release-gate-keep-call-recording-off) is verified.

## Follow-up: a bounded last-report lookup for larger shops

Tonight's build can check all retained reports for up to 12 shops with at most
50 retained reports per shop. Above the bound, Today and Queue use the recent
view, which cannot prove the shop had no phone reports. "No saved phone report
in the recent view" is not "no report ever" and is not a carrier traffic check.

The current schema orders its primary key by `(tenant, call_id)`, not by time.
In isolated Postgres, adding a 72-hour predicate and `LIMIT 1` still visited all
5,000 rows for the selected tenant, for either `created_at` or the report end
timestamp. Do not replace the current bound with that scan. Follow up with a
reviewed, indexed per-shop time field or other bounded read. Choose and label
the clock explicitly: report insertion time is not call end time. Verify the
plan with realistic volume and cover delayed reports, unusable timestamps and
empty windows. The new view should say "No saved phone report in the last 72
hours" (or the verified window), not "No report ever." No schema or index change
is part of this release candidate.

Azure documentation: https://learn.microsoft.com/en-us/azure/container-apps/revisions
Telnyx order status and customer reference: https://developers.telnyx.com/api-reference/phone-number-orders/create-a-number-order
