# Test report: add-installed-base-read-and-adopt

Verdict: **PASS** (test stage; cloud e2e + live-Cedar legs deploy-gated per the delivered dev-suite precedent)
Run: 2026-12-16 (UTC) · git 1c6624e2 (build) + this stage's test-only files (factory commits after the test gate)

Change under test: installed-base reads + bulk-adoption lifecycle + lifecycle-intake
validation. integration-hub `queryParams` substitution (ADR-0025) + save-time
validation; inventory-sync installed-base reads + the `adoptionBatch` family
(plain Lambdas + sweeper, no durable execution per the ADR-0012 extension, closed
`extra="forbid"` models, rollup recomputed from fresh entry states);
product-ordering lifecycle-intake validation (`InstalledBaseClient` by-id-only,
the validation step at routing→catalog→lifecycle→agreement→transaction, the
recorded reference on the item + create event + GET read-back); the inventory
simulator read surface / seeding / read scenarios; CPQ demo templates. Product
code committed at 1c6624e2 (build PASS: 340/305/594/104/241). This stage wrote /
independently verified **tests only — no production code was modified**.

## Traceability

Every `#### Scenario:` across the four spec deltas (inventory-sync 24,
product-ordering 8, integration-hub 6, simulators 4 = **42**) maps to at least
one passing automated test. "dev" = `tests/integration/test_installed_base_dev.py`
(cloud-marked, deploy-gated — see Suites). Build unit tests are the primary
proof; the contract tests (this stage) pin the wire shapes; the dev legs confirm
the same behavior against the deployed environment once task 10.1 lands.

### inventory-sync — installed-base reads

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 1 | Read returns the live entries for a customer and site | unit: `test_installed_base.py::test_read_collection_carries_offset_limit_and_filters`, `::test_read_by_id_returns_stamped_entry` · contract: `test_inventory_sync_contract.py::test_inventory_sync__installed_base_read__collection_returns_stamped_entries_with_totals`, `::…by_id_returns_stamped_entry` · dev: `test_installed_base_dev.py::test_dev_installed_base_read__filtered_read_returns_seeded_entries_with_totals` | PASS |
| 2 | Reads follow the assignment switch | unit: `test_installed_base.py::test_read_follows_the_assignment_switch` (per-call resolution, no call to the previous system) | PASS |
| 3 | Read of an unassigned inventory type is rejected | unit: `test_installed_base.py::test_read_unassigned_type_is_400_naming_the_type` · contract: `::test_inventory_sync__installed_base_read__unassigned_type_is_400_naming_the_type` · dev: `::test_dev_installed_base_read__unassigned_type_is_400` | PASS |
| 4 | Collection read is paginated with totals | unit: `test_installed_base.py::test_collection_read_is_paginated_with_totals` · contract: `::test_inventory_sync__installed_base_read__collection_returns_stamped_entries_with_totals` (X-Total-Count / X-Result-Count) | PASS |
| 5 | Unauthenticated read is rejected | unit: `test_installed_base.py::test_unauthenticated_read_is_tmf_401`, `test_router.py::test_unauthenticated_read_is_tmf_401` · contract: `::test_inventory_sync__installed_base_read__unauthenticated_is_401` | PASS |
| 6 | Caller without the read permission is forbidden | unit: `test_installed_base.py::test_read_without_permission_is_403`, `test_router.py::test_authenticated_caller_without_permission_is_403` · contract: `::test_inventory_sync__installed_base_read__denied_caller_is_403` | PASS |
| 7 | Source timeout fails the read with 503 | unit: `test_installed_base.py::test_read_source_timeout_is_503`, `::test_read_by_id_503_names_the_source_system` · contract: `::test_inventory_sync__installed_base_read__source_failure_is_503_naming_the_source` · dev: `::test_dev_installed_base_read__timeout_scenario_is_503_and_retry_recovers` | PASS |
| 8 | Retry after recovery returns current entries | unit: `test_installed_base.py::test_retry_after_recovery_returns_current_entries` · dev: `::test_dev_installed_base_read__timeout_scenario_is_503_and_retry_recovers` (retry leg) | PASS |

