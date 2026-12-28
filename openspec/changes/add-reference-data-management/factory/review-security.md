# Security review: add-reference-data-management

> **Stage:** review-security (security-reviewer, after test PASS). **Baseline:** AGENTS.md §7/§8.6
> and `factory/threat-model.md` (verdict PASS; F-1/F-2/F-3 folded into the build).
> **State reviewed (re-verification):** implementation digest
> `69712fdd4bb28cb9c875f871b8060eac3b9af3beb21890505c1d0fa351905e5a` (git `449e090d` — post-merge:
> `main` `f12b5398` merged into the branch; the reference-data surface is unchanged from the
> previously reviewed state `ca022b82…` at `ba5bc244`); assigned `testRun`
> `19bf2656-6b2b-4b9c-aa43-bbf43ef06d91:1` (`factory/test-report.md` reports the same implementation
> digest and was refreshed at this digest). **Merge-effect check:** `git diff --stat ba5bc244
> 449e090d -- packages/py-common services/product-catalog services/service-catalog contracts
> apps/studio infra tests packages/api-clients` is empty (the two merge commits `08cb13a8` and
> `449e090d` touch only board messages, roadmap docs and factory agent files); `git status --short`
> over the same paths is clean. The merge therefore introduced no change to the reference-data
> security surface; this report re-confirms the same posture with fresh checks at the new digest.
> **Inputs:** `design.md` (HLD › Security + Detailed design), `specs/{product-catalog,service-catalog}/spec.md`,
> `contracts/{openapi,asyncapi}/{product,service}-catalog.yaml` referenceData blocks,
> `factory/threat-model.md`, prior `factory/review-security.md` (earlier state, zero findings),
> `factory/test-report.md`, and the board (no open threads addressed to security-reviewer).
> **Scope:** the whole change — backend reference-data modules, shared py-common validator,
> contracts, tests (contract/integration/e2e), Galaxy Studio frontend chain, additive Cedar
> policies and the platform-hygiene Cedar role rename, and the tasks.md operator gate.

## Verdict

**PASS** — zero blocker, major or minor findings. Every threat-model mitigation that can be
verified in this checkout is verified in the delivered code (table below), including the items
deferred at the previous review: the additive Cedar policies and the role-name rename (V-5 at
synth/stack-test level) and the Studio frontend (V-4). The merge of `main` into the branch changed
no reference-data code, contract, test or infrastructure file (§State reviewed), so the posture
is identical to the prior PASS; all security-relevant checks were re-run at digest `69712fdd…`
and reproduce. Dependency audits re-run in this stage are clean. The runtime Cedar smoke and the
e2e remain the documented **operator gate** (automatic deployment is off, `stages.deploy: false`;
no deploy has been run) — see §Residual risks and deferred gates. No prior major/blocking finding
exists or is open.

## Files reviewed

| File / area | Role |
|---|---|
| `packages/py-common/src/galaxy_common/reference_data.py` | shared catch-all validator (F-1 normalization, env override, per-call read) + `next_status` state machine |
| `services/product-catalog/src/product_catalog/reference_data.py` | product-catalog registry handlers (RC-1…RC-6 fixes in working tree) |
| `services/service-catalog/src/service_catalog/reference_data.py` | service-catalog mirror (reviewed in full + diff — faithful; type set and cross-component type rejection differ as designed) |
| `services/{product,service}-catalog/src/{product,service}_catalog/router.py` | referenceData dispatch (no DELETE route) |
| `services/{product,service}-catalog/src/{product,service}_catalog/events.py` | `ReferenceDataStateChangeEvent` spec, outbox write, publish |
| `services/product-catalog/migrations/0008–0010`, `services/service-catalog/migrations/0022–0024` (+ bundled copies under `infra/lambda/*-migrations/…/sql/`) | DDL |
| `contracts/openapi/{product,service}-catalog.yaml`, `contracts/asyncapi/{product,service}-catalog.yaml` | referenceData operations, schemas, parameters, event payload |
| `packages/py-common/src/galaxy_common/{policy,events,handler,secrets}.py` | delivered platform internals the change relies on (re-verified at this digest) |
| `infra/lib/product-catalog-stack.ts`, `infra/lib/service-catalog-stack.ts` | additive `manageReferenceData` Cedar policies (task 5.1) |
| `infra/lib/{product-catalog,service-catalog,inventory-sync,billing-bridge}-stack.ts` | platform-hygiene rename `order-operations` → `orderOperations` (commit `dbc59cc0`), verified diff-only |
| `infra/test/{product-catalog,service-catalog,inventory-sync,billing-bridge}-stack.test.ts` | stack-test pins for the Cedar statements |
| `apps/studio/src/lib/auth/{cognito,AuthProvider,config}.ts(x)`, `apps/studio/src/SessionGate.tsx`, `apps/studio/src/lib/api/{clients,errors,tokenBridge}.ts(x)`, `apps/studio/src/lib/roles.ts` | Studio shell: Cognito PKCE, in-memory tokens, API client wrapper |
| `apps/studio/src/features/reference-data/{ReferenceDataScreen,ReferenceDataFormDialog,JsonEditor,useReferenceData,referenceDataConfig}` | reference-data screen + hooks + JSON editor |
| tests: `packages/py-common/tests/test_reference_data.py`, `services/*/tests/test_*_reference_data.py`, `tests/integration/test_reference_data_local.py`, `tests/contract/*`, `tests/e2e/reference-data.spec.ts` | security-relevant assertions (401/403/503, outbox zero/one, `assert_no_secrets`, testid alignment) |
| `openspec/changes/add-reference-data-management/tasks.md` | operator gate for release + dev smoke (V-5 row list) |

