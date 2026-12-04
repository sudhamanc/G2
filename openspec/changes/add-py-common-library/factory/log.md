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