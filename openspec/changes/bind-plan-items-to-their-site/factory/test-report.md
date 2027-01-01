# Test report: bind-plan-items-to-their-site

Verdict: PASS
Validation receipt: 35c5034b-18cc-4958-bca4-9a148cb5fafd:1
Implementation digest: 384e02b68708184bf633f81b46196f965ac8ff06a4747fabe2b92af36c2a7991
Run: 2027-01-01T19:13:40Z · bd315427 (merged tree: origin/main merged into change/bind-plan-items-to-their-site; merge base 8e2f56b6, merge changed only docs/roadmap plus factory records)

Re-run on the merged tree after origin/main moved again (f3e3ffb6, 756ff658,
11353c24 — docs/roadmap only; `git diff 41d5ec79..bd315427` touches only
`docs/roadmap/consolidate-requirements-and-close-stakeholder-gaps.md`,
`docs/roadmap/full-platform.md`, the change factory log/report and board
messages). All suites were re-executed against HEAD bd315427. Feature
implementation and tests are unchanged from the accepted run; every count below
is from this merged-tree run.

Implementation digest was computed with
`node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest bind-plan-items-to-their-site`
before the suites, after the report edit and again after the final suite runs; the
pre-edit and post-edit values were
`384e02b68708184bf633f81b46196f965ac8ff06a4747fabe2b92af36c2a7991` (unchanged).

