# Security review — add-catalog-effective-dates-and-promotion

- **Stage:** review-security (security-reviewer)
- **Date:** 2026-12-20
- **Mode:** code review (security half of the review gate; code-reviewer runs the code half in parallel)
- **Inputs:** `factory/threat-model.md` (TM-01..TM-04, TM-E1/E2, TM-S2, TM-05/m-1802),
  `design.md` › Security and IAM, `services/product-catalog/src`, `services/service-catalog/src`,
  `infra/lib/product-catalog-stack.ts`, `infra/lib/service-catalog-stack.ts`,
  `packages/py-common/src/galaxy_common/policy.py`, the m-2423 env-context fix (8c49ca53).
- **Board:** `threads --open --to security-reviewer` — no thread addressed to me for this
  change (m-2414 → code-reviewer, m-2427 → factory). Nothing to ack.

## Verdict

**PASS** — every threat-model mitigation in the exit criteria is delivered in code. No
blocker or major findings. Two accepted residuals (TM-05, TM-06) and one out-of-scope
observation are recorded below.

## Threat-model mitigations verified

### TM-01 — dev-only forbid is the `has`-guarded fail-closed form (not the plain `when`)

- **Policy text, both components:** `infra/lib/product-catalog-stack.ts:207-209` and
  `infra/lib/service-catalog-stack.ts:174` both carry
  `forbid(principal, action == GalaxyIdentity::Action::"manageProductSpecification"|"manageServiceCatalog", resource) unless { context has environment && context.environment == "dev" };`
  — the `has`-guarded form, **not** the fail-open plain `when` form. A missing
  `context.environment` key makes the `unless` condition false (no evaluation error),
  the forbid matches, the request **denies**. Stack comments explicitly warn against
  "simplifying" to the plain form. Jest pins: `infra/test/product-catalog-stack.test.ts:192`,
  `infra/test/service-catalog-stack.test.ts:409`.
- **Wrapper defense-in-depth:** `galaxy_common.policy.authorize`
  (`packages/py-common/src/galaxy_common/policy.py:316-327`) raises 503
  `PolicyServiceUnavailable` **before** the VP call when `require_environment=True` and
  the key is absent — a future call-site omission fails loudly, never silently allows.

### Environment context attached on EVERY authoring path (the m-2423 fix, 8c49ca53 — complete)

| Path | Component | Call site | Context |
|---|---|---|---|
| spec create | product-catalog | `specifications.py:475` `_authorize(environment=body.environment)` | payload env, `require_environment=True` |
| spec patch / serviceLink / delete | product-catalog | `specifications.py:568, 747, 807` via `_preread_environment` (367-377) | stored version's env; unknown id → `"dev"` (authorize passes, load 404s) |
| promotion create / cancel | product-catalog | `promotions.py:489-494` `_authorize_authoring` | pinned `"dev"` constant + `require_environment=True` |
| spec create | service-catalog | `spec_handlers.py:112-117` | payload env (default `dev`) |
| spec patch / delete / fulfillmentPatternRef link | service-catalog | `spec_handlers.py:135, 145, 172` via `_preread_environment` (84-95) → `repository.load_spec_environment` (588-597, parameterized) | stored version's env; unknown id → `"dev"` |
| rule create | service-catalog | `rule_handlers.py:89-94` | payload env (default `dev`) |
| rule patch / delete | service-catalog | `rule_handlers.py:118, 134` via `_preread_environment` → `repository.load_rule_environment` (1064-1074, parameterized) | stored rule's env; unknown id → `"dev"` |
| fulfillmentPattern create / update / delete / dryRun | service-catalog | `pattern_handlers.py:86, 102, 115, 135` | `"dev"` constant (m-2433 decision option (c) — patterns are not environment-scoped) |
| promotion create / cancel | service-catalog | `promotions.py:520-530` | pinned `"dev"` constant + `require_environment=True` |

- The m-2423 gap (SC patch/delete/link + pattern mutations called `authorize_manage()`
  without the key) is **closed**: every authoring evaluation now carries the key, and
  `web.authorize_manage` (`web.py:126-153`) sets `require_environment` whenever the key is
  given, so a future omission is a loud 503, and the policy itself denies regardless.
