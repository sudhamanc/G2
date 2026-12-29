# Code review: add-capability-registry

- **Verdict:** PASS
- **Stage:** review-code · **Agent:** code-reviewer · **Run:** `69ac4597-74a5-485e-8847-08dc90f2e317`
- **Change:** add-capability-registry (branch `change/add-capability-registry`, merged base `a9f05b8b` — main merged bringing `3d768a93` perf and `04985684` roadmap Writes; feature `0c3ca143`)
- **Implementation digest:** `2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946` (verified identical before and after this review)
- **Test run key:** `02d12952-113e-447f-8628-7288b4171f96:1`
- **Reviewed:** full re-review on the merged base — merged-base deltas (`3d768a93`, `04985684`, merge resolutions `1497de42`/`a9f05b8b`), CR-M1 fix re-verification, all five package suites, contract/integration/migration/infra suites, lint/typecheck/coverage, contracts, specs, tasks Review focus, advisories, threat model and security-review carry-overs.

## Summary

**PASS.** The merged base does not alter this change's behavior, contracts or tests, and every check independently re-runs green in this checkout at digest `2784f46d` / test receipt `02d12952…:1`.

**Merged-base verification (the only production delta since the prior review at `1e3ae44b`):**

- `git diff 0c3ca143 a9f05b8b` (merge delta vs the feature parent) touches exactly **one** feature-scope file: `services/orchestration/tests/workflows/test_item_execution.py`, and the delta is exclusively 22 additions of `poll_interval=0.01` to `DurableFunctionTestRunner(...)` constructions — a local-runner speed-up; no assertion, seed, fixture or expected value changed. No feature production source, contract, spec, migration, infra stack or test file was altered by the merge.
- `3d768a93` (perf) touches no `contracts/**` file and only one feature-scope production file: `services/integration-hub/src/integration_hub/health.py` (health sweeper, outside the capability-routing feature). The change parallelizes independent outbound health checks in a bounded `ThreadPoolExecutor(max_workers=min(8, len(entries)))` and preserves deterministic per-row update order via `zip(entries, health_results, strict=True)`; the empty-entries branch is handled. It adds 4 covered statements (integration-hub coverage 85% → 86%), matching the refreshed report.
- The perf commit's conftest changes in the feature's test scope (`services/{integration-hub,orchestration,service-catalog}/tests/conftest.py`, `tests/security/test_orchestration_security.py`, `services/integration-hub/tests/test_correlation_ratelimit.py`) move `mock_aws` to a session-scoped backend while **deleting and recreating every table/bucket per test**, preserving per-test isolation; no fixture assertion was weakened. `test_item_execution.py`'s only change is the poll interval above.
- `04985684` (roadmap Writes) touches only `docs/roadmap/*` and two board messages — no code, contract or test impact.
- All five package suites, the contract set (240), integration (32), migration bundles (12+11) and infra Jest (120) were re-run fresh on the merged base and are green with counts identical to the refreshed test report.

**CR-M1 fix re-verified (unchanged since the prior review):** the `field_validator` on `CallSystemStep` (`packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/models.py:111-118`) rejects explicit JSON `null` on `system`, `operation`, `completionMode`, `pollInterval` and `capability`. Reproduced at runtime with the package's own test helpers: `capability:null` alone, all-null system fields, `capability:null` alongside a valid system target (rejected naming `capability` as `InvalidStep`, **not** `ConflictingTarget`), and each system field null individually — all rejected as `InvalidStep` naming step and field with `null` in the message; `canonical_document` raises `ValidationError` instead of producing a target-less step; delivered omitted-field rules unchanged (neither form → `MissingField`, non-null both forms → `ConflictingTarget`); valid capability and system targets accepted; golden hashes unchanged (`act1` `b18ab41fd6d6d2b6…`, capability `f5ff7146fe202ab2…`). Unit, service and contract-level pins are green in the runs below.

No new blocker, major, minor or nit finding. Remaining findings are the carried advisory minors (CR-A1..CR-A7, DEF-1/CR-A6, S-1), all re-confirmed present in code or addressed, none contradicting a spec. Residual risk remains limited to the operator-gated dev deploy, live smoke, live API e2e and p50/p95/p99 performance evidence (automatic deployment OFF; 2 e2e tests skip with a recorded reason).