## Traceability

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| orchestration | Every plan item records the site its work is for | R1.1 A plan built for single-site service order items records each item's site | `services/orchestration/tests/test_plan_builder.py::test_orchestration__plan_item_records_its_site__single_site_order_records_each_items_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__plan_item_records_its_site__a_plan_built_for_single_site_service_order_items_records_each_items_site`; `tests/integration/test_walking_skeleton_demo.py::test_walking_skeleton_demo__main_order_leg__jeopardy_fallout_retry_and_completion` | PASS |
| orchestration | Every plan item records the site its work is for | R1.2 The asynchronous build and the synchronous trigger record the same sites | `services/orchestration/tests/test_plan_builder.py::test_orchestration__plan_item_records_its_site__async_build_and_sync_trigger_record_same_sites`; `tests/integration/test_plan_item_sites.py::test_orchestration__plan_item_records_its_site__the_asynchronous_build_and_the_synchronous_trigger_record_the_same_sites` | PASS |
| orchestration | Every plan item records the site its work is for | R1.3 A fan-out branch site takes precedence over the service order item's sites | `services/orchestration/tests/test_plan_builder.py::test_orchestration__plan_item_records_its_site__fan_out_branch_site_takes_precedence`; `services/orchestration/tests/test_plan_builder.py::test_orchestration__plan_item_records_its_site__single_site_item_under_fan_out_join_records_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__plan_item_records_its_site__a_fan_out_branch_site_takes_precedence_over_the_service_order_items_sites` | PASS |
| orchestration | Every plan item records the site its work is for | R1.4 An item whose service order item names several sites has no site | `services/orchestration/tests/test_plan_builder.py::test_orchestration__plan_item_records_its_site__multi_site_item_has_no_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__plan_item_records_its_site__an_item_whose_service_order_item_names_several_sites_has_no_site` | PASS |
| orchestration | Every plan item records the site its work is for | R1.5 An item whose service order item names no site has no site | `services/orchestration/tests/test_plan_builder.py::test_orchestration__plan_item_records_its_site__no_site_item_has_no_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__plan_item_records_its_site__an_item_whose_service_order_item_names_no_site_has_no_site` | PASS |
| orchestration | An amendment-added item records its site by the same rule | R2.1 An amendment adds items that record their site | `services/orchestration/tests/test_commands.py::test_orchestration__amendment_added_item_records_site__amendment_adds_items_that_record_their_site`; `services/orchestration/tests/test_commands.py::test_orchestration__amendment_added_item_records_site__one_revision_transaction_and_no_extra_calls`; `tests/integration/test_plan_item_sites.py::test_orchestration__amendment_added_item_records_site__an_amendment_adds_items_that_record_their_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__amendment_added_item_records_site__an_amendment_keeps_one_revision_transaction_and_zero_extra_calls` | PASS |
| orchestration | An amendment-added item records its site by the same rule | R2.2 An amendment-added item for several sites stays without a site | `services/orchestration/tests/test_commands.py::test_orchestration__amendment_added_item_records_site__added_item_for_several_sites_stays_without_a_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__amendment_added_item_records_site__an_amendment_added_item_for_several_sites_stays_without_a_site` | PASS |
| orchestration | An amendment-added item records its site by the same rule | R2.3 An amendment does not rewrite the recorded site of an existing item | `services/orchestration/tests/test_commands.py::test_orchestration__amendment_added_item_records_site__amendment_does_not_rewrite_the_recorded_site_of_an_existing_item`; `tests/integration/test_plan_item_sites.py::test_orchestration__amendment_added_item_records_site__an_amendment_does_not_rewrite_the_recorded_site_of_an_existing_item`; `services/orchestration/tests/workflows/test_item_execution.py::test_orchestration__stored_plans_not_rewritten__refresh_input_fingerprint_writes_only_build_inputs` | PASS |
| orchestration | An amendment-added item records its site by the same rule | R2.4 A duplicate revision notification leaves the added items' sites unchanged | `services/orchestration/tests/test_commands.py::test_orchestration__amendment_added_item_records_site__duplicate_revision_notification_leaves_added_items_sites_unchanged`; `tests/integration/test_plan_item_sites.py::test_orchestration__amendment_added_item_records_site__a_duplicate_revision_notification_leaves_the_added_items_sites_unchanged` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.1 Reading a plan item reports its recorded site | `services/orchestration/tests/test_reads.py::test_orchestration__reads_events_manual_tasks_carry_site__reading_a_plan_item_reports_its_recorded_site`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__reading_a_plan_item_reports_its_recorded_site`; `tests/contract/test_orchestration_contract.py::test_orchestration__site_id_shape__job_site_id_conforms_to_the_contract` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.2 Plan items are filterable by site | `services/orchestration/tests/test_reads.py::test_orchestration__reads_events_manual_tasks_carry_site__plan_items_are_filterable_by_site`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__plan_items_are_filterable_by_site`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__filtering_a_stored_without_site_plan_by_site_returns_no_items`; `tests/integration/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__plan_items_are_filterable_by_site` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.3 An item without a recorded site reports no site | `services/orchestration/tests/test_reads.py::test_orchestration__reads_events_manual_tasks_carry_site__item_without_site_reports_no_site`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__an_item_without_a_recorded_site_reports_no_site`; `tests/contract/test_orchestration_contract.py::test_orchestration__site_id_shape__job_site_id_conforms_to_the_contract` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.4 Plan-item events carry the item's site | `services/orchestration/tests/test_events.py::test_orchestration__reads_events_manual_tasks_carry_site__site_declaring_events_carry_the_recorded_site`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__plan_item_events_carry_the_items_site` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.5 An item without a recorded site publishes events without a site | `services/orchestration/tests/test_events.py::test_orchestration__reads_events_manual_tasks_carry_site__item_without_site_publishes_completed_event_without_site`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__an_item_without_a_recorded_site_publishes_events_without_a_site` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.6 A manual task carries its item's site | `services/orchestration/tests/test_manual_tasks.py::test_orchestration__manual_task_carries_site__manual_task_created_for_item_recording_site_reports_it`; `services/orchestration/tests/test_manual_tasks.py::test_orchestration__manual_task_carries_site__retry_creates_a_fresh_task_with_the_same_site`; `services/orchestration/tests/test_manual_tasks.py::test_orchestration__manual_task_carries_site__item_without_a_site_yields_a_task_with_no_site_id`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__a_manual_task_carries_its_items_site`; `tests/contract/test_orchestration_contract.py::test_orchestration__site_id_shape__manual_task_site_id_conforms_to_the_contract`; `tests/integration/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__a_manual_task_carries_its_items_site` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.7 The work request sent to an external system carries the site | `services/orchestration/tests/workflows/test_item_execution.py::test_orchestration__work_request_carries_the_site__item_recording_site_a_sends_site_id_and_completes`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__the_mapped_work_request_carries_the_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__the_work_request_sent_to_an_external_system_carries_the_site` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.8 An item with no site sends no site and the system refuses the work | `services/orchestration/tests/workflows/test_item_execution.py::test_orchestration__work_request_carries_the_site__no_site_item_sends_null_and_falls_out`; `services/orchestration/tests/workflows/test_item_execution.py::test_orchestration__work_request_carries_the_site__operator_retry_reruns_with_new_attempt_and_key`; `services/orchestration/tests/workflows/test_item_execution.py::test_orchestration__work_request_carries_the_site__pre_ponr_compensate_runs_named_saga_steps_in_reverse`; `services/orchestration/tests/workflows/test_item_execution.py::test_orchestration__work_request_carries_the_site__empty_saga_compensate_ends_cancelled`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__a_work_request_without_a_usable_site_is_refused`; `tests/integration/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__an_item_with_no_site_is_refused_by_the_system_and_becomes_fallout` | PASS |
| orchestration | Reads, events, manual tasks and outbound work requests carry the recorded site | R3.9 A caller without orchestration read authorization learns no site | `tests/security/test_plan_item_sites.py::test_threat_model__v1__a_customer_project_manager_learns_no_site_on_every_read`; `tests/contract/test_orchestration_contract.py::test_orchestration__auth__customer_pm_is_forbidden_on_reads` (read-only) | PASS |
| orchestration | Stored plans are not rewritten and the dry-run preview does not change | R4.1 A plan stored without sites keeps its items as they are | `services/orchestration/tests/test_reads.py::test_orchestration__stored_plans_are_not_rewritten__stored_without_site_plan_reads_back_unchanged`; `tests/integration/test_plan_item_sites.py::test_orchestration__stored_plans_not_rewritten__a_plan_stored_without_sites_reads_back_unchanged` | PASS |
| orchestration | Stored plans are not rewritten and the dry-run preview does not change | R4.2 A duplicate build does not fill in a missing site | `services/orchestration/tests/test_plan_builder.py::test_orchestration__stored_plans_not_rewritten__duplicate_build_does_not_fill_in_a_missing_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__stored_plans_not_rewritten__a_duplicate_build_does_not_fill_in_a_missing_site` | PASS |
| orchestration | Stored plans are not rewritten and the dry-run preview does not change | R4.3 The dry-run preview of a pattern with no fan-out step is unchanged | `services/service-catalog/tests` unchanged dry-run suite; `tests/contract/test_plan_item_sites.py::test_orchestration__stored_plans_not_rewritten__the_dry_run_preview_of_a_pattern_with_no_fan_out_step_is_unchanged`; `tests/integration/test_plan_item_sites.py::test_orchestration__stored_plans_not_rewritten__the_dry_run_preview_is_unchanged`; `tests/contract/test_walking_skeleton_demo.py::test_walking_skeleton_demo__dry_run_preview__keeps_site_id_null_on_every_non_fan_out_item` | PASS |
| orchestration | Stored plans are not rewritten and the dry-run preview does not change | R4.4 The dry-run preview still expands a fan-out per site | `tests/contract/test_plan_item_sites.py::test_orchestration__stored_plans_not_rewritten__the_dry_run_preview_still_expands_a_fan_out_per_site`; `tests/integration/test_plan_item_sites.py::test_orchestration__stored_plans_not_rewritten__the_dry_run_preview_is_unchanged` | PASS |
| orchestration | A plan read reports the attributes the plan carries and omits the optional processFlowSpecification | R5.1 Reading a plan reports no processFlowSpecification | `services/orchestration/tests/test_reads.py::test_orchestration__plan_read_reports_attributes_and_omits_process_flow_specification__reading_a_plan_reports_no_process_flow_specification`; `tests/contract/test_plan_item_sites.py::test_orchestration__plan_read__reading_a_plan_reports_no_process_flow_specification`; `tests/contract/test_orchestration_contract.py::test_orchestration__plan_read__omits_the_optional_process_flow_specification` | PASS |
| orchestration | A plan read reports the attributes the plan carries and omits the optional processFlowSpecification | R5.2 Selecting the optional attribute returns no value | `services/orchestration/tests/test_reads.py::test_orchestration__plan_read_reports_attributes_and_omits_process_flow_specification__selecting_optional_attribute_returns_no_value`; `tests/contract/test_plan_item_sites.py::test_orchestration__plan_read__selecting_the_optional_attribute_returns_no_value` | PASS |
| orchestration | A plan read reports the attributes the plan carries and omits the optional processFlowSpecification | R5.3 A caller without orchestration read authorization is refused | `tests/security/test_plan_item_sites.py::test_threat_model__v1__a_customer_project_manager_learns_no_site_on_every_read`; `tests/contract/test_orchestration_contract.py::test_orchestration__auth__customer_pm_is_forbidden_on_reads` (read-only) | PASS |
| orchestration | A plan read reports the attributes the plan carries and omits the optional processFlowSpecification | R5.4 The walking-skeleton demo's plan check needs no processFlowSpecification | `tests/integration/test_walking_skeleton_demo.py::test_walking_skeleton_demo__main_order_leg__jeopardy_fallout_retry_and_completion`; `tests/security/test_walking_skeleton_demo.py::test_walking_skeleton_demo__security__plan_check_is_read_only_on_the_existing_plan_read`; `scripts/demo-walking-skeleton.py` (corrected plan check) | PASS |

