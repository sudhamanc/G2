# Code review — add-catalog-effective-dates-and-promotion (group-9 infra)

- **Change:** add-catalog-effective-dates-and-promotion
- **Stage:** review-code
- **Reviewer:** code-reviewer
- **Board:** m-2299 (devops-engineer review-request, group 9.1/9.2 + m-2279 bundle sync)
- **Commits reviewed:** `0ff4699d` (migration-lambda bundle sync), `d966ffb2` (9.1 Cedar policies + 9.2 expiry-sweep Lambdas/Scheduler)
- **Scope note:** the task-5.1 reference-data policies (`28f87ccb`) live in the same files but were already reviewed via m-2280; this review covers the group-9 commits on top.

## Verdict

**PASS** — no blockers, no majors. Two follow-ups (one minor design-doc defect, one nit) are listed below; neither blocks the change (the shipped code is correct in both cases).

## Summary

The group-9 infra work is strictly additive on top of the delivered catalog stacks and matches the design on every point the devops engineer flagged as risky. The two dev-only authoring forbids are the `has`-guarded fail-closed Cedar form (not the fail-open plain `when`), the rollback permits are role-correct, `approveCatalogPromotion` has no permit and the absence is pinned in stack comments, the sweep roles are least-privilege (DSQL cluster + the component M2M secret path only — no VP/Cognito/DynamoDB/SQS/S3), the scheduler role holds `lambda:InvokeFunction` on the sweep function only, and the sweep env carries no inbound-token/idempotency/VP config. The migration bundles are byte-identical mirrors of the service sources (both catalogs) and the lambda test counts were updated correctly. All five exit criteria from the handoff are met. I re-ran the verification myself: `npx jest` on both stack suites (61/61 green) and both migration-lambda pytest suites (12/12 each).

## Exit-criteria verification

1. **TM-05/m-1802 — sweep code path stays within › Workflows A.** ✅ The sweep (`services/{product,service}-catalog/src/*/sweep.py`) executes only the Workflows A statements, via the delivered repository/audit/outbox primitives:
   - `query_expired_batch` → `_SELECT_EXPIRED_BATCH` (Workflows A step 1: `lifecycle_status='active' AND valid_to IS NOT NULL AND valid_to <= now() AND id > cursor ORDER BY id LIMIT 500`, keyset-paginated);
   - `is_spec_guarded_by_active_rule` (service-catalog only) → `_SELECT_ACTIVE_RULE_GUARD` (step 2, exact match to the design SQL);
   - `retire_version` / `retire_spec_version` → `_RETIRE_CONDITIONAL` / `_RETIRE_SPEC_CONDITIONAL` (step 3, conditional `active → retired` UPDATE);
   - `audit.write` → the delivered parameterized audit `INSERT` (py-common `audit.py:390`) and `events.write_*_state_change_event` → the delivered `OutboxWriter` INSERT (step 3, same transaction);
   - `publish_state_change` / `publish_outbox_row` → hub publish (step 4, HTTP, post-commit; failures absorbed).
   No other statement is reachable from the sweep handler, so the cluster-wide `dsql:DbConnectAdmin` grant (ICA-12 accepted residual) is never exercised beyond the expired-retirement writes. **One design-doc defect surfaced during this check — see RC-9-1 (minor).**

2. **Cedar texts match the design exactly (has-guarded fail-closed forbid form).** ✅ Both forbids are `forbid(principal, action == GalaxyIdentity::Action::"<manageProductSpecification|manageServiceCatalog>", resource) unless { context has environment && context.environment == "dev" };` — verbatim to design › Security and IAM policy 1. Both rollback permits are `permit(... "rollbackCatalogPromotion" ...) when { principal is User && principal.roles.contains("<catalogManager|serviceDesigner>") };` — verbatim to policy 2. The jest suites additionally pin the negative form (`not.toContain('when { context.environment != ')`), so a future "simplification" to the fail-open `when` form fails the test.

3. **Deliberate absence of an `approveCatalogPromotion` permit is documented.** ✅ Both stacks carry a comment block ("NO permit policy is added — deliberately … A future edit MUST NOT 'fix' the absence", TM-E1). `grep` confirms the only occurrences of `approveCatalogPromotion` in `infra/lib/` are comments; the jest suites assert no policy statement contains it.