## Checks independently performed (this checkout, now)

| Check | Result |
|---|---|
| `node .factory/.../software-factory.mjs evidence digest add-capability-registry` before/after | PASS — both `2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946` |
| Merge-base delta vs feature parent (`git diff 0c3ca143 a9f05b8b`, intersected with the feature file list) | PASS — only `test_item_execution.py` (22× `poll_interval=0.01` runner speed-up); no feature production/contract/spec/test change |
| `3d768a93` scope scan (`git show --name-only`, intersected with contracts and feature sources) | PASS — no `contracts/**`; only `health.py` in feature-scope production (order-preserving bounded parallelism, `zip(strict=True)`, empty-list branch); conftest changes preserve per-test table/bucket isolation |
| `04985684` scope scan | PASS — roadmap docs + board messages only |
| CR-M1 runtime repro in `packages/fulfillment-dsl` (null matrix via test helpers: `validate` + `canonical_document`) | PASS — all explicit-null target cases rejected `InvalidStep` naming step+field with `null`; `capability:null`+system target names `capability` not `ConflictingTarget`; canonical raises `ValidationError`; omitted-field rules unchanged; valid targets accepted; golden hashes `b18ab41fd6d6d2b6…` / `f5ff7146fe202ab2…` match |
| `uv run pytest -q --cov` in `packages/py-common` | PASS — 439 passed, 1 warning; TOTAL 94% (1499 stmt / 94 miss) |
| `uv run pytest -q --cov` in `packages/fulfillment-dsl` | PASS — 199 passed, 0 warnings; TOTAL 98% (840 / 15; `models.py` 100%, `validate.py` 97%) |
| `uv run pytest -q --cov` in `services/service-catalog` | PASS — 730 passed, 150 warnings; TOTAL 95% (3030 / 160) |
| `uv run pytest -q --cov` in `services/integration-hub` | PASS — 605 passed, 67 warnings; TOTAL 86% (3657 / 530; `health.py` 96%) |
| `uv run pytest -q --cov` in `services/orchestration` | PASS — 781 passed, 91 warnings; TOTAL 92% (4083 / 317) |
| Contract set: `uv run --with schemathesis pytest tests/contract/{test_capability_routing_contract,test_manual_task_contract,test_integration_hub_contract,test_orchestration_contract,test_service_catalog_dsl_contract}.py -q` | PASS — 240 passed, 107 warnings |
| Integration: `uv run pytest tests/integration/test_capability_routing_local.py tests/integration/test_manual_task_local.py -q` | PASS — 32 passed, 24 warnings |
| Bundled migrations: `infra/lambda/{integration-hub,orchestration}-migrations` `uv run pytest tests/test_migrations.py -q` | PASS — 12 passed and 11 passed |
| Migration bundle parity (`cmp` every `*.sql` against the bundled copies) | PASS — all byte-identical (hub 0024–0029, orchestration 0025–0033) |
| `uv run ruff check .` + `uv run ruff format --check .` (all five changed packages) | PASS — clean (39/15/58/50/42 files) |
| `uv run mypy --strict src` (all five changed packages) | PASS — no issues (17/8/23/22/19 files) |
| `npx openspec validate add-capability-registry --strict` | PASS — valid |
| `npx --yes @redocly/cli lint` on `integration-hub.yaml`, `orchestration.yaml`, `service-catalog.yaml` | PASS — all valid (1 info) |
| `npx --yes @asyncapi/cli validate contracts/asyncapi/orchestration.yaml` | PASS — 0 errors, 0 warnings, 1 info |
| `npm run typecheck` + `npm run lint` (`@galaxy/api-clients`) | PASS — exit 0 |
| Infra: `npm run typecheck` + `npm run lint` and Jest `capability-routing-stack`, `integration-hub-stack`, `orchestration-stack`, `identity-stack` | PASS — exit 0; 4 suites / 120 passed |
| `npm audit --omit=dev` | PASS — 0 vulnerabilities |
| `uv run --with pip-audit pip-audit` (orchestration workspace) | PASS — no known vulnerabilities (only local `galaxy-*` workspace packages not on PyPI, same as before) |
| `scripts/smoke_capability_routing.py` (`python3 -m py_compile`) | PASS — exit 0; not executed against AWS (operator-gated) |
| `npx playwright test tests/e2e/capability-routing-api.spec.ts` | SKIP — operator-gated (dev outputs/tokens absent, automatic deployment OFF); report records 2 skipped with explicit reason |
| Traceability in `factory/test-report.md` (scripted ref resolution) | PASS — 176 unique `path::test` refs all resolve to existing defs; 87 scenarios / 25 requirement headings across the three spec deltas |
| Review-focus spot checks (F-1 reuse-before-skip `item_execution.py:965-980`, F-3 `plan_builder._context_value` ≤256, F-4 `_check_completion_body_size` before `json.loads` `manual_tasks.py:310,339`, F-2 `router.py:601-605` authorize with no resource id, coordinator `_is_permanent`/`_release_claim` `coordinator.py:159,709,771,789`, hub client 1 MiB bound + no in-request retry) | PASS — code unchanged and present; covering tests green in the runs above |
| Advisory re-confirmation in code | PASS — CR-A1 (`router.py:3-7` docstring still "17 operations" vs contract 18), CR-A2 (`manual_tasks.py:347-352` catches only `json.JSONDecodeError`), CR-A6/DEF-1 (`reads.py:364-378` `_text_filter` enforces `maxLength` only), S-1 (`manual_tasks.py:268-269` raw path id as Cedar `resource_id`) all still present, unchanged by the merge; CR-A7 addressed (warning counts recorded in the refreshed report and matching the measured runs above: 1/0/150/67/91/107/24) |

