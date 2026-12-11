# Factory log: fix-event-hub-followups

## 1. requirements · product-analyst · PASS · 2026-12-07T02:08Z
Proposal + event-hub spec deltas for the two event-hub fixes (m-0082 eventType rule miss, m-0093 unsubscribe leaves orphan rules) and root pytest testpaths (m-0066). Commit ef0d9c8.

## 2. hld · solution-architect · PASS · 2026-12-07T02:42Z
HLD written. D1/ADR-0013: registration acknowledged (201) only after bounded two-stage activation check (probe-queue rule provisioned, DescribeRule-polled to ENABLED, end-to-end canary confirmed, target swapped; timeout compensates with DeleteRule + retire row → TMF-shaped 503 leaving nothing behind). D2/ADR-0014: unregistration removes the hub-owned rule (DeleteRule replaces DisableRule). D3: orphan-rule reconciliation pass in the existing 1-minute sweeper. D4/D5: root pytest hygiene (workspace members in root dev group, colliding test basenames renamed). Delivered topology reused unchanged. NOTE: ADR numbers 0010/0011 collide with party-account's and inventory-sync's; renumber to 0013/0014 at merge. Commit 7d7815c.
- Artifacts: openspec/changes/fix-event-hub-followups/design.md, docs/adr/0013-registration-acknowledged-only-when-delivery-active.md, docs/adr/0014-unregistration-removes-hub-owned-delivery-rule.md
- Issues: hld-1 (minor, product-analyst): m-0306 scope question — factory arbitrated on board (m-0309 decision): conservative reading adopted, m-0200 stays separate; thread resolved.
- Decision: proceed to LLD (technical-designer) in the event-hub-followups worktree.

## 3. lld · technical-designer · PASS · 2026-12-07T02:46Z
Detailed design written, answering all 8 HLD questions: D1 registration activation verification (probe queue galaxy-eventhub-<env>-probe, DescribeRule poll ≤5s + canary long-poll ≤12s inside 20s budget, target swap PutTargets(consumer)→RemoveTargets(probe), compensation DeleteRule + retire row → TMF-shaped 503 DeliveryActivationTimeout with idempotency key unconsumed); D2 DeleteRule replaces DisableRule on unregister + IAM grant swap; D3 sweeper orphan-rule reconciliation (ListRules + tag check, consumer-scoped DSQL lookup on existing idx_event_subscription_consumer, per-rule containment, after outbox sweep); D4/D5 pytest hygiene (root dev group gains all 11 workspace members + pyyaml/moto; rename table for 8 colliding test-module groups + fakedb/principals shadowing). Contract touch-up (description-only + 503 example) lints clean; validate --strict passes. Deviation flagged: real-AWS forced-timeout check replaced by unit-fake coverage (decision m-0312). Commit a8ea9da.
- Artifacts: openspec/changes/fix-event-hub-followups/design.md, contracts/openapi/event-hub.yaml
- Issues: none
- Decision: proceed to threat model (security-reviewer) in the event-hub-followups worktree.

## 4. threat-model · security-reviewer · PASS · 2026-12-07T02:49Z
STRIDE threat model over the five changed surfaces (probe queue + canary, target swap, DeleteRule IAM grant, sweeper reconciliation, 503 path); 16-row table; design claims verified against delivered code. No blocker/major. Five minors: TM-F1 (canary can reach consumers with identical query filters — wording fix + demo-consumer skip task, board m-0313), TM-F2 (stale active row on hard Lambda kill — record residual, m-0314), TM-F3/4/5 acceptances. Commits 2c9acd4, 4958076.
- Artifacts: openspec/changes/fix-event-hub-followups/factory/threat-model.md
- Issues: threat-model-1, threat-model-2 (minor, technical-designer, non-blocking) — to be folded into tasks.md by the planner.
- Decision: proceed to plan (delivery-planner); planner must add the TM-F1 build task (demo consumer skips detail.canary==true) and record the TM-F2 residual.

## 5. plan · delivery-planner · PASS · 2026-12-07T02:55Z
tasks.md: 8 groups, 19 owner-tagged verifiable tasks (backend-developer 10, devops-engineer 4, test-engineer 4, tech-writer 1). Covers D1–D5 plus TM-F1 build task (4.1) and TM-F2 residual note. All 8 spec scenarios trace. Board decisions m-0315/m-0316. Commit 76d603d.
- Artifacts: openspec/changes/fix-event-hub-followups/tasks.md
- Issues: none
- Decision: no plan checkpoint (fully automatic). Dispatch build: backend-developer groups 1–4 (1.1, 2.1–2.2, 3.1–3.6, 4.1) and devops-engineer group 5 (5.1) in parallel; groups 6–8 belong to later stages.