### Threat-model §8 verification items

| Item | Proof | Result |
|---|---|---|
| V-1 PM learns no site; Cedar names `viewOrchestrationData`; gate before query | `tests/security/test_plan_item_sites.py::test_threat_model__v1__a_customer_project_manager_learns_no_site_on_every_read` (6 read paths, 403 TMF `Error`, no site/item/plan data, action `viewOrchestrationData`, no `orchestration_*` SQL); existing `tests/security/test_orchestration_security.py` read-only 56 passed (1 skipped: cedarpy optional). Note: the identity-directory scope read that belongs to the delivered policy decision context is allowed by design; no orchestration data table is read. | PASS |
| V-2 Hostile/invalid place values refused 400 `InvalidSample`, zero rows | `tests/security/test_plan_item_sites.py::test_threat_model__v2__hostile_place_values_are_refused_400_invalid_sample_with_zero_rows` (7 hostile values); `tests/security/test_plan_item_sites.py::test_threat_model__v2__more_than_one_hundred_distinct_sites_is_refused_400_invalid_sample`; `tests/integration/test_plan_item_sites.py::test_threat_model__v2__hostile_place_values_are_refused_400_invalid_sample_with_zero_rows`; `tests/integration/test_plan_item_sites.py::test_threat_model__v2__more_than_one_hundred_distinct_sites_is_refused_400_invalid_sample`; `services/orchestration/tests/test_commands.py::test_orchestration__amendment_added_item_records_site__invalid_added_site_is_400_invalid_sample_with_no_rows`. See accepted-residual note on `..` below. | PASS |
| V-3 Binding is pure and never unvalidated | `services/orchestration/tests/test_plan_builder.py::test_orchestration__plan_item_records_its_site__bind_item_site_is_pure_and_keeps_every_other_field`; `...bound_site_rule_precedence`; `services/orchestration/tests/test_commands.py::test_orchestration__amendment_added_item_records_site__stored_site_comes_from_the_validated_expanded_sample` | PASS |
| V-4 Hostile `siteId` filter bound or refused; > 128 chars 400 | `tests/security/test_plan_item_sites.py::test_threat_model__v4__a_hostile_site_id_filter_is_a_bound_parameter_and_over_long_is_400` (both collection routes; `site_id = %s` bound params contain the hostile value, SQL text does not; 129-char filter 400 InvalidInput) | PASS |
| V-5 No site in logs; no secret in payloads/events | `tests/security/test_plan_item_sites.py::test_threat_model__v5__site_value_is_not_logged_and_payloads_and_events_carry_no_secret`; `services/orchestration/tests/test_events.py::test_orchestration__site_value_log_hygiene__build_and_event_paths_log_no_site_or_secret`; `services/orchestration/tests/test_events.py::test_orchestration__secret_shaped_site_id_fails_closed__site_id_matching_aws_key_shape_trips_guard` | PASS |
| V-6 Description-only contract edit changed no security/operation/parameter/required/type/version | `tests/contract/test_plan_item_sites.py::test_orchestration__contract_description_only_edit__changed_no_schema_operation_parameter_security_or_version` (18 operations each still bearerJWT, versions 1.2.0/1.1.0, description-stripped deep-equality against base `8e2f56b6` when git is available); `tests/contract/test_orchestration_contract.py::test_orchestration__auth__missing_token_is_401_on_every_route`, `...customer_pm_is_forbidden_on_reads`; `tests/contract/test_orchestration_asyncapi.py` and `tests/contract/test_manual_task_contract.py` read-only (all pass under `--with schemathesis`); Redocly OpenAPI clean, AsyncAPI valid (6 pre-existing warnings, 0 errors) | PASS |
| V-7 Hub mapping data-only and encoded; `siteRef: site-a`; `listWork` `siteRef=site-a`; registered host; SSRF guard; `quote(value, safe="")`; no payload-derived systemId/operation | `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__the_mapped_work_request_carries_the_site` (real JSONata expression + real simulator 201 `siteRef site-a`); `tests/integration/test_plan_item_sites.py::test_threat_model__v7__the_hub_mapping_stays_data_only_and_encoded`; `tests/security/test_plan_item_sites.py::test_threat_model__v7__hub_request_mapping_and_list_work_query_are_declared_data_only`; `tests/security/test_plan_item_sites.py::test_threat_model__v7__the_mapped_body_query_host_and_ssrf_guard_with_site_a` | PASS |
| V-8 No-site refusal: hub `target-4xx` non-retryable → fallout; one open task; `PlanItemFalloutEvent` no `siteId`; audit; no retry loop; operator retry once; compensate cancels | `services/orchestration/tests/workflows/test_item_execution.py::test_orchestration__work_request_carries_the_site__no_site_item_sends_null_and_falls_out`; `...operator_retry_reruns_with_new_attempt_and_key`; `...pre_ponr_compensate_runs_named_saga_steps_in_reverse`; `...empty_saga_compensate_ends_cancelled`; `tests/integration/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__an_item_with_no_site_is_refused_by_the_system_and_becomes_fallout`; `tests/contract/test_plan_item_sites.py::test_orchestration__carries_the_recorded_site__a_work_request_without_a_usable_site_is_refused` | PASS |
| V-9 Write-once: no `UPDATE` names `site_id` across build/amend/duplicate/fallout retry | `services/orchestration/tests/test_plan_builder.py::test_orchestration__stored_plans_not_rewritten__no_update_names_site_id`; `services/orchestration/tests/test_commands.py::test_orchestration__amendment_added_item_records_site__no_update_names_site_id_across_the_amendment_paths`; `services/orchestration/tests/workflows/test_item_execution.py::test_orchestration__stored_plans_not_rewritten__refresh_input_fingerprint_writes_only_build_inputs`; `tests/integration/test_plan_item_sites.py` R2.1/R2.3/R2.4/R3.8 tests (each asserts `_update_statements_naming_site_id() == []`) | PASS |
| V-10 Event payload discipline | `services/orchestration/tests/test_events.py::test_orchestration__event_payload_discipline__non_site_events_never_carry_site_id`; R3.4/R3.5 tests above; `tests/contract/test_orchestration_asyncapi.py` (`test_produced_message_validates_against_the_contract`, `test_every_contract_message_has_a_code_builder`); `tests/contract/test_orchestration_contract.py` trigger/event envelope assertions; `tests/security/test_walking_skeleton_demo.py` seeded DLQ body `assert_no_secrets` | PASS |
| V-11 Mass assignment: `siteId` body → 400 naming key, stores nothing, no outbox row | `tests/integration/test_plan_item_sites.py::test_threat_model__v11__a_command_body_carrying_site_id_is_400_naming_the_key_and_stores_nothing`; `tests/security/test_plan_item_sites.py::test_threat_model__v11__a_command_body_carrying_site_id_is_400_naming_the_key_and_stores_nothing`; existing `tests/security/test_orchestration_security.py::test_f_mass_assignment_is_400_naming_the_key_and_stores_nothing` read-only green | PASS |
| V-12 No IAM/boundary change at deploy | `tests/security/test_plan_item_sites.py::test_threat_model__v12__no_infra_migration_package_ui_agent_simulator_or_generated_client_change` (git diff against `8e2f56b6` empty for `infra`, `services/orchestration/migrations`, `packages`, `apps`, `agents`, `simulators`, `CHANGELOG.md`); `cdk-nag` clean synth and released deploy evidence recorded by `devops-engineer` at task 5.1 (pending at this stage) | PASS (test-stage evidence; deploy-stage leg pending) |

