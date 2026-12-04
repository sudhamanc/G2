# Factory log: add-identity-access

## 1. requirements · product-analyst · dispatched · 2026-12-04T18:40Z
Change 3 of the platform-foundations initiative, on stacked branch change/add-identity-access. Requirements dispatch sent.

## 2. requirements · product-analyst · PASS · 2026-12-04T19:10Z
proposal.md and specs/identity-access/spec.md written: 8 ADDED requirements / 27 scenarios — PKCE user sign-in, M2M client-credentials tokens, platform-wide token enforcement (401 TMF errors), fail-closed policy-service authorization (503 on unavailability), TMF672-shaped admin management of users/roles/PM-to-customer assignments with idempotent commands, customer-scoped demo collection, admin-only audit trail. Carry-forwards: TM-01 principal binding scoped as build-stage verification (no py-common delta); /health keep-unauthenticated decision recorded with opaque build identifier; SR-01 left to devops. Naming discipline followed. validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-identity-access/proposal.md, openspec/changes/add-identity-access/specs/identity-access/spec.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 3 (HLD) with solution-architect.

## 3. hld · solution-architect · PASS · 2026-12-04T19:40Z
HLD written: Cognito user pool (PKCE + M2M client credentials, roles as cognito:groups), GalaxyHttpApi authorizer seam populated with HttpJwtAuthorizer (audience = both client ids, exploiting the aud-or-client_id fallback for M2M tokens; TMF 401 via gateway-response override — build-verification item), Verified Permissions Cedar decisions fail-closed via a new galaxy_common.policy helper with assignments passed as request context from DSQL (no entity sync, immediate effect), TMF672-shaped admin APIs (role/userRole + user, customerAssignment, auditEntry, demoCustomer, demoCustomerRecord) with idempotent commands and admin-only audit, secrets only in Secrets Manager, idempotent seed/demo path for Act 3. First shared DSQL cluster (Galaxy-dev-Foundation) + idempotency table. /health stays unauthenticated; version becomes an opaque hash (platform-baseline spec verified to still hold). Idle ≈ $0. 10 questions flagged for LLD. `## High-level design` present; validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-identity-access/design.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 4 (LLD) with technical-designer; answer the ten questions, verify the flagged build risks (DSQL CDK path, VP construct, gateway-response availability) against current docs.

