# Factory log: fix-event-hub-followups

## 1. requirements · product-analyst · PASS · 2026-12-07T02:08Z
Proposal + event-hub spec deltas for the two event-hub fixes (m-0082 eventType rule miss, m-0093 unsubscribe leaves orphan rules) and root pytest testpaths (m-0066). Commit ef0d9c8.

## 2. hld · solution-architect · PASS · 2026-12-07T02:42Z
HLD written. D1/ADR-0010: registration acknowledged (201) only after bounded two-stage activation check (probe-queue rule provisioned, DescribeRule-polled to ENABLED, end-to-end canary confirmed, target swapped; timeout compensates with DeleteRule + retire row → TMF-shaped 503 leaving nothing behind). D2/ADR-0011: unregistration removes the hub-owned rule (DeleteRule replaces DisableRule). D3: orphan-rule reconciliation pass in the existing 1-minute sweeper. D4/D5: root pytest hygiene (workspace members in root dev group, colliding test basenames renamed). Delivered topology reused unchanged. NOTE: ADR numbers 0010/0011 collide with party-account's and inventory-sync's; renumber to 0013/0014 at merge. Commit 7d7815c.
- Artifacts: openspec/changes/fix-event-hub-followups/design.md, docs/adr/0010-registration-acknowledged-only-when-delivery-active.md, docs/adr/0011-unregistration-removes-hub-owned-delivery-rule.md
- Issues: hld-1 (minor, product-analyst): m-0306 scope question — factory arbitrated on board (m-0309 decision): conservative reading adopted, m-0200 stays separate; thread resolved.
- Decision: proceed to LLD (technical-designer) in the event-hub-followups worktree.