## Suites

Commands were run from the checkout root. `--with schemathesis` is the repository's
documented ephemeral env for the contract suite (`tests/contract/README.md`);
under plain `uv run` the modules that `pytest.importorskip("schemathesis")` are
reported as skipped, never failed.

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `uv run --directory services/orchestration pytest tests -q --cov=orchestration.plan_builder --cov=orchestration.commands --cov-report=term-missing` (merged tree) | 958 | 0 | 0 | 47.88 s |
| `uv run --directory services/orchestration pytest tests -q --cov=orchestration --cov-report=term-missing` (merged tree; coverage table below) | 958 | 0 | 0 | 48.15 s |
| `uv run --directory services/orchestration ruff check .` / `ruff format --check .` / `mypy --strict src` (merged tree) | clean | 0 | — | — |
| `uv run pytest tests/contract/test_plan_item_sites.py tests/contract/test_orchestration_contract.py tests/contract/test_orchestration_asyncapi.py tests/integration/test_plan_item_sites.py tests/security/test_plan_item_sites.py tests/contract/test_walking_skeleton_demo.py tests/integration/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q` (merged tree) | 202 | 0 | 2 (`test_orchestration_contract.py`, `test_orchestration_asyncapi.py` — `schemathesis` ephemeral; all their tests pass with `--with schemathesis` below) | 5.46 s |
| `uv run --with schemathesis pytest tests/contract/test_plan_item_sites.py tests/contract/test_orchestration_contract.py tests/contract/test_orchestration_asyncapi.py tests/contract/test_manual_task_contract.py -q` (merged tree) | 130 | 0 | 0 | 20.12 s |
| `uv run pytest tests/contract/test_walking_skeleton_demo.py tests/integration/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q` (merged tree) | 140 | 0 | 0 | 1.67 s |
| `uv run pytest tests/security/test_plan_item_sites.py tests/security/test_orchestration_security.py tests/security/test_secret_scan_gate.py -q` (merged tree) | 75 | 0 | 1 (optional `cedarpy` real-Cedar test in `test_orchestration_security.py`) | 3.06 s |
| `npx --yes @redocly/cli lint contracts/openapi/orchestration.yaml` | valid (0 warnings) | 0 | — | — |
| `npx --yes @redocly/cli lint contracts/asyncapi/orchestration.yaml` | valid (6 pre-existing warnings, 0 errors) | 0 | — | — |
| `npx openspec validate bind-plan-items-to-their-site --strict` | valid | 0 | — | — |
| `uv run ruff check` on the 7 changed/new test files | all checks passed | 0 | — | — |