- `reference_data` mutations use the separate `manageReferenceData` action
  (`reference_data.py:87` pc / `:490` sc), which the dev-only forbid does not target —
  correctly no environment context there.
- approve/reject/rollback evaluations carry **no** environment context by design (the
  forbid targets authoring actions only; `promotions.py:500-521` pc, `:536-551` sc).

### Promotion approval separation (TM-E1)

- **No `approveCatalogPromotion` permit policy exists** — deliberately, in both stacks
  (`product-catalog-stack.ts:230-239`, `service-catalog-stack.ts:195-203`, with comments
  forbidding a future "fix"). Admin rides the delivered `adminFullAccess` blanket; every
  other role implicit-denies → 403. Jest pins the absence:
  `infra/test/product-catalog-stack.test.ts:209-211`, `infra/test/service-catalog-stack.test.ts:426-428`.
- **Self-approval/rejection:** application check 409 `SelfApprovalDisallowed`, sub
  comparison from the verified token — approve (`promotions.py:937-942` pc, `:1118` sc)
  and reject (`promotions.py:1159-1164` pc, `:1344` sc).
- **Rollback permit:** `catalogManager` only (`product-catalog-stack.ts:220-228`,
  `service-catalog-stack.ts:186`); admin rides the blanket.
- **Cancel:** requester-only application check (403 `Forbidden`, `promotions.py:789-794` pc).

### TM-02 / TM-04 / TM-03 — promotion integrity guards in code

- **Creation requires source `active`** (409 `StateConflict`): `promotions.py:693-698` pc,
  `:787-790` sc — the creation→approval TOCTOU and the dev-quality-path bypass are closed.
- **Approval re-checks source still `active`**: `promotions.py:969-974` pc, `:1149-1152` sc.
- **`SourceExpired` at approval** (TM-04): `promotions.py:976-984` pc, `:1157-1161` sc
  (spec sources; rule sources carry no effective dates).
- **`NotYetEffective` gate** at approval: `promotions.py:959-967` pc, `:1143` sc.
- **TM-03 0-rows pins:** rollback's applied-version `active → retired` 0 rows → 409
  `StateConflict`, nothing changed (`promotions.py:1295-1302` pc); apply's predecessor
  retirement 0 rows → 409 (`promotions.py:1012-1014` pc).

### TM-T1 — auditRecord collection is read-only (405 on writes)

- Both routers refuse POST/PUT/PATCH/DELETE on `auditRecord` (collection and item) with a
  TMF-shaped 405 that runs no handler, no auth, writes nothing
  (`product_catalog/router.py:146-164, 198-219`; `service_catalog/router.py:112-132, 207-228`).
- No DML path exists for the audit tables; records are written only inside committing
  transactions (`audit.py` — redact → `assert_no_secrets` → parameterized INSERT).

### TM-05 / m-1802 — sweep role's DSQL grant never exercised beyond › Workflows A

- **IAM (synth-verified):** both sweep execution roles carry exactly
  `dsql:DbConnect` + `dsql:DbConnectAdmin` on the cluster ARN and
  `secretsmanager:GetSecretValue` confined to the component's M2M secret path
  (`galaxy/dev/<component>/m2m-client-secret*`). **No** `verifiedpermissions:IsAuthorized`,
  no Cognito/JWKS, no DynamoDB, no SQS/S3 grants; no auth/idempotency/VP env vars
  (`product-catalog-stack.ts:509-542`, `service-catalog-stack.ts:440-473`; confirmed in
  `infra/cdk.out` templates).
- **Code path:** `product_catalog/sweep.py` and `service_catalog/sweep.py` perform only
  the › Workflows A statements — keyset-paginated expired query, conditional
  `active → retired` UPDATE (0 rows → skip; exactly one retirement, one event), audit row
  (`actor_type='system'`), outbox row, post-commit publish. SC adds the reference-guard
  skip. No child-row writes, no other table touched. The broad `DbConnectAdmin` grant is
  never exercised beyond these statements.

### TM-S2 — sweep invocation is IAM-only

