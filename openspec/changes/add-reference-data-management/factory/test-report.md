# Test report: add-reference-data-management

Verdict: **PASS** — DEF-1 (the only defect of the first test run) is fixed and
verified; the contract-conformance gate is green for this change (the 7
remaining contract-suite failures are pre-existing and out of scope, tracked
under #21/#28 — see §Suites).
Run (re-test): 2026-12-16T21:05Z · git 0e4edb50 (DEF-1 contract fix) ·
contract suite re-run: **216 passed / 7 failed** (the 2 DEF-1 ST103 failures
now pass; the 7 failures are exactly the pre-existing out-of-scope set).
First run: 2026-12-16T07:35Z · git af6f8c79 (build commit 0893e33d) ·
214 passed / 9 failed.

> Independent test-stage report for the reference-data registry change. The
> specs are the oracle. Written by the test-engineer (independent of the
> build); production code was NOT modified. New test code lives under
> `tests/contract/`, `tests/integration/` and `tests/e2e/` only.

## Summary

The reference-data registry (product-catalog + service-catalog) is well
built and well covered. All **54 spec scenarios** (27 per catalog) map to at
least one automated test; line coverage on the three changed packages is
**93–97%** (threshold 80%); lint, type-check, contract-lint (Redocly) and
`openspec validate --strict` all pass; dependency audits are clean.

**The one defect of the first run is resolved:** both contracts'
`getReferenceData` operations declared only `200/401/404/500`, but the handler
legitimately answers a TMF `400` for the operation's own declared `fields=`
and `X-Correlation-Id` parameters (Schemathesis ST103, 2 failures — DEF-1).
The fix (commit `0e4edb50`, technical-designer per board m-1905) declares the
`400` (`ReferenceDataBadRequest`) response on `getReferenceData` in both
contracts — additive, one line each, following the `db29deda` precedent. The
re-test confirms both ST103 failures are green and Redocly stays clean. See
Defects › DEF-1 (resolved).

Seven further contract-suite failures are **pre-existing and out of scope**
(`promotionRequest`/`auditRecord` operations committed at #21's LLD with the
build pending; the `productSpecification` `environment` enum) — they are not
caused by this change and belong to #21/#28.

The UI e2e (task 6.3) is **written but gated**: `apps/studio` does not exist
yet (frontend tasks 4.1/4.2 are not landed), so the Playwright spec skips
until a running Studio + an order-operations user are provided.

## Traceability

Every `#### Scenario:` across both spec deltas (54 total) mapped to ≥1 named
passing test. Contract tests are named per scenario
(`test_<catalog>__reference_data__<slug>`); `PC` = product-catalog,
`SC` = service-catalog. Integration tests are cross-component (parametrized
over both). Unit tests are the developers' (`services/*/tests/`,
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
| Paging headers under filters; fields= allow-list | `…paging_headers_under_filters`, `…fields_unknown_attribute_400` (both) | ✅ pass |
| No-op status re-apply → 200, no event | `…no_op_status_reapply_200_no_event` (both) | ✅ pass |
| Migrations 0008–0010 / 0022–0024 (DDL conformance) | `services/*/tests/test_*_catalog_migrations.py` (SQL-parse conformance; no local DSQL container in this repo) | ✅ pass |

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `packages/py-common/tests` (incl. `test_reference_data.py`, 59 cases) | 393 | 0 | 0 | ~31s |
| `services/product-catalog/tests` (incl. 43 reference-data) | 254 | 0 | 0 | ~7s |
| `services/service-catalog/tests` (incl. 41 reference-data) | 575 | 0 | 0 | ~66s |
| `tests/contract` (product + service catalog, Schemathesis + explicit) — re-test after DEF-1 fix | 216 | 7 | 0 | ~391s |
| `tests/integration/test_reference_data_local.py` (new) | 17 | 0 | 0 | ~5s |
| `tests/e2e/reference-data.spec.ts` (new, gated) | 0 | 0 | 4 | n/a |

**Contract-suite failures (7 on the re-test), all pre-existing and out of
scope:**

- **This change — DEF-1 (2): RESOLVED.** `GET /referenceData/{id}`
  [product-catalog] and [service-catalog] — Schemathesis ST103, handler
  answered an undocumented 400 for the operation's own declared `fields=` /
  `X-Correlation-Id` parameters. Fixed by commit `0e4edb50` (declare the `400`
  `ReferenceDataBadRequest` response on `getReferenceData` in both contracts);
  both legs now pass (repro commands below: 2 passed each). See Defects.
- **Pre-existing, out of scope (7):** `GET/POST /promotionRequest` and
  `GET /auditRecord` in **both** catalogs (the operations are committed in the
  contract at #21's LLD `e46518ae` but **not implemented in the router** — the
  #21/#28 builds are pending; the router answers the delivered TMF 404), and
  `GET /productSpecification` [product-catalog] (ST201: the `environment`
  enum added at `e46518ae` is not enforced by the delivered handler). None of
  these are caused by the reference-data build (`0893e33d` touches only the
  referenceData routes, which are purely additive in the router diff). They
  belong to #21/#28 and are recorded here so the factory does not mis-attribute
  them.

All 74 explicit reference-data contract tests (37 per catalog), the 17
integration tests, and the three Python package suites are **green** (unchanged
by the DEF-1 fix, which touched only the two contract YAML files).

## Coverage

Line coverage on the changed packages (threshold 80%); the changed modules are
called out.

| Package | Lines % | Changed modules | Notes |
|---|---|---|---|
| `galaxy_common` (py-common) | **93%** | `reference_data.py` **100%** | 393 tests |
| `product_catalog` | **96%** | `reference_data.py` **96%**, `events.py` 95%, `router.py` 95% | 254 tests |
| `service_catalog` | **97%** | `reference_data.py` **95%**, `events.py` 85%, `router.py` 94% | 575 tests |

All changed packages and every changed module are ≥ 80% (most ≥ 95%). Error
paths (400/403/404/409/503, 23505→409, secret-leak fail-closed, VP outage) are
covered.

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner | Status |
|---|---|---|---|---|---|---|---|---|
| DEF-1 | minor | TMF630 conventions › Unknown reference data id returns a TMF 404 (and every `getReferenceData` case) | `uv run --with schemathesis pytest "tests/contract/test_product_catalog_contract.py" -k "referenceData and GET" -q` (and the service-catalog equivalent) | `GET /referenceData/{id}` declares every status it can return; Schemathesis conformance green | ~~Handler answers a TMF `400` for the operation's declared `fields=` (unknown/empty attribute) and `X-Correlation-Id` (> bound) parameters, but the operation declares only `200/401/404/500` → ST103 "Undocumented status code" (2 failures)~~ **Fixed** | `contracts/openapi/product-catalog.yaml` + `contracts/openapi/service-catalog.yaml` (`getReferenceData.responses`) | technical-designer | **RESOLVED** (commit `0e4edb50`) |

**DEF-1 detail (resolved).** The `getReferenceData` operation declared the
`ReferenceDataFields` and `CorrelationId` parameters, and the handler enforces
both (unknown/empty `fields=` → 400 naming the attribute; `X-Correlation-Id`
over the component bound → 400, per the design's Error model row
"empty/invalid … `fields` … → 400 InvalidInput"). The delivered
`GET /productSpecification/{id}` declares `400` for exactly this reason
(precursor commit `db29deda` "fix(contracts): document 400 on
productSpecification item GET/DELETE"). The two `getReferenceData` operations
were missing that response. **Fix (landed, commit `0e4edb50`):** the `400`
(`ReferenceDataBadRequest`) response is now declared on `getReferenceData` in
both contracts (additive; no existing operation/schema touched). Runtime
behaviour was correct and safe throughout — this was a contract-completeness
gap that blocked the contract-conformance DoD gate and would have made
generated clients (task 1.3) miss the 400. **Verification (re-test):** the two
repro commands above now report `2 passed` each, and the full contract suite
reports 216 passed / 7 failed (the 7 being the pre-existing out-of-scope set);
Redocly lint is clean on both contracts. Board thread m-1860 verified and
closed by the raiser.

**No other defects found.** The catch-all validator (F-1), bounds (F-2), code
charset (F-3), retire-never-delete (V-1), transactional outbox (V-3), Cedar
fail-closed (E-2), idempotency and mass-assignment defenses all behave per the
specs and the threat model in every test exercised.

### Out-of-scope observations (not defects of this change)

- **OS-1 (pre-existing, #21/#28):** `promotionRequest`/`auditRecord` contract
  operations are committed but not implemented in either catalog router (the
  #21/#28 builds are pending) → 6 contract 404s. Not caused by this change.
- **OS-2 (pre-existing, #21):** the `productSpecification` `environment`
  filter enum is not enforced by the delivered handler → 1 ST201. Not caused
  by this change.
- **OS-3 (sequencing):** task 6.3 (UI e2e) cannot run until tasks 4.1/4.2 land
  `apps/studio`; the spec is written and gated (see §E2E). No order-operations
  demo user is seeded today (the identity stack seeds only the role row) — the
  deploy stage must provide one for the task 8.2 smoke and this e2e.

## E2E (task 6.3)

`tests/e2e/reference-data.spec.ts` implements the four "takes effect
immediately" scenarios on the design › UI `data-testid` conventions
(`reference-data-screen`, `-create-button`, `-form-dialog`,
`-field-type|code|name`, `-submit`, `-error-banner`, `-row-{id}`,
`-status-{id}`, `-retire-{id}`, `-confirm-retire`, `-component-toggle`,
`-component-service`). It is **gated**: it skips unless
`GALAXY_STUDIO_BASE_URL` + `GALAXY_E2E_USERNAME` + `GALAXY_E2E_PASSWORD` are
provided, because `apps/studio` does not exist yet (tasks 4.1/4.2 pending) and
no order-operations demo user is seeded. The suite lists and skips cleanly
(4 skipped). The hosted-UI field names and dialog internals follow the
identity-signin spec's Cognito managed-login conventions and **must be
re-verified against the delivered Studio app** when 4.1/4.2 land. The
API-level legs of these scenarios are already proven green (contract +
integration), so the e2e adds the UI-surface proof, not the first proof.

## Agent evals

None — no agents or MCP tools in this change (proposal scope; design › MCP and
agents). Recorded as N/A.

## Gates

| Gate | Result |
|---|---|
| Every spec scenario → ≥1 passing test | ✅ 54/54 mapped (UI legs of the 6 "immediately" scenarios proven at API level; UI e2e gated on 4.1/4.2) |
| Line coverage ≥ 80% on changed packages | ✅ 93–97% (changed modules 95–100%) |
| `ruff check` + `ruff format` (new/changed test files) | ✅ clean |
| `mypy --strict` (changed modules) | ✅ clean |
| Redocly contract lint (both contracts) | ✅ zero errors |
| `npx openspec validate add-reference-data-management --strict` | ✅ valid |
| `npm audit --omit=dev` / `uvx pip-audit` (V-6) | ✅ 0 vulnerabilities |
| Contract-conformance suite green | ✅ re-test: 216 passed / 7 failed — the 2 DEF-1 failures green; the 7 remaining are pre-existing out-of-scope (#21/#28), not this change |

## Verdict rationale

PASS requires "all suites green" and "no open blocker/major defects". The
contract-conformance suite is green **for this change**: the only defect of the
first run (DEF-1) is fixed (commit `0e4edb50`) and verified — both ST103
failures now pass and Redocly stays clean. The 7 remaining contract-suite
failures are pre-existing and out of scope (OS-1/OS-2: `promotionRequest`/
`auditRecord` committed at #21's LLD with builds pending; the
`productSpecification` `environment` enum) — they are not caused by this change
and are tracked under #21/#28, so they do not block this verdict. There are no
open blocker or major defects. Coverage is 93–97% on the changed packages
(threshold 80%). The UI e2e (6.3) is written and gated on the frontend
(4.1/4.2) and the deploy-stage order-operations user; its API-level legs are
already proven green. **Verdict: PASS.**