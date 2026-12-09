# Factory log: add-inventory-sync

## 1. requirements · product-analyst · PASS · 2026-12-07T02:34Z
Created change with proposal.md and spec deltas: inventory-sync (5 MODIFIED baseline refined + 5 ADDED, 34 scenarios) and simulators (6 ADDED inventory-simulator requirements, 18 scenarios). Sync/async entries with one idempotent handler, per-type source-of-truth assignment, projection updated only after confirmation, fallout with bounded retries, cancellation before dispatch vs termination after PONR, TMF637/638/639 events. `npx openspec validate add-inventory-sync --strict` passes. Board decisions m-0301..m-0304 posted.
- Artifacts: openspec/changes/add-inventory-sync/proposal.md, specs/inventory-sync/spec.md, specs/simulators/spec.md
- Issues: none
- Decision: proceed to HLD (solution-architect) in the inventory-sync worktree.

## 2. hld · solution-architect · PASS · 2026-12-07T02:41Z
HLD written: TMF637/638/639 update lifecycle, sync+async entries over one idempotent handler with global UNIQUE(idempotency_key) guard, per-type source-of-truth assignment (unassigned type = 400, system clients cannot change assignments), dispatch through integration hub via three-part seam contract (invoke / signed callback / status poll) with test-scoped stub until skeleton change 7, projection updated only inside guarded sent→confirmed transaction, bounded retries → fallout with operator retry, PONR = dispatch with termination as new instruction, four events via inventory_sync_outbox + dedicated M2M publisher, inventory simulator per ADR-0008. Analyst decisions m-0301..m-0304 confirmed. New ADR-0012 (plain-Lambda + reconciliation-sweeper lifecycle, not durable execution) — NOTE: number collides with party-account's ADR-0012/0011; renumber to 0012 at merge. validate --strict passes. Commit 4ed7ae7.
- Artifacts: openspec/changes/add-inventory-sync/design.md, docs/adr/0012-inventory-update-lifecycle-plain-lambda-reconciliation-sweeper.md
- Issues: none
- Decision: proceed to LLD (technical-designer) in the inventory-sync worktree.

## 3. lld · technical-designer · PASS · 2026-12-07T03:09Z
Detailed design written (answers all seven HLD question groups) + three contracts: OpenAPI 3.1 inventory-sync API and inventory simulator (Redocly clean), AsyncAPI 3.0 four event types (asyncapi/cli clean). DSQL model (five tables + outbox, OCC hot spots), ADR-0012 plain-Lambda lifecycle, integration-hub seam (invoke / signed callback / status poll) with test-scoped stub, inventory simulator, CDK/IAM, error model, 52-scenario traceability plan. Board decisions m-0307 (dispatch semantics refinement of HLD D6), m-0308 (contract shapes), m-0309 (hub seam + simulator). Flagged spec-interpretation point (design §3.5): rejections permanent → immediate fallout; timeouts retryable bounded. Commits 617c894, 20e6bc6, a126fc9.
- Artifacts: openspec/changes/add-inventory-sync/design.md, contracts/openapi/inventory-sync.yaml, contracts/openapi/simulators/inventory.yaml, contracts/asyncapi/inventory-sync.yaml
- Issues: none
- Decision: proceed to threat model (security-reviewer) in the inventory-sync worktree; include the §3.5 interpretation point in its inputs.

## 4. threat-model · security-reviewer · CHANGES_REQUESTED · 2026-12-07T03:25Z
STRIDE threat model written (31-row table, commit 62d25ba). §3.5 interpretation point reviewed and accepted (board m-0310). One major: TM-IS-01 — callback-HMAC secret shared across both confirmation legs and readable by the simulator's role → an external system can forge signed confirmations and flip the projection (owner technical-designer, board m-0311). Four minors: TM-IS-02 cancel-vs-inflight divergence (m-0312), TM-IS-03 unguarded simulator callbackUrl (m-0313), TM-IS-04 over-granted callback secret (m-0314), TM-IS-05 constant-time API-key compare (build-stage, backend-developer, m-0315).
- Artifacts: openspec/changes/add-inventory-sync/factory/threat-model.md
- Issues: tm-1 (major, technical-designer), tm-2/tm-3/tm-4 (minor, technical-designer), tm-5 (minor, backend-developer — build stage)
- Decision: send tm-1..tm-4 to technical-designer for design fixes, then re-run the threat model (cycle 1 of 2). tm-5 recorded for the build phase.