4. **Migration bundles byte-identical with the service source (both catalogs).** ✅ `diff -r services/<catalog>/migrations` against the lambda bundle `sql/` dirs reports no differing or service-only files; the bundles carry exactly the service set plus the two pre-existing outbox files per catalog (the delivered 6.1 pattern, `e70859fd`/`4adda49c`). Every copied file is a single DDL statement (DSQL rule 9) with text+CHECK enums. The lambda test counts were updated correctly (product-catalog 12→31 files / 22 CREATEs / 13 async-index waits; service-catalog 26→56 files / 39 CREATEs) and both pytest suites pass 12/12.

5. **"Zero new acknowledgments" reading holds (acks reuse delivered reasons only).** ✅ The `l1Reason`/`iam4Reason`/`iam5Reason` variables are unchanged in the diff (the loops merely gain `sweepFunction`), so the L1/IAM4/IAM5 acks reuse the delivered reasons. The `SchedulerRoleForTarget` IAM5 ack reuses the delivered event-hub precedent's rule/pattern/justification. The dev's reading — "no new suppression reasons" — is the only coherent one: a literal zero-ack outcome is impossible because adding the sweep Lambda necessarily triggers the L1/IAM4 rules and the Scheduler target role triggers IAM5. **One accuracy nit — see RC-9-2.**

## Findings

### RC-9-1 — minor — design › Workflows A retire-one SQL references a column that does not exist on `product_specification`

