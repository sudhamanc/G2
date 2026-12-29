# Code review: add-archetype-registry

Verdict: **PASS** (no blocker or major findings; ten advisory minor/nit items — RC-1..RC-5 carried from the first review, RC-6..RC-10 carried from the task-10.x re-review; none blocking)
Reviewer: code-reviewer · 2026-12-28 · run `72d8480b-ea5c-4145-b3be-9142ce8d26cf` · attempt 1
Change: `add-archetype-registry` · branch `change/add-archetype-registry` · merged HEAD/base `03f81517` (feature commit `9ef50409`, merge of `main` `03f81517`)
Implementation digest (verified before and after review): `239ed07ec64f545f6d3736d3e5e801d9467929389ee3cda84ad72cfd6fc5cc4d`
Test receipt: `testRun 14530967-7c64-4019-bd97-c0abc9bb6e2b:1` · validation run `d77ae105-c8c5-4f1f-adc3-ec3e51de9de1:1`
Spec/source digests: `1e53d9534099d2670709a02e26a4ae016a181d349d85b15e59e2ec6b83db6414` / `9c1750dbd85f7c85b63fe9030b0c159ee837dfa2c64d9653ab8edaff7782a676`
Review chain: `e20aabd9…` (run `ff9d87b7…`, PASS) → `aee2fc8c…` (run `6a842154…`, PASS, tasks 10.1/10.2) → `239ed07e…` (this review, merged tree).

## Summary

