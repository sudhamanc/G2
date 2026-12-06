# Test report: add-product-ordering

Verdict: **CHANGES_REQUESTED** (would be FAIL under the PASS/FAIL rule until DEF-PO-01 is fixed)
Run: 2026-12-06 23:12 UTC · git `1d2b811` (branch `change/add-product-ordering`)
Scope: build group 8 test hardening — tasks **8.1, 8.2, 8.3, 8.5, 8.6**. Task **8.4** (real-AWS /
deploy-gated) is intentionally left unticked.

The specs are the oracle. Every `#### Scenario:` in
`openspec/changes/add-product-ordering/specs/product-ordering/spec.md` (36 scenarios across 12
requirements) is mapped below to at least one automated test. The test-engineer cannot modify
production code or `contracts/**`; the one failing test is a **contract defect owned by
technical-designer** (DEF-PO-01), reported — not worked around.

---

## Traceability

Legend — test locations:
- **C** = `tests/contract/test_product_ordering_contract.py` (test-engineer, new)
- **S** = `tests/security/test_product_ordering_security.py` (test-engineer, new)
- **M** = `tests/integration/test_product_ordering_12month.py` (test-engineer, new)
- **U** = `services/product-ordering/tests/*` (developer unit suite)

Result column: ✅ pass · ⚠️ partial (leg deploy-gated) · ❌ fail (defect).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Orders accepted over sync+async, one idempotent handler | Sync submission creates the order | C `…__sync_submission__creates_order_201_acknowledged`; U `test_sync_submission_creates_the_order` | ✅ |
| 2 | 〃 | Async submission with the same natural key returns the original result | U `test_async_same_natural_key_returns_original_result`, `test_async_submission_creates_the_order` | ✅ |
| 3 | 〃 | Concurrent duplicates execute once | U `test_concurrent_duplicates_execute_once` | ✅ |
| 4 | 〃 | Sync re-submission with the same key returns the original result | C `…__sync_resubmission__same_key_returns_original_result`; U `test_sync_resubmission_with_same_key_returns_original` | ✅ |
| 5 | Orders validated against the published catalog version | Order citing an unknown catalog version is rejected | C `…__unknown_catalog_version__400_naming_item_nothing_stored`; U `test_unknown_version_is_400_naming_the_item` | ✅ |
| 6 | 〃 | Invalid characteristic rejects the whole order | C `…__invalid_characteristic__400_whole_order_rejected`; U `test_bad_characteristic_is_400_naming_item_and_reason` | ✅ |
| 7 | 〃 | Order citing a non-active version is rejected | C `…__non_active_version__400_naming_state_nothing_stored`; U `test_draft_version_is_400_naming_the_state`, `test_non_active_version_is_400_naming_the_state` | ✅ |
| 8 | ProductOrder state machine follows TMF622 | Progression to inProgress on fulfillment start | C `…__first_activity__advances_to_in_progress_one_event`; U `test_first_activity_advances_to_in_progress` | ✅ |
| 9 | 〃 | Transition from a final state is rejected | C `…__transition_from_final_state__409_state_unchanged`; U `test_disallowed_transitions_are_409`, `test_report_from_final_state_is_409` | ✅ |
| 10 | 〃 | An order open for over 12 months stays valid | M `test_12month__order_open_over_12_months_reads_back_valid`, `…_still_in_the_collection`, `…_cancelling_an_old_order_still_works` + structural `test_12month__no_migration_declares_a_ttl_or_expiry_column` | ✅ |
| 11 | 〃 | A held order is frozen until resumed | C `…__held_order__frozen_until_resumed`; U `test_held_order_is_frozen_until_resumed`, `test_any_state_changing_report_while_held_is_409` | ✅ |
| 12 | Cancellation follows the TMF622 cancellation flow | Cancel an in-flight order | C `…__cancel_in_flight__pending_cancellation_then_cancelled`; U `test_cancel_in_flight_order`, `test_cancellation_waits_for_confirmation_then_cancelled` | ✅ |
| 13 | 〃 | Cancel a completed order is rejected | C `…__cancel_completed__409_state_unchanged`; U `test_cancel_completed_order_is_rejected` | ✅ |
| 14 | 〃 | Cancellation of an order with no fulfillment work completes immediately | C `…__immediate_cancel__acknowledged_to_cancelled_events`; U `test_immediate_cancel_of_acknowledged_order`, `test_cancel_acknowledged_order_is_immediate` | ✅ |
| 15 | 〃 | Cancellation waits for confirmation when work must stop | C `…__cancellation_waits__pending_cancellation_persists`; U `test_cancellation_waits_for_confirmation_then_cancelled`, `test_work_must_stop_then_assessment_complete` | ✅ |
| 16 | 〃 | Work past PONR is reported, not silently dropped | C `…__work_past_ponr__reported_not_dropped`; U `test_work_past_ponr_is_reported_not_dropped` | ✅ |
| 17 | Revisions amend an in-flight order | Revise an in-progress order | C `…__revise_in_progress__accepted_linked_both_orders`; U `test_revision_of_in_flight_order_is_accepted_and_linked` | ✅ |
| 18 | 〃 | Revise a completed order is rejected | C `…__revise_completed__409_no_revision`; U `test_revision_of_final_state_order_is_409` | ✅ |
| 19 | 〃 | An invalid revision is rejected like an invalid order | C `…__invalid_revision__400_like_an_invalid_order` | ✅ |
| 20 | Every state change is published as an event | State change publishes exactly one event | C `…__state_change_event__envelope_invariants`; U `test_state_change_event_envelope`, `test_outbox_row_written_in_the_same_transaction` | ✅ |
| 21 | 〃 | Acceptance publishes a create event | C `…__create_event__envelope_invariants`; U `test_create_event_envelope` | ✅ |
| 22 | 〃 | A registered listener receives the event | U `test_state_change_event_envelope` (publication leg). **Listener-delivery leg is deploy-gated** — it requires the deployed event-hub + a registered listener (task 8.4); not silently skipped, see note below. | ⚠️ |
| 23 | Order retrieval follows TMF630 conventions | Collection retrieval is paginated with totals | C `…__collection_retrieval__paginated_with_totals`; U `test_collection_retrieval_is_paginated_with_totals`, `test_list_orders_newest_first_with_totals` | ✅ |
| 24 | 〃 | Collection is filterable by state | C `…__collection_filterable__state`; U `test_collection_is_filterable_by_state`, `test_list_orders_state_filter_is_a_bound_parameter` | ✅ |
| 25 | 〃 | Read by id returns the order; unknown id returns 404 | C `…__read_by_id__unknown_returns_404`; U `test_read_by_id_returns_order_unknown_is_404` | ✅ |
| 26 | Order updates are limited to patchable fields | Merge-patch updates a patchable field | C `…__merge_patch__updates_patchable_field_only`; U `test_merge_patch_updates_a_patchable_field` | ✅ |
| 27 | 〃 | Patching a final-state order is rejected | C `…__patch_final_state__409_unchanged`; U `test_patching_a_final_state_order_is_rejected` | ✅ |
| 28 | Order item relationships are exposed per TMF622 | Create and read an item relationship | C `…__item_relationship__create_and_read_both_sides`; U `test_create_and_read_an_item_relationship` | ✅ |
| 29 | 〃 | Relationship to a missing item is rejected | C `…__item_relationship__missing_item_400_nothing_stored`; U `test_relationship_to_missing_item_is_rejected` | ✅ |
| 30 | Order commands require order-intake authorization | Unauthenticated submission is rejected | C `…__unauthenticated__401_tmf_shape_no_order`; U `test_missing_token_returns_401_tmf_error` | ✅ |
| 31 | 〃 | Caller without order-intake authorization is forbidden | C `…__caller_without_action__403_no_order`; S `test_d_user_without_action_denied_403`; U `test_caller_without_the_action_is_403` | ✅ |
| 32 | 〃 | Authorized machine caller is accepted | C `…__authorized_machine_caller__201`; S `test_d_machine_caller_accepted_on_command` | ✅ |
| 33 | Catalog unavailability fails order intake cleanly | Catalog unavailable fails intake cleanly and a retry creates one order | C `…__catalog_unavailable__503_nothing_stored_retry_one_order`; U `test_catalog_503_then_same_key_retry_creates_exactly_one_order`, `test_catalog_503_is_transient` | ✅ |
| 34 | Fulfillment status reports advance order state | First activity report advances the order to inProgress | C `…__first_activity__advances_to_in_progress_one_event`; U `test_first_activity_advances_to_in_progress` | ✅ |
| 35 | 〃 | Report for an unknown order is rejected | C `…__report_unknown_order__404`; U `test_report_for_unknown_order_is_404` | ✅ |
| 36 | 〃 | Redelivered report changes nothing | C `…__redelivered_report__no_change_no_second_event`; U `test_redelivered_report_changes_nothing` | ✅ |

