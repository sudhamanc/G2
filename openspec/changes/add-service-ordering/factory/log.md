# Factory log: add-service-ordering

## 1. requirements · product-analyst · PASS · 2026-12-07T04:25Z
Change created with proposal.md + specs/service-ordering/spec.md delta: 6 MODIFIED baseline requirements (per-site decomposition, dual sync/async entry with one idempotent handler keyed on product order id, whole-order failure semantics, pre/post-PONR revision and cancellation propagation, TMF641 state machine + events) + 3 ADDED (TMF630 retrieval, clean 503 on catalog unavailability, authorization). 30 scenarios. Scope boundary vs orchestration (change 6) explicit: PONR determination, plan building, plan items and the coordinator stay in change 6. Judgment call: DecompositionFailedEvent + durable per-order failure report (board m-0326). validate --strict passes; board decisions m-0325..m-0327.
- Artifacts: openspec/changes/add-service-ordering/proposal.md, specs/service-ordering/spec.md
- Issues: none
- Decision: proceed to HLD (solution-architect) in the service-ordering worktree.