Supporting (no projection fallback — D3): `test_installed_base.py::test_read_path_never_imports_the_projection` (grep-level pin); `::test_read_vp_outage_is_503_never_access` (fail-closed Cedar); `::test_over_length_filter_value_is_400_at_the_boundary` (SR-TM-2 maxLength mirror); `::test_fields_allow_list_rejects_unknown_attribute`; `::test_read_by_id_404_maps_to_not_found`, `::test_read_by_id_misconfigured_operation_is_503`.

### inventory-sync — bulk adoption (no fulfillment work)

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 9 | Valid batch is adopted with no fulfillment work | unit: `test_adoption.py::test_accept_creates_batch_and_adopts_all_entries`, `::test_completed_outcome_adopts_with_projection_and_event` (adoption-grain projection, order refs NULL), `::test_adoption_body_carries_the_adoption_stamps` (no order/plan/instruction on the path) · dev: `::test_dev_adoption__valid_batch_completes_with_no_fulfillment_work` (no product order created) | PASS |
| 10 | Invalid entry is rejected while valid entries proceed | unit: `test_adoption.py::test_content_fault_rejects_entry_and_batch_continues`, `::test_unassigned_type_entry_is_rejected_naming_the_type`, `::test_all_rejected_batch_goes_failed_without_dispatch` (rollup) · dev: `::test_dev_adoption__invalid_entry_rejected_batch_partial` | PASS |
| 11 | Downstream rejection fails the entry with fallout | unit: `test_adoption.py::test_permanent_failure_fails_entry_with_fallout`, `::test_retryable_failure_keeps_entry_pending_with_backoff`, `::test_sweeper_exhausted_entry_fails_with_fallout`, `::test_retry_requeues_failed_entries_with_same_key` (operator retry, same key) · dev: `::test_dev_adoption__reject_scenario_fallout_and_retry_adopts` | PASS |
| 12 | Resubmission with the same key returns the original result | unit: `test_adoption.py::test_duplicate_key_returns_the_original_result` · contract: `::test_inventory_sync__adoption_create__duplicate_key_returns_original` · dev: `::test_dev_adoption__resubmission_same_key_returns_original` | PASS |
| 13 | Cancellation before dispatch cancels the batch | unit: `test_adoption.py::test_cancel_accepted_batch_makes_no_sot_call`, `::test_cancel_already_cancelled_is_a_no_op_200` | PASS |
| 14 | Cancellation after dispatch is reported past the point of no return | unit: `test_adoption.py::test_cancel_after_dispatch_is_past_ponr`, `::test_cancel_rolled_up_batch_is_state_conflict` · contract: `::test_inventory_sync__adoption_cancel__dispatched_batch_is_409_past_ponr` · dev: `::test_dev_adoption__cancel_dispatched_batch_is_409_past_ponr` | PASS |
| 15 | Unauthenticated adoption is rejected | unit: `test_adoption.py::test_create_unauthenticated_is_401` · contract: `::test_inventory_sync__adoption_reads__unauthenticated_is_401`, `::test_inventory_sync__adoption_create__missing_idempotency_key_is_400` | PASS |
| 16 | Caller without the adoption permission is forbidden | unit: `test_adoption.py::test_create_without_permission_is_403`, `::test_adoption_reads_deny_customer_project_manager` (SR-TM-1) · contract: `::test_inventory_sync__adoption_reads__denied_caller_is_403` | PASS |