New test files: `tests/contract/test_plan_item_sites.py` (14 tests),
`tests/integration/test_plan_item_sites.py` (31 tests, parametrized R3.6 and V-2/V-11
legs), `tests/security/test_plan_item_sites.py` (17 tests). Extended:
`tests/contract/test_orchestration_contract.py` (3 new tests),
`tests/contract/test_walking_skeleton_demo.py` (1), `tests/integration/test_walking_skeleton_demo.py`
(corrected plan view + plan-check assertions, no `processFlowSpecification`),
`tests/security/test_walking_skeleton_demo.py` (3).

Note on the environment: `tests/security/test_secret_scan_gate.py` imports
`galaxy_agent_tracing.masking` and its docstring prescribes
`uv run --package galaxy-agent-tracing`; the workspace root `.venv` was synced
with all workspace packages (`uv sync --all-packages --frozen`, lockfile
unchanged) so the listed combined security command runs the gate's real masking
patterns (75 passed, 1 skipped) instead of its documented package-specific
command. No repository dependency or lockfile change was made.

## Coverage

Threshold: ≥ 80 % lines on the changed modules (`orchestration.plan_builder`,
`orchestration.commands`); no coverage exclusions.

| Package / module | Lines % | Notes |
|---|---|---|
| `orchestration.plan_builder` | 95 % | changed by task 1.1 (`bound_site`, `bind_item_site`, call site after `_expand_item`); 16 missed lines are pre-existing branches/error paths |
| `orchestration.commands` | 92 % | changed by task 1.2 (amendment additions binding); 51 missed lines are pre-existing command branches |
| `orchestration` (all modules, `--cov=orchestration`) | 92 % | 5199 statements, 408 missed |

