# Code review: add-reference-data-management

Verdict: **PASS** (no blocker or major findings; eight advisory minor/nit findings — listed with owners, non-blocking)

Reviewed: 2026-12-26 · reviewer: code-reviewer · checkout `change/add-reference-data-management` at `a56c4409` + working tree
Implementation digest: `ca022b82d7816403997b666e15799fb0848b41e134fa0c62acb58d867daa3ce8`
(evidence digest computed before and after review — unchanged; matches the director digest)
Test receipt (testRun): `0b7511e2-faf7-49d0-ae11-9262b2b920d9:1` (test report validation receipt `5d3b8e17-1e39-423b-931d-9c0cc837aac4:1`)

Scope: the **whole** change — shared `py-common` catch-all validator/state machine, both catalog
`referenceData` registries and their RC-1…RC-6 fixes, router dispatch and events, migrations
0008–0010 / 0022–0024, OpenAPI/AsyncAPI contracts, generated `packages/api-clients`, the
`apps/studio` shell and shared reference-data screen, Cedar `manageReferenceData` policies
(task 5.1) and the platform-hygiene role rename `dbc59cc0`, `tasks.md`, `factory/test-report.md`
and the gated e2e spec.

## Summary

The change is a faithful build of the specs and LLD, and the RC fixes since the previous review are
sound. I independently re-ran every suite and gate the test report claims: unit suites 437 / 353 /
692, contract 242/242 (both catalogs), integration 17, Studio Vitest 22, api-clients 3, coverage
100% / 96% / 95% on the three reference-data modules, ruff/mypy/tsc/eslint/build/Redocly and
`openspec validate --strict` clean, and the Playwright e2e correctly reports 4 skipped (deploy-gated).
The six spec requirements on each catalog side are implemented as designed: TMF630 collection and
item behavior, closed payloads with pinned validation/detection order, fixed type sets, OM-CAT-19
catch-all rejection via one shared validator (F-1 normalization, comparison-only), case-sensitive
`UNIQUE (type, code)` arbitration (23505 → 409 naming the existing entry), retire-never-delete with a
guarded update and 409 reactivation, transactional outbox events (exactly one per accepted
create/retirement, zero on rejection, none on content edits), fail-closed Cedar role gating with
auth-only reads, and principal-scoped idempotent creation. The Studio screen uses the generated
clients, keeps tokens in memory, gates affordances from `cognito:groups` without making the UI the
enforcement point, and renders the server's TMF 400 message in the form banner.

No blocker or major finding. Eight advisory minor/nit items are recorded below (owners notified via
non-actionable board messages) and the test-stage and hygiene-pass review requests were answered.

## Independent verification (this checkout, fresh runs)

| Check | Result |
|---|---|
| `uv run pytest packages/py-common/tests -q` | 437 passed |
| `uv run pytest services/product-catalog/tests -q` | 353 passed |
| `uv run pytest services/service-catalog/tests -q` | 692 passed |
| `uv run pytest tests/integration/test_reference_data_local.py -q` | 17 passed |
| `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py tests/contract/test_service_catalog_contract.py -q` | 242 passed (~56s) |
| Reference-data suites with `--cov` (`galaxy_common.reference_data`, `product_catalog.reference_data`, `service_catalog.reference_data`) | 150 passed; coverage 100% / 96% / 95% |
| `npm run test -w @galaxy/studio` | 22 passed (2 files); stderr noise — see ADV-3 |
| `npm test -w @galaxy/api-clients` | 3 passed |
| `npm run typecheck / lint / build -w @galaxy/studio` | all clean |
| `uv run ruff check` + `ruff format --check` on changed modules/tests | clean |
| `uv run mypy --strict src` (run from each service directory) | clean (14 and 23 source files) |
| `npx openspec validate add-reference-data-management --strict` | valid |
| `npx @redocly/cli lint` on both catalog OpenAPI files | valid |
| `npm test --workspace infra -- --runTestsByPath` (four stack suites: product-catalog, service-catalog, inventory-sync, billing-bridge) | 133 passed |
| `npm run typecheck --workspace infra` + `lint --workspace infra` | clean |
| `npx playwright test tests/e2e/reference-data.spec.ts` | 4 tests listed, 4 skipped (deploy-gated) |
| `evidence digest add-reference-data-management` before/after | `ca022b82…daa3ce8` (unchanged) |