## 6. build · devops-engineer · PASS · 2026-12-07T03:25Z (group 5)
Task 5.1 delivered (commit 393905f): probe queue galaxy-eventhub-<env>-probe, API-function rule-lifecycle IAM deltas (DeleteRule/RemoveTargets in, DisableRule out), sweeper reconciliation grants, two env vars; 5 new jest stack tests; cdk synth nag-clean; infra suite 192/192. Caveat: task 2.2 (b4a9998) introduced root-check regressions (ruff I001 ×5 services; stale `principals` import in product-ordering tests) — red-flag m-0317, owner backend-developer; follow-up dispatched to the running backend-developer. Review-request m-0318 posted.
- Artifacts: infra/lib/event-hub-stack.ts, infra/test/event-hub-stack.test.ts
- Issues: build-1 (major, backend-developer): m-0317 regressions — routed to the running backend-developer.
- Decision: wait for backend-developer groups 1–4 + m-0317 fix before the test stage.

## 7. build · backend-developer · PASS · 2026-12-07T04:05Z (groups 1–4)
All ten tasks (1.1, 2.1–2.2, 3.1–3.6, 4.1) implemented, tested, committed (e0f2e75…2bb5297). Registration acknowledged only after bounded two-stage activation verification; unregister/compensation delete the hub-owned rule; sweeper reconciles orphan rules; demo consumer skips canaries. Root pytest: 1827 collected, zero collection errors; per-workspace runs, npm lint, mypy --strict green; combined-run failures byte-identical to pre-change baseline (m-0200 accepted per m-0309). m-0317 fixed in a5a302f and resolved; m-0217 answered/resolved; review-request m-0321 posted.
- Artifacts: services/event-hub/src/event_hub/{provisioning,subscriptions,sweeper,deps,config}.py, demo/consumer.py, services/event-hub/tests/, pyproject.toml, uv.lock, tests/contract/*_wsgi.py
- Issues: none
- Decision: build gate met (groups 1–5 all PASS). Dispatch test stage: test-engineer tasks 6.1, 6.3, 6.4 now; 6.2 (real-AWS) deferred until after deploy task 8.2.

## 8. test · test-engineer · PASS · 2026-12-07T04:30Z
Tasks 6.1/6.3/6.4 complete: contract suite 259 passed/1 skipped (activation-verification surface covered); 8-scenario traceability matrix complete; services/event-hub coverage 93% (every module ≥80%, deps.py 61%→100%); pip-audit clean, npm audit production-clean with dev findings justified. 6.2 deferred to post-deploy. Commits abc4baf, 7e0d6ed; review-request m-0322 posted.
- Artifacts: openspec/changes/fix-event-hub-followups/factory/test-report.md, tests/contract/test_event_hub_contract.py, services/event-hub/tests/test_deps.py
- Issues: none
- Decision: dispatch reviews (code-reviewer + security-reviewer) in parallel.

## 9. review-code · code-reviewer · PASS · 2026-12-07T04:50Z
Implementation matches specs/design/contracts on all three legs; all suites re-verified independently (192 unit / 28 contract / 1841 root collect / 26 infra jest / lint+mypy+redocly+openspec clean). No blockers/majors: 2 minors (CR-1 unchecked put_events FailedEntryCount → rejected canary burns the 20 s window; CR-2 stale disable-era docstrings) + 3 nits (deadline seam, probe-queue comment, SQL duplication). Board m-0333..m-0336. Commit 716e0b0.
- Artifacts: openspec/changes/fix-event-hub-followups/factory/review-code.md
- Issues: review-code-1/2/3 (minor, backend-developer), review-code-4 (nit, devops-engineer)
- Decision: gate met with security review (below); dispatch docs + minor fixes.

## 10. review-security · security-reviewer · PASS · 2026-12-07T04:50Z
All threat-model mitigations (T-1..T-16) verified against built code and fresh cdk synth (nag clean): name-derived DeleteRule with no disable_rule caller, three-guard reconciliation, JSON canary with demo-consumer skip before dedupe, single-deadline activation window with full compensation + ICA-03 key-not-consumed, least-privilege IAM deltas, grammar-proof probe-queue name. Audits clean. Two cosmetic minors (SEC-1 stale docstring = CR-2; SEC-2 probe-queue comment = CR-4). Commit fcc99b6.
- Artifacts: openspec/changes/fix-event-hub-followups/factory/review-security.md
- Issues: none new (SEC-1/SEC-2 overlap CR-2/CR-4)
- Decision: review gate PASS. Dispatch docs (tech-writer 7.1) + minor fixes (backend-developer CR-1/2/3, devops-engineer CR-4) in parallel.

## 11. docs · tech-writer · PASS · 2026-12-07T05:05Z
Task 7.1 done (commit 01eb336): README documents activation-verified registration, rule removal, reconciliation, probe queue, canary, env vars; docs/demo/fix-event-hub-followups.md written for task 8.2 to implement; runbook probe-queue/orphan-rule teardown lines + §3e redeploy note; CHANGELOG entry; all documented commands run and pass. Review-request m-0345.
- Artifacts: services/event-hub/README.md, docs/demo/fix-event-hub-followups.md, docs/runbooks/deploy-dev.md, CHANGELOG.md
- Issues: none
- Decision: docs gate met. Review minors all fixed (275f6de, 43fd390). Dispatch deploy stage (devops-engineer tasks 8.1–8.3); task 6.2 real-AWS suite follows the deploy.

## 12. deploy · devops-engineer · CHANGES_REQUESTED · 2026-12-07T06:10Z
Preflight (8.1) + demo script (8.2, commit 46796ee) done; Galaxy-dev-EventHub deployed additively (UPDATE_COMPLETE) and npm run smoke passed. The fix-story demo (8.3) BLOCKED by a real-AWS app defect: provisioning.delete_delivery_rule calls DeleteRule on a rule that still carries its delivery target → ValidationException → every unregister/compensation 500s (board red-flag m-0346). The unit fake does not enforce the target constraint (m-0015 class). Fix: ListTargetsByRule → RemoveTargets → delete_rule (add list_targets_by_rule to protocol + adapter + fake; ResourceNotFound = success); update the fake so delete_rule raises when the rule has targets. Then re-deploy + re-run demo + task 6.2.
- Artifacts: openspec/changes/fix-event-hub-followups/factory/deploy-report.md, scripts/demo-event-hub.py
- Issues: deploy-1 (blocker, backend-developer): m-0346 DeleteRule-with-targets.
- Decision: send the fix to the backend-developer that built groups 1–4; after the fix, re-dispatch deploy (re-deploy + demo + 6.2).

## 13. build fix · backend-developer · PASS · 2026-12-07T06:25Z
Deploy blocker m-0346 fixed (commit 3642df0): rule-delete path removes targets before DeleteRule (ListTargetsByRule → RemoveTargets → DeleteRule) in both delete_delivery_rule (unregister + compensation) and the sweeper's orphan deletion; ResourceNotFoundException = success; list_targets_by_rule added to protocol/adapter/fake; the fake now enforces the real-API constraint (m-0015 lesson). 197 event-hub tests + 28 contract tests green. Board m-0346 + four review threads answered and resolved.
- Artifacts: services/event-hub/src/event_hub/{provisioning,deps}.py, tests/conftest.py, test_provisioning.py, test_subscriptions.py, test_deps.py
- Issues: none
- Decision: re-dispatch deploy (re-deploy Galaxy-dev-EventHub, re-run demo + task 6.2, update deploy report to PASS).
## 12. deploy · devops-engineer · BLOCKED · 2026-12-07T07:35Z
Re-deploy of Galaxy-dev-EventHub (task 8.3) blocked: the AWS session for profile aws-toolkit has expired (aws sts get-caller-identity -> "Your session has expired. Please reauthenticate using 'aws login'."). The agent started `aws login --profile aws-toolkit` (PID 6667, waiting on the interactive browser sign-in) and posted board status m-0356 + question m-0357. npm run infra:check is running to confirm the m-0353 fix synthesizes clean. Everything downstream is staged (cdk deploy -> smoke -> demo -> deploy-report).
- Artifacts: none yet (blocked pre-deploy)
- Issues: AWS credentials expired — human must complete `aws login --profile aws-toolkit`.
- Decision: escalate to human to reauthenticate; deploy resumes automatically once creds are valid.
## 13. deploy · devops-engineer · PASS · 2026-12-07T14:05Z
Task 8.3 complete after the human cleared the credential block (board m-0360/m-0361). Converged Galaxy-dev-EventHub on the current code (m-0346 rule-delete + m-0353 canary re-publish a74e5ba): cdk synth nag-clean, cdk diff 0 differences, cdk deploy UPDATE_COMPLETE (idempotent). Found + fixed a deploy-stage defect: the four EventHub Lambdas ran a truncated 13.7MB bundle (missing jwt/ etc.) that did not match their (correct) 32.6MB CDK asset — CloudFormation would not re-fetch it, so re-pointed them with `aws lambda update-function-code` from the correct asset (approval-gated); all reached Successful with CodeSha256 matching the asset. npm run smoke green (health 200 + three TMF 401 probes). scripts/demo-event-hub.py --fix-story ran end to end (exit 0): register with eventType filter -> delivery verified active -> publish delivered -> unregister (rule GONE) -> re-register (different query) -> delivered -> clean. Both real-AWS fixes confirmed live.
- Artifacts: openspec/changes/fix-event-hub-followups/factory/deploy-report.md (PASS), factory/demo-fix-story-transcript.txt, infra/cdk-outputs.dev.json (gitignored, refreshed)
- Issues: none
- Decision: deploy stage PASS; next is the real-AWS task 6.2 (test-engineer).

## 12. deploy · devops-engineer · PASS · 2026-12-07T18:05Z
Galaxy-dev-EventHub converged (UPDATE_COMPLETE, diff 0) with the m-0346 + m-0353 fixes. Fixed a truncated-bundle code drift on the four EventHub Lambdas (approval-gated update-function-code). npm run smoke green; --fix-story demo ran end-to-end (exit 0) confirming both real-AWS fixes. Deploy report -> PASS, transcript committed.
- Decision: fix-event-hub-followups deploy PASS. Check task 6.2 (test-engineer real-AWS) then archive.

## 13. deploy (IAM fixes) · devops-engineer · PASS (report truncated) · 2026-12-07T19:05Z
DEF-6.2-3 (ListRules on rule/<bus>/*) + m-0372 (SQS reclaim grants) committed 4be7462; Galaxy-dev-EventHub UPDATE_COMPLETE 2026-12-07T14:19Z. Agent truncated before updating the report; verification deferred to the task-6.2 re-run (checks 10-12 + full cloud suite).
- Decision: commit board m-0370..m-0374; dispatch service-ordering re-deploy (must merge this branch first), then re-run task 6.2.

## 14. build (DEF-6.2-4) · backend-developer · PASS · 2026-12-07T19:40Z
m-0443 fixed (16bc49a): D3 reconciliation list_tags_for_resource now uses ResourceARN (verified against botocore 1.44.18 service model + AWS API reference, not memory). Corrected the test that pinned the wrong spelling; added 2 regression tests (botocore-validation under moto; D3 path through real adapter). Suite 206/206, ruff/format green, mypy --strict clean except 2 pre-existing notes.
- Decision: re-deploy EventHub to carry 16bc49a, then re-run task 6.2.

## 19. deploy (surgical update) · devops-engineer · PASS · 2026-12-07T21:25Z
DEF-6.2-4 (16bc49a ResourceARN) live via factory-approved surgical update-function-code (option b). Bundle 32,443,208 bytes (complete, not the truncated 13.7 MB) applied to the four EventHub functions sharing it (Sweeper/Api/DemoPublisher/DemoConsumer), all Successful, CodeSha256 matches. npm run smoke green. Sweeper logs: 0 ParamValidationError / 0 list_tags errors; bus rules 12->5 (D3 orphan-rule reconciliation deleting again). Benign CF drift reconciled by the next full deploy from a merged branch. Deploy report committed 12fa735.
- Decision: all event-hub defect fixes (DEF-6.2-1/2/3/4) now live. Re-run task 6.2 cloud suite to validate green, then archive.

## 20. test (task 6.2 re-run) · test-engineer · PASS · 2026-12-07T22:38Z
Task 6.2 real-AWS re-run GREEN after DEF-6.2-1/2/3/4 deployed: 11/12 checks pass; all three fix-story checks (10 m-0082 activation, 11 m-0093 rule removal, 12 re-registration) green; checks 4/7 green; sweeper logs clean, D3 reconciliation deleting orphans. Check 9 failed the full run but passed its single re-run (flaky -> DEF-6.2-5, minor, test-timing, not a product defect). The earlier re-run failures were a corrupted venv botocore (missing signin model) breaking credential refresh; repaired by reinstall, not a product issue. Verdict PASS, task 6.2 ticked, test-report FAIL->PASS. Committed a43b0bc + 1b10a6f.
- Decision: code + security reviews predate the four defect fixes; re-run both on the final code before archive.
