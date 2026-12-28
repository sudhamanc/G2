# Code review: add-archetype-registry

Verdict: **PASS** (no blocker or major findings; ten advisory minor/nit items — RC-1..RC-5 carried from the prior review, RC-6..RC-10 from this re-review; none blocking)
Reviewer: code-reviewer · 2026-12-28 · run `6a842154-b618-4480-8b78-bee9cfab05e2` · attempt 1
Change: `add-archetype-registry` · branch `change/add-archetype-registry` · base `a56c4409`
Implementation digest (verified before and after review): `aee2fc8c90a0efc4e624d9e7e4a7528c5fb1d96c03ecbc36a782c2b1ded9d0fa`
Test receipt: `testRun c40495a4-8915-4629-9928-0345c7303941:1` · validation run `d77ae105-c8c5-4f1f-adc3-ec3e51de9de1:1`
Spec/source digests: `1e53d9534099d2670709a02e26a4ae016a181d349d85b15e59e2ec6b83db6414` / `9c1750dbd85f7c85b63fe9030b0c159ee837dfa2c64d9653ab8edaff7782a676`
Previous review of the same change: digest `e20aabd9…d0a7a`, run `ff9d87b7-4734-4125-b136-3320a8c2e270`, verdict PASS (advisories RC-1..RC-5).

## Summary

The change remains delivered as designed on the new digest. The delta since the prior PASS is exactly
the two task-10.x release artifacts: `docs/runbooks/archetype-registry-release.md` (393 lines,
human-gated dev release runbook: infra gate record, synth assertions, authorization matrix,
`Galaxy-dev-Identity → ProductCatalog → ServiceCatalog` deploy sequence ending in `dev`, smoke
invocation, rollback/cleanup notes, V-5/V-6 rows) and `scripts/smoke_archetype_registry.py`
(operator smoke gate, 949 lines, C01–C12). No source, contract, spec or test file changed; the
refreshed `factory/test-report.md` carries the new digest/run, the 653-test infra result, the
smoke offline-check result, the updated V-6 row and the RC-4 invocation note. I re-reviewed the
whole change against the specs/design/contracts and re-ran every gate on this digest.