### inventory-sync — batch resource + events + dual entry

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 17 | Batch carries the TMF630 resource shape | unit: `test_adoption.py::test_batch_carries_the_tmf630_shape` · contract: `::test_inventory_sync__adoption_create__valid_payload_is_201_accepted_tmf630_shape` | PASS |
| 18 | Batch collection is filterable by state | unit: `test_adoption.py::test_batch_collection_is_filterable_by_state` · contract: `::test_inventory_sync__adoption_collection__filterable_by_state` | PASS |
| 19 | Adopted entry is returned by a filtered read | unit: `test_adoption.py::test_completed_outcome_adopts_with_projection_and_event` (projection row) · dev: `::test_dev_installed_base_read__adopted_visible_failed_invisible` (adopted leg) | PASS |
| 20 | Failed adoption does not appear as adopted | unit: `simulators/inventory/tests/test_read_surface.py::test_rejected_adoption_is_never_held_as_adopted` · dev: `::test_dev_installed_base_read__adopted_visible_failed_invisible` (failed leg) | PASS |
| 21 | Batch transition publishes an event | unit: `test_adoption.py::test_exactly_one_event_per_committed_rollup`, `::test_rollup_matrix` (InventoryAdoptionStateChangeEvent, subject = batch id, correlationid) | PASS |
| 22 | Confirmed entry publishes the per-type state event with the batch reference | unit: `test_adoption.py::test_completed_outcome_adopts_with_projection_and_event` (ServiceStateChangeEvent carries `adoptionBatch.id` + `confirmedAt`) | PASS |
| 23 | Async submission with the same key returns the original batch | unit: `test_adoption.py::test_async_submission_with_same_key_returns_original_batch`, `::test_async_missing_key_is_permanently_rejected`, `::test_consumer_never_calls_cedar` (TM-IS-04 env drop) | PASS |
| 24 | Invalid batch payload is rejected | unit: `test_adoption.py::test_structural_fault_missing_entry_field_is_400`, `::test_structural_fault_unknown_key_is_400`, `::test_batch_level_unknown_key_is_400`, `::test_ceiling_is_enforced` (TM-18 closed payload) · contract: `::test_inventory_sync__adoption_create__unknown_key_is_400_no_batch`, `::test_inventory_sync__adoption_create__entry_missing_field_is_400_naming_it` | PASS |

Supporting (state machine + guards): `test_adoption.py::test_rollup_matrix` (all-adopted→completed; mixed→partial; none-adopted→failed; in-progress→no-op), `::test_rollup_on_cancelled_batch_is_a_no_op`, `::test_retry_with_no_failed_entry_is_state_conflict`, `::test_retry_of_cancelled_batch_is_state_conflict`, `::test_callback_adoption_branch_confirms`, `::test_callback_divergence_on_cancelled_batch`, `::test_confirmation_id_idempotency_redelivery_is_a_no_op`, `::test_sweeper_redispatches_pending_entry_with_same_key`, `::test_sweeper_poll_confirms_dispatched_entry`, `::test_sweeper_skips_entries_of_cancelled_batches`, `::test_sweeper_rollup_scan_resolves_all_resolved_batches`, `::test_adoption_read_vp_outage_is_503`.

### product-ordering — lifecycle intake validation

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 25 | Change order referencing an active entry is accepted | unit: `test_installed_base_intake.py::test_change_order_referencing_active_entry_is_accepted`, `::test_200_active_entry_is_validated`, `::test_reference_is_recorded_on_the_item_and_rides_the_create_event` · contract: `test_product_ordering_contract.py::test_product_ordering__lifecycle_active_entry__201_reference_recorded_and_on_event` · dev: `::test_dev_lifecycle_intake__active_entry_accepted_reference_recorded` | PASS |
| 26 | Order referencing an unknown installed-base entry is rejected | unit: `test_installed_base_intake.py::test_order_referencing_unknown_entry_is_rejected`, `::test_404_maps_to_400_naming_the_unknown_entry` · contract: `::test_product_ordering__lifecycle_unknown_entry__400_naming_item_and_entry` · dev: `::test_dev_lifecycle_intake__unknown_entry_is_400` | PASS |
| 27 | Order targeting a terminated entry is rejected | unit: `test_installed_base_intake.py::test_order_targeting_terminated_entry_is_rejected_naming_the_state`, `::test_200_other_state_maps_to_400_naming_the_state` · contract: `::test_product_ordering__lifecycle_terminated_entry__400_naming_the_state` · dev: `::test_dev_lifecycle_intake__terminated_entry_is_400_naming_state` | PASS |
| 28 | Async submission is validated the same way | unit: `test_installed_base_intake.py::test_async_submission_is_validated_the_same_way` | PASS |
| 29 | Re-submission with the same key returns the original rejection | unit: `test_installed_base_intake.py::test_resubmission_with_same_key_replays_the_original_rejection` | PASS |
| 30 | Unavailable installed base fails intake cleanly and a retry creates one order | unit: `test_installed_base_intake.py::test_unavailable_installed_base_fails_intake_with_503`, `::test_503_retry_creates_exactly_one_order`, `::test_timeout_maps_to_503`, `::test_transport_failure_maps_to_503`, `::test_is_400_no_source_of_truth_maps_to_503`, `::test_missing_url_fails_cleanly_with_503` · contract: `::test_product_ordering__lifecycle_unavailable_installed_base__503_retry_creates_one_order` · dev: `::test_dev_lifecycle_intake__timeout_is_503_retry_creates_one_order` | PASS |
| 31 | Amending a completed order to change a live service is rejected | unit: `test_installed_base_intake.py::test_amending_a_completed_order_to_change_a_live_service_is_rejected` (PATCH on a final-state order → 409, order + installed base unchanged) · contract: `::test_product_ordering__amend_completed_order__rejected_installed_base_unchanged` | PASS |
| 32 | The supported path is a new lifecycle order | unit: `test_installed_base_intake.py::test_supported_path_is_a_new_lifecycle_order` · contract: `::test_product_ordering__supported_path_new_lifecycle_order__accepted_original_unchanged` · dev: `::test_dev_om_inv_04__new_lifecycle_order_accepted_original_unchanged` | PASS |

