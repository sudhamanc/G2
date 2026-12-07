# Test report: add-product-ordering

Verdict: **PASS**
Run: 2026-12-07 03:56 UTC · git `0631956` + task-8.4 test commit (branch `change/add-product-ordering`)
Scope: test hardening (tasks **8.1, 8.2, 8.3, 8.5, 8.6**) **and the real-AWS integration suite (task 8.4)**,
run against the deployed dev environment after the deploy stage (task 10.1).

The specs are the oracle. Every `#### Scenario:` in
`openspec/changes/add-product-ordering/specs/product-ordering/spec.md` (36 scenarios across 12
requirements) is mapped below to at least one automated test. **28 of the 36 scenarios now also have a
real-AWS leg** (`tests/integration/test_product_ordering_dev.py`, task 8.4); the remaining 8 are covered
by contract/unit/12-month tests that exercise the same observable behaviour offline (noted per row).

---

## Traceability

Legend — test locations:
- **C** = `tests/contract/test_product_ordering_contract.py` (Schemathesis, WSGI harness)
- **S** = `tests/security/test_product_ordering_security.py`
- **M** = `tests/integration/test_product_ordering_12month.py`
- **U** = `services/product-ordering/tests/*` (developer unit suite)
- **D** = `tests/integration/test_product_ordering_dev.py` (**real AWS, task 8.4** — new)

