# Security review: add-product-catalog (implementation)

Mode: `code` (post-test). Inputs: the threat model (`factory/threat-model.md`,
TM-01/02/03 resolved), `design.md` (Security section, §3.5, §4, D8/D9/D10),
`contracts/openapi/product-catalog.yaml`, the changed files
(`services/product-catalog/**`, `infra/lib/product-catalog-stack.ts`,
`infra/lambda/product-catalog-{migrations,seed}/`, `infra/lambda/m2m-provisioner/`
(reused delivered asset), `infra/test/product-catalog-stack.test.ts`),
AGENTS.md §7/§8.6. Board: read all open threads before starting — none
challenges this change's inputs; the m-0015 lesson (real-IAM gaps invisible to
moto) is carried into the pending-items note below. Tests/audits verified at
review time: `services/product-catalog` pytest **189 passed** (96% coverage per
test-report); `infra` jest product-catalog suite **20 passed**;
`npx cdk synth Galaxy-dev-ProductCatalog` exits **0** (cdk-nag clean, no
unacknowledged findings); `npm audit --omit=dev` **0 vulnerabilities**;
`pip-audit` **no known vulnerabilities** (only local workspace packages skipped,
expected).

## Verdict

**PASS (minor-only).** All three threat-model closures (TM-01 merge-patch
allowlist, TM-02 publish-binding token interpolation, TM-03 correlation-id
bound) are implemented in the built code/infra, and every security claim in the
design verifies in code: fail-closed Cedar on every mutation (no mutation path
writes before an ALLOW), `assert_no_secrets` on every outbox row, the M2M secret
never logged/cached/returned, parameterized SQL only, the delete guard
unbypassable, principal-scoped idempotency, and no SSRF surface. Two minor
findings (RS-01 authorize-after-load ordering vs the design's stated order;
RS-02 `fields=` validated after the mutation commits); no blocker or major.
Deploy-gated verifications (TM-02 real-Cedar proof, task 7.2 real-AWS suite)
remain open by design — see Pending items.

## Threat-model closure verification

| TM | Closure | Implemented? | Evidence |
|---|---|---|---|
| TM-01 | Merge-patch mutable-field allowlist; unknown/immutable keys → 400 naming the key in every lifecycle state, checked **before** the state-based 409s; create payload closed; `additionalProperties: false` | **Yes** | `domain.py:394-405` — `MUTABLE_FIELDS = {name, description, characteristics, serviceLinks, lifecycleStatus}`, `CONTENT_FIELDS`, `IMMUTABLE_AFTER_CREATION = {familyName, version, id, href, createdAt, updatedAt}` as the single source of truth. `specifications.py:258-274` — `ProductSpecificationUpdate` / `ProductSpecificationCreate` with `extra="forbid"` against exactly those sets; `_validation_error` (`specifications.py:277-297`) maps `extra_forbidden` to a 400 `InvalidInput` **naming the key**. Validation order in `update_specification` (`specifications.py:446-495`): load (404) → Pydantic unknown-key (400) → null check (400) → transition validity (409) → content-edit permission (409) → content validation (400) → apply — the unknown-key check runs before the state-based 409s, so `{familyName: x}` on an active version is a 400, never applied. Create: `lifecycleStatus` is outside the create allowlist → 400. Contract: `additionalProperties: false` on both schemas (`product-catalog.yaml:976,1025`). Tests: `test_patch_unknown_key_is_400_on_draft_and_active_never_409`, `test_create_rejects_unknown_key_naming_it`, `test_patch_null_value_is_400`, `test_domain.py::test_mutable_fields_allowlist`; contract `test_product_catalog__merge_patch_allowlist__unknown_key_400_draft_and_active` (test-report §2). |
| TM-02 | Publish-binding `CfnPolicy` interpolates the provisioner's `ClientId` output token; fail-closed | **Yes** (template-level; real-Cedar proof deploy-gated) | `product-catalog-stack.ts:142-156` — `CfnPolicy ProductCatalogPublishBinding` builds the statement from `m2mClientId = m2mClient.getAttString('ClientId')` (the `Custom::GalaxyProductCatalogM2MClient` output token, `product-catalog-stack.ts:122`), the delivered `DemoPublishBinding` precedent. **Synth-verified:** the synthesized template carries `Fn::Join` with `Fn::GetAtt: [M2MClient, ClientId]` inside the policy statement — the client id is resolved by CloudFormation at deploy, never hard-coded. The policy permits only `context.sourceComponent == "product-catalog"`; the hub boundary validates the binding (delivered D10/TM-01: unbound source → 403 fail closed), and the API function has **no** `events:PutEvents` grant (synth-verified) — the hub boundary is the only write path to the bus. Jest: `infra/test/product-catalog-stack.test.ts:143-151` asserts the policy text contains the `ClientId` token; `:269,273` assert the audience and `GALAXY_M2M_CLIENT_ID` carry the token. **Pending (deploy stage, task 9.2):** the real-Cedar proof (publish as `urn:galaxy:product-catalog` accepted; any other source → 403) — moto cannot prove this (m-0015 lesson); recorded in test-report §2/§8. |
| TM-03 | `X-Correlation-Id` bounded at 128 at the request boundary | **Yes** | `router.py:50-51,133-143` — the bound is enforced **before dispatch**: a value longer than 128 chars is rejected with a TMF 400 `InvalidInput` and a freshly issued correlation id (the oversized value is never echoed into the response header or logged). Contract: `CorrelationId` parameter carries `maxLength: 128` (`product-catalog.yaml:568`). Tests: `test_router.py::test_correlation_id_longer_than_128_returns_400`, `::test_correlation_id_at_the_bound_is_accepted`; contract `test_product_catalog__correlation_id__longer_than_128_400` (test-report §2). The D-1 contract gap (400 undocumented on the two item operations) was fixed in `db29ded` and verified on re-test. |