The change remains delivered as designed on the merged digest; the verdict is unchanged from the prior
two reviews. The merge introduced **no feature-file change**: the feature commit `9ef50409` has no
path overlap with main's perf commit `3d768a93` or the roadmap/factory commits, and `git diff
9ef50409..03f81517` over all feature-owned paths (services, packages, contracts, infra, docs, ADRs,
tests, the task-10.x files) is empty. The merged delta is main's `perf: speed up build, deploy and
runtime` plus roadmap `Writes`/factory records; I reviewed its interactions with this change and
re-ran every gate on the merged tree.

**Merged delta reviewed (no finding):**
- **Shared test harnesses used by this change** — `services/service-catalog/tests/conftest.py` and
  `services/product-catalog/tests/conftest.py` now use a session-scoped moto backend with per-test
  table recreation; `services/service-catalog/tests/test_concurrency.py` uses the same fixture;
  `tests/service_catalog/sc_harness.py` now translates `CREATE [UNIQUE] INDEX ASYNC` to a plain
  synchronous index (previously skipped) and skips `ALTER TABLE ASYNC ... VALIDATE` instead; the
  `test_sc_concurrency.py` mutation check was adjusted for main's env-qualified rule-head SQL.
  These are test-harness improvements; the feature's unit/contract/integration/security suites all
  pass unchanged on the merged tree, and the registry's `UNIQUE(code)` / async-index constraints are
  now exercised by the shared harness too.
- **Build/test tooling** — `scripts/workspace-tasks.mjs` parallelizes workspaces with a bounded
  pool, uses `uv run --frozen` and adds `infra/lambda/` Python workspaces, passes
  `-p no:cacheprovider` to pytest; `tests/run_all_pytest.py` runs package suites in a bounded
  thread pool; `infra/eslint.config.mjs`/`jest.config.js` exclude build/venv output;
  `infra/tsconfig.json` adds `isolatedModules: true` (still no `outDir`/`noEmit` — see RC-6);
  `infra/cdk.json` runs `node --import tsx bin/galaxy.ts`; `infra/lib/constructs/galaxy-python-function.ts`
  bundling changed (synth and the 653 infra tests pass); `scripts/merge-cdk-outputs.mjs` is now
  async with bounded concurrency and still writes the same stack→outputs map; `scripts/smoke-test.mjs`
  runs its 401 probes concurrently and keeps the TM-03 URL guard. These are main's accepted changes;
  nothing regressed for this change (verified by the fresh gates below).
- **Outside this change's surfaces** — notifications, product-ordering, integration-hub and
  simulator perf changes are in the merged digest but do not touch the two catalogs' runtime,
  contracts or migrations; the feature's suites and the full infra suite are green.

**Delta re-verification on the merged tree (fresh, all green; details in Checks):**
- feature commit `9ef50409` content unchanged; task-10.x files (`docs/runbooks/archetype-registry-release.md`,
  `scripts/smoke_archetype_registry.py`) are committed and unchanged; refreshed test report matches
  the merged digest/run (`239ed07e…`, `03f81517`, `2026-12-28T21:05Z`), matrix 119/119 + 5 RF.
- Unit suites/coverage: service-catalog 1228 (96%), product-catalog 572 (93%), py-common 439 (94%)
  — identical counts to the refreshed report (timings lower with main's session-scoped moto: 11.8 s
  / 2.8 s / 11.5 s here vs the report's 9.3/2.1/7.7 s).
- Contract: bare 17 passed / 27 skipped; with Schemathesis 358 passed (91.0 s here vs 96.9 s report).
- Integration 71 (21 + 50 fail-closed); security 51 (28 + 23); dev collect 15; migration lambdas
  16 + 16; infra full suite 32 suites / 653 tests (9.9 s).
- Infra: typecheck pass, lint pass, `npx tsc --outDir <temp>` compile exit 0 (equivalent emission
  check; see RC-6 for why `npm run build` was not run in-repo this pass), `AWS_PROFILE=aws-toolkit
  npm run synth -w @galaxy/infra` exit 0, 28 stacks, no cdk-nag findings; synthesized templates
  re-verified against the runbook assertion table (SC 6 policies + exact permit + 1 SSM `String`
  parameter with tags + 8 Lambdas/1 API/0 SQS/secret/DDB; PC 5 policies + one exact-ARN
  `ssm:GetParameter` + env var + 0 SSM parameter; ID 10 policies + schema action; no `ssm:` role
  reference on SC/ID).
- Smoke offline checks: `py_compile` OK; `--list-checks` prints C01–C12, exit 0; no automated test
  references it. `openspec validate --strict` valid; Redocly 0 errors; AsyncAPI 0 errors (1 info);
  api-clients typecheck/lint/test (3 passed); generated clients byte-identical to fresh
  `openapi-typescript` output; `ruff check`/`ruff format --check` clean and `mypy --strict src`
  clean in the three packages.
- Traceability re-checked on the refreshed report: 119/119 scenario rows tagged PASS (35/35/49) +
  5/5 review-focus rows; all 236 unique / 308 total test-name references resolve to `def test_…`.
- **RC-6 confirmed on the merged tree:** `infra/bin`, `infra/lib`, `infra/test` contain **0**
  untracked `.js`/`.d.ts` artifacts (confirmed after synth and after the temp-outDir compile);
  `infra/tsconfig.json` still only adds `isolatedModules` (no `outDir`/`noEmit`), so the runbook's
  `npm run build -w @galaxy/infra` would still emit the 132 artifacts and remain advisory RC-6.

**Pending (human-gated, not part of this stage):** no dev deploy or smoke run was executed
(`stages.deploy = false`; AGENTS.md §4.4). The deploy/smoke remain human operator steps; the
runbook's offline synth gate was re-verified. Residual risks carry forward (threat-model R-1..R-10,
incl. VS-ADV-1/2). RC-5's stale demo status note was not changed by the merge.

---

## Focus-area verification (whole change)

### 1. Correctness against the specs and design (32 requirements / 119 scenarios)

- **service-catalog registry (14/49):** `archetypes.py`/`modifiers.py` implement create/read/list/
  patch only; the router registers no `DELETE`/`PUT` on `/archetype[/{id}]` or `/modifier[/{id}]`
  and `GET`-only `/archetypeResolution` (TMF 404 otherwise). Fail-closed Cedar
  `manageArchetypeRegistry` (`ArchetypeRegistryResource`) precedes parse/load/validation; reads
  are authentication-only. Closed Pydantic payloads reject unknown/null/immutable keys by name;
  domain rules (`allowedValues` empty/duplicate, `minimum > maximum`, bounds) return 400.
  Retirement is `active → retired` only (reactivation 409, same-status no-op 200 without event);
  definitions remain readable; retirement writes one `lifecycleTransition` audit row + one outbox
  event atomically; content edits/rejections write none. Error reasons match design › Error model.
- **Guards and fail-closed edges (S3/S7/S8/S9):** the all-environment active-specification read
  (`archetype=<code>` for an archetype, `None` for a modifier; no environment filter;
  `lifecycleStatus=active`) runs outside the OCC-retried write transaction and only on guarded
  fields/retirement/value-domain edits; content-only edits skip it. Any failure → fixed 503 naming
  product-catalog, nothing stored/audited/published. Candidate-vs-declaration evaluation reuses
  the same rules/messages as product-catalog and names the specification version. Local guards
  cover modifier retirement vs active archetype and enumerated `allowedValues` edits vs active
  archetype variant conditions (F-3).
- **Governance/F-1:** every archetype/modifier write transaction upserts the
  `service_catalog_registry_guard` (`archetype-registry`) row first and re-loads/re-validates
  inside the retried body; `PatternService.update` retirement upserts the same guard row and adds
  the archetype referrer check (base then variant join, any status, 409 naming the archetype).
  `UNIQUE(code)` → 409; OCC exhaustion → 503 with no outbox row. Concurrency suite (13 tests)
  covers (a)–(f) incl. the guard-suppression mutation check.
- **Product-catalog declaration (8/35):** code pattern validated before any registry call (RF4);
  ≤ 2 GETs (active modifiers fetched only for an active archetype); pure
  `domain.validate_declaration`; normalised storage + audit in the same transaction. Patch
  merges the effective declaration wholesale, rejects active/retired edits 409 before any peer
  call, and revalidates the candidate or (transition without declaration change) the stored
  declaration with `StaleDeclaration` mapping. Collection filter on typed `archetype_code`;
  `fields=` exposes `archetype`/`modifiers`. Approval copies verbatim with no registry read
  (VS-ADV-1); rollback revalidates the restored declaration after the state guards (stale 409
  naming the item; peer failure 503; unchanged, no event/audit). Legacy rows read as
  `archetype: None`/empty `modifiers`; guards ignore declaration-less rows (RF5).
- **Fulfillment patterns (10/35):** rules 4a–4g in order (published pattern, single named PONR
  step, milestone equality with override inheritance, active applicable modifiers, non-empty
  applicable/enumerated/allowed variant conditions, pairwise disjointness, reservation of
  base+variant patterns across active archetypes); pattern-retirement guard extended to
  archetypes (active or retired, base or variant). Seed catalogue matches design › Seed catalogue
  exactly (six archetypes, eight modifiers, seven published seed patterns versions 2..8 with
  dry-run rows and named PONR steps, construction variant `buildRequired=yes` →
  `Construction complete`), final-state `ON CONFLICT DO NOTHING`, no outbox/audit rows.
  Resolution is read-only: 400 missing/empty, 404 malformed/unknown naming the version, 409
  `StaleDeclaration`, 409 `StateConflict` for retired archetype/invalid pattern content,
  deterministic variant match, PONR `stepId` derived from the single named `ponr=true` step.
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
- Generated TS clients are not hand-edited: fresh `openapi-typescript` output diffed byte-identical
  to `packages/api-clients/src/generated/{service-catalog,product-catalog}.ts` on the merged tree.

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
  never logged/echoed (`from None`); no secrets introduced (non-secret SSM `String`; one
  exact-ARN `ssm:GetParameter` on product-catalog; no `PutParameter` in the changed stacks;
  re-verified in the merged synth templates).
- Handlers stay thin (parse/authz → pure domain/validation → one `db.transaction` →
  post-commit publish); SQL isolated in repositories; correlation/traceparent forwarded; logs
  carry failure class/status only; audit carries verified actor, correlation id, `dev`
  environment and prior/new values. No dead code/prints/TODOs in the new modules.

### 4. Tests

- Assertions are observable-behaviour based (status, TMF reason/message naming the offender,
  stored/unchanged state, audit/outbox/event counts and envelope shape, headers). Error paths are
  covered by the 400/401/403/404/409/503 matrices, the 50-test fail-closed matrix, the F-3
  handler test, SQL AST/parameterization tests and redirect/page-cap/deadline pins. Deterministic
  (scripted connections/clock, zero-delay OCC backoff), no new `skip`/`xfail`. Traceability
  re-checked (119 scenarios + 5 RF rows mapped to existing test definitions). Main's session-moto
  fixture remains isolated per test (table recreated each test); all suites pass on the merged tree.

### 5. Performance and cost

- Guard collection read capped at 10 pages × 100 under a shared 3 s deadline and requires
  exhaustion; pages/arrays bounded; writes touch only the definition rows plus the tiny guard
  row; no new always-on resource; `jsonb` never indexed. Carried advisory RC-1: `list_archetypes`
  loads variants per item (N+1, negligible at 6 archetypes). Main's perf changes lower the
  test/build runtime without altering runtime resource budgets.

---

## Findings

No blocker or major findings. All items below are **advisory** (minor/nit) with non-actionable
board messages (posted in the earlier review cycles; unchanged by the merge, since feature files
are untouched). None requires a code change for PASS.

| id | Severity | Advisory finding | file:line | Owner | Board |
|---|---|---|---|---|---|
| RC-1 | minor (advisory) | `registry_repository.list_archetypes` loads each page item's variants with a separate `_SELECT_VARIANTS` query (N+1: count + page + one query per archetype). Bounded/negligible today (6 seeded archetypes); optional follow-up to batch the page's variant rows. | `services/service-catalog/src/service_catalog/registry_repository.py:305-313` (loop `:309-313` → `_load_variants` `:231-235`) | backend-developer | m-3928 |
| RC-2 | nit (advisory) | Correlation-id fallback differs on the two service-catalog guard reads: `archetypes._fetch_active_specs` uses `_correlation_id()` (fallback new id), `modifiers._fetch_active_specs` passes `web.correlation_id()` (may be `None`, omitting `X-Correlation-Id`). Production always has a correlation context; align for consistency. | `services/service-catalog/src/service_catalog/modifiers.py:542-557` vs `archetypes.py:328-340` | backend-developer | m-3930 |
| RC-3 | nit (advisory) | `archetypes.create_archetype` catches `psycopg.errors.UniqueViolation` although `registry_repository.insert_archetype` already maps it to a TMF 409; the outer catch is unreachable dead code (message omits the existing id). | `services/service-catalog/src/service_catalog/archetypes.py:655-661`; `registry_repository.py:335-356` | backend-developer | m-3932 |
| RC-4 | nit (advisory, documented) | Combined `services/product-catalog` + `packages/py-common` one-process pytest run trips the unchanged `test_correlation_inherited_and_echoed` (Powertools logger/capsys binding); per-package suites pass and `--capture=tee-sys` passes; documented in test-report Notes on invocation. | `packages/py-common/tests/test_common_handler.py:181-200`; `test-report.md` notes | test-engineer | m-3929 |
| RC-5 | nit (advisory) | `docs/demo/add-archetype-registry.md` status note still says contract/integration suites (tasks 8.1–8.4) "land in the later pipeline stages" (they are present now); not changed by the task-10.x delta or the merge. | `docs/demo/add-archetype-registry.md:19-24` | tech-writer | m-3931 |
| RC-6 | minor (advisory) | The release runbook §2 gate includes `npm run build -w @galaxy/infra`; `infra/tsconfig.json` still has no `outDir`/`noEmit` (the merge only added `isolatedModules`), so the command emits 132 untracked `.js`/`.d.ts` files into `infra/bin`, `infra/lib`, `infra/test` (not gitignored). Verified earlier: lint fails on the emitted JS and reruns/`npm run infra:check` fail at lint; the untracked files would change the implementation digest. **Confirmed on the merged tree:** 0 untracked tsc artifacts are present now; this pass did not re-run `npm run build` in-repo because removing the emitted files is refused by this session's shell deletion policy — compilation was verified via `npx tsc --outDir <temp>` (exit 0) instead. Suggest replacing `build` with `typecheck` in the gate, or passing `--noEmit`/`--outDir`, or documenting cleanup/gitignore. | `docs/runbooks/archetype-registry-release.md:45-51`; `infra/tsconfig.json` | devops-engineer | m-3980 |
| RC-7 | minor (advisory) | Smoke script sends the admin/serviceDesigner/catalogManager bearer tokens to `ApiEndpoint` URLs from `infra/cdk-outputs.dev.json` without the `https` + `*.execute-api.us-east-2.amazonaws.com` allowlist that `scripts/smoke-catalog-promotion.py` enforces (TM-03 guard). Low risk (locally trusted outputs); mirror the guard as defense-in-depth. | `scripts/smoke_archetype_registry.py:350-364`, `:246-267`; precedent `scripts/smoke-catalog-promotion.py:256-262` | devops-engineer | m-3981 |
| RC-8 | nit (advisory) | `create_role_user` omits `MessageAction="SUPPRESS"` on `admin_create_user` (seed and smoke-catalog-promotion pass `SUPPRESS`); throwaway users carry an inert `@galaxy-dev.example` email. Consistency nit. | `scripts/smoke_archetype_registry.py:300-320`; `infra/lambda/seed/src/galaxy_seed/seed.py:349-356` | devops-engineer | m-3978 |
| RC-9 | nit (advisory) | Smoke teardown deletes only the draft product specification and throwaway users; each run leaves the active CFS, published pattern, dry-run record and retired archetype in dev (retire-never-delete; R-9). Unique per-run names keep reruns safe; note accumulation/cleanup in runbook or output. | `scripts/smoke_archetype_registry.py:924-938`; `docs/runbooks/archetype-registry-release.md:352-379` | devops-engineer | m-3979 |
| RC-10 | nit (advisory) | Smoke script is not ruff-clean/format-clean (EXE001 shebang not executable, two S110 try/except/pass, `ruff format` would reformat); `scripts/` is not in the repo lint gate today. | `scripts/smoke_archetype_registry.py:1`, `:323-328`, `:927-934` | devops-engineer | m-3977 |

The advisory board messages (m-3928, m-3929, m-3930, m-3931, m-3932, m-3977, m-3978, m-3979,
m-3980, m-3981) are non-actionable and unchanged; the re-test thread m-4220 was acknowledged,
answered (m-4270) and marked fixed.

---

## Verified-acceptable observations (not findings)

- **Accepted residuals (threat-model R-1..R-10) remain as designed and pinned:** cross-database
  guard-vs-activation write skew (R-1), auth-only reads (R-2), VS-ADV-1 legacy declaration-less
  rows + approval verbatim copy (R-3), VS-ADV-2 retired-archetype pattern reuse (R-4), M2M
  resolution audience fail-closed (R-5), future agent/MCP obligations (R-6), audit
  `environment='dev'` (R-7), retired-definition content editability (R-8), pattern accumulation
  (R-9), single guard-row hot-row trade-off (R-10).
- **Legacy declaration-less rows vs the required `archetype`/`modifiers` in the OpenAPI
  `ProductSpecification` schema:** reads omit the keys (documented VS-ADV-1 residual; `0032`
  backfills every deterministic seed row). Accepted design, not new drift.
- **Merged delta from `main`:** no conflict-resolution changes inside feature files; shared
  harness/tooling improvements (session moto, SQLite async-index translation, parallel workspace
  runner, tsconfig `isolatedModules`, output-merge/smoke-test scripts) reviewed and validated by
  the fresh suites/synth; no new finding. The root workspace runner now includes `infra/lambda`
  Python workspaces; their 16+16 suites pass.
- **RC-6 cleanup note:** this pass's shell policy refused file deletion, so the `npm run build`
  + artifact-cleanup command was not executed; the merged tree currently has 0 untracked tsc
  artifacts, and equivalent compilation was verified to a temp `--outDir` (exit 0).
- **Smoke full run not executed:** verified offline (compile, `--list-checks`, static scan,
  request-shape review against contracts/handlers); deploy/smoke remain human-gated. No deployment
  or AWS mutation was run; `cdk synth` was run offline (gitignored `cdk.out`, exit 0, 28 stacks,
  no nag findings) and the digest stayed `239ed07e…`.
- **Combined pytest capture artifact (RC-4):** pre-existing/unrelated to changed files; all
  configured per-package suites pass.

---

## What was done well

- The registry invariants are enforced where they belong (pure validation shared between
  save-time and guard evaluation, one OCC-retried write transaction with the guard row first,
  fail-closed peer reads outside the retry loop), with a mutation check proving the guard row.
- The reverse catalog edge is genuinely fail-closed (allowlist-validated SSM URL, complete
  collection or 503, fixed 503 mapping with no upstream leak); the operator smoke script mirrors
  the contract shapes and role matrix, and the release runbook's assertions are reproducible from
  the synthesized templates.
- Contracts stayed additive and generated clients were regenerated; declaration message parity
  between the catalogs avoids accept-vs-reject divergence.
- Traceability is thorough (119/119 scenarios + 5 RF rows to named passing tests, independently
  re-checked; 50 fail-closed + 28 security tests), counts/coverage reproduce exactly on the merged
  tree, and the refreshed report records the merged digest, merge note and residual risks.

---

## Checks (performed fresh in this checkout on the merged tree)

| Check | Result |
|---|---|
| `evidence digest add-archetype-registry` before review, after review and after synth → `239ed07e…0cc4d` (equals assigned digest) | PASS |
| `uv run --frozen pytest services/service-catalog -q --cov=service_catalog --cov-fail-under=80` (1228 passed, 96%) | PASS |
| `uv run --frozen pytest services/product-catalog -q --cov=product_catalog --cov-fail-under=80` (572 passed, 93%) | PASS |
| `uv run --frozen pytest packages/py-common -q --cov=galaxy_common --cov-fail-under=80` (439 passed, 94%) | PASS |
| `uv run --frozen pytest tests/integration/test_archetype_registry_local.py tests/integration/test_archetype_registry_fail_closed_local.py -q` (71 passed) | PASS |
| `uv run --frozen pytest tests/security/test_archetype_registry_security.py tests/security/test_service_catalog_security.py -q` (51 passed) | PASS |
| `uv run --frozen pytest tests/contract -q` (17 passed, 27 skipped — Schemathesis importorskip) | PASS |
| `uv run --frozen --with schemathesis pytest tests/contract/{test_product_catalog_contract,test_service_catalog_contract,test_service_catalog_dsl_contract}.py -q` (358 passed) | PASS |
| `uv run --frozen pytest .../test_service_catalog_dev.py .../test_product_catalog_dev.py --collect-only -q` (15 collected) | PASS |
| Migration lambda suites: `uv run --frozen pytest` in `infra/lambda/{service,product}-catalog-migrations` (16 + 16 passed) | PASS |
| `npm run test -w @galaxy/infra` (32 suites / 653 tests passed) | PASS |
| `npm run typecheck -w @galaxy/infra`; `npm run lint -w @galaxy/infra` (clean checkout) | PASS |
| `npx tsc --outDir <temp>` from `infra/` (exit 0; repo kept clean of tsc artifacts) | PASS |
| `AWS_PROFILE=aws-toolkit npm run synth -w @galaxy/infra` (exit 0, 28 stacks, no cdk-nag findings; templates match runbook assertions) | PASS |
| `python3 -m py_compile scripts/smoke_archetype_registry.py` (OK); `python3 scripts/smoke_archetype_registry.py --list-checks` (C01–C12, exit 0); no automated test references it | PASS |
| `uv run --frozen ruff check` + `ruff format --check` on the three changed packages (clean); `mypy --strict src` in all three (no issues) | PASS |
| `npx openspec validate add-archetype-registry --strict` → valid | PASS |
| `npx --yes @redocly/cli lint contracts/openapi/{service-catalog,product-catalog}.yaml` → 0 errors; `npx --yes @asyncapi/cli validate contracts/asyncapi/service-catalog.yaml` → 0 errors (1 info: latest version) | PASS |
| `npm run typecheck/lint/test -w @galaxy/api-clients` (3 passed); generated clients byte-identical to fresh `openapi-typescript` output | PASS |
| Traceability re-check on refreshed merged report: 119 scenario rows PASS (0 non-PASS) + 5 RF rows; 236 unique refs all resolve to test definitions | PASS |
| Feature-merge integrity: `git diff 9ef50409..03f81517 -- <feature paths>` empty; no path overlap between feature commit and perf commit | PASS |
| `npm run build -w @galaxy/infra` (in-repo) | SKIP — not re-run this pass to avoid emitting 132 untracked tsc artifacts (deletion refused by session shell policy); equivalent compile verified via `npx tsc --outDir <temp>` exit 0 and `npm run typecheck`; RC-6 remains advisory |
| Dev deploy + smoke run (human-gated) | SKIP — requires human approval; not executed |