**Delta review (tasks 10.1 / 10.2):**
- **Release runbook claims checked against the repo and the synthesized app.** `npm run
  test -w @galaxy/infra` = 32 suites / 653 tests (re-run: PASS); migration lambdas 16 + 16
  passed (re-run: PASS); `npm run typecheck`, `npm run build`, `npm run lint` (exit 0; see RC-6
  for the build artifact caveat), `AWS_PROFILE=aws-toolkit npm run synth -w @galaxy/infra`
  (re-run: exit 0, 28 stacks, no cdk-nag findings; the only annotation is the pre-existing
  durable-config notice on Orchestration). Synth templates match the runbook's assertion table
  exactly: ServiceCatalog 6 policies (5 → 6, `name/serviceCatalogManageArchetypeRegistry` with the
  exact permit text, User-only, no `forbid`), 8 Lambdas, 1 HTTP API, 0 SQS/secret/DynamoDB, 1
  `AWS::SSM::Parameter` (`/galaxy/dev/service-catalog/api-endpoint`, `String`, value
  `${ApiEndpoint}/tmf-api/serviceCatalogManagement/v5`, tags `project=galaxy`, `env=dev`,
  `component=service-catalog`); ProductCatalog 5 policies, 8 Lambdas, 1 API, 0 SSM parameter,
  exactly one `ssm:GetParameter` statement on the exact parameter ARN (no wildcard/`ssm:*`) and
  `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER=/galaxy/dev/service-catalog/api-endpoint`; no
  `ssm:` grant on ServiceCatalog/Identity; Identity 10 policies, schema carries
  `manageArchetypeRegistry` (`User`, `ArchetypeRegistryResource`) with no Identity permit;
  deploy order unchanged; no new stack/function/queue/secret/table; human-gate text and rollback
  notes are accurate (additive inert DDL; roll back ServiceCatalog → ProductCatalog together;
  registry rows never deleted; cleanup is the human's decision). `npm run infra:check` exists at
  the root. **RC-6** records that the §2 gate's `npm run build` emits 132 untracked `.js`/`.d.ts`
  files and breaks a subsequent `lint`/re-invocation.
- **Smoke script correctness checked against delivered handlers/contracts.** C01/C02 read the
  seeded six archetypes (all eight modifiers on `managed-hardware-service`, construction variant
  `buildRequired=yes` → `Construction complete`) and eight modifiers (`delivery` four values;
  `quantitySeat` integer 1..10000 with no `allowedValues`). C03 creates a product specification
  with the required `managed-hardware-service` + eight-modifier declaration (body matches the
  closed `ProductSpecificationCreate`; 201 proves the SSM-resolved reverse edge is not 503). C04
  creates a CFS, transitions it `draft → test → active`, creates a pattern with two valid
  `callSystem` steps (`oso`/`createDesign`, `cosmos`/`enableSecurity`, one named `ponr` step
  `Delivery confirmed`; both systems/operations are in the seeded/known vocabulary), dry-runs it
  with a valid `DryRunRequest.sampleOrderItem` (the version id is sample-only; the dry run does
  not look it up) and publishes it (dry-run record satisfies the publication gate). C05 creates
  an archetype over the freshly published pattern with `ponrMilestone` matching the step name
  (reservation passes) and asserts `Location`. C06 resolves the C03 version as the base pattern
  (`Service activated` / `service-activated`). C07 retires the created archetype (non-referenced;
  200). C08 creates throwaway `catalogManager`/`serviceDesigner` Cognito users in the groups
  created by the ProductCatalog/ServiceCatalog stacks (`catalogManager`/`serviceDesigner`, both
  verified in infra), asserts 403 for the catalogManager-only caller and 201 for the service
  designer. C09 asserts DELETE 404 on archetype/modifier; C10 unauthenticated GET/POST 401; C11
  reads the policy store (`list_policies` paging + `get_policy`) and asserts the exact permit
  semantics; C12 asserts the SSM parameter type/value and the C03 201. It exits 0/1 per check,
  surfaces unexpected errors as a FAIL (no traceback), never prints tokens or passwords, reads
  the admin password from Secrets Manager and generates reactor-style throwaway passwords in
  memory, deletes the draft spec and throwaway users in `finally`, and is not invoked by any
  automated test (`grep` over tests/services/packages/infra finds no reference). Offline checks:
  `python3 -m py_compile` OK; `--list-checks` prints C01–C12 and exits 0. **RC-7..RC-10** are
  advisory hardening/cleanup notes (URL allowlist parity, `MessageAction="SUPPRESS"`, residual
  rows from retire-never-delete, and lint/format of the new script).

**Whole-change verification re-run fresh on this digest (all green; details in Checks):**
- Per-package unit suites and coverage: service-catalog 1228 passed (96%), product-catalog 572
  passed (93%), py-common 439 passed (94%) — identical to the refreshed test report.
- Contract suites: bare `tests/contract` 17 passed / 27 skipped (Schemathesis `importorskip`);
  with `uv run --with schemathesis` 358 passed (product-catalog, service-catalog, DSL/AsyncAPI).
- Local integration 71 passed (21 + 50 fail-closed); security 51 passed (28 + 23); dev suites
  collect 15; migration lambdas 16 + 16; infra full suite 32 suites / 653 tests; synth 28 stacks
  exit 0; `api-clients` typecheck/lint/test 3 passed.
- `ruff check` + `ruff format --check` clean on the three changed packages; `mypy --strict src`
  clean in all three; `npx openspec validate add-archetype-registry --strict` valid; Redocly lint
  0 errors; AsyncAPI validate 0 errors (1 info: latest-version suggestion).
- Traceability matrix re-checked on the refreshed report: 119/119 scenario rows tagged PASS
  (35/35/49) + 5/5 review-focus rows; all 236 unique / 308 total test-name references resolve to
  `def test_…` in the mapped files.
- Implementation digest verified equal to the assigned digest before and after the review and
  after the synth; the two untracked tsc artifacts my `npm run build` created were removed
  (RC-6) and the digest returned to `aee2fc8c…`.

**Pending (human-gated, not part of this stage):** no dev deploy or smoke run was executed
(tasks 10.1/10.2 are the runbook and script; the deploy/smoke themselves require human approval
per AGENTS.md §4.4 and the change's `stages.deploy = false`). The smoke script was verified
offline only. The runbook's synth gate was executed offline during this review (exit 0, no
deploy). Residual risks carry forward (threat-model R-1..R-10, incl. VS-ADV-1/2; RC-5 demo
status note still stale because docs were not changed).

---

## Focus-area verification (whole change)

### 1. Correctness against the specs and design (32 requirements / 119 scenarios)

- **service-catalog registry (14/49):** `archetypes.py` / `modifiers.py` implement create/read/
  list/patch only; the router registers no `DELETE`/`PUT` on `/archetype[/{id}]` or
  `/modifier[/{id}]` and `GET`-only `/archetypeResolution` (TMF 404 otherwise). Fail-closed Cedar
  `manageArchetypeRegistry` (`ArchetypeRegistryResource`) precedes parse/load/validation; reads
  are authentication-only. Closed Pydantic payloads reject unknown/null/immutable keys by name;
  domain rules (empty/duplicate `allowedValues`, `minimum > maximum`, bounds) return 400.
  Retirement is `active → retired` only (reactivation 409, same-status no-op 200 without event);
  definitions remain readable; retirement writes one `lifecycleTransition` audit row + one
  outbox event atomically; content edits/rejections write none. Error reasons match design ›
  Error model.
- **Guards and fail-closed edges (S3/S7/S8/S9):** the all-environment active-specification read
  (`archetype=<code>` for an archetype, `None` for a modifier; no environment filter;
  `lifecycleStatus=active`) runs outside the OCC-retried write transaction and only on guarded
  fields/retirement/value-domain edits; content-only edits skip it. Any failure (timeout, 5xx,
  401/403, redirect, malformed, oversize, missing/inconsistent `X-Total-Count`, page cap,
  deadline) → fixed 503 naming product-catalog, nothing stored/audited/published. Candidate-vs-
  declaration evaluation reuses the same rules/messages as product-catalog and names the
  specification version. Local guards cover modifier retirement vs active archetype (409 naming
  the archetype) and enumerated `allowedValues` edits vs active archetype variant conditions
  (F-3).
- **Governance/F-1:** every archetype/modifier write transaction upserts the
  `service_catalog_registry_guard` (`archetype-registry`) row first and re-loads/re-validates
  inside the retried body; `PatternService.update` retirement upserts the same guard row and
  adds the archetype referrer check (base then variant join, any status, 409 naming the
  archetype). `UNIQUE(code)` → 409; OCC exhaustion → 503 with no outbox row. Concurrency suite
  (13 tests) covers (a)–(f) incl. the guard-suppression mutation check.
- **Product-catalog declaration (8/35):** code pattern validated before any registry call (RF4);
  ≤ 2 GETs (active modifiers fetched only for an active archetype); pure
  `domain.validate_declaration`; normalised storage + audit in the same transaction. Patch merges
  the effective declaration wholesale, rejects active/retired edits 409 before any peer call, and
  revalidates the candidate or (transition without a declaration change) the stored declaration
  with `StaleDeclaration` mapping. Collection filter on the typed `archetype_code` column;
  `fields=` exposes `archetype`/`modifiers`. Approval copies verbatim with no registry read
  (VS-ADV-1); rollback revalidates the restored declaration after the state guards (stale 409
  naming the item; peer failure 503; unchanged, no event/audit). Legacy rows read as
  `archetype: None`/empty `modifiers`; guards ignore declaration-less rows (RF5).
- **Fulfillment patterns (10/35):** rules 4a–4g in order (published pattern, single named PONR
  step, milestone equality with override inheritance, active applicable modifiers, non-empty
  applicable/enumerated/allowed variant conditions, pairwise disjointness (overlap iff every
  shared modifier carries the same value), reservation of base+variant patterns across active
  archetypes); pattern-retirement guard extended to archetypes (active or retired, base or
  variant). Seed catalogue matches design › Seed catalogue exactly (six archetype codes/names/
  milestones/applicable sets, eight modifiers with exact domains, seven published seed patterns
  versions 2..8 with dry-run rows and named PONR steps, construction variant `buildRequired=yes`
  → `Construction complete`), final-state `ON CONFLICT DO NOTHING`, no outbox/audit rows.
  Resolution is read-only: 400 missing/empty, 404 malformed/unknown naming the version, 409
  `StaleDeclaration`, 409 `StateConflict` for retired archetype/invalid pattern content,
  deterministic variant match, PONR `stepId` derived from the pattern's single named `ponr=true`
  step.
- **Declaration message parity:** service-catalog `declaration_problem` and product-catalog
  `validate_declaration` produce the same strings (missing/unknown/retired archetype, required/
  non-applicable/duplicate modifier, disallowed value, invalid/out-of-range bounds).

### 2. Contracts and TMF630 conventions

- Semantic diff vs base: no removed path, operation, schema, response, channel or message on the
  two OpenAPI files or the service-catalog AsyncAPI; additive versions 1.2.0 / 1.2.0 / 1.1.0.
  Resources carry `id`/`href`/`@type`; collections carry `X-Total-Count` (filtered total) /
  `X-Result-Count`, `offset`/`limit` 1..1000, `fields=` (top-level allow-list, required members
  kept), `status`/`code` exact filters; PATCH uses `application/merge-patch+json`; TMF `Error`
  bodies; `Location` on create.
- Events are CloudEvents 1.0 (`galaxy.service-catalog.ArchetypeStateChangeEvent` /
  `ModifierStateChangeEvent`, source `urn:galaxy:service-catalog`, subject = definition id,
  `correlationid`, no `orderid`, `id = data.eventId`, payload id/code/name?/status), written via
  the delivered same-transaction `OutboxWriter` with `assert_no_secrets`; publish failures
  absorbed (`PublishFailures` metric); sweeper recovers.
- Generated TS clients are not hand-edited: `openapi-typescript` fresh output is byte-identical
  to `packages/api-clients/src/generated/{service-catalog,product-catalog}.ts`.

### 3. Project standards (AGENTS.md §2, §8)

- Component ownership intact (registry in service-catalog, declaration in product-catalog); no
  new component/stack/Lambda/API/queue/secret/DynamoDB table/VPC/NAT/hourly resource; no new
  dependency; no durable functions/callbacks/UI/agents/MCP in this change (design Non-Goals);
  no cross-component imports.
- DSQL: parameterized SQL / fixed literals only (AST security test; injection-shaped filters
  only in params), no f-string/format/concat SQL; `jsonb` decoded in memory, never
  filtered/indexed; `CREATE INDEX ASYNC`; one statement per migration (`0055`–`0066`,
  `0030`–`0033`); `text`+`CHECK`; no FK/`CREATE TYPE`/`TRUNCATE`; migration bundles mirrored
  byte-identically; audit CHECK drop name matches `0050`'s inline name; `0064` NOT VALID +
  `0065` async validate; `0032` backfill idempotent and parity-tested.
- Idempotency: creates require `Idempotency-Key`, replay returns the original, a failed command
  does not consume the key, different key + same code → 409; sync-REST-only registry commands
  follow the reference-data precedent (ADR-0021 decision 6). No new queue/DLQ; outbox/sweeper
  unchanged.
- Security: every route authenticated; Cedar fail-closed for mutations; SSM-sourced URL
  validated against the pinned `execute-api.us-east-2` host / exact v5 path / `https` / port 443
  or absent / no userinfo/query/fragment before use or cache; code patterns validated before URL
  construction and URL-encoded; 1 MiB caps, no redirects, header CR/LF/NUL sanitisation, token
  never logged/echoed (`from None`); no secrets introduced (the SSM parameter is a non-secret
  `String`; one exact-ARN `ssm:GetParameter` on product-catalog; no `PutParameter` in the
  changed stacks; verified in the synth templates).
- Handlers stay thin (parse/authz → pure domain/validation → one `db.transaction` →
  post-commit publish); SQL isolated in the repositories; correlation/traceparent forwarded;
  logs carry failure class/status only; audit carries verified actor, correlation id, `dev`
  environment and prior/new values. No dead code/prints/TODOs in the new modules.

### 4. Tests

- Assertions are observable-behaviour based (status, TMF reason/message naming the offender,
  stored/unchanged state, audit/outbox/event counts and envelope shape, headers). Error paths
  are covered by the 400/401/403/404/409/503 matrices, the 50-test fail-closed matrix, the
  F-3 handler test, SQL AST/parameterization tests and redirect/page-cap/deadline pins.
  Deterministic (scripted connections/clock, zero-delay OCC backoff), no new `skip`/`xfail`.
  Traceability re-checked (119 scenarios + 5 RF rows mapped to existing test definitions).
  See RC-4 for the documented combined-invocation caveat.

### 5. Performance and cost

- Guard collection read capped at 10 pages × 100 under a shared 3 s deadline and requires
  exhaustion; pages/arrays bounded; writes touch only the definition rows plus the tiny guard
  row; no new always-on resource; `jsonb` never indexed. Carried advisory RC-1: `list_archetypes`
  loads variants per item (N+1, negligible at 6 archetypes).

---

## Findings

No blocker or major findings. All items below are **advisory** (minor/nit) with non-actionable
board messages; none requires a code change for PASS.

| id | Severity | Advisory finding | file:line | Owner | Board |
|---|---|---|---|---|---|
| RC-1 (carried) | minor (advisory) | `registry_repository.list_archetypes` loads each page item's variants with a separate `_SELECT_VARIANTS` query (N+1: count + page + one query per archetype). Bounded/negligible today (6 seeded archetypes); optional follow-up to batch the page's variant rows. | `services/service-catalog/src/service_catalog/registry_repository.py:305-313` (loop `:309-313` → `_load_variants` `:231-235`) | backend-developer | m-3928 |
| RC-2 (carried) | nit (advisory) | Correlation-id fallback differs on the two service-catalog guard reads: `archetypes._fetch_active_specs` uses `_correlation_id()` (fallback new id), `modifiers._fetch_active_specs` passes `web.correlation_id()` (may be `None`, omitting `X-Correlation-Id`). Production always has a correlation context; align for consistency. | `services/service-catalog/src/service_catalog/modifiers.py:542-557` vs `archetypes.py:328-340` | backend-developer | m-3930 |
| RC-3 (carried) | nit (advisory) | `archetypes.create_archetype` catches `psycopg.errors.UniqueViolation` although `registry_repository.insert_archetype` already maps it to a TMF 409; the outer catch is unreachable dead code (message omits the existing id). | `services/service-catalog/src/service_catalog/archetypes.py:655-661`; `registry_repository.py:335-356` | backend-developer | m-3932 |
| RC-4 (carried) | nit (advisory, documented in test report) | Combined `services/product-catalog` + `packages/py-common` one-process pytest run fails the unchanged `test_correlation_inherited_and_echoed` (Powertools logger/capsys binding); per-package suites pass and `--capture=tee-sys` passes. Now recorded in test-report Notes on invocation. | `packages/py-common/tests/test_common_handler.py:181-200`; `test-report.md` notes | test-engineer | m-3929 |
| RC-5 (carried) | nit (advisory) | `docs/demo/add-archetype-registry.md` status note still says contract/integration suites (tasks 8.1–8.4) "land in the later pipeline stages" (they are present now); not changed in the task-10.x delta. | `docs/demo/add-archetype-registry.md:19-24` | tech-writer | m-3931 |
| RC-6 | minor (advisory) | The release runbook §2 gate includes `npm run build -w @galaxy/infra`; tsconfig has no `outDir`/`noEmit`, so the command emits 132 untracked `.js`/`.d.ts` files into `infra/bin`, `infra/lib`, `infra/test` (not gitignored). Verified: immediately after `build`, `npm run lint -w @galaxy/infra` fails on the emitted JS (`@typescript-eslint/no-require-imports`), so a second gate run / `npm run infra:check` fails at lint, and the untracked files would change the implementation digest if the gate runs in this checkout. Suggest replacing `build` with the `typecheck` (tsc --noEmit) in the gate, or passing `--noEmit`/`--outDir`, or documenting cleanup/gitignore. I removed the 132 emitted artifacts after verifying (digest restored to `aee2fc8c…`). | `docs/runbooks/archetype-registry-release.md:45-51`; `infra/tsconfig.json` | devops-engineer | m-3980 |
| RC-7 | minor (advisory) | `scripts/smoke_archetype_registry.py` sends the admin/serviceDesigner/catalogManager bearer tokens to `ApiEndpoint` URLs read from `infra/cdk-outputs.dev.json` without the `https` + `*.execute-api.us-east-2.amazonaws.com` host allowlist that the delivered `scripts/smoke-catalog-promotion.py` enforces (TM-03 URL guard). Outputs are locally trusted, so low risk; mirroring the guard is cheap defense-in-depth and consistent. | `scripts/smoke_archetype_registry.py:350-364` (and `http` `:246-267`); precedent `scripts/smoke-catalog-promotion.py:256-262` | devops-engineer | m-3981 |
| RC-8 | nit (advisory) | `create_role_user` calls `cognito.admin_create_user` without `MessageAction="SUPPRESS"` (seed custom resource and `smoke-catalog-promotion.py` pass `SUPPRESS`); throwaway users carry an inert `@galaxy-dev.example` email. Adding `SUPPRESS` avoids an invite-email/delivery dependency and matches the delivered precedents (the dev integration helper also omits it, so this is a consistency nit). | `scripts/smoke_archetype_registry.py:300-320`; precedent `infra/lambda/seed/src/galaxy_seed/seed.py:349-356`, `scripts/smoke-catalog-promotion.py:295-302` | devops-engineer | m-3978 |
| RC-9 | nit (advisory) | Smoke teardown deletes only the draft product specification and throwaway Cognito users; each run leaves the created active CFS, published pattern, dry-run record and retired archetype in dev (published patterns cannot be deleted, archetypes are retire-never-delete; R-9 pattern accumulation). Unique per-run names keep reruns safe; note the accumulation/cleanup in the runbook cleanup section or script output. | `scripts/smoke_archetype_registry.py:924-938`; `docs/runbooks/archetype-registry-release.md:352-379` | devops-engineer | m-3979 |
| RC-10 | nit (advisory) | `scripts/smoke_archetype_registry.py` is not ruff-clean/format-clean: `EXE001` (shebang present, file not executable), two `S110` try/except/pass, and `ruff format --check` would reformat. `scripts/` is not in the repo lint gate today (existing scripts have 44 ruff findings), so advisory only; fix if scripts/ later joins the gate. | `scripts/smoke_archetype_registry.py:1`, `:323-328`, `:927-934` | devops-engineer | m-3977 |

Carried advisories RC-1..RC-5 remain unchanged from the prior review (their board messages
m-3928, m-3930, m-3932, m-3929, m-3931 are the existing non-actionable posts); the new advisory
messages are m-3980 (RC-6), m-3981 (RC-7), m-3978 (RC-8), m-3979 (RC-9) and m-3977 (RC-10).

---

## Verified-acceptable observations (not findings)

- **Accepted residuals (threat-model R-1..R-10) remain as designed and pinned:** cross-database
  guard-vs-activation write skew (R-1), auth-only reads (R-2), VS-ADV-1 legacy declaration-less
  rows + approval verbatim copy (R-3), VS-ADV-2 retired-archetype pattern reuse (R-4), M2M
  resolution audience fail-closed (R-5), future agent/MCP obligations (R-6), audit
  `environment='dev'` (R-7), retired-definition content editability (R-8), pattern accumulation
  (R-9), single guard-row hot-row trade-off (R-10). No exemption was used to lower a finding.
- **Legacy declaration-less rows vs the required `archetype`/`modifiers` in the OpenAPI
  `ProductSpecification` schema:** reads omit the keys (documented VS-ADV-1 residual; `0032`
  backfills every deterministic seed row). Accepted design, not new drift.
- **Smoke script leaves rows by architecture:** the created active CFS/published pattern/retired
  archetype cannot be deleted via the API (RC-9); the script's random per-run names keep re-runs
  safe and it cleans up the draft spec and throwaway users.
- **Smoke full run not executed:** the script was verified offline (compile, `--list-checks`,
  static scan, request-shape review against contracts/handlers); the run itself is human-gated
  after the approved dev deploy. No deployment or AWS mutation was run. `cdk synth` was run
  offline (gitignored `cdk.out`, exit 0, 28 stacks, no nag findings).
- **`npm run build` artifact cleanup:** the 132 untracked `.js`/`.d.ts` files emitted by my
  build run were removed; `git status` shows no new untracked artifacts outside the two task-10.x
  files (plus the earlier change files) and the implementation digest is back to `aee2fc8c…`.
- **Combined pytest capture artifact (RC-4):** pre-existing/unrelated to changed files; all
  configured per-package suites pass.

---

## What was done well

- The registry invariants are enforced where they belong (pure validation shared between
  save-time and guard evaluation, one OCC-retried write transaction with the guard row first,
  fail-closed peer reads outside the retry loop), with a mutation check proving the guard row.
- The reverse catalog edge is genuinely fail-closed (allowlist-validated SSM URL, complete
  collection or 503, fixed 503 mapping with no upstream leak); the operator smoke script mirrors
  the same contract shapes and role matrix, and the release runbook's assertions were all
  reproducible from the synthesized templates.
- Contracts stayed additive and generated clients were regenerated; message parity between the
  catalogs avoids accept-vs-reject divergence.
- Traceability is thorough (119/119 scenarios + 5 RF rows to named passing tests, independently
  re-checked; 50 fail-closed + 28 security tests; counts and coverage reproduce exactly), and the
  refreshed test report records the digest/run, invariants, residual risks and the RC-4 caveat.

---

## Checks (performed fresh in this checkout)

| Check | Result |
|---|---|
| `evidence digest add-archetype-registry` before review, after review and after synth → `aee2fc8c…9d0fa` (equals assigned digest) | PASS |
| `uv run pytest services/service-catalog -q --cov=service_catalog --cov-fail-under=80` (1228 passed, 96%) | PASS |
| `uv run pytest services/product-catalog -q --cov=product_catalog --cov-fail-under=80` (572 passed, 93%) | PASS |
| `uv run pytest packages/py-common -q --cov=galaxy_common --cov-fail-under=80` (439 passed, 94%) | PASS |
| `uv run pytest tests/integration/test_archetype_registry_local.py tests/integration/test_archetype_registry_fail_closed_local.py -q` (71 passed) | PASS |
| `uv run pytest tests/security/test_archetype_registry_security.py tests/security/test_service_catalog_security.py -q` (51 passed) | PASS |
| `uv run pytest tests/contract -q` (17 passed, 27 skipped — Schemathesis importorskip) | PASS |
| `uv run --with schemathesis pytest tests/contract/{test_product_catalog_contract,test_service_catalog_contract,test_service_catalog_dsl_contract}.py -q` (358 passed) | PASS |
| `uv run pytest .../test_service_catalog_dev.py .../test_product_catalog_dev.py --collect-only -q` (15 collected) | PASS |
| `npm run test -w @galaxy/infra` (32 suites / 653 tests passed) | PASS |
| `npm run build -w @galaxy/infra` (exit 0; emits 132 untracked `.js`/`.d.ts` → RC-6; artifacts removed, digest unchanged) | PASS (with RC-6) |
| `npm run typecheck -w @galaxy/infra`; `npm run lint -w @galaxy/infra` (clean checkout after artifact removal) | PASS |
| `AWS_PROFILE=aws-toolkit npm run synth -w @galaxy/infra` (exit 0, 28 stacks, no cdk-nag findings; templates match runbook assertion table) | PASS |
| Migration lambda suites: `uv run pytest` in `infra/lambda/service-catalog-migrations` and `infra/lambda/product-catalog-migrations` (16 + 16 passed) | PASS |
| `python3 -m py_compile scripts/smoke_archetype_registry.py` (OK); `python3 scripts/smoke_archetype_registry.py --list-checks` (12 checks C01–C12, exit 0) | PASS |
| Static scan: no automated test references the smoke script; no hard-coded endpoint/secret/host literals (endpoints/outputs from `infra/cdk-outputs.dev.json`/Secrets Manager at run time) | PASS |
| Runbook assertions checked against synthesized templates: SC 6 policies + exact permit + 1 SSM `String` param + 8 Lambdas/1 API/0 SQS/secret/DDB; PC 5 policies + 1 exact-ARN `ssm:GetParameter` + env var + 0 SSM param; ID 10 policies + schema action; no `ssm:` grant on SC/ID; tags `project=galaxy`/`env=dev`/`component=service-catalog` | PASS |
| `uv run ruff check` + `uv run ruff format --check` on the three changed packages (clean); `mypy --strict src` in all three (no issues) | PASS |
| `npx openspec validate add-archetype-registry --strict` → valid | PASS |
| `npx --yes @redocly/cli lint contracts/openapi/{service-catalog,product-catalog}.yaml` → 0 errors; `npx --yes @asyncapi/cli validate contracts/asyncapi/service-catalog.yaml` → 0 errors (1 info: latest version) | PASS |
| `npm run typecheck/lint/test -w @galaxy/api-clients` (3 passed); generated clients byte-identical to fresh `openapi-typescript` output | PASS |
| Traceability re-check on refreshed report: 119 scenario rows PASS (0 non-PASS) + 5 RF rows; 236 unique refs all resolve to test definitions | PASS |
| Contract semantic diff vs base: no removed paths/operations/schemas/responses/channels/messages | PASS |
| Dev deploy + smoke run (human-gated) | SKIP — requires human approval; not executed |
| `scripts/smoke_archetype_registry.py` ruff check/format (3 findings, 1 file to reformat; scripts/ not in repo lint gate) | Observation (RC-10) |
