# Factory log: add-service-ordering

## 1. requirements · product-analyst · PASS · 2026-12-07T04:25Z
Change created with proposal.md + specs/service-ordering/spec.md delta: 6 MODIFIED baseline requirements (per-site decomposition, dual sync/async entry with one idempotent handler keyed on product order id, whole-order failure semantics, pre/post-PONR revision and cancellation propagation, TMF641 state machine + events) + 3 ADDED (TMF630 retrieval, clean 503 on catalog unavailability, authorization). 30 scenarios. Scope boundary vs orchestration (change 6) explicit: PONR determination, plan building, plan items and the coordinator stay in change 6. Judgment call: DecompositionFailedEvent + durable per-order failure report (board m-0326). validate --strict passes; board decisions m-0325..m-0327.
- Artifacts: openspec/changes/add-service-ordering/proposal.md, specs/service-ordering/spec.md
- Issues: none
- Decision: proceed to HLD (solution-architect) in the service-ordering worktree.

## 2. hld · solution-architect · PASS · 2026-12-07T04:40Z
HLD written: dual decomposition entry (hub-delivered ProductOrderCreateEvent + sync REST command) over one idempotent handler guarded by decomposition_run UNIQUE(product_order_id); rule evaluation via the delivered service-catalog decompositionEvaluation seam with fulfillability checks; whole-order all-or-nothing failure with durable report + DecompositionFailedEvent (subject = product order id); TMF641 state machine with 409s; PONR-aware revision/cancellation propagation (PONR consumed, never decided); five event types via transactional outbox + hub boundary. Board m-0325..m-0327 confirmed (m-0328); decisions m-0329/m-0330; ADR-0015 (REST-reads-with-own-M2M-identity / events-as-triggers, extends ADR-0009) — NOTE: number collides with party-account/inventory-sync/event-hub ADRs; renumber to 0015 at merge. Commit 1e14b5c.
- Artifacts: openspec/changes/add-service-ordering/design.md, docs/adr/0015-service-ordering-catalog-and-order-consumption.md
- Issues: none
- Decision: proceed to LLD (technical-designer) in the service-ordering worktree.

## 3. lld · technical-designer · PASS · 2026-12-07T05:45Z
Detailed design written (answers all seven HLD question groups) + two contracts: contracts/openapi/service-ordering.yaml (TMF641 serviceOrder/cancelServiceOrder + four marked Galaxy-extension operations; Redocly 0 errors) and contracts/asyncapi/service-ordering.yaml (five produced + four consumed events; @asyncapi/cli 0 errors). Six DSQL tables incl. decomposition_run UNIQUE(product_order_id); TMF641 state machine + signal/cancellation/revision-diff algorithms; read clients; manageServiceOrder Cedar; async consumer; outbox; CDK + five additive entries; 30-scenario traceability plan. Board decisions m-0332/m-0333 (TMF641 v4.2 shapes — no v5 OAS published; orderid = product order id; per-item monotonic PONR; business failure = committed 400). Answered m-0304 (m-0331). Red-flag m-0334: pre-existing lint error in the delivered event-hub.yaml AsyncAPI contract — factory to route.
- Artifacts: openspec/changes/add-service-ordering/design.md, contracts/openapi/service-ordering.yaml, contracts/asyncapi/service-ordering.yaml
- Issues: none blocking; m-0334 (pre-existing event-hub AsyncAPI lint error) routed to factory.
- Decision: proceed to threat model (security-reviewer) in the service-ordering worktree.