Supporting: `test_installed_base_intake.py::test_add_only_order_skips_the_installed_base_read` (add/noChange skip), `::test_revision_lifecycle_items_are_gated_identically` (supplements gated), `::test_order_missing_reference_is_rejected_naming_the_item`, `::test_error_bodies_never_echo_the_target_body` (TM-20), `::test_no_redirects_are_followed` + `::test_read_is_by_id_only_href_never_fetched` (T-4), `::test_malformed_entry_maps_to_503` (T-15 fail-closed).

### integration-hub — query-parameter substitution (ADR-0025)

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 33 | A filtered collection read is invoked with payload fields appended as query parameters | unit: `test_invoke.py::test_filtered_collection_read_appends_every_present_field` (incl. the falsy-zero `offset=0` pin, SR-TM-2), `::test_build_query_string_pure_semantics` · contract: `test_integration_hub_contract.py::test_integration_hub__query_params_declaration__round_trips` | PASS |
| 34 | An absent filter field omits its query parameter | unit: `test_invoke.py::test_absent_filter_fields_omit_their_query_parameter`, `::test_unfiltered_read_carries_only_paging` | PASS |
| 35 | Query parameter values are URL-encoded | unit: `test_invoke.py::test_query_values_are_url_encoded_and_cannot_inject` (`cust 1&x=2` → `cust%201%26x%3D2`, no injected parameter) | PASS |
| 36 | The SSRF guard validates the fully-built URL | unit: `test_invoke.py::test_ssrf_guard_validates_the_fully_built_query_url`, `::test_substitution_cannot_redirect_to_another_host` | PASS |
| 37 | An invalid query-parameter declaration is rejected at save time | unit: `test_registry.py::test_query_params_value_must_be_a_non_empty_field_name`, `::test_query_params_name_charset_is_bounded`, `::test_query_params_on_queue_transport_is_rejected` · contract: `::test_integration_hub__query_param_empty_value__400_naming_operation`, `::test_integration_hub__query_param_bad_charset_name__400`, `::test_integration_hub__query_params_on_queue_transport__400` | PASS |
| 38 | Operations without query parameters are unchanged | unit: `test_invoke.py::test_operation_without_query_params_is_unchanged`, `test_registry.py::test_operation_without_query_params_is_unchanged` · contract: `::test_integration_hub__operation_without_query_params__unchanged` | PASS |