Test-run note: `mypy --strict` run from the repo root without each service's configuration reports
`import-untyped` on boto3/aurora_dsql_psycopg (missing stubs); run from `services/product-catalog` and
`services/service-catalog` as the services do, both are clean. The Powertools idempotency
`UserWarning` lines in Python suites are pre-existing across delivered idempotency tests (not
introduced here).

## Verdict on the claimed fixes (RC-1…RC-7) — all verified

- **RC-1 (m-1954, minor) — fixed.** `_LIST_ORDER_BY = " ORDER BY created_at, id"` in both modules
  (`services/product-catalog/src/product_catalog/reference_data.py:184`,
  `services/service-catalog/src/service_catalog/reference_data.py:178`). Both test fakes parse a
  multi-column ORDER BY and apply a stable multi-pass sort (least-significant key first). The new
  `test_list_paging_is_deterministic_when_created_at_ties` seeds an older row plus three tied-timestamp
  rows in reverse id order and asserts the id-sorted pages with no duplicates — this would fail under
  the old single-column order. The first fix-run RC-1 exemption (m-2911) was a blocked item (the two
  fakes were outside the declared write paths and were escalated CHANGES_REQUESTED), not an exemption
  of behavior; m-2926 then completed it. Root cause cited at line 184 holds.
- **RC-2 (m-1955, nit) — fixed.** Product-catalog module docstring (`reference_data.py:24-26`) now
  states the code's order: authorize → null values → immutable type/code → closed allow-list →
  catch-all name → load → status rules. Documentation-only exemption is valid.
- **RC-3 (m-1957, nit) — contract fix verified, closed.** Both contracts now pin detection order
  (product-catalog.yaml:819-827 and the service-catalog mirror): null → immutable (dedicated message,
  wins over generic unknown-key) → other unknown keys → catch-all name → lookup → status. Delivered
  code matches. Two leftovers (design.md fold, mixed-payload pin test) are advisory — ADV-6 / ADV-7.
- **RC-4 (m-1958, nit) — fixed, fail-safe.** `retire_entry` returns `int(result.rowcount)` with no
  optimistic default (product `reference_data.py:367-368`, service `reference_data.py:359-360`). A
  missing rowcount raises `AttributeError` inside `db.transaction`, which lets `conn.transaction()`
  roll back (verified in `galaxy_common.db.transaction`), so no state change and no outbox row. The
  raise-over-default-0 choice is sound (default 0 would have committed an UPDATE with no event).
  Tests in both suites pass. Root cause line holds.
- **RC-5 (m-1960, nit) — fixed.** Product-catalog `_correlation_id()` now falls back to
  `new_correlation_id()` (`reference_data.py:547-549`), matching service-catalog
  (`reference_data.py:508-509`); import present. Test exists and passes. Root cause line holds.
- **RC-6 (m-1961, nit) — fixed.** Both `create_entry` reloads raise
  `RuntimeError("reference data entry <id> not found after INSERT")` instead of returning `({}, row)`
  (product `reference_data.py:350-355`, service `reference_data.py:342-347`); raising rolls back the
  INSERT and outbox row. Tests exist and pass. Root cause line holds.