**Scenario 22 note.** The product-ordering component's obligation is to *publish* the event with
the correct CloudEvents envelope through the transactional outbox — that leg is fully covered
(unit `test_state_change_event_envelope`, `test_outbox_row_written_in_the_same_transaction`;
contract `…__state_change_event__envelope_invariants`). The *listener-receives-the-event* leg is
the event-hub component's delivery behaviour and can only be exercised end-to-end against the
deployed hub with a registered listener — task **8.4** (deploy-gated). It is marked ⚠️, not
silently dropped, and is not a defect in this change.

**Contract conformance (Schemathesis).** The suite also runs Schemathesis against all 11
operations of `contracts/openapi/product-ordering.yaml`. 10/11 conform; `POST /productOrder`
fails with **ST103 Undocumented status code** — see DEF-PO-01.

---

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| Contract (new, C) | `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -q` | 58 | **1** | 0 | ~15 s |
| Security (new, S) | `uv run pytest tests/security/test_product_ordering_security.py -q` | 26 | 0 | 0 | ~0.8 s |
| Security — full dir | `uv run pytest tests/security -q` | 83 | 0 | 2 (cloud-marked) | ~53 s |
| 12-month (new, M) | `uv run pytest tests/integration/test_product_ordering_12month.py -q` | 6 | 0 | 0 | ~0.5 s |
| Catalog transport (new, U) | `uv run pytest services/product-ordering/tests/test_catalog_transport.py -q` | 4 | 0 | 0 | ~2.1 s |
| Service unit (U, full) | `uv run pytest services/product-ordering/tests -q` | 297 | 0 | 0 | ~5.4 s |
| New modules together | C + S + M in one run | 90 | **1** | 0 | ~15.5 s |

