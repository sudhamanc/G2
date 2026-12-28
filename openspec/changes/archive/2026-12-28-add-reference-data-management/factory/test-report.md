# Test report: add-reference-data-management

Verdict: **PASS**
Validation receipt: `5d3b8e17-1e39-423b-931d-9c0cc837aac4:1`
Implementation digest: `3913ecb20afb3364ce237ecf706b85157caabb56e164a06b076b7fbc33e9d638`
Run: 2026-12-28T21:00Z · git `760688c9` (post-merge: `main` `3d768a93` perf and
`04985684` roadmap writes merged at `a7e363d1` into
`change/add-reference-data-management`; change re-opened for re-verification at
`760688c9`; change files clean in the working tree)

> Independent test-stage re-verification report for the reference-data registry
> change at the current post-base-merge implementation digest. The specs are
> the oracle. Written by the test-engineer (independent of the build);
> production code and test code were NOT modified in this re-verification run.
> The previous post-merge receipt (testRun `19bf2656-6b2b-4b9c-aa43-bbf43ef06d91`,
> digest `69712fdd…`) was stale after the base advanced (`3d768a93` + `04985684`
> merged at `a7e363d1`); every suite cited below was re-run in this checkout.
> Changed files in this run: this report only.

## Summary

**Re-verification at digest `3913ecb2…`** (`main` `3d768a93` perf + `04985684`
roadmap writes merged into this branch at `a7e363d1`, current HEAD `760688c9`
after the change was re-opened for this re-verification): every suite below was
re-run in this checkout and the counts reproduce — nothing regressed from the
base advance. The perf/tooling commit `3d768a93` changed test and tooling files
across services/apps (`conftest.py` helpers, `vitest.config.ts`, `tests/run_all_pytest.py`,
`scripts/workspace-tasks.mjs`, smoke/merge scripts, `tests/service_catalog/sc_harness.py`),
but nothing under the reference-data test surface: the commands below are
unchanged and the reference-data counts and coverage reproduce. Evidence
digest `3913ecb2…` was confirmed by `evidence digest` before and after the
suites (unchanged; `validation check` returned receipt
`5d3b8e17-1e39-423b-931d-9c0cc837aac4:1` before and after).

The reference-data registry (product-catalog + service-catalog) is green for
the current checkout — including the RC-1…RC-6 service fixes and the frontend
chain (api-clients regeneration + Galaxy Studio shell and reference-data
screen). All **54 spec scenarios** (27 per catalog) map to at least one named
passing test; line coverage on the three changed packages is **93–95%**
(threshold 80%); contract conformance is **242 passed / 0 failed**; lint,
type-check, contract-lint (Redocly) and `openspec validate --strict` all pass;
dependency audits are clean.

One test-side failure surfaced in the earlier test run and was fixed there:
the reference-data paging contract tests asserted insertion order (`second
page == "V2"`). RC-1 changed the collection order to `ORDER BY created_at, id`,
so equal-timestamp rows tie-break on the UUID (not insertion order). The
specification fixes paging (`offset`/`limit`, `X-Total-Count`), not ordering,
so the assertions now pin the spec-level contract instead: the two pages
partition the filtered set exactly once and a repeated page request returns the
same entry. Both catalog contract files are green after the fix, and remain
green on this checkout (see Defects › DEF-2).