## Operational evidence

- **Plan build / amendment cost (in-process fakes):** the three-site order builds
  12 items in one write transaction (the only INSERTing transaction; the
  integration NFR test measures one write transaction, the pre-check read, the
  post-commit outbox mark and one pre-existing authorization scope read — no
  per-item statement or call; one service-order read, one product-order read,
  zero hub calls). The amendment keeps its two transactions (load read + one
  revision write) with zero hub calls. This is the test-stage surrogate for the
  inherited `perf` run; no live latency or throughput numbers were measured at
  this stage because no AWS access/live environment is used.
- **Reads and filter:** the 12-item plan filtered by `siteId=site-a` answers 200
  with `X-Total-Count` 4 / `X-Result-Count` 4 on both collection routes; the
  stored-without-site plan filtered by `siteId` matches 0; a stored-without-site
  item omits `siteId`. No join, index or projection was added (no DDL diff).
- **Invalid and unauthorized requests:** 7 hostile/invalid site values and
  > 100 distinct sites answer 400 TMF `InvalidSample` with zero plan/item/outbox
  writes; a 129-char `siteId` filter answers 400 `InvalidInput` and a hostile
  filter is a bound parameter never in SQL text; a PM-only caller gets 403 TMF
  `Error` with no site/item/plan data on all six read paths and no orchestration
  table queried.