The single failure in every run is the same test:
`test_product_ordering_api_conforms_to_contract[product_ordering][POST /productOrder]`
(Schemathesis ST103) — DEF-PO-01. It is **not flaky**: it fails deterministically on every run
and reproduces from the curl below. No other test failed; no flaky tests were observed.

The full `tests/security` directory is green (83 passed, 2 skipped) — the new security module
introduces no interference in a security-only run. (Pre-existing board m-0200: a *combined*
`tests/contract tests/security` run has an authenticate-fake interference; the new harness
exposes `caller_injection()` for insulation and security-only runs are green.)

---

## Coverage

`uv run pytest services/product-ordering/tests -q --cov=product_ordering --cov-report=term`
→ **297 passed**, package total **92%** line coverage (threshold 80% — **met**).

| Module | Stmts | Miss | Cover |
|---|---|---|---|
| `product_ordering/__init__.py` | 0 | 0 | 100% |
| `product_ordering/accept.py` | 185 | 25 | 86% |
| `product_ordering/cancellation.py` | 96 | 11 | 89% |
| `product_ordering/catalog_client.py` | 125 | 8 | **94%** |
| `product_ordering/config.py` | 13 | 0 | 100% |
| `product_ordering/consumer.py` | 72 | 5 | 93% |
| `product_ordering/deps.py` | 49 | 4 | 92% |
| `product_ordering/domain.py` | 122 | 9 | 93% |
| `product_ordering/events.py` | 57 | 6 | 89% |
| `product_ordering/m2m.py` | 41 | 1 | 98% |
| `product_ordering/orders.py` | 209 | 21 | 90% |
| `product_ordering/relationships.py` | 95 | 13 | 86% |
| `product_ordering/reports.py` | 97 | 4 | 96% |
| `product_ordering/repository.py` | 166 | 7 | 96% |
| `product_ordering/router.py` | 78 | 5 | 94% |
| **TOTAL** | **1405** | **119** | **92%** |

