# Factory log: add-project-documents-and-notes

## 1. requirements · product-analyst · PASS · 2026-12-14T07:24:47Z
Scoped by consolidation roadmap row 16. Change created: proposal.md + additive deltas project-management and project-portal (TMF667 typed/versioned documents with MIME+size config, per-product-spec required-document checklist status consumed by #15, generic immutable Note entity; 24 scenarios; OM-PM-11/12/13). Strict validation green. Decision m-1463.
- Artifacts: openspec/changes/add-project-documents-and-notes/proposal.md,openspec/changes/add-project-documents-and-notes/specs
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect)
## 2. hld · solution-architect · PASS · 2026-12-14T09:22:47Z
HLD PASS: TMF667-shaped typed/versioned documents (header + immutable version rows, UNIQUE name+type+scope, OCC-safe); presigned direct-to-S3 staging→confirm upload (ADR-0023 — 25MB default exceeds payload ceiling); deploy-free SSM policy config; read-only computed required-document checklist-status for #15 (coordinated m-1499); immutable notes. ADR-0029 sync-only §8.2 exception. validate green; m-1463 adopted, decision m-1499.
- Artifacts: openspec/changes/add-project-documents-and-notes/design.md
- Issues: none
- Decision: Gate PASS; dispatch LLD next. ADR renumber deferred.
## 3. lld · technical-designer · PASS · 2026-12-16T05:48:38Z
LLD PASS: ## Detailed design (12 subsections, all 10 HLD questions resolved) + additive Document/Note (TMF667) contracts — 13 new OpenAPI paths (/document + versions/content/uploadIntent, /documentType, /documentUploadPolicy, /documentRequirement(+/{id}), /documentRequirementStatus, /note(+/{id})) + 4 AsyncAPI channels. scope_key refinement for the project-scope unique index (NULLs distinct); presigned direct-to-S3 staging→confirm (ADR-0023); deploy-free SSM policy (≤30s TTL, fail-closed); read-only computed documentRequirementStatus gate for #15 in the exact m-1499/m-1526 shape (fail-closed read-forward → 503); immutable note (author-or-admin delete); 4 outbox events; ADR-0029 sync-only exception. Redocly 0 errors on both files — landing the /document* components CLEARED the 26 transient cluster lint errors (m-1644 fixed+closed); concurrent #15/#18/#20 additions verified intact. validate --strict green; decision m-1748.
- Artifacts: openspec/changes/add-project-documents-and-notes/design.md,contracts/openapi/project-management.yaml,contracts/asyncapi/project-management.yaml
- Issues: none
- Decision: Gate PASS. project-management.yaml is now STABLE (all 4 PM-cluster editors LLD-complete) + lint-clean — committed (PM-cluster integrated contract). Dispatch threat-model.
## 4. threat-model · security-reviewer · PASS · 2026-12-16T06:10:26Z
STRIDE threat model PASS (20-row table weighted to presigned-upload abuse, document-access IDOR, checklist-gate integrity). Presigned upload (ADR-0023) layered + server-side (policy at intent, S3 conditions at PUT, HEAD re-check at confirm with stored values winning; server-generated keys from validated UUIDs → no traversal; bearer-credential residual accepted in ADR-0023); document access per-item Cedar before every presigned GET (IDOR covered); checklist gate computed/read-only/fail-closed 503 never false-satisfied (#15 contract confirmed m-1526); note immutability (no update path, author-or-admin delete in-domain after Cedar, author from JWT); SSM policy closed-schema cold-start fail-closed; version integrity scope_key closes NULL-distinctness; ADR-0029 sync-only acceptable. SSRF/callback/agent surfaces verified absent. 5 minor (0 blocker/major): TM-1 uploadId→principal binding claim overstated (m-1762), TM-2 fileName/name/description uncapped (m-1763), TM-3 policy-tightening caveat (m-1764) — all technical-designer; TM-4/TM-5 informational. 4 code-review carry-forwards recorded.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/threat-model.md
- Issues: threat-model-1/2/3 (minor, technical-designer): TM-1 uploadId binding, TM-2 contract input caps, TM-3 policy caveat; threat-model-4/5 (informational)
- Decision: Gate PASS. Dispatch plan (delivery-planner) — fold TM-1/TM-2/TM-3 as technical-designer pre-build tasks; TM-4/TM-5 noted.
## 5. plan · delivery-planner · PASS · 2026-12-16T06:18:53Z
Plan PASS: tasks.md — 33 owner-tagged verifiable tasks in 10 dependency-ordered groups (backend 13, frontend 7, test 5, technical-designer 3, tech-writer 3, devops 2; groups 6 UI + 9 docs folder-disjoint). TM-1→1.1 (restate uploadId claim or add binding, m-1762), TM-2→1.2 (additive contract caps fileName 255/name 500/description 2000 + C0/C1, Pydantic half in 3.2, m-1763), TM-3→1.3 (ADR-0023 tightening caveat, m-1764) folded as technical-designer pre-build tasks; TM-4/TM-5 informational; 4 code-review carry-forwards recorded. Migrations in allocated 0060–0089 (m-1647). UI task 6.1 checks board for #15 portal-shell scaffold before building (apps/ absent — avoid parallel-wave collision). validate --strict green; tasks done; m-1785. BUILD HELD: project-management is the 4-change contested service + UI depends on #15 shell scaffold — serialize.
- Artifacts: openspec/changes/add-project-documents-and-notes/tasks.md
- Issues: none
- Decision: Gate PASS. Build held for serialization (project-management + UI shell dependency).
## 6. test · test-engineer · PASS · 2026-12-16T22:21:13Z
m-2010 mitigation verified (factory ran the suite after the agent's handoff hit an output-truncation error; the work was complete): conftest.py xfail-by-operation_label mechanism (_PM_CONTRACT_AHEAD_OF_ROUTER_XFAIL, 23 labels, non-strict) + the count-test xfail. PM contract suite now 136 passed / 24 xfailed / 0 failed (was 24 failed). The 24 = 23 unimplemented-path Schemathesis cases + the count test. Lift instructions recorded in conftest.py; the owning change's test stage lifts the pins when the project-documents router implements the paths.
- Artifacts: tests/contract/conftest.py,tests/contract/test_project_management_contract.py
- Issues: none
- Decision: Mitigation verified, main green. Committing. m-2010 closed as mitigated (the final lift is tracked under add-project-documents-and-notes' test stage).
## 7. build · backend-developer · PASS · 2026-12-19T17:51:43Z
project-documents backend build PASS — all 14 backend tasks (versioned TMF667-shaped documents: presigned S3 intent→confirm, OCC name+type+scope versioning, required-doc config + computed status gate; immutable notes; 4 outbox events same-txn). Migrations 0060-0073 (range verified free). 770 tests green (161 new, 92-99% cov); ruff check + format --check + mypy --strict clean. Built additively on committed pm-assignment router/repository. 3 non-blocking design items raised for technical-designer (m-2241/m-2242/m-2245).
- Artifacts: services/project-management/src/project_management/documents.py,services/project-management/src/project_management/notes.py
- Issues: build-1 (minor, technical-designer): m-2241 confirm-leg S3 copy inside txn (OCC correctness) vs design literal. build-2 (minor, technical-designer): m-2245 event payloads route user content through outbox secret guard → contained 500 not clean 400; design decision needed.
- Decision: Backend dispatch PASS. Committing. Non-blocking design items routed to technical-designer (do not stop the pipeline; test stage proceeds). Next: project-documents frontend group after pm-assignment frontend slot — actually pm-assignment frontend is DONE, so project-documents frontend can release now (api-clients free).
## 8. build · frontend-developer · PASS · 2026-12-19T17:57:00Z
project-documents frontend build PASS — all frontend tasks (1.4, 6.1-6.6). api-clients regenerated byte-identical + type-clean; ui-kit gained Modal primitive; Project Portal documents area (list/filters, three-leg upload dialog, detail+version drawer+presigned downloads, gap indicators fail-closed), target-generic notes panels, four-event AppSync live bridge. 30 new tests; portal 66 / ui-kit 21 / api-clients 3 green; lint/typecheck/build clean. Minor challenge m-2249 to technical-designer (site/order pages not in shell yet; panels target-generic+tested).
- Artifacts: apps/project-portal/src/components/documents,packages/ui-kit/src/Modal.tsx
- Issues: m-2249 (minor, technical-designer): design's site/order 'existing pages' absent from shell — panels target-generic+tested, mounting one line when those pages land.
- Decision: Frontend dispatch PASS. Committing. project-documents build now backend+frontend done; devops infra + test + docs remain. m-2249 routed to technical-designer (non-blocking).
## 9. lld · technical-designer · CHANGES_REQUESTED · 2026-12-20T02:18:01Z
Tasks 1.1/1.2 done in d4d788cf (uploadId wording option (b); contract maxLength caps, Redocly clean). Task 1.3 ADR sentence out of TD write scope — routed to solution-architect via m-2283. Two minors: lld-1 (solution-architect ADR-0023 one-liner), lld-2 (backend-developer SecretLeakError->400 mapping in project-management handlers).
- Artifacts: openspec/changes/add-project-documents-and-notes/design.md,contracts/openapi/project-management.yaml
- Issues: none
- Decision: Dispatch lld-1 to solution-architect and lld-2 to backend-developer in parallel; then threat-resolution gate closes and devops 7.1 + test follow.
## 10. lld · solution-architect · PASS · 2026-12-20T02:18:49Z
lld-1 closed: TM-3 SSM-outage tightening caveat added to ADR-0023 Consequences (88939891), wording identical to design.md Configuration and board m-2283; thread answered and marked fixed.
- Artifacts: docs/adr/0023-document-content-presigned-s3-upload.md
- Issues: none
- Decision: Both lld minors now resolved except lld-2 (backend, running). When lld-2 lands, threat-resolution gate closes -> devops 7.1 + test group 8.
## 11. build · backend-developer · PASS · 2026-12-20T02:27:33Z
lld-2 implemented (43600af7): SecretLeakError -> 400 SecretPatternContent (field-only message) in document intent/confirm + note create; guard unchanged; 775 tests green; contract shape test routed to test-engineer task 8.2 with snippet (m-2296/m-2297). Threat-resolution gate now FULLY CLOSED (lld-1 + lld-2).
- Artifacts: services/project-management/src/project_management/documents.py,services/project-management/src/project_management/notes.py
- Issues: build-1 (minor, test-engineer): SecretPatternContent contract shape test pending in task 8.2
- Decision: Next: devops 7.1 (queued behind installed-base group 7 — devops serialization), then test group 8 (incl. build-1 snippet), docs, deploy.
## 12. build · devops-engineer · PASS · 2026-12-20T02:56:39Z
Task 7.1 delivered (184a1f99, infra-only): router-role grants extended to project-documents/* + staging/* (project-reports untouched) + staging-conditioned ListBucket; 1-day lifecycle rule on staging; document-policy SSM parameter + exact-ARN GetParameter grant; cdk-nag IAM5 ack extended. eslint+tsc clean, jest 638/638, synth nag-clean (validateScope SUCCESS). Caveat: npm run infra:check root lint red on PRE-EXISTING out-of-scope Python lint (m-2357). Challenge m-2333: no s3:CopyObject IAM action — copy = Get(source)+Put(destination), both prefixes carry Get+Put.
- Artifacts: infra/lib/project-management-stack.ts,infra/test/project-management-stack.test.ts
- Issues: build-1 (minor, factory): m-2357 infra:check lint red on pre-existing Python lint; m-2333 (challenge, technical-designer): s3:CopyObject design wording
- Decision: pd build gate closed (backend+frontend+7.1). Test stage group 8 unblocked — dispatching. m-2333 routed to technical-designer; m-2357 lint failures: the two untracked promotion_hardening files are likely the running catalog test-engineer's in-progress work; the committed identity-access test failure routes to its owner.
## 13. test · test-engineer · PASS · 2026-12-20T03:13:16Z
Test group 8 delivered: all 41 scenarios traced to named passing tests (87% coverage, threshold 80%); contract suite 193 passed (every LLD error reason + TM-2 caps + the m-2296 SecretPatternContent shape test); integration 11 passed (version race, fail-closed policy, round-trip); event suite (exactly-one/zero-on-rejection/dedupe); Playwright e2e gated (runs vs dev after deploy). Regression green (PM 775, portal 66). No defects. m-2297 answered, review-request m-2370 posted to code-reviewer.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/test-report.md,tests/contract/test_project_management_contract.py,tests/integration/test_project_documents_local.py
- Issues: none
- Decision: Test gate PASS. Next: review gate (code + security). Checking review state.
## 14. review-code · code-reviewer · CHANGES_REQUESTED · 2026-12-20T03:15:39Z
Code review: build faithful to design + well-tested, but one MAJOR (RC-PD-1, devops): the CDK-managed document-policy SSM parameter is drift-reset to declared defaults on every redeploy (project-management-stack.ts:495 fixed stringValue), breaking design D4/ADR-0023 'edit in place, no deployment'. Five minors: RC-PD-2/3 (technical-designer — design text: content-length-range can't exist on presigned PUT; 'one batched M2M call' claim false), RC-PD-4/5/6 (frontend-developer — UploadDialog maxLength 255 vs 500; 503 conflated with 403; event prepend out-of-order). Findings posted m-2374..m-2379; m-2370 answered.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/review-code.md
- Issues: review-code-1 (major, devops): RC-PD-1 SSM drift-reset; review-code-2/3 (minor, technical-designer); review-code-4/5/6 (minor, frontend-developer)
- Decision: Dispatch RC-PD-2/3 to technical-designer + RC-PD-4/5/6 to frontend-developer now (non-devops, parallel). RC-PD-1 (devops, needs cdk synth) queued for the next devops slot — after the installed-base deploy (devops serialization, avoid cdk conflict).
## 15. review-security · security-reviewer · CHANGES_REQUESTED · 2026-12-20T03:16:57Z
Security review: all threat-model mitigations verified delivered (TM-1 containment, TM-2 caps, TM-3 fail-closed, prefix-scoped grants, no-echo mapping, presigned-URL non-leakage; cdk nag-clean, audits clean). One MAJOR (SR-PD-1, backend): the idempotency store's assert_no_secrets guard fires on the upload-intent response in production — the presigned PUT URL's X-Amz-Credential=ASIA / X-Amz-Security-Token trip the AKIA + KV patterns, so every POST /document/uploadIntent 500s (fail-closed, no leak, but the core flow is dead at deploy). One minor (SR-PD-2, technical-designer): content-length-range claim on presigned PUT — SAME issue as RC-PD-2 already in flight.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/review-security.md
- Issues: review-security-1 (major, backend-developer): SR-PD-1 idempotency guard rejects presigned URL; review-security-2 (minor, technical-designer): SR-PD-2 = RC-PD-2 (folded)
- Decision: Dispatch backend-developer for SR-PD-1 (narrow SigV4-presigned-URL exemption in galaxy_common/secrets.py + regression test). SR-PD-2 folded into the running TD dispatch (RC-PD-2) — sending the TD a follow-up to also answer m-2385. After all fixes: regression re-test, then re-run code + security reviewers.
## 16. lld · technical-designer · PASS · 2026-12-20T03:17:07Z
Design-text fixes (9e091f2b): RC-PD-2 content-length-range claim corrected across all 6 occurrences (delivered mechanism: size bound at intent + confirm HEAD, Content-Type pinned via signature); RC-PD-3 batched-M2M claim corrected (per-order get_order, bounded, fail-closed 503; batch endpoint recorded as future optimization); bonus m-2333 s3:CopyObject IAM wording fixed. This also covers SR-PD-2 (same content-length-range issue).
- Artifacts: openspec/changes/add-project-documents-and-notes/design.md
- Issues: none
- Decision: RC-PD-2/3 done. SR-PD-2 (m-2385) covered by the same fix — closing it as factory arbitration. SR-PD-1 (backend, major) dispatched next.
## 17. build · frontend-developer · PASS · 2026-12-20T03:17:12Z
RC-PD-4/5/6 fixed (6303b044): name maxLength 255->500; 403 access-refused vs 503 service-unavailable-retry branch; DocumentCreateEvent cache patch appends (oldest-first). Also closed m-2312 by regenerating the stale project-management api-client (c8afd05e, description-only drift). Portal lint/typecheck/test (68 green)/build + api-clients checks pass. Review-request m-2394 posted.
- Artifacts: apps/project-portal/src/components/documents/UploadDialog.tsx,apps/project-portal/src/lib/events/invalidation.ts,packages/api-clients/src/generated/project-management.ts
- Issues: none
- Decision: RC-PD-4/5/6 done. Remaining pd review fixes: SR-PD-1 (backend, major — dispatching now) + RC-PD-1 (devops, queued for next devops slot). After all: regression re-test, then re-run code + security reviewers.
## 18. build · backend-developer · PASS · 2026-12-20T03:18:58Z
SR-PD-1 fixed (a7eeead7): narrow marker-gated (X-Amz-Signature=), parameter-scoped SigV4-presigned exemption in galaxy_common/secrets.py — realistic presigned upload-intent responses pass the idempotency guard while every other secret pattern keeps firing (fail-closed; genuine secrets + marker-absent strings still raise). Idempotency stays on intent, URL stays stored (T-I6); documents.py untouched. py-common 429 passed, ruff + mypy --strict clean. Regression tests at guard + gateway (moto) levels. m-2384 answered + fixed; review-request m-2399 for security-reviewer re-verification.
- Artifacts: packages/py-common/src/galaxy_common/secrets.py,packages/py-common/tests/test_secrets.py,packages/py-common/tests/test_idempotency.py
- Issues: none
- Decision: SR-PD-1 done. ONLY remaining pd review fix: RC-PD-1 (devops, SSM drift-reset) — queued for the next devops slot (installed-base deploy running). After RC-PD-1: regression re-test, then re-run code + security reviewers (m-2399 re-verification folds into the security re-run).
## 19. build · devops-engineer · PASS · 2026-12-21T05:45:12Z
RC-PD-1 fixed (12ddf432): the document-policy SSM parameter is now seeded once via a create-only custom resource (infra/lambda/project-management-document-policy-seed: Create seeds only when absent, Update no-op, Delete with the stack) instead of a CDK-managed value, so operator drift survives redeploys. Jest 56 + lambda pytest 8 + ruff/mypy green; cdk synth nag-clean; the live stack has no such parameter yet, so the next deploy is additive-only. m-2374 fixed; review-request m-2570 to code-reviewer. This closes the last open project-documents review fix (RC-PD-1..6 all done).
- Artifacts: infra/lib/project-management-stack.ts,infra/lambda/project-management-document-policy-seed/,infra/test/project-management-stack.test.ts
- Issues: none
- Decision: All pd review fixes done. Next: re-run the pd reviewers (code + security) to confirm the fixes; pd test re-run only if the reviewers flag the infra change. Then the pd deploy.
## 20. review-code · code-reviewer · PASS · 2026-12-21T06:05:25Z
pd code re-review PASS: all six prior findings RC-PD-1..6 verified resolved (RC-PD-1 seed-once 12ddf432 create-only/no-overwrite/exact-ARN/nag-clean jest 56/56 + pytest 8/8; RC-PD-2/3 design-text 9e091f2b; RC-PD-4/5/6 frontend 6303b044 with sensitive pins; SR-PD-1 secret-guard a7eeead7 fail-closed py-common 429/429). Two nits posted for follow-up (m-2579 scrub-casing, m-2580 comment). m-2374..2379 verified+closed.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/review-code.md
- Issues: none
- Decision: pd code review PASS. Awaiting security re-review result (in flight), then the pd docs + deploy.
## 21. review-security · security-reviewer · PASS · 2026-12-21T06:05:25Z
pd security re-review PASS: SR-PD-1 resolved at a7eeead7 and empirically re-verified (presigned URL passes; every other secret pattern fails closed; gateway persistence/replay leg green). RC-PD-1 seed-once infra fix introduces no new defects (exact-ARN least privilege, create-only, no secrets in logs). SR-PD-2 closed via 9e091f2b. No new blockers/majors; all threat-model mitigations stand.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/review-security.md
- Issues: none
- Decision: pd review gate CLOSED (code + security both PASS). Next: pd docs + deploy.
## 22. lld · technical-designer · PASS · 2026-12-21T06:20:22Z
Task 1.3 closed (b1a4db26): the TM-3 tightening caveat is in ADR-0023 Consequences/Negative (88939891 via m-2283 routing, since docs/adr/* is outside TD write scope) and design.md Configuration (d4d788cf). Task 1.3 ticked with evidence; m-1764 answered with closure reply m-2583 asking security-reviewer to verify/close. No design changes needed.
- Artifacts: openspec/changes/add-project-documents-and-notes/tasks.md,docs/adr/0023-document-content-presigned-s3-upload.md
- Issues: none
- Decision: Task 1.3 done. Awaiting the pd docs (tech-writer 9.1-9.3, in flight), then the pd deploy (10.1).
## 23. docs · tech-writer · PASS · 2026-12-21T06:22:13Z
pd docs done (ff57646b): 9.1 services/project-management/README.md extended (17 new operations, two-step presigned upload protocol + S3 keys + versioning identity, SSM policy parameter schema/TTL/fail-closed/RC-PD-1, new error reasons, 4 events + orderid rule, migrations 0060-0073; routes cross-checked against router.py/documents.py/notes.py + the contract). 9.2 docs/demo/add-project-documents-and-notes.md scripts the proposal's demo story. 9.3 deploy-dev.md section 3o additive extension + 'Editing the document upload policy (no deploy)' procedure (RC-PD-1 seed-once, TM-3 caveat) + section 5 rollback/teardown. CHANGELOG entry added; tasks ticked.
- Artifacts: services/project-management/README.md,docs/demo/add-project-documents-and-notes.md,docs/runbooks/deploy-dev.md,CHANGELOG.md
- Issues: docs-1 (minor, technical-designer): board m-2585 - contract uploadIntent/DocumentCreate descriptions still claim the impossible S3 content-length-range condition (RC-PD-2 fixed the design only); reword to the delivered intent-declared + confirm-HEAD mechanism
- Decision: pd docs done. Minor docs-1 (contract wording) routed to technical-designer. Next: pd deploy (10.1, devops).
## 24. lld · technical-designer · PASS · 2026-12-21T06:41:35Z
docs-1 fixed (3effa70b): the contract's uploadIntent endpoint description, DocumentUploadIntentCreate.sizeBytes and DocumentUploadIntentResult now describe the delivered intent-declared + confirm-HEAD mechanism instead of the impossible S3 content-length-range condition. Description text only - no schema/behavior changes; Redocly lint passes. m-2585 answered+fixed.
- Artifacts: contracts/openapi/project-management.yaml
- Issues: none
- Decision: docs-1 done.
## 25. deploy · devops-engineer · CHANGES_REQUESTED · 2026-12-21T06:41:36Z
pd deploy hit a DSQL defect: the Migrations CR failed on migration 0029 - ADD COLUMN ... NOT NULL DEFAULT, which Aurora DSQL rejects (FeatureNotSupported). CloudFormation rolled the stack back cleanly (SSM param absent, flowback queue gone, ledger clean - nothing half-applied). Root cause is an app defect in services/** (0029 + 0115), outside devops write scope. Devops re-synced the stale migration bundle (parity green) and fixed the m-2580 nit; task 10.1 left unticked pending the services fix. Also flagged (m-2589): the migration-bundle parity test is not part of any build gate.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/deploy-report.md
- Issues: deploy-1 (blocker, backend-developer): services/project-management/migrations/0029_project_owner_and_readiness.sql:10 and 0115_project_appointment_source_columns.sql:12 use ADD COLUMN ... NOT NULL DEFAULT (DSQL FeatureNotSupported). Fix per b6fba9f2: drop NOT NULL/DEFAULT, backfill default in a separate DML migration; verify 0031's ALTER COLUMN DROP NOT NULL against dev DSQL (board m-2589)
- Decision: Route the DSQL migration defect (0029 + 0115) to backend-developer. After the fix, devops re-syncs the bundle + redeploys + runs the 10.1 smoke + demo. Also consider adding the migration-bundle parity test to a build gate (m-2589).
## 26. build · backend-developer · PASS · 2026-12-22T09:38:49Z
DSQL migration fix for deploy blocker m-2589 landed (7c8cf348): 0029/0115 ADD COLUMN now nullable, idempotent DML backfills 0051/0122 added, repository.py writes source='native' explicitly, migration tests updated. Review-request m-2594 posted to test-engineer.
- Artifacts: services/project-management/migrations/0029_project_owner_and_readiness.sql,services/project-management/migrations/0115_project_appointment_source_columns.sql,services/project-management/src/project_management/repository.py
- Issues: none
- Decision: Build fix verified landed. Next: test-engineer verifies the fix (regression), then devops re-syncs the migration bundle + redeploys + runs the 10.1 smoke.
## 27. test · test-engineer · PASS · 2026-12-22T09:43:09Z
Migration fix 7c8cf348 verified: all six touched migrations DSQL-compliant (verified against official ALTER TABLE syntax), backfills 0051/0122 idempotent + correctly ranged (m-1647), source='native' write confirmed (test gap fixed in-scope, 17a7d6d0). Suite 779 + contract 193 + integration 11 green, no regression vs the 41-scenario pd matrix. Bundle parity fails by design (stale bundle — devops re-sync is the next step). Board m-2594 answered (m-2596), closed as arbitration.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/test-report.md,services/project-management/tests/test_repository.py
- Issues: none
- Decision: Test gate satisfied for the fix. Next: devops re-syncs the migration bundle, redeploys Galaxy-dev-ProjectManagement, runs the 10.1 smoke + demo.
## 28. deploy · devops-engineer · BLOCKED · 2026-12-22T09:46:21Z
Deploy BLOCKED on expired AWS credentials (profile aws-toolkit — every call returns 'session expired'). All local prerequisites DONE: migration bundle re-synced byte-identically from services/ (commit 47b3fc33, drift set = the 6 files fixed in 7c8cf348 + backfills 0051/0122), parity test green 11/11, cdk synth nag-clean. Remaining (preflight -> diff -> deploy Galaxy-dev-ProjectManagement --exclusively -> migration verify -> outputs merge m-2515 -> task-10.1 smoke + demo -> tick 10.1 -> deploy-report) ready to run the moment credentials are restored. Board m-2589 verified+closed as raiser.
- Artifacts: none
- Issues: none
- Decision: Escalate to human: run aws login --profile aws-toolkit, then re-dispatch the deploy (new run; local prereqs already done so the retry goes straight to preflight). NOTE: this blocks the ENTIRE serialized devops chain (installed-base finalization, catalog deploy, entity-audit-trail, reference-data deploy, pm-assignment group 11, flowback/simulators/notifications).
## 29. deploy · devops-engineer · PASS · 2026-12-23T05:11:51Z
Galaxy-dev-ProjectManagement deployed UPDATE_COMPLETE (human-approved) after two in-scope infra fixes: MigrationFunction timeout 5m->10m (01094b77 — the 40-migration batch's cumulative async DDL waits exceeded 300s) + migration-runner interrupted-run recovery for orphaned async indexes (b15b2f9b, 14/14 tests). Migrations 0029-0122 all ledger-verified (incl. the DSQL-fixed 0029/0031/0050/0051/0115/0116/0117/0122), SSM policy seeded, outputs merged (24 stacks, m-2515 lesson). Task-10.1 smoke + demo dry-run 25/25. Task 10.1 ticked; deploy-report rewritten.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/deploy-report.md,openspec/changes/add-project-documents-and-notes/tasks.md,scripts/smoke_project_documents.py,infra/lib/project-management-stack.ts
- Issues: deploy-1 (minor, backend-developer): shared galaxy_common.db.migrate runner has the same interrupted-run gap (m-2607) — port the pg_indexes-verified recovery; latent, not urgent. deploy-2 (minor, code-reviewer): review-request m-2609 for the two deploy-stage infra fixes (timeout headroom, _already_exists guard, recovery ledger txn).
- Decision: Deploy gate PASS. Two minor follow-ups: deploy-2 (review of the deploy-stage infra fixes) gates archive — dispatch code-reviewer; deploy-1 (port recovery to shared runner) routed to backend-developer after the review (uses the reviewed logic). Then archive pd and continue the devops queue.
## 30. review-code · code-reviewer · PASS · 2026-12-23T05:13:51Z
Supplementary review of the two deploy-stage infra fixes: PASS. Timeout bump (01094b77) evidence-based (cumulative async-DDL waits, not a hang); _already_exists guard triple-gated (cannot swallow a genuine failure); recovery ledger write atomic+idempotent (autocommit=True -> real BEGIN/COMMIT); pg_indexes-verified recovery sound; 14 tests genuine (re-run green, ruff+mypy strict clean). Five minor/nit findings (RC-1..RC-5, m-2612..m-2616) non-blocking; RC-1 (job-completion check) + RC-3a (async-validate gap) routed to backend-developer in m-2607 for the shared-runner port. Change archivable with deployed code reviewed.
- Artifacts: openspec/changes/add-project-documents-and-notes/factory/review-code.md
- Issues: RC-1..RC-5 (minor, devops-engineer): non-blocking follow-ups on the PM bundle runner. deploy-1 (minor, backend-developer): port the recovery to the shared galaxy_common.db.migrate runner with RC-1/RC-3a fixes (m-2607).
- Decision: Review gate satisfied (build/test/review/docs/deploy all PASS). Archive pd. Follow-ups RC-1..RC-5 + deploy-1 are non-blocking — batch into a hygiene pass. Then resolve + continue the devops chain.

## 31. archive · factory · PASS · 2026-12-23T05:14:55Z
Archived add-project-documents-and-notes (34/34 tasks; all artifacts done; test/code/security reviews PASS; deployed to dev, smoke + demo 25/25). Spec deltas synced to main specs: project-management (+9 requirements — TMF667 documents + notes) and project-portal (+4 — document/note UI); 21/21 main specs validate. Archived capabilities: project-management, project-portal. Deploy cleanup: none — dev resources retained (showcase environment); the full-run keep-vs-destroy decision is deferred to end-of-run.
- Artifacts: openspec/changes/archive/2026-12-23-add-project-documents-and-notes/
- Issues: RC-1..RC-5 (minor, devops-engineer) + deploy-1 (minor, backend-developer) — non-blocking follow-ups, batched into a hygiene pass
- Decision: pd complete. Next: resolve + continue the serialized devops chain.
