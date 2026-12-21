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
## 4. threat-model · security-reviewer · PASS · 2026-12-14T17:20:38Z
STRIDE threat model (296 lines) verified against LLD + contracts + delivered code. Catch-all validator enforced case-insensitively on code AND name at create+patch (gap: casefold-only → F-1 minor); Cedar manageReferenceData fail-closed verified end-to-end (deny→403+audit, VP error→503+audit, User-only ICA-08, FORCE_FAIL pin — no fail-open); downstream poisoning: code/name bounded 128/256 but description/attributes unbounded (F-2 minor) + code no charset (F-3 advisory, residual R-3 for #6/#14); retire-never-delete structural (no DELETE route, guarded UPDATE, UNIQUE holds); event integrity defended by delivered hub boundary (source validation + per-component publish binding verified in publish.py, eventId dedupe); zero new IAM/secrets/infra confirmed against infra/lib. 3 minor findings (m-1617/1618/1619) for technical-designer — none changes specs, none blocks planning. factory/threat-model.md.
- Artifacts: openspec/changes/add-reference-data-management/factory/threat-model.md
- Issues: threat-model-1/2/3 (minor, technical-designer): F-1 unicode-normalize catch-all check; F-2 bound description/attributes; F-3 code charset (or accept R-3) — fold into plan/build
- Decision: Gate PASS; advance to plan. Instruct delivery-planner to fold F-1/F-2/F-3 as tasks.
## 5. plan · delivery-planner · PASS · 2026-12-16T05:39:39Z
Plan PASS: tasks.md written + validated (--strict, tasks artifact done); decision m-1725. Scope: per-component referenceData registry (vendor/accessProvider/reasonCode + milestoneCode/jeopardyCode), DSQL UNIQUE(type,code) retire-never-delete, shared py-common catch-all validator, additive fail-closed Cedar manageReferenceData, Studio screen; F-1/F-2/F-3 threat-model findings folded as tasks; migration numbers coordinate with #21 (m-1582).
- Artifacts: openspec/changes/add-reference-data-management/tasks.md
- Issues: none
- Decision: Gate PASS. Build dispatch queued (ramping concurrency after memory-guard fix).
## 6. build · backend-developer · PASS · 2026-12-16T06:52:34Z
Build PASS: all six backend tasks (1.1, 1.2, 2.1, 2.2, 3.1, 3.2) implemented + ticked. Shared py-common catch-all validator with F-1 unicode normalization (NFKC -> Cc/Cf strip -> trim -> casefold, comparison-only, stored values untouched so case-sensitive uniqueness unaffected), F-2 description bounded 2000 (contract maxLength + DDL CHECK) + serialized attributes capped 16384 bytes at the Pydantic boundary -> TMF 400, F-3 code charset pinned ^[A-Za-z0-9._-]{1,128}$ in both contracts + the Pydantic boundary. One DSQL table per component with UNIQUE(type,code), text+CHECK enums, jsonb attributes never indexed, retire-never-delete via guarded conditional UPDATE -> 409. Four tmf_handler routes per router Lambda with pinned validation order, transactional outbox (exactly-one/zero events), fail-closed Cedar manageReferenceData, principal-scoped idempotent create. Redocly lint clean on both contracts; ruff + mypy --strict clean; pytest green (py-common 393, product-catalog 254, service-catalog 575). No CHANGES_REQUESTED. Note: POWERTOOLS_METRICS_NAMESPACE set in product-catalog conftest.py (latent pre-existing MAX_METRICS issue exposed by the new tests, not a regression).
- Artifacts: packages/py-common/src/galaxy_common/reference_data.py,services/product-catalog/src/product_catalog/reference_data.py,services/service-catalog/src/service_catalog/reference_data.py
- Issues: none
- Decision: Gate PASS. Advance to TEST (test-engineer). Catalog-cluster #22; archive order #28 -> #22 -> #21. The #21 catalog build is HELD until #22 clears test->review->docs->deploy->archive (both touch product-catalog/service-catalog shared files).
## 7. test · test-engineer · CHANGES_REQUESTED · 2026-12-16T20:18:44Z
Test stage delivered: 54/54 scenarios traced, coverage 93-97%, contract suite 214 pass / 9 fail (2 from DEF-1, 7 pre-existing out-of-scope #21/#28). One defect blocks the conformance gate: DEF-1 (minor) — getReferenceData in both catalog contracts declares [200,401,404,500] but the handler returns TMF 400 for its declared fields=/X-Correlation-Id params (Schemathesis ST103). One-line additive contract fix (declare 400), precedent db29deda. UI e2e written but gated on apps/studio.
- Artifacts: openspec/changes/add-reference-data-management/factory/test-report.md,tests/contract/test_product_catalog_contract.py,tests/contract/test_service_catalog_contract.py,tests/integration/test_reference_data_local.py
- Issues: test-1 (minor, backend-developer per report but contracts/** is technical-designer scope): DEF-1 m-1860 — declare the 400 (ReferenceDataBadRequest) on getReferenceData in both contracts.
- Decision: Cycle 1 of 3. Route DEF-1 to technical-designer (contracts scope), batched with other contract items. Re-run test-engineer after the fix.
## 8. test · technical-designer · PASS · 2026-12-16T20:28:02Z
Contract-fix batch PASS: DEF-1 (getReferenceData 400 in both catalog contracts), TEST-N2 (resetSimulator 400), TEST-N3 (notifications 404-prose), TEST-IB-3 (seed siteId minLength:1), m-1847 (recipient_email DDL in notification design.md) + design record corrections for m-1584/m-1585/m-1628 (outbox-sweeper SQL-guard fullmatch + .join + residual; notification TM-6 AppSync per-user auth pin). Redocly clean on all five; openspec validate --strict green on all five touched changes; all nine addressed threads answered in-thread.
- Artifacts: contracts/openapi/product-catalog.yaml,contracts/openapi/service-catalog.yaml,contracts/openapi/notifications.yaml,contracts/openapi/simulators/email-capture.yaml,contracts/openapi/simulators/inventory.yaml
- Issues: none
- Decision: Re-tests unblocked: dispatch notification + reference-data test re-runs. TEST-IB-3 xfail lift folds into the installed-base round after the TEST-IB-1/2 fix lands.
## 9. test · test-engineer · PASS · 2026-12-16T20:54:59Z
Re-test PASS (cycle 2 of 3): DEF-1 fix (0e4edb50) verified — both Schemathesis ST103 getReferenceData failures green; contract suite 216 passed / 7 failed (all 7 pre-existing out-of-scope #21/#28 items); Redocly + openspec validate --strict green. test-report.md updated to PASS, DEF-1 resolved; m-1860 verified+closed by raiser. UI e2e (6.3) unchanged — gated on apps/studio.
- Artifacts: openspec/changes/add-reference-data-management/factory/test-report.md
- Issues: none
- Decision: Test gate PASS. Committing. Advance reference-data to review (code + security in parallel). Catalog (#21) build stays held until this review completes (shared files).
## 10. review-code · code-reviewer · PASS · 2026-12-16T21:01:57Z
Code review PASS: faithful build of the design — shared py-common catch-all validator (F-1 NFKC normalization, comparison-only), structural retire-never-delete (no DELETE route/statement + source-grep test), race-safe UNIQUE(type,code) + guarded retirement, transactional outbox exactly-one/zero with assert_no_secrets fail-closed, fail-closed Cedar on every mutation, DSQL-conformant migrations. 160 tests re-run independently green; all 54 scenarios behavior-tested. Seven minor/nit follow-ups posted (RC-1 paging tiebreaker, RC-2 docstring order, RC-3 contract wording, RC-4 rowcount default, RC-5 correlation-fallback divergence, RC-6 reload or {}, RC-7 e2e testid) — none blocks release.
- Artifacts: openspec/changes/add-reference-data-management/factory/review-code.md
- Issues: RC-1/2/4/5/6 (minor, backend-developer); RC-3 (minor, technical-designer); RC-7 (minor, test-engineer).
- Decision: Code review half PASS. Awaiting security review. Minor fixes batched after the security reviewer finishes (avoid editing code mid-review).
## 11. review-security · security-reviewer · PASS · 2026-12-16T21:02:33Z
Security review PASS, zero findings: fail-closed Cedar manageReferenceData gating (deny→403+audit, VP error→503+audit, User-only ICA-08, authorize-before-work), catch-all validator enforced at the boundary (F-1 NFKC/Cc-Cf/trim/casefold, comparison-only), closed extra=forbid models, immutable code/type (no UPDATE path), parameterized-SQL-only, DB-arbitrated uniqueness + principal-scoped idempotency (no TOCTOU), secret-free transactional outbox, clean dependency audits. Cedar policies (5.1) + Studio (4.1/4.2) pending by design — interim fail-closed.
- Artifacts: openspec/changes/add-reference-data-management/factory/review-security.md
- Issues: none
- Decision: Review gate satisfied (code + security PASS). Advance reference-data to docs + minor-fix batch. Catalog (#21) build release assessed.
## 12. build · devops-engineer · PASS · 2026-12-16T22:03:29Z
m-2030 infra sync PASS: service-catalog migrations 0022-0024 synced byte-for-byte into infra/lambda/service-catalog-migrations/ (mirroring the delivered bundle pattern), bundle pytest counts 23->26. Infra jest 556/556 green (the pre-existing 1-of-556 parity failure cleared); bundle pytest 12/12; cdk synth exit-0 nag-clean with the three migrations in the synthed MigrationFunction asset, so the deferred deploy will run them. m-2030 answered/fixed/verified/closed.
- Artifacts: infra/lambda/service-catalog-migrations/src/galaxy_service_catalog_migrations/sql/0022_service_reference_data.sql,infra/lambda/service-catalog-migrations/tests/test_migrations.py
- Issues: none
- Decision: Infra drift cleared. Committing. Releasing fulfillment group-7 infra (independent, infra/ free). Catalog group-9 queued behind the catalog backend (sweep Lambda dependency).
## 13. docs · tech-writer · PASS · 2026-12-19T12:55:08Z
Docs PASS (tasks 7.1-7.3): the three READMEs carry the reference-data registry sections (registry routes, fixed type sets, OM-CAT-19 catch-all rule + GALAXY_REFERENCE_DATA_RESERVED_TOKENS override, retire-never-delete lifecycle, events, config); the operations runbook + 5-minute demo script written; every documented flow exercised green through the local contract harnesses. packages/py-common/README.md is now ruff-format-clean — m-2172 cleared. CHANGELOG entry; tasks ticked. One open question for code-reviewer (m-2202): whether admin mutations work today via the adminFullAccess blanket or 403 until task 5.1's Cedar policy lands — the docs state the former.
- Artifacts: services/product-catalog/README.md,docs/runbooks/reference-data-operations.md,docs/demo/add-reference-data-management.md
- Issues: m-2202 (code-reviewer adjudication): admin-mutation claim vs review-code.md — does manageReferenceData work via the adminFullAccess blanket or fail closed until task 5.1's Cedar policy lands?
- Decision: Docs gate PASS. reference-data complete except the m-2202 adjudication + confirming task 5.1 (Cedar policy) status. Committing by explicit path (catalog backend is writing services/*/src concurrently).
## 14. build · devops-engineer · PASS · 2026-12-20T02:18:01Z
Task 5.1 delivered in 28f87ccb: two additive manageReferenceData Cedar policies, synth nag-clean zero new acknowledgments, exactly-two-policy diff. m-2202 answered (admin rides adminFullAccess blanket today; non-admin fails closed until deploy). Pre-existing jest failure red-flagged m-2279 (catalog bundle parity) for #21 group-9 owner.
- Artifacts: infra/lib/product-catalog-stack.ts,infra/lib/service-catalog-stack.ts
- Issues: none
- Decision: reference-data build+docs done; awaiting serialized deploy slot. Catalog group 9 unblocked — dispatch devops with m-2279 bundle-sync fix included.
## 15. review-code · code-reviewer · PASS · 2026-12-20T02:50:22Z
m-2280 (5.1 Cedar policies, 28f87ccb) PASS-with-note: statements byte-identical to design, count pins correct, zero IAM delta, zero new nag acks, stack suites 61/61. NOTE: hyphenated order-operations is the known fail-closed bug superseded by m-2317 — the platform-hygiene pass must rename to orderOperations BEFORE this change deploys; the deploy gate must not block on the superseded name. Also cleared m-2218 (appointment-flowback docs) + m-2223 (fulfillment-simulators docs), both PASS.
- Artifacts: openspec/changes/add-reference-data-management/factory/review-code.md
- Issues: none
- Decision: reference-data review gate closed (with the hygiene-pass prerequisite noted). Its deploy now REQUIRES the hygiene pass first. Devops queue after pd 7.1: installed-base deploy (critical path) -> hygiene pass -> reference-data deploy.
## 16. build · devops-engineer · PASS · 2026-12-21T01:08:52Z
Platform-hygiene pass landed (dbc59cc0): renamed the hyphenated Cedar role order-operations -> orderOperations (verbatim Cognito group, identity-stack.ts:204) in all 6 statements that still used it — productCatalogManageReferenceData, serviceCatalogManageReferenceData, inventorySubmitUpdate, inventoryManageAssignment, billingSubmitInstruction, billingManageInstruction. 'integration' appears in no delivered statement; installed-base policies + admin untouched; stack tests re-pinned to camelCase. Verified: cdk synth nag-clean, jest 638/638, typecheck + eslint clean; synthesized templates carry zero hyphenated role names. Local only — nothing deployed; the reference-data deploy (task 8.1) is gated on this commit deploying. Review-request m-2470 posted.
- Artifacts: infra/lib/product-catalog-stack.ts,infra/lib/service-catalog-stack.ts,infra/lib/inventory-sync-stack.ts,infra/lib/billing-bridge-stack.ts
- Issues: none
- Decision: Hygiene pass done — the reference-data deploy prerequisite is cleared. Devops slot held for the catalog deploy (next in the chain), which waits on the installed-base smoke (10.2) to verify before the next deploy. RC-PD-1 SSM fix + pm-assignment group 11 queued behind it.
