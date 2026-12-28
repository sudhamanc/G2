# Code review: add-capability-registry

- **Verdict:** PASS
- **Stage:** review-code · **Agent:** code-reviewer · **Run:** `8bdea6e8-1f58-45c2-95e8-e9ce60c5a25c`
- **Change:** add-capability-registry (branch `change/add-capability-registry`, base `a56c4409`)
- **Implementation digest:** `1e3ae44bd22be091c2a27d340e5c5db66f05871cf75d098e34309f054d5af6ce` (verified identical before and after this review)
- **Test run key:** `dc0f21a0-9124-4366-8df8-37df69e7b9d6:1`
- **Reviewed:** whole change re-verified at the new digest after the CR-M1 fix (fix run `7272ecad`, re-test run `dc0f21a0`): DSL models/validate/evaluate/canonical/expand, py-common, integration-hub, orchestration, service-catalog tests, contracts (4 files), migrations 0024–0033 and bundles, infra, smoke script, tests/contract, tests/integration, tests/e2e, docs/demo + 4 READMEs, ADRs 0034–0036, threat model, security review, refreshed test report, factory log, 3 spec deltas.

## Summary

**PASS.** CR-M1 is verified fixed at runtime and in tests, and every earlier reproduced check reproduces green in this checkout at the new digest/test receipt. The fix is the right one: `CallSystemStep` now rejects explicit JSON `null` on `system`, `operation`, `completionMode`, `pollInterval` and `capability` through a Pydantic `field_validator` (`ValueError: must not be null; omit the field when not used`), while omitted fields keep their `None` default so validation phase 3's delivered key-presence rules remain intact. Reproduced directly in `packages/fulfillment-dsl` and through `service_catalog.patterns._validated`: `capability: null` alone, all-null system target fields, `system`/`operation`/`completionMode`/`pollInterval` null individually, and `capability: null` alongside a valid system target are all rejected as `InvalidStep` naming step and field with `null` in the message (400 `InvalidPattern` at save, nothing stored); no `ConflictingTarget` misclassification; `canonical_document` raises `ValidationError` instead of stripping to a target-less step; delivered omitted-field rules (`MissingField` for neither form / missing `operation` / poll `pollInterval`, `ConflictingTarget` for non-null both forms) are unchanged; valid capability and system targets are accepted and the golden hashes (`act1` `b18ab41f…`, capability `f5ff7146…`) are unchanged. Root-cause pointer `models.py:100` is accurate at file/class level: it resolves inside `CallSystemStep` where the nullable target fields begin (`models.py:101-105`) and the fixing validator sits at `models.py:111-118`.

All suites, linters, type checks, coverage figures, contract/integration/migration/infra tests, openspec strict validation, Redocly/AsyncAPI lint and dependency audits were re-run fresh and match the refreshed test report. Remaining findings are the previously carried advisory minors (CR-A1..CR-A6, S-1); CR-A7 (test-report warning counts) is addressed. The only production file changed since the prior review is `packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/models.py` (verified by diff against base and file timestamps); `validate.py` is unchanged from the prior review, and all other changed files after the prior review are tests and `factory/test-report.md`. No new blocker or major finding. Residual risk remains limited to the operator-gated dev deploy, live smoke and p50/p95/p99 performance evidence (automatic deployment OFF).

## Checks independently performed (this checkout, now)