Not run independently (operator-gated, flagged in the test report and unchanged by the merge): approved dev deploy, live smoke, live API e2e, p50/p95/p99 performance.

## Findings

### CR-M1 — major (prior) · backend-developer · `packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/models.py:111-118`

- **Status: FIXED — re-verified at runtime and in tests on the merged base.** Explicit JSON `null` on any `callSystem` target field is rejected in validation phase 1 as `InvalidStep` naming the step and field with `null` in the message; at service-catalog save it is a 400 `InvalidPattern` and nothing is stored. `capability: null` alongside a valid system target is rejected naming `capability`, not `ConflictingTarget`. `canonical_document` raises `ValidationError` rather than producing a target-less step. Omitted target fields keep the delivered `MissingField`/`ConflictingTarget` semantics; valid capability/system targets and the golden hashes are unchanged. Covered by `packages/fulfillment-dsl/tests/{test_validate,test_canonical}.py`, `services/service-catalog/tests/{test_patterns,test_api_patterns}.py` and the contract pin `tests/contract/test_service_catalog_dsl_contract.py::test_explicit_null_target_fields_are_rejected_by_the_dsl_validator` — all green in the runs above. Thread m-3947 verified and closed by the raiser.

### CR-A1 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/router.py:3-7`

- **Problem (carried, unchanged by the merge):** module docstring says "17 operations … 10 reads … 7 commands"; `contracts/openapi/orchestration.yaml` 1.2.0 has 18 operationIds (11 reads incl. `listAuditRecord` + 7 commands), and the README says 18.
- **Why it matters:** documentation drift only; no runtime effect.
- **Suggested fix:** update the docstring count/breakdown to 18 (11 reads + 7 commands).
- **Disposition:** advisory, non-blocking (message m-3948).

### CR-A2 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/manual_tasks.py:347-352,394`

- **Problem (carried, unchanged):** `_validate_completion_request` catches only `json.JSONDecodeError`; a < 64 KiB body containing ~2000 nested arrays in `completionData` raises `RecursionError` from `json.loads`, yielding a contained 500 instead of a 400 `InvalidInput`. No state change, key not consumed (fail-closed). `json.dumps` at line 394 has the same exposure before the transaction.
- **Why it matters:** robustness/error-contract gap only.
- **Suggested fix:** catch `RecursionError` (and `ValueError`) around parse/serialize and map to 400 `InvalidInput` naming `completionData`; optionally bound nesting depth.
- **Disposition:** advisory, non-blocking (message m-3949).

### CR-A3 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/manual_tasks.py:646-708`

