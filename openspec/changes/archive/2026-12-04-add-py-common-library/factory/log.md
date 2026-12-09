# Factory log: add-py-common-library

## 1. requirements · product-analyst · PASS · 2026-12-04T11:00Z
proposal.md and specs/py-common/spec.md written: 12 ADDED requirements / 27 scenarios covering correlation-aware structured logging, correlation propagation across events/async invocations, TMF base resource shape, TMF error model with status mapping, unexpected-failure containment as TMF-shaped 500 (folds in RC-02 from change 1), bounded jittered OCC retry with TMF 503 on exhaustion, atomic state-change + outbox commit, CloudEvents/TMF688 envelope, idempotent commands (sequential/concurrent duplicates, natural key, key independence), secret hygiene, zero-config tooling pickup, sample handler. Change-1 follow-ups SR-01/02/03, RC-01, RC-03..08, TM-01 listed out of scope with pointers. services/health explicitly not migrated. validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-py-common-library/proposal.md, openspec/changes/add-py-common-library/specs/py-common/spec.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 3 (HLD) with solution-architect.

## 2. hld · solution-architect · PASS · 2026-12-04T11:25Z
HLD written: one galaxy_common package with six submodules (observability, tmf, db, events, idempotency, secrets) + handler factory guaranteeing correlation logging, TMF models, contained 500 (RC-02), optional idempotency. OCC retry via db.transaction() with injectable executor; outbox = envelope + transactional OutboxWriter + Publisher protocol (bus/sweeper stay in add-event-hub); dual-key idempotency; secret hygiene by construction; sample handler = executable documentation, faked/moto'd, NOT deployed (idle cost stays $0). 9 decisions, no ADRs. 9 open questions for LLD. `## High-level design` present; validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-py-common-library/design.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 4 (LLD) with technical-designer; answer the nine open questions.

## 3. lld · technical-designer · PASS · 2026-12-04T11:55Z
Detailed design written: galaxy_common module/API surface (six submodules + tmf_handler factory + shipped testing module with FakeExecutor/InMemoryPublisher), DSQL transaction/OCC retry on aurora-dsql-python-connector 0.2.7 (injectable provider, 5-attempt full jitter, SQLSTATE 40001/OC000 detection, TMF 503 on exhaustion), outbox DDL + OutboxWriter + Publisher protocol (EventBridge impl deferred to change 4), Powertools 3.x idempotency with bounded concurrent-duplicate wait loop, redaction filter + assert_no_secrets guard, async correlation payload shape, sample-handler design with full 27-scenario test matrix, packaging verified against PyPI. All nine HLD questions + three Open Questions answered. No wire contracts (Impact lists none — stated explicitly). validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-py-common-library/design.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 5 (threat model) with security-reviewer; focus on secret hygiene, idempotency replay semantics, outbox payload guard and the handler factory's error containment.

## 4. threat-model · security-reviewer · CHANGES_REQUESTED · 2026-12-04T12:20Z
STRIDE threat model of galaxy_common: 2 major + 5 minor findings, all owned by technical-designer. Majors: TM-01 idempotency keys lack a caller dimension (cross-caller response replay), TM-02 inbound X-Correlation-Id taken verbatim (log injection/flooding). Minors: TM-03 secret-access-key pattern missing, TM-04 stored idempotency bodies bypass assert_no_secrets, TM-05 testing fakes in prod distribution, TM-06 invoke_async function_name must be constant, TM-07 connection cache key omits region.
- Artifacts: openspec/changes/add-py-common-library/factory/threat-model.md
- Issues: threat-model-1..7 (2 major, 5 minor; owner technical-designer)
- Decision: Send all seven issues to technical-designer for an LLD revision (cycle 1 of max 2), then re-run the threat model.

## 5. lld · technical-designer · dispatched · 2026-12-04T12:25Z
Sent the seven threat-model findings (TM-01..07) for an LLD revision.

## 6. lld · technical-designer · PASS · 2026-12-04T12:45Z
LLD revised in place: all seven findings closed (principal-scoped idempotency keys + two-principals contract test, correlation-id validation ≤64/[A-Za-z0-9._-]+ in resolve and restore, AWS secret-access-key pattern, assert_no_secrets before store write, testing module test-only via [testing] extra + import warning, invoke_async constant-ARN note, region in connection cache key). Closure table added. validate --strict passes.
- Artifacts: openspec/changes/add-py-common-library/design.md
- Issues: none
- Decision: Re-run threat-model verification (cycle 1 of max 2) with security-reviewer.