- The Scheduler execution role grants `lambda:InvokeFunction` on the sweep function ARN
  only (synth-verified: `ProductCatalogExpirySweepFunctionE98CA3C4` /
  `ServiceCatalogExpirySweepFunctionA9020F0E` + the `:*` version suffix); the sweep
  Lambdas have no HTTP surface and no JWT path. IAM5 wildcard acknowledged with a written
  reason (`product-catalog-stack.ts:556-568`).

### Other checks

- **TM-T3 mass assignment:** closed Pydantic payloads `extra="forbid"`
  (`PromotionRequestCreate`/`PromotionRejection`/`PromotionRollbackRequest`,
  `promotions.py:403-436` pc); `environment` in `IMMUTABLE_AFTER_CREATION`
  (`domain.py:498-500` — patch naming it is 400); `requesterId` recorded from the caller's
  token (`promotions.py:676`); `state` server-owned.
- **TM-T4 SQLi:** parameterized SQL only — f-strings interpolate module-level column-list
  constants, never user input; path ids via `uuid_or_404`; `reason` capped 1000
  (`Field(max_length=1000)`). No `eval`/`exec`/`subprocess`/unsafe deserialization in the
  changed packages (grep clean).
- **TM-I2 secrets:** `assert_no_secrets` + redaction before every audit/outbox row;
  targeted secret grep over the changed packages clean (only test fixtures and variable
  names); no new secrets; M2M secret only in Secrets Manager.
- **TM-D2 VP fail-closed:** `authorize()` returns only on explicit ALLOW; deny → 403, VP
  error → 503 (`policy.py:229-235`).
- **Idempotency:** promotion create `IdempotencySpec(required=True)` (both components);
  approve/reject/cancel/rollback optional but state-guarded — replays hit a clean 409
  (matches the threat model's replay-safety posture).
- **Dependency audits:** `npm audit --omit=dev` → 0 vulnerabilities; `uvx pip-audit` → no
  known vulnerabilities.
- **cdk-nag:** `cdk synth` clean with `AwsSolutionsChecks` registered as a policy-validation
  plugin (`infra/bin/galaxy.ts:59`) plus the RegionConfinement/RequiredTags aspects —
  synth succeeded, so the pack is clean for both catalog stacks.
- **Frontend/agents:** N/A for this change (no UI, no agents/MCP tools — threat model §2).

## Findings

None (no blocker, major or minor security findings on the changed code).

## Notes (non-blocking)

1. **TM-05 (accepted residual, unchanged):** `dsql:DbConnectAdmin` is cluster-wide (DSQL
   offers no finer grant) — the delivered ICA-12 pattern. The code-path verification above
   confirms the grant is never exercised beyond › Workflows A statements.
2. **TM-06 (accepted residual, unchanged):** `GET /promotionRequest` and `GET /auditRecord`
   are auth-only reads — consistent with the delivered catalog read model.
3. **Out-of-scope observation:** `npm run infra:check` fails at the lint step on
   `services/identity-access` (pre-existing ruff I001 + format debt, unrelated to this
   change; `cdk synth` itself is clean). Noted for the factory; no action from this review.

```handoff
status: PASS
change: add-catalog-effective-dates-and-promotion
stage: review-security
agent: security-reviewer
summary: Security review PASS. Every threat-model mitigation is delivered in code: the dev-only Cedar forbid is the has-guarded fail-closed form in both stacks (not the plain when form) with the require_environment 503 wrapper; the environment context is attached on EVERY authoring path (create + patch/delete/link + the four fulfillmentPattern mutations — the m-2423 fix 8c49ca53 is complete); approval separation holds (no approveCatalogPromotion permit — admin rides the adminFullAccess blanket, pinned absent by jest; self-approval/rejection 409); the sweep role's DSQL grant is never exercised beyond Workflows A statements and its IAM is least-privilege (synth-verified); auditRecord writes are structurally refused with 405; TM-02/TM-03/TM-04 guards are all in code. Dependency audits clean, cdk-nag clean. No findings.
artifacts:
  - openspec/changes/add-catalog-effective-dates-and-promotion/factory/review-security.md
issues: []
next: factory
```