- **RC-7 (m-1962, nit) — fixed and closed.** `tests/e2e/reference-data.spec.ts` resolves rows via
  `resolveEntryId(page, type, code)` from the additive `reference-data-code-{code}` hook narrowed by
  the Type cell (`td[data-testid^="reference-data-col-type-"]`, matching ui-kit `DataTable`'s
  `${cellTestId}-${rowKey}` pattern with `rowKey = id`), asserts exactly one
  `tr[data-testid^="reference-data-row-"]`, then uses id-keyed `reference-data-row-{id}`,
  `reference-data-status-{id}`, `reference-data-retire-{id}` per design › UI. The nothing-created
  assertion targets the code hook count. Verified against the delivered screen and `packages/ui-kit`.
  Playwright confirms 4 skipped (deploy-gated).

## Incremental reviews answered on the board

- **m-2992 (test re-run review-request, test-engineer) — answered.** Re-ran every stated suite and
  gate; numbers match the report. DEF-2's rewritten paging assertions are spec-level and neither
  over- nor under-constrained (first page asserts filtered `X-Total-Count=2` and `X-Result-Count=1`;
  pages are disjoint and cover V1/V2; repeated page-0 returns the same entry). e2e testid alignment
  matches the delivered components. OS-4 ruff-format line is pre-existing at HEAD and untouched. No
  test-report defect.
- **m-2470 (platform-hygiene pass, commit `dbc59cc0`, devops-engineer) — PASS.** The only functional
  delta is the six Cedar statement strings across four stacks, all now gating on camelCase
  `orderOperations`; the diff is symmetric 31+/31− and the rest is comments/prose. A grep of every
  `roles.contains(...)` statement in `infra/lib` shows only camelCase Cognito group names and no
  statement carries `order-operations` or `integration`; `identity-stack.ts` declares `groupName:
  'orderOperations'`. The four stack tests re-pin `orderOperations` (a revert to the hyphenated name
  fails those assertions). Re-ran the four suites: 133/133; infra typecheck and lint clean. Deploy
  note accepted: task 8.1 must not run until `dbc59cc0` is deployed. Full `cdk synth`/nag was not
  re-run here (test synth covers the policy output); deploy-time nag remains the operator gate.

## Advisory findings (minor/nit — non-blocking; owners notified on the board)

### ADV-1 — minor — product-catalog accepts an empty `fields=` where the mirror and design require 400
- **File:** `services/product-catalog/src/product_catalog/reference_data.py:501-503`
  vs `services/service-catalog/src/service_catalog/web.py:85-96`; `design.md:1233` (Error model).
- **Problem:** `fields_raw = request.query.get("fields"); if not fields_raw: return None` treats
  `GET /referenceData?fields=` (blank value — `parse_qs` runs with `keep_blank_values=True`) as "no
  selection" and returns 200 with the full body. Service-catalog's `web.parse_fields` rejects an
  empty selection with 400, and the design Error model lists empty `fields` as a 400 `InvalidInput`.
- **Why it matters:** the two mirror modules are supposed to differ only by type set/helpers; an
  observable 200-vs-400 divergence on the same TMF630 parameter will surprise clients and contract
  tests across the cluster.
- **Fix:** guard `if fields_raw is None: return None` so an empty string falls through to the existing
  "fields must name at least one attribute" 400; add one pinning test per catalog.
- **Owner:** backend-developer · **Board:** m-3029 · **Disposition:** advisory

### ADV-2 — minor — Studio screen has no type filter and silently truncates the list at 200 entries
- **File:** `apps/studio/src/features/reference-data/ReferenceDataScreen.tsx:153-168`,
  `apps/studio/src/features/reference-data/useReferenceData.ts:68-74`.
- **Problem:** the screen offers only a status filter; there is no per-type filter within a component
  scope (the component toggle narrows the fixed type set but does not filter entries by type). The
  list query hard-codes `limit: 200` with no offset paging, no `X-Total-Count` handling and no
  overflow indicator, so a scope with more than 200 entries hides entries silently.
- **Why it matters:** the spec requirement says the Studio screen must let a user "list them filtered
  by type and status"; at showcase volumes the cap is unlikely to bite but the API explicitly
  supports `type=` filter and paging headers.