The 7 pre-existing out-of-scope contract failures recorded in the earlier
report (`promotionRequest`/`auditRecord` and the `productSpecification`
`environment` enum) no longer appear — the full two-file contract suite is
**242 passed / 0 failed** on this checkout (the #21/#28 work has landed).

The UI e2e (task 6.3) spec is now aligned to the delivered `data-testid`s
(m-1962 / m-2602: row/status/edit/retire keyed on the TMF entry id UUID,
resolved through the additive `reference-data-code-{code}` cell hook), and the
suite is **gated on deploy**: it skips (4 skipped) until `GALAXY_STUDIO_BASE_URL`
points at a running Studio and an order-operations user is seeded (tasks
8.1/8.2). Task 6.3 stays unchecked.

## Traceability

Every `#### Scenario:` across both spec deltas (54 total: 27 + 27) mapped to ≥1
named passing test. Contract tests are named per scenario
(`test_<catalog>__reference_data__<slug>`); `PC` = product-catalog,
`SC` = service-catalog. Integration tests are cross-component (parametrized
over both catalogs). Unit tests are the developers' (`services/*/tests/`,
`packages/py-common/tests/`). E2E = `tests/e2e/reference-data.spec.ts`
(gated — see §E2E).

### product-catalog (27 scenarios)

| Requirement | Scenario | Test(s) | Result |
|---|---|---|---|
| TMF630 conventions | Create and retrieve a reference data entry | `test_product_catalog_contract.py::test_product_catalog__reference_data__create_and_retrieve__201_location_and_read_back` | ✅ pass |
| TMF630 conventions | Collection is filterable by type and status | `…::test_product_catalog__reference_data__collection_filterable_by_type_and_status` | ✅ pass |
| TMF630 conventions | Unknown reference data id returns a TMF 404 | `…::test_product_catalog__reference_data__unknown_id_returns_tmf_404` | ✅ pass |
| Entry shape / patchable fields | Attributes are stored and readable | `…::test_product_catalog__reference_data__attributes_stored_and_readable` | ✅ pass |
| Entry shape / patchable fields | Patching code or type is refused | `…::test_product_catalog__reference_data__patching_code_or_type_refused` | ✅ pass |
| Types fixed and validated | Unknown type is rejected | `…::test_product_catalog__reference_data__unknown_type_rejected` | ✅ pass |
| Types fixed and validated | Missing type is rejected | `…::test_product_catalog__reference_data__missing_type_rejected` | ✅ pass |
| Catch-all not permitted | A generic code is rejected | `…::test_product_catalog__reference_data__generic_code_rejected` | ✅ pass |
| Catch-all not permitted | An unknown name is rejected | `…::test_product_catalog__reference_data__unknown_name_rejected` | ✅ pass |
| Catch-all not permitted | A patch introducing a catch-all name is refused | `…::test_product_catalog__reference_data__patch_catchall_name_refused` | ✅ pass |
| Codes unique within a type | Duplicate code within a type is a conflict | `…::test_product_catalog__reference_data__duplicate_code_within_type_conflict` | ✅ pass |
| Codes unique within a type | The same code under another type is accepted | `…::test_product_catalog__reference_data__same_code_under_another_type_accepted` | ✅ pass |
| Retired, never deleted | Retirement succeeds and the entry stays readable | `…::test_product_catalog__reference_data__retirement_succeeds_and_stays_readable` | ✅ pass |
| Retired, never deleted | Reactivating a retired entry is refused | `…::test_product_catalog__reference_data__reactivating_a_retired_entry_is_refused` | ✅ pass |
| Published as events | Creation publishes an event | `…::test_product_catalog__reference_data__creation_publishes_event` + `test_reference_data_local.py::…outbox_exactly_one_per_accepted_change[product-catalog]` | ✅ pass |
| Published as events | Retirement publishes an event | `…::test_product_catalog__reference_data__retirement_publishes_event` + `…outbox_exactly_one_per_accepted_change[product-catalog]` | ✅ pass |
| Published as events | A rejected create publishes no event | `…::test_product_catalog__reference_data__rejected_create_publishes_no_event` + `…outbox_zero_events_on_every_rejection[product-catalog]` | ✅ pass |
| Published as events | A registered listener receives the event | component leg: `…creation_publishes_event` (envelope subject = entry id, payload type/code/status); hub-delivery leg is the delivered event-hub suite (unchanged by this change) | ✅ pass (component leg) |
| Mutations require role | A caller without the role is forbidden | `…::test_product_catalog__reference_data__caller_without_role_forbidden_403` + `…policy_deny__403_changes_nothing[product-catalog]` | ✅ pass |
| Mutations require role | An unauthenticated caller is unauthorized | `…::test_product_catalog__reference_data__unauthenticated_caller_401_every_route` | ✅ pass |
| Mutations require role | Order operations is authorized | `…::test_product_catalog__reference_data__order_operations_authorized_201` | ✅ pass |
| Mutations require role | Any authenticated caller can read | `…::test_product_catalog__reference_data__any_authenticated_caller_can_read` | ✅ pass |
| Creation is idempotent | Re-submission with the same key returns the original result | `…::test_product_catalog__reference_data__idempotency_replay_returns_original_result` + `…idempotency_replay__original_result_one_entry[product-catalog]` | ✅ pass |
| Creation is idempotent | Different keys with conflicting codes conflict | `…::test_product_catalog__reference_data__different_keys_conflicting_codes_conflict` | ✅ pass |
| Takes effect immediately | Operations adds a reason code from the UI with no code release | API leg: `…create_and_retrieve__201_location_and_read_back` + `…demo_story__create_read_retire_immediately`; UI leg: `reference-data.spec.ts` (gated) | ✅ pass (API leg) / ⏸ e2e gated |
| Takes effect immediately | The UI surfaces the catch-all rejection | API leg: `…generic_code_rejected` / `…unknown_name_rejected` (server 400); UI leg: `reference-data.spec.ts` (gated) | ✅ pass (API leg) / ⏸ e2e gated |
| Takes effect immediately | A retired code is immediately excluded from the active view | API leg: `…retirement_succeeds_and_stays_readable` (status=active filter) + `…demo_story__create_read_retire_immediately`; UI leg: `reference-data.spec.ts` (gated) | ✅ pass (API leg) / ⏸ e2e gated |