- **File:** `openspec/changes/add-catalog-effective-dates-and-promotion/design.md:1024-1027`
- **Problem:** the Workflows A `retire-one` SQL is written as `UPDATE product_specification SET lifecycle_status = 'retired', updated_at = now(), row_version = row_version + 1 WHERE …`, but `product_specification` has **no** `row_version` column (delivered `0001_product_specification.sql`; this change's `0011-0029` set adds `environment`/`valid_from`/`valid_to`/checks but never `row_version`). The column exists only on `service_catalog_spec`, `product_promotion_request`, `product_promotion_family_guard` and `service_catalog_rule_head_v2`.
- **Why it matters:** the **shipped code is correct** — `product_catalog` `_RETIRE_CONDITIONAL` omits `row_version` (repository.py:181-184) and `service_catalog` `_RETIRE_SPEC_CONDITIONAL` includes it (repository.py:1369-1373), which is right for each schema. But the design doc is internally inconsistent (the `row_version` bump was copy-carried from the service-catalog pattern onto the product-catalog statement). A future implementer following the design literally would produce SQL that fails at runtime (unknown column), and the doc misstates the product-catalog OCC story.
- **Suggested fix:** drop `row_version = row_version + 1` from the design's Workflows A `retire-one` statement for `product_specification` (or add a note that `product_specification` carries no `row_version` and the conditional `lifecycle_status='active'` guard is the concurrency control). No code change required.
- **Owner:** technical-designer (design.md is the LLD artifact).

### RC-9-2 — nit — m-2299 says the scheduler-role IAM5 ack "reuses the event-hub precedent verbatim"; it is adapted, not verbatim

- **File:** `infra/lib/product-catalog-stack.ts` / `infra/lib/service-catalog-stack.ts` (SchedulerRoleForTarget ack) vs `infra/lib/event-hub-stack.ts:603-613`
- **Problem:** the new ack reason reads "EventBridge Scheduler invokes **the expiry sweep** via lambda:InvokeFunction…", whereas the event-hub precedent reads "…invokes **the sweeper**…". Same rule id, same pattern, same justification — but the string is adapted (one phrase), not byte-identical.
- **Why it matters:** accuracy of the review-request's claim only. The substance — "no new suppression reasons" — holds: this is the delivered event-hub IAM5 reason applied to the new function, not an invented reason papering over a new problem.
- **Suggested fix:** none required; noted so the board record is precise.
- **Owner:** devops-engineer (informational).

## What was done well

- **Fail-closed Cedar done right, and pinned.** The `has`-guarded forbid is the correct TM-01/TM-E2 form, and the jest suites assert the *absence* of the fail-open `when` form — the invariant is test-enforced, not just commented.
- **The TM-E1 absence is defended three ways:** a stack comment, a grep-clean `infra/lib`, and a test that fails if any policy mentions `approveCatalogPromotion`.
- **Least-privilege sweep role is genuinely least-privilege** and the tests assert the negatives (no VP, no DynamoDB, no SQS/S3, no inbound-token env), not just the positives.
- **Bundle parity is proven, not asserted:** `diff -r` clean + both lambda pytest suites green + corrected hardcoded counts.
- **Layered retry ownership respected:** publish failures are absorbed and left to the hub outbox sweeper; the sweep's correctness rests on the conditional UPDATE, not schedule timing.
- **Verification is reproducible:** I independently re-ran the jest stack suites (61/61) and both lambda pytest suites (12/12 each) — the dev's claims hold.

---

```handoff
status: PASS
change: add-catalog-effective-dates-and-promotion
stage: review-code
agent: code-reviewer
summary: Group-9 infra (0ff4699d bundle sync + d966ffb2 Cedar/sweep) meets all five exit criteria: the sweep code path stays within design › Workflows A, the dev-only forbids are the has-guarded fail-closed form matching the design verbatim, the approveCatalogPromotion permit absence is pinned, the migration bundles are byte-identical mirrors, and the acks reuse delivered reasons only. I re-ran the jest stack suites (61/61) and both lambda pytest suites (12/12 each). Two non-blocking follow-ups: a minor design-doc defect (Workflows A retire-one SQL references a non-existent row_version column on product_specification; the shipped code is correct) and a nit (the scheduler-role IAM5 ack reason is adapted from, not verbatim to, the event-hub precedent). m-2299 answered in-thread (m-2305). NOTE: board m-2185 (task-1.1 api-clients regeneration) is also open and addressed to code-reviewer but is a separate frontend scope outside this group-9 infra handoff — I replied in-thread (m-2306) deferring it; please dispatch it as its own review pass so it does not linger.
artifacts:
  - openspec/changes/add-catalog-effective-dates-and-promotion/factory/review-code.md
issues:
  - id: review-code-1
    severity: minor
    owner: technical-designer
    detail: design.md:1024-1027 (Workflows A retire-one) includes `row_version = row_version + 1` on product_specification, but that table has no row_version column (0001 migration; not added by 0011-0029). The shipped code is correct (product-catalog _RETIRE_CONDITIONAL omits it; service-catalog includes it where the column exists). Fix the design doc; no code change.
  - id: review-code-2
    severity: minor
    owner: devops-engineer
    detail: nit — m-2299 claims the SchedulerRoleForTarget IAM5 ack "reuses the event-hub precedent verbatim"; the reason string is adapted ("the sweeper" → "the expiry sweep"), same rule/pattern/justification. Substance ("no new suppression reasons") holds; informational only.
questions: []
next: factory
```
---

## Re-review: task 1.1 api-clients regeneration (board m-2185, commit cf7ffa55)

**Verdict: PASS** (no blockers, no majors; one minor follow-up outside this change's scope)

### Summary

Dedicated review pass for the task-1.1 regeneration of `packages/api-clients`
(commit cf7ffa55), dispatched after my earlier deferral (m-2306). All four
exit criteria verified; gates re-run green (tsc --noEmit clean, node --test
3/3).

### 1. Generated surfaces match design › Contracts — VERIFIED

- **8 unique paths per catalog** (9 operations): `/promotionRequest`
  (GET list + POST create), `/promotionRequest/{id}` (GET), the four command
  sub-resources `approve`/`reject`/`cancel`/`rollback`, plus `/auditRecord`
  and `/auditRecord/{id}` — present in both
  `src/generated/product-catalog.ts` (paths block lines 163–345) and
  `src/generated/service-catalog.ts` (lines 309–485), matching the contract
  yaml path lists exactly.
- **Closed create payloads:** `PromotionRequestCreate` is
  `additionalProperties: false` in both catalogs (product-catalog.ts:686,
  service-catalog.ts:1092); product-catalog keys `{sourceVersionId,
  targetEnvironment, reason}`, service-catalog adds `sourceType`.
- **`sourceType` only on service-catalog:** zero occurrences in
  product-catalog.ts; `sourceType: "specification" | "decompositionRule"` on
  both `PromotionRequest` and `PromotionRequestCreate` in
  service-catalog.ts (lines 1042, 1098), plus the
  `PromotionSourceTypeFilter` list filter (line 2245).
- **auditRecord read-only:** both auditRecord paths expose `get` only with
  `put/post/delete/options/head/patch/trace?: never` in the generated types;
  the 405 refusal is documented in the GET descriptions, no write operations
  exist in the generated `operations` surface (only `listAuditRecord`,
  `getAuditRecord`).
- **Command shapes:** `createPromotionRequest` requires the `Idempotency-Key`
  header (non-optional in the generated type, product-catalog.ts:1411-1413;
  contract `IdempotencyKey` parameter `required: true`), returns 201 +
  `Location`; `reject`/`rollback` take required `{reason}` bodies
  (`PromotionRejection`/`PromotionRollbackRequest`) and return 200 with the
  updated `PromotionRequest` — matching the design's sub-resource precedent.
- **Effective dates:** `validFrom`/`validTo`/`environment` on
  `ProductSpecification`/`ServiceSpecification` (+Create, +Update for the
  dates only); `environment` absent from `ProductSpecificationUpdate`
  (immutable); `DecompositionRule`/`DecompositionRuleCreate` carry
  `environment` only (no dates); `DecompositionRuleUpdate` unchanged
  (service-catalog.ts:649-676) — exactly per design › Contracts.
- **Audit entity types:** product-catalog
  `AuditEntityTypeFilter: "productSpecification" | "promotionRequest"`;
  service-catalog `"serviceSpecification" | "decompositionRule" |
  "promotionRequest"` — per design.
- Contract `info.version` 1.1.0 on both catalogs; asyncapi
  `promotionStateChange` channels present in both.

### 2. Diffs strictly additive — VERIFIED

Structural key-set comparison of `cf7ffa55^` vs `cf7ffa55` for both catalog
generated files (all identifier keys at any nesting + path keys, description
lines excluded): **zero removed keys**, 22 added key groups per catalog
(promotionRequest/auditRecord families + the referenceData family from #22's
committed contract). The -147/-42 line counts are rewritten description text
and reordered response blocks, as the developer stated.

### 3. Side-effect files (identity-access.ts, orchestration.ts, simulator-cpq.ts) — ACCEPT

The three contracts they derive from were committed at 8d667258, which is an
**ancestor** of cf7ffa55, and `git status contracts/` is clean. Decisive
check: re-running `npm run codegen` against the current committed contracts
reproduces all three files **byte-identically** (the only drift produced was
project-management.ts description text, which comes from the later, unrelated
d4d788cf contract bump — see follow-up below). The committed generated files
are therefore faithful to the committed contracts; holding them back would
only leave generated clients stale relative to committed contracts. No
action needed.

### 4. No hand-written API types — VERIFIED

`packages/api-clients/src/` contains only `index.ts` (docs + re-export),
`clients.ts` (codegen-rewritten factory file, 23 clients) and `generated/`.
No `interface`/`type` definitions for promotion/audit/TMF resources exist
anywhere outside `generated/` (grep across `apps/` and `packages/` clean).
AGENTS.md §8.1 satisfied.

### Follow-up (minor, outside this change)

- **review-code-3 (minor, frontend-developer):** the committed
  `src/generated/project-management.ts` lags the committed contract —
  d4d788cf (add-project-documents-and-notes) bumped
  `contracts/openapi/project-management.yaml` (fileName maxLength caps,
  TM-2 control-character descriptions) after cf7ffa55, and codegen has not
  been re-run since. Regenerate + commit at the next api-clients touch (or
  with that change's build). Not a defect of task 1.1; posted as red-flag
  m-2312.

### What was done well

- The developer pre-verified additivity and flagged the side-effect files
  transparently in m-2184/m-2185 instead of hiding them — exactly the right
  behavior for a whole-package codegen run.
- Generated descriptions carry the full contract semantics (closed-payload
  key lists, 409 sub-codes, idempotency rules), so consumers get the error
  model without reading the yaml.
