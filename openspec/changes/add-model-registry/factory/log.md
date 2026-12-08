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