### service-catalog (27 scenarios)

| Requirement | Scenario | Test(s) | Result |
|---|---|---|---|
| TMF630 conventions | Create and retrieve a jeopardy code | `test_service_catalog_contract.py::test_service_catalog__reference_data__create_and_retrieve__201_location_and_read_back` | ✅ pass |
| TMF630 conventions | Collection is filterable by type and status | `…::test_service_catalog__reference_data__collection_filterable_by_type_and_status` | ✅ pass |
| TMF630 conventions | Unknown reference data id returns a TMF 404 | `…::test_service_catalog__reference_data__unknown_id_returns_tmf_404` | ✅ pass |
| Entry shape / patchable fields | Attributes are stored and readable | `…::test_service_catalog__reference_data__attributes_stored_and_readable` | ✅ pass |
| Entry shape / patchable fields | Patching code or type is refused | `…::test_service_catalog__reference_data__patching_code_or_type_refused` | ✅ pass |
| Types fixed and validated | Unknown type is rejected | `…::test_service_catalog__reference_data__unknown_type_rejected` | ✅ pass |
| Types fixed and validated | Missing type is rejected | `…::test_service_catalog__reference_data__missing_type_rejected` | ✅ pass |
| Catch-all not permitted | A generic jeopardy code is rejected | `…::test_service_catalog__reference_data__generic_jeopardy_code_rejected` | ✅ pass |
| Catch-all not permitted | A catch-all milestone name is rejected | `…::test_service_catalog__reference_data__catchall_milestone_name_rejected` | ✅ pass |
| Catch-all not permitted | A patch introducing a catch-all name is refused | `…::test_service_catalog__reference_data__patch_catchall_name_refused` | ✅ pass |
| Codes unique within a type | Duplicate code within a type is a conflict | `…::test_service_catalog__reference_data__duplicate_code_within_type_conflict` | ✅ pass |
| Codes unique within a type | The same code under another type is accepted | `…::test_service_catalog__reference_data__same_code_under_another_type_accepted` | ✅ pass |
| Retired, never deleted | Retirement succeeds and the entry stays readable | `…::test_service_catalog__reference_data__retirement_succeeds_and_stays_readable` | ✅ pass |
| Retired, never deleted | Reactivating a retired entry is refused | `…::test_service_catalog__reference_data__reactivating_a_retired_entry_is_refused` | ✅ pass |
| Published as events | Creation publishes an event | `…::test_service_catalog__reference_data__creation_publishes_event` + `…outbox_exactly_one_per_accepted_change[service-catalog]` | ✅ pass |
| Published as events | Retirement publishes an event | `…::test_service_catalog__reference_data__retirement_publishes_event` + `…outbox_exactly_one_per_accepted_change[service-catalog]` | ✅ pass |
| Published as events | A rejected create publishes no event | `…::test_service_catalog__reference_data__rejected_create_publishes_no_event` + `…outbox_zero_events_on_every_rejection[service-catalog]` | ✅ pass |
| Published as events | A registered listener receives the event | component leg: `…creation_publishes_event`; hub-delivery leg is the delivered event-hub suite (unchanged) | ✅ pass (component leg) |
| Mutations require role | A caller without the role is forbidden | `…::test_service_catalog__reference_data__caller_without_role_forbidden_403` + `…policy_deny__403_changes_nothing[service-catalog]` | ✅ pass |
| Mutations require role | An unauthenticated caller is unauthorized | `…::test_service_catalog__reference_data__unauthenticated_caller_401_every_route` | ✅ pass |
| Mutations require role | Order operations is authorized | `…::test_service_catalog__reference_data__order_operations_authorized_201` | ✅ pass |
| Mutations require role | Any authenticated caller can read | `…::test_service_catalog__reference_data__any_authenticated_caller_can_read` | ✅ pass |
| Creation is idempotent | Re-submission with the same key returns the original result | `…::test_service_catalog__reference_data__idempotency_replay_returns_original_result` + `…idempotency_replay__original_result_one_entry[service-catalog]` | ✅ pass |
| Creation is idempotent | Different keys with conflicting codes conflict | `…::test_service_catalog__reference_data__different_keys_conflicting_codes_conflict` | ✅ pass |
| Takes effect immediately | Operations adds a jeopardy code from the UI with no code release | API leg: `…create_and_retrieve__201_location_and_read_back` + `…demo_story__create_read_retire_immediately`; UI leg: `reference-data.spec.ts` (gated) | ✅ pass (API leg) / ⏸ e2e gated |
| Takes effect immediately | The UI surfaces the catch-all rejection | API leg: `…generic_jeopardy_code_rejected` / `…catchall_milestone_name_rejected`; UI leg: `reference-data.spec.ts` (gated) | ✅ pass (API leg) / ⏸ e2e gated |
| Takes effect immediately | A retired code is immediately excluded from the active view | API leg: `…retirement_succeeds_and_stays_readable` + `…demo_story__create_read_retire_immediately`; UI leg: `reference-data.spec.ts` (gated) | ✅ pass (API leg) / ⏸ e2e gated |

