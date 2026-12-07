# Factory log: add-service-ordering

## 1. requirements · product-analyst · PASS · 2026-12-07T04:25Z
Change created with proposal.md + specs/service-ordering/spec.md delta: 6 MODIFIED baseline requirements (per-site decomposition, dual sync/async entry with one idempotent handler keyed on product order id, whole-order failure semantics, pre/post-PONR revision and cancellation propagation, TMF641 state machine + events) + 3 ADDED (TMF630 retrieval, clean 503 on catalog unavailability, authorization). 30 scenarios. Scope boundary vs orchestration (change 6) explicit: PONR determination, plan building, plan items and the coordinator stay in change 6. Judgment call: DecompositionFailedEvent + durable per-order failure report (board m-0326). validate --strict passes; board decisions m-0325..m-0327.
- Artifacts: openspec/changes/add-service-ordering/proposal.md, specs/service-ordering/spec.md
- Issues: none
- Decision: proceed to HLD (solution-architect) in the service-ordering worktree.

## 2. hld · solution-architect · PASS · 2026-12-07T04:40Z
HLD written: dual decomposition entry (hub-delivered ProductOrderCreateEvent + sync REST command) over one idempotent handler guarded by decomposition_run UNIQUE(product_order_id); rule evaluation via the delivered service-catalog decompositionEvaluation seam with fulfillability checks; whole-order all-or-nothing failure with durable report + DecompositionFailedEvent (subject = product order id); TMF641 state machine with 409s; PONR-aware revision/cancellation propagation (PONR consumed, never decided); five event types via transactional outbox + hub boundary. Board m-0325..m-0327 confirmed (m-0328); decisions m-0329/m-0330; ADR-0010 (REST-reads-with-own-M2M-identity / events-as-triggers, extends ADR-0009) — NOTE: number collides with party-account/inventory-sync/event-hub ADRs; renumber to 0015 at merge. Commit 1e14b5c.
- Artifacts: openspec/changes/add-service-ordering/design.md, docs/adr/0010-service-ordering-catalog-and-order-consumption.md
- Issues: none
- Decision: proceed to LLD (technical-designer) in the service-ordering worktree.

## 3. lld · technical-designer · PASS · 2026-12-07T05:45Z
Detailed design written (answers all seven HLD question groups) + two contracts: contracts/openapi/service-ordering.yaml (TMF641 serviceOrder/cancelServiceOrder + four marked Galaxy-extension operations; Redocly 0 errors) and contracts/asyncapi/service-ordering.yaml (five produced + four consumed events; @asyncapi/cli 0 errors). Six DSQL tables incl. decomposition_run UNIQUE(product_order_id); TMF641 state machine + signal/cancellation/revision-diff algorithms; read clients; manageServiceOrder Cedar; async consumer; outbox; CDK + five additive entries; 30-scenario traceability plan. Board decisions m-0332/m-0333 (TMF641 v4.2 shapes — no v5 OAS published; orderid = product order id; per-item monotonic PONR; business failure = committed 400). Answered m-0304 (m-0331). Red-flag m-0334: pre-existing lint error in the delivered event-hub.yaml AsyncAPI contract — factory to route.
- Artifacts: openspec/changes/add-service-ordering/design.md, contracts/openapi/service-ordering.yaml, contracts/asyncapi/service-ordering.yaml
- Issues: none blocking; m-0334 (pre-existing event-hub AsyncAPI lint error) routed to factory.
- Decision: proceed to threat model (security-reviewer) in the service-ordering worktree.