Result column: ✅ pass. All D tests ran against the deployed dev stack
(`Galaxy-dev-ProductOrdering` + catalog/simulator/event-hub/identity) with secrets read from Secrets
Manager at run time; **24/24 passed** (see Suites).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Orders accepted over sync+async, one idempotent handler | Sync submission creates the order | **D** `…__sync_submission__creates_order_201_acknowledged` (simulator `happy` → 201 `acknowledged`, retrievable, 3 places); C `…__sync_submission__creates_order_201_acknowledged`; U `test_sync_submission_creates_the_order` | ✅ |
| 2 | 〃 | Async submission with the same natural key returns the original result | **D** `…__async_same_natural_key__returns_original_result` (SQS intake → consumer dedupes, no second order); U `test_async_same_natural_key_returns_original_result`, `test_async_submission_creates_the_order` | ✅ |
| 3 | 〃 | Concurrent duplicates execute once | **D** `…__concurrent_duplicates__execute_once` (parallel sync+async, same `externalId` → exactly one order); U `test_concurrent_duplicates_execute_once` | ✅ |
| 4 | 〃 | Sync re-submission with the same key returns the original result | **D** `…__sync_resubmission__same_key_returns_original_result`; C `…__sync_resubmission__same_key_returns_original_result`; U `test_sync_resubmission_with_same_key_returns_original` | ✅ |
| 5 | Orders validated against the published catalog version | Order citing an unknown catalog version is rejected | C `…__unknown_catalog_version__400_naming_item_nothing_stored`; U `test_unknown_version_is_400_naming_the_item` *(no simulator scenario cites an unknown version; the D `invalid-payload` leg covers the non-active variant, #7)* | ✅ |
| 6 | 〃 | Invalid characteristic rejects the whole order | C `…__invalid_characteristic__400_whole_order_rejected`; U `test_bad_characteristic_is_400_naming_item_and_reason` *(offline-only leg)* | ✅ |
| 7 | 〃 | Order citing a non-active version is rejected | **D** `…__invalid_payload_draft_version__400_naming_item` (simulator `invalid-payload`, template re-pointed so item 2 cites a `draft` version → 400 naming the item, nothing stored); C `…__non_active_version__400_naming_state_nothing_stored`; U `test_draft_version_is_400_naming_the_state`, `test_non_active_version_is_400_naming_the_state` | ✅ |
| 8 | ProductOrder state machine follows TMF622 | Progression to inProgress on fulfillment start | **D** `…__status_report__advances_to_in_progress_one_event`; C `…__first_activity__advances_to_in_progress_one_event`; U `test_first_activity_advances_to_in_progress` | ✅ |
| 9 | 〃 | Transition from a final state is rejected | C `…__transition_from_final_state__409_state_unchanged`; U `test_disallowed_transitions_are_409`, `test_report_from_final_state_is_409` *(offline-only leg)* | ✅ |
| 10 | 〃 | An order open for over 12 months stays valid | M `test_12month__order_open_over_12_months_reads_back_valid`, `…_still_in_the_collection`, `…_cancelling_an_old_order_still_works` + structural `test_12month__no_migration_declares_a_ttl_or_expiry_column` | ✅ |
| 11 | 〃 | A held order is frozen until resumed | **D** `…__held_order__frozen_until_resumed` (hold → `held`; report while held → 409; unhold → `inProgress`); C `…__held_order__frozen_until_resumed`; U `test_held_order_is_frozen_until_resumed`, `test_any_state_changing_report_while_held_is_409` | ✅ |
| 12 | Cancellation follows the TMF622 cancellation flow | Cancel an in-flight order | **D** `…__cancellation_scenario__pending_then_confirmed_cancelled` (simulator `cancellation` → `pendingCancellation` + cancellation events → `cancellationConfirmed` → `cancelled`); C `…__cancel_in_flight__pending_cancellation_then_cancelled`; U `test_cancel_in_flight_order`, `test_cancellation_waits_for_confirmation_then_cancelled` | ✅ |
| 13 | 〃 | Cancel a completed order is rejected | C `…__cancel_completed__409_state_unchanged`; U `test_cancel_completed_order_is_rejected` *(offline-only leg)* | ✅ |
| 14 | 〃 | Cancellation of an order with no fulfillment work completes immediately | **D** `…__immediate_cancel__acknowledged_to_cancelled_events` (`acknowledged` → `cancelled` + all three events on the listener); C `…__immediate_cancel__acknowledged_to_cancelled_events`; U `test_immediate_cancel_of_acknowledged_order`, `test_cancel_acknowledged_order_is_immediate` | ✅ |
| 15 | 〃 | Cancellation waits for confirmation when work must stop | **D** `…__cancellation_scenario__pending_then_confirmed_cancelled` (order stays `pendingCancellation` until the confirming report); C `…__cancellation_waits__pending_cancellation_persists`; U `test_cancellation_waits_for_confirmation_then_cancelled`, `test_work_must_stop_then_assessment_complete` | ✅ |
| 16 | 〃 | Work past PONR is reported, not silently dropped | **D** `…__work_past_ponr__reported_not_dropped` (`pastPONR` report attaches the fact; `GET /cancelProductOrder/{id}` shows `pastPonrReport`; order not silently cancelled); C `…__work_past_ponr__reported_not_dropped`; U `test_work_past_ponr_is_reported_not_dropped` | ✅ |
| 17 | Revisions amend an in-flight order | Revise an in-progress order | **D** `…__revision__accepted_linked_both_orders` (simulator `revision` → accepted; `supplements` on the revision, `supplementedBy` on the original); C `…__revise_in_progress__accepted_linked_both_orders`; U `test_revision_of_in_flight_order_is_accepted_and_linked` | ✅ |
| 18 | 〃 | Revise a completed order is rejected | C `…__revise_completed__409_no_revision`; U `test_revision_of_final_state_order_is_409` *(offline-only leg)* | ✅ |
| 19 | 〃 | An invalid revision is rejected like an invalid order | C `…__invalid_revision__400_like_an_invalid_order` *(offline-only leg)* | ✅ |
| 20 | Every state change is published as an event | State change publishes exactly one event | **D** `…__status_report__advances_to_in_progress_one_event` (exactly one envelope, subject/extensions asserted); C `…__state_change_event__envelope_invariants`; U `test_state_change_event_envelope`, `test_outbox_row_written_in_the_same_transaction` | ✅ |
| 21 | 〃 | Acceptance publishes a create event | **D** `…__acceptance__publishes_create_event_on_listener` (exactly one `ProductOrderCreateEvent`, subject = order id); C `…__create_event__envelope_invariants`; U `test_create_event_envelope` | ✅ |
| 22 | 〃 | A registered listener receives the event | **D** `…__acceptance__publishes_create_event_on_listener` — **the listener-delivery leg, no longer blocked-on-redeploy** (EventHub m-0044/m-0045/m-0046 landed): a `component=product-ordering` listener (m-0082 caveat — source-prefix query, rule-activation probe) received the delivered envelope with subject/orderid/correlationid asserted. Publication leg: U `test_state_change_event_envelope`. | ✅ |
| 23 | Order retrieval follows TMF630 conventions | Collection retrieval is paginated with totals | **D** `…__collection_retrieval__paginated_with_totals` (`limit` cap + `X-Total-Count`/`X-Result-Count` consistent); C `…__collection_retrieval__paginated_with_totals`; U `test_collection_retrieval_is_paginated_with_totals`, `test_list_orders_newest_first_with_totals` | ✅ |
| 24 | 〃 | Collection is filterable by state | **D** `…__collection_filterable__state`; C `…__collection_filterable__state`; U `test_collection_is_filterable_by_state`, `test_list_orders_state_filter_is_a_bound_parameter` | ✅ |
| 25 | 〃 | Read by id returns the order; unknown id returns 404 | **D** `…__read_by_id__unknown_returns_404`; C `…__read_by_id__unknown_returns_404`; U `test_read_by_id_returns_order_unknown_is_404` | ✅ |
| 26 | Order updates are limited to patchable fields | Merge-patch updates a patchable field | **D** `…__merge_patch__updates_patchable_field_only` (date updated, format-agnostic compare; state/externalId unchanged); C `…__merge_patch__updates_patchable_field_only`; U `test_merge_patch_updates_a_patchable_field` | ✅ |
| 27 | 〃 | Patching a final-state order is rejected | **D** `…__patch_final_state__409_unchanged`; C `…__patch_final_state__409_unchanged`; U `test_patching_a_final_state_order_is_rejected` | ✅ |
| 28 | Order item relationships are exposed per TMF622 | Create and read an item relationship | **D** `…__item_relationship__create_and_read_both_sides` (201 + readable from both items via the either-side filter); C `…__item_relationship__create_and_read_both_sides`; U `test_create_and_read_an_item_relationship` | ✅ |
| 29 | 〃 | Relationship to a missing item is rejected | **D** `…__item_relationship__missing_item_400_nothing_stored`; C `…__item_relationship__missing_item_400_nothing_stored`; U `test_relationship_to_missing_item_is_rejected` | ✅ |
| 30 | Order commands require order-intake authorization | Unauthenticated submission is rejected | **D** `…__unauthenticated__401_tmf_shape_no_order`; C `…__unauthenticated__401_tmf_shape_no_order`; U `test_missing_token_returns_401_tmf_error` | ✅ |
| 31 | 〃 | Caller without order-intake authorization is forbidden | **D** `…__caller_without_action__403_no_order` (real Cedar: `galaxy-pm` without `manageProductOrder` → 403); C `…__caller_without_action__403_no_order`; S `test_d_user_without_action_denied_403`; U `test_caller_without_the_action_is_403` | ✅ |
| 32 | 〃 | Authorized machine caller is accepted | **D** `…__authorized_machine_caller__201` (CPQ-simulator M2M client → 201); C `…__authorized_machine_caller__201`; S `test_d_machine_caller_accepted_on_command` | ✅ |
| 33 | Catalog unavailability fails order intake cleanly | Catalog unavailable fails intake cleanly and a retry creates one order | **D** `…__catalog_unavailable__503_nothing_stored_retry_one_order` (harness override of `GALAXY_CATALOG_API_URL`, restored in `finally` per m-0322; 503 `CatalogUnavailable`, nothing stored; same-key retry → exactly one order); C `…__catalog_unavailable__503_nothing_stored_retry_one_order`; U `test_catalog_503_then_same_key_retry_creates_exactly_one_order`, `test_catalog_503_is_transient` | ✅ |
| 34 | Fulfillment status reports advance order state | First activity report advances the order to inProgress | **D** `…__status_report__advances_to_in_progress_one_event`; C `…__first_activity__advances_to_in_progress_one_event`; U `test_first_activity_advances_to_in_progress` | ✅ |
| 35 | 〃 | Report for an unknown order is rejected | C `…__report_unknown_order__404`; U `test_report_for_unknown_order_is_404` *(offline-only leg)* | ✅ |
| 36 | 〃 | Redelivered report changes nothing | **D** `…__redelivered_report__no_change_no_second_event` (same `Idempotency-Key` → original result, no state change, no second event on the listener); C `…__redelivered_report__no_change_no_second_event`; U `test_redelivered_report_changes_nothing` | ✅ |

**Scenario 22 note (resolved).** The listener-delivery leg was deploy-gated in the build-stage report
(⚠️). The EventHub redeploy (m-0044/m-0045/m-0046, Migration Plan step 0) landed, and the D suite now
proves it end-to-end against the live bus: a freshly-registered `component=product-ordering` listener
(the reliable source-prefix query per m-0082, with a rule-activation probe) received the
`ProductOrderCreateEvent` with `subject` = order id and the `orderid`/`correlationid` extensions
populated. The leg is **run, not skipped**.

**Contract conformance (Schemathesis).** The suite runs Schemathesis against all 11 operations of
`contracts/openapi/product-ordering.yaml`. **59/59 pass** — DEF-PO-01 (the missing `404` on
`POST /productOrder`) was fixed by technical-designer in `6e35054` and verified by code-reviewer
(m-0300/m-0310); re-run here: green, ST103 clean.

---

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| **Real-AWS integration (new, D — task 8.4)** | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_product_ordering_dev.py -q` | **24** | 0 | 0 | ~175 s |
| Contract (C) | `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -q` | 59 | 0 | 0 | ~17 s |
| Security — product-ordering (S) | `uv run pytest tests/security/test_product_ordering_security.py -q` | 26 | 0 | 0 | ~0.7 s |
| Security — full dir | `uv run pytest tests/security -q` (build-stage run) | 83 | 0 | 2 (cloud-marked) | ~53 s |
| 12-month (M) | `uv run pytest tests/integration/test_product_ordering_12month.py -q` | 6 | 0 | 0 | ~0.7 s |
| Catalog transport (U) | `uv run pytest services/product-ordering/tests/test_catalog_transport.py -q` | 4 | 0 | 0 | ~2.1 s |
| Service unit (U, full) | `uv run pytest services/product-ordering/tests -q` | 299 | 0 | 0 | ~5.1 s |
| Spec validation | `npx openspec validate add-product-ordering --strict` | valid | — | — | — |
| Lint/format (D) | `uv run ruff check` + `ruff format --check` on the new suite | clean | — | — | — |

**Real-AWS run history (task 8.4).** First run: 21 passed / 3 failed. The three failures were
**deterministic bugs in the test harness, not product defects** — (1) a date comparison that required
the `Z` suffix where the API echoes `+00:00` (same instant); (2) an assertion that called `.get()` on
the item-relationship list response, which is a bare JSON list; (3) a 3-tuple unpack of the 2-value
`_report` helper. All three were fixed in the suite (format-agnostic date compare via `_parse_ts`,
list-shape-tolerant extraction, corrected unpacking) and the three tests pass. A full re-run of the
suite: **24/24 passed (174.80 s)** — no flaky tests observed; every failure was deterministic and
reproduced on the first run.

The suite is re-runnable against a dirty dev state: every idempotency key / `externalId` / listener
consumer id is prefixed with a per-run uuid; the throwaway listener is unregistered and every seeded
order is deleted via admin DSQL in teardown; the simulator's run configuration is restored. (The
seeded catalog specifications remain — an `active` version cannot be deleted by design, the same
accepted residue as the task-10.2 smoke.)

---

## Coverage

`uv run pytest services/product-ordering/tests -q --cov=product_ordering --cov-report=term`
→ **299 passed**, package total **92%** line coverage (threshold 80% — **met**).

| Module | Stmts | Miss | Cover |
|---|---|---|---|
| `product_ordering/__init__.py` | 0 | 0 | 100% |
| `product_ordering/accept.py` | 178 | 14 | 92% |
| `product_ordering/cancellation.py` | 96 | 11 | 89% |
| `product_ordering/catalog_client.py` | 125 | 8 | **94%** |
| `product_ordering/config.py` | 13 | 0 | 100% |
| `product_ordering/consumer.py` | 72 | 5 | 93% |
| `product_ordering/deps.py` | 49 | 4 | 92% |
| `product_ordering/domain.py` | 122 | 9 | 93% |
| `product_ordering/events.py` | 57 | 6 | 89% |
| `product_ordering/m2m.py` | 41 | 1 | 98% |
| `product_ordering/orders.py` | 209 | 21 | 90% |
| `product_ordering/relationships.py` | 99 | 13 | 87% |
| `product_ordering/reports.py` | 97 | 4 | 96% |
| `product_ordering/repository.py` | 166 | 7 | 96% |
| `product_ordering/router.py` | 78 | 5 | 94% |
| **TOTAL** | **1402** | **108** | **92%** |

Every module is ≥ 87%.

---

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| DEF-PO-01 | ~~major~~ **fixed** | Contract conformance — `POST /productOrder` | `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -q` | `POST /productOrder` documents the `404` the revision path returns | **Fixed** in `6e35054` (technical-designer, m-0300; verified code-reviewer m-0310): `"404": $ref NotFound` added to the `POST /productOrder` responses block. Re-run: **59/59 pass**, ST103 clean. | `contracts/openapi/product-ordering.yaml` | technical-designer (closed) |

**No open defects.** The three first-run failures of the real-AWS suite were test-harness bugs (see
Suites), fixed in the suite itself — no production-code defect was found by task 8.4. The real-AWS run
exercised real IAM (Cedar allow/deny), real DSQL, real Cognito/Cognito M2M, the real SQS intake
consumer and the real EventBridge listener path — the m-0015/m-0082 lessons — and found no gap.

### Dependency audits (task 8.6, build-stage result carried forward)

- **pip-audit**: no known vulnerabilities (the listed skip reasons are the repo's own local `galaxy-*`
  workspace packages, not on PyPI).
- **npm audit**: 22 vulnerabilities (1 low, 18 moderate, 3 high), all in `tar` via
  `skills` → `@fission-ai/openspec@2.3.0` — a **dev tool**, pre-existing (last touched `b238a1f`,
  before this change), and the only offered remediation (`--force`) would downgrade OpenSpec below the
  AGENTS.md §3 pin of 2.3.0. **Decision: do not run `--force`** — recorded with justification; not a
  defect in this change.

---

## Agent evals

**N/A — this change ships no ADK agents.** The proposal scope is the `product-ordering` component
(API, state machine, cancellation, revisions, events, retrieval, authorization). No
`agents/<agent>/evals/` sets are in scope. (If a future change adds the order-intake agent, its eval
set belongs in `agents/order-intake/evals/`.)

---

## Task disposition (group 8)

| Task | Status | Note |
|---|---|---|
| 8.1 Contract tests (Schemathesis) | **ticked** | 59/59 pass; DEF-PO-01 fixed (`6e35054`) and verified. |
| 8.2 Security tests | **ticked** | 26 product-ordering tests pass; full `tests/security` green (83 passed, 2 cloud-skipped). |
| 8.3 12-month structural test | **ticked** | 6 tests pass (structural schema scan + aged-order read-back/list/cancel legs). |
| 8.4 Real-AWS / deploy-gated | **ticked** | `tests/integration/test_product_ordering_dev.py` — **24/24 pass against dev**; secrets from Secrets Manager at run time; listener-delivery leg run (not skipped); teardown deletes seeded orders via admin DSQL. |
| 8.5 Traceability matrix + coverage ≥ 80% | **ticked** | 36/36 scenarios mapped (28 with a real-AWS leg); coverage 92% (≥ 80%). |
| 8.6 Dependency audits | **ticked** | pip-audit clean; npm audit characterized (pre-existing dev-tool risk, justified). |

---

## Verdict rationale

- **36 of 36 scenarios** have at least one passing automated test; **28 also have a real-AWS leg**,
  including the previously deploy-gated listener-delivery leg (scenario 22), which is now **run, not
  skipped**.
- **Coverage 92%** on the changed package (≥ 80%), every module ≥ 87%.
- **All suites green**: real-AWS 24/24, contract 59/59, security 26/26 (83/83 full dir), 12-month 6/6,
  service unit 299/299; `openspec validate --strict` valid; lint/format clean.
- **No open blocker or major defects** (DEF-PO-01 fixed and verified).
- Per the verdict rules, the verdict is **PASS**.