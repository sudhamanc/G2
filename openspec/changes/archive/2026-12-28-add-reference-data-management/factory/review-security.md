# Security review: add-reference-data-management

> **Stage:** review-security (security-reviewer, post-base-merge re-verification). **Baseline:**
> AGENTS.md §7/§8.6 and `factory/threat-model.md` (verdict PASS; F-1/F-2/F-3 folded into the build).
> **State reviewed:** implementation digest
> `3913ecb20afb3364ce237ecf706b85157caabb56e164a06b076b7fbc33e9d638` (HEAD `760688c9`, change
> re-opened after the base advanced: `main` `3d768a93` perf + `04985684` roadmap merged into
> `change/add-reference-data-management` at `a7e363d1`). Assigned `testRun`
> `09eb7bbc-535a-4fbe-b31b-9906137a87b8:1` (`factory/test-report.md` reports the same implementation
> digest and was refreshed at this digest; no production or test code changed in the test run).
> The previous PASS was recorded at digest `69712fdd…` (git `449e090d`).
> **Inputs:** `design.md` (HLD › Security + Security and IAM Q4 + Detailed design),
> `specs/{product-catalog,service-catalog}/spec.md`, `contracts/{openapi,asyncapi}/{product,service}-catalog.yaml`
> referenceData blocks, `factory/threat-model.md`, prior `factory/review-security.md`, current
> `factory/test-report.md`, board `m-4211` (test-engineer review-request to code-reviewer, read for
> risky spots), and open board threads for this change/run (none addressed to security-reviewer).
> **Scope:** the whole change — backend reference-data modules, shared py-common validator, contracts,
> tests (contract/integration/e2e), Galaxy Studio frontend chain, additive Cedar policies and the
> platform-hygiene Cedar role rename, and the perf-commit merge effect on the bundled Lambda asset.

## Verdict

**PASS** — zero blocker, major or minor findings. The base advance (`3d768a93` + `04985684`, merged
at `a7e363d1`) changed **no** reference-data source, contract, Studio, test or infra-stack file: the
`git diff` from the previously reviewed state (`449e090d`) to the reviewed HEAD (`760688c9`) over the
change surface contains only the 13 perf-commit tooling/test files plus four `factory/` records
(§Base-merge effect below). The reference-data security boundary is byte-for-byte the same as the
previously passed state, and every security-relevant check was re-run fresh in this checkout at
digest `3913ecb2…` and reproduces (76 + 16 + 133 + 22 tests, both dependency audits clean, cdk-nag
synth exit 0). The merge's changes to shared build/test tooling were inspected and introduce no
security regression for this change (§Base-merge effect). No prior major/blocking finding exists or
is open. The runtime Cedar smoke and the e2e remain the documented **operator gate** (automatic
deployment is off, `stages.deploy: false`) — §Residual risks and deferred gates.

## Base-merge effect (perf `3d768a93` + roadmap `04985684`)

- **Change surface is unchanged:** `git diff --stat 449e090d..760688c9 -- packages/py-common
  services/product-catalog services/service-catalog contracts apps/studio infra tests
  packages/api-clients openspec/changes` lists the 13 files from `3d768a93` (below) plus
  `factory/{log,review-code,review-security,test-report}.md`. **No** reference-data module
  (`reference_data.py` in either catalog or py-common), **no** `router.py`/`events.py`, **no**
  contract, **no** Studio reference-data file, **no** catalog stack file and **no** reference-data
  test file is in the diff. The re-open commit `760688c9` is file-mode-only (`a7e363d1..760688c9`:
  11 files, 0 insertions / 0 deletions). `04985684` touches only `docs/roadmap` (outside the change).
  `git status --short` at review start and after the checks shows no tracked reference-data change.
