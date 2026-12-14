# Factory log: add-installed-base-read-and-adopt

## 1. requirements · product-analyst · PASS · 2026-12-14T07:32:21Z
Scoped by consolidation roadmap row 11. Change created: proposal.md + additive deltas inventory-sync (8 reqs: installed-base read, bulk adopt-existing with zero fulfillment work, batch state machine, events), product-ordering (3 reqs: lifecycle-order validation against installed base, new-orders-never-edits), simulators (1 req: seeded read surface, demo mechanism). Boundary with #12/#28/#25-26 explicit; strict validation green. Decision m-1470.
- Artifacts: openspec/changes/add-installed-base-read-and-adopt/proposal.md,openspec/changes/add-installed-base-read-and-adopt/specs
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect)
## 2. hld · solution-architect · CHANGES_REQUESTED · 2026-12-14T09:39:05Z
HLD written (design.md 840 lines: reads via delivered hub invoke seam served by inventory-sync, lifecycle intake validation both entries with clean-503/one-order-retry, OM-INV-04 on delivered final-state guards, adopt-existing as dedicated adoptionBatch via plain Lambdas+sweeper per ADR-0012 — no durable execution). One scope consequence: delivered hub seam cannot express filtered/paginated collection reads, so an additive integration-hub delta (ADR-0025 + drafted spec) is required and the proposal capability list must gain integration-hub.
- Artifacts: openspec/changes/add-installed-base-read-and-adopt/design.md,openspec/changes/add-installed-base-read-and-adopt/specs/integration-hub/spec.md
- Issues: hld-1 (major, product-analyst): add integration-hub to proposal Modified Capabilities + adopt drafted delta/ADR-0025; hld-2 (minor, technical-designer): renumber ADR-0025 if collides + verify envelope validation at LLD
- Decision: Route hld-1 to product-analyst (follow-up); hold LLD until HLD PASS. HLD run add-installed-base-read-and-adopt-hld-6c5ffd3c-c86f-4f17-ac38-65f80d31cdeb left open.
## 3. hld · solution-architect · PASS · 2026-12-14T10:18:00Z
HLD PASS (accepted after hld-1 fix): design.md (840 lines) — installed-base reads via the delivered integration-hub invoke seam served by inventory-sync (never projection-served); lifecycle intake validation on both entries with clean-503/one-order-retry; OM-INV-04 on delivered final-state guards; adopt-existing as a dedicated adoptionBatch surface running as plain Lambdas+sweeper per ADR-0012 (no durable execution — 1-year bound void by construction); additive integration-hub delta (ADR-0025 invoke query-parameter substitution) adopted by product-analyst into the proposal (hld-1 resolved, m-1517 closed). validate --strict green with the delta included.
- Artifacts: openspec/changes/add-installed-base-read-and-adopt/design.md,openspec/changes/add-installed-base-read-and-adopt/proposal.md,openspec/changes/add-installed-base-read-and-adopt/specs/integration-hub/spec.md
- Issues: hld-2 (minor, technical-designer, for LLD): renumber ADR-0025 if it collides + verify hub-boundary envelope validation accepts batch-scoped adoption events (no orderid); ADR-0025 Decision-item-5 wording nit (1→2 requirements) for cleanup
- Decision: Gate PASS; dispatch LLD (technical-designer).