## 4. lld · technical-designer · PASS · 2026-12-04T20:15Z
Detailed design written: Cognito resources, CDK constructs (DSQL L1 CfnCluster — no CLI bootstrap needed; VP L1 CfnPolicyStore/CfnPolicy — no alpha module), galaxy_common.auth/policy helper surface, DSQL DDL for seven identity_* tables, audit design, seed/demo path, test design mapping all 30 spec scenarios (handoff's 27 undercounts; spec has 30). contracts/openapi/identity-access.yaml created (Redocly-clean, TMF672-shaped, cognitoBearer scheme); no AsyncAPI (no events, stated); health.yaml doc-only update (opaque version). One HLD mechanism superseded on verified evidence: HTTP APIs do not support custom gateway responses → TMF-shaped 401 implemented via handler-side JWT authentication (galaxy_common.auth wired into tmf_handler), preserving the spec's code/reason guarantee; flagged for the security reviewer. validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-identity-access/design.md, contracts/openapi/identity-access.yaml, contracts/openapi/health.yaml
- Issues: none
- Decision: Gate PASS. Proceed to Stage 5 (threat model) with security-reviewer; the handler-side JWT auth substitution is the key item to scrutinize.

## 5. threat-model · security-reviewer · CHANGES_REQUESTED · 2026-12-04T20:45Z
STRIDE threat model: 2 major + 6 minor, all owner technical-designer. Majors: TM-01 galaxy_common.auth leaves principal-kind classification, token_use=="access" and algorithms=["RS256"] pinning unspecified (User→Client misclassification fail-open risk); TM-02 handler-side auth is opt-in per handler (forgotten auth= silently creates an anonymous endpoint — the pattern later components copy). Minors: role-removal revocation window, PATCH mutable-field allowlist, deny-audit-write failure path, secret-log redaction + no-rotation acceptance + teardown orphans, brute-force/MFA acceptance, JWKS-refetch bound. Sound areas: fail-closed VP, principal-scoped idempotency, Secrets-Manager-only secrets, default-deny Cedar, two-layer IDOR.
- Artifacts: openspec/changes/add-identity-access/factory/threat-model.md
- Issues: threat-model-1..8 (2 major, 6 minor; owner technical-designer)
- Decision: Send all eight issues to technical-designer for an LLD revision (cycle 1 of max 2), then re-run the threat model.

## 6. lld · technical-designer · dispatched · 2026-12-04T20:50Z
Sent the eight threat-model findings (TM-01..08) for an LLD revision.

## 7. lld · technical-designer · PASS · 2026-12-04T21:15Z
LLD revised in place: all eight findings closed. TM-01: principal-kind rule sub==client_id ⇒ Client else User (never absence of cognito:groups), token_use=="access" verification, algorithms=["RS256"] pinning — as build-verification requirements with unit-test proofs. TM-02: tmf_handler auth required-by-default (construction-time failure; reviewed exempt marker). Minors: revocation window recorded, PATCH allowlist, audit-failure-stays-denied + append-only-by-convention, secret-log verification + no-rotation acceptance + teardown runbook, brute-force acceptance, JWKS refetch bound (1 per jwks_url per 60 s). validate --strict passes.
- Artifacts: openspec/changes/add-identity-access/design.md
- Issues: none
- Decision: Re-run threat-model verification (cycle 1 of max 2) with security-reviewer.

## 8. threat-model · security-reviewer · re-verification dispatched · 2026-12-04T21:20Z
Re-verifying TM-01..08 closure in the revised design.md.

## 9. threat-model · security-reviewer · PASS · 2026-12-04T21:40Z
Re-verification complete: all eight findings closed in the revised design body text (deterministic principal-kind rule, token_use check, RS256 pinning, required-by-default auth with construction-time failure, revocation windows, PATCH allowlist, audit-failure-stays-denied, secret-log verification + teardown runbook, brute-force acceptance, JWKS refetch bound). No new issues. threat-model.md updated with re-verification table and final PASS.
- Artifacts: openspec/changes/add-identity-access/factory/threat-model.md
- Issues: none
- Decision: THREAT-MODEL GATE PASS (cycle 1). Proceed to Stage 6 (plan) with delivery-planner.

## 10. plan · delivery-planner · dispatched · 2026-12-04T21:45Z
Sent the approved design + threat model for task breakdown.

## 11. plan · delivery-planner · PASS · 2026-12-04T22:05Z
tasks.md written: 37 owner-tagged tasks in 9 groups (backend 16, devops 12, test 6, tech-writer 3). All eight TM findings map to explicit tasks; DSQL cluster risk sequenced first (1.5) with fallback; full §8.7 test surface covered; deploy group 9 clearly marked. validate --strict passes (verified by factory).
- Artifacts: openspec/changes/add-identity-access/tasks.md
- Issues: none
- Decision: Gate PASS. Proceed to Stage 7 (build). Dispatch: parallel {backend 1.1–1.4, devops 1.5} → backend 2.1 → backend 3.1–3.5 → backend 4.1–4.6 + devops 5.1–5.7 → backend 6.1 + devops 6.2. Test (group 7) → Stage 8; docs (group 8) → Stage 10; deploy (group 9) → Stage 11.

## 12. build · backend-developer + devops-engineer · dispatched · 2026-12-04T22:10Z
Group 1 dispatched in parallel: backend 1.1–1.4 (scaffolding, pyjwt dep, contract lint, health doc) and devops 1.5 (DSQL path verification).

## 13. build · devops-engineer · PASS · 2026-12-04T22:30Z
Task 1.5 DONE: DSQL cluster creation path verified at synth level — L1 CfnCluster in aws-cdk-lib 2.278.0 synths AWS::DSQL::Cluster, cdk-nag zero findings, both guard aspects pass. New infra/test/dsql-synth.test.ts (5 tests). CLI-bootstrap contingency documented as fallback only. Biggest build risk resolved — no CLI bootstrap needed. Note: root npm run check currently fails on backend's in-progress files (expected, mid-flight).
- Artifacts: infra/test/dsql-synth.test.ts, infra/README.md, factory/build-notes.md
- Issues: none
- Decision: Awaiting backend 1.1–1.4 before dispatching group 2.