- **Perf commit `3d768a93` inspected — no security effect on this change:**
  - `infra/lib/constructs/galaxy-python-function.ts` (169+/45−): adds a persistent build-time cache
    for `uv export` requirements keyed by sha256 of the service/workspace `pyproject.toml` + `uv.lock`
    + `uv --version`, and replaces `fs.cpSync` with `copySourceTree` that excludes build artifacts
    and caches (`__pycache__`, `.venv`, `venv`, `node_modules`, `.git`, `pytest/mypy/ruff/tox` caches,
    `dist`, `build`, `*.pyc/.pyo/.DS_Store`) from the Lambda asset. **No IAM, environment variable,
    secret, Cedar policy, runtime/handler or dependency-export flag change** (`--frozen`,
    `--no-dev`, `--no-emit-project`, `-e` filter, `--only-binary :all:`, `python-platform
    aarch64-unknown-linux-gnu` unchanged). Excluding `.git` and virtualenv trees from the shipped
    asset is a positive hygiene improvement. The cache is local build tooling only (off the deployed
    security surface); it is shared infra merged from `main`, not owned by this change's agents.
  - Test/tooling only: session-scoped `moto` `mock_aws` fixtures with per-test table
    delete+recreate (`services/*/tests/conftest.py`, `tests/service_catalog/test_sc_concurrency.py`),
    parallel package runner (`tests/run_all_pytest.py`), `poll_interval=0.01` in the durable
    security test (`tests/security/test_orchestration_security.py`, assertions unchanged), harness
    index simulation now converts `CREATE [UNIQUE] INDEX ASYNC` to a plain index instead of skipping
    it (`tests/service_catalog/sc_harness.py` — strengthens local uniqueness coverage), `testTimeout`
    in `apps/studio/vitest.config.ts`, and infra lint/ts/jest config (`.venv`/`cdk.out` ignores,
    `isolatedModules`, `maxWorkers`). None weakens a security assertion or changes a control.
- Because the reference-data surface did not change, the per-area verification in the previous
  report's §Focus-area verdicts (§1–§9) still stands; the evidence below re-proves the controls at
  this digest.

## Focus-area verdicts (re-verified at digest `3913ecb2…`)

### 1. Cedar `manageReferenceData` gating — VERIFIED
- Both catalogs call `galaxy_common.policy.authorize(action="manageReferenceData",
  resource="ReferenceData")` **before any work** on create (`_authorize()` at
  `product-catalog/…/reference_data.py:617`, `service-catalog/…/reference_data.py:569`) and on patch
  (`:703` / `:652`, before any load). Reads make no Cedar call (design D5, auth-only).
- Additive policies verified in the tree: `infra/lib/product-catalog-stack.ts:181-184` and
  `infra/lib/service-catalog-stack.ts:146-149` — `permit(principal, action ==
  GalaxyIdentity::Action::"manageReferenceData", resource) when { principal is User &&
  (principal.roles.contains("admin") || principal.roles.contains("orderOperations")) };`
  `principal is User` only (Client/M2M short-circuits the type guard and is denied, ICA-08); the
  hyphenated `roles.contains("order-operations")` is absent from all Cedar statements (grep
  `infra/lib` → none). Allow-only store, two permits compose safely; no new IAM grant/role/API/
  Lambda/queue/schedule/secret or wildcard.
- Fail-closed path is the delivered `py-common` `authorize` (deny → 403 + `denied` audit; VP error →
  503 `PolicyServiceUnavailable` + `failed` audit, never a silent allow); `GALAXY_POLICY_FORCE_FAIL`
  pins the 503 path (contract `policy_unavailable_fails_closed_503` and integration
  `policy_force_fail__every_mutation_503_fail_closed` passed in this run).

### 2. No-catch-all enforcement (F-1/F-2/F-3) — VERIFIED
- `assert_entry_values_ok` on create (both catalogs) and `assert_value_ok("name", …)` on patch
  (before any store); `code` immutable. F-1 normalization (NFKC → strip Cc/Cf → trim → casefold,
  comparison-only) pinned by unit/contract/integration tests (passed).
- F-2/F-3 bounds enforced at contract + Pydantic (`extra="forbid"`, `max_length`,
  `_ATTRIBUTES_MAX_BYTES = 16384`, `code` pattern `^[A-Za-z0-9._-]{1,128}$`) + DDL CHECKs, all
  rejecting with TMF 400, nothing stored, no event. Reserved list is a frozen constant + env
  override, not API-maintainable (E-4).

### 3. Closed models / mass assignment — VERIFIED
- `ReferenceDataCreate`/`ReferenceDataUpdate` carry `ConfigDict(extra="forbid")`
  (`reference_data.py:403/434` product, `:395/426` service) matching `additionalProperties: false`
  in both contracts; unknown keys → 400 naming the key; patch allow-list `{name, description,
  attributes, status}`; explicit `null` and `type`/`code` → 400; create never accepts `status`.
  `create_with_status_or_id_rejected_400` / `patch_null_value_400` passed this run.

### 4. Immutable code/type / retire-never-delete — VERIFIED
- Only UPDATE statements are the guarded retirement (`SET status='retired' … WHERE status='active'`)
  and content update (`SET name, description, attributes`) — neither touches `code`/`type`. No
  `DELETE`/`DROP`/`TRUNCATE` statement exists in either reference-data module (grep hits are
  comments describing the retire-never-delete rule); non-GET/POST/PATCH methods → TMF 404
  (`delete_and_put_answer_404` passed); reactivation refused twice (409 + guarded UPDATE).