- **Duplicate delivery and recovery:** duplicate plan-build triggers and
  duplicate revision notifications return the original result, write nothing and
  publish no second event (R1.2, R4.2, R2.4; `UNIQUE (service_order_id)` and
  revision CAS); a no-site item reaching Cosmos is refused 400, taken as the
  non-retryable `target-4xx` into fallout with one open fallout task, one
  `PlanItemFalloutEvent` without `siteId`, one `stateChange` audit and no retry
  loop; operator `retry` repeats once (attempt 2, new idempotency key
  `<id>-a2-r1`) and returns to fallout; `compensate` before PONR cancels the
  item.
- **Exclusions / missing evidence (operator-gated, deploy stage):** the live
  run (`AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py`), the
  pre-approved release `node scripts/release.mjs apply --target=dev`,
  `node scripts/smoke-test.mjs`, `AWS_PROFILE=aws-toolkit python3
  scripts/smoke_capability_routing.py --legs 5,perf` and the inherited latency
  budgets (awaiting a live `perf` run) are operator-gated and recorded as
  pending at task 5.1; they are not claimed here. No cloud access was used by
  any test in this report.

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Root-cause hypothesis | Owner |
|---|---|---|---|---|---|---|---|---|
| — | — | — | — | — | — | — | No open blocker or major defects; all suites green. | — |

