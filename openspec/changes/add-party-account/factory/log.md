# Factory log: add-party-account

## 1. requirements · product-analyst · PASS · 2026-12-07T01:51Z
Created change with proposal.md and spec deltas (party-account, simulators). Scope decisions on board m-0301. Commit d7206d6.

## 2. hld · solution-architect · PASS · 2026-12-07T02:39Z
HLD written: read-only TMF629/632/666 reference registry projected by pull-sync from the party simulator (scheduled + on-demand, sync-run failure isolation, last-known-good retention), order party-context resolution, idempotent interaction recording, PM scoping via delivered assignment mechanism keyed on system-of-record external id, TMF632 party-role events via component outbox. Party simulator per ADR-0008 shape. ADRs 0010 (projection sync pattern) and 0011 (scoping key) added. m-0301 answered in-thread; validate --strict passes.
- Artifacts: openspec/changes/add-party-account/design.md, docs/adr/0010-party-reference-projection-sync-pattern.md, docs/adr/0011-pm-scoping-keys-on-system-of-record-external-id.md
- Issues: none
- Decision: proceed to LLD (technical-designer) in the party-account worktree.