### 5. SQL injection / unsafe sinks — VERIFIED
- Fixed-literal SQL with `%s` placeholders only; `fields=` is a post-query projection. Grep for
  `eval(`, `exec(`, `pickle`, `yaml.load`, `subprocess` in the three reference-data modules → none.
- Transitive outbound surface unchanged: only the fixed hub publish endpoint (existing M2M secret,
  runtime-resolved); no URL fetch, callback, connector, agent/MCP tool or durable execution in this
  change (threat-model TB-1…TB-7 / §4).

### 6. Idempotency / uniqueness (TOCTOU) — VERIFIED
- `IdempotencySpec(required=True)`, principal-scoped key (verified caller `sub`), failure-does-not-
  consume, replay returns original result; `UNIQUE(type, code)` arbiter (`23505` → 409 naming the
  existing entry), case-sensitive, holds irrespective of status; retirement guarded conditional
  UPDATE. Contract/integration cases passed this run.

### 7. Events and secrets — VERIFIED
- `assert_no_secrets` runs inside `OutboxWriter.write` on the full envelope before any row is written
  (`packages/py-common/src/galaxy_common/events.py:315`, fail-closed). Transactional outbox:
  exactly one event per accepted create/retirement, zero on every rejection, none for content edits
  (integration tests passed). Event payload is `{id, type, code, name, status}` only. Hub publish
  boundary (delivered, unchanged) enforces source/type consistency and per-component publish binding;
  no new identity or secret.
- Redacted literal-secret scan over the reference-data source, events modules and both catalog
  OpenAPI/AsyncAPI contracts → **no hits**; the only secret-shaped literal in the change remains the
  AWS documentation example key in the `assert_no_secrets` test.

### 8. Frontend (V-4) — VERIFIED
- `apps/studio/src` grep for `dangerouslySetInnerHTML|innerHTML|localStorage|document.cookie` →
  only explanatory comments (tokens in memory only, no unsafe HTML); no `eval(`/`new Function`.
  `JsonEditor` is a plain textarea; server remains the enforcement (403/400 rendered from TMF
  `Error`); tokens in memory only (PKCE S256), `Index`/CSP framing unchanged.

### 9. Contracts, tests, dependencies, infra — VERIFIED
- Contracts unchanged since the passed review (closed payloads, bounds, enums, BadRequest/Forbidden/
  NotFound/Conflict responses). Auth-focused contract cases passed this run (16 passed / 226
  deselected), including 401 every route, 403 role-less, 201 orderOperations, 503 fail-closed.
- Infra stack tests (product-catalog, service-catalog, inventory-sync, billing-bridge): 4 suites,
  133 passed — includes the Cedar statement pins (User-only, `orderOperations`, no Client).
- `cdk synth Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog --quiet` → **exit 0**, successfully
  synthesized; `AwsSolutionsChecks` is registered as a policy-validation plugin
  (`infra/bin/galaxy.ts:61`), no findings thrown and no new suppressions; the merge adds no IAM
  resource/delta to the catalog stacks.
- Dependency audits re-run at this stage: `npm audit --omit=dev` → **0 vulnerabilities**;
  `uvx pip-audit` → **No known vulnerabilities found**.

## Verification evidence (this assignment, current checkout)

- `node …software-factory.mjs evidence digest add-reference-data-management` **before** review →
  `3913ecb20afb3364ce237ecf706b85157caabb56e164a06b076b7fbc33e9d638`; **after** review → same
  (assigned digest match).
- `git diff --stat 449e090d..760688c9 -- packages/py-common services/product-catalog
  services/service-catalog contracts apps/studio infra tests packages/api-clients openspec/changes`
  → 13 perf-commit tooling/test files + 4 `factory/` records only; no reference-data source,
  contract, Studio, stack or test file. `git diff --stat 1da869d8..a7e363d1 -- <same paths>` →
  the same 13 files. `git diff --stat a7e363d1..760688c9` → 11 files, 0 insertions / 0 deletions
  (file-mode-only). `git status --short` → no tracked reference-data change.
- `uv run --with pytest pytest tests/integration/test_reference_data_local.py
  packages/py-common/tests/test_reference_data.py -q` → **76 passed** (17 Powertools lambda-context
  warnings only).
