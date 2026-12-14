# Factory log: add-catalog-effective-dates-and-promotion

## 1. requirements · product-analyst · PASS · 2026-12-14T08:00:08Z
Scoped by consolidation roadmap row 21 (early-and-cheap per sequencing notes). Change created: proposal.md + strictly-additive deltas product-catalog (9 reqs) and service-catalog (9 reqs), ~60 scenarios: validFrom/validTo with activation gating and scheduled-expiry retirement reusing state-change events (OM-CAT-13), dev→test→prod promotion with independent approver and atomic application/rollback (OM-CAT-15), immutable config-change audit on read-only TMF630 collection (OM-CAT-17). Strict validation green. m-1468 answered in-thread (m-1489): ADD-only, no rebase needed. Decision m-1490.
- Artifacts: openspec/changes/add-catalog-effective-dates-and-promotion/proposal.md,openspec/changes/add-catalog-effective-dates-and-promotion/specs
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect). All 11 wave changes now past requirements.
## 2. hld · solution-architect · PASS · 2026-12-14T10:27:14Z
HLD PASS: effective dates as typed DSQL columns with activation gating (409) + per-component EventBridge Scheduler expiry sweep reusing delivered state-change events (ADR-0027, ~5.8k inv/mo vs 14M free → idle ≈ $0); dev/test/prod as catalog data with Cedar-forbid-enforced dev-only authoring + next-environment-only promotion applied synchronously in one atomic DSQL transaction, independent platform-admin approval, single-step most-recent-only rollback with internal retired→active exception (ADR-0026); immutable per-component audit on read-only TMF630 collection; PromotionStateChangeEvent via existing outbox. All deltas ADD-only per m-1476; archive order #28→#22→#21 respected. validate green; m-1490 answered (m-1540), decision m-1539 (asks #28 architect to verify rollback vs reference-eligibility — expected no-op).
- Artifacts: openspec/changes/add-catalog-effective-dates-and-promotion/design.md
- Issues: ADR 0026/0027 numbers collide with notification-service (renumber at cleanup); m-1539 cross-change verification to resolve before archive
- Decision: Gate PASS; dispatch LLD. ADR commit deferred to cleanup pass.