- **Fix:** add an optional type filter select wired to the `type` query parameter; page through
  results or surface a "showing first 200 of N" indicator from `X-Total-Count`.
- **Owner:** frontend-developer · **Board:** m-3030 · **Disposition:** advisory

### ADV-3 — nit — Studio test output noise from jsdom `window.scrollTo`
- **File:** `apps/studio/src/test/setup.ts`, `apps/studio/src/test/auth.test.tsx`.
- **Problem:** `npm run test -w @galaxy/studio` passes 22/22 but prints repeated
  `Error: Not implemented: window.scrollTo` stderr blocks (TanStack Router scroll restoration in
  jsdom).
- **Why it matters:** review/test rules treat reported test-output noise as a finding; clean output
  makes real failures visible.
- **Fix:** stub `window.scrollTo` (and the Element variant if hit) in `setup.ts`.
- **Owner:** frontend-developer · **Board:** m-3032 · **Disposition:** advisory

### ADV-4 — minor — no axe accessibility check on the ReferenceDataScreen component tests
- **File:** `apps/studio/src/test/referenceData.test.tsx`.
- **Problem:** `ui-kit` runs axe over `StatusBadge`, `DataTable` and `ConfirmAction`, but the screen's
  own controls (component toggle, status filter, permission note, form layout) have no axe run.
- **Why it matters:** galaxy-testing requires UI component tests to include accessibility checks;
  the screen is the only user-facing surface this change delivers.
- **Fix:** add axe-core runs for default, empty, error, permission-denied and open-dialog states.
- **Owner:** test-engineer · **Board:** m-3031 · **Disposition:** advisory

### ADV-5 — minor — docs still name the role `order-operations`; deployed group/Cedar role is `orderOperations`
- **File:** `docs/runbooks/reference-data-operations.md:12,50,217`,
  `docs/demo/add-reference-data-management.md:39,235`,
  `services/product-catalog/README.md:40,150,400`,
  `services/service-catalog/README.md:46,146,347`.
- **Problem:** after hygiene commit `dbc59cc0` the Cedar policies gate on the verbatim Cognito group
  `orderOperations`; the runbook troubleshooting row, demo script and READMEs still use the hyphenated
  `order-operations` spelling. The same drift exists in contract/design prose (ADV-6) and in the
  Studio permission-note copy (`ReferenceDataScreen.tsx:175`).
- **Why it matters:** the runbook row tells an operator to check `cognito:groups` for a group name that
  is not the deployed one; following it on a 403 smoke would misdiagnose a valid `orderOperations`
  user.
- **Fix:** align operator-facing docs to `orderOperations` (note that the spec and earlier design
  prose used the hyphenated role label). Coordinate with ADV-6 for contracts/design and the one UI
  string.
- **Owner:** tech-writer (secondary: technical-designer, frontend-developer) · **Board:** m-3036 ·
  **Disposition:** advisory

### ADV-6 — nit — design.md detection-order wording not folded; contract/design role prose still hyphenated
- **File:** `openspec/changes/add-reference-data-management/design.md:835-839`,
  `contracts/openapi/product-catalog.yaml:55,676,829,2099` (and service-catalog mirror),
  `design.md:1140`.
- **Problem:** m-1957 clarified the PATCH detection order in both contracts, but the design still
  lists "(1) closed key allow-list / `null` values → 400; (2) immutable `type`/`code` → 400" — the
  ambiguous wording. Contracts/openapi descriptions and the design Cedar snippet/role prose still use
  `order-operations`, inconsistent with the deployed `orderOperations` statement.
- **Why it matters:** documentation that contradicts the normative contract or the deployed policy
  is a maintainability defect; the state-machine order is pinned behavior.
- **Fix:** fold the contract's order into design.md; align role-name prose to `orderOperations`.
- **Owner:** technical-designer · **Board:** m-3034 · **Disposition:** advisory

