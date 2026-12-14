# Factory log: allow-retired-versions-for-lifecycle-orders

## 1. requirements · product-analyst · PASS · 2026-12-14T07:32:21Z
Scoped by consolidation roadmap row 28 (D2 human decision 2026-12-12). Change created: proposal.md + surgical deltas product-ordering (MODIFIED catalog-validation requirement becomes action-aware; retired accepted for modify/delete, rejected 400 for add/noChange; 13 scenarios) and product-catalog (MODIFIED lifecycle-transitions split + ADDED per-state version-reference rule). Strict validation green. Decisions m-1467; coordination challenge m-1468 + addendum m-1471 routed to factory.
- Artifacts: openspec/changes/allow-retired-versions-for-lifecycle-orders/proposal.md,openspec/changes/allow-retired-versions-for-lifecycle-orders/specs
- Issues: m-1468 (major, factory arbitrated)
- Decision: Gate PASS; arbitrate m-1468/m-1471; dispatch HLD (solution-architect)
## 2. hld · solution-architect · PASS · 2026-12-14T09:39:04Z
HLD PASS: action-aware retired-version rule lands at the single existing change point domain.validate_item_version (fed the item TMF622 action) so sync/async/revision legs inherit it with all-or-nothing preserved; rejections keep the delivered TMF 400 shape (no new error code); catalog side spec-text-only (reads already expose lifecycleStatus); CPQ simulator exercises both legs + revision pair via additive seeded data. No ADR (no new pattern/service/deviation). validate green; m-1467 answered (m-1504), decision m-1509.
- Artifacts: openspec/changes/allow-retired-versions-for-lifecycle-orders/design.md
- Issues: none
- Decision: Gate PASS; dispatch LLD (technical-designer). Archive order #28→#22→#21.
