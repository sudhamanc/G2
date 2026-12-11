# Factory log: add-project-reporting-and-appointments

## 1. requirements · product-analyst · PASS · 2026-12-09T05:32Z
TMF646 appointments (official v4 state enum, initialized-only reschedule), project jeopardy roll-up, exportable status reports. Delta stacks on #6's unarchived delta. validate --strict passes.
- Artifacts: proposal.md, specs/project-management/spec.md
- Issues: none
- Decision: proceed to HLD.

## 2. hld · solution-architect · PASS · 2026-12-09T05:36Z
Appointments under the delivered project-management API (ADR-0018 reschedule rule), read-time jeopardy roll-up, immutable snapshot status reports exported as presigned-URL PDFs (ADR-0019). No new stack/Cedar actions/hourly services.
- Artifacts: design.md (HLD), docs/adr/0018, docs/adr/0019
- Issues: none
- Decision: proceed to LLD.

## 3. lld · technical-designer · PASS · 2026-12-09T05:42Z
Detailed design + contracts: TMF646 appointment resource, jeopardy-summary read, status-report generate/export, two outbox events. Redocly-clean, matches #6 patterns (DSQL, IdempotencyGateway, Cedar scoping).
- Artifacts: design.md (LLD), contracts/openapi/project-management.yaml, contracts/asyncapi/project-management.yaml
- Issues: none
- Decision: proceed to lean threat sketch (FAST TRACK).

## 4. threat-model · security-reviewer · PASS · 2026-12-09T05:45Z
Lean pre-build STRIDE sketch: 13 risks with build mitigations. R1 (command-queue producer trust, major) → build tasks 6.1 + 7.1.
- Artifacts: factory/threat-model.md
- Issues: R1 (major, non-blocking) → board m-0919
- Decision: proceed to plan.

## 5. plan · delivery-planner · PASS · 2026-12-09T05:47Z
10 groups / 24 owner-tagged verifiable tasks. R1 split across consumer (6.1) + CDK queue policy (7.1). validate --strict passes.
- Artifacts: tasks.md
- Issues: none
- Decision: proceed to build (group 1 first).