### Supplementary coverage (threat-model pins, design hooks — not spec scenarios)

| Concern | Test(s) | Result |
|---|---|---|
| F-1 unicode normalization (V-2) | `…catchall_unicode_variants_rejected` (both catalogs); `packages/py-common/tests/test_reference_data.py` (fullwidth/zero-width/padded/case variants, env override, `next_status`) | ✅ pass |
| F-2 description ≤ 2000 | `…description_over_2000_400` (both) | ✅ pass |
| F-2 attributes ≤ 16 KB | `…attributes_over_16kb_400` (both) | ✅ pass |
| F-3 code charset pin | `…code_charset_violation_400` (both) | ✅ pass |
| V-1 retire-never-delete (no DELETE route) | `…delete_and_put_answer_404` (both); no DELETE statement in either module | ✅ pass |
| V-3 transactional outbox (exactly-one/zero) | `…outbox_exactly_one_per_accepted_change`, `…outbox_zero_events_on_every_rejection`, `…outbox_content_edit_publishes_nothing` (both) | ✅ pass |
| V-3 `assert_no_secrets` fail-closed | `…idempotency_secret_leak_does_not_consume_key` | ✅ pass |
| E-2/D-3 Cedar fail-closed (503) | `…policy_unavailable_fails_closed_503` (contract); `…policy_force_fail__every_mutation_503_fail_closed` (integration, `GALAXY_POLICY_FORCE_FAIL=true`) | ✅ pass |
| Idempotency: failure-does-not-consume, principal-scoped | `…idempotency_failed_command_does_not_consume_key`, `…idempotency_key_is_principal_scoped` | ✅ pass |
| Missing Idempotency-Key → 400 | `…missing_idempotency_key_400` (both) | ✅ pass |
| Mass assignment (create status/id/href; patch null) | `…create_with_status_or_id_rejected_400`, `…patch_null_value_400` (both) | ✅ pass |
| Case-sensitive uniqueness (ACME + acme) | `…case_sensitive_uniqueness_pair` (both) | ✅ pass |
| Paging headers under filters; deterministic paging; fields= allow-list | `…paging_headers_under_filters`, `…fields_unknown_attribute_400` (both) | ✅ pass |
| No-op status re-apply → 200, no event | `…no_op_status_reapply_200_no_event` (both) | ✅ pass |
| RC-1 paging tiebreaker (equal timestamps) | `services/product-catalog/tests/test_product_catalog_reference_data.py` + `services/service-catalog/tests/test_service_catalog_reference_data.py` (two-column `ORDER BY created_at, id` paging test) | ✅ pass |
| RC-2…RC-6 fixes (docstring order, rowcount fail-safe, correlation fallback, explicit reload error) | covered by the per-service reference-data unit suites (353 / 692 pass) | ✅ pass |
| Migrations 0008–0010 / 0022–0024 (DDL conformance) | `services/*/tests/test_*_catalog_migrations.py` (SQL-parse conformance; no local DSQL container in this repo) | ✅ pass |
| Frontend reference-data screen (delivered tasks 4.1/4.2) | `apps/studio/src/test/referenceData.test.tsx` (16) + `auth.test.tsx` (6) | ✅ pass (22) |

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `packages/py-common/tests` (incl. `test_reference_data.py`, 59 items) | 437 | 0 | 0 | ~8.8s |
| `services/product-catalog/tests` (incl. 47 reference-data items) | 353 | 0 | 0 | ~4.7s |
| `services/service-catalog/tests` (incl. 44 reference-data items) | 692 | 0 | 0 | ~17.2s |
| `tests/contract` — `test_product_catalog_contract.py` + `test_service_catalog_contract.py` (Schemathesis + explicit, 74 reference-data cases) | 242 | 0 | 0 | ~62.9s |
| `tests/integration/test_reference_data_local.py` (new) | 17 | 0 | 0 | ~1.3s |
| `tests/e2e/reference-data.spec.ts` (4 cases, deploy-gated) | 0 | 0 | 4 | n/a |
| `@galaxy/studio` Vitest (`apps/studio/src/test`) | 22 | 0 | 0 | ~1.4s |
| `@galaxy/api-clients` node --test | 3 | 0 | 0 | ~0.04s |