## Focus-area verdicts

### 1. Cedar `manageReferenceData` gating — VERIFIED (including the role rename)

- Every mutation (create + patch, both catalogs) calls the delivered
  `galaxy_common.policy.authorize(action="manageReferenceData", resource="ReferenceData")`
  **before any work** (`reference_data.py` `_authorize()` — create calls it first; patch calls it
  before any DB load). Reads make no Cedar call (design D5, auth-only) — matches the spec.
- Fail-closed posture is the delivered `policy.py` (re-verified): explicit `ALLOW` only; deny →
  **403 + `denied` audit**; VP timeout/throttling/error → **503 `PolicyServiceUnavailable` +
  `failed` audit, no retry, never a silent allow**; audit-write failure propagates as a
  contained 500 with the request **staying denied**. `GALAXY_POLICY_FORCE_FAIL` pins the 503
  path (integration + contract tests pass in this run).
- **Additive policies (task 5.1):** `name/productCatalogManageReferenceData` (ProductCatalog
  stack) and `name/serviceCatalogManageReferenceData` (ServiceCatalog stack), statement
  `permit(principal, action == GalaxyIdentity::Action::"manageReferenceData", resource) when
  { principal is User && (principal.roles.contains("admin") || principal.roles.contains(
  "orderOperations")) };` — `principal is User` only, so a Client (M2M) principal short-circuits
  the type guard (ICA-08) and is denied; both policies are additive in the existing allow-only
  policy store (two permits compose safely); no new IAM grant, role, wildcard, API, Lambda, queue
  or secret.
- **Platform-hygiene rename (`dbc59cc0`):** the diff is symmetric string-only — the six
  hyphenated role names in Cedar statements (the two reference-data policies plus
  `inventorySubmitUpdate`, `inventoryManageAssignment`, `billingSubmitInstruction`,
  `billingManageInstruction`) renamed to `orderOperations`, the verbatim Cognito group
  (`identity-stack.ts:204`). Verified: no `roles.contains("order-operations")` remains in any
  Cedar statement; `admin` / `adminFullAccess` and the installed-base policies (already camelCase
  via m-2317) are untouched; stack-test pins assert the camelCase names. This is the intended
  role-name correction (the hyphenated spelling matched no group and failed closed for the
  intended persona), not an expansion beyond the designed statements.
- M2M clients cannot mutate: Cedar `principal is User` + delivered `authorize` (`entityType:
  Client` with no roles entity) has no error-open path. Runtime proof (orderOperations 201, CPM
  403, system client denied, `GALAXY_POLICY_FORCE_FAIL` → 503) is the operator-gate smoke rows
  in `tasks.md` (see §Residual risks).

### 2. No-catch-all enforcement (F-1/F-2/F-3) and the RC fixes — VERIFIED at the boundary

- **Enforcement point:** `assert_entry_values_ok(code, name)` runs inside both create handlers
  (after the closed-model parse and the fixed-type check, before any DB work); the patch path
  runs `assert_value_ok("name", …)` on the new name before anything is stored. `code` is
  immutable, so a patch cannot introduce a reserved code.