### simulators — inventory read surface

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 39 | Seeded entries are returned by filter | unit: `test_read_surface.py::test_seeded_entries_are_returned_by_filter`, `::test_seeding_adds_entries_to_the_read_surface`, `::test_seeding_merge_by_id_and_deterministic_ids` · contract: `test_inventory_simulator_contract.py::test_inventory_simulator__read_surface__seeded_entries_returned_by_filter_with_totals`, `::…by_id_read_of_seeded_entry` · dev: `::test_dev_installed_base_read__filtered_read_returns_seeded_entries_with_totals` (seed leg) | PASS |
| 40 | Reads confirm adopted entries | unit: `test_read_surface.py::test_adoption_create_is_keyed_on_the_batch_tuple`, `::test_adoption_create_duplicate_key_applies_nothing` · dev: `::test_dev_installed_base_read__adopted_visible_failed_invisible` | PASS |
| 41 | Timeout scenario fails platform reads | unit: `test_read_surface.py::test_timeout_scenario_does_not_respond_quickly`, `::test_reject_scenario_answers_409_on_reads` · dev: `::test_dev_installed_base_read__timeout_scenario_is_503_and_retry_recovers` | PASS |
| 42 | Repeated reads change nothing | unit: `test_read_surface.py::test_repeated_reads_change_nothing` · contract: `::test_inventory_simulator__read_surface__repeated_reads_change_nothing` | PASS |

Supporting (seeding + gates — TM-17): `test_read_surface.py::test_seeding_requires_admin`, `::test_read_requires_api_key_on_every_new_route` (route-gate), `::test_reset_clears_seeded_state` · contract: `::test_inventory_simulator__seed__missing_token_is_tmf_401`, `::…non_admin_is_tmf_403`, `::…invalid_entries_are_400`, `::…merge_by_id_and_deterministic_ids`, `::…reset_clears_seeded_state`.

## Carry-forward pin suite (task 8.3 — threat-model §8.4)