**Contract suite note.** The DEF-2 test-side paging assertion fix landed in the
earlier test run and is unchanged by the merge. On this post-merge re-run both
catalog contract files passed on the first pass: **242 passed / 0 failed**.
(The earlier run's first pass had reported `1 failed, 99 passed`:
`test_product_catalog__reference_data__paging_headers_under_filters` asserted
`second.body[0]["code"] == "V2"`, i.e. insertion order; RC-1 changed both
collectors to `ORDER BY created_at, id`, so equal-timestamp rows tie-break on
the UUID. The assertion was over-specified — the specs fix paging, not order —
so both catalog tests were rewritten to assert the spec-level contract: pages
partition the filtered set exactly once and a repeated page request returns the
same entry. See Defects › DEF-2.) No production code was changed.

No other failures or skips in these suites. The 7 pre-existing out-of-scope
contract failures from the earlier report (promotionRequest/auditRecord,
productSpecification `environment` enum) are absent on this checkout.

**Other checks run (re-run in this checkout):** `apps/studio` `tsc --noEmit`
PASS, `eslint .` PASS, `vite build` PASS (263 modules, dist built); Redocly CLI
lint on `contracts/openapi/product-catalog.yaml` and `service-catalog.yaml`
PASS (`Woohoo! Your API descriptions are valid`); `npx openspec validate
add-reference-data-management --strict` PASS (`Change
'add-reference-data-management' is valid`); `npm audit --omit=dev` → `found 0
vulnerabilities`; `uvx pip-audit` → `No known vulnerabilities found`; `ruff
check` on the changed test files PASS. `ruff format --check` reports the same
one pre-existing unformatted block in
`tests/contract/test_service_catalog_contract.py` (line 2790, the promotions
helper from #21) that is unchanged from HEAD — not touched by this change (see
OS-4); the other four files are format-clean.