## 6. build · backend-developer · PASS · 2026-12-09T06:08Z
Group 1 (contracts + scaffolding) complete: 1.1 contract lint + security details confirmed, 1.3 fpdf2 + closed Pydantic models with string-length caps (backend); 1.2 packages/api-clients scaffolded + extended project-management client generated (frontend). ruff/mypy --strict/pip-audit/tsc green.
- Artifacts: services/project-management/src/project_management/models.py, packages/api-clients/**
- Issues: none
- Decision: groups 2 (data) + 7 (infra) dispatched in parallel; groups 3-6 follow sequentially on the backend.
## 7. build · devops-engineer · PASS · 2026-12-09T07:18:32Z
Task 7.1 complete (commit e5fb68a): additive command queue + DLQ (R1 — no sqs:SendMessage grant anywhere, party-account T-12 pattern), command consumer function + least-privilege role, documents bucket, router's only-new S3 grant on project-reports/*, env per design §8. Jest 39/39 assert queue policy + role/env split + outputs; full infra suite 471/471, lint/typecheck clean, cdk synth nag-clean.
- Artifacts: infra/lib/project-management-stack.ts, infra/test/project-management-stack.test.ts, tasks.md (7.1 ticked)
- Issues: build-1 (minor, test-engineer): repo-wide infra:check fails on backend's in-progress repository.py (ruff) + pre-existing packages/agent-tracing ruff errors — outside task scope; re-run once groups 2-6 land
- Decision: Group 7 done. Backend groups 2-3 still running. Minor challenge m-0928 (five-verb idempotency grant vs design §7 three) routed to technical-designer; review-request m-0929 to test-engineer. Continue hygiene track; await backend groups 2-3.
## 8. build · backend-developer · PASS · 2026-12-09T07:24:50Z
Build groups 2-3 done (tasks 2.1, 2.2, 3.1, 3.2, 3.3): DSQL migrations 0021-0028; parameterized repository work functions for project_appointment/project_status_report with guarded OCC updates + project-scoped jeopardy roll-up; TMF646 state machine as pure functions (reschedule-only-while-initialized 409s, created_by from verified JWT sub); pure report snapshot/roll-up aggregation with scoping-before-aggregation; fpdf2 plain-text PDF renderer (write_html never called, AST-pinned). 80 new unit tests, 351 total pass; ruff/format/mypy --strict clean. Commits b4b8ec2, 0e90296, 6254e03, 783b715, 7253709.
- Artifacts: services/project-management/src/project_management/{repository,appointments,reports,pdf}.py, tests, tasks.md (2.1,2.2,3.1,3.2,3.3 ticked)
- Issues: none
- Decision: Groups 2-3 done. Remaining build: groups 4,5,6 (backend, build on these seams). Dispatch next. Review-request m-0931 to test-engineer; langfuse masking divergence m-0396 routed to agent-tracing owner (out of scope).
## 9. build · backend-developer · PASS · 2026-12-09T07:41:46Z
Build groups 4-6 complete (tasks 4.1-4.4, 5.1, 6.1): 9 appointment/jeopardy-summary/status-report routes with handler-side auth + fail-closed Cedar gate; two appointment events via same-transaction outbox (no orderid, assert_no_secrets); appointment command handlers with TMF646 state machine validated inside the DSQL transaction; report generate + effect-free PDF export (server-generated keys, 15-min presigned URLs never logged); SQS async command entry (closed envelope, R1 fail-closed, same Cedar decision per message, shared IdempotencyGateway, permanent/transient classification). 424 unit tests pass; ruff/format/mypy --strict clean per package. BUILD STAGE COMPLETE (groups 1-7).
- Artifacts: services/project-management/src/project_management/{router,reads,appointments,reports,events,commands,command_consumer}.py + tests, tasks.md (4.1-4.4,5.1,6.1 ticked)
- Issues: none
- Decision: Build done. Next: test stage (group 8: 8.1 contract, 8.2 security, 8.4 traceability; 8.3 real-AWS after deploy). Then full threat model + security review (fast-track), deploy, docs, archive (after #6 archives). Review-request m-0933 to test-engineer; R1 build side closed m-0932.
## 10. test · test-engineer · PASS · 2026-12-09T08:03:11Z
Build group 8 (test hardening) complete — tasks 8.1/8.2/8.4 done, 8.3 deferred to deploy per handoff. Contract tests cover the 9 new operations (Schemathesis + explicit error shapes); security tests carry R1-R13 through the real router + command consumer; traceability matrix maps all 24 delta scenarios (21 new/changed + 3 restated) to passing tests. Coverage 94% on project_management (threshold 80%); pip-audit clean incl. fpdf2 2.9.0 pin; npm audit's 22 findings pre-existing at branch base, dev/build tooling only, justified (red-flag m-0941). No production defects. Commits 989c5f2, e7ba507, d4d7002.
- Artifacts: factory/test-report.md, tests/contract/test_project_management_contract.py, tests/security/test_project_reporting_security.py, tasks.md (8.1,8.2,8.4 ticked)
- Issues: m-0941 (npm audit 22 pre-existing dev-tool findings, justified)
- Decision: Test PASS. Next: review stage (fast-track) — dispatch code-reviewer (mode code) + security-reviewer (full STRIDE threat model + security code review, verify every threat-sketch row with file:line) in parallel. Then deploy, task 8.3, docs, archive (after #6).
## 11. review-security · security-reviewer · PASS · 2026-12-09T08:25:01Z
Full post-build security gate complete. Every row of the pre-build lean threat sketch (R1-R13) verified against the delivered implementation with file:line evidence in factory/review-security.md — including R1 (command-queue producer trust: CDK makes NO sqs:SendMessage grant, consumer fails closed on malformed envelopes/principals/unknown commands, trust invariant pinned by tests, Cedar on every async message). Standard checks clean: authn on all 25 routes, parameterized SQL only, no eval/exec, secrets grep clean, pip-audit clean, npm audit --omit=dev 0 vulnerabilities, cdk synth + cdk-nag clean with documented suppressions. No findings.
- Artifacts: factory/review-security.md
- Issues: none
- Decision: Security review PASS. Awaiting code-reviewer (parallel). Once both PASS: deploy stage (9.1, 9.2), then task 8.3 real-AWS, docs, archive (after #6).
## 12. review-code · code-reviewer · CHANGES_REQUESTED · 2026-12-09T08:36:45Z
Code review: strong delivery (TMF646 state machine, same-txn outbox, Cedar scoping, closed contracts, R1-R13 as designed; all suites re-ran green). One MAJOR blocks: RC-1 — async command entry does not share idempotency records with the REST entry in production (Powertools prefixes the record key with AWS_LAMBDA_FUNCTION_NAME; router vs command-consumer are different Lambdas), so a cross-entry duplicate with the same Idempotency-Key executes again (double booking); design D6/R12 claim is false as delivered. Three minors: RC-2 async skips TM-02 correlation-id validation; RC-3 repository.jeopardy_rollup_by_site dead code; RC-4 commands.py reaches into py-common private internals.
- Artifacts: factory/review-code.md
- Issues: RC-1 (major, backend-developer, m-0943); RC-2 (minor, m-0944); RC-3 (minor, m-0945); RC-4 (minor, m-0946)
- Decision: Dispatched backend-developer to fix RC-1..RC-4 (cycle 1 of 2). After fixes: re-run test-engineer (regression), then re-run code-reviewer only. Security review already PASS.
## 13. build · backend-developer · PASS · 2026-12-09T09:00:05Z
All 4 code-review findings fixed, committed per finding. RC-1 (major, 2f79b7a): gateway configures a fixed GALAXY_IDEMPOTENCY_KEY_PREFIX + key_prefix= on @idempotent so AWS_LAMBDA_FUNCTION_NAME leaves the record key — one record per principal-scoped effective key on every entry; D6/R12 cross-entry guarantee now holds. RC-2 (d6c2ef0): new galaxy_common.observability.resolve_correlation_value (TM-02) validates envelope.correlationId on both async entries. RC-3 (522768c): deleted dead jeopardy_rollup_by_site. RC-4 (0265be5): public IdempotencyGateway.peek_duplicate seam. Plus 170553b isort pin. 425 service + 172 py-common + 113 contract + 48 security tests pass; all 11 service suites green; cross-entry tests proven to fail without the fix.
- Artifacts: packages/py-common/src/galaxy_common/{idempotency,observability}.py, services/project-management/src/project_management/{commands,command_consumer,repository}.py + tests
- Issues: none
- Decision: Fixes done (cycle 1). Next: re-run test-engineer (regression) + code-reviewer (verify RC-1..RC-4) in parallel. Security review already PASS.
## 14. review-code · code-reviewer · PASS · 2026-12-09T12:32:29Z
Re-review after CHANGES_REQUESTED: all four findings verified fixed in-thread (m-0943..m-0946 verified+closed; m-0962 answered). RC-1 pinning tests proven sensitive via a pre-fix-behaviour probe (prefix->None makes both fail); shared-table collision risk checked (139 static handler names unique across components); commands.py docstring/design D6/R12 claim now true. RC-2 resolve_correlation_value at both async entries; RC-3 dead code removed; RC-4 public peek_duplicate seam. Suites re-ran green (py-common 172, project-management 425), ruff + mypy --strict clean. Commit 74f60fd.
- Artifacts: factory/review-code.md
- Issues: none
- Decision: Code review PASS. Awaiting test-engineer regression (parallel). Once both PASS: deploy stage (9.1, 9.2).
## 15. test · test-engineer · PASS · 2026-12-09T12:32:29Z
Regression re-test after RC-1..RC-4 fixes: all affected suites green (py-common 172, project-management 425, contract 113+2 skips, security 50+1 skip). RC-1 cross-entry idempotency regression proven — both pinning tests pass on HEAD and fail on pre-fix commit 170553b with the exact double-execution mode (assert 2==1). Traceability 24/24 still maps (two pre-existing wrong file-attributions corrected). Audits unchanged (pip-audit clean, npm audit 22 pre-existing dev-tool findings, m-0941). No regressions, no defects. Commit ac5d65b.
- Artifacts: factory/test-report.md
- Issues: none
- Decision: Both review gates PASS. Review stage complete. Next: deploy stage (9.1, 9.2) — HOLD until #6 task 8.3 real-AWS leg completes to avoid interfering with in-flight testing on the shared dev environment, then deploy, task 8.3, docs, archive (after #6).
## 16. deploy · devops-engineer · BLOCKED · 2026-12-10T15:27:29Z
Deploy preflight COMPLETE + compliance gate clean (npm run infra:check exit 0, 137 steps). Fixed 2 real issues en route: d797dce (pre-existing agent-tracing ruff I001, tests-only) and 21ce4eb (GENUINE deploy blocker — bundled migration copies in infra/lambda/project-management-migrations/ were missing the 8 new migrations 0021-0028: project_appointment, project_status_report + six async indexes; re-synced per parity test, 11 tests pass). Deploy could NOT start: AWS session for aws-toolkit EXPIRED; 3x 'aws login --profile aws-toolkit' opened the browser and expired unused (~10 min each) because the SSO sign-in was never completed. No cdk diff, no deploy, no smoke — nothing mutated in AWS. Both fix commits are local (push with the deploy-report when the deploy runs). Resume sequence staged (cdk diff additive gate -> deploy Galaxy-dev-ProjectManagement --require-approval never -> merge-cdk-outputs -> re-deploy no-change -> smoke -> deploy-report). The #15 HOLD ('until #6 task 8.3') is SUPERSEDED — #6 is archived (8.3 PASS 14/14), dev environment is clear.
- Artifacts: d797dce, 21ce4eb (local, unpushed); /tmp/pm-smoke/smoke.py, /tmp/pm-smoke/setup-unassigned-pm.py (staged)
- Issues: blocker (human): AWS session expired — browser SSO sign-in not completed; deploy cannot start until a human signs in
- Decision: Hold for AWS re-auth. Once 'aws login --profile aws-toolkit' succeeds and sts returns account 203407759531, re-dispatch the deploy with the staged resume sequence. Do NOT run task 8.3 (separate test stage).
## 17. deploy · devops-engineer · CHANGES_REQUESTED · 2026-12-11T03:5xZ
AWS re-auth completed (human SSO); deploy resumed. Preflight clean (infra:check exit 0). Deployed the full dependency chain (the CDK CLI here deploys dependency stacks): Galaxy-dev-Identity (restored #6's Cedar entries lost to parallel-worktree drift — strict superset, additive), Galaxy-dev-ProjectManagement (UPDATE_COMPLETE; additive command queue+DLQ+ESM, command consumer, documents bucket, router grants/env), Galaxy-dev-ProductOrdering (audience regression fix). Migrations 0021-0028 applied (ledger-verified; migration CR has static properties so CFN did not re-invoke it — applied by invoking the deployed MigrationFunction directly, `applied: 0` on re-run; flagged as a design follow-up). Re-deploy reports "no changes"; full-graph diff 0. Repaired 3 pre-existing drift issues en route (deploy-report §4): Identity schema drift, #7 branch missing 793b4d7 (cherry-picked e94f38e + test c59fa75), stale CPQ template relatedParty (party-acme -> customer-a, data fix). SMOKE (task 9.2): 11/12 legs PASS — appointment lifecycle 6/6, jeopardy roll-up, report generate+snapshot+export-offer, unauth 401 x2, unassigned-PM 403 x2. **1 FAIL: PM-DEFECT-3 (major, backend-developer, m-0970) — report-export presigned URL unfetchable on real AWS (deps.py S3 client lacks explicit regional endpoint_url; botocore presigns the global host with a us-east-2 scope -> S3 400).** Task 9.2 NOT ticked pending the fix + re-smoke. Cost check: no hourly-charged service added (scale-to-zero Lambdas + SQS + S3). Board: m-0941 answered (m-0969), PM-DEFECT-3 posted (m-0970), drift/branch-hygiene status to factory (m-0971).
- Artifacts: factory/deploy-report.md; commits d797dce, 21ce4eb, e94f38e, c59fa75 (d797dce+21ce4eb already pushed; rest pushed with this report)
- Issues: PM-DEFECT-3 (major, backend-developer, m-0970) blocks 9.2; migration-CR static-properties gap (minor, factory); shared-stack drift / branch hygiene (major, factory, m-0971)
- Decision: CHANGES_REQUESTED. backend-developer fixes deps.py S3 endpoint_url -> redeploy ProjectManagement -> re-run export leg -> tick 9.2. Then task 8.3 (separate test stage). Factory to address drift/branch-hygiene.
## 17. deploy · devops-engineer · CHANGES_REQUESTED · 2026-12-11T03:26:41Z
Deploy 9.1 LIVE + verified: Galaxy-dev-ProjectManagement UPDATE_COMPLETE (additive command queue + DLQ + ESM, command-consumer Lambda, documents bucket, router grant/env); migrations 0021-0028 applied + ledger-verified; re-deploy 'no changes', full-graph cdk diff 0. Smoke 9.2 passed 11/12 legs (appointment lifecycle 6/6: book 201 -> reschedule 200 -> confirm 200 -> refused 409 StateConflict -> window unchanged -> complete 200; jeopardy roll-up; report generate + snapshot + export-offer; unauth 401 x2; unassigned-PM 403 x2) — but PM-DEFECT-3 (major): report-export presigned URL unfetchable on real AWS (HTTP 400 AuthorizationQueryParametersError; deps.py:171 S3 client lacks regional endpoint_url -> botocore presigns global host + us-east-2 scope). 9.2 NOT ticked. Also repaired 3 pre-existing drift regressions (live Identity VP had lost #6 Cedar entries from a parallel stale-branch redeploy — restored additively; #7 cut before PM-DEFECT-2 audience fix 793b4d7 — cherry-picked e94f38e + test fix c59fa75 + redeployed; stale CPQ template party-acme — re-pointed to customer-a). Compliance gate caught the migration-bundle gap (21ce4eb) + agent-tracing lint (d797dce).
- Artifacts: factory/deploy-report.md (95596fe); commits d797dce, 21ce4eb, e94f38e, c59fa75, 95596fe (all pushed)
- Issues: PM-DEFECT-3 (major, backend-developer): S3 endpoint_url fix blocks 9.2 (board m-0970); Migration-CR static-properties gap (minor, factory/technical-designer); shared-stack drift / branch-hygiene (major, factory, m-0971)
- Decision: Dispatch backend-developer to fix PM-DEFECT-3 (deps.py S3 endpoint_url) -> devops redeploy + re-run export leg -> tick 9.2 -> task 8.3. Address m-0971 drift as a factory process fix. NOTE for future deploys: the CDK CLI here deploys the WHOLE dependency chain for a single-stack cdk deploy.
## 18. build · backend-developer · PASS · 2026-12-11T03:28:26Z
PM-DEFECT-3 fixed (ca97ac5): get_s3() now passes region_name + endpoint_url=f'https://s3.{region}.amazonaws.com' (region via new config.aws_region(): GALAXY_AWS_REGION -> AWS_REGION -> us-east-2, event-hub pattern), so generate_presigned_url signs against the regional host and the credential scope matches — no more 400 AuthorizationQueryParametersError. New tests/test_deps.py asserts the regional endpoint + region resolution order. Unit 428 passed (3 new), security 48 passed/1 pre-existing skip, ruff check+format and mypy --strict clean. Board m-0970 answered (m-0972) + marked fixed for devops to verify.
- Artifacts: ca97ac5 (fix + tests), 62b8df3 (board) — pushed; deps.py, config.py, tests/test_deps.py
- Issues: none blocking
- Decision: Resume devops: redeploy the PM Lambda to pick up the deps.py change (PREFER a code-only Lambda update to avoid the full-dependency-chain deploy risk; if a full cdk deploy is needed, verify the branch is current first — full-graph diff was 0 after the cherry-picks), re-run export leg (smoke leg 11), tick 9.2, update deploy-report. Then task 8.3.
## 18. deploy · devops-engineer · PASS · 2026-12-11T03:3xZ
PM-DEFECT-3 fix redeploy + task 9.2 closeout. backend-developer fixed ca97ac5 (deps.get_s3() explicit regional endpoint_url + config.aws_region(); unit 428/security 48/ruff/mypy green; board m-0970 answered m-0972 + marked fixed). Redeploy: cdk diff first — all 9 dependency stacks "no differences", only ProjectManagement changed (exactly the 3 service-bundling Lambdas' Code.S3Key; no env/IAM/other). Code-only update-function-code rejected as not clean (uv local bundling is error-prone to reproduce + would leave CFN drift); used canonical `cdk deploy Galaxy-dev-ProjectManagement --require-approval never` — chain deploy was a no-op for all 9 dependency stacks, updated only PM. Stack UPDATE_COMPLETE. Export leg re-run (the gate): POST /statusReport 201 (snapshot w/ jeopardySummary) → POST /export 200 + presigned URL → GET downloadUrl → **HTTP 200 application/pdf, 1408 bytes, %PDF magic** (was 400). Other legs unaffected (lifecycle 6/6, security 4/4, jeopardy roll-up 200). **Full smoke 12/12 PASS; task 9.2 ticked.** Board m-0970 verified + closed by devops (raiser-closes; reply m-0973). Cost check unchanged (no hourly-charged service). Task 8.3 NOT run (separate test stage; seeded project b9cd4af8 + galaxy-pm-unassigned in place).
- Artifacts: factory/deploy-report.md (§6 resolution + §12), tasks.md (9.2 ticked), board m-0973
- Issues: none open from this deploy (PM-DEFECT-3 closed; migration-CR gap + drift/branch-hygiene remain factory follow-ups, m-0971)
- Decision: PASS. Deploy stage (9.1 + 9.2) complete. Next: task 8.3 (test-engineer), docs (tech-writer), archive (after factory addresses drift/branch-hygiene).
