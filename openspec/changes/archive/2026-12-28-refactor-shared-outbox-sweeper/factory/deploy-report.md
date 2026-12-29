# Deploy report — refactor-shared-outbox-sweeper (dev, us-east-2)

**Stage:** deploy · **Date:** 2026-12-28 (US Eastern) · **Release command:**
`node scripts/release.mjs apply --target=dev` · **Verdict:** **PASS**

Released from `main` together with the other finished features. This report was
written by the reconciliation session, not by a factory run. The factory's
evidence receipts were issued on the feature branch before the merge, so
`evidence check` has nothing for `main`. The merged tree was checked by re-running
the package, contract, security, infra and UI suites.

## Stacks

The ten shared-tail emitters (ProductOrdering, ServiceOrdering, Orchestration,
InventorySync, PartyAccount, BillingBridge, ProjectManagement, ProductCatalog,
ServiceCatalog, ModelRegistry) plus IntegrationHub, IdentityAccess and
Notifications.

All are `UPDATE_COMPLETE`. The first run stopped at Orchestration: migration 0025
put a `CHECK` inside `ADD COLUMN`, which Aurora DSQL rejects. CloudFormation
rolled that stack back, and `f1aece7a` moved the checks to migrations 0045–0048.

## Smoke results

- **Events flow:** a dev order went from product order to service order, plan and
  completion, each step driven by an event published through the shared outbox.
  The notifications smoke (`scripts/smoke_notifications_deploy.py`) passes end to
  end.
- **Metric:** orchestration has `POWERTOOLS_METRICS_NAMESPACE=Galaxy`, and
  `PublishFailures` is live in that namespace. Orchestration recorded no failure
  during the smoke, so its own data point was not seen.
- **What the metric showed:** about 36 failures a minute, all from notifications
  and older than this release. Deadline-sweep events had an empty correlation id,
  which the hub rejects. Fixed with migration 0019 and a generated id.
  After release `7d861ece` the notifications outbox has 0 unpublished rows. It had
  38 stuck before.

## Cost and cleanup

No new resource has an hourly charge. Keep or tear down is the project owner's
decision. Teardown is `node scripts/release.mjs teardown --target=dev`, run by a
person in a terminal.