Every module is ≥ 86%. The one module previously below threshold — `catalog_client.py` (70%, the
real-`http.client` `_BoundedTransport` flagged in board m-0289) — was closed to **94%** by the new
`services/product-ordering/tests/test_catalog_transport.py` (local `http.server`, no AWS/network:
200+body, non-200, bounded-read oversize guard, header forwarding).

---

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| DEF-PO-01 | **major** | Contract conformance — `POST /productOrder` (affects scenario 17/19 revision path) | `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -q` (fails deterministically) | `POST /productOrder` documents a `404` response, because the operation description and the spec say a revision referencing an unknown order is a TMF `404` | Schemathesis **ST103 Undocumented status code**: received `404`, documented `201, 400, 401, 403, 409, 500, 503` | `contracts/openapi/product-ordering.yaml` — `POST /productOrder` `responses` block (lines ~322-408) omits `"404": $ref NotFound` | **technical-designer** |

### DEF-PO-01 detail

- **The implementation is correct; the contract is incomplete.** The `createProductOrder`
  operation description (`contracts/openapi/product-ordering.yaml` line 224) states: *"A reference
  to an unknown order is a TMF `404`."* The spec (scenario "Revise an in-progress order" and the
  revision requirement) agrees. The handler raises `TmfApiError(TmfErrorKind.NOT_FOUND)` → `404`
  for a revision whose `orderRelationship` references an unknown order. But the `responses` block
  for `POST /productOrder` (lines 322-408) lists only `201, 400, 401, 403, 409, 500, 503` — **no
  `404`**. Every other operation that can 404 (`/productOrder/{id}`, `…/fulfillmentStatusReport`,
  `…/hold`, `…/unhold`, `…/productOrderItemRelationship`, `POST /cancelProductOrder`) *does*
  document `"404": $ref "#/components/responses/NotFound"`. This one is the outlier.
- **Why it matters:** AGENTS.md §8.1 is contract-first — a hand-written model (or contract) that
  drifts from behaviour is a defect. Schemathesis ST103 is exactly this drift. The fix is a
  one-line contract addition; the test-engineer cannot edit `contracts/**` (edit scope denies it),
  so the Schemathesis test is left **honestly failing** — no check exclusion, no `xfail`, no
  workaround.
- **Falsifying case (Schemathesis-generated):** a create carrying an `orderRelationship` with
  `relationshipType: "supplements"` referencing unknown order
  `a1b2c3d4-0000-4000-8000-000000000001`.
- **Reproduce (curl from the Schemathesis output):**

  ```bash
  curl -X POST -H 'Authorization: <m2m-token>' -H 'Idempotency-Key: k1' \
    -H 'Content-Type: application/json' \
    -d '{"@type":"ProductOrder","externalId":[{"@type":"ExternalIdentifier","owner":"cpq-simulator","externalIdentifierType":"ProductOrder","id":"ext-2"}],"productOrderItem":[{"id":"1","action":"modify","product":{"@type":"Product","productSpecification":{"id":"6b1c2d3e-0000-4000-8000-000000000001","version":"1","@type":"ProductSpecificationRef"}}}],"orderRelationship":[{"id":"a1b2c3d4-0000-4000-8000-000000000001","relationshipType":"supplements","@type":"OrderRelationship"}]}' \
    <base-url>/tmf-api/productOrderingManagement/v5/productOrder
  # → 404 {"code":"404","reason":"NotFound","status":"404"}  (undocumented)
  ```