## Coverage

Line coverage on the changed packages (threshold 80%), measured from each
package's own suite (`--cov=<package>`); changed modules are called out.

| Package | Lines % | Changed modules | Notes |
|---|---|---|---|
| `galaxy_common` (py-common) | **94%** | `reference_data.py` **100%** | 437 tests |
| `product_catalog` | **93%** | `reference_data.py` **96%**, `events.py` 96%, `router.py` 92% | 353 tests |
| `service_catalog` | **95%** | `reference_data.py` **95%**, `events.py` 81%, `router.py` 96% | 692 tests |

All changed packages and every changed module are ≥ 80%. Error paths
(400/401/403/404/409/503, 23505→409, secret-leak fail-closed, VP outage) are
covered. (Coverage is taken from the package suites — each package's suite was
re-run in this checkout sequentially with its own coverage data file so the
percentages are package-scoped; the contract harness and integration tests run
separately and are not folded into these percentages.)

## Operational evidence

This change has no latency, throughput or load budget: it adds four
request/response routes per catalog Lambda and no outbound calls, durable
executions, timers or queues. No deployed environment was available in this
checkout (tasks 8.1/8.2 are the operator deploy gate; `factory/deploy-report.md`
is absent), so there is **no measured production latency or cold-start data**
to record — flagged as missing evidence that belongs to the deploy/smoke
stage.

What the in-process harness, moto and fakes did exercise for the affected
paths:

- **Invalid requests:** unknown/missing type, catch-all `GENERIC`/`Generic`,
  bad code charset, description > 2000, attributes > 16 KB, unknown `fields=`,
  missing `Idempotency-Key`, unknown JSON key, explicit `null`, patching
  `type`/`code`, reactivation → 400/409 with nothing stored (contract + unit).
- **Unauthorized requests:** unauthenticated → 401 on every new route;
  customer-project-manager → 403 with no change; Cedar unavailable
  (`GALAXY_POLICY_FORCE_FAIL=true`) → 503 fail-closed on every mutation
  (contract + integration).
- **Duplicate delivery / idempotency:** replay returns the original status and
  id with exactly one row; different key + conflicting code → 409; a failed
  command does not consume its key; the key is principal-scoped (integration);
  outbox publishes exactly one event per accepted change and zero per rejection
  (integration).
- **Recovery:** guarded retirement race (rowcount 0) resolves to a 200 no-op
  with no second event; outbox content-only patch publishes nothing; no DELETE
  or PUT route exists (404).
