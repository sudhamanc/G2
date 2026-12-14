# Factory log: add-reference-data-management

## 1. requirements · product-analyst · PASS · 2026-12-14T07:28:35Z
Scoped by consolidation roadmap row 22 (early-and-cheap per sequencing notes). Change created: proposal.md + strictly-additive deltas product-catalog (9 reqs: vendor/accessProvider/reasonCode registry, catch-all rejection, (type,code) uniqueness, retire-never-delete, events, role gating, no-code-release) and service-catalog (milestoneCode/jeopardyCode same contract). OM-CAT-19 covered; strict validation green. Decision m-1469.
- Artifacts: openspec/changes/add-reference-data-management/proposal.md,openspec/changes/add-reference-data-management/specs
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect)
## 2. hld · solution-architect · PASS · 2026-12-14T09:22:47Z
HLD PASS: one referenceData resource family per existing catalog service (no new stacks/APIs/identities; idle cost ≈ $0); per-component DSQL tables UNIQUE(type,code), retire-never-delete, attributes jsonb never indexed; shared py-common catch-all validator; additive fail-closed Cedar manageReferenceData; no read cache → immediate effect. ADR-0021 (collide; renumber). validate green; m-1469 adopted (m-1498), decision m-1500, m-1468 answered.
- Artifacts: openspec/changes/add-reference-data-management/design.md
- Issues: none
- Decision: Gate PASS; dispatch LLD next. ADR renumber deferred.
## 3. lld · technical-designer · PASS · 2026-12-14T14:35:35Z
LLD PASS: full ## Detailed design (~700 lines, resolution index answers all 9 HLD questions) + additive referenceData resource family in both catalogs' OpenAPI (/referenceData list/create + /referenceData/{id} get/patch, full schemas/examples/params) AND AsyncAPI (referenceDataStateChange channel + ReferenceDataStateChangeEvent). Per-component DSQL tables UNIQUE(type,code), text+CHECK enums, jsonb never indexed, structural retire-never-delete; shared py-common catch-all validator with GALAXY_REFERENCE_DATA_RESERVED_TOKENS override; additive fail-closed Cedar manageReferenceData (users only, deny→403+audit, VP error→503+audit); zero new IAM/secrets/infra; Studio /operations/reference-data screen. Redocly-valid; concurrency-verified intact against #21's in-flight edits. validate --strict green. NOTE: catalog-service migration numbers 0008–0010/0022–0024 claimed for #21 coordination (board m-1582) — factory to verify no collision with #21 at build.
- Artifacts: openspec/changes/add-reference-data-management/design.md
- Issues: none
- Decision: Gate PASS. design.md committed; 4 shared catalog contract files deferred to the integration commit (#21 still editing them). Dispatch threat-model (security-reviewer).