| Check | Result |
|---|---|
| `node .factory/.../software-factory.mjs evidence digest add-capability-registry` before/after | PASS — both `1e3ae44bd22be091c2a27d340e5c5db66f05871cf75d098e34309f054d5af6ce` |
| CR-M1 runtime repro in `packages/fulfillment-dsl` (`validate` + `canonical_document` over the null matrix) | PASS — all explicit-null target cases rejected `InvalidStep` naming step+field with `null`; canonical raises `ValidationError`; omitted-field rules unchanged; valid capability/system accepted; golden hashes `b18ab41fd6d6…` and `f5ff7146fe20…` match |
| CR-M1 runtime repro through `service_catalog.patterns._validated` (save path) | PASS — `capability:null` alone, all-null system fields, `capability:null`+system target → 400 `InvalidPattern` (`InvalidStep`, step `activate`, field named, `null` in message); valid capability/system accepted; neither-form → `MissingField`; non-null both → `ConflictingTarget` |
| Root-cause pointer `models.py:100` | PASS — resolves to `CallSystemStep` (class 91–118) at the start of the target field block (nullable fields 101–105; fix validator 111–118); the stated root cause matches the code and the fix |
| `uv run pytest -q` in `packages/py-common` | PASS — 439 passed, 1 warning; `--cov` TOTAL 94% (1499 stmt / 94 miss) |
| `uv run pytest -q` in `packages/fulfillment-dsl` | PASS — 199 passed (was 185), 0 warnings; `--cov` TOTAL 98% (840 / 15; `models.py` 100%, `validate.py` 97%) |
| `uv run pytest -q` in `services/service-catalog` | PASS — 730 passed (was 718), 150 warnings; `--cov` TOTAL 95% (3030 / 160) |
| `uv run pytest -q` in `services/integration-hub` | PASS — 605 passed, 67 warnings; `--cov` TOTAL 85% (3653 / 530) |
| `uv run pytest -q` in `services/orchestration` | PASS — 781 passed, 91 warnings; `--cov` TOTAL 92% (4083 / 317) |
| Contract set: `uv run --with schemathesis pytest tests/contract/{test_capability_routing_contract,test_manual_task_contract,test_integration_hub_contract,test_orchestration_contract,test_service_catalog_dsl_contract}.py -q` | PASS — 240 passed (was 239; +1 CR-M1 contract pin), 107 warnings |
| Integration: `uv run pytest tests/integration/test_capability_routing_local.py tests/integration/test_manual_task_local.py -q` | PASS — 32 passed, 24 warnings |
| Bundled migrations: `infra/lambda/integration-hub-migrations` and `infra/lambda/orchestration-migrations` `uv run pytest tests/test_migrations.py -q` | PASS — 12 passed and 11 passed |
| `uv run ruff check .` and `uv run ruff format --check .` (all five changed packages) | PASS — clean (including `mypy --strict src`: py-common 17, fulfillment-dsl 8, service-catalog 23, integration-hub 22, orchestration 19 files, no issues) |
| `npx openspec validate add-capability-registry --strict` | PASS — valid |
| `npx --yes @redocly/cli lint` on `integration-hub.yaml`, `orchestration.yaml`, `service-catalog.yaml` | PASS — all valid |
| `npx --yes @asyncapi/cli validate contracts/asyncapi/orchestration.yaml` | PASS — valid (1 informational latest-version note) |
| `npm run typecheck` + `npm run lint` `@galaxy/api-clients` | PASS — exit 0 |
| Infra: `npm run typecheck` + `npm run lint` (infra) and Jest `capability-routing-stack`, `integration-hub-stack`, `orchestration-stack`, `identity-stack` | PASS — exit 0; 4 suites / 120 passed |
| Migration bundle parity (`cmp`: 0024–0029 hub, 0025–0033 orchestration, outbox 0001/0002) | PASS — all byte-identical to service sources |
| `npm audit --omit=dev` | PASS — 0 vulnerabilities |
| `uvx pip-audit` (`uv run --with pip-audit pip-audit`) | PASS — no known vulnerabilities (only local `galaxy-*` workspace packages not on PyPI, same as before) |
| `scripts/smoke_capability_routing.py` (`python3 -m py_compile`, `uv run python … --help`) | PASS — exit 0, lists legs 1–5 + perf; not executed against AWS (operator-gated) |
| `npx playwright test tests/e2e/capability-routing-api.spec.ts` | 2 skipped with recorded reason (dev outputs/tokens absent — automatic deployment OFF) |
| Traceability in `factory/test-report.md` | PASS — 176 unique `path::test` refs all resolve to existing defs; scenarios 40 + 28 + 19 = 87; requirement headings 11 + 8 + 6 = 25 (incl. MODIFIED) |
| Warning counts in refreshed test report (CR-A7) | PASS — measured 1 / 0 / 150 / 67 / 91 / 107 / 24 match the report's Suites table; noted as pre-existing Powertools harness noise |
| Review-focus spot checks (F-1 reuse-before-skip in `item_execution.py:970-976`, F-3 `plan_builder._context_value` ≤256, F-4 `_check_completion_body_size` before `json.loads`, F-2 resolution `authorize` with no resource id, coordinator `_is_permanent`/`_release_claim`) | PASS — code unchanged and present; covering tests green in the runs above |
| Prior reproduced defects re-checked | DEF-1 still reproduces (200 `[]` on `actorId=`; pre-existing advisory CR-A6, m-3921 closed); CR-A2 still present (`json.loads` `RecursionError` on ~2 KB nested `completionData`, only `JSONDecodeError` caught; advisory) |
| Change scope scan since prior review | PASS — only `models.py` changed in production code; other files after the prior review are tests and `factory/test-report.md` |

Not run independently (operator-gated, flagged in test report and unchanged by this fix): approved dev deploy, live smoke, live API e2e, p50/p95/p99 performance. TDD red-green for the fix is recorded in `factory/log.md` (entry 45) and is consistent with the added tests; within this review the original repro was confirmed rejected at runtime.

## Findings

### CR-M1 — major (prior) · backend-developer · `packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/models.py:111-118` (`validate.py:50-51,332-365`)