- **Problem (carried, unchanged):** the completion route duplicates private helpers from `packages/py-common/src/galaxy_common/handler.py` (`parse_request` envelope/body, `_proxy_response`, `_tmf_error_body`, `_shape`) to defer JSON parsing for F-4. Behaviourally faithful (tested) but shared `py-common` logic must be kept in sync.
- **Why it matters:** maintainability — duplication of py-common functionality.
- **Suggested fix:** expose the reusable pieces in `galaxy_common.handler` or add a deferred-body option to `tmf_handler` and use it here.
- **Disposition:** advisory, non-blocking (message m-3950).

### CR-A4 — minor (advisory) · product-analyst · `openspec/changes/add-capability-registry/specs/integration-hub/spec.md:209-215` (LLD-A1)

- **Problem (carried, unchanged):** requirement text says the response returns `instant` while the scenario asserts `resolvedAt`; implementation and contract return both with the identical UTC `Z` value.
- **Suggested fix:** align the wording in a later spec edit.
- **Disposition:** advisory, non-blocking (message m-3951).

### CR-A5 — minor (advisory) · product-analyst · `openspec/changes/add-capability-registry/specs/orchestration/spec.md:186-190` (VAL-3)

- **Problem (carried, unchanged):** "A manual task whose timeout elapses becomes fallout" leaves the manual task's resulting state unspecified; code cancels the open task on timeout per design D6, so a later completion is 409 — consistent with the spec's silence and design.
- **Suggested fix:** add "and `mt-7` reports state `cancelled`" in a later spec edit.
- **Disposition:** advisory, non-blocking (message m-3952).

### CR-A6 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/reads.py:364-378` (DEF-1; thread m-3921)

- **Problem (carried, unchanged, pre-existing):** `GET /tmf-api/processFlowManagement/v4/auditRecord?actorId=` returns 200 `[]` while contract `AuditActorId` (`contracts/openapi/orchestration.yaml:1412-1420`) declares `minLength: 1`; `_text_filter` enforces only `maxLength` (128). No data leak.
- **Suggested fix:** enforce `minLength: 1` for `actorId` (and `entityId`) in the audit read filters or align the contract; add a regression test — recommended as a separate bug-fix change.
- **Disposition:** advisory, non-blocking, out of scope for this change (message m-3953; DEF-1 tracked and m-3921 closed by the test-engineer raiser with the backend-developer disposition).

### CR-A7 — minor (advisory) · test-engineer · `openspec/changes/add-capability-registry/factory/test-report.md:166-203`

- **Status: ADDRESSED.** The refreshed Suites table records warning counts (py-common 1, fulfillment-dsl 0, service-catalog 150, integration-hub 67, orchestration 91, contract 107, integration 24) with a Powertools-noise note; the counts re-measured in this review match exactly. No test skipped or quarantined.
- **Disposition:** advisory, resolved (message m-3954; addressed per m-3971).

### S-1 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/manual_tasks.py:268-269,739-740` (security-reviewer)

- **Problem (carried, unchanged):** the orchestration `manualTask` retrieve and completion routes pass the raw `{id}` path segment as `resource_id` to `authorize` before UUID validation, so an authenticated-but-unauthorized caller can inject an unvalidated path string into the audit target/logs on deny (audit/log pollution only; no data disclosure, no state change; same class as fixed F-2).
- **Suggested fix:** bound `resource_id` to the UUID shape (else `None`) before `authorize`, keeping authorization before UUID validation so 403 precedes 404; add a crafted/over-long path id test.
- **Disposition:** advisory, non-blocking (security-reviewer messages m-3937/m-3987).

No new blocker, major, minor or nit finding was introduced by the merged base.

## Review focus items (tasks.md `## Review focus`) — re-verified on the merged base

