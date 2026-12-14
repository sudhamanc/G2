# Factory log: add-catalog-effective-dates-and-promotion

## 1. requirements · product-analyst · PASS · 2026-12-14T08:00:08Z
Scoped by consolidation roadmap row 21 (early-and-cheap per sequencing notes). Change created: proposal.md + strictly-additive deltas product-catalog (9 reqs) and service-catalog (9 reqs), ~60 scenarios: validFrom/validTo with activation gating and scheduled-expiry retirement reusing state-change events (OM-CAT-13), dev→test→prod promotion with independent approver and atomic application/rollback (OM-CAT-15), immutable config-change audit on read-only TMF630 collection (OM-CAT-17). Strict validation green. m-1468 answered in-thread (m-1489): ADD-only, no rebase needed. Decision m-1490.
- Artifacts: openspec/changes/add-catalog-effective-dates-and-promotion/proposal.md,openspec/changes/add-catalog-effective-dates-and-promotion/specs
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect). All 11 wave changes now past requirements.
