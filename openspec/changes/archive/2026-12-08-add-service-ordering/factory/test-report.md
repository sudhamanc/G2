# Test report: add-service-ordering

Verdict: **PASS** (regression-verified after review-cycle-1 fixes — see "Regression re-run"; real-AWS suite **22/22 green** post-deploy — see "Real-AWS integration suite" at the end)
Run: 2026-12-07 05:47 UTC · git `c56dc64` + task-8 test-hardening commit (branch `change/add-service-ordering`)
Regression re-run: 2026-12-07 · git `54560aa` (after fixes `5b142ee`, `d1f8b15`, `ddc5fa0`) — all green
Real-AWS run: 2026-12-08 · git `588cc8b` — **22/22 passed** (task 8.3 ticked)
Scope: test hardening (tasks **8.1, 8.2, 8.4, 8.5**) and the real-AWS integration suite (**task 8.3**,
written now, run after the deploy stage task 10.1 — its task stays unticked until then).

The specs are the oracle. Every `#### Scenario:` in
`openspec/changes/add-service-ordering/specs/service-ordering/spec.md` (32 scenarios across 9
requirements) is mapped below to at least one automated test. **30 of the 32 scenarios have a
real-AWS leg** (`tests/integration/test_service_ordering_dev.py`, task 8.3 — written, runs after
deploy); the remaining 2 (#4 identical-data determinism, #21 invalid-transition rejection) are
covered by contract/unit tests that exercise the same observable behaviour offline (noted per row).

---

## Traceability

Legend — test locations:
- **C** = `tests/contract/test_service_ordering_contract.py` (Schemathesis + explicit shape tests, WSGI harness `service_ordering_wsgi.py`)
- **S** = `tests/security/test_service_ordering_security.py`
- **U** = `services/service-ordering/tests/*` (developer unit suite + the new `test_clients_transport.py`)
- **D** = `tests/integration/test_service_ordering_dev.py` (**real AWS, task 8.3** — new; runs after deploy)

Result column: ✅ pass (local suites run; D legs are written and run post-deploy).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Product orders are decomposed into service orders | Decomposition produces traceable service orders | **D** `…__sync_trigger__traceable_per_site_service_order_create_event` (items record source item id + rule version); C `…__decomposition__produces_traceable_service_orders`; U `test_decomposition_produces_traceable_service_orders` | ✅ |
| 2 | 〃 | Multi-site order decomposes per site | **D** `…__sync_trigger__traceable_per_site_service_order_create_event` (3 per-site CFS items, one per site, no merge); C `…__multi_site__decomposes_per_site`; U `test_multi_site_order_decomposes_per_site` | ✅ |
| 3 | 〃 | Mapped characteristics are carried onto the service order items | **D** `…__sync_trigger__…` (CFS items carry `bandwidthMbps` 1000); C `…__mapped_characteristics__carried_onto_items`; U `test_mapped_characteristics_are_carried_onto_items` | ✅ |
| 4 | 〃 | Same order data decomposes identically | C `…__same_order_data__decomposes_identically`; U `test_same_order_data_decomposes_identically` *(offline-only leg — determinism is a pure-domain property)* | ✅ |
| 5 | Decomposition is idempotent under redelivery | Acceptance event triggers decomposition asynchronously | **D** `…__async_channel__service_orders_created_create_event` (hub event → consumer → service orders + create event); U `test_acceptance_event_triggers_decomposition_asynchronously` | ✅ |
| 6 | 〃 | Sync trigger returns the original result | **D** `…__duplicate_sync_command__original_result_no_second_set`; C `…__sync_trigger__returns_original_result`; U `test_sync_trigger_returns_the_original_result`, `test_unique_violation_returns_original_no_second_event` | ✅ |
| 7 | 〃 | Duplicate acceptance event creates no duplicates | **D** `…__redelivered_event__no_duplicates` (fresh eventId → unique-run guard, set unchanged, no second event); U `test_async_duplicate_event_creates_no_duplicates`, `test_redelivered_event_with_new_event_id_resolves_to_original_run`, `test_duplicate_acceptance_event_creates_no_duplicates` | ✅ |
| 8 | 〃 | Concurrent triggers execute once | **D** `…__concurrent_triggers__execute_once` (sync command + async auto-trigger → exactly one set, same result); U `test_unique_violation_returns_original_no_second_event` *(unit level)* | ✅ |
| 9 | Decomposition failures are reported, not silent | Missing rule fails decomposition visibly | **D** `…__missing_rule__400_failed_event_report_retrievable` (400 naming item, no service orders, one `DecompositionFailedEvent`); C `…__missing_rule__fails_visibly_report_retrievable`; U `test_missing_rule_fails_decomposition_visibly`, `test_failure_reason_no_active_rule` | ✅ |
| 10 | 〃 | Condition matching no item fails decomposition | **D** `…__condition_mismatch__400_no_service_orders`; C `…__condition_mismatch__fails_naming_item`; U `test_condition_matching_no_item_fails_decomposition`, `test_failure_reason_no_applicable_rule` | ✅ |
| 11 | 〃 | Non-fulfillable target fails decomposition | **D** `…__non_fulfillable_target__400_naming_spec` (names the spec); C `…__non_fulfillable_target__fails_naming_spec`; U `test_non_fulfillable_target_fails_decomposition`, `test_failure_reason_not_fulfillable` | ✅ |
| 12 | 〃 | Failure report is retrievable per product order | **D** `…__missing_rule__400_failed_event_report_retrievable` (`GET /decomposition/{po}` → failed, names item + reason); C `…__missing_rule__fails_visibly_report_retrievable`; U `test_failure_report_is_retrievable_per_product_order` | ✅ |
| 13 | Product order revisions propagate to service orders before PONR | Pre-PONR revision updates service orders | **D** `…__revision__pre_ponr_updated_post_ponr_reported` (phase A: items updated, traceable to revision id); U `test_pre_ponr_revision_updates_service_orders`, `test_diff_pre_ponr_changes_update_in_place_stamped` | ✅ |
| 14 | 〃 | Post-PONR work is reported, not silently changed | **D** `…__revision__pre_ponr_updated_post_ponr_reported` (phase B: past-PONR item reported, not modified); U `test_post_ponr_work_is_reported_not_silently_changed`, `test_diff_post_ponr_items_are_never_modified` | ✅ |
| 15 | 〃 | Revision on an order fully past PONR is reported as not amendable | **D** `…__revision_fully_past_ponr__reported_not_amendable` (outcome `reported`, nothing modified); U `test_revision_fully_past_ponr_is_reported_not_amendable`, `test_diff_all_past_ponr_is_reported_not_amendable` | ✅ |
| 16 | Product order cancellation propagates to service orders | Cancellation propagates before PONR | **D** `…__cancellation_event__pending_then_confirmed_cancelled` (cancel event → `pendingCancellation` + events → `cancellationConfirmed` → `cancelled`); C `…__cancel_in_progress__pending_cancellation`; U `test_cancellation_propagates_before_ponr`, `test_direct_cancel_of_in_progress_order_moves_to_pending`, `test_in_progress_moves_to_pending_cancellation` | ✅ |
| 17 | 〃 | Cancellation of service orders with no fulfillment work completes immediately | **D** `…__immediate_cancel__acknowledged_to_cancelled_events` (`acknowledged` → `cancelled` + three events); C `…__cancel_acknowledged__immediate_cancelled_events`; U `test_cancellation_of_no_fulfillment_work_completes_immediately`, `test_direct_cancel_of_acknowledged_order_completes_immediately`, `test_immediate_cancel_writes_three_rows_in_one_transaction` | ✅ |
| 18 | 〃 | Work past PONR is reported, not silently cancelled | **D** `…__cancel_past_ponr__reported_not_cancelled` (`pastPonrReport` retrievable, state unchanged); C `…__cancel_past_ponr__reported_not_cancelled`; U `test_work_past_ponr_is_reported_not_silently_cancelled`, `test_direct_cancel_blocked_by_ponr_reports_not_cancels`, `test_ponr_blocked_row` | ✅ |
| 19 | Service order state machine follows TMF641 and publishes events | Creation publishes exactly one create event | **D** `…__sync_trigger__…` + `…__async_channel__…` (exactly one `ServiceOrderCreateEvent`, subject/extensions asserted); C `…__creation__publishes_exactly_one_create_event`; U `test_create_event_envelope` | ✅ |
| 20 | 〃 | State change publishes exactly one event | **D** `…__status_report__one_event_with_request_correlation` (exactly one `ServiceOrderStateChangeEvent`, correlationid = request's); C `…__state_change__publishes_exactly_one_event`; U `test_state_change_event_envelope` | ✅ |
| 21 | 〃 | Invalid transition is rejected | C `…__invalid_transition__409_state_unchanged` (409 TMF shape, state unchanged, no event); U `test_disallowed_edges_raise_409`, `test_final_states_have_no_outgoing_edges`, `test_rejected_transition_writes_nothing` *(offline-only leg)* | ✅ |
| 22 | 〃 | A held service order is frozen until resumed | **D** `…__held_order__frozen_until_resumed` (hold → report 409 → unhold); C `…__held_order__frozen_until_resumed`; U `test_held_service_order_is_frozen_until_resumed`, `test_held_rejects_every_state_changing_report` | ✅ |
| 23 | 〃 | First fulfillment activity advances the service order | **D** `…__status_report__one_event_with_request_correlation` (`acknowledged` → `inProgress` + event); C `…__first_activity__advances_to_in_progress`; U `test_first_fulfillment_activity_advances_the_service_order`, `test_signal_mapping` | ✅ |
| 24 | 〃 | Redelivered fulfillment report changes nothing | **D** `…__redelivered_report__no_change_no_second_event` (same key → original result, no second event); C `…__redelivered_report__changes_nothing`; U `test_redelivered_fulfillment_report_changes_nothing` | ✅ |
| 25 | Service order retrieval follows TMF630 conventions | Collection retrieval is paginated with totals | **D** `…__collection__paginated_filtered_read_by_id_unknown_404` (`limit` cap + `X-Total-Count`/`X-Result-Count` consistent); C `…__collection__paginated_with_totals`; U `test_collection_retrieval_is_paginated_with_totals` | ✅ |
| 26 | 〃 | Collection is filterable by product order | **D** `…__collection__paginated_filtered_read_by_id_unknown_404`; C `…__collection__filterable_by_product_order`; U `test_collection_is_filterable_by_product_order` | ✅ |
| 27 | 〃 | Read by id returns the order; unknown id returns 404 | **D** `…__collection__paginated_filtered_read_by_id_unknown_404`; C `…__read_by_id__unknown_returns_404`; U `test_read_by_id_returns_the_order`, `test_read_by_unknown_id_returns_404` | ✅ |
| 28 | Catalog unavailability fails decomposition cleanly | Catalog unavailable fails cleanly and a retry creates one set | **D** `…__catalog_unavailable__503_retry_one_set` (harness override of `GALAXY_SERVICE_CATALOG_API_URL`, restored in `finally` per m-0322; 503 `DependencyUnavailable`, nothing stored; retry → exactly one set); C `…__catalog_unavailable__503_nothing_stored_retry_one_set`; U `test_catalog_unavailable_fails_cleanly_and_retry_creates_one_set`, `test_503_is_transient` | ✅ |
| 29 | Service-order commands require service-ordering authorization | Unauthenticated trigger is rejected | **D** `…__unauthenticated__401_tmf_shape_no_service_order`; C `…__unauthenticated__401_tmf_shape_no_state_change`; U `test_missing_token_is_401_tmf_shape_no_state_change` | ✅ |
| 30 | 〃 | Caller without service-ordering authorization is forbidden | **D** `…__caller_without_action__403_command_200_read` (real Cedar: `galaxy-pm` without `manageServiceOrder` → 403); C `…__caller_without_action__403_nothing_created`; S `test_d_user_without_action_denied_403`; U `test_authenticated_caller_without_the_action_is_403` | ✅ |
| 31 | 〃 | Authorized machine caller is accepted | **D** `…__authorized_machine_caller__201` (service-ordering M2M client → 201); C `…__authorized_machine_caller__201`; S `test_d_machine_caller_accepted_on_command`; U `test_authorized_machine_caller_is_accepted` | ✅ |
| 32 | 〃 | Any authenticated caller can read | **D** `…__caller_without_action__403_command_200_read` (PM reads collection 200 — auth-only, D13); C `…__any_authenticated_caller__can_read`; S `test_d_reads_require_no_cedar_but_a_token`; U `test_reads_require_no_cedar_call` | ✅ |

**Threat-model hardening (beyond the spec scenarios), all covered:**

| Finding | Test(s) | Result |
|---|---|---|
| TM-SO-01 (stale-event decomposition of a cancelled/terminal order) | U `test_state_gate_sync_is_409`, `test_state_gate_async_is_a_permanent_no_op`, `test_state_gate_blocks_cancellation_and_final_states`, `test_state_gate_message_names_the_order_state` | ✅ |
| TM-SO-02 (`productOrderId` format / traversal) | U `test_traversal_shaped_product_order_id_is_rejected_at_every_boundary`, `test_async_non_uuid_orderid_is_permanent`, `test_valid_uuid_passes_and_canonicalises`; S `test_f_*` (sync body / run path / collection filter / async orderid); C `…__non_uuid_product_order_id_400`, `…__decomposition_run__non_uuid_path_400` | ✅ |
| T-5/T-6 (mass assignment on the closed payloads) | S `test_a_*` (decomposition/cancel/report/PATCH); C `…__closed_payload_400_naming_key`, `…__patch__mass_assignment_400_naming_key`; U `test_decomposition_command_is_closed`, `test_mass_assignment_keys_are_400_in_every_state` | ✅ |
| T-7 (SQL injection; `fields=` never in SQL text) | S `test_b_*`, `test_e_fields_projection_does_not_change_sql_text`; U `test_filter_and_path_values_are_bound_parameters`, `test_fields_selection_never_reaches_sql`, `test_unknown_fields_attribute_is_400_never_in_sql` | ✅ |
| T-9/T-10 (M2M secret never leaks) | S `test_c_sentinel_secret_never_leaks_on_token_exchange_failure`, `test_c_sentinel_secret_absent_from_failure_responses`, `test_c_outbox_rows_carry_no_secrets`; U `test_secret_is_never_logged`, `test_token_exchange_error_does_not_echo_the_request` | ✅ |
| T-2/T-3 (authorization; publisher impersonation) | S `test_d_*`; **D** `…__publisher_impersonation__rejected_at_hub_boundary` (real hub boundary rejects the service-ordering client claiming `source: urn:galaxy:product-ordering`); U `test_policy_service_unavailable_is_503_fail_closed` | ✅ |
| T-11 (policy outage fails closed) | C `…__policy_unavailable__503_fail_closed`; S `test_d_policy_unavailable_fails_closed_503`; U `test_policy_service_unavailable_is_503_fail_closed` | ✅ |
| Client transport + error paths (T-8/T-18) | U `test_clients_transport.py` (14 tests — real `http.client` transport against a local `http.server`: 200/non-200/oversize/header+body forwarding, base-URL validation, malformed-body outage, spec cache) | ✅ |

**Contract conformance (Schemathesis).** The suite runs Schemathesis against all 10 operations of
`contracts/openapi/service-ordering.yaml` (via the `service_ordering_wsgi.py` harness). **69/69 pass**
(10 generated + 59 explicit shape tests). `unsupported_method`, `ignored_auth` and
`positive_data_acceptance` are excluded with the documented rationale (the router answers undeclared
methods with a TMF 404; the harness injects a verified caller; domain/referential validation is
covered by the explicit tests).

---

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| **Real-AWS integration (new, D — task 8.3)** | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_service_ordering_dev.py -q` | *(post-deploy)* | — | 22 (skipped by default) | — |
| Contract (C) | `uv run --with schemathesis pytest tests/contract/test_service_ordering_contract.py -q` | **69** | 0 | 0 | ~9 s |
| Security — service-ordering (S) | `uv run pytest tests/security/test_service_ordering_security.py -q` | **57** | 0 | 0 | ~1 s |
| Security — full dir | `uv run pytest tests/security -q` | 140 | 0 | 2 (cloud-marked) | ~12 s |
| Contract — full dir (interference check) | `uv run --with schemathesis pytest tests/contract -q` | 325 | 0 | 1 | ~96 s |
| Service unit (U, full) | `uv run pytest services/service-ordering/tests -q` | **383** | 0 | 0 | ~19 s |
| Spec validation | `npx openspec validate add-service-ordering --strict` | valid | — | — | — |
| Lint (new files) | `uv run ruff check` on the new suites | clean | — | — | — |

**No cross-module interference introduced (two pre-existing instances, both owned by `@factory`).**

1. **Caller-fake interference (m-0200).** The combined `tests/contract tests/security` run shows
   **17 failures, all in the pre-existing `tests/security/test_service_catalog_security.py`** (the
   last-imported contract harness's caller fake wins process-wide). That suite **passes alone (19/19)**
   and the failures are **unchanged by this change** (the service-ordering harness follows the m-0200
   `caller_injection()` scoping pattern). The service-ordering contract + security suites pass together
   (126/126).
2. **Idempotency-table cache interference (new instance, replied in the m-0200 thread as m-0353).**
   Running a service's contract harness and its unit suite in **one** pytest process fails (~91 errors,
   `IdempotencyPersistenceLayerError: ResourceNotFoundException`): `IdempotencyGateway` caches its
   `DynamoDBPersistenceLayer` (fixed table name + boto3 client) on first use with no reset, so the unit
   suites' `galaxy-<service>-test` table and a same-module harness's `<service>-contract` table collide.
   **Pre-existing** — the archived product-ordering change fails the identical mix (48 failed / 310
   passed); different service modules do not collide (separate gateway caches). The per-workspace
   invocations this report uses are each green and unaffected; a bare root `uv run pytest`
   (testpaths = services+packages+tests) mixes them and fails until the test-infra fix lands.

Both are test-infra fixes owned by `@factory` (m-0200); this change neither causes nor worsens either.
The exit-criteria invocations — contract (69/69), security (57/57), contract+security together (126/126)
and the unit suite (383/383) — are all green.

**Real-AWS run (task 8.3).** The suite is **written and ready**; it runs after the deploy stage
(task 10.1) with `GALAXY_RUN_CLOUD_TESTS=1`. It is marked `@pytest.mark.cloud` and skips by default
(22 skipped locally). Secrets are read from Secrets Manager at run time (TM-06); the listener-delivery
legs register a `component=service-ordering` listener (m-0082 caveat) with a rule-activation probe and
are **blocked-on-redeploy** until the `Galaxy-dev-EventHub` redeploy lands — marked loudly, never
silently skipped. Teardown deletes every seeded service order via admin DSQL, unregisters the
throwaway listener and restores the simulator's run configuration; every idempotency key / `externalId`
/ listener consumer id is prefixed with a per-run uuid (re-runnable against a dirty dev state).

---

## Coverage

`uv run pytest services/service-ordering/tests -q --cov=service_ordering --cov-report=term`
→ **383 passed**, package total **92%** line coverage (threshold 80% — **met**).

| Module | Stmts | Miss | Cover |
|---|---|---|---|
| `service_ordering/__init__.py` | 0 | 0 | 100% |
| `service_ordering/cancellation.py` | 138 | 13 | 91% |
| `service_ordering/config.py` | 13 | 0 | 100% |
| `service_ordering/consumer.py` | 127 | 13 | 90% |
| `service_ordering/decomposition.py` | 261 | 32 | 88% |
| `service_ordering/deps.py` | 67 | 10 | 85% |
| `service_ordering/domain.py` | 140 | 2 | 99% |
| `service_ordering/events.py` | 63 | 4 | 94% |
| `service_ordering/m2m.py` | 41 | 1 | 98% |
| `service_ordering/orders.py` | 210 | 20 | 90% |
| `service_ordering/product_order_client.py` | 100 | 5 | **95%** |
| `service_ordering/reports.py` | 97 | 7 | 93% |
| `service_ordering/repository.py` | 167 | 6 | 96% |
| `service_ordering/router.py` | 80 | 7 | 91% |
| `service_ordering/service_catalog_client.py` | 126 | 5 | **96%** |
| **TOTAL** | **1630** | **125** | **92%** |

Every module is ≥ 85%. The two client modules were initially below the threshold (64% / 68%) because
the unit suite's fake-transport seam does not exercise the real `http.client` transport — the same gap
the product-ordering change closed with its `test_catalog_transport.py` (board m-0289). The new
`services/service-ordering/tests/test_clients_transport.py` (14 tests, driving both `_BoundedTransport`
classes + the clients' base-URL-validation and malformed-body error paths against a local `http.server`)
raised them to **95% / 96%**. The residual uncovered lines are the `_default_token_provider` factories
(trivial) and a handful of defensive branches.

---

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| DEF-SO-01 | minor | Contract conformance — `DecompositionRun` null members | `uv run --with schemathesis pytest tests/contract/test_service_ordering_contract.py::test_service_ordering__decomposition_run__succeeded_record -q` | the contract example shows `failureReport: null` / `revisionReport: null` on a succeeded run | the handler **omits** null optional members (`failureReport`, `serviceOrder`, `revisionReport`) while still emitting `referencedProductOrderId: null` — an internal inconsistency. **Not a schema violation** (the `DecompositionRun` schema does not mark them required; Schemathesis validates against the schema, 69/69 green). Cosmetic drift between the contract example and the handler. | `services/service-ordering/src/service_ordering/decomposition.py` (`_run_to_resource`) / `contracts/openapi/service-ordering.yaml` | technical-designer (non-blocking; align the example or the handler) — **FIXED in `d1f8b15`** (examples aligned with the handler's omit-absent behavior; contract suite re-run 69/69 green) |
| DEF-SO-02 | minor | T-6 — nested mass-assignment diagnostic | `uv run pytest tests/security/test_service_ordering_security.py::test_a_report_ponr_fact_unknown_key_400_naming -q` | a nested extra key (e.g. `items[].state`) is rejected 400 **naming the nested key** | the request is correctly rejected 400, but the message names the **containing** field (`items`) rather than the nested key (`state`) — `validation_error` uses `loc[0]` for `extra_forbidden`. The offender region is identified; the exact nested key is not. | `services/service-ordering/src/service_ordering/orders.py` (`validation_error`) | backend-developer (non-blocking; join the full `loc` path for nested extra keys) — **FIXED in `ddc5fa0`** (`validation_error` now names the full `loc` path, e.g. `items.0.state`); the security test now asserts the full nested path and passes |

**No open blocker or major defects.** Both findings are minor diagnostics/cosmetic and do not affect
the spec'd observable behaviour (both paths still reject correctly with a TMF-shaped 400). The real-AWS
suite (task 8.3) has not run yet (post-deploy); no production-code defect has been found by the local
suites.

### Dependency audits (task 8.5)

- **pip-audit** (`uv run --with pip-audit pip-audit`): **no known vulnerabilities**. The listed skip
  reasons are the repo's own local `galaxy-*` workspace packages (not on PyPI), not vulnerabilities.
- **npm audit**: 22 vulnerabilities (1 low, 18 moderate, 3 high), all in `tar` via `skills` →
  `@fission-ai/openspec@2.3.0` — a **dev tool**, pre-existing (last touched `b238a1f`, before this
  change; `package.json` is untouched by this change), and the only offered remediation
  (`npm audit fix --force`) would install `@fission-ai/openspec@2.0.0`, a **breaking change** that
  downgrades OpenSpec below the AGENTS.md §3 pin of 2.3.0. **Decision: do not run `--force`** —
  recorded with justification; not a defect in this change. (Identical disposition to the
  product-ordering change.)

---

## Agent evals

**N/A — this change ships no ADK agents.** The proposal scope is the `service-ordering` component
(decomposition, state machine, cancellation, revisions, events, retrieval, authorization). No
`agents/<agent>/evals/` sets are in scope. (The contract is kept strictly TMF641/TMF630-conformant so
it doubles as the future service-ordering agent's tool surface — the T-13 forward obligation, owned by
tech-writer task 9.1.)

---

## Task disposition (group 8)

| Task | Status | Note |
|---|---|---|
| 8.1 Contract tests (Schemathesis) | **ticked** | 69/69 pass (10 generated + 59 explicit); harness `service_ordering_wsgi.py` follows the `product_ordering_wsgi.py` pattern + the m-0200 `caller_injection()` scoping. |
| 8.2 Security tests | **ticked** | 57 service-ordering tests pass; full `tests/security` green (140 passed, 2 cloud-skipped). Real-Cedar legs are cloud-marked in the D suite (post-deploy). |
| 8.3 Real-AWS integration suite | **written, unticked** | `tests/integration/test_service_ordering_dev.py` — 22 cloud-marked tests, **runs after task 10.1** (task stays unticked until the deployed run, per the exit criteria). |
| 8.4 Traceability matrix + coverage ≥ 80% | **ticked** | 32/32 scenarios mapped (30 with a real-AWS leg); coverage 92% (≥ 80%), every module ≥ 85%. |
| 8.5 Dependency audits | **ticked** | pip-audit clean; npm audit characterized (pre-existing dev-tool risk, justified — no `--force`). |

---

## Verdict rationale

- **32 of 32 scenarios** have at least one passing automated test; **30 also have a real-AWS leg**
  (written; runs after deploy).
- **Coverage 92%** on the changed package (≥ 80%), every module ≥ 85% (the two client modules were
  raised from 64%/68% by the new transport tests, closing the m-0289-class gap).
- **All local suites green**: contract 69/69, security 57/57 (140/140 full dir), service unit 383/383;
  `openspec validate --strict` valid; `ruff check` clean on the new files. No cross-module interference
  introduced (the 17 combined-run failures are the pre-existing m-0200 issue, unchanged, owned by
  `@factory`).
- **No open blocker or major defects** (DEF-SO-01/02 are minor diagnostics, recorded with owners).
- Per the verdict rules, the verdict is **PASS**.

---

## Regression re-run (review-cycle-1 fixes)

Run: 2026-12-07 · git `54560aa` (branch `change/add-service-ordering`), after the review-cycle-1
fix commits `5b142ee` (CR-SO-02 ruff), `d1f8b15` (DEF-SO-01 contract examples) and `ddc5fa0`
(CR-SO-01 OCC-safe cancellation, CR-SO-03 bounded-sites warnings, DEF-SO-02 nested validation path).

**Verdict: PASS — the fixes broke nothing; all suites green.**

| Suite | Command | Result |
|---|---|---|
| Service unit (full, with coverage) | `uv run pytest tests -q --cov=service_ordering` (in `services/service-ordering`) | **389 passed** (was 383; +6: 3 CR-SO-01 race tests, 2 CR-SO-03 warning tests, 1 DEF-SO-02 nested-path test), coverage **92%** (≥ 80%) |
| CR-SO-01 race tests (specific) | `uv run pytest tests/test_cancellation.py::test_propagation_does_not_overwrite_a_concurrent_state_change …::test_propagation_noops_when_a_concurrent_change_reaches_a_final_state …::test_propagation_noops_on_a_lost_race_conflict -v` | **3 passed** |
| CR-SO-03 warning tests | `tests/test_decomposition.py::test_bounded_sites_logs_dropped_malformed_entries`, `…::test_bounded_sites_logs_a_non_list_place` (within the 389) | passed |
| Contract (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_service_ordering_contract.py -q` | **69 passed** (DEF-SO-01 example fix did not break conformance) |
| Security | `uv run pytest tests/security/test_service_ordering_security.py -q` | **57 passed** (DEF-SO-02 fix verified; the T-6 nested-key test now asserts the full `items.0.state` path) |
| Contract + security combined | `uv run --with schemathesis pytest tests/contract/test_service_ordering_contract.py tests/security/test_service_ordering_security.py -q` | **126 passed** (no interference) |
| Lint (per-service convention) | `uv run ruff check . && uv run ruff format --check .` (in `services/service-ordering`) | clean (33 files) — CR-SO-02 fix holds |
| Types | `uv run mypy --strict src` (in `services/service-ordering`) | clean (15 files) |
| Spec validation | `npx --yes @fission-ai/openspec@2.3.0 validate add-service-ordering --strict` | **valid** |

Test-side change in this re-run (tests only, no production code): `tests/security/test_service_ordering_security.py::test_a_report_ponr_fact_unknown_key_400_naming` — replaced the stale DEF-SO-02 NOTE with assertions that the 400 message names the full nested path (`items.0.state`), locking in the `ddc5fa0` fix.

Coverage delta after the fixes: `cancellation.py` 91% → 90% (150 stmts, +12 from the OCC re-load), `decomposition.py` 88% → 89%, `orders.py` 90% → 91%, `repository.py` 96% → 97%; total stays **92%**, every module ≥ 85%.

**No regressions found. No new defects.** The real-AWS suite (task 8.3) remains written-and-ready, to run after deploy.
---

## Real-AWS integration suite (task 8.3) — deployed run

Run: 2026-12-08 · git `588cc8b` (branch `change/add-service-ordering`) · dev environment (us-east-2),
secrets read from Secrets Manager at run time · `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest
tests/integration/test_service_ordering_dev.py -q`.

**Verdict: PASS — 22/22 passed in 320.24s (5m20s).** Task 8.3 ticked.

### Background — the async-leg defect (board m-0459, deploy-1)

The R9 full run was 20/22: the async-channel leg failed at `async submission carried no orderId`
and the sync-trigger leg flaked once (`expected exactly one create event, got 0`, passed on
isolated re-run). Root cause of the async failure was **test-side, not product**: the CPQ
simulator's async channel is **fire-and-forget by design** (design §5.3 — one delivery, the
acceptance recorded; `_run_async` returns `orderId: None`; the simulator spec records the
submission "with the asynchronous channel marker and the acceptance result" — no order id). The
product order id only exists after the order-intake consumer creates it from the SQS message.
The simulator fix (73fd545, the `InvalidParameterValue` ClientError) was deployed and verified
working by devops (deploy-report R9) before this fix.

**Fix (tests only, commit `588cc8b`):** the async leg now resolves the created product order by
its external identifier — new helper `_wait_for_order_by_external_id` polls
`GET /productOrder?limit=100&fields=id,externalId` (newest first) for an order whose
`externalId` entry matches `it-async-<run_id>` (mirrors the product-ordering async-leg pattern,
whose suite is 24/24 green). The leg's intent and assertions are unchanged and unweakened:
async submission → product-ordering intake → decomposition → service order (state
`acknowledged`, 4 items = 3 CFS + 1 RFS) → exactly one `ServiceOrderCreateEvent` on the
`component=service-ordering` listener.

### Per-leg results (22/22)

| Leg | Test | Result |
|---|---|---|
| 1 sync trigger | `…__sync_trigger__traceable_per_site_service_order_create_event` | ✅ |
| 2 duplicate sync command | `…__duplicate_sync_command__original_result_no_second_set` | ✅ |
| 3 async channel | `…__async_channel__service_orders_created_create_event` | ✅ (isolated re-run 61.61s, then full run) |
| 4 redelivered event | `…__redelivered_event__no_duplicates` | ✅ |
| 5 concurrent triggers | `…__concurrent_triggers__execute_once` | ✅ |
| 6 missing rule | `…__missing_rule__400_failed_event_report_retrievable` | ✅ |
| 7 condition mismatch | `…__condition_mismatch__400_no_service_orders` | ✅ |
| 8 non-fulfillable target | `…__non_fulfillable_target__400_naming_spec` | ✅ |
| 9 revision pre/post PONR | `…__revision__pre_ponr_updated_post_ponr_reported` | ✅ |
| 10 revision fully past PONR | `…__revision_fully_past_ponr__reported_not_amendable` | ✅ |
| 11 cancellation event | `…__cancellation_event__pending_then_confirmed_cancelled` | ✅ |
| 12 immediate cancel | `…__immediate_cancel__acknowledged_to_cancelled_events` | ✅ |
| 13 cancel past PONR | `…__cancel_past_ponr__reported_not_cancelled` | ✅ |
| 14 status report | `…__status_report__one_event_with_request_correlation` | ✅ |
| 15 redelivered report | `…__redelivered_report__no_change_no_second_event` | ✅ |
| 16 hold/unhold | `…__held_order__frozen_until_resumed` | ✅ |
| 17 catalog unavailable | `…__catalog_unavailable__503_retry_one_set` | ✅ |
| 18 unauthenticated | `…__unauthenticated__401_tmf_shape_no_service_order` | ✅ |
| 19 CPM-role caller | `…__caller_without_action__403_command_200_read` | ✅ |
| 20 M2M caller | `…__authorized_machine_caller__201` | ✅ |
| 21 publisher impersonation | `…__publisher_impersonation__rejected_at_hub_boundary` | ✅ |
| 22 collection leg | `…__collection__paginated_filtered_read_by_id_unknown_404` | ✅ |

### Notes

- **Flake watch:** the sync-trigger leg (leg 1) flaked once in the R9 full run and passed on
  isolated re-run; it passed again in this full run (no flake recurrence observed across the two
  full runs since). If it recurs, it is a timing defect to raise — not quarantined.
- **No product defects found in this run.** The only defect was the test-side async-leg
  expectation (m-0459), fixed in `588cc8b`.
- All 9 spec-delta requirements are exercised against the deployed stack (30 real-AWS legs across
  the 22 tests; the 2 offline-only scenarios remain covered by contract/unit tests per the
  traceability matrix above).