## 5. threat-model fix · technical-designer · PASS · 2026-12-07T03:35Z
All four findings fixed (commit 4b9825f): tm-1 callback-HMAC split into two legs (registry secret for simulator→hub-receiver; distinct receiver secret held only by hub/stub + API function); tm-2 divergence recorded (log + InventorySyncDivergence metric + fallout item); tm-3 CPQ url_guard on simulator callbackUrl at config-write and send; tm-4 callback-secret dropped from consumer/sweeper. Contracts updated, Redocly clean, validate --strict passes; board m-0311..m-0314 answered, decision m-0320.
- Artifacts: openspec/changes/add-inventory-sync/design.md, contracts/openapi/inventory-sync.yaml, contracts/openapi/simulators/inventory.yaml
- Issues: none
- Decision: re-run the threat model (security-reviewer), cycle 1 of 2.

## 6. threat-model · security-reviewer · PASS · 2026-12-07T03:45Z (re-run)
All fixes verified against 4b9825f: TM-IS-01 split confirmed (forward obligation: change 7's hub must adopt the registry-namespace secret, not duplicate); TM-IS-02/03/04 fixed; TM-IS-05 remains open as a build-stage minor (constant-time X-Api-Key compare, owner backend-developer). Board m-0311..m-0314 verified and resolved. Commit 4afb124.
- Artifacts: openspec/changes/add-inventory-sync/factory/threat-model.md
- Issues: tm-5 (minor, backend-developer, build stage)
- Decision: proceed to plan (delivery-planner); planner must add a build task for tm-5 and carry the change-7 forward obligation.

## 7. plan · delivery-planner · PASS · 2026-12-07T03:55Z
tasks.md: 33 owner-tagged verifiable tasks in 11 dependency-ordered groups (backend-developer 20, devops-engineer 5, test-engineer 5, tech-writer 3). tm-5 is dedicated task 7.3; change-7 forward obligation recorded in header, task 8.3 and runbook task 10.3; all 52 scenarios cited in verify lines, traced by task 9.4. Board decisions m-0325/m-0326/m-0327. Commit 5082640.
- Artifacts: openspec/changes/add-inventory-sync/tasks.md
- Issues: none
- Decision: no plan checkpoint (fully automatic). Dispatch build: backend-developer groups 1–7 (20 tasks) and devops-engineer group 8 (3 tasks) in parallel; groups 9–11 belong to later stages.

## 8. build · devops-engineer · PASS · 2026-12-07T05:00Z (group 8)
Tasks 8.1–8.3 done (commits 2c04a2a, f347157): additive platform entries (ComponentIdentities publisher, Cedar schema, sweeper outbox registry), Galaxy-dev-InventorySync + Galaxy-dev-InventorySimulator stacks with the TM-IS-01/04 secret+grant splits and the change-7 forward obligation, migration+seed lambda asset with parity-tested SQL. Infra checks green, 229 jest tests, cdk synth nag-clean. Review-request m-0334 posted.
- Artifacts: infra/lib/inventory-sync-stack.ts, infra/lib/inventory-simulator-stack.ts, infra/lambda/inventory-sync-migrations/, infra/bin/galaxy.ts, + platform stack edits and tests
- Issues: two build resolutions await technical-designer confirmation before deploy: m-0329 (submitter role created by the stack vs design §10 props) and m-0330 (sweeper built alias-free per event-hub precedent). Full npm run infra:check red only in services/inventory-sync (backend in-flight ruff, transient, m-0335).
- Decision: wait for backend-developer groups 1–7; then route m-0329/m-0330 to technical-designer for confirmation before the plan/test stages.

## 9. build · backend-developer · PASS · 2026-12-07T05:40Z (groups 1–7)
All 20 tasks done (commits b357745, b3de851, f0d271c, 0369622): services/inventory-sync (13 migrations, repository, domain state machine with §3.5 classification, dispatch TMF637/638/639 bodies, hub seam + test stub, 13 routes, dual-entry accept, updates/cancel/retry, projection/assignment/fallout, HMAC callback receiver with divergence recording, four outbox events, SQS consumer, reconciliation sweeper) + simulators/inventory (TMF target endpoints, idempotent apply, four scenarios, url_guard, admin control API, tm-5 constant-time API-key compare). 303 unit tests pass; ruff + mypy --strict clean. Review-request m-0337; red-flag m-0338 (pre-existing root pytest collection breakage). One recorded deviation: galaxyOrderId characteristic on outbound bodies (flagged for verification).
- Artifacts: services/inventory-sync/, simulators/inventory/
- Issues: none blocking; m-0329/m-0330 (devops build resolutions) still await technical-designer confirmation before deploy.
- Decision: build gate met. Dispatch test stage (test-engineer group 9) + technical-designer confirmation of m-0329/m-0330 in parallel.

## 10. design confirmation · technical-designer · PASS · 2026-12-07T05:50Z
All three items resolved (commit b385ab2): m-0329 submitter role CONFIRMED (stack creates galaxy-dev-inventory-sync-submitter with scoped grantSendMessages; design §10 corrected); m-0330 sweeper alias CONFIRMED (plain Lambda, function ARN, no alias per event-hub precedent/ADR-0012; design §7/§10 corrected); m-0337 galaxyOrderId deviation CONFIRMED as necessary (simulator item index + deterministic item id key on orderId; TMF637/638/639 v4 publish no order field; design §3.4 + simulator contract corrected). validate --strict passes.
- Artifacts: openspec/changes/add-inventory-sync/design.md, contracts/openapi/simulators/inventory.yaml
- Issues: none
- Decision: pre-deploy design confirmations done; wait for test stage.
## 11. test · test-engineer · PASS (local) · 2026-12-07T07:20Z
Group 9 local work complete and green: 9.1 contract (109 pass), 9.2 security (77 pass), 9.4 traceability (52-scenario matrix, coverage 93% inventory_sync / 89% inventory_simulator), 9.5 audits (pip-audit clean; npm audit justified). 9.3 real-AWS written (14 legs, cloud-marked) but NOT run — requires the deployed environment. validate --strict passes.
- Artifacts: factory/test-report.md, tests/contract/*, tests/security/*, tests/integration/test_inventory_sync_dev.py
- Issues: test-1 MAJOR (factory arbitration) — deployed stack sets GALAXY_HUB_SEAM='stub' but get_hub_seam() raises for non-http and the stub is never bundled, so the component accepts-but-does-not-dispatch until the integration-hub (skeleton change 7) exists; gates task 9.3 dispatch legs. test-2/3/4 minors (pre-existing CPQ conformance m-0344; collection filters unvalidated; simulator 400 shape + failureRate underflow).
- Decision: test gate met for local work; 9.3 + deploy BLOCKED on the integration-hub dependency. Escalating to human (hub HLD was cancelled). Minors test-2/3/4 routed as follow-ups.

## 12. review-security · security-reviewer · CHANGES_REQUESTED · 2026-12-07T16:45Z
Security review (4871dac): all threat-model mitigations verified in shipped code (TM-IS-01/04 secret+grant splits confirmed in synthesized IAM, HMAC callback receiver, tm-5 constant-time compare, url_guard, admin authz, parameterized SQL, closed payloads, secret hygiene, cdk-nag clean). One major finding: SEC-IS-01 — deps.get_hub_seam() wires HttpHubSeam without the M2M token_provider, so no Authorization header is sent; the delivered hub requires an M2M bearer + hub_caller gate on /invoke//poll, so every dispatch would 401 -> retryable -> fallout at the seam flip. Fix: pass token_provider=m2m.m2m_token_provider() + a Bearer-header test leg (board m-0348).
- Decision: batch SEC-IS-01 with the code-reviewer findings (still running) into one backend-developer fix dispatch, then re-run test-engineer (regression) + security-reviewer.

## 13. review-code · code-reviewer · CHANGES_REQUESTED · 2026-12-07T16:55Z
Code review (4f473b2): implementation closely matches specs/design/AGENTS.md (dual-entry idempotent accept, guarded transitions, projection-after-confirmation, TMF630, DSQL discipline, split-secret callback topology, deterministic simulator all well executed; 219+84 unit, 90 contract, 19 conformance, 77 security green). One major blocks: REV-IS-1 (= SEC-IS-01) deps.get_hub_seam() builds HttpHubSeam without token_provider -> seam never sends the M2M bearer ADR-0016 + the hub /invoke//poll gate require -> task-10.3 flip would 401 every dispatch. Plus 3 minors (REV-IS-2 stale event bodies, REV-IS-3 dropped external_ref on inline-completed, REV-IS-4 timeout budgets no headroom) + 2 nits (REV-IS-5 sweeper docstring alias-live, REV-IS-6 simulator raw correlation header). All backend-developer (m-0349..m-0354).
- Decision: dispatch backend-developer for the full batch REV-IS-1..6 (subsumes SEC-IS-01); then re-run test-engineer (regression) + both reviewers (code + security requested changes).

## 14. build (review-cycle-1 fixes) · backend-developer · PASS · 2026-12-07T17:05Z
All six review findings fixed per finding: REV-IS-1/SEC-IS-01 (8330996) hub seam wires token_provider=m2m.m2m_token_provider() + header-assertion tests; REV-IS-2 (fc82a02) events built from committed row; REV-IS-3 (ee4b102) inline-completed persists SoT external_ref; REV-IS-4 (d0e81ba) configurable seam timeout (GALAXY_HUB_TIMEOUT_S, 10s default < 30s fn); REV-IS-5 (159e65f) sweeper docstring; REV-IS-6 (75d0f8d) simulator validated correlation. Suites green: 225+86 unit, 90 contract, 19 conformance, ruff, mypy. Security 75/77 — two PRE-EXISTING test-helper failures (tests/security _secret_scopes crashes on CDK Fn::Join ARN dicts; security property holds in templates, manually verified) routed to test-engineer via red-flag m-0363 (tests/ out of backend scope). Threads m-0348..m-0354 answered; review-request m-0364.
- Decision: dispatch test-engineer regression (incl. the m-0363 test-helper fix so security goes green), then re-run both reviewers (code + security requested changes).

## 15. test regression (post review-fixes) · test-engineer · PASS · 2026-12-07T17:15Z
Regression re-run green (46e0412): all 11 REV-IS pinning tests pass; full local suites hold (225+86 unit, 90 contract, 19 conformance, 160 security, ruff/format + mypy clean on changed workspaces, openspec --strict valid, coverage 93%/89%). m-0363 test-helper defect fixed — _secret_scopes now flattens CDK Fn::Join/Fn::Sub ARN intrinsics + wraps single-dict Resources, so TM-IS-01/TM-IS-04 read the real ARNs and pass (secret-split property holds as built). m-0363/m-0364 answered + resolved; review-request m-0370.
- Decision: re-run both reviewers (code + security requested changes) in parallel to close the review loop.

## 16. review-security cycle 2 · security-reviewer · PASS · 2026-12-07T17:25Z
Security re-review PASS (3ae098a): SEC-IS-01 genuinely fixed — deps.get_hub_seam() wires HttpHubSeam with token_provider=m2m.m2m_token_provider() (8330996), bearer sent on both /invoke + /poll, header-assertion tests pin it; m-0363 helper fix (46e0412) makes TM-IS-01/TM-IS-04 read real ARNs and pass. Suites green: security 160/2 cloud-skip, inventory-sync 225, simulator 86. m-0348 answered (m-0371). No new findings.
- Decision: awaiting code-reviewer cycle 2; both PASS -> docs.

## 17. review-code cycle 2 · code-reviewer · PASS · 2026-12-07T17:35Z
Code re-review PASS (d84689b): all six cycle-1 findings genuinely fixed — REV-IS-1 (hub seam wires M2M bearer, header-assertion tests on /invoke + /poll), REV-IS-2 (events from committed row), REV-IS-3 (inline-completed persists SoT external_ref, event id = SoT item id), REV-IS-4 (configurable seam timeout 10s < 30s budget), REV-IS-5 (sweeper docstring), REV-IS-6 (simulator validated correlation). Suites re-run green (225+86 unit, 90 contract, 19 conformance, 77 security, ruff clean). No new findings. REVIEW GATE MET (code PASS + security PASS).
- Decision: proceed to docs (stage 10, tech-writer + demo script).

## 18. docs · tech-writer · PASS · 2026-12-07T17:45Z
Docs complete: 10.1 component READMEs (inventory-sync 13-op API, lifecycle, dual-entry idempotency, hub seam + stub retirement, split callback-secret topology, reconciliation sweeper, events, env vars, forward obligations; inventory simulator README); 10.2 demo script (proposal demo story ~5 min, dispatch legs gated on m-0345 hub-seam dependency); 10.3 runbook §3j deploy/smoke/ops + §5 teardown (explicit M2M client/secret removal, change-7 handover). CHANGELOG added, tasks 10.1-10.3 ticked, review-request m-0379.
- Decision: inventory-sync build/test/review/docs all PASS. Queued for deploy (stage 11) — AWS-blocked AND sequenced behind integration-hub deploy (seam flip task 10.3 / D16).

## 19. test (deploy-2 harness fix + suite re-run) · test-engineer · CHANGES_REQUESTED · 2026-12-08T04:54Z
Harness fixed (c4beea4): 5 tuple-unpack bugs in test_inventory_sync_dev.py — _get_instruction now returns (status, resource); ruff clean, 225 unit tests green. Suite now runs end-to-end: 9 pass / 1 skip / 4 fail — no leg fails on a harness error. Remaining failures are NOT harness bugs: TEST-IS-6 (major, devops) — the integration-hub system registry is EMPTY (X-Total-Count 0); design Migration Plan step 4 (register inventory-simulator in the hub registry) was never executed at deploy, so all dispatch legs fail with "no live registry entry inventory-simulator". Deliberately NOT populated from the suite (would mask the gap). TEST-IS-7 (minor, backend/event-hub) — intermittent 503 DeliveryActivationTimeout on listener registration (3/3 suite runs, standalone probe 3/3 OK); suspect provisioning.py rule-activation wait window, related to m-0082. Deploy tasks 11.1/11.2 ticked; task 9.3 stays unticked until green.
- Decision: dispatch devops-engineer for TEST-IS-6 (register inventory-simulator + inventory-simulator-2 via the hub management API AND codify it in a seed so it is reproducible); then re-run the suite. TEST-IS-7 (minor) assessed after.

## 20. deploy (TEST-IS-6: hub-registry registration) · devops-engineer · CHANGES_REQUESTED · 2026-12-08T06:24Z
TEST-IS-6 RESOLVED: the inventory-simulator hub-registry entry is live + resolves (reject dispatch leg reaches the simulator; UNKNOWN_SYSTEM gone). Codified via committed idempotent scripts/register-inventory-simulator.py + a runbook step (a declarative seed CR is blocked by the manual hub-namespace API-key mirror — deploy-2 minor, factory follow-up; interim codification is the script + runbook). Verification surfaced a NEW separate defect: deploy-1 (major, backend-developer, m-0385) — the simulator 400s the inventory-sync dispatched body (lastError "target responded 400"); a direct POST with a valid TMF637 Product body returns 201. The registry entry is correct; this is a dispatch-body / hub-forwarding defect blocking every dispatch-dependent leg end-to-end. Suspects: services/inventory-sync/src/inventory_sync/dispatch.py (build_product_body) or the hub invoke body-forwarding path. deploy-3 (minor, factory): inventory-simulator-2 has no hub-managed secrets so the script skips it (assignment leg passes without it); create + register for the demo story.
- Decision: dispatch backend-developer to diagnose + fix deploy-1 (the dispatch-body defect) — the last major blocker for inventory-sync.

## 21. build (deploy-1 root cause) · backend-developer · CHANGES_REQUESTED · 2026-12-08T07:49Z
Root cause of the dispatch 400 found with live evidence: the 400 message is "a JSON object body is required" — the hub PinnedHttpClient._send (change/add-integration-hub, services/integration-hub/src/integration_hub/ssrf.py) frames the target call via the low-level http.client putrequest/putheader/endheaders(body) path and never sets Content-Length, so API Gateway delivers an EMPTY body and the simulator correctly 400s. Reproduced live: same body without Content-Length -> 400, with -> 201; hub /invoke -> "target responded 400". The dispatched body, the seam (M2M bearer already wired, m-0348) and the registry entry are all CORRECT — inventory-sync needs no change. Fix: set Content-Length in _send + unit test — belongs in change/add-integration-hub (exact fix + test in board m-0389; m-0385 answered m-0390). The backend-developer could not apply it (integration-hub worktree outside its write scope).
- Decision: dispatch backend-developer to the integration-hub worktree to apply the m-0389 fix (Content-Length in ssrf.py _send) + regression test (a minor bug fix restoring spec behavior — no OpenSpec change per §3.1); then devops surgical hub-router redeploy + inventory-sync dispatch-leg verification.

## 22. build (hub Content-Length fix applied) · backend-developer · PASS · 2026-12-08T07:51Z
Fix applied in the integration-hub worktree (40835aa): PinnedHttpClient._send now sets Content-Length when a body is present; 3 regression tests added; full unit suite green (291 passed), ruff + mypy --strict clean. (Board m-0389 id-collided across worktrees; the fix was applied per the handoff description + verified against the code; discrepancy noted as m-0772.) No redeploy performed.
- Decision: dispatch devops to surgically redeploy the hub router with the fix + re-run the full inventory-sync real-AWS suite (TEST-IS-6 registry + dispatch-body both fixed now); on green, tick 9.3 + archive inventory-sync.

## 23. deploy (hub redeploy + suite re-run) · devops-engineer · CHANGES_REQUESTED · 2026-12-08T08:09Z
Hub router surgically redeployed with the Content-Length fix (40835aa), verified live (CodeSha256 42LjJqW... matches; dispatch reaches the simulator — no UNKNOWN_SYSTEM / target-400). Full inventory-sync suite re-run: 4 fail / 9 pass / 1 skip — NOT green. The working dispatch unmasked 4 pre-existing defects: deploy-1 (minor, test-engineer) happy-path leg reads data.state/data.status instead of the contract data.event.product.status; deploy-2 (minor, test-engineer) timeout + late-confirm assert a global applied-count inflated by earlier legs (pass in isolation — cross-leg contamination); deploy-3 (MAJOR, backend-developer) simulators/inventory apply.py caches the permanent 409 under the Idempotency-Key (:294) + returns the cached original for a duplicate key (:218), so the operator retry (same key) gets the cached 409 and never confirms — blocks the operator-retry scenario. Suggested: cache only 2xx successes under the key. Deploy-report §9 committed 5a560c0; task 9.3 not ticked.
- Decision: dispatch backend-developer for deploy-3 (simulator idempotency fix + surgical simulator redeploy) FIRST (major, needs redeploy); then test-engineer for deploy-1/deploy-2 (test harness) + full suite re-run + test-report verdict; on green tick 9.3 + archive inventory-sync.

## 24. build (deploy-3: simulator idempotency) · backend-developer · PASS · 2026-12-08T08:13Z
Semantics confirmed vs design+spec: a rejected (409) update was never applied, so applied-exactly-once does not bind it and the operator-retry scenario requires a same-key re-attempt — only 2xx successes are cached. Fixed simulators/inventory apply.py to stop writing the IDEM record on the reject 409 (the 503/400 paths already skipped it); committed 649a700 with 2 pinning unit tests (2xx cached / 4xx-5xx not); simulator suite 88 green, ruff + mypy clean. Redeployed the InventorySimulator function surgically (CodeSha256 xFn1lKZ...q5ew= matches; Successful/Active). Operator-retry leg test_reject_scenario_creates_fallout_and_operator_retry_confirms PASSES (11.8s) — reject->fallout->retry->confirm now confirms, no cached-409 re-fail.
- Decision: dispatch test-engineer for deploy-1 (happy-path event extraction path) + deploy-2 (timeout/late-confirm cross-leg contamination) + full suite re-run + test-report verdict; on green tick 9.3 + archive inventory-sync.

## 25. test (harness fixes + full suite re-run) · test-engineer · PASS · 2026-12-08T08:17Z
Both harness bugs fixed (deploy-1: event state read from data.event.product.status per contract + orderid-scoped wait; deploy-2: applied-count assertions scoped per-leg by orderId; b0796ea). FULL real-AWS suite GREEN: 13 pass / 0 fail / 1 skip in 146s (the skip is the leg own pre-dispatch-cancel guard); TEST-IS-7 did not recur. Test-report cloud verdict flipped to PASS (73bbbf4); board answered m-0393..m-0396. Task 9.3 ticked by factory.
- Decision: inventory-sync DoD met except a quick re-review of the one post-review product change (simulator idempotency fix 649a700). Dispatch code-reviewer for it, then archive.

## 26. review-code (re-review: simulator idempotency 649a700) · code-reviewer · PASS · 2026-12-08T08:17Z
Re-reviewed 649a700: only 2xx cached under the idempotency key; reject/409, 503, 400 not cached, so same-key retries re-process; duplicate successes still return the original applied-once result. Both new tests pin the directions; simulator suite 88 green. No findings. Addendum committed f051347.
- Decision: inventory-sync DoD met (build/test 13-1-14/code review PASS/security review PASS/docs/deploy PASS). Archive — the last order-walking-skeleton change.