## AGENTS.md §8.6 checks

- **Authentication on every route:** all four per-route `tmf_handler`s carry
  `auth=auth_config()` (`specifications.py:620-645`); `tmf_handler` is
  required-by-default (construction fails without an explicit auth decision —
  `handler.py:188-196`). The router answers a route that matches nothing with a
  TMF-shaped 404 (addresses no protected data). The three custom-resource
  Lambdas (migrations, seed, M2M provisioner) have **no** HTTP surface — CFN-
  invoked only. ✅
- **Authorization fail-closed on every mutation:** `create` authorizes first
  (`specifications.py:394`); `update`/`delete`/`serviceLink` authorize before
  any write (see RS-01 for the load-ordering nuance). `policy.authorize`
  returns only on an explicit ALLOW (`policy.py:208-345`): deny → 403 +
  `denied` audit; VP timeout/error → 503 `PolicyServiceUnavailable` + `failed`
  audit, no retry; an audit-write failure propagates as a contained 500 and the
  request stays denied. `GALAXY_POLICY_FORCE_FAIL` is never set by the stack
  (`product-catalog-stack.ts:289` comment; synth-verified absent). The Cedar
  policy requires `principal is User && roles.contains("catalogManager")`
  (synth-verified text), so an M2M `Client` token on a mutation route is
  default-denied (T-2); the delivered `adminFullAccess` blanket permit also
  requires `principal is User`. Reads are auth-only by design (D8, recorded
  T-16). ✅
- **Injection:** every SQL statement in `repository.py` is a fixed literal with
  `%s` placeholders; the two f-strings (`repository.py:55,121`) interpolate only
  the module-level `_SPEC_COLUMNS` constant, never caller input. Collection
  filters use fixed condition literals joined in a fixed order
  (`repository.py:122-128`); `fields=` is a **post-query projection** allow-list
  (`specifications.py:160-193`) that never reaches SQL text; `family_key` is a
  server-derived slug (`domain.py:108-127`); `{id}` is a UUID path param
  (`uuid_or_404`). The seed CR's SQL is parameterized with `ON CONFLICT DO
  NOTHING`. No `eval`/`exec`/`pickle`/`yaml.load` anywhere in the change
  (repo scan clean). ✅
- **SSRF:** N/A and pass — no outbound call to caller-supplied input. The only
  outbound HTTP is the fixed hub publish URL (`GALAXY_HUB_PUBLISH_URL`, stack
  config) and the Cognito token endpoint (`GALAXY_AUTH_TOKEN_ENDPOINT`, stack
  config); service-link `href` is stored inert and never fetched
  (`repository._link_to_params` stores the string; no dereference path exists).
  JWKS/VP/Secrets endpoints are fixed config. ✅
- **Secrets:** the M2M client secret lives only in Secrets Manager
  (`galaxy/dev/product-catalog/m2m-client-secret`), written by the provisioner
  custom resource (delivered asset: `provision.py` returns only the client id,
  `assert_no_secrets` on the CFN response path, `RedactionFilter` on the log
  path); `m2m.py` reads it at run time, caches **only the access token**
  (`m2m.py:39-40,95`), and the token-exchange error path never echoes the
  request (`m2m.py:89-91`). Stack outputs are `ApiEndpoint` + `M2MClientId`
  only (synth-verified); the client id is not a secret. `assert_no_secrets`
  runs on the **full envelope** before every outbox row is written
  (`events.py:291-296` via `OutboxWriter.write`), and is re-run at the hub
  boundary (delivered rule 6). `publish_state_change` logs only the event id,
  HTTP status and exception **type** — never a payload or secret
  (`events.py:132-157`). Repo scan (`git grep -nE "(api[_-]?key|secret|password|
  token)\s*[:=]"`) clean — only secret *names/paths* and variable references,
  no values. No durable executions in this change, so "secrets in step results"
  is N/A. ✅