- **F-1 normalization** (`reference_data.py::_normalize_for_comparison`): NFKC → strip unicode
  Cc/Cf (zero-width, bidi controls, soft hyphen) → trim → casefold, **comparison-only** (stored
  values untouched, so case-sensitive `UNIQUE(type, code)` is unaffected). Unit tests pin
  fullwidth/zero-width/padded/case variants and the env override; integration + contract tests
  pin the rejection paths with nothing stored and no event.
- **F-2 bounds / F-3 charset** enforced at three layers: contract (`description` ≤ 2000,
  `code` pattern `^[A-Za-z0-9._-]{1,128}$`, `additionalProperties: false`), Pydantic
  (`_ATTRIBUTES_MAX_BYTES = 16384` on the serialized value, `code` pattern, `description`
  max_length), and DDL (`char_length` CHECKs on code/name/description, `UNIQUE(type, code)`).
  All rejections are TMF 400 naming the field/key; nothing is stored and no event is published.
- **RC fixes verified in the working tree:** `_LIST_ORDER_BY = " ORDER BY created_at, id"`
  (deterministic paging, static literal); `retire_entry` returns `int(result.rowcount)` with no
  optimistic default (a missing rowcount raises; the transaction aborts, no event); the
  product-catalog `_correlation_id()` now falls back to `new_correlation_id()` (mirrors
  service-catalog, envelope `correlationid` never empty); `create_entry` raises an explicit
  internal error when the post-INSERT reload misses (contained 500, no empty-dict KeyError).
  None of these changes weakens a control; the unit tests for each are present and pass.
- Reserved list is a frozen module constant + env override read per call — **not**
  API-maintainable (E-4); malformed override entries are ignored, never fatal.

### 3. Closed models / mass assignment — VERIFIED

- `ReferenceDataCreate` / `ReferenceDataUpdate` are `extra="forbid"`; both contracts carry
  `additionalProperties: false`. Unknown keys (including `status`/`id`/`href`/timestamps on
  create) → 400 naming the key.
- Patch allow-list is `{name, description, attributes, status}`; explicit `null` values are
  rejected (400 naming the key) before model validation; `type`/`code` in a patch → 400 with the
  dedicated immutable message. Detection order matches the design (payload validity before state).

### 4. Immutable code/type — VERIFIED

- A patch carrying `type` or `code` is rejected (400) before any load. The only UPDATE statements
  in either module are `_RETIRE_ENTRY` (`SET status='retired' … WHERE status='active'`) and
  `_UPDATE_CONTENT` (`SET name, description, attributes`) — neither can touch `code` or `type`;
  no other write path exists.

### 5. SQL injection / SQL safety — VERIFIED

- Every statement is a fixed literal with `%s` placeholders; the f-strings interpolate only
  module constants (column list, table name) — never request data. Collection filters are fixed
  condition literals (`type = %s`, `status = %s`) AND-combined in a fixed order; `fields=` is a
  post-query projection and never reaches SQL text. Migrations are pure DDL and the bundles in
  `infra/lambda/*-migrations/…/sql/` match `services/*/migrations/` (verified by file presence
  and the migration conformance suites). No `eval`/`exec`/`subprocess`/`pickle`/`yaml.load` in
  the new modules (grep clean), and no `DELETE`/`DROP`/`TRUNCATE` statement exists in the
  reference-data modules (retire-never-delete is structural; non-GET/POST/PATCH methods → TMF
  404).

### 6. Idempotency + uniqueness (TOCTOU) — VERIFIED