- **Timeouts / bounded retries:** N/A — no external calls and no retry layer in
  this change.

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Root-cause hypothesis | Owner | Status |
|---|---|---|---|---|---|---|---|---|---|
| DEF-1 | minor | TMF630 conventions › Unknown reference data id returns a TMF 404 (and every `getReferenceData` case) | `uv run --with schemathesis pytest "tests/contract/test_product_catalog_contract.py" -k "referenceData and GET" -q` (and the service-catalog equivalent) | `GET /referenceData/{id}` declares every status it can return; Schemathesis conformance green | ~~Handler answers a TMF 400 for the operation's declared fields=/X-Correlation-Id parameters but the operation declared only 200/401/404/500 → ST103~~ **Fixed** (commit `0e4edb50`); re-verified green in the post-merge run (contract 242/242) | `contracts/openapi/{product,service}-catalog.yaml` | contract completeness gap | technical-designer | **RESOLVED** (verified again on this checkout) |
| DEF-2 | minor (test-side) | TMF630 conventions › Collection is filterable by type and status / paging under filters | `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py tests/contract/test_service_catalog_contract.py -q -k "paging_headers_under_filters"` | Paging contract green and deterministic for any row order | `second.body[0]["code"] == "V2"` failed (`assert 'V1' == 'V2'`) after RC-1 made ordering `ORDER BY created_at, id` | `tests/contract/test_product_catalog_contract.py:1646-1649`; mirror in `test_service_catalog_contract.py:2728-2731` | The test assumed insertion order for equal-timestamp rows; the specs fix paging, not ordering, so the tiebreak (UUID) is server-defined and the assertion was nondeterministic | test-engineer | **RESOLVED** (fix landed in the prior run: assertions rewritten to partition + repeat-page stability; confirmed green again on this checkout in the 242 passed / 0 failed suite) |

**No open defects.** No production defect was found in this re-verification
run: the reference-data behaviour of the current checkout (including the
RC-1…RC-6 fixes and the merged `main` baseline) passes every contract,
integration and unit test exercised.

### Out-of-scope observations (not defects of this change)