- `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py
  tests/contract/test_service_catalog_contract.py -k "reference_data and (unauthenticated or
  forbidden or policy or authorized or read)" -q` → **16 passed**, 226 deselected (14 Powertools
  warnings).
- `cd infra && npx jest test/product-catalog-stack.test.ts test/service-catalog-stack.test.ts
  test/inventory-sync-stack.test.ts test/billing-bridge-stack.test.ts --runInBand` → **4 suites,
  133 passed**.
- `cd apps/studio && npm test` → **22 passed** (referenceData 16, auth/router 6).
- `npm audit --omit=dev` → **found 0 vulnerabilities**; `uvx pip-audit` → **No known
  vulnerabilities found**.
- `cd infra && npx cdk synth Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog --quiet` →
  **exit 0** (successfully synthesized; `AwsSolutionsChecks` plugin active per `infra/bin/galaxy.ts:61`).
- Delivered-control spot-checks at this digest: `_authorize()` before any work on create and patch in
  both catalogs; `extra="forbid"` on create/update models; no `DELETE`/`DROP`/`TRUNCATE` statement in
  either module; `assert_no_secrets` before outbox write (`events.py:315`); both Cedar statements
  `principal is User && (… "admin" || … "orderOperations")` and no hyphenated role text; frontend
  grep clean (comments only); no `eval`/`exec`/`pickle`/`yaml.load`/`subprocess` in the changed
  modules; redacted literal-secret scan over source + events + contracts → no hits.
- `node …software-factory.mjs board threads --open --to security-reviewer --change
  add-reference-data-management --run 31e7e24e-e0e8-4b73-b527-fa11a5e1baa0` → **(no threads)** at
  start; re-checked before handoff (see §Board).

## Threat-model mitigations verified

| TM item | Verified in code at this digest? | Evidence |
|---|---|---|
| S-1 unauthenticated → 401 on every route | **Yes** | `auth=auth_config()` on all handlers; contract 401 test (this run) |
| S-2 M2M client cannot mutate | **Yes (code); deploy smoke pending** | Cedar `principal is User` in both additive policies + delivered `authorize` Client path + integration deny test |
| S-3 forged event | **Yes** | delivered hub boundary unchanged; no new publish identity/secret |
| S-4 JWT replay | **Yes** | delivered auth unchanged (RS256, `token_use=access`, audience, TTL) |
| T-1 catch-all bypass (case/unicode/patch) | **Yes** | NFKC/Cc-Cf/trim normalization + unit/contract/integration pins (this run) |
| T-2 mass assignment | **Yes** | `extra="forbid"` + `additionalProperties: false` + allow-list + null rejection |
| T-3 reactivation | **Yes** | `next_status` 409 + guarded UPDATE (`WHERE status='active'`), rowcount fail-safe |
| T-4 delete smuggled | **Yes** | no DELETE route or statement; DELETE/PUT → TMF 404 (this run) |
| T-5 duplicate race | **Yes** | `UNIQUE(type, code)` arbiter, 23505 → 409 |
| T-6 outbox divergence | **Yes** | same-transaction write; zero events on every rejection (this run) |
| T-7 poisoning | **Yes (bounded)** | F-2 bounds + F-3 charset at contract/Pydantic/DDL; R-3 consumer obligation carried |
| R-1/R-2 repudiation | **Yes** | `created_by` = verified `sub`; deny/fail audit entries; correlation ids |
| I-1..I-5 disclosure | **Yes** | reads auth-only; malformed id → 404; `assert_no_secrets` fail-closed; no customer dimension; contained 500s |
| D-1..D-4 DoS | **Yes** | bounds; role-gated writes; VP outage → 503 (accepted posture); outbox recovery |
| E-1..E-5 elevation | **Yes** | one fail-closed decision per mutation; FORCE_FAIL → 503; ICA-08 User-only; frozen reserved list; UI mirrors, server decides |
| F-1/F-2/F-3 (threat-model findings) | **Yes — implemented** | §2 above |
| V-1/V-2/V-3/V-4/V-6 | **Yes** | negative method tests; normalization tests; outbox tests; Studio tokens-in-memory / no-unsafe-HTML / server-enforced 400/403; audits re-run clean |
| V-5 (cdk-nag / IAM / Cedar) | **Yes at code level; deploy smoke pending** | additive policies + rename verified in tree/stack tests/synth (exit 0, nag clean, no IAM delta); runtime Cedar smoke is the operator gate |

## Findings

**None** (no blocker, major or minor). No new board findings raised.