### ADV-7 — nit — no mixed immutable-plus-unknown-key PATCH pinning test per catalog
- **File:** `services/product-catalog/tests/test_product_catalog_reference_data.py`,
  `services/service-catalog/tests/test_service_catalog_reference_data.py`.
- **Problem:** the suites pin immutable+status, unknown-key-only and null-first, but not a PATCH
  carrying both an unknown key and an immutable key, where the contract pins that the immutable-key
  message wins.
- **Why it matters:** the resolution is correct and documented but not pinned against a future
  reorder of the validation checks.
- **Fix:** one test per catalog sending `{bogus: "x", code: "NEW"}` and asserting 400 with the
  immutable-key message.
- **Owner:** test-engineer · **Board:** m-3035 · **Disposition:** advisory

### ADV-8 — nit — tasks.md does not record the hygiene-pass write scope; operator gate omits the gated e2e
- **File:** `openspec/changes/add-reference-data-management/tasks.md` (5.1 and Operator gate).
- **Problem:** the delivered infra diff includes hygiene commit `dbc59cc0` touching
  `infra/lib/inventory-sync-stack.ts`, `infra/lib/billing-bridge-stack.ts` and their tests, which are
  not listed in any task's `[files: …]`; the pass appears only as an operator-gate prerequisite. The
  operator gate also stops at the API-level dev smoke and does not schedule task 6.3's Playwright
  e2e (fully gated on `GALAXY_STUDIO_BASE_URL` + a seeded `orderOperations` user), which otherwise
  stays unchecked after deploy.
- **Why it matters:** declared writes should match the diff, and the UI e2e is the only proof of the
  browser flow; the test report flags the persisted-demo-entry 409 risk for a second run.
- **Fix:** add the hygiene-pass files to the task write scope and add a gate step to run
  `tests/e2e/reference-data.spec.ts` after deploy and record its result in `factory/deploy-report.md`.
- **Owner:** delivery-planner · **Board:** m-3033 · **Disposition:** advisory

## Claims verification (TDD evidence, exemptions, root causes)

- The new fix tests exist in the stated files and pass in my runs; each assertion would fail against
  the pre-fix code as described (reverse-inserted tied rows would return insertion order without the
  `id` tiebreak; `getattr(rowcount, 1)` would return 1; empty-string correlation would fail the regex;
  `or {}` would not raise). Red-then-green claims in m-2926 / m-2913 / m-2914 / m-2915 hold.
- Exemptions: m-1955 is genuinely documentation-only (docstring text at lines 24-26); the first RC-1
  run's exemption (m-2911) was a blocked item on undeclared fake files, escalated CHANGES_REQUESTED,
  then completed in m-2926. Neither exemption hides behavior.
- Root causes match the current source: product-catalog 184 (order-by), 24 (docstring), 361-368
  (rowcount), 547-549 (correlation fallback), 350-355 (reload error); service-catalog mirror 178,
  26, 353-360, 508-509, 342-347.

## Observations / residual risk (not findings)

- **No deploy yet.** Automatic deployment is off; tasks 8.1/8.2 are the operator gate (requires
  human approval). There is therefore no measured deployed latency/smoke evidence; the test report
  says so explicitly and the operator gate carries the smoke matrix. The gated Playwright e2e
  (task 6.3) stays unchecked until then (covered by ADV-8).
- **Persisted demo entries.** Entries are retired, never deleted; a second live e2e run against the
  same dev registry will 409 on `SITE_ACCESS_DENIED` / `PERMIT_PENDING` / `ACME-FIBER` unless the
  registry is reset or codes adjusted (flagged in the test report).
- **Content edits on retired entries** remain allowed (the content UPDATE carries no status guard);
  neither specs nor design forbid it — unchanged conscious choice from the previous review.
