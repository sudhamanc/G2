# Factory log: fix-event-hub-followups

## 1. requirements · product-analyst · PASS · 2026-12-07T02:08Z
Proposal + event-hub spec deltas for the two event-hub fixes (m-0082 eventType rule miss, m-0093 unsubscribe leaves orphan rules) and root pytest testpaths (m-0066). Commit ef0d9c8.

## 2. hld · solution-architect · PASS · 2026-12-07T02:42Z
HLD written. D1/ADR-0010: registration acknowledged (201) only after bounded two-stage activation check (probe-queue rule provisioned, DescribeRule-polled to ENABLED, end-to-end canary confirmed, target swapped; timeout compensates with DeleteRule + retire row → TMF-shaped 503 leaving nothing behind). D2/ADR-0011: unregistration removes the hub-owned rule (DeleteRule replaces DisableRule). D3: orphan-rule reconciliation pass in the existing 1-minute sweeper. D4/D5: root pytest hygiene (workspace members in root dev group, colliding test basenames renamed). Delivered topology reused unchanged. NOTE: ADR numbers 0010/0011 collide with party-account's and inventory-sync's; renumber to 0013/0014 at merge. Commit 7d7815c.
- Artifacts: openspec/changes/fix-event-hub-followups/design.md, docs/adr/0010-registration-acknowledged-only-when-delivery-active.md, docs/adr/0011-unregistration-removes-hub-owned-delivery-rule.md
- Issues: hld-1 (minor, product-analyst): m-0306 scope question — factory arbitrated on board (m-0309 decision): conservative reading adopted, m-0200 stays separate; thread resolved.
- Decision: proceed to LLD (technical-designer) in the event-hub-followups worktree.

## 3. lld · technical-designer · PASS · 2026-12-07T02:46Z
Detailed design written, answering all 8 HLD questions: D1 registration activation verification (probe queue galaxy-eventhub-<env>-probe, DescribeRule poll ≤5s + canary long-poll ≤12s inside 20s budget, target swap PutTargets(consumer)→RemoveTargets(probe), compensation DeleteRule + retire row → TMF-shaped 503 DeliveryActivationTimeout with idempotency key unconsumed); D2 DeleteRule replaces DisableRule on unregister + IAM grant swap; D3 sweeper orphan-rule reconciliation (ListRules + tag check, consumer-scoped DSQL lookup on existing idx_event_subscription_consumer, per-rule containment, after outbox sweep); D4/D5 pytest hygiene (root dev group gains all 11 workspace members + pyyaml/moto; rename table for 8 colliding test-module groups + fakedb/principals shadowing). Contract touch-up (description-only + 503 example) lints clean; validate --strict passes. Deviation flagged: real-AWS forced-timeout check replaced by unit-fake coverage (decision m-0312). Commit a8ea9da.
- Artifacts: openspec/changes/fix-event-hub-followups/design.md, contracts/openapi/event-hub.yaml
- Issues: none
- Decision: proceed to threat model (security-reviewer) in the event-hub-followups worktree.