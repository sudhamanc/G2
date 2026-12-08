# Factory log: add-model-registry

## 1. scope + requirements · product-analyst · PASS · 2026-12-08T08:20Z
Scoped as one internal capability (no TMF API). proposal.md + specs/model-registry/spec.md (6 MODIFIED, 3 ADDED requirements; 9 requirements / 30 scenarios total) committed 700547e; validate --strict passes. Admin-managed profiles, resolution to runtime config, secret-reference-only credentials with rotation, agent-to-profile bindings rebindable without deploy, cycle-safe fallbacks, connectivity testing, hub events + audit.
- Artifacts: openspec/changes/add-model-registry/{proposal.md,specs/model-registry/spec.md}
- Issues: none
- Decision: FAST TRACK — dispatch the technical-designer for ONE combined HLD+LLD design pass (the solution-architect/technical-designer split is collapsed for speed); keep the key contracts (contract-first).

## 2. design (fast-track combined HLD+LLD) · technical-designer · PASS · 2026-12-08T08:31Z
Combined fast-track design + 2 contracts landed (3ce405b). design.md: High-level + Detailed (decisions D1-D12, risks R1-R5, data model 4 DSQL tables incl. component outbox no DynamoDB, Cedar/IAM, error model, test hooks). Contracts: contracts/openapi/model-registry.yaml (admin API: modelProfile CRUD + activate/deactivate/test, name-keyed resolution with three distinguishable failures, agentModelBinding rebind, admin-only audit) + contracts/asyncapi/model-registry.yaml (hub events) — both Redocly lint-clean. openspec validate --strict passes. R2 (connectivity test fetches the credential value) + R3 (any-authenticated read/resolution grant) flagged for the security reviewer in design Risks; no new ADR (BYO-model is AGENTS.md §2.5).
- Artifacts: openspec/changes/add-model-registry/design.md, contracts/openapi/model-registry.yaml, contracts/asyncapi/model-registry.yaml
- Issues: R2/R3 flagged for security-reviewer
- Decision: FAST TRACK — dispatch the security-reviewer for the lean pre-build threat sketch (address R2/R3); then plan.

## 3. threat-model (fast-track lean sketch) · security-reviewer · PASS · 2026-12-08T08:32Z
Lean pre-build threat sketch written (12 threats + Galaxy checks; 4d0e5b2). R2 (connectivity test fetches the credential value) ACCEPTABLE with build-verify — test fetches value in-memory/bounded, must never log/echo it. R3 (any-authenticated read/resolution grant) ACCEPTABLE with build-verify — resolution returns ARN/config only, never a value; admin mutations stay Cedar-gated. Top pre-build concern: T-2/R2 — the connectivity test is the one value-touching path; guard against the value leaking into logs/errors/reason. Full STRIDE model + security review deferred to post-build.
- Artifacts: openspec/changes/add-model-registry/factory/threat-model.md
- Issues: none (R2/R3 build-verify obligations carried)
- Decision: FAST TRACK — dispatch the delivery-planner for tasks.md (owner-tagged); the build carries the threat-sketch mitigations + the R2/R3 build-verify obligations.

## 4. plan · delivery-planner · PASS · 2026-12-08T08:35Z
tasks.md written — 23 owner-tagged verifiable tasks in 9 dependency-ordered groups (backend 12, devops 4, test 5, tech-writer 2). Group 6 (infra) parallel with groups 1-5; docs (group 8) deferred to post-build; group 9 marked deploy stage. All threat-sketch mitigations map to tasks, R2/R3 build-verify obligations carried into 3.2/3.3/4.3/6.2 + pinned by security tests in 7.2; all 30 spec scenarios traced via 7.5. validate --strict passes; committed fa5ad8d.
- Artifacts: openspec/changes/add-model-registry/tasks.md
- Issues: none
- Decision: FAST TRACK — dispatch the build (backend-developer for the service groups, devops-engineer for the infra group in mode build); test + docs + deploy are separate stages.

## 5. build (infra group 6) · devops-engineer · PASS · 2026-12-08T09:07Z
Group 6 (6.1-6.2) built + committed (918121f, 53bd82a): 6.1 additive platform entries (ComponentIdentities publisher registry, Identity Cedar schema actions + readModelRegistry permit, EventHub outbox registry) + 6.2 the Galaxy-dev-ModelRegistry stack (API Lambda with the design §11 env, HTTP API, DSQL migration CR, modelRegistryPublishBinding, least-privilege IAM per T-9, ApiEndpoint output). npm run infra:check green (37 workspaces + cdk synth, cdk-nag clean); jest 20 new stack tests assert the env / scoped secret grants (no wildcard, no events:PutEvents) / additive entries / outputs. Not deployed (group 9 is deploy).
- Decision: FACTORY CONFIRMS the publish-binding placement — modelRegistryPublishBinding lives in the ModelRegistry stack (not Identity) to avoid a CFN cycle (Identity -> ModelRegistry -> Identity). Sound; confirmed (board m-0778).
- Issues: none
- Decision: build partial — infra (group 6) done; backend (groups 1-5) still building. Test stage waits for the backend.