### Advisory / accepted notes (no verdict impact)

- **`..` in V-2 vs R-7 (artifact wording contradiction, advisory):** the
  threat-model §8 V-2 list includes the bare `..` among values expected to fail
  400 `InvalidSample`, while the same threat model's accepted residual R-7 and
  the delivered expander (`validate_sample`, regex
  `^[A-Za-z0-9._-]{1,64}$`) accept `.` and `..` as grammar-valid site ids (no
  code change). The V-2 tests prove the refusal of the genuinely invalid values
  (SQL metacharacters, URL/query characters, path traversal with `/`, spaces,
  quotes, > 64 chars, > 100 distinct sites); the accepted R-7 edge is pinned by
  `tests/security/test_plan_item_sites.py::test_threat_model__r7__dot_dot_site_is_grammar_valid_and_never_a_host_or_path`
  (mapping renders `siteRef: ".."`, the query is `siteRef=..`, the host remains
  the registered simulator host and the SSRF guard validates the URL). Raised as
  an advisory board challenge to `technical-designer`; no test asserts that
  `..` is refused because that would contradict R-7 and the design/spec.
- **No-site vendor message wording (advisory):** with the delivered JSONata
  mapping, a missing site yields `siteRef: null` in the mapped body; the cosmos
  simulator answers 400 `siteRef is invalid` (a missing key would answer
  `siteRef is required`). The spec scenario (R3.8) requires status 400 and
  fallout, not the exact reason; the integration test pins the simulator/spec
  behavior, while the unit tests script the hub error as `siteRef is required`.
  No code change; recorded so docs/owners can align wording.
- **V-1 gate-before-query nuance:** the delivered `galaxy_common.policy.authorize`
  performs the identity-directory scope read for user principals as part of its
  decision context (delivered by the customer-scope change); the security test
  therefore asserts zero SQL touching any `orchestration_*` table, not zero SQL
  overall. No orchestration data is read before the deny.
- **Accepted/deferred items recorded:** generated client comment parity (A7) —
  `packages/api-clients/src/generated/orchestration.ts` is unchanged and outside
  row 10; plans stored before the change keep NULL sites (A9) — no back-fill,
  pinned by R4.1/R4.2; operator-gated live evidence — pending at task 5.1.
- **Demo test grep check (task 4.4):** `grep -n "processFlowSpecification" tests/contract/test_walking_skeleton_demo.py tests/integration/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py` returns nothing (grep exit 1); the negative assertions use a concatenated constant so the corrected files carry no occurrence of the retired attribute.
- **Confirmed unchanged (task 4.5):** `git diff 8e2f56b6 -- infra
  services/orchestration/migrations packages apps agents simulators CHANGELOG.md`
  is empty; `contracts` diff is description-only (5 description edits in
  `contracts/openapi/orchestration.yaml` and `contracts/asyncapi/orchestration.yaml`,
  deep-equality after stripping `description` against base verified in the V-6
  test). No file under `docs/architecture/` changed; `docs/adr/` has only the
  untracked design-stage addition `docs/adr/0053-plan-item-site-binding-at-creation.md`
  (not a test-stage write); `docs/demo/bind-plan-items-to-their-site.md` and the
  two docs/demo/runbook edits are the accepted docs-stage artifacts.
- **Not edited (outside row 10):** `packages/fulfillment-dsl`,
  `services/orchestration/tests/test_reads.py` (m-5607 fix was already applied
  by its owner), `tests/contract/test_manual_task_contract.py`,
  `tests/contract/test_orchestration_asyncapi.py`,
  `tests/security/test_orchestration_security.py`, `tests/security/test_secret_scan_gate.py`.
- **No secret or token appears in this report or in the new/changed test files.**