## 7. threat-model · security-reviewer · re-verification dispatched · 2026-12-04T12:50Z
Security reviewer re-verifying TM-01..07 closure in the revised design.md.

## 8. threat-model · security-reviewer · PASS · 2026-12-04T13:10Z
Re-verification complete: all seven findings closed against the revised design body text (principal-scoped idempotency keys, validated correlation ids at both boundaries, secret-access-key pattern, store-path secret guard, test-only fakes behind three guards, constant-ARN invoke rule, region in cache key). threat-model.md updated with re-verification table, three code-stage carry-forward notes, final PASS.
- Artifacts: openspec/changes/add-py-common-library/factory/threat-model.md
- Issues: none
- Decision: THREAT-MODEL GATE PASS (cycle 1). Proceed to Stage 6 (plan) with delivery-planner; carry the three code-stage notes into the plan.

## 9. plan · delivery-planner · dispatched · 2026-12-04T13:15Z
Sent the approved design + threat model for task breakdown.

## 10. plan · delivery-planner · PASS · 2026-12-04T13:35Z
tasks.md written: 26 owner-tagged tasks in 11 dependency-ordered groups (backend 18, test 5, tech-writer 3). All seven TM findings map to explicit build tasks; carry-forward notes are tasks 10.3a-c; audits 1.2/10.5; deploy group intentionally omitted (no deployable surface — sample handler test-only), reason recorded. validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-py-common-library/tasks.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 7 (build). All backend groups are sequential within packages/py-common, so dispatch in two batches: batch A = groups 1–6 (scaffolding, observability, tmf, db, events, secrets); batch B = groups 7–9 (idempotency, handler factory + testing module, sample handler). Then test-engineer (group 10) and tech-writer (group 11).

## 11. build · backend-developer · dispatched · 2026-12-04T13:40Z
Batch A (groups 1–6) dispatched. Batch B (groups 7–9) follows.