- **`_parse_fields` is local in product-catalog** (mirrors delivered `specifications.parse_fields`,
  which hard-codes the productSpecification allow-list); acceptable duplication, and the empty-string
  divergence is ADV-1.
- **Routing matches `referenceData` at any path segment** (same delivered first-segment pattern as
  `productSpecification`/`serviceSpecification`); both families sit behind the same authenticated API,
  no auth/data exposure (security review O-3).
- **Cedar schema** (`identity-stack.ts buildCedarSchema`) does not list `manageReferenceData`; the
  policy store runs with validation mode OFF and the delivered precedent omits other actions too
  (e.g. `manageProductSpecification`), so this is consistent and not a defect.
- **Powertools idempotency warnings** appear across the Python suites (pre-existing delivered
  behavior); the Studio `window.scrollTo` stderr noise is new test noise (ADV-3).

## What was done well

- **One rule, one implementation:** OM-CAT-19 is a single `py-common` validator with F-1 NFKC /
  Cc-Cf strip / trim / casefold applied comparison-only, so case-sensitive `UNIQUE (type, code)` and
  case-insensitive catch-all matching coexist; env override read per call and normalized.
- **Structural invariants:** no DELETE route or statement (retire-never-delete structural), guarded
  retirement update makes concurrent retires effect-free, `UNIQUE` constraint arbitrates concurrent
  creates (23505 → 409 naming the existing entry), reactivation refused before any update.
- **Transactional outbox discipline:** outbox row written in the same DSQL transaction; publish after
  commit never affects the response; `assert_no_secrets` fail-closed; exactly-one/zero counts pinned.
- **Deterministic paging:** `ORDER BY created_at, id` with tied-timestamp tests in both suites and
  fakes taught multi-column ordering.
- **Fail-safe fixes:** rowcount no optimistic default (raise → rollback), explicit reload error,
  correlation fallback to a fresh valid id, docstring matching code.
- **Fail-closed authZ + hygiene:** Cedar `manageReferenceData` with `principal is User` only,
  authorize-before-work, reads auth-only per D5; the platform-hygiene pass made every Cedar statement
  use the verbatim camelCase Cognito groups (`orderOperations`), with stack tests pinned to catch a
  revert.
- **Studio delivery:** one parameterized screen for two component scopes using generated clients,
  PKCE tokens in memory only (sessionStorage holds only the transient verifier/state), status filter,
  loading/empty/error/permission-denied states with correlation id, irreversibility wording on
  retire, server TMF 400 rendered verbatim, no `dangerouslySetInnerHTML`, accessible labels and
  `data-testid`s matching the design.
- **Tests are behavior-based:** contract scenarios per spec requirement, integration tests against
  moto/fakes asserting outbox rows and published envelopes, unit tests pinning detection order,
  state machine, parameterized SQL, race paths and no-DELETE grep.

## Board actions this review

- Verified and closed: m-1954, m-1955, m-1957, m-1958, m-1960, m-1961, m-1962 (replies m-3020…m-3025,
  m-3026).
- Answered in-thread: m-2992 (test re-run receipt, reply m-3027); m-2470 (hygiene-pass PASS, reply
  m-3028).
- Advisory non-actionable messages posted: m-3029 (ADV-1 backend-developer), m-3030 (ADV-2
  frontend-developer), m-3031 (ADV-4 test-engineer), m-3032 (ADV-3 frontend-developer), m-3033
  (ADV-8 delivery-planner), m-3034 (ADV-6 technical-designer), m-3035 (ADV-7 test-engineer), m-3036
  (ADV-5 tech-writer).

---

**Verdict: PASS.** No blocker or major finding. The implementation matches the specs, the LLD
decisions and the project's engineering standards; the six minor/nit follow-ups from the previous
review are verified fixed; the remaining eight items are advisory and carry owners. Residual risk is
the pending operator-gated deploy/smoke and the gated Playwright e2e (task 6.3).