## Observations (not findings — no action required for this verdict)

- **O-1 (documentation drift, role name):** `design.md` › Security and IAM, the spec deltas and
  `tasks.md` task 5.1 still spell the role `order-operations`, while the delivered Cedar policies and
  the actual Cognito group are `orderOperations` (rename `dbc59cc0`). Delivered runtime behavior is
  correct; the operator-gate smoke in `tasks.md` uses the real group name. Doc sync (if desired)
  belongs to the design/planner owners, not a security fix. Carried forward from the prior review.
- **O-2 (`fields=` validated before Cedar on PATCH):** an authenticated-but-unauthorized caller
  sending an invalid `fields=` receives 400 before 403. Unauthenticated callers are rejected by
  `tmf_handler` first; the allow-list is public contract metadata, no state changes and no event is
  written. Non-finding.
- **O-3 (routing quirk, pre-existing):** both routers match `referenceData` as an arbitrary path
  segment (delivered first-segment-match pattern); both families are authenticated resources behind
  the same API and the handler surface is the same authenticated `referenceData` family — no auth
  bypass or cross-resource exposure. Carried forward.
- **O-4 (read exposure, accepted):** reads require a valid access token only (spec: any
  authenticated caller, including M2M client tokens); no customer-scoping dimension (product-catalog
  D8); reference data carries no PII/customer/secret data (threat-model R-2).
- **O-5 (perf-commit build tooling, shared/main-owned):** the merge introduced a persistent
  `uv export` requirements cache keyed by sha256 of the service/workspace `pyproject.toml` +
  `uv.lock` + `uv --version` and excluded `.git`/virtualenv/cache trees from the Lambda asset. Both
  are build-time changes from `main` (`3d768a93`), not owned by this change; no deployed security
  control, IAM, env var or secret changed, and excluding `.git`/caches from the asset is a hygiene
  improvement. Noted so the merge scope is explicit; no action for this change's owners.

## Residual risks and deferred gates

- **Operator gate (`tasks.md` §Operator gate):** automatic deployment is off; the release (`cdk
  deploy` for Galaxy-dev-ProductCatalog / ServiceCatalog with human approval) and the dev smoke
  (401/403/201 rows, system-client denied, `GALAXY_POLICY_FORCE_FAIL` → 503, one event per accepted
  change, migrations ledger) have not been executed in this checkout (`factory/deploy-report.md`
  absent). Code-level proof is complete (contract + integration + stack tests + synth); the live
  Cedar smoke is the remaining operator evidence. The Cedar role rename prerequisite (`dbc59cc0`)
  must be deployed first. The human operator waived the release/smoke DoD items (2026-12-28, board
  `m-4006`).
- **E2E task 6.3 remains deploy-gated** (`tests/e2e/reference-data.spec.ts`, 4 skipped): the API
  legs are proven by contract + integration; the UI leg runs once a Studio base URL and a seeded
  `orderOperations` user exist. Residual: entries are retired, never deleted, so a second live run
  against the same registry would 409 on demo codes unless reset. No secrets in the spec (env vars
  only).
- **R-3 (carried forward):** future consumers (#6 capability routing, #14 KPI codes, orchestration
  milestone lookups, future MCP/agent tools) must treat reference-data `code`/`name`/`attributes` as
  untrusted input — parameterize lookups, never concatenate into JSONata/Cedar/SQL/URL/prompt
  strings, and apply AGENTS.md §2.5 prompt-injection handling to tool outputs carrying registry
  values. Out of scope for this change; recorded in `tasks.md`.
- **No agents/MCP/durable workflows/callbacks/connectors/SSRF surface** in this change (proposal
  scope); no new IAM grant, secret, stack, API, queue or schedule.

## Board

- `board threads --open --to security-reviewer --change add-reference-data-management --run
  31e7e24e-e0e8-4b73-b527-fa11a5e1baa0` → **(no threads)** at start and again before handoff.
- Open threads for this change addressed elsewhere read for context and not mine to act on:
  `m-4211` (test-engineer review-request at digest `3913ecb2` to code-reviewer — its risky spots
  were covered here: digest receipt confirmed `3913ecb2…` before and after; perf-commit helper
  changes inspected in §Base-merge effect; no reference-data test file changed), `m-2470` (devops
  review-request, Cedar rename — verified in this review §1), `m-2992`/`m-3997` (test-engineer
  review-requests to code-reviewer), `m-1828`/`m-2602`/`m-2603` (build review-requests, closed
  elsewhere). No board posts made; no prior security finding to verify or close.