- **Status: FIXED — verified at runtime and in tests.** Explicit JSON `null` on any `callSystem` target field (`system`, `operation`, `completionMode`, `pollInterval`, `capability`) is rejected in validation phase 1 as `InvalidStep` naming the step and field with `null` in the message; at service-catalog save it is a 400 `InvalidPattern` and nothing is stored. `capability: null` alongside a valid system target is rejected naming `capability`, not `ConflictingTarget`. `canonical_document` raises `ValidationError` rather than producing a target-less step. Omitted target fields keep the delivered `MissingField`/`ConflictingTarget` semantics and valid capability/system targets are unchanged. Unit tests (`packages/fulfillment-dsl/tests/test_validate.py`, `test_canonical.py`), service tests (`services/service-catalog/tests/test_patterns.py`, `test_api_patterns.py`) and a contract-level pin (`tests/contract/test_service_catalog_dsl_contract.py::test_explicit_null_target_fields_are_rejected_by_the_dsl_validator`) cover the cases. Thread m-3947 verified and closed by the raiser.

### CR-A1 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/router.py:3-7`

- **Problem (carried, unchanged):** module docstring says "17 operations … 10 reads … 7 commands"; `contracts/openapi/orchestration.yaml` 1.2.0 has 18 operationIds (11 reads incl. `listAuditRecord` + 7 commands), and the README says 18.
- **Why it matters:** documentation drift only; no runtime effect.
- **Suggested fix:** update the docstring count/breakdown to 18 (11 reads + 7 commands).
- **Disposition:** advisory, non-blocking (message m-3948 posted in the prior review).

### CR-A2 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/manual_tasks.py:348,394`

- **Problem (carried, unchanged):** `_validate_completion_request` catches only `json.JSONDecodeError`; a < 64 KiB body containing ~2000 nested arrays in `completionData` raises `RecursionError` from `json.loads` (reproduced), yielding a contained 500 instead of a 400 `InvalidInput`. No state change, key not consumed (fail-closed). `json.dumps` at line 394 has the same exposure before the transaction.
- **Why it matters:** robustness/error-contract gap only.
- **Suggested fix:** catch `RecursionError` (and `ValueError`) around parse/serialize and map to 400 `InvalidInput` naming `completionData`; optionally bound nesting depth.
- **Disposition:** advisory, non-blocking (message m-3949).

### CR-A3 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/manual_tasks.py:646-708`

- **Problem (carried, unchanged):** the completion route duplicates private helpers from `packages/py-common/src/galaxy_common/handler.py` (`parse_request` envelope/body, `_proxy_response`, `_tmf_error_body`, `_shape`) to defer JSON parsing for F-4. Behaviourally faithful (tested) but shared `py-common` logic must now be kept in sync.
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

- **Problem (carried, unchanged, pre-existing):** `GET /tmf-api/processFlowManagement/v4/auditRecord?actorId=` returns 200 `[]` while contract `AuditActorId` (`contracts/openapi/orchestration.yaml:1412-1420`) declares `minLength: 1`; `_text_filter` enforces only `maxLength` (128). Reproduced again. No data leak.
- **Suggested fix:** enforce `minLength: 1` for `actorId` (and `entityId`) in the audit read filters or align the contract; add a regression test — recommended as a separate bug-fix change.
- **Disposition:** advisory, non-blocking, out of scope for this change (message m-3953; DEF-1 tracked and m-3921 closed by the test-engineer raiser with the backend-developer disposition).

### CR-A7 — minor (advisory) · test-engineer · `openspec/changes/add-capability-registry/factory/test-report.md:157-192`

- **Status: ADDRESSED.** The refreshed Suites table now records warning counts (py-common 1, fulfillment-dsl 0, service-catalog 150, integration-hub 67, orchestration 91, contract 107, integration 24) with a note that all are pre-existing Powertools harness noise, not failures; measured counts match the report. No test skipped or quarantined.
- **Disposition:** advisory, resolved (message m-3954; addressed per m-3971).

### S-1 — minor (advisory) · backend-developer · `services/orchestration/src/orchestration/manual_tasks.py:268-269,739-740` (security-reviewer)

- **Problem (carried, unchanged):** the new orchestration `manualTask` retrieve and completion routes pass the raw `{id}` path segment as `resource_id` to `authorize` before UUID validation, so an authenticated-but-unauthorized caller can inject an unvalidated path string into the audit target/logs on deny (audit/log pollution only; no data disclosure, no state change; same class as fixed F-2).
- **Suggested fix:** bound `resource_id` to the UUID shape (else `None`) before `authorize`, keeping authorization before UUID validation so 403 precedes 404; add a crafted/over-long path id test.
- **Disposition:** advisory, non-blocking (security-reviewer message m-3937).

No new blocker, major, minor or nit finding was introduced by the CR-M1 fix.