- **Fix (owner technical-designer):** add to the `POST /productOrder` `responses` block:

  ```yaml
        "404":
          $ref: "#/components/responses/NotFound"
  ```

  Then re-run the contract suite; the Schemathesis case should pass and task 8.1 can be ticked.

### Dependency audits (task 8.6)

- **pip-audit** (`uv run --with pip-audit pip-audit`): **No known vulnerabilities found.** The
  listed "skip reasons" are the repo's own local `galaxy-*` workspace packages (not on PyPI) —
  expected, not vulnerabilities.
- **npm audit**: **22 vulnerabilities (1 low, 18 moderate, 3 high)**, all in `tar`, reached only via
  `skills` → `@fission-ai/openspec@2.3.0` — a **dev tool**, not shipped runtime code. These are
  **pre-existing**: `package.json`/`package-lock.json` were last touched in `b238a1f` (the factory
  board commit), before this change; `add-product-ordering` did not modify npm dependencies. The
  only remediation `npm audit` offers is `npm audit fix --force`, which **downgrades openspec to
  2.0.0** — a breaking change that conflicts with the AGENTS.md §3 pin of OpenSpec **2.3.0**.
  **Decision: do not run `--force`.** Recorded here with justification; recommend the factory track
  an openspec release that resolves the `tar` advisories, or accept the dev-tool risk for the
  showcase. This is **not** a defect in the change under test.

---

## Agent evals

**N/A — this change ships no ADK agents.** The proposal scope is the `product-ordering` component
(API, state machine, cancellation, revisions, events, retrieval, authorization). No
`agents/<agent>/evals/` sets are in scope, so there is nothing to run or mark pending. (If a
future change adds the order-intake agent, its eval set belongs in `agents/order-intake/evals/`.)

---

## Task disposition (build group 8)

| Task | Status | Note |
|---|---|---|
| 8.1 Contract tests (Schemathesis) | **NOT ticked** | Suite written and running; blocked by DEF-PO-01 (contract `404` gap). Tick once technical-designer fixes the contract and the suite is green. |
| 8.2 Security tests | **ticked** | 26 new tests pass; full `tests/security` green (83 passed, 2 cloud-skipped). |
| 8.3 12-month structural test | **ticked** | 6 tests pass (structural schema scan + aged-order read-back/list/cancel legs). |
| 8.4 Real-AWS / deploy-gated | **NOT ticked** | Deploy-gated; out of scope for this offline test pass. |
| 8.5 Traceability matrix + coverage ≥ 80% | **ticked** | 36/36 scenarios mapped; coverage 92% (≥ 80%). |
| 8.6 Dependency audits | **ticked** | pip-audit clean; npm audit characterized (pre-existing dev-tool risk, justified). |

---

## Verdict rationale

- **35 of 36 scenarios** have at least one passing automated test; scenario 22's publication leg is
  covered and its delivery leg is deploy-gated (8.4), marked not skipped.
- **Coverage 92%** on the changed package (≥ 80%), every module ≥ 86%.
- **All suites green except one deterministic failure** — the Schemathesis `POST /productOrder`
  case, which is a **contract defect (DEF-PO-01, major)** owned by technical-designer, not a
  product-code defect.
- Per the verdict rules, a PASS requires *no open major defects* and *all suites green*. An open
  major defect exists, so the verdict is **CHANGES_REQUESTED**: technical-designer adds the `404`
  response to `POST /productOrder`, the contract suite is re-run (plus the affected service suites
  for regression), and 8.1 is ticked.