## 4. threat-model · security-reviewer · PASS · 2026-12-07T05:55Z
STRIDE threat model: 26 threats (T-1..T-26) across all new surfaces; verdict PASS, no blocker/major. Foundation closures re-verified in code. Two minors (owner technical-designer, board m-0335/m-0336): TM-SO-01 (§3.4 never inspects the read order's state — cancelled/terminal-order decomposition unspecified; fix: permanent no-op/409 behavior + classification tests); TM-SO-02 (productOrderId unbounded before URL interpolation/storage; fix: UUID/charset validation at every boundary + percent-encoding + traversal test). Async trust note accepted as AR-1 with forward obligation for changes 6/7 (decision m-0337). Commit 9685439.
- Artifacts: openspec/changes/add-service-ordering/factory/threat-model.md
- Issues: tm-1, tm-2 (minor, technical-designer)
- Decision: dispatch plan (delivery-planner) + technical-designer design/contract fixes for tm-1/tm-2 in parallel (no file overlap).

## 5. plan · delivery-planner · PASS · 2026-12-07T06:05Z
tasks.md: 26 owner-tagged verifiable tasks in 10 dependency-ordered groups (backend-developer 14, devops-engineer 4, test-engineer 5, tech-writer 3). TM-SO-01 in task 3.2, TM-SO-02 in 4.1/4.3/8.2 (implement threat-model guidance regardless of the parallel design amendment); AR-1 forward obligation in 9.1/9.3; scenario count corrected to 32 (design prose says 30; m-0339). Board decisions m-0338/m-0339/m-0340. Commit b0e86b3.
- Artifacts: openspec/changes/add-service-ordering/tasks.md
- Issues: none
- Decision: no plan checkpoint (fully automatic). Dispatch build: backend-developer groups 1–6 (14 tasks) and devops-engineer group 7 (3 tasks) in parallel; groups 8–10 belong to later stages.

## 6. design fix · technical-designer · PASS · 2026-12-07T06:15Z
Both threat-model minors resolved: TM-SO-01 — design §3.4 step 3 "State gate": permanent no-op for cancellation/final-state product orders (async log+ack, no run row; sync 409 StateConflict naming the state); residual cancel-after-read race recorded as accepted/bounded; §3.6/§11/§12 tests. TM-SO-02 — productOrderId format: uuid at every boundary with TMF 400, percent-encoded outbound segment (quote(id, safe='')), traversal-shape unit tests in §12; contract updated. Redocly + validate --strict pass; board m-0335/m-0336 answered, decision m-0342.
- Artifacts: openspec/changes/add-service-ordering/design.md, contracts/openapi/service-ordering.yaml
- Issues: none
- Decision: design amendments landed consistent with the build tasks' threat-model guidance; no re-dispatch needed.

## 7. build · devops-engineer · PASS · 2026-12-07T06:30Z (group 7)
Tasks 7.1/7.2 done (commit 835b2e7): five additive platform entries (ComponentIdentities registry, Identity manageServiceOrder Cedar action, EventHub outbox registry + dedupe-table exposure, ProductOrdering/ServiceCatalog audience) + Galaxy-dev-ServiceOrdering stack (API + consumer Lambdas with the §8 env split, delivery queue + DLQ + ESM, migration and hub-registration custom resources, three Cedar policies, least-privilege IAM, three outputs). Infra lint/typecheck clean, jest 218/218, cdk synth nag-clean. Review-request m-0344. Root npm run check red only in services/service-ordering (backend in-progress, transient).
- Artifacts: infra/lib/service-ordering-stack.ts, infra/lambda/service-ordering-migrations/, infra/lambda/service-ordering-hub-registration/, infra/test/service-ordering-stack.test.ts, + platform stack edits
- Issues: none
- Decision: wait for backend-developer groups 1–6 before the test stage.
## 7. build · backend-developer · PASS · 2026-12-07T06:55Z (groups 1–6)
All 14 backend tasks done (9 commits): service-ordering component (TMF641) — dual-entry idempotent decomposition over decomposition_run UNIQUE(product_order_id), TMF641 state machine, PONR-aware revision/cancellation propagation, transactional-outbox events, SQS async consumer, TM-SO-01 state gate, TM-SO-02 productOrderId UUID validation. 369 unit tests pass; ruff + mypy --strict clean; both contracts lint clean. Replied in-thread to all 5 threads addressed to backend-developer (archived-change follow-ups m-0217/m-0302/m-0303/m-0307/m-0309, dispositioned for factory routing); review-request m-0350 posted.
- Artifacts: services/service-ordering/src/service_ordering/, services/service-ordering/{migrations,outbox,tests}/, services/service-ordering/{pyproject.toml,README.md}
- Issues: none blocking; archived-change follow-ups (m-0217 SEC-CPQ-01, CR-PO-01/02/05/07) dispositioned — factory to route as follow-up changes.
- Decision: build gate met (groups 1–7 all PASS). Dispatch test stage (test-engineer group 8).

## 8. test · test-engineer · PASS · 2026-12-07T07:55Z
Group 8 test hardening complete: contract 69/69 (Schemathesis + 59 explicit), security 57 pass, real-AWS 22 cloud legs written (run post-deploy 10.1, unticked), traceability 32/32 scenarios, coverage 92% service_ordering (every module >=85%), pip-audit clean / npm audit justified. Commits eeb6b59, d3ccfb5, d2c7985, 025b9f2.
- Artifacts: factory/test-report.md, tests/contract/*, tests/security/*, tests/integration/test_service_ordering_dev.py, services/service-ordering/tests/test_clients_transport.py
- Issues: test-1 minor (DEF-SO-01, technical-designer, contract-example null-member drift, cosmetic); test-2 minor (DEF-SO-02, backend-developer, nested mass-assignment diagnostic names container field). Pre-existing test-infra interference (m-0200) noted, factory-owned, not blocking.
- Decision: test gate met. Proceed to review (code-reviewer + security-reviewer in parallel). Minor defects DEF-SO-01/02 to be addressed in/after the review cycle.

## 9a. review-security · security-reviewer · PASS · 2026-12-07T08:05Z
Security review PASS, zero findings (b8deab4). All threat-model mitigations verified in shipped code: TM-SO-01 state gate, TM-SO-02 UUID/traversal at all four boundaries, authn on all 10 routes, fail-closed Cedar on every command, closed extra=forbid payloads, parameterized SQL only, secrets confined to Secrets Manager (sentinel tests), fixed-config outbound URLs (no SSRF), two-layer idempotency. Gates re-run: 383 service + 57 security + 69 contract tests, pip-audit clean, cdk-nag clean.
- Artifacts: factory/review-security.md
- Issues: none
- Decision: awaiting code-reviewer; both PASS -> docs stage.

## 9b. review-code · code-reviewer · CHANGES_REQUESTED · 2026-12-07T08:10Z
Code review: suites re-run green (unit 383, contract 69, security 57, mypy --strict, openspec valid), all 8 risky spots checked. One MAJOR: CR-SO-01 — propagate_cancellation plans from a service-order state read in a separate earlier transaction and applies an unconditional UPDATE, so a concurrent state change can be silently overwritten with a disallowed transition (violates design §2 OCC + threat-model T-16). Minors: CR-SO-02 (test-engineer, ruff on test_clients_transport.py), CR-SO-03 (backend, _bounded_sites silent drop), CR-SO-04 (backend, N+1 collection load, design-accepted follow-up). DEF-SO-01/02 confirmed. Review committed 4276f3d; findings m-0356..m-0359.
- Artifacts: factory/review-code.md
- Issues: CR-SO-01 major (backend), CR-SO-02 minor (test), CR-SO-03 minor (backend), CR-SO-04 minor (backend, follow-up), DEF-SO-01 (technical-designer), DEF-SO-02 (backend).
- Decision: build⇄review cycle 1. Dispatch backend-developer (CR-SO-01, CR-SO-03, DEF-SO-02), technical-designer (DEF-SO-01), test-engineer (CR-SO-02). Then regression re-run + code-reviewer re-run. CR-SO-04 noted as design-accepted follow-up.

## 9c. review-cycle-1 fixes · backend/test/technical · PASS · 2026-12-07T08:20Z
All review-cycle-1 findings fixed. CR-SO-01 (major, ddc5fa0): apply_cancellation re-loads the service order inside the caller's transaction, derives state from the fresh row, conditional UPDATE (WHERE id AND state), zero-row -> STATE_CONFLICT rollback; propagate_cancellation passes ids and catches conflict as clean no-op; 3 race tests. CR-SO-03: _bounded_sites logs dropped malformed place entries. DEF-SO-02: nested extra keys named by full loc path. CR-SO-02 (5b142ee, test-engineer): ruff format. DEF-SO-01 (d1f8b15, technical-designer): contract examples/descriptions aligned to omit-absent. CR-SO-04 left as design-accepted follow-up. Unit 389, contract 69, security 57 pass; ruff/format/mypy --strict clean.
- Artifacts: services/service-ordering/src/service_ordering/{cancellation,repository,decomposition,orders}.py, contracts/openapi/service-ordering.yaml, tests
- Issues: none outstanding (CR-SO-04 follow-up noted)
- Decision: re-run test-engineer (regression) + code-reviewer (re-review CR-SO-01). Security already PASS, not re-run.

## 9d. review-code re-review · code-reviewer · PASS · 2026-12-07T08:30Z (cycle 2)
CR-SO-01 (major) verified genuinely fixed in ddc5fa0: apply_cancellation re-loads the service order inside the caller's transaction, derives state from the fresh row, conditional UPDATE (WHERE id AND state), zero-row -> STATE_CONFLICT rollback; propagate_cancellation passes ids and catches the conflict as a clean no-op; three race tests prove re-plan/no-op/rollback, never an overwritten disallowed transition. CR-SO-03 + DEF-SO-02 fixed; CR-SO-02/DEF-SO-01 spot-checked green; CR-SO-04 design-accepted follow-up. Gates re-run: unit 389, contract 69, security 57, mypy --strict, ruff, openspec --strict all green. Board threads m-0356..m-0359 verified+resolved (d95f543).
- Artifacts: factory/review-code.md
- Issues: none (CR-SO-04 follow-up noted)
- Decision: code review PASS. Awaiting the regression re-test (test-engineer) to close the review stage; then docs. Note: test-engineer has uncommitted test-report.md + test_service_ordering_security.py changes in the worktree — left for their owner to commit.

## 9e. review stage complete · 2026-12-07T08:35Z
Regression re-run PASS (8b1a3fc): unit 389 (cov 92%), CR-SO-01 race tests 3/3, contract 69, security 57, combined 126, ruff/format/mypy --strict clean, openspec --strict valid. Code re-review PASS (d95f543) + security PASS (b8deab4). Review stage complete.
- Decision: proceed to docs (tech-writer). Deploy + 22 real-AWS legs blocked on expired aws-toolkit credentials (escalated).

## 10. docs · tech-writer · PASS · 2026-12-07T08:50Z
Docs complete (4e037cf): 9.1 component README (API surface, events, idempotency model, change-6 seams, T-13/AR-1), 9.2 Act-5 demo script (decomposition, idempotency, failure leg, status report/hold, PONR-aware cancellation; event legs marked blocked-on-redeploy per m-0082), 9.3 runbook §3j deploy + smoke + teardown + change-6 seam. CHANGELOG added, tasks 9.1-9.3 ticked.
- Decision: docs gate met. service-ordering build/test/review/docs all PASS; deploy + 22 real-AWS legs blocked on expired aws-toolkit credentials (escalated to human).

## 11. deploy · devops-engineer · CHANGES_REQUESTED · 2026-12-07T18:30Z
Deploy complete + healthy (six stacks, ServiceOrdering CREATE_COMPLETE, smoke green). Merged fix-event-hub-followups (4ba09fd) first so the EventHub redeploy keeps the deployed fixes. Demo dry-run 6/8 legs pass; legs 2+7 blocked by m-0437 (decomposition reads place[].id, product orders carry place[].code).
- Arbitration (factory, verified against contracts/openapi/product-ordering.yaml): service-ordering reads place[].code; product-ordering/CPQ do not change. backend-developer to fix + regression test.

## 12. build (m-0437 fix) · backend-developer · PASS · 2026-12-07T18:50Z
m-0437 fixed (d657c52) per arbitration m-0440: _bounded_sites reads place[].code as the canonical site id (id fallback; drop-with-warning for neither preserved). CPQ-shaped orders fan out to per-site CFS + RFS again. Two regression tests added. Unit 391, security 57, ruff/format/mypy --strict green. product-ordering contract + CPQ simulator untouched. m-0437 answered (m-0441), review-request m-0442.
- Decision: service-ordering re-deploy + demo re-run deferred until the event-hub IAM re-deploy lands (this branch carries an older event-hub snapshot; a concurrent deploy risks reverting the event-hub fixes).

## 13. deploy (re-deploy) · devops-engineer · PASS · 2026-12-07T19:20Z
Merged fix-event-hub-followups (9d98f2b) first so EventHub carries d21cee7/4be7462. Deployed Identity+EventHub+ServiceOrdering (all UPDATE_COMPLETE); restored shared-dev drift (Identity manageServiceOrder, EventHub sweeper IAM grants). Smoke green. Demo leg 2 (CPQ per-site: 3 CFS + 1 RFS) and leg 7 (PONR blocks cancel) both PASS — m-0437 fix confirmed on real AWS.
- New defect m-0443 (major, backend): event-hub deps.py:244 list_tags_for_resource(ResourceArn=) should be ResourceARN; D3 reconciliation ParamValidationError every run. Fold into fix-event-hub-followups as DEF-6.2-4.
- Decision: dispatch DEF-6.2-4 fix, then EventHub re-deploy, then task-6.2 re-run.

## 14. archive prep · factory · 2026-12-08T02:14Z
DoD check: all stages PASS (build/test/review/docs/deploy). Tasks 10.1/10.2 ticked as record-keeping — deploy-report sections 3/4/5/7 + R1-R7 record the endpoints, smoke green, demo legs and cost check. Task 8.3 (full real-AWS integration suite) remains: written-and-ready, deploy has now landed — dispatch test-engineer to run it against dev.

## 15. build (async-channel root cause + fix) · backend-developer · PASS · 2026-12-08T04:51Z
Root cause of the async-channel ClientError found: the CPQ simulator async path read the correlation id from the raw X-Correlation-Id header, defaulting to "" when absent; SQS rejects message attributes with empty String values (InvalidParameterValue), failing send_message. Fix (73fd545): use the active correlation context (get_correlation()) so the channel always carries a valid id. Explains the fast (~149ms) reproducible failure; the product-ordering async legs passed because their harness sent the header. Surgical redeploy of the CPQ simulator function + leg/full-suite verification dispatched to devops-engineer.
- Decision: on a green leg + full suite, tick task 8.3 and archive service-ordering.

## 16. deploy (CPQ simulator surgical redeploy + verify) · devops-engineer · CHANGES_REQUESTED · 2026-12-08T05:03Z
CPQ simulator surgically redeployed with the fixed bundle (73fd545) via update-function-code — LastUpdateStatus Successful, CodeSha256 VOffU1wh... matches. The async-channel fix is VERIFIED WORKING (SQS delivery succeeds; the InvalidParameterValue ClientError is gone). But the async leg still fails on a TEST-side defect (deploy-1, major, test-engineer, board m-0459): test_so_dev__async_channel requires rec[orderId] on an async submission, but the simulator async channel is fire-and-forget (design §5.3; _run_async returns orderId None; spec records channel marker + acceptance only). Full suite 20/22 (async leg = test defect; the sync-trigger leg flaked once, passed on isolated re-run). Committed 92d68d5; .deployed-cpq/ removed; deploy-report R9 appended.
- Decision: dispatch test-engineer to fix the async leg (obtain the product order id by polling product-ordering by externalId it-async-<run_id> or from the ProductOrderCreateEvent, mirroring the product-ordering async leg), re-run the leg + full suite, tick 8.3 if green.

## 17. test (async-leg test fix + full re-run) · test-engineer · PASS · 2026-12-08T05:12Z
Fixed the async-channel leg test-side orderId expectation (the simulator async channel is fire-and-forget by design §5.3) by resolving the created product order via its externalId through the product-ordering collection, mirroring the green product-ordering async-leg pattern. Async leg green (61.61s isolated, assertions unweakened); FULL real-AWS suite 22/22 green (320.24s); sync-trigger flake did not recur. Task 8.3 ticked; test-report updated. Commits 588cc8b + f3c0237; m-0459 answered + resolved.
- Decision: service-ordering DoD nearly met. Check which product-code changes landed after the review gate (m-0437 fix d657c52, CPQ simulator async fix 73fd545) for a final re-review before archive.

## 18. review-code (re-review: post-review product fixes) · code-reviewer · PASS · 2026-12-08T05:13Z
Re-reviewed d657c52 (place[].code per arbitration m-0440; id fallback; CR-SO-03 drop-logging intact; behavioral regression tests) + 73fd545 (active-correlation-context fix; no empty-value path remains repo-wide; no secrets involved). Both correct, no findings, no regressions. Gates re-run: service-ordering unit 391, cpq-simulator unit 209, ruff + mypy --strict clean on both. Addendum committed 2882dc7.
- Decision: service-ordering DoD met (build/test 22-22/code review PASS/security review PASS/docs/deploy PASS). Post-review changes are not security-relevant, so the original security review stands. Archive.