| Carry-forward | Pin | Result |
|---|---|---|
| Hub falsy-zero (`offset=0` appended; missing/null/`""` omitted — SR-TM-2) | `test_invoke.py::test_filtered_collection_read_appends_every_present_field`, `::test_build_query_string_pure_semantics`; inventory-sync invoke payloads: `test_installed_base.py::test_read_collection_carries_offset_limit_and_filters` | PASS |
| Pydantic `maxLength: 256` mirror (257-char filter → 400 at the boundary, never in the hub query string) | `test_installed_base.py::test_over_length_filter_value_is_400_at_the_boundary`; contract `::test_inventory_sync__installed_base_read__over_length_filter_is_400` | PASS |
| Read-by-id path-encoding (`_resolve_path_params` reuse — `../../admin` / `x?y=1` cannot escape — TM-13) | **added this stage:** `test_invoke.py::test_path_param_value_cannot_escape_its_segment[../../admin \| x?y=1 \| a#b \| a@b:c]` (the segment is exactly `quote(value, safe="")`; no raw `/ ? # @ :` survives; host unchanged) | PASS |
| Simulator route gates (`apiKeyAuth` on every new read route; admin gate on `/_sim/inventory/seed` — TM-17) | `test_read_surface.py::test_read_requires_api_key_on_every_new_route`, `::test_seeding_requires_admin`; contract `::test_inventory_simulator__seed__missing_token_is_tmf_401`, `::…non_admin_is_tmf_403` | PASS |
| Secrets grep over the four changed packages (no new secret; `last_error`/400/503 bodies never carry the target's body — TM-15/TM-20) | targeted grep over `services/inventory-sync/src`, `services/product-ordering/src`, `services/integration-hub/src`, `simulators/inventory/src`: **no AWS access-key pattern, no hardcoded secret/password/token literal**; leak tests: `test_inventory_sync_security.py::test_create_path_leaks_no_secret`/`…callback…`/`…policy…`, `test_installed_base_intake.py::test_error_bodies_never_echo_the_target_body` | PASS |

The Langfuse trace secret-scan gate (`tests/security/secret_scan_gate.py`) could
**not run**: it requires the Langfuse secret (`galaxy/langfuse`) and the CLI
login is expired (`LoginRefreshRequired`) — environmental, not a code defect. The
source-level secret grep above is the task-8.3 check and is clean.

## Cedar build-stage suite (task 8.2 — deploy-gated, the m-0015 lesson)

Moto cannot prove Cedar, so the four pinned threat-model §8.4 cases are proven
against the deployed dev environment — **deploy-gated** (the change's deploy,
task 10.1, and the identity actions/policies, task 7.1, have not landed; the
factory log ends at build and `infra/cdk-outputs.dev.json` is stale at Dec 13).
They are implemented in `tests/integration/test_installed_base_dev.py`
(cloud-marked, skip cleanly until the deploy lands):

| # | Pinned case | Test | Status |
|---|---|---|---|
| 1 | `customerProjectManager` denied 403 on `viewAdoptionBatch` (SR-TM-1 PM-enumeration regression pin) | `test_dev_cedar__pm_denied_view_adoption_batch` | deploy-gated |
| 2 | VP outage → 503 `PolicyServiceUnavailable`, never access | covered at build level with the scripted policy client: `test_installed_base.py::test_read_vp_outage_is_503_never_access`, `test_adoption.py::test_adoption_read_vp_outage_is_503`, `test_router.py::test_vp_unavailable_is_503_fail_closed` (the live leg would require a destructive VP outage — the build-level fail-closed pin is the practical proof) | build-level PASS |
| 3 | product-ordering M2M client denied on `viewAdoptionBatch` + the adoption commands, **accepted on `readInstalledBase`** (the new edge) | `test_dev_cedar__po_m2m_denied_adoption_commands_accepted_read_installed_base` | deploy-gated |
| 4 | Role-set consistency (`viewAdoptionBatch` grants == `readInstalledBase` role set; `manageAdoptionBatch` excludes system clients) | devops infra jest policy assertions (task 7.1 verify) — a CDK-template assertion, not a runtime test | devops-owned (task 7.1) |

Audience wiring (the product-ordering M2M client in inventory-sync's
`GALAXY_AUTH_AUDIENCE`) is verified **live** by case 3 once deployed (the
m-1252 lesson — fakes never prove it). The order-operations/integration
*accepted* side of case 1 needs those seeded users (task 7.1 seeds the policies;
no order-operations/integrationEngineer demo users exist yet) — the PM-denied
side (the enumeration path the threat model closes) is pinned now.

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `services/inventory-sync/tests` (`uv run pytest`, per-package) | 305 | 0 | 0 | ~5 s |
| `services/product-ordering/tests` | 594 | 0 | 0 | ~27 s |
| `services/integration-hub/tests` (per-package venv) | 366 | 0 | 0 | ~36 s |
| `simulators/inventory/tests` (per-package venv) | 107 | 0 | 0 | ~47 s |
| `simulators/cpq/tests` | 241 | 0 | 0 | ~80 s |
| `tests/contract` (the four changed surfaces, `uv run --with schemathesis pytest`) | 337 | 0 | 0 | ~6 min |
| `tests/security` (this change's components, per-module) | 131 | 0 | 0 | ~5 s |
| `tests/integration/test_installed_base_dev.py` (default — cloud gate) | 0 | 0 | 16 (cloud gate verified) | <1 s |

The package suites run **per-package** as the tasks pin them (a combined
single-process run hits the pre-existing cross-package conftest name collision).
The contract count (337) includes this stage's new explicit shape tests for the
new surfaces; the three former xfail seed-endpoint defect pins (TEST-IB-1/2/3)
are now **resolved and passing** (markers lifted this stage — see Defects), so
the contract suite reports 0 xfailed. The contract suites were re-run after this
stage's `ruff format` pass — green (337 passed, 0 xfailed).

**Shared-checkout note (integration-hub).** The `services/integration-hub`
working tree carries **uncommitted parallel-wave changes** on top of the
committed build 1c6624e2 — `tests/test_migrations.py` (+126 lines),
`tests/fakedb.py` (+32) and `src` edits to `mappings.py`/`receiver.py`/
`router.py`/`repository.py`/`deps.py` (a different in-flight change; none is
this change's). That is why the package collects 366 tests (the build's 340 +
this stage's 4 TM-13 pins + the parallel wave's ~22 migration tests) and why
its coverage reads 81% against the current tree. The suite is green regardless,
and the threshold (≥80%) is met; the committed build's own integration-hub
coverage was 82% at the build gate. This stage did not touch any of those
parallel-wave files.

**Cloud e2e + Cedar legs (8.2/8.4):** `tests/integration/test_installed_base_dev.py`
(16 legs) implements the design › Test design hooks traceability plan against the
deployed dev environment. Marked `@pytest.mark.cloud`, skipped by default (gate
verified: 16 skipped); with `GALAXY_RUN_CLOUD_TESTS=1` it skips cleanly until the
task 10.1 deploy lands (the config fixture skips on the missing endpoints) and
needs `aws login --profile aws-toolkit` for the Secrets Manager reads — the same
gating as every delivered dev suite. Run after task 10.1:
`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_installed_base_dev.py -q`.

## Coverage

| Package | Lines % | Notes |
|---|---|---|
| `inventory_sync` | **90%** (2534 stmts, 251 miss) | ≥80% ✓; the new `installed_base.py` (93%), `adoption.py` (84%), `adoption_consumer.py` (91%), `sweeper.py` (92%) fully exercised incl. error paths |
| `product_ordering` | **89%** (2662 stmts, 287 miss) | ≥80% ✓; the new `installed_base.py` client + the lifecycle validation step in `accept.py` exercised |
| `integration_hub` | **81%** (2895 stmts, 548 miss) | ≥80% ✓ (thin margin — `router.py` 57% drags the total; the changed `invoke.py`/`registry.py` are 89%/96%). Measured against the current working tree, which carries uncommitted parallel-wave src edits (see the Suites note); the committed build's own integration-hub coverage was 82% at the build gate |
| `inventory_simulator` | **86%** (1060 stmts, 151 miss) | ≥80% ✓; the new read surface / seeding / scenarios exercised |

Measured with `uv run pytest <pkg>/tests -q --cov=<package>` at the run above.

## Lint / types / contracts / specs

- **ruff** `check` + `format --check`: clean on all files this stage touched
  (`tests/contract/inventory_sync_wsgi.py`, `product_ordering_wsgi.py`, the four
  contract test modules, `tests/integration/test_installed_base_dev.py`,
  `services/integration-hub/tests/test_invoke.py`). The shared checkout carries
  **59 pre-existing ruff errors in untouched `tests/contract/*_wsgi.py` /
  `test_*_contract.py` files** (billing_bridge, event_hub, identity, nrm,
  party_account, project_management — parallel-wave files, none touched by this
  change or by this stage); they are out of scope and flagged for the factory.
- **mypy --strict**: `src` clean for all four changed packages (21/22/20/11
  files, zero issues, run per-package so the package mypy config — the boto3
  `ignore_missing_imports` override — applies). This stage touched no `src`.
- **Redocly lint** (`npx --yes @redocly/cli lint`): `inventory-sync.yaml`,
  `product-ordering.yaml`, `integration-hub.yaml`, `simulators/inventory.yaml`,
  `asyncapi/inventory-sync.yaml` — all ✅ valid.
- **`npx openspec validate add-installed-base-read-and-adopt --strict`**: ✅ valid.

## Defects

All three seed-control defects are **RESOLVED** (fixed by backend-developer /
technical-designer, markers lifted by test-engineer this stage). They are kept
below for the record; none was a blocker or major, and the stage verdict stays
**PASS**.

| Id | Severity | Status | Scenario | Fix | Owner |
|---|---|---|---|---|---|
| TEST-IB-1 | minor | **resolved** | simulators › seed endpoint (contract ST101) | `simulators/inventory/src/inventory_simulator/router.py` (`_reject_unstorable_numbers` — a number outside DynamoDB's storable range is rejected 400 naming the offender) + `store.py` (`_clean_value` recurses nested floats/lists → Decimal, so a float in a list no longer raises `TypeError`) — commit f7c70512 | backend-developer |
| TEST-IB-2 | minor | **resolved** | simulators › seed endpoint (contract ST108) | `router.py` `_seed_core` now returns `{"seeded": N, "heldIds": store.held_item_ids()}` (the contract-required pair) + `store.py` `held_item_ids()` — commit f7c70512 | backend-developer |
| TEST-IB-3 | minor | **resolved** | simulators › seed endpoint (contract ST202) | contract `simulators/inventory.yaml` declares `minLength: 1` on `SimulatorSeedRequest.entries[].siteId`, so `siteId: ""` is schema-INVALID and the handler's 400 is the conformant answer — commit 0e4edb50 | technical-designer (contract) |

The pins for all three now **assert the fixed behavior** (the strict-xfail
markers are lifted — the IH-01…IH-05 precedent, 78ff8c54):
`test_inventory_simulator_contract.py::test_inventory_simulator__seed__out_of_range_number_is_not_a_500`,
`::test_inventory_simulator__seed__response_carries_held_ids_per_contract` and
`::test_inventory_simulator__seed__empty_site_id_is_schema_invalid_400` (the
last reworked from "empty siteId is accepted" to "empty siteId is
schema-invalid → 400", matching the contract's new `minLength: 1`). The seed
operation stays **excluded from the generated conformance suite** as a
harness-isolation measure (its generated pathological payloads still poison the
shared moto table mid-write — re-verified during the lift: re-including the
operation yields 1 failed + 33 errors); the explicit shape tests pin its
behavior. **No open defect; the stage verdict is unaffected.**

Stage notes (no defect owed by this change):

1. **m-1845 (non-blocking design challenge, technical-designer):** the hub seam's
   `InvokeResult` carries no target response headers, so the installed-base read
   totals are derived — `X-Result-Count` exact, `X-Total-Count` a lower bound
   (`offset + limit`) on full pages. Pinned by
   `test_installed_base.py::test_read_collection_full_page_total_is_a_lower_bound`.
   Noted, not failed (per the handoff).
2. **Pre-existing flaky test (not this change):** `simulators/cpq/tests/
   test_store.py::test_counter_increments_are_never_lost` failed once under full-suite
   load and passed on two re-runs (a ThreadPoolExecutor concurrency assertion).
   Pre-existing (last touched 4933b96b, before this change); flagged for
   backend-developer awareness, not a blocker.
3. **Pre-existing `tests/security` combined-run failures (not this change):** the
   combined `uv run pytest tests/security` run shows 23 failures, all
   pre-existing/environmental/parallel-wave — cross-module isolation (billing_bridge,
   party_account, model_registry, inventory_simulator pass in isolation), the
   missing `aws_durable_execution_sdk_python_testing` module (orchestration),
   hardcoded test keys in other changes' files (secret_inspection: fulfillment-core,
   email_capture), and the Langfuse mask-pattern (secret_scan_gate). This change's
   components pass in isolation: inventory_sync 46, product_ordering 43,
   integration_hub 42, inventory_simulator 31.

## Agent evals

No UI or agent changes in this change (the MCP exposure is contract-driven —
confirmed; design › MCP and agents). No ADK eval sets to run.

## Verdict rationale

Every one of the 42 spec scenarios maps to at least one passing automated test
(unit/contract; the dev legs confirm against the deployed environment once
task 10.1 lands). All locally-runnable suites are green; coverage ≥80% on all
four changed packages; ruff + mypy --strict clean on the changed packages;
Redocly + `openspec validate --strict` pass. The three former seed-control
defects (TEST-IB-1/2/3) are **resolved** — the strict-xfail markers are lifted
and the pins now assert the fixed behavior (contract suite 337 passed, 0
xfailed); the seed operation stays excluded from the generated conformance suite
as a harness-isolation measure. The cloud e2e and live-Cedar legs are
deploy-gated per the delivered dev-suite precedent. **PASS.**

## Re-test note (xfail lift — this stage)

The three strict-xfail seed-control pins (TEST-IB-1/TEST-IB-2/TEST-IB-3) were
lifted after the fixes landed (commits f7c70512 + 0e4edb50). Re-ran green:
`tests/contract/test_inventory_simulator_contract.py` (53 passed, 0 xfailed),
`simulators/inventory/tests` (107 passed — the fix added 3 unit tests), and
`services/inventory-sync/tests` (305 passed). The TEST-IB-3 pin was reworked
from "empty `siteId` is accepted" to "empty `siteId` is schema-invalid → 400"
to match the contract's new `minLength: 1`. The seed operation remains excluded
from the generated conformance suite (harness isolation — its generated
pathological payloads poison the shared moto table; re-verified during the
lift). No production code was modified this stage.