## 12. build · backend-developer · PASS · 2026-12-04T14:20Z
Batch A (groups 1–6, 13 tasks) DONE: galaxy_common observability/correlation (TM-02 validation at both sources), TMF resource+error models, DSQL access with bounded jittered OCC retry (retryability checked before OperationalError branch) + migrations, transactional outbox + CloudEvents envelope (fail-closed secret guard, row id == eventId), secret hygiene (RedactionFilter wired), workspace scaffolding. 54 unit tests, 94% coverage, ruff/mypy --strict/pytest green, zero tooling-config change, pip-audit clean. Groups 7–9 remain stubs as instructed. 8 commits.
- Artifacts: packages/py-common/**, services/sample-handler/pyproject.toml, uv.lock, factory/build-notes.md
- Issues: none
- Decision: Dispatch batch B (groups 7–9: idempotency with TM-01/TM-04, handler factory, testing module with TM-05, sample handler).

## 13. build · backend-developer · dispatched · 2026-12-04T14:25Z
Batch B (groups 7–9) dispatched to the same session.

## 14. build · backend-developer · PASS · 2026-12-04T15:00Z
Batch B (groups 7–9) DONE: idempotency (TM-01 principal-scoped keys from verified JWT sub/client_id with anonymous fallback, bounded concurrent wait → 503, 256 KB guard, TM-04 secret guard before store write), tmf_handler 5-step wiring with contained TMF-shaped 500 (RC-02) and map_exception (OCC→503, unique-violation→409), TM-05-guarded testing module, sample handler POST /sample-orders proving all conventions end to end (faked/moto'd). 90% coverage on galaxy_common, all workspaces green, zero tooling-config change. Minor note: mypy 2.4.1 does not honor populate_by_name for @-aliased fields — TmfResource construction is type-safe via model_validate (runtime unaffected); flagged for technical-designer ergonomics review.
- Artifacts: packages/py-common/src/galaxy_common/{idempotency,handler,testing}.py, services/sample-handler/**, tasks.md
- Issues: none (one minor ergonomics note)
- Decision: BUILD GATE PASS — 18/26 ticked; remaining 8 are test (group 10) and docs (group 11) tasks. Proceed to Stage 8 (test) with test-engineer.

## 15. test · test-engineer · dispatched · 2026-12-04T15:05Z
Sent change id, files-changed list and test tasks 10.1–10.5 (traceability matrix, hypothesis, carry-forward notes, zero-config tooling, quality gate).

## 16. test · test-engineer · PASS · 2026-12-04T15:40Z
All 28 spec scenarios (spec has 28, not 27) mapped to named passing tests — 92 py-common + 6 sample-handler, independently re-run. Added 6 hypothesis property tests + 6 carry-forward tests; three carry-forward notes executed and recorded (testing-module grep hit is the design-sanctioned InMemoryPublisher import in the test-only sample handler). Zero-config tooling verified both ways. Quality gate green: npm run check exit 0, mypy --strict clean, coverage 91%/100%, pip-audit clean, validate --strict valid. Commit da81e13. No defects.
- Artifacts: factory/test-report.md, packages/py-common/tests/{test_property,test_carryforward}.py
- Issues: none
- Decision: TEST GATE PASS (full scenario coverage). Proceed to Stage 9: code-reviewer and security-reviewer in parallel.

## 17. review · code-reviewer + security-reviewer · dispatched · 2026-12-04T15:45Z
Both reviews dispatched in parallel: code-reviewer (§8.5/§8.2/§8.4 standards, design conformance, test quality, mypy ergonomics note) and security-reviewer (TM-01..07 code verification, contained-500 leakage, redaction coverage, outbox guard).

## 18. review-security · security-reviewer · PASS · 2026-12-04T16:10Z
Security review PASS (minor-only). All seven TM fixes verified in code incl. carry-forward notes; contained-500 structurally leak-free; outbox guard fail-closed; no secrets in repo; pip-audit clean. Three minor findings (owner backend-developer): SEC-01 outbox guard misses envelope extensions (orderid), SEC-02 stored-response headers unguarded, SEC-03 required=False + no-key hits Powertools raise_on_no_idempotency_key (fail-closed; needs config fix or documentation + regression test).
- Artifacts: factory/review-security.md
- Issues: review-security-1/2/3 (minor)
- Decision: Awaiting code-reviewer before the review gate.

## 19. review-code · code-reviewer · CHANGES_REQUESTED · 2026-12-04T16:30Z
Code review: 1 major + 5 minor + 4 nits, all owner backend-developer. Major: IdempotencySpec(required=False) with no key raises Powertools IdempotencyKeyError (raise_on_no_idempotency_key=True) instead of running the core → contained 500 (reproduced; overlaps security SEC-03). Minors: migrate() never commits on autocommit=False connection, double event parsing, opaque KeyError on missing IDEMPOTENCY_TABLE_NAME, duplicated testing table-creation, wrong-shaped _rows_of fallback. Done well: all seven TM closures, §8.4 discipline, contained 500, 98 behavior-asserting tests.
- Artifacts: factory/review-code.md
- Issues: review-code-1 (major), review-code-2..6 (minor), 4 nits
- Decision: Dispatch fixes to backend-developer (mode build): review-code-1..6 plus security minors SEC-01 (outbox envelope-extension guard) and SEC-02 (stored-response headers) — SEC-03 is the same defect as review-code-1. Then test-engineer regression, then re-run code-reviewer only (cycle 1 of max 2). Security reviewer PASSed, no re-run required.

## 20. build · backend-developer · dispatched · 2026-12-04T16:35Z
Fix dispatch sent (review-code-1..6, SEC-01, SEC-02; nits optional).

## 21. build · backend-developer · PASS · 2026-12-04T17:00Z
All eight findings fixed: review-code-1/SEC-03 (no-key path bypasses stamped-key decorator, gateway regression test), review-code-2 (migrate commits per statement in conn.transaction), review-code-3 (single parse via ContextVar), review-code-4 (lazy RuntimeError for missing table env), review-code-5 (dedup), review-code-6 (_rows_of shape), SEC-01 (full-envelope guard incl. orderid), SEC-02 (header guard). Nits RC-07/08/09 fixed; RC-10 deferred to technical-designer. 98 py-common tests (6 new regression), 92% coverage, all gates green. Two commits.
- Artifacts: packages/py-common/src/galaxy_common/**, tests/**
- Issues: none
- Decision: Run test-engineer regression, then re-run code-reviewer (cycle 1 of max 2).

## 22. test · test-engineer · dispatched · 2026-12-04T17:05Z
Regression pass dispatched (full suite + non-vacuity proof for the major fix).

## 23. test · test-engineer · PASS · 2026-12-04T17:25Z
Regression green: 98 py-common + 6 sample-handler tests, npm run check exit 0, coverage 92%/100%, mypy --strict clean. All six regression tests proven non-vacuous by mutation (major fix fails with the reviewer's exact IdempotencyKeyError when the defect is reintroduced). Traceability matrix unchanged; Regression pass section added. Commit 4465fbb.
- Artifacts: factory/test-report.md
- Issues: none
- Decision: Re-run code-reviewer (cycle 1 of max 2).

## 24. review-code · code-reviewer · re-review dispatched · 2026-12-04T17:30Z
Re-verifying the eight fixes + nits in the updated code.

## 25. review-code · code-reviewer · PASS · 2026-12-04T17:50Z
Re-review PASS: all cycle-1 findings verified fixed (major required=False path confirmed by re-running the reviewer's original reproduction script; mutation-proven regression test; migrate commits; parse-once ContextVar checked for thread/nesting safety; lazy table resolution; dedup; _rows_of shape; nits RC-07..09). SEC-01/SEC-02 guards verified. No new defects. Independent gate re-run green.
- Artifacts: factory/review-code.md
- Issues: none (RC-10 nit deferred to technical-designer, no code change)
- Decision: REVIEW GATE PASS — code-reviewer PASS (cycle 1), security-reviewer PASS. Proceed to Stage 10 (docs) with tech-writer (group 11). Stage 11 (deploy) will be skipped with a recorded reason: no deployable surface (sample handler is test-only).

## 26. docs · tech-writer · dispatched · 2026-12-04T17:55Z
Sent tasks 11.1–11.3 (py-common README, sample-handler README, demo script).

## 27. docs · tech-writer · PASS · 2026-12-04T18:20Z
Tasks 11.1–11.3 DONE (commit d5d9e7f): packages/py-common/README.md (public surface, verified examples, env-var table, TM-05 rule), services/sample-handler/README.md, docs/demo/add-py-common-library.md (5-minute demo, all commands re-run), CHANGELOG entry. All 26 tasks ticked; validate --strict passes.
- Artifacts: packages/py-common/README.md, services/sample-handler/README.md, docs/demo/add-py-common-library.md, CHANGELOG.md
- Issues: none
- Decision: DOCS GATE PASS. Stage 11 (deploy): skipped: nothing deployable — the change adds no deployed surface (sample handler is test-only, no infra changes); recorded here per factory rules. Proceed to Stage 12 (archive).

## 28. deploy · factory · SKIPPED · 2026-12-04T18:21Z
skipped: nothing deployable — library + test-only sample handler, no infra or deployed code changed. Idle cost unchanged ($0/hour).

## 29. archive · factory · PASS · 2026-12-04T18:35Z
Archived add-py-common-library: all 4 artifacts done, 26/26 tasks, test-report/review-code/review-security all PASS (archive guidance satisfied). Delta spec synced: openspec/specs/py-common/spec.md created (12 requirements, 28 scenarios; validate --specs passes). Change moved to openspec/changes/archive/2026-12-04-add-py-common-library. Roadmap row 2 set to done.
- Artifacts: openspec/specs/py-common/spec.md, openspec/changes/archive/2026-12-04-add-py-common-library/
- Issues: none
- Decision: Change 2 DONE. No deploy cleanup decision needed (nothing deployed). Carried-forward follow-ups for add-identity-access: bind the idempotency principal claims to real Cognito authorizer context (TM-01 follow-up recorded in the LLD), revisit TM-01/SR-01 role scoping where relevant, RC-10 (technical-designer nit, no code change). Next: change 3, add-identity-access, Stage 2 (requirements).

## 30. requirements · product-analyst · dispatched · 2026-12-04T18:40Z
Change 3 started on stacked branch change/add-identity-access. Requirements dispatch sent.