## 6. build (backend groups 1-5) · backend-developer · PASS · 2026-12-08T09:07Z
Groups 1-5 implemented + committed per group (e365936, 4add4d3, cd4ad73, f791b67, 1543dac, 154795c): contracts linted (1.1), service scaffolded (1.2), 4 DSQL tables + component outbox with parity test (2.1), parameterized repository (2.2), domain validation/cycle-safe fallbacks/resolution/SSRF-guarded connectivity probe (3.1-3.3), the admin API with Cedar fail-closed auth (4.1-4.4), the two hub events + dedicated M2M provider (5.1). 190 unit tests green; ruff + mypy --strict clean. R2/R3 build-verify obligations carried (sentinel caplog, SSRF pre-connect rejection, resolution never returns a value, audit/outbox guarded by assert_no_secrets). Group 6 (infra) landed in parallel (devops). Groups 7-9 untouched as assigned.
- Artifacts: services/model-registry/{src,migrations,outbox,tests}/
- Issues: none
- Decision: BUILD COMPLETE (backend 1-5 + infra 6). FAST TRACK — dispatch risk-based testing (test-engineer group 7) + code review (code-reviewer) + full threat model & security review (security-reviewer) in parallel; then deploy, docs (deferred), archive.

## 7. review-code · code-reviewer · CHANGES_REQUESTED · 2026-12-08T09:10Z
High-quality build (parameterized SQL, fail-closed Cedar, scoped IAM, transactional outbox with parity guard, R2/T-2 credential hygiene met, 190 tests re-run green), but 1 major + 3 minor + 2 nit. MAJOR review-code-1: the connectivity probe SSRF guard validates resolved IPs but _pinned_transport connects by hostname (re-resolving at connect time) — the integration-hub pinned-client pattern (D12/T-4) is not implemented; DNS rebinding defeats the guard on the highest-risk path (domain.py:572-592). Fix: reuse the integration-hub _open_pinned_socket/_PinnedHTTPSConnection pattern + add a rebinding test. MINORS: review-code-2 (GALAXY_MODEL_SECRET_PREFIX/GALAXY_OUTBOX_TABLE set but never read — wire or drop), review-code-3 (Cedar resource strings ModelRegistry/RegistryAudit drift vs the identity schema ModelProfile/AgentModelBinding/ModelRegistryAudit — align before STRICT), review-code-4 (_set_state/patch_model_profile read-modify-write across two transactions with no state guard — concurrent admin mutations can duplicate events/audit). Board m-0781..m-0784 to backend-developer.
- Decision: the test + security review are still running on this code — BATCH the code-review fixes with their findings once they land (one backend-developer fix dispatch, then regression test + re-review), avoiding a worktree conflict + stale test results. Cycle 1 of 2.

## 8. review-security (full threat model + security review) · security-reviewer · PASS · 2026-12-08T09:11Z
Full STRIDE threat model delivered (factory/threat-model.md, replacing the lean sketch) + security code review complete (factory/review-security.md). PASS — 0 blockers, 0 majors, 2 minors. All R2/R3 build-verify obligations hold in code: the probe credential is in-memory-only + sentinel-tested, resolution returns ARNs never values, admin mutations are Cedar-gated fail-closed, IAM scoped with no wildcard secret access, dependencies/tests clean (190 tests green, pip-audit/npm audit clean, synth IAM scoped, secrets grep clean). Minors: SEC-01 (domain.py:572 _pinned_transport validates resolved IPs but HTTPSConnection re-resolves at connect — DNS-rebinding TOCTOU; pin the validated IP per the integration-hub pattern; board m-0785) = the code review review-code-1 major; SEC-02 (dead GALAXY_MODEL_SECRET_PREFIX config; board m-0786) = review-code-2.
- Decision: security review PASS (minors non-blocking but fold into the fix batch). The test stage is still running — batch the code-review major/minors + SEC-01/SEC-02 + any test findings into ONE backend-developer fix dispatch once the test lands, then regression test + re-review.