- **OS-1 / OS-2 (historical, #21/#28):** the 7 pre-existing contract failures
  (`promotionRequest`/`auditRecord`, `productSpecification` `environment`
  enum) recorded in the prior report are no longer observed on this checkout;
  the two-file contract suite is 242/242.
- **OS-3 (sequencing / deploy gate):** task 6.3 (UI e2e) cannot run until the
  dev deploy (tasks 8.1/8.2) provides a running Studio URL and a seeded
  order-operations user. The spec is written, aligned to the delivered
  testids, and gated (4 skipped). See §E2E.
- **OS-4 (pre-existing, #21):** `tests/contract/test_service_catalog_contract.py`
  has one unformatted promotions helper line (ruff format) that is identical in
  `HEAD` and unrelated to reference data; left untouched to keep that run's
  diff scoped (re-confirmed by `ruff format --check` on this checkout).

## E2E (task 6.3)

`tests/e2e/reference-data.spec.ts` implements the four "takes effect
immediately" scenarios on the design › UI `data-testid` conventions. The
frontend tasks 4.1/4.2 have landed (`apps/studio`), so the spec is no longer
waiting on a missing app — it is **gated on deploy**: it skips unless
`GALAXY_STUDIO_BASE_URL` + `GALAXY_E2E_USERNAME` + `GALAXY_E2E_PASSWORD` are
provided, because no Studio is deployed in this checkout and no
order-operations demo user is seeded (task 8.2). Playwright reports **4
skipped**.

**Testid alignment (m-1962 / m-2602).** The design pins
`reference-data-row-{id}`, `reference-data-status-{id}`,
`reference-data-edit-{id}` and `reference-data-retire-{id}` on the TMF entry
id (UUID); code is not a safe row key because the spec accepts the same code
under another type. The spec now resolves each row deterministically:
`resolveEntryId(page, type, code)` locates the additive
`reference-data-code-{code}` cell hook, narrows it by the row's Type cell
(`reference-data-col-type-*`), asserts exactly one matching
`tr[data-testid^="reference-data-row-"]`, and returns the id from that row's
own `data-testid`. Each test then asserts the id-keyed row/status/retire
testids; the "nothing created" assertion targets the code hook count on
`reference-data-code-ACME-FIBER`. The delivered screen also provides
`reference-data-status-filter`, used by the retire scenario (active filter
excludes the entry; unfiltered shows it again). Other design testids used
verbatim: `reference-data-screen`, `-create-button`, `-form-dialog`,
`-field-type|code|name`, `-submit`, `-error-banner`, `-confirm-retire`,
`-component-toggle`, `-component-service`.

**Residual risk for the gated run (flagged, not a defect):** entries are
retired, never deleted, so the demo entries created by the spec
(`SITE_ACCESS_DENIED`, `PERMIT_PENDING`, `ACME-FIBER`) persist in the dev
registry. A second live run against the same registry will hit 409 on those
codes (duplicate within type) unless the registry is reset/clean or the codes
are adjusted for the run. The login form's Cognito hosted-UI field names
(`input[name="username"]` etc.) are the identity-signin convention and must be
re-verified against the deployed user pool. These are deploy-stage checks for
task 6.3, which remains unchecked.

The API-level legs of these scenarios are proven green (contract +
integration), so the e2e adds the UI-surface proof, not the first proof.

## Agent evals

None — no agents or MCP tools in this change (proposal scope; design › MCP and
agents). Recorded as N/A.

## Gates

| Gate | Result |
|---|---|
| Every spec scenario → ≥1 passing test | ✅ 54/54 mapped (UI legs of the 6 "immediately" scenarios proven at API level; UI e2e gated on deploy) |
| Line coverage ≥ 80% on changed packages | ✅ 93–95% (changed modules 81–100%) |
| `ruff check` (changed test files) | ✅ clean |
| `ruff format --check` (changed test files) | ⚠️ one pre-existing unformatted line in `test_service_catalog_contract.py` (#21 promotions, identical in HEAD; see OS-4) |
| `mypy --strict` (three changed reference-data modules) | ✅ clean (re-run on this checkout: `uv run mypy --strict packages/py-common/src/galaxy_common/reference_data.py services/product-catalog/src/product_catalog/reference_data.py services/service-catalog/src/service_catalog/reference_data.py` → no issues) |
| `tsc --noEmit` + `eslint` + `vite build` (`apps/studio`) | ✅ clean |
| Redocly contract lint (both contracts) | ✅ valid |
| `npx openspec validate add-reference-data-management --strict` | ✅ valid |
| `npm audit --omit=dev` / `uvx pip-audit` (V-6) | ✅ 0 vulnerabilities / no known vulnerabilities |
| Contract-conformance suite | ✅ 242 passed / 0 failed (both catalog contract files, re-run on this checkout) |
| Integration suite (reference-data local) | ✅ 17 passed / 0 failed (re-run on this checkout) |
| Unit suites (py-common, product-catalog, service-catalog) | ✅ 437 / 353 / 692 passed (re-run on this checkout) |
| Studio Vitest / api-clients tests | ✅ 22 passed / 3 passed (re-run on this checkout) |
| Playwright e2e (task 6.3) | ⏸ 4 skipped — deploy-gated (re-confirmed this run) |

## Verdict rationale

PASS requires all suites green for this checkout, ≥80% line coverage on changed
packages, and no open blocker/major defects. On this post-base-merge checkout
(digest `3913ecb2…`, HEAD `760688c9`) the suites are green: contract 242/242,
integration 17/17, unit 437/353/692, Studio 22, api-clients 3, plus
typecheck/lint/build, Redocly, `openspec validate --strict` and both dependency
audits. The 54 spec scenarios are each mapped to a passing test (the UI legs of
the three "takes effect immediately" scenarios are proven at the API level and
the Playwright spec is written and gated on deploy; task 6.3 stays unchecked).
Coverage is 93–95% on the changed packages. No open blocker or major defects,
no production defect found. **Verdict: PASS.**