- **Least-privilege IAM (synth-verified):** API function — DSQL
  `DbConnect`/`DbConnectAdmin` on the cluster ARN, `verifiedpermissions:IsAuthorized`
  on the policy store's **actual ARN** (passed from Identity, not hand-built),
  **all five idempotency verbs** on the idempotency table (the m-0015 lesson —
  `product-catalog-stack.ts:310-321`), `secretsmanager:GetSecretValue` confined
  to the product-catalog secret path; **no** `events:PutEvents`. M2M
  provisioner — Cognito client-management on the pool ARN +
  `CreateSecret`/`PutSecretValue`/`DescribeSecret` on the secret path.
  Migrations/seed — DSQL connect only. No wildcard IAM *actions* anywhere (the
  only wildcards are the acknowledged Secrets Manager ARN suffixes, IAM5 with
  written reasons). `cdk-nag`: synth exits 0; every suppression is an explicit
  `Validations.acknowledge` with a written reason (`product-catalog-stack.ts:356-424`). ✅
- **Idempotency / DLQ replay safety:** effective key `{handler}#{principal}#{hash(resolved_key)}`
  with the principal from **verified** claims (`idempotency.py:133-143,277-279`)
  — no cross-tenant replay; failed commands do not consume their key.
  Publication is at-least-once; the conditional `UPDATE … WHERE published_at IS
  NULL` (`repository.py:130-133,471-475`) makes publisher/sweeper races
  effect-free; consumers dedupe on `eventId` (== envelope `id` == row id).
  `product_catalog_outbox` is in the sweeper's `GALAXY_OUTBOX_TABLES` registry
  (`event-hub-stack.ts:441`, additive, regex-validated). ✅
- **Delete guard:** both guards (non-active + unreferenced) run in the **same
  transaction** as the delete (`repository.py:431-463`); child rows are removed
  explicitly (no FK-cascade reliance); `product_spec_usage` FK is the DB-level
  backstop whose worst race outcome is a contained 500, never a deletion (T-12
  race direction recorded). PATCH cannot delete (content replacement is
  state-gated; nulls → 400). ✅
- **Frontend:** N/A — no UI in this change.
- **Dependencies:** `npm audit --omit=dev` 0 vulnerabilities; `pip-audit` no
  known vulnerabilities (local workspace packages skipped, expected). The
  pre-existing dev-tooling findings (openspec pin, jest chain, aws-cdk-lib) are
  recorded in test-report §6 with the identity-access precedent — not
  introduced by this change. ✅

## Findings

| Id | Severity | Owner | file:line | Finding |
|---|---|---|---|---|
| RS-01 | minor | backend-developer | `services/product-catalog/src/product_catalog/specifications.py:454-455,553-554,586-587` | **`authorize()` runs after the DB load on the item/serviceLink mutation paths, deviating from design.md §4's stated order ("calls the delivered `authorize()` before any work").** `update_specification`, `delete_specification` and `add_service_link` call `_load_spec(request)` (a DSQL read) before `_authorize(...)`. **No exploitable impact today:** reads are auth-only open (D8), so any authenticated caller can already `GET` any spec — the 404-vs-403 ordering reveals nothing a `GET` does not, and no mutation path writes before an ALLOW. But (a) it contradicts the design's explicit ordering, and (b) if a read scoping dimension is ever added (the T-16 revisit path), the load-before-authorize ordering becomes an existence-enumeration oracle for unscoped callers. Fix: call `_authorize(resource_id=path_id(request, "productSpecification"))` **before** `_load_spec` — the path id is available without a DB read, so authorized callers still get the 404 for unknown ids and unauthorized callers get a uniform 403 (no oracle); or correct the design wording if the current order is the decided one. |
| RS-02 | minor | backend-developer | `services/product-catalog/src/product_catalog/specifications.py:542,607` | **`fields=` is parsed/validated after the write transaction commits.** In `update_specification` and `add_service_link`, `parse_fields(request)` runs after `db.transaction(...)` — a caller sending an invalid `fields=` value with an otherwise-valid mutation gets a 400 **after** the mutation was applied. Not a security defect (no privilege impact; content replacement is idempotent and the 400 leaks nothing), but a contract/behavior quirk: the client is told the request failed when it succeeded, and a retry loop is possible. Fix: validate `fields=` at the top of both handlers (before any transaction), keeping the projection post-query as it is. |

