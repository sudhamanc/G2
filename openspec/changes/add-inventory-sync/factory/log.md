# Factory log: add-inventory-sync

## 1. requirements · product-analyst · PASS · 2026-12-07T02:34Z
Created change with proposal.md and spec deltas: inventory-sync (5 MODIFIED baseline refined + 5 ADDED, 34 scenarios) and simulators (6 ADDED inventory-simulator requirements, 18 scenarios). Sync/async entries with one idempotent handler, per-type source-of-truth assignment, projection updated only after confirmation, fallout with bounded retries, cancellation before dispatch vs termination after PONR, TMF637/638/639 events. `npx openspec validate add-inventory-sync --strict` passes. Board decisions m-0301..m-0304 posted.
- Artifacts: openspec/changes/add-inventory-sync/proposal.md, specs/inventory-sync/spec.md, specs/simulators/spec.md
- Issues: none
- Decision: proceed to HLD (solution-architect) in the inventory-sync worktree.