| Item | Verification | Classification |
|---|---|---|
| 1 — empty/over-long `vendor`/`country` omitted, item still resolves (F-3) | `plan_builder._context_value` omits absent/empty/non-string/`>256` (`plan_builder.py:80-90`); unit + integration + contract tests green | Implemented as designed; no finding |
| 2 — `create-manual-task` replay reuses open task before running-only skip, `task.created_at` timers, no second task/event (F-1) | `item_execution.py:965-980` evaluates reuse for `state in ("running","waiting")` before the skip; F-1 workflow + integration tests green (runner poll-interval change is speed-only) | Implemented as designed; no finding |
| 3 — oversized `completionData` 400 before JSON parse; secret-shaped characteristic keeps correct state with one event (F-4/F-5) | `_check_completion_body_size` runs on raw body/`Content-Length` before `json.loads` (`manual_tasks.py:310,339`); F-4/F-5 tests green; CR-A2 nested-JSON robustness advisory only | Implemented; CR-A2 advisory |
| 4 — hub outage/timeout/401/403 during plan build fails closed (sync 503, async claim release + redelivery; permanent 400 logged + acked) | `coordinator._is_permanent` (`coordinator.py:709,771`) logs TMF body and acks; `_release_claim` on transient (`coordinator.py:159,789`); `HubClient.resolve_capability` bounded (1 MiB `_MAX_RESPONSE_BYTES`, no in-request retry); tests green | Implemented as designed; no finding |
| 5 — unauthorized crafted/over-long `capability` query → 403 before 404; malformed 400 for authorized; no unvalidated value in audit/Cedar/log (F-2) | `router.py:601-605` calls `_authorize(_RESOLVE_ROUTING, _RESOURCE_CAPABILITY)` with no caller resource id; `_bounded_resource_id` binds path ids to UUID shape; F-2 contract/integration tests green (S-1 is the separate orchestration manualTask advisory) | Implemented as designed; no finding |

## What was done well

- **The merge was handled cleanly:** the only feature-scope file the base merge touched is a test file, and only with a runner poll-interval speed-up; the perf commit's fixture changes preserve per-test isolation (tables/buckets deleted and recreated per test) and its one feature-scope production change (`health.py`) keeps deterministic ordering with `zip(strict=True)` — no behavior, contract or test semantics of this change were altered.
- **The CR-M1 fix remains minimal and correct:** a single `field_validator` on `CallSystemStep` restores the invariant that an explicit `null` target field is invalid while omitted fields keep their default `None` and the delivered six-phase validator semantics; the error shape matches the DSL error contract and a contract-level pin guards it.
- **Complete, well-documented implementation of all three spec deltas** (capability registry, effective-dated routing, resolution query, pinning at plan-item creation, manual fallback/completion, additive DSL form) with TMF630 shapes, fail-closed Cedar gates and OpenAPI/AsyncAPI contracts that match the code.
- **DSQL discipline is clean:** parameterized SQL everywhere, typed filter/sort columns, `jsonb` never indexed or filtered, one DDL statement per file, `CREATE INDEX ASYNC`, partial unique index for one open manual task, bundled migrations byte-identical (re-verified with `cmp`).
- **Durable execution is carefully built:** pinned-routing reads with fixed-system fallback, `create_callback` manual wait (no polling), rollover reusing the open task, guarded transitions via rowcount, data-free completion callback, post-commit publish with absorbed failure.
- **Test discipline held through the merge:** 87 scenarios traced to existing tests, 176 unique `path::test` refs all resolve, coverage ≥ 80% on every changed package reproduced (DSL 98%, catalog 95%, py-common 94%, hub 86%, orchestration 92%), warning counts recorded and matching, and no test was loosened to pass.
- **Infra and doc work is tight and additive:** no new AWS resources, secrets or grants; only Cedar schema/policies and two env vars; READMEs, demo script and ADRs are consistent with the implementation.

## Handoff notes

- **Actionable findings:** none. CR-M1 is verified fixed (m-3947 verified and closed by the raiser, code-reviewer).
- **Advisories (non-blocking):** CR-A1, CR-A2, CR-A3 (backend-developer); CR-A4, CR-A5 (product-analyst); CR-A6/DEF-1 (backend-developer, out of scope, separate change); S-1 (backend-developer, security-reviewer messages m-3937/m-3987); CR-A7 addressed (test-engineer). Their prior board messages remain the record; no new advisory messages posted because no new advisory finding arose.
- **Threads:** m-4231 (test-engineer re-test review request) answered in-thread with this verdict; m-3922 already answered (m-3955) and fixed for the raiser to close.
- **Residual risk (unchanged):** approved dev deploy, live smoke, live API e2e and p50/p95/p99 performance remain operator-gated (automatic deployment OFF); these are not code-review blockers.