## Pending items (deploy-gated, not defects of this review)

1. **TM-02 real-Cedar proof** (task 9.2): publish as `urn:galaxy:product-catalog`
   accepted; the same client claiming any other source → 403. The template-level
   interpolation is verified; the runtime proof needs the deployed stack (the
   m-0015 lesson — moto cannot prove Cedar).
2. **Task 7.2 real-AWS integration suite**: full lifecycle with real Cognito
   tokens, deployed idempotency, usage-seeded 409, the listener event leg
   (additionally gated on the `Galaxy-dev-EventHub` redeploy — m-0044/m-0045/
   m-0046, Migration Plan step 0). The catalog's own legs (outbox row, publish
   attempt, sweeper recovery) are proven by unit/contract tests.

## Threat-model mitigations verified (summary)

- TM-01 merge-patch allowlist: **yes** (code + contract + tests; unknown/
  immutable keys → 400 before the state 409s, in every lifecycle state).
- TM-02 publish-binding token interpolation: **yes** at template level
  (synth-verified `Fn::GetAtt`); real-Cedar proof deploy-gated (task 9.2).
- TM-03 correlation-id bound: **yes** (router boundary, before dispatch;
  contract `maxLength: 128`; tests).
- Fail-closed Cedar on every mutation, `assert_no_secrets` on every outbox row,
  M2M secret hygiene, parameterized SQL, unbypassable delete guard,
  principal-scoped idempotency, no SSRF surface, five-verb idempotency IAM,
  nag-clean synth, secret-free repo scan, correlation propagation: **yes**
  (see §8.6 checks above).

```handoff
status: PASS
change: add-product-catalog
stage: review-security
agent: security-reviewer
summary: Implementation review complete — all three threat-model closures (TM-01 merge-patch allowlist with unknown/immutable keys 400 before the state 409s, TM-02 publish-binding CfnPolicy interpolating the provisioner ClientId token, TM-03 X-Correlation-Id bounded at 128 before dispatch) are verified in the built code/infra, and every design security claim holds in code: fail-closed Cedar on every mutation with no write before an ALLOW, assert_no_secrets on every outbox row, the M2M secret never logged/cached/returned, parameterized SQL only, unbypassable delete guard, principal-scoped idempotency, no SSRF surface, five-verb idempotency IAM, cdk synth nag-clean, npm audit/pip-audit clean (189 pytest + 20 jest passing). Two minor findings — authorize() runs after the DB load on the item/serviceLink mutation paths vs the design's stated order (no exploitable impact today because reads are auth-only open; becomes an enumeration oracle if read scoping is ever added), and fields= is validated after the mutation commits — so PASS with minors listed. TM-02's real-Cedar proof and task 7.2's real-AWS suite remain deploy-gated by design (m-0015 lesson).
artifacts:
  - openspec/changes/add-product-catalog/factory/review-security.md
issues:
  - id: sr-1
    severity: minor
    owner: backend-developer
    detail: specifications.py:454-455,553-554,586-587 — authorize() runs after _load_spec on the update/delete/serviceLink mutation paths, deviating from design.md §4's "authorize before any work"; no exploitable impact today (reads are auth-only open, D8) but it would become an existence-enumeration oracle if read scoping is ever added. Fix: authorize(resource_id=path_id(...)) before the load (the path id needs no DB read), or correct the design wording.
  - id: sr-2
    severity: minor
    owner: backend-developer
    detail: specifications.py:542,607 — fields= is parsed/validated after the write transaction commits, so an invalid fields= returns 400 after the mutation was applied (client told the request failed when it succeeded). Not a security defect; fix by validating fields= at the top of both handlers, keeping the projection post-query.
questions:
next: factory
```