- Create: `IdempotencySpec(required=True)` (missing key → 400), principal-scoped effective key
  (the principal is the verified caller's `sub`, never a header), failure-does-not-consume,
  replay returns the original result (contract + integration pass).
- Cross-key races: the DB `UNIQUE (type, code)` constraint is the arbiter — `23505` → reload →
  409 naming the existing entry. No read-then-write TOCTOU on create. Uniqueness is case-sensitive
  and holds irrespective of status. Retirement is a guarded conditional UPDATE
  (`WHERE status='active'`), so a concurrent double-retire is effect-free with no second event;
  reactivation is refused twice over (409 from `next_status` before any update + the guard).

### 7. Events and secrets — VERIFIED

- Event payload is exactly `{id, type, code, name, status}` — no `description`, no `attributes`,
  no `created_by`; structurally incapable of carrying credentials or PII.
- `assert_no_secrets` runs inside `OutboxWriter.write` on the **full envelope** before the row
  is written (fail closed; `events.py:315`), exercised by the integration test with an AWS-doc
  example key (a documentation literal, not a real secret). Redacted secret grep across the
  change files is clean (only documented API shapes/env reads and the AWS-doc example literal).
- Transactional outbox: INSERT / guarded UPDATE + outbox row in the **same** DSQL transaction;
  exactly one event per accepted create/retirement, zero on every rejection, none for content
  edits (integration tests pass: `outbox_exactly_one_per_accepted_change`,
  `outbox_zero_events_on_every_rejection`, `outbox_content_edit_publishes_nothing`).
- Publish is after commit and never raises (sweeper recovers; the API response is unaffected).
- Forgery: the hub publish boundary (delivered, unchanged) validates source shape, type/source
  consistency and the per-component M2M publish binding; this change adds no new identity and no
  new secret.

### 8. Frontend (V-4) — VERIFIED

- **Tokens in memory only:** `apps/studio/src/lib/auth/cognito.ts` and `AuthProvider.tsx` keep
  the token set in a module-scoped ref; `sessionStorage` is used only for the transient PKCE
  verifier + state (anti-CSRF), never for tokens. Grep for `localStorage`/`sessionStorage` in
  `apps/studio/src` confirms tokens never touch persistent storage; a grep for
  `dangerouslySetInnerHTML`/`innerHTML`/`eval(`/`new Function`/`document.cookie` is clean.
- **No unsafe HTML injection:** the reference-data screen, dialog, JSON editor and error banner
  render server text and resource fields through React text nodes (default escaping). The
  `JsonEditor` is a plain textarea; only JSON *syntax* is checked client-side (`JSON.parse`,
  object-shape check) — no schema evaluation, no `eval`.
- **Server is the enforcement:** the screen gates create/edit/retire affordances from
  `cognito:groups` (`roles.ts` canonical `orderOperations`/`admin`, legacy hyphenated alias
  accepted for display continuity only); a server 403 renders the TMF error message; a server
  400 (catch-all) renders in `reference-data-error-banner` — there is **no client-side catch-all
  rule**. `decodeJwtPayload` is documented as unverified claims for UI affordances only (the
  API verifies signatures).
- **API client hygiene:** the auth fetch wrapper adds `Authorization: Bearer <in-memory token>`
  and `X-Correlation-Id` per request; non-2xx responses parse the TMF `Error` and throw `ApiError`
  carrying the server message + correlation id; creations send a fresh `Idempotency-Key`
  (`crypto.randomUUID()`). PKCE uses S256 (`crypto.subtle.digest`), random state verified on
  callback, URL cleaned with `history.replaceState`. `index.html` has no inline scripts (no
  CSP-breaking inline authority).
- **Gated e2e spec:** credentials come from env vars only (`GALAXY_E2E_USERNAME/PASSWORD`), no
  hardcoded secret; the docstring references a Secrets Manager secret **id** (not a value).
  Testid alignment (m-1962/m-2602) resolves the row by the additive `reference-data-code-{code}`
  hook and asserts the design's UUID-keyed testids; `escapeRegex` escapes the type match.

### 9. Contracts, tests and dependency audits (V-1/V-2/V-3/V-6) — VERIFIED

- ReferenceData schemas in both contracts are closed (`additionalProperties: false` on the
  payloads), bounded (`maxLength`, `pattern`), enum-typed for `type`/`status`, with the
  `ReferenceDataBadRequest`/`Forbidden`/`NotFound`/`Conflict` responses declared. AsyncAPI event
  payload matches the emitted `{id, type, code, name, status}` subset.
- Contract tests: auth-focused reference-data cases pass in this run (401 on every route, 403
  for a role-less caller, 201 for `orderOperations`, 503 fail-closed, 16 passed); no DELETE/PUT
  route exists. Integration + py-common reference-data tests pass (76 passed).
- Infra stack tests (product-catalog, service-catalog, inventory-sync, billing-bridge) pass
  (4 suites, 133 tests) — including the Cedar statement pins (User-only, `orderOperations`,
  no Client) and the additive-policy counts. `cdk synth Galaxy-dev-ProductCatalog
  Galaxy-dev-ServiceCatalog` exits 0 with the `AwsSolutionsChecks` plugin active and no findings
  or new suppressions; the Cedar commit adds no IAM resource/delta.
- Studio Vitest: 22 passed (16 reference-data + 6 auth/router).
- **Dependency audits (re-run at this stage):** `npm audit --omit=dev` → **0 vulnerabilities**;
  `uvx pip-audit` → **No known vulnerabilities found**.
- **Secrets:** no new secret, IAM grant, CDK env change or credential file in the change; the
  only secret-shaped literal is the AWS documentation example key in the
  `assert_no_secrets` test; `git grep`-style redacted scan over the changed files is clean.

## Threat-model mitigations verified

| TM item | Verified in code? | Evidence |
|---|---|---|
| S-1 unauthenticated → 401 on every route | **Yes** | `auth=auth_config()` on all 6 handlers; `tmf_handler` requires an explicit auth decision and authenticates before core/idempotency; contract 401 test (this run) |
| S-2 M2M client cannot mutate | **Yes (code); deploy smoke pending** | Cedar `principal is User` in both additive policies (stack tests) + delivered `authorize` Client path + integration deny test; live system-client row is the operator-gate smoke |
| S-3 forged event | **Yes** | delivered hub boundary unchanged; no new publish identity/secret |
| S-4 JWT replay | **Yes** | delivered auth unchanged (RS256, `token_use=access`, audience, TTL) |
| T-1 catch-all bypass (case/unicode/patch) | **Yes** | F-1 normalization + unit/contract/integration pins (this run) |
| T-2 mass assignment | **Yes** | `extra="forbid"` + `additionalProperties: false` + allow-list + null rejection |
| T-3 reactivation | **Yes** | `next_status` 409 + guarded UPDATE; RC-4 rowcount fail-safe (raises, no optimistic event) |
| T-4 delete smuggled | **Yes** | no DELETE route in either router; no DELETE statement in either module; GET/PATCH only |
| T-5 duplicate race | **Yes** | `UNIQUE(type, code)` arbiter, 23505 → 409 |
| T-6 outbox divergence | **Yes** | same-transaction write; zero events on every rejection; explicit post-INSERT reload error (RC-6); correlation-id fallback (RC-5) |
| T-7 poisoning | **Yes (bounded)** | F-2 bounds + F-3 charset at contract/Pydantic/DDL; deterministic paging (RC-1); R-3 consumer obligation carried in tasks/memory |
| R-1/R-2 repudiation | **Yes** | `created_by` = verified `sub`; deny/fail audit entries; correlation ids |
| I-1..I-5 disclosure | **Yes** | reads auth-only; malformed id → 404; `assert_no_secrets` fail-closed; no customer dimension; contained 500s; response never echoes the rejected secret-shaped value |
| D-1..D-4 DoS | **Yes** | bounds; role-gated writes; VP outage → 503 (accepted posture); outbox recovery |
| E-1..E-5 elevation | **Yes** | one fail-closed decision per mutation; FORCE_FAIL → 503; ICA-08 User-only guard; frozen reserved list; UI mirrors, server decides |
| F-1/F-2/F-3 (threat-model findings) | **Yes — implemented** | see §2 above |
| V-1/V-2/V-3/V-4/V-6 | **Yes** | negative method tests; normalization tests; outbox tests; Studio tokens-in-memory / no-unsafe-HTML / server-enforced 400/403; audits re-run clean |
| V-5 (cdk-nag / IAM / Cedar) | **Yes at code level; deploy smoke pending** | additive policies + rename verified in diff/stack tests/synth (nag-clean, zero new acknowledgments, no IAM delta); runtime Cedar smoke rows are the operator gate |

## Verification evidence (this assignment, current checkout)

- `node …software-factory.mjs evidence digest add-reference-data-management` **before** review →
  `69712fdd4bb28cb9c875f871b8060eac3b9af3beb21890505c1d0fa351905e5a`; **after** review → same
  (assigned digest match).
- `git diff --stat ba5bc244 449e090d -- packages/py-common services/product-catalog services/service-catalog contracts apps/studio infra tests packages/api-clients` → **empty**; `git status --short` over those paths → **clean** (merge introduced no change to the reference-data security surface).
- `uv run --with pytest pytest tests/integration/test_reference_data_local.py packages/py-common/tests/test_reference_data.py -q` → **76 passed** (17 warnings: Powertools idempotency lambda-context warning only).
- `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py tests/contract/test_service_catalog_contract.py -k "reference_data and (unauthenticated or forbidden or policy or authorized or read)" -q` → **16 passed** (the 401/403/503/201 security rows, both catalogs; 226 deselected).
- `cd infra && npx jest test/product-catalog-stack.test.ts test/service-catalog-stack.test.ts test/inventory-sync-stack.test.ts test/billing-bridge-stack.test.ts --runInBand` → **4 suites, 133 passed**.
- `cd apps/studio && npm test` → **22 passed** (referenceData 16, auth/router 6).
- `npm audit --omit=dev` → **found 0 vulnerabilities**; `uvx pip-audit` → **No known vulnerabilities found**.
- `cd infra && npx cdk synth Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog --quiet` → **exit 0** (successfully synthesized; `AwsSolutionsChecks` active, no findings thrown, no new suppressions).
- Spot-check of delivered controls at this digest: both catalogs call `_authorize()` before any work on create and patch; no `DELETE`/`DROP`/`TRUNCATE` statement in either reference-data module (only comments referencing the retire-never-delete rule); `ReferenceDataCreate`/`ReferenceDataUpdate` carry `ConfigDict(extra="forbid")` with `max_length`/`pattern` bounds; `OutboxWriter.write` calls `assert_no_secrets` before writing (`events.py:315`); both additive Cedar statements retain `principal is User && (… "admin" || … "orderOperations")` and no hyphenated `roles.contains("order-operations")` remains in any Cedar statement.
- Redacted secret scan over the reference-data source/contract/Studio files → only API-shape names (`access_token`, `refresh_token`, `decodeJwtPayload(token)`) and auth identifiers, no secret values; the wider `git grep` hits are pre-existing platform files outside this change (`infra/lambda` seed/provisioner tests) that carry fixture identifiers, not values. Grep for `eval(`/`exec(`/`pickle`/`yaml.load`/`subprocess` in the new modules → clean. Grep for `localStorage`/`dangerouslySetInnerHTML`/`innerHTML`/`document.cookie`/`eval(`/`new Function` in `apps/studio/src` → only explanatory comments (tokens in memory; no unsafe HTML).
- `node …software-factory.mjs board threads --open --to security-reviewer --change add-reference-data-management --run 68735046-2f86-4267-8636-8687228b20c9` → **(no threads)**.

## Findings

**None** (no blocker, major or minor). No new board findings raised.

## Observations (not findings — no action required for this verdict)

- **O-1 (documentation drift, role name):** the spec deltas, `design.md` › Security and IAM
  (statement text) and `tasks.md` task 5.1 still spell the role `order-operations`, while the
  delivered Cedar policies and the actual Cognito group are `orderOperations` (identity-stack
  group; rename `dbc59cc0`). The delivered runtime behavior is correct and the operator-gate
  smoke in `tasks.md` already uses `orderOperations`; recorded so the operator runs the smoke
  with the real group name. Doc sync (if desired) belongs to the design/planner owners, not to a
  security fix.
- **O-2 (`fields=` validated before Cedar on PATCH):** `reference_data.py` parses/validates
  `fields=` before the `_authorize()` call on the patch path, so an authenticated-but-unauthorized
  caller sending an invalid `fields=` receives 400 instead of 403. Unauthenticated callers are
  rejected by `tmf_handler` before the handler core runs; the allow-list is public contract
  metadata, no state is changed and no event is written. Non-finding; noted because the
  validation order was a review focus.
- **O-3 (routing quirk, pre-existing):** both routers match `referenceData` as an arbitrary path
  segment (the delivered first-segment-match pattern), so a hypothetical nested path naming it
  would dispatch to the reference-data handler. Both families are authenticated resources behind
  the same API and the handler surface is the same authenticated `referenceData` family — no
  auth bypass or cross-resource data exposure. Same observation as the previous review.
- **O-4 (read exposure, accepted):** reads require a valid access token only (spec: any
  authenticated caller, including M2M client tokens). No customer-scoping dimension exists on
  catalog data (product-catalog D8); reference data carries no PII/customer/secret data. This is
  the accepted posture (threat-model R-2).

## Residual risks and deferred gates

- **Operator gate (tasks.md §Operator gate):** automatic deployment is off; the release
  (`cdk deploy` for Galaxy-dev-ProductCatalog / ServiceCatalog with human approval) and the dev
  smoke (401/403/201 rows, system-client denied, `GALAXY_POLICY_FORCE_FAIL` → 503, one event per
  accepted change, migrations ledger) have not been executed in this checkout
  (`factory/deploy-report.md` absent). Code-level proof is complete (contract + integration +
  stack tests + synth); the live Cedar smoke is the remaining operator evidence. The Cedar role
  rename prerequisite (`dbc59cc0`) must be deployed first (operator-gate preflight).
- **E2E task 6.3 remains deploy-gated** (`tests/e2e/reference-data.spec.ts`, 4 skipped): the API
  legs are proven by contract + integration; the UI leg runs once a Studio base URL and a seeded
  `orderOperations` user exist. Residual risk noted by the test stage: entries are retired, never
  deleted, so a second live run against the same registry would hit 409 on the demo codes unless
  reset. No secrets in the spec (env vars only).
- **R-3 (carried forward):** future consumers (#6 capability routing, #14 KPI codes,
  orchestration milestone lookups, future MCP/agent tools) must treat reference-data
  `code`/`name`/`attributes` as untrusted input — parameterize lookups, never concatenate into
  JSONata/Cedar/SQL/URL/prompt strings, and apply AGENTS.md §2.5 prompt-injection handling to
  tool outputs carrying registry values. Out of scope for this change; recorded in tasks.md.
- **No agents/MCP/durable workflows/callbacks/connectors/SSRF surface** in this change (proposal
  scope); no new IAM grant, secret, stack, API, queue or schedule.

## Board

- No threads addressed to security-reviewer for this change/run (inbox empty at start and
  before handoff at run `68735046-2f86-4267-8636-8687228b20c9`). `m-2470` (devops review-request, platform-hygiene Cedar rename) and `m-2992`
  (test-engineer review-request) are addressed to `code-reviewer`, not to security-reviewer;
  their substance was independently covered by this review (rename verified in §1/§7; the
  rewritten paging assertions are spec-level and do not weaken security assertions; e2e testids
  aligned to UUID-keyed rows with no secret exposure). No board posts made.

```handoff
status: PASS
change: add-reference-data-management
stage: review-security
agent: security-reviewer
summary: Re-verification of the reference-data security review after main was merged into the branch: PASS with zero findings at digest 69712fdd (testRun 19bf2656-6b2b-4b9c-aa43-bbf43ef06d91:1 — digest matched before and after review). The merge commits (08cb13a8, 449e090d) touch no reference-data code, contract, test, Studio or infra file (empty diff ba5bc244..449e090d over the change surface; working tree clean), so the security posture is unchanged from the previously reviewed state ca022b82. Verified in the delivered code at this digest: fail-closed Cedar manageReferenceData gating (authorize-before-work on create and patch, deny→403+audit, VP error→503+audit, User-only ICA-08), the two additive manageReferenceData CfnPolicy resources with orderOperations role name (no hyphenated roles.contains("order-operations") remains; no IAM delta; stack tests + cdk-nag synth clean), closed extra=forbid models with bounds and pattern, the F-1 normalized catch-all validator, no DELETE/DROP/TRUNCATE path (retire-never-delete), parameterized-SQL-only, assert_no_secrets fail-closed in OutboxWriter, and the Studio frontend (tokens in memory only, no unsafe HTML/eval). Evidence re-run at this digest: 76 Python integration/py-common tests, 16 auth-focused contract tests, 133 infra stack tests, 22 Studio Vitest tests all pass; npm audit (0 vulnerabilities) and pip-audit (no known vulnerabilities) clean; cdk synth Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog exits 0 with AwsSolutionsChecks active. No blocker/major/minor findings. Remaining gate unchanged: automatic deployment is off — the operator-gate dev smoke (live Cedar rows, FORCE_FAIL 503, migrations ledger) and the deploy-gated e2e (task 6.3) are the documented operator steps; residual risk R-3 (future consumers treat registry strings as untrusted) carried in tasks.md.
artifacts:
  - openspec/changes/add-reference-data-management/factory/review-security.md
issues: []
questions: []
threads: []
digest: 69712fdd4bb28cb9c875f871b8060eac3b9af3beb21890505c1d0fa351905e5a
testRun: 19bf2656-6b2b-4b9c-aa43-bbf43ef06d91:1
next: factory
```