## Review focus items (tasks.md `## Review focus`) — re-verified

| Item | Verification | Classification |
|---|---|---|
| 1 — empty/over-long `vendor`/`country` omitted, item still resolves (F-3) | `plan_builder._context_value` omits absent/empty/non-string/`>256` (`plan_builder.py:80-88,146-149`); unit + integration + contract tests green | Implemented as designed; no finding |
| 2 — `create-manual-task` replay reuses open task before running-only skip, `task.created_at` timers, no second task/event (F-1) | `item_execution.py:970-976` evaluates reuse for `state in ("running","waiting")` before the skip; F-1 workflow + integration tests green | Implemented as designed; no finding |
| 3 — oversized `completionData` 400 before JSON parse; secret-shaped characteristic keeps correct state with one event (F-4/F-5) | `_check_completion_body_size` runs on raw body/`Content-Length` before `json.loads` (`manual_tasks.py:310-339`); F-4/F-5 tests green; CR-A2 nested-JSON robustness nit only | Implemented; CR-A2 advisory |
| 4 — hub outage/timeout/401/403 during plan build fails closed (sync 503, async claim release + redelivery; permanent 400 logged + acked) | `coordinator._is_permanent` logs TMF body and acks; `_release_claim` on transient (`coordinator.py:709,771,789`); `HubClient.resolve_capability` bounded (2 s/5 s, 1 MiB, no retry); tests green | Implemented as designed; no finding |
| 5 — unauthorized crafted/over-long `capability` query → 403 before 404; malformed 400 for authorized; no unvalidated value in audit/Cedar/log (F-2) | `router.py:601-605` calls `_authorize(_RESOLVE_ROUTING, _RESOURCE_CAPABILITY)` with no caller resource id; `_bounded_resource_id` binds path ids to UUID shape; F-2 contract/integration tests green (S-1 is the separate orchestration manualTask advisory) | Implemented as designed; no finding |

## What was done well

- **The CR-M1 fix is minimal and correct:** a single `field_validator` on `CallSystemStep` restores the invariant that an explicit `null` target field is invalid while omitted fields keep their default `None` and the delivered six-phase validator semantics; error shape (`InvalidStep` naming step and field, `null` in message) matches the DSL error contract, and a contract-level pin guards it.
- **Complete, well-documented implementation of all three spec deltas** (capability registry, effective-dated routing, resolution query, pinning at plan-item creation, manual fallback/completion, additive DSL form) with TMF630 shapes, fail-closed Cedar gates and OpenAPI/AsyncAPI contracts that match the code.
- **DSQL discipline is clean:** parameterized SQL everywhere, typed filter/sort columns, `jsonb` never indexed or filtered, one DDL statement per file, `CREATE INDEX ASYNC`, partial unique index for one open manual task, audit CHECK widened via the delivered NOT VALID + ASYNC VALIDATE pattern, bundled migrations byte-identical.
- **Durable execution is carefully built:** pinned-routing reads with fixed-system fallback, `create_callback` manual wait (no polling), rollover reusing the open task, guarded transitions via rowcount, data-free completion callback, post-commit publish with absorbed failure.
- **Completion-data confinement** is consistently enforced and tested (item column only; absent from events/audit/callback/`ManualTask`/logs; only returned under `viewOrchestrationData`).
- **Test discipline held through the fix/re-test:** 87 scenarios traced to existing tests, 176 unique `path::test` refs all resolve, coverage ≥ 80% on every changed package reproduced (DSL 98%, catalog 95%, py-common 94%, hub 85%, orchestration 92%), warning counts now recorded in the report, and no test was loosened to pass (the contract mutation test now mutates a still-required field, `kind`, and the new capability-mutation and null-target pins are genuine).
- **Infra and doc work is tight and additive:** no new AWS resources, secrets or grants; only Cedar schema/policies and two env vars; READMEs, demo script and ADRs are consistent with the implementation.

## Handoff notes

- **Actionable findings:** none. CR-M1 is verified fixed (m-3947 verified and closed by the raiser, code-reviewer).
- **Advisories (non-blocking):** CR-A1, CR-A2, CR-A3 (backend-developer); CR-A4, CR-A5 (product-analyst); CR-A6/DEF-1 (backend-developer, out of scope, separate change); S-1 (backend-developer, security-reviewer message m-3937); CR-A7 addressed (test-engineer). Their prior board messages remain the record; no new advisory messages posted because no new advisory finding arose.
- **Threads:** m-3972 answered (reply m-3989) and marked fixed for the test-engineer raiser to verify/close; m-3922 was already answered (m-3955) and fixed; m-3947 verified and closed by the raiser.
- **Residual risk (unchanged):** approved dev deploy, live smoke, live API e2e and p50/p95/p99 performance remain operator-gated (automatic deployment OFF); these are not code-review blockers.
