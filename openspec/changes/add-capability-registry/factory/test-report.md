# Test report: add-capability-registry

Verdict: PASS
Validation receipt: e08c5d04-ac9b-4b14-9acf-b3899aec3f55:1
Implementation digest: 2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946
Run: 2026-12-28T21:06:34Z · a9f05b8b (branch change/add-capability-registry, post-merge base)

**Re-test after base merge** (main merged into `change/add-capability-registry`
at merge commit `a9f05b8b`, bringing `3d768a93` perf and `04985684` roadmap
`Writes`; feature commit `0c3ca143`; previous re-test commit `1e3ae44b`):
implementation digest moved to
`2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946` (verified
identical immediately before and after the final full run); validation receipt
unchanged (`e08c5d04-ac9b-4b14-9acf-b3899aec3f55:1`). All suites were re-run
fresh on the merged base; test counts are unchanged (py-common 439,
fulfillment-dsl 199, service-catalog 730, integration-hub 605, orchestration
781, contract 240, integration 32, migration bundles 12+11, infra stacks 120),
integration-hub coverage rose to 86% because the merged base's `health.py`
change adds four covered statements (total 3657 stmts / 530 miss), and the
operator-gated dev deploy/smoke/live-e2e/perf gap is unchanged. No new
defects; CR-M1 fix/tests and all prior advisories are preserved below.

**Previous re-test after CR-M1** (fix run 7272ecad; implementation changed:
`packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/{models,validate}.py`,
`packages/fulfillment-dsl/tests/{test_validate,test_canonical}.py`,
`services/service-catalog/tests/{test_patterns,test_api_patterns}.py`): CR-M1
(explicit JSON `null` on a `callSystem` target field) is rejected and pinned
by the existing unit/API tests plus the contract-level DSL pin; see the
traceability table and CR-M1 regression row below.

Tasks: 5.1 (contract tests), 5.2 (local integration tests), 5.3 (API-level
Playwright e2e — operator-gated), 5.4 (traceability / coverage / audits /
report). All 87 spec scenarios map to at least one named passing automated
test (the only skip is the operator-gated dev API e2e, which skips with an
explicit reason because `infra/cdk-outputs.dev.json` and the dev demo tokens
are absent — automatic deployment is OFF). One minor pre-existing defect
(DEF-1) remains as an accepted out-of-scope advisory; no blocker or major
defect remains (CR-M1 fixed and verified).

## Traceability

Every `#### Scenario:` across the three spec deltas (integration-hub 11
requirements / 40 scenarios, orchestration 8 requirements / 28 scenarios,
fulfillment-patterns 5 ADDED requirements / 14 scenarios + MODIFIED `Step
kinds carry the fields their kind requires` / 5 scenarios = 25 requirement
headings / 87 scenarios). Test paths are relative to the repository root.

### integration-hub (40 scenarios)

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| integration-hub | Capability vocabulary is a TMF630-style registry | Register a capability | `tests/contract/test_capability_routing_contract.py::test_capability_routing__register_read_unknown_invalid_duplicate`; `services/integration-hub/tests/test_routing.py::test_capability_registry__register_and_read` | PASS |
| integration-hub | Capability vocabulary is a TMF630-style registry | Reading an unknown capability returns a TMF 404 | `tests/contract/test_capability_routing_contract.py::test_capability_routing__register_read_unknown_invalid_duplicate`; `tests/contract/test_capability_routing_contract.py::test_capability_routing__status_matrix_404_400_409_and_tmf_shape`; `tests/integration/test_capability_routing_local.py::test_hub_error_matrix_401_404_409_and_validation` | PASS |
| integration-hub | Capability vocabulary is a TMF630-style registry | An invalid capability name is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__register_read_unknown_invalid_duplicate`; `tests/integration/test_capability_routing_local.py::test_hub_error_matrix_401_404_409_and_validation`; `services/integration-hub/tests/test_routing.py::test_capability_registry__invalid_name_rejected_naming_value` | PASS |
| integration-hub | Capability vocabulary is a TMF630-style registry | A duplicate capability name is a conflict | `tests/contract/test_capability_routing_contract.py::test_capability_routing__register_read_unknown_invalid_duplicate`; `tests/contract/test_capability_routing_contract.py::test_capability_routing__status_matrix_404_400_409_and_tmf_shape`; `services/integration-hub/tests/test_routing.py::test_capability_registry__duplicate_name_is_conflict` | PASS |
| integration-hub | Capability vocabulary is a TMF630-style registry | Capability collection retrieval is paginated with totals | `tests/contract/test_capability_routing_contract.py::test_capability_routing__paging_headers_on_new_collections`; `tests/integration/test_capability_routing_local.py::test_hub_capability_crud_versioning_audit_and_idempotent_replay` | PASS |
| integration-hub | Capability and routing configuration requires integration-engineer authorization | Unauthenticated capability management is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__every_new_operation_requires_a_token`; `tests/integration/test_capability_routing_local.py::test_hub_error_matrix_401_404_409_and_validation`; `services/integration-hub/tests/test_capability_api.py::test_every_new_route_requires_a_valid_token` | PASS |
| integration-hub | Capability and routing configuration requires integration-engineer authorization | A caller without the integration-engineer role is forbidden | `tests/contract/test_capability_routing_contract.py::test_capability_routing__authorization_matrix_401_403_503_and_allow`; `tests/integration/test_capability_routing_local.py::test_hub_policy_allow_deny_raise_and_force_fail`; `services/integration-hub/tests/test_capability_api.py::test_customer_project_manager_is_forbidden_on_every_new_route` | PASS |
| integration-hub | Capability and routing configuration requires integration-engineer authorization | A caller without hub read authorization cannot read capability configuration | `tests/contract/test_capability_routing_contract.py::test_capability_routing__authorization_matrix_401_403_503_and_allow`; `tests/integration/test_capability_routing_local.py::test_hub_policy_allow_deny_raise_and_force_fail`; `services/integration-hub/tests/test_capability_api.py::test_cpm_cannot_read_existing_capability_configuration` | PASS |
| integration-hub | Capability and routing configuration requires integration-engineer authorization | An authorized integration engineer can read and write capability configuration | `tests/contract/test_capability_routing_contract.py::test_capability_routing__authorization_matrix_401_403_503_and_allow`; `tests/integration/test_capability_routing_local.py::test_hub_policy_allow_deny_raise_and_force_fail`; `services/integration-hub/tests/test_capability_api.py::test_register_capability_201_and_read_it_by_id_and_collection` | PASS |
| integration-hub | Capability adapters bind a capability to a registered system operation | Create a capability adapter | `tests/contract/test_capability_routing_contract.py::test_capability_routing__adapter_reference_validation`; `tests/integration/test_capability_routing_local.py::test_hub_capability_crud_versioning_audit_and_idempotent_replay`; `services/integration-hub/tests/test_routing.py::test_capability_adapter__create_read_and_list` | PASS |
| integration-hub | Capability adapters bind a capability to a registered system operation | An adapter naming an unregistered capability is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__adapter_reference_validation`; `services/integration-hub/tests/test_routing.py::test_capability_adapter__unregistered_capability_rejected` | PASS |
| integration-hub | Capability adapters bind a capability to a registered system operation | An adapter naming an unregistered system is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__adapter_reference_validation`; `services/integration-hub/tests/test_routing.py::test_capability_adapter__unregistered_system_rejected` | PASS |
| integration-hub | Capability adapters bind a capability to a registered system operation | An adapter naming an undeclared operation is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__adapter_reference_validation`; `services/integration-hub/tests/test_routing.py::test_capability_adapter__undeclared_operation_rejected` | PASS |
| integration-hub | Capability adapters bind a capability to a registered system operation | Reading an unknown adapter returns a TMF 404 | `tests/contract/test_capability_routing_contract.py::test_capability_routing__adapter_reference_validation`; `services/integration-hub/tests/test_routing.py::test_capability_adapter__unknown_or_malformed_id_is_404` | PASS |
| integration-hub | Routing rules are effective-dated, context-keyed configuration | Create a routing rule with conditions and an effective window | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_create_filter_and_default_rule`; `services/integration-hub/tests/test_routing.py::test_routing_rules__create_writes_head_and_immutable_version` | PASS |
| integration-hub | Routing rules are effective-dated, context-keyed configuration | Routing rule collection is filterable by capability and paginated | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_create_filter_and_default_rule`; `tests/contract/test_capability_routing_contract.py::test_capability_routing__paging_headers_on_new_collections`; `services/integration-hub/tests/test_routing.py::test_routing_rules__list_filter_order_paging_and_fields` | PASS |
| integration-hub | Routing rules are effective-dated, context-keyed configuration | A default rule with no conditions is accepted | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_create_filter_and_default_rule`; `services/integration-hub/tests/test_routing.py::test_routing_rules__empty_conditions_default_rule_and_effective_to` | PASS |
| integration-hub | Routing rule validation rejects invalid configuration | An unknown condition attribute is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_validation_matrix`; `services/integration-hub/tests/test_routing.py::test_routing_rules__invalid_save_rejected_naming_value` | PASS |
| integration-hub | Routing rule validation rejects invalid configuration | An empty condition value is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_validation_matrix`; `services/integration-hub/tests/test_routing.py::test_routing_rules__invalid_save_rejected_naming_value` | PASS |
| integration-hub | Routing rule validation rejects invalid configuration | An invalid effective window is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_validation_matrix`; `tests/integration/test_capability_routing_local.py::test_hub_error_matrix_401_404_409_and_validation`; `services/integration-hub/tests/test_routing.py::test_routing_rules__invalid_save_rejected_naming_value` | PASS |
| integration-hub | Routing rule validation rejects invalid configuration | An adapter of another capability is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_validation_matrix`; `services/integration-hub/tests/test_routing.py::test_routing_rules__adapter_of_another_capability_rejected` | PASS |
| integration-hub | Routing rule validation rejects invalid configuration | A duplicate priority within a capability is a conflict | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_validation_matrix`; `services/integration-hub/tests/test_routing.py::test_routing_rules__duplicate_priority_conflict_names_conflicting_rule` | PASS |
| integration-hub | Routing rule validation rejects invalid configuration | An unregistered capability is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_validation_matrix`; `services/integration-hub/tests/test_routing.py::test_routing_rules__unregistered_capability_rejected` | PASS |
| integration-hub | Routing rules are versioned, audited and capability-immutable | Updating a routing rule creates a new version and an audit record | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_versioning_audit_and_capability_immutable`; `tests/integration/test_capability_routing_local.py::test_hub_capability_crud_versioning_audit_and_idempotent_replay`; `services/integration-hub/tests/test_routing.py::test_routing_rules__patch_appends_version_and_keeps_original` | PASS |
| integration-hub | Routing rules are versioned, audited and capability-immutable | Patching a routing rule's capability is refused | `tests/contract/test_capability_routing_contract.py::test_capability_routing__route_versioning_audit_and_capability_immutable`; `services/integration-hub/tests/test_routing.py::test_routing_rules__patch_refuses_capability_unknown_key_and_null` | PASS |
| integration-hub | Capability routing resolution is deterministic and context-based | The matching rule with the smallest priority wins | `tests/contract/test_capability_routing_contract.py::test_capability_routing__resolution_smallest_priority_mismatch_and_default`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_window_priority_default_and_absent_attribute`; `services/integration-hub/tests/test_routing.py::test_resolution__smallest_priority_wins_and_returns_automated` | PASS |
| integration-hub | Capability routing resolution is deterministic and context-based | A rule with a mismatching condition does not match | `tests/contract/test_capability_routing_contract.py::test_capability_routing__resolution_smallest_priority_mismatch_and_default`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_window_priority_default_and_absent_attribute`; `services/integration-hub/tests/test_routing.py::test_resolution__manual_fallback_mismatch_and_per_capability_isolation` | PASS |
| integration-hub | Capability routing resolution is deterministic and context-based | A default rule matches any context | `tests/contract/test_capability_routing_contract.py::test_capability_routing__resolution_smallest_priority_mismatch_and_default`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_window_priority_default_and_absent_attribute`; `services/integration-hub/tests/test_resolution.py::test_resolution__deterministic_and_context_based__empty_conditions_rule_matches_all_contexts` | PASS |
| integration-hub | Capability routing resolution is deterministic and context-based | A rule applies only within its effective window | `tests/contract/test_capability_routing_contract.py::test_capability_routing__resolution_effective_window_is_half_open`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_window_priority_default_and_absent_attribute`; `services/integration-hub/tests/test_routing.py::test_resolution__effective_window_boundaries` | PASS |
| integration-hub | Capability routing resolution is deterministic and context-based | The same input resolves identically on repetition | `tests/contract/test_capability_routing_contract.py::test_capability_routing__resolution_is_repeatable_and_queryable_without_side_effects`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_is_side_effect_free`; `services/integration-hub/tests/test_resolution.py::test_resolution__deterministic_and_context_based__repeated_inputs_yield_identical_result` | PASS |
| integration-hub | Capability routing resolution is queryable without side effects | Resolution query returns the selected automated adapter | `tests/contract/test_capability_routing_contract.py::test_capability_routing__resolution_is_repeatable_and_queryable_without_side_effects`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_is_side_effect_free`; `services/integration-hub/tests/test_routing.py::test_resolution__smallest_priority_wins_and_returns_automated` | PASS |
| integration-hub | Capability routing resolution is queryable without side effects | Resolution query returns the manual fallback when no rule matches | `tests/contract/test_capability_routing_contract.py::test_capability_routing__resolution_is_repeatable_and_queryable_without_side_effects`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_manual_fallback_is_per_capability`; `services/integration-hub/tests/test_routing.py::test_resolution__manual_fallback_mismatch_and_per_capability_isolation` | PASS |
| integration-hub | Capability routing resolution is queryable without side effects | An invalid resolution query is rejected | `tests/contract/test_capability_routing_contract.py::test_capability_routing__resolution_is_repeatable_and_queryable_without_side_effects`; `tests/contract/test_capability_routing_contract.py::test_capability_routing__status_matrix_404_400_409_and_tmf_shape`; `services/integration-hub/tests/test_routing.py::test_resolution__query_validation_rejects_malformed`; `services/integration-hub/tests/test_routing.py::test_resolution__unregistered_capability_is_404` | PASS |
| integration-hub | Every capability has a generic manual adapter fallback | A capability with no matching route resolves to its manual adapter | `tests/contract/test_capability_routing_contract.py::test_capability_routing__manual_fallback_is_per_capability`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_manual_fallback_is_per_capability`; `services/integration-hub/tests/test_resolution.py::test_resolution__manual_fallback__no_matching_rule_returns_none` | PASS |
| integration-hub | Every capability has a generic manual adapter fallback | Manual fallback is resolved per capability | `tests/contract/test_capability_routing_contract.py::test_capability_routing__manual_fallback_is_per_capability`; `tests/integration/test_capability_routing_local.py::test_hub_resolution_manual_fallback_is_per_capability`; `services/integration-hub/tests/test_routing.py::test_resolution__manual_fallback_mismatch_and_per_capability_isolation` | PASS |
| integration-hub | Routing configuration changes take effect by effective date with no deployment | A scheduled rule takes effect at its effective instant | `tests/contract/test_capability_routing_contract.py::test_capability_routing__effective_date_changes_take_effect_without_deploy`; `tests/integration/test_capability_routing_local.py::test_hub_effective_date_takes_effect_without_deploy`; `services/integration-hub/tests/test_routing.py::test_routing__scheduled_rule_takes_effect_without_deploy` | PASS |
| integration-hub | Routing configuration changes take effect by effective date with no deployment | A new vendor adapter is onboarded through adapter and routing configuration only | `tests/contract/test_capability_routing_contract.py::test_capability_routing__effective_date_changes_take_effect_without_deploy`; `tests/integration/test_capability_routing_local.py::test_hub_effective_date_takes_effect_without_deploy`; `services/integration-hub/tests/test_capability_api.py::test_resolution_returns_the_winning_automated_adapter` | PASS |
| integration-hub | Routing configuration changes take effect by effective date with no deployment | A scheduled routing rule swaps the adapter from its effective instant | `tests/contract/test_capability_routing_contract.py::test_capability_routing__effective_date_changes_take_effect_without_deploy`; `services/integration-hub/tests/test_routing.py::test_routing__scheduled_rule_takes_effect_without_deploy` | PASS |
| integration-hub | Capability and routing configuration creation is idempotent | Re-submitting an adapter creation with the same key returns the original | `tests/contract/test_capability_routing_contract.py::test_capability_routing__idempotent_creates_replay_original_identity`; `tests/integration/test_capability_routing_local.py::test_hub_capability_crud_versioning_audit_and_idempotent_replay`; `services/integration-hub/tests/test_capability_api.py::test_adapter_create_replay_and_different_keys` | PASS |
| integration-hub | Capability and routing configuration creation is idempotent | Different keys create separate adapters | `tests/contract/test_capability_routing_contract.py::test_capability_routing__idempotent_creates_replay_original_identity`; `tests/integration/test_capability_routing_local.py::test_hub_capability_crud_versioning_audit_and_idempotent_replay`; `services/integration-hub/tests/test_capability_api.py::test_adapter_create_replay_and_different_keys` | PASS |

### orchestration (28 scenarios)

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| orchestration | Capability call steps resolve to an adapter at plan-item creation | An automated capability call resolves by order context | `tests/contract/test_manual_task_contract.py::test_manual_task__sync_plan_build_pins_resolved_routing_on_items`; `tests/integration/test_manual_task_local.py::test_orchestration_plan_build_resolves_once_and_duplicate_trigger_zero_calls`; `services/orchestration/tests/test_plan_builder.py::test_automated_capability_pins_resolved_routing` | PASS |
| orchestration | Capability call steps resolve to an adapter at plan-item creation | Order context selects between vendor adapters | `services/orchestration/tests/test_plan_builder.py::test_order_context_selects_between_vendor_adapters`; `tests/integration/test_manual_task_local.py::test_orchestration_second_vendor_uses_same_pattern_and_version` | PASS |
| orchestration | Capability call steps resolve to an adapter at plan-item creation | Fixed-system call steps keep working unchanged | `services/orchestration/tests/test_plan_builder.py::test_fixed_system_items_pin_all_null_and_make_no_calls`; `tests/contract/test_manual_task_contract.py::test_manual_task__job_reads_report_resolved_routing_and_completion_data`; `services/orchestration/tests/test_plan_builder.py::test_product_order_read_is_skipped_without_capability_steps` | PASS |
| orchestration | Capability call steps resolve to an adapter at plan-item creation | A second vendor is onboarded without a workflow change | `tests/integration/test_manual_task_local.py::test_orchestration_second_vendor_uses_same_pattern_and_version`; `services/orchestration/tests/test_plan_builder.py::test_order_context_selects_between_vendor_adapters`; `services/orchestration/tests/test_plan_builder.py::test_in_flight_plan_keeps_its_pattern_version` | PASS |
| orchestration | Plan building rejects unregistered capabilities and resolves deterministically | The synchronous trigger rejects an unregistered capability with a 400 | `tests/contract/test_manual_task_contract.py::test_manual_task__sync_plan_build_unregistered_capability_is_400_naming_it`; `tests/integration/test_manual_task_local.py::test_orchestration_sync_plan_build_unregistered_capability_400_no_plan_event`; `services/orchestration/tests/test_plan_builder.py::test_unregistered_capability_is_400_naming_it_with_no_plan_outbox_or_event` | PASS |
| orchestration | Plan building rejects unregistered capabilities and resolves deterministically | The asynchronous plan build logs an unregistered capability and acknowledges the event | `tests/integration/test_manual_task_local.py::test_orchestration_async_plan_build_unregistered_capability_logs_and_acks`; `services/orchestration/tests/test_coordinator.py::test_async_unregistered_capability_logs_tmf_rejection_and_acks` | PASS |
| orchestration | Plan building rejects unregistered capabilities and resolves deterministically | Synchronous and asynchronous plan building resolve to the same adapter | `services/orchestration/tests/test_coordinator.py::test_sync_and_async_entries_resolve_same_pinned_target_with_zero_extra_hub_call` | PASS |
| orchestration | Plan building rejects unregistered capabilities and resolves deterministically | Identical context resolves to the same adapter | `tests/integration/test_manual_task_local.py::test_orchestration_plan_build_resolves_once_and_duplicate_trigger_zero_calls`; `services/orchestration/tests/test_plan_builder.py::test_identical_context_resolves_to_the_same_adapter` | PASS |
| orchestration | A plan item keeps its resolved routing for its lifetime | An in-flight item keeps manual routing after an automated route takes effect | `tests/integration/test_manual_task_local.py::test_orchestration_amendment_add_resolves_at_amendment_instant_existing_kept`; `services/orchestration/tests/test_commands.py::test_amendment_added_capability_item_resolves_at_amendment_instant`; `services/orchestration/tests/test_repository.py::test_insert_item_persists_the_pinned_routing_columns` | PASS |
| orchestration | A plan item keeps its resolved routing for its lifetime | An amendment-added item resolves with the routing effective at addition | `tests/integration/test_manual_task_local.py::test_orchestration_amendment_add_resolves_at_amendment_instant_existing_kept`; `services/orchestration/tests/test_commands.py::test_amendment_added_capability_item_resolves_at_amendment_instant` | PASS |
| orchestration | A plan item keeps its resolved routing for its lifetime | A past-PONR change leaves the resolved routing unchanged | `services/orchestration/tests/test_commands.py::test_amendment_past_ponr_rejection_keeps_pinned_routing_and_skips_resolution`; `services/orchestration/tests/test_commands.py::test_amendment_amended_in_place_item_keeps_routing_and_is_not_resolved` | PASS |
| orchestration | Resolved capability routing is exposed on plan-item reads | An automated item read reports its capability and adapter | `tests/contract/test_manual_task_contract.py::test_manual_task__job_reads_report_resolved_routing_and_completion_data`; `services/orchestration/tests/test_reads.py::test_automated_item_read_reports_capability_and_adapter` | PASS |
| orchestration | Resolved capability routing is exposed on plan-item reads | A manual item read reports manual kind and its task | `tests/contract/test_manual_task_contract.py::test_manual_task__job_reads_report_resolved_routing_and_completion_data`; `services/orchestration/tests/test_reads.py::test_manual_item_read_reports_manual_kind_and_its_task` | PASS |
| orchestration | Resolved capability routing is exposed on plan-item reads | A caller without orchestration read authorization cannot read resolved routing | `services/orchestration/tests/test_reads.py::test_caller_without_read_authorization_cannot_see_resolved_routing`; `services/orchestration/tests/test_router.py::test_customer_project_manager_is_forbidden_on_manual_task_routes` | PASS |
| orchestration | Manual fallback runs a capability as a manual task | A capability with no matching route becomes a manual task | `tests/integration/test_manual_task_local.py::test_orchestration_manual_fallback_creates_one_task_and_zero_external_calls`; `services/orchestration/tests/workflows/test_item_execution.py::test_manual_happy_path_creates_task_waits_and_finalizes_completed`; `services/orchestration/tests/test_plan_builder.py::test_manual_fallback_pins_manual_kind_without_adapter_ids` | PASS |
| orchestration | Manual fallback runs a capability as a manual task | Manual fallback is resolved per capability within one plan | `tests/integration/test_manual_task_local.py::test_orchestration_manual_fallback_resolved_per_capability_within_plan` | PASS |
| orchestration | Manual fallback runs a capability as a manual task | Manual task creation publishes exactly one state-change event | `tests/integration/test_manual_task_local.py::test_orchestration_manual_fallback_creates_one_task_and_zero_external_calls`; `services/orchestration/tests/test_events.py::test_capability_transition_writes_exactly_one_outbox_row`; `services/orchestration/tests/workflows/test_item_execution.py::test_manual_happy_path_creates_task_waits_and_finalizes_completed` | PASS |
| orchestration | Manual task completion captures completion data and advances the plan | Completing a manual task records data and starts dependents | `tests/integration/test_manual_task_local.py::test_orchestration_completion_records_data_starts_dependents_and_replays`; `services/orchestration/tests/test_manual_tasks.py::test_complete_manual_task_records_data_completes_item_and_emits_one_event`; `services/orchestration/tests/workflows/test_item_execution.py::test_manual_happy_path_creates_task_waits_and_finalizes_completed` | PASS |
| orchestration | Manual task completion commands are validated, authorized and idempotent | Missing or empty completion data is rejected | `tests/contract/test_manual_task_contract.py::test_manual_task__completion_validation_and_idempotent_replay`; `tests/integration/test_manual_task_local.py::test_orchestration_manual_task_routes_401_403_404_409_400_503_matrix`; `services/orchestration/tests/test_manual_tasks.py::test_completion_invalid_body_is_400` | PASS |
| orchestration | Manual task completion commands are validated, authorized and idempotent | Unauthenticated completion is rejected | `tests/contract/test_manual_task_contract.py::test_manual_task__every_operation_requires_a_token`; `tests/integration/test_manual_task_local.py::test_orchestration_manual_task_routes_401_403_404_409_400_503_matrix`; `services/orchestration/tests/test_manual_tasks.py::test_missing_token_is_401_on_manual_task_routes` | PASS |
| orchestration | Manual task completion commands are validated, authorized and idempotent | A caller without orchestration command authorization is forbidden | `tests/contract/test_manual_task_contract.py::test_manual_task__authorization_matrix_403_503_and_allow`; `tests/integration/test_manual_task_local.py::test_orchestration_manual_task_routes_401_403_404_409_400_503_matrix`; `services/orchestration/tests/test_manual_tasks.py::test_cpm_is_forbidden_on_manual_task_reads_and_completion` | PASS |
| orchestration | Manual task completion commands are validated, authorized and idempotent | Completing an unknown manual task returns a TMF 404 | `tests/contract/test_manual_task_contract.py::test_manual_task__completion_validation_and_idempotent_replay`; `tests/integration/test_manual_task_local.py::test_orchestration_manual_task_routes_401_403_404_409_400_503_matrix`; `services/orchestration/tests/test_manual_tasks.py::test_completion_unknown_task_is_404` | PASS |
| orchestration | Manual task completion commands are validated, authorized and idempotent | Re-submission with the same key returns the original result | `tests/contract/test_manual_task_contract.py::test_manual_task__completion_validation_and_idempotent_replay`; `tests/integration/test_manual_task_local.py::test_orchestration_completion_records_data_starts_dependents_and_replays`; `services/orchestration/tests/test_manual_tasks.py::test_completion_replay_same_key_returns_original_without_second_event` | PASS |
| orchestration | Manual task completion commands are validated, authorized and idempotent | Completing a task that is not open is a conflict | `tests/contract/test_manual_task_contract.py::test_manual_task__completion_validation_and_idempotent_replay`; `tests/integration/test_manual_task_local.py::test_orchestration_manual_task_routes_401_403_404_409_400_503_matrix`; `services/orchestration/tests/test_manual_tasks.py::test_completion_non_open_task_is_409`; `services/orchestration/tests/test_manual_tasks.py::test_completion_different_key_on_completed_task_is_409` | PASS |
| orchestration | Manual tasks follow plan-item timing, jeopardy, fallout and cancellation rules | A waiting manual task raises jeopardy when its threshold passes | `tests/integration/test_manual_task_local.py::test_orchestration_durable_manual_jeopardy_raises_event_and_waits`; `services/orchestration/tests/workflows/test_item_execution.py::test_manual_jeopardy_threshold_raises_event_and_audit_then_waits` | PASS |
| orchestration | Manual tasks follow plan-item timing, jeopardy, fallout and cancellation rules | A manual task whose timeout elapses becomes fallout | `tests/integration/test_manual_task_local.py::test_orchestration_durable_manual_timeout_falls_out_cancels_task`; `services/orchestration/tests/workflows/test_item_execution.py::test_manual_timeout_falls_out_cancels_task_and_creates_fallout_task` | PASS |
| orchestration | Manual tasks follow plan-item timing, jeopardy, fallout and cancellation rules | Cancellation before PONR cancels a waiting manual task | `tests/integration/test_manual_task_local.py::test_orchestration_durable_manual_pre_ponr_cancel_cancels_task_and_item`; `services/orchestration/tests/workflows/test_item_execution.py::test_manual_pre_ponr_cancel_runs_compensations_and_cancels_task_and_item` | PASS |
| orchestration | Manual tasks follow plan-item timing, jeopardy, fallout and cancellation rules | Cancellation past PONR reports a waiting manual task | `tests/integration/test_manual_task_local.py::test_orchestration_durable_manual_past_ponr_cancel_rejected_task_stays_open`; `services/orchestration/tests/workflows/test_item_execution.py::test_manual_past_ponr_cancel_is_rejected_and_task_stays_open` | PASS |

### fulfillment-patterns (19 scenarios: 5 ADDED requirements / 14 scenarios + MODIFIED `Step kinds carry the fields their kind requires` / 5 scenarios)

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| fulfillment-patterns | CallSystem steps accept a capability target form | Store a pattern with a capability-target call step | `services/service-catalog/tests/test_patterns.py::test_capability_target_pattern_stores_with_dsl_version_1_0`; `services/service-catalog/tests/test_api_patterns.py::test_create_capability_target_pattern_returns_201_with_dsl_version_1_0`; `tests/contract/test_service_catalog_dsl_contract.py::test_capability_target_preview_carries_capability_and_no_adapter_fields` | PASS |
| fulfillment-patterns | CallSystem steps accept a capability target form | An invalid capability name is rejected | `services/service-catalog/tests/test_patterns.py::test_invalid_capability_name_is_rejected_naming_step_and_capability`; `services/service-catalog/tests/test_api_patterns.py::test_invalid_capability_name_is_400_naming_step_and_capability`; `packages/fulfillment-dsl/tests/test_validate.py::test_invalid_capability_name_is_rejected` | PASS |
| fulfillment-patterns | CallSystem target forms are mutually exclusive | Both target forms are rejected | `services/service-catalog/tests/test_patterns.py::test_capability_alongside_system_operation_or_completion_mode_is_rejected`; `services/service-catalog/tests/test_api_patterns.py::test_capability_alongside_system_operation_or_completion_mode_is_400`; `packages/fulfillment-dsl/tests/test_validate.py::test_both_target_forms_report_each_conflicting_field` | PASS |
| fulfillment-patterns | CallSystem target forms are mutually exclusive | Capability alongside any system-target field is rejected | `services/service-catalog/tests/test_patterns.py::test_capability_alongside_only_system_is_rejected`; `services/service-catalog/tests/test_patterns.py::test_capability_alongside_only_poll_interval_is_rejected`; `services/service-catalog/tests/test_patterns.py::test_capability_alongside_system_operation_or_completion_mode_is_rejected`; `services/service-catalog/tests/test_api_patterns.py::test_capability_alongside_only_system_or_poll_interval_is_400`; `services/service-catalog/tests/test_api_patterns.py::test_null_capability_alongside_system_target_is_400_not_conflict`; `services/service-catalog/tests/test_patterns.py::test_null_capability_alongside_system_target_is_rejected_as_null`; `packages/fulfillment-dsl/tests/test_validate.py::test_capability_with_any_system_target_field_is_rejected`; `packages/fulfillment-dsl/tests/test_validate.py::test_null_capability_alongside_system_target_is_rejected_as_null_not_conflict` | PASS |
| fulfillment-patterns | CallSystem target forms are mutually exclusive | Neither target form is rejected | `services/service-catalog/tests/test_patterns.py::test_call_step_with_neither_target_form_is_rejected`; `services/service-catalog/tests/test_patterns.py::test_explicit_null_target_field_is_rejected_at_save`; `services/service-catalog/tests/test_api_patterns.py::test_explicit_null_target_field_is_400_at_save`; `packages/fulfillment-dsl/tests/test_validate.py::test_neither_target_form_reports_missing_target_fields`; `packages/fulfillment-dsl/tests/test_validate.py::test_explicit_null_target_field_is_rejected`; `packages/fulfillment-dsl/tests/test_validate.py::test_explicit_null_system_target_fields_are_rejected`; `packages/fulfillment-dsl/tests/test_validate.py::test_absent_target_fields_keep_the_delivered_missing_field_rules`; `packages/fulfillment-dsl/tests/test_canonical.py::test_explicit_null_target_field_is_not_canonicalized`; `packages/fulfillment-dsl/tests/test_canonical.py::test_null_capability_alongside_system_target_is_not_canonicalized`; `tests/contract/test_service_catalog_dsl_contract.py::test_explicit_null_target_fields_are_rejected_by_the_dsl_validator` | PASS |
| fulfillment-patterns | System-targeted call steps and dslVersion 1.0 stay backward compatible | Existing system-targeted pattern is unchanged | `services/service-catalog/tests/test_patterns.py::test_system_targeted_pattern_reads_and_dry_runs_unchanged`; `services/service-catalog/tests/test_api_patterns.py::test_system_targeted_pattern_reads_and_dry_runs_unchanged`; `packages/fulfillment-dsl/tests/test_expand.py::test_system_target_preview_keeps_delivered_shape_without_capability`; `packages/fulfillment-dsl/tests/test_canonical.py::test_hash_is_stable_golden` | PASS |
| fulfillment-patterns | System-targeted call steps and dslVersion 1.0 stay backward compatible | An already-published pattern is readable and dry-runs unchanged | `services/service-catalog/tests/test_patterns.py::test_system_targeted_pattern_reads_and_dry_runs_unchanged`; `services/service-catalog/tests/test_api_patterns.py::test_system_targeted_pattern_reads_and_dry_runs_unchanged`; `packages/fulfillment-dsl/tests/test_canonical.py::test_system_target_canonical_has_no_capability_key` | PASS |
| fulfillment-patterns | System-targeted call steps and dslVersion 1.0 stay backward compatible | A different dslVersion is rejected | `services/service-catalog/tests/test_patterns.py::test_dsl_version_1_1_is_rejected_naming_dsl_version`; `services/service-catalog/tests/test_api_patterns.py::test_dsl_version_1_1_is_rejected_400_naming_dsl_version` | PASS |
| fulfillment-patterns | Pattern save and publish validate capability target syntax only | Unregistered capability is accepted at save and publish | `services/service-catalog/tests/test_patterns.py::test_unregistered_capability_is_accepted_at_save_test_dry_run_and_publish`; `services/service-catalog/tests/test_api_patterns.py::test_unregistered_capability_is_accepted_at_save_test_dry_run_and_publish` | PASS |
| fulfillment-patterns | Pattern save and publish validate capability target syntax only | Save and dry run make no capability-registry lookup | `services/service-catalog/tests/test_patterns.py::test_save_and_dry_run_make_no_hub_call`; `services/service-catalog/tests/test_api_patterns.py::test_save_and_dry_run_make_no_hub_call`; `packages/fulfillment-dsl/tests/test_purity.py::test_capability_dry_run_performs_no_io` | PASS |
| fulfillment-patterns | Pattern save and publish validate capability target syntax only | Registry membership is checked at plan-item creation | `tests/contract/test_manual_task_contract.py::test_manual_task__sync_plan_build_unregistered_capability_is_400_naming_it`; `tests/integration/test_manual_task_local.py::test_orchestration_sync_plan_build_unregistered_capability_400_no_plan_event`; `services/orchestration/tests/test_plan_builder.py::test_unregistered_capability_is_400_naming_it_with_no_plan_outbox_or_event` | PASS |
| fulfillment-patterns | Pattern save and publish validate capability target syntax only | The asynchronous plan build logs the unregistered capability and acknowledges the event | `tests/integration/test_manual_task_local.py::test_orchestration_async_plan_build_unregistered_capability_logs_and_acks`; `services/orchestration/tests/test_coordinator.py::test_async_unregistered_capability_logs_tmf_rejection_and_acks` | PASS |
| fulfillment-patterns | Dry run previews capability-target steps unresolved | Dry run previews a capability target unresolved | `services/service-catalog/tests/test_patterns.py::test_dry_run_previews_the_capability_target_unresolved`; `services/service-catalog/tests/test_api_patterns.py::test_dry_run_previews_capability_target_unresolved_even_with_a_matching_rule`; `packages/fulfillment-dsl/tests/test_expand.py::test_dry_run_previews_capability_target_unresolved`; `tests/contract/test_service_catalog_dsl_contract.py::test_capability_target_preview_carries_capability_and_no_adapter_fields` | PASS |
| fulfillment-patterns | Dry run previews capability-target steps unresolved | Dry run does not resolve routing even when a matching rule exists | `services/service-catalog/tests/test_api_patterns.py::test_dry_run_previews_capability_target_unresolved_even_with_a_matching_rule`; `services/service-catalog/tests/test_patterns.py::test_dry_run_previews_the_capability_target_unresolved`; `packages/fulfillment-dsl/tests/test_purity.py::test_capability_dry_run_performs_no_io` | PASS |
| fulfillment-patterns | Step kinds carry the fields their kind requires (MODIFIED) | Call step without an operation is rejected | `services/service-catalog/tests/test_patterns.py::test_system_target_call_step_without_operation_is_rejected`; `services/service-catalog/tests/test_api_patterns.py::test_call_step_without_operation_is_400_naming_step_and_operation`; `packages/fulfillment-dsl/tests/test_validate.py::test_system_target_without_operation_still_names_operation` | PASS |
| fulfillment-patterns | Step kinds carry the fields their kind requires (MODIFIED) | Timer step with an invalid duration is rejected | `packages/fulfillment-dsl/tests/test_validate.py::test_call_and_timer_field_errors` (timer `InvalidDuration` case); `packages/fulfillment-dsl/tests/test_canonical.py::test_duration_rejections` | PASS |
| fulfillment-patterns | Step kinds carry the fields their kind requires (MODIFIED) | Each step kind can be stored | `services/service-catalog/tests/test_patterns.py::test_compose_and_store_a_pattern`; `packages/fulfillment-dsl/tests/test_validate.py::test_each_step_kind_can_be_stored` | PASS |
| fulfillment-patterns | Step kinds carry the fields their kind requires (MODIFIED) | Approval without an approver role is rejected | `packages/fulfillment-dsl/tests/test_validate.py::test_each_kind_requires_its_fields` (approval `approverRole` case) | PASS |
| fulfillment-patterns | Step kinds carry the fields their kind requires (MODIFIED) | Unknown-system validation applies only to the system-target form | `services/service-catalog/tests/test_patterns.py::test_unknown_system_validation_applies_only_to_the_system_target_form`; `services/service-catalog/tests/test_api_patterns.py::test_unknown_system_validation_applies_only_to_the_system_target_form`; `packages/fulfillment-dsl/tests/test_validate.py::test_capability_is_not_checked_against_known_systems` | PASS |

### CR-M1 fix regression (null `callSystem` target fields) — re-test row

| Fix | Requirements pinned | Tests (all PASS) | Evidence |
|---|---|---|---|
| CR-M1 — explicit JSON `null` on `system`/`operation`/`completionMode`/`pollInterval`/`capability` is rejected (`InvalidStep` naming step + field, message includes `null`); `capability: null` alongside a valid system target is an `InvalidStep` naming `capability`, not `ConflictingTarget`; null-target documents are not canonicalized; omitted target fields retain the delivered `MissingField`/`ConflictingTarget` rules; valid capability/system targets unchanged | fulfillment-patterns › CallSystem target forms are mutually exclusive; › Step kinds carry the fields their kind requires (MODIFIED) | `packages/fulfillment-dsl/tests/test_validate.py::test_explicit_null_target_field_is_rejected` (5 fields), `::test_explicit_null_system_target_fields_are_rejected`, `::test_null_capability_alongside_system_target_is_rejected_as_null_not_conflict`, `::test_absent_target_fields_keep_the_delivered_missing_field_rules`; `packages/fulfillment-dsl/tests/test_canonical.py::test_explicit_null_target_field_is_not_canonicalized`, `::test_null_capability_alongside_system_target_is_not_canonicalized`; `services/service-catalog/tests/test_patterns.py::test_explicit_null_target_field_is_rejected_at_save`, `::test_null_capability_alongside_system_target_is_rejected_as_null`; `services/service-catalog/tests/test_api_patterns.py::test_explicit_null_target_field_is_400_at_save` (400 `InvalidPattern`, nothing stored), `::test_null_capability_alongside_system_target_is_400_not_conflict`; `tests/contract/test_service_catalog_dsl_contract.py::test_explicit_null_target_fields_are_rejected_by_the_dsl_validator` (contract-level pin added at re-test) | `packages/fulfillment-dsl` 199 passed (was 185, +14); `services/service-catalog` 730 passed (was 718, +12); contract set 240 passed (was 239, +1). Digest unchanged before/after at the CR-M1 re-test: `1e3ae44bd22be091c2a27d340e5c5db66f05871cf75d098e34309f054d5af6ce`; all re-run green again on merged base at `2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946`. |

### Review focus items (tasks.md `## Review focus`)

| Review focus | Condition the specs leave open | Test(s) | Result |
|---|---|---|---|
| 1 | Order context `vendor`/`country` empty or >256 chars — invalid attribute omitted, item still resolves instead of permanent failure (F-3) | `tests/integration/test_manual_task_local.py::test_orchestration_plan_build_F3_omits_overlong_and_empty_context_values`; `services/orchestration/tests/test_plan_builder.py::test_order_context_omits_invalid_vendor_and_country_values`; `services/orchestration/tests/test_plan_builder.py::test_overlong_vendor_is_omitted_and_the_item_still_resolves` | PASS |
| 2 | `create-manual-task` replay on an already-waiting item with an open task reuses the task, resumes timers from `task.created_at`, no second task/event (F-1) | `tests/integration/test_manual_task_local.py::test_orchestration_F1_create_manual_task_replay_reuses_open_task`; `services/orchestration/tests/workflows/test_item_execution.py::test_f1_create_manual_task_replay_reuses_open_task_and_resumes_timers` | PASS |
| 3 | Oversized/over-keyed `completionData` rejected 400 before JSON parse; secret-shaped characteristic keeps state with one event (F-4/F-5) | `tests/integration/test_manual_task_local.py::test_orchestration_completion_F4_oversized_body_rejected_before_parse`; `tests/integration/test_manual_task_local.py::test_orchestration_completion_F5_secret_shaped_characteristic_keeps_state`; `services/orchestration/tests/test_manual_tasks.py::test_completion_oversized_body_precheck_before_json_parse_F4`; `services/orchestration/tests/test_manual_tasks.py::test_F5_secret_shaped_characteristic_after_commit_keeps_state_and_one_event` | PASS |
| 4 | Hub unreachable/times out/401/403 during plan build — fail closed, no partial plan/outbox/event; sync 503, async claim release + redelivery; permanent 400 logs + acks | `tests/integration/test_manual_task_local.py::test_orchestration_sync_plan_build_hub_outage_503_no_partial_plan`; `tests/integration/test_manual_task_local.py::test_orchestration_async_plan_build_transient_hub_failure_releases_claim`; `tests/integration/test_manual_task_local.py::test_orchestration_async_plan_build_unregistered_capability_logs_and_acks`; `services/orchestration/tests/test_hub_client.py::test_resolve_capability_maps_hub_auth_and_outage_statuses_to_503`; `services/orchestration/tests/test_plan_builder.py::test_hub_outage_maps_to_503_dependency_unavailable`; `services/orchestration/tests/test_coordinator.py::test_async_plan_build_transient_hub_failure_releases_claim_and_redelivers` | PASS |
| 5 | Unauthorized crafted/over-long `capability` query on `GET /capabilityResolution` — 403 before 404 disclosure, malformed 400 for authorized caller, no unvalidated value in audit/logs (F-2) | `tests/contract/test_capability_routing_contract.py::test_capability_routing__F2_unauthorized_crafted_query_is_403_before_404`; `tests/contract/test_capability_routing_contract.py::test_capability_routing__F2_path_ids_are_bounded_and_resolve_with_no_caller_id`; `tests/integration/test_capability_routing_local.py::test_hub_F2_unauthorized_crafted_query_is_403_before_404`; `tests/integration/test_capability_routing_local.py::test_hub_F2_path_id_is_bounded_for_authorization`; `services/integration-hub/tests/test_capability_api.py::test_resolution_authorizes_before_validation_and_404` | PASS |

## Suites

| Suite | Passed | Failed | Skipped | Warnings | Duration |
|---|---|---|---|---|
| `packages/py-common` `uv run pytest -q` | 439 | 0 | 0 | 1 | 9.11s |
| `packages/fulfillment-dsl` `uv run pytest -q` | 199 (was 185; +14 CR-M1) | 0 | 0 | 0 | 0.86s |
| `services/service-catalog` `uv run pytest -q` | 730 (was 718; +12 CR-M1) | 0 | 0 | 150 | 5.95s |
| `services/integration-hub` `uv run pytest -q` | 605 | 0 | 0 | 67 | 25.47s |
| `services/orchestration` `uv run pytest -q` (incl. 49 durable local-runner workflow tests) | 781 | 0 | 0 | 91 | 43.51s |
| Contract: `uv run --with schemathesis pytest tests/contract/{test_capability_routing_contract,test_manual_task_contract,test_integration_hub_contract,test_orchestration_contract,test_service_catalog_dsl_contract}.py -q` | 240 (was 239; +1 CR-M1 contract pin) | 0 | 0 | 107 | 102.07s |
| — `test_capability_routing_contract.py` (12 Schemathesis new operations + 23 pinned cases) | 23 explicit + 12 generated | 0 | 0 | (in contract set) | (in contract set) |
| — `test_manual_task_contract.py` (3 Schemathesis + 11 pinned cases) | 14 | 0 | 0 | (in contract set) | (in contract set) |
| — `test_integration_hub_contract.py` | 102 | 0 | 0 | (in contract set) | (in contract set) |
| — `test_orchestration_contract.py` | 76 | 0 | 0 | (in contract set) | (in contract set) |
| — `test_service_catalog_dsl_contract.py` (was 12; +1 CR-M1 null-target contract pin) | 13 | 0 | 0 | (in contract set) | (in contract set) |
| Integration: `uv run pytest tests/integration/test_capability_routing_local.py tests/integration/test_manual_task_local.py -q` | 32 | 0 | 0 | 24 | 5.97s |
| — `test_capability_routing_local.py` (hub local) | 10 | 0 | 0 | (in integration set) | (in integration set) |
| — `test_manual_task_local.py` (orchestration local + durable runner) | 22 | 0 | 0 | (in integration set) | (in integration set) |
| API e2e: `npx playwright test tests/e2e/capability-routing-api.spec.ts` | 0 | 0 | 2 | — | — |
| — skip reason | — | — | `infra/cdk-outputs.dev.json` and `GALAXY_E2E_{ADMIN,IE,OPS,PM,ORCH_M2M}_TOKEN` absent — automatic deployment is OFF (operator-gated after approved dev deploy) | — | — |
| Bundled migrations: `infra/lambda/integration-hub-migrations` `uv run pytest tests/test_migrations.py -q` | 12 | 0 | 0 | 0 | 0.03s |
| Bundled migrations: `infra/lambda/orchestration-migrations` `uv run pytest tests/test_migrations.py -q` | 11 | 0 | 0 | 0 | 0.03s |
| Infra Jest: `npx jest test/capability-routing-stack.test.ts test/integration-hub-stack.test.ts test/orchestration-stack.test.ts test/identity-stack.test.ts` (4 suites) | 120 | 0 | 0 | — | 5.60s |
| `npx openspec validate add-capability-registry --strict` | valid | — | — | — | — |
| `npx --yes @redocly/cli lint` (integration-hub / orchestration / service-catalog) | valid | — | — | — | — |
| `npx --yes @asyncapi/cli validate contracts/asyncapi/orchestration.yaml` | valid (1 informational "latest version" note) | — | — | — | — |
| `npm run typecheck --workspace @galaxy/api-clients` | exit 0 | — | — | — | — |
| `npm audit --omit=dev` | 0 vulnerabilities | — | — | — | — |
| `uvx pip-audit` | no known vulnerabilities | — | — | — | — |

Warning counts (recorded per CR-A7 advisory, `m-3954`): all warnings are
pre-existing harness noise — Powertools `IdempotencyConfig.register_lambda_context`
warnings and metrics `Dimension 'outcome' has already been added` warnings, not
failures. Per-file counts observed before the re-test: `test_capability_api.py`
66, `test_capability_routing_contract.py` 19, `test_manual_task_contract.py` 5,
`test_coordinator.py` 12; service-catalog rose 144 → 150 with the 12 new CR-M1
case-idiom tests. They are recorded, not suppressed, and no test was skipped or
quarantined.

Notes on the contract suite:
- `tests/contract/orchestration_wsgi.py` now mirrors the deployed JWT **shape**
  gate (a bearer that is not three non-empty `.`-separated segments is 401
  `InvalidToken`), matching the integration-hub harness. Without it,
  Schemathesis's generated *garbage* bearer tokens were accepted by the fake
  authenticator and an empty `?actorId=` query reached the handler, producing
  a false-positive ST201 conformance failure; the harness's explicit `call`
  default now sends a JWT-shaped `TEST_TOKEN`.
- `set_catalog(raises=...)` clears the seeded default plan/items so a scripted
  catalog failure reaches the catalog despite the new plan-build pre-check
  (task 3.3), keeping the delivered `test_orchestration__trigger__catalog_unavailable_is_500_contained`
  leg valid.
- `tests/contract/test_service_catalog_dsl_contract.py` resolves nullable
  `anyOf` enums/patterns (the capability-target form makes `completionMode`
  nullable) and mutates a still-contract-required field (`kind`) plus adds
  capability-target / `PlanPreviewItem.capability` assertions and mutation
  checks. Re-test after CR-M1 adds
  `test_explicit_null_target_fields_are_rejected_by_the_dsl_validator`
  (contract-level null-target rejection pin; 13 tests total).

## Coverage

Per changed package (`uv run pytest --cov=<package> --cov-report=term` in
each package directory; threshold 80% lines):

| Package | Lines % | Notes |
|---|---|---|
| `services/integration-hub` | 86% (3657 stmts, 530 miss) | New modules: `resolution.py` 100%, `routing.py` 96%, `repository.py` 97%. `router.py` rises to 68% in the service unit suite; the new router handlers' explicit 401/403/404/409/503/fields/paging/idempotency branches are exercised by `tests/contract/test_capability_routing_contract.py` and `tests/integration/test_capability_routing_local.py` (separate pytest processes, so they do not add to this package figure). Merged base `3d768a93` changed `health.py` (+4 covered statements; total 3657 stmts, 530 miss). |
| `services/orchestration` | 92% (4083 stmts, 317 miss) | New/changed modules: `manual_tasks.py` 91%, `plan_builder.py` 94%, `hub_client.py` 92%, `item_execution.py` 91%, `reads.py` 96%, `router.py` 92%, `commands.py` 93%, `coordinator.py` 92%, `events.py` 100%, `config.py` 100%, `repository.py` 98%. |
| `packages/fulfillment-dsl` | 98% (840 stmts, 15 miss) | CR-M1 changed `models.py` (now 100%) and `validate.py` (97%); `expand.py` 99%. 199 tests (was 185). |
| `services/service-catalog` | 95% (3030 stmts, 160 miss) | No source change; capability-target/dry-run scenarios plus CR-M1 null-target save/API tests extended. 730 tests (was 718). |
| `packages/py-common` | 94% (1499 stmts, 94 miss) | `audit.py` widened `manualTask` vocabulary in lock-step with the contract enum and orchestration migration CHECK. |

## Operational evidence

**Operator-gated live evidence — MISSING (flagged).** Automatic deployment is
OFF and `infra/cdk-outputs.dev.json` is absent in this checkout, so:
- the dev API e2e (`tests/e2e/capability-routing-api.spec.ts`) **skipped with
  a recorded reason** (2 skipped, exit 0);
- `scripts/smoke_capability_routing.py` was verified only as a harness
  (`python3 -m py_compile` exit 0; `--help` exit 0 listing legs 1–5 + `perf`
  and budgets) and **not executed** against AWS;
- no p50/p95/p99 latency measurements for the dev paths exist yet. The
  budgets (resolution p95 ≤ 250 ms / p99 ≤ 500 ms; CRUD ≤ 500 ms / 1 s;
  manual-task read ≤ 300 ms; completion ≤ 700 ms / 1.5 s; plan build p95
  overhead ≤ 500 ms for 10 distinct contexts) remain to be recorded in this
  report and `factory/deploy-report.md` by the operator after the approved
  dev deploy. The smoke harness returns exit 2 (`BLOCKED`) if prerequisites
  are missing.

**Local evidence (deterministic, no sleeps, virtual durable clock):**
- *Invalid and unauthorized requests:* 12 new hub operations × 401
  (`MissingToken`), TMF 400/404/409/503 matrix, CPM 403 on hub create/read/
  resolution and manual-task reads/completion, policy outage and the test-only
  `GALAXY_POLICY_FORCE_FAIL=true` → 503 `PolicyServiceUnavailable` with a
  failed audit; rejections store nothing and publish nothing.
- *Timeouts, bounded retries and fail-closed outage:* `HubClient.resolve_capability`
  applies connect 2 s / read 5 s, no in-request retries, a 1 MiB response bound
  (`services/orchestration/tests/test_hub_client.py`); hub 404 → 400
  `UnknownCapability`, 401/403/5xx/timeout/malformed → 503
  `DependencyUnavailable`; sync trigger 503 with no plan/outbox/event, async
  transient failure releases the dedupe claim and redelivers
  (`test_orchestration_async_plan_build_transient_hub_failure_releases_claim`).
- *Duplicate delivery / idempotency:* duplicate plan trigger returns the
  original plan with one plan-create event and zero extra hub resolution calls;
  same-key completion replay returns the original 200 with one completed
  event and no second dependent start; new key on a completed task → 409;
  duplicate completion callback produces no second transition/event; duplicate
  amendment revision is idempotent.
- *Recovery:* 1-year rollover persists resume state and self-invokes the next
  generation; F-1 replay reuses the open task without a second task/event;
  lost/delayed completion callback re-checks item state with no spurious
  jeopardy/fallout; sweeper and coordinator advance make zero resolution calls.
- *Performance / resource use (local, not NFR evidence):* 32 local integration
  tests in 5.97 s; 240 contract tests in 102.07 s; package suites as above.
  Infra Jest stack invariants (120 passed) pin no new IAM grant, secret, stack,
  function, queue, schedule or table, `GALAXY_HUB_URL` on orchestration
  router/coordinator only, the named-Client Cedar policy emitted only with
  `orchestrationM2mClientId`, and the HTTP API access-log format
  `jsonWithStandardFields` (no query string) — idle cost ≈ $0.
- *Audits:* `npm audit --omit=dev` → 0 vulnerabilities; `uvx pip-audit` → no
  known vulnerabilities.
- *Requirement/budget exclusion:* no UI, agent, MCP or simulator deliverables
  in this change, so Playwright UI flows and ADK evals are N/A (see Agent
  evals).

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Root-cause hypothesis | Owner |
|---|---|---|---|---|---|---|---|---|
| DEF-1 | minor (pre-existing, not introduced by this change) | Orchestration audit read: contract `AuditActorId` (`actorId` query) declares `minLength: 1`; an invalid query value should be rejected 400/4xx | `cd services/orchestration && uv run python -c "import sys; sys.path.insert(0,'../../tests/contract'); import orchestration_wsgi as o; r=o.call('GET','/tmf-api/processFlowManagement/v4/auditRecord?actorId='); print(r.status, r.body)"` (or Schemathesis `GET /auditRecord` ST201) | 400 `InvalidInput` naming `actorId` for an empty value | 200 `[]` (empty filter accepted) | `services/orchestration/src/orchestration/reads.py` (`_text_filter` checks only `maxLength`, not the contract's `minLength: 1` on `actorId`) | `_text_filter` bounds only over-length values; the `AuditActorId` parameter's `minLength: 1` is not enforced for free-text filters. Passing `entityId=` happens to 404 (entity-exists), `orderId` has no minLength in the contract; only `actorId`'s empty value yields an accepted 200. | backend-developer |

No open blocker or major defects. CR-M1 (major, `review-code.md`) was fixed by
`backend-developer` (explicit null `callSystem` target fields rejected) and
re-tested here: 199 fulfillment-dsl + 730 service-catalog + 13 DSL contract
tests green including the new null-rejection assertions; re-verified green
again on the merged base at
`2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946` (CR-M1
re-test was at `1e3ae44bd22be091c2a27d340e5c5db66f05871cf75d098e34309f054d5af6ce`).

DEF-1 disposition: accepted as a pre-existing minor advisory out of scope for
this change (backend-developer reply in thread `m-3921`, which the raiser
verified and closed; no code change in this change). It remains recorded here
and as CR-A6 in `review-code.md` for a separate bug-fix change.

Advisory findings carried non-blocking from the reviews (not test-stage
defects; recorded in `review-code.md` / `review-security.md` and their board
messages): CR-A1 (router docstring 17 vs 18 operations), CR-A2 (deeply nested
`completionData` → contained 500 instead of 400), CR-A3 (duplicated py-common
handler helpers), CR-A4 (LLD-A1 `instant`/`resolvedAt` wording), CR-A5 (VAL-3
timeout task-state wording), CR-A6 (= DEF-1), CR-A7 (test-report warning
counts — addressed in this refreshed report: counts recorded in the Suites
table and the note below the table), and security S-1 (orchestration
manualTask routes pass the raw path id as Cedar `resource_id`; audit/log
pollution only, no data disclosure). TW-ADV-1 is superseded by CR-A1.

## Agent evals

None — this change ships no agent, MCP tool or AI prompt changes (design §14
and proposal Out of scope). ADK eval suites are N/A; no model profile was
needed.

---

### Test-stage notes / residual risk

- **Live dev verification remains operator-gated** (automatic deployment OFF):
  the API e2e skip-with-reason and the missing p50/p95/p99 performance numbers
  are explicitly flagged; the operator runs the approved deploy, the smoke
  harness legs 1–5 + `perf`, and `tests/e2e/capability-routing-api.spec.ts`
  after `infra/cdk-outputs.dev.json` exists, then records the numbers in this
  report and `factory/deploy-report.md`.
- **Wall-clock timers in durable integration tests:** the local runner uses
  `skip_time=True` (virtual clock) and the harness's real `datetime.now(UTC)`
  only where the code under test captures wall-clock (amendment instant,
  jeopardy from `task.created_at`). The F-1 integration case seeds a task
  created 8 days ago so the reused-task timer exceeds `P7D` deterministically;
  no real waits/sleeps are used (poll interval 0.05 s is the local runner's
  completion waiter).
- **Schemathesis determinism:** Schemathesis derives a per-run seed from its
  config by default; the suite excludes `unsupported_method`, `ignored_auth`
  and `positive_data_acceptance` exactly as the delivered hub/orchestration
  contract modules do, and the harness's JWT shape gate keeps generated
  garbage credentials on the deployed 401 path.
- **Coverage note:** `services/integration-hub/src/integration_hub/router.py`
  is 68% in the package unit suite (pre-existing delivery style; the new
  handler branches are covered by the contract/integration suites in separate
  processes). The package-level figure is 86% ≥ 80% after the merged base's
  `health.py` change.
- **No production code, contracts, specs or docs were edited by the test
  stage.** This refreshed re-test after base merge `a9f05b8b` changed no test
  files — only this report — and re-ran the full set; the prior CR-M1 re-test
  added the contract-level null target pin in
  `tests/contract/test_service_catalog_dsl_contract.py`. Changed files:
  `tests/contract/integration_hub_wsgi.py`,
  `tests/contract/orchestration_wsgi.py`,
  `tests/contract/test_capability_routing_contract.py`,
  `tests/contract/test_manual_task_contract.py`,
  `tests/contract/test_service_catalog_dsl_contract.py`,
  `tests/integration/test_capability_routing_local.py`,
  `tests/integration/test_manual_task_local.py`,
  `tests/e2e/capability-routing-api.spec.ts`, and this report.
- **Digest/receipt:** validation receipt `e08c5d04-ac9b-4b14-9acf-b3899aec3f55:1`;
  implementation digest
  `2784f46d5862f77df00db4bc8d078ae967edb28e87e167a75a164256a2b5b946`
  verified identical before and after the final full run on merged base
  `a9f05b8b`. Earlier digests (`55cea405…` at first test/review, `1e3ae44b…`
  at the CR-M1 re-test) are superseded by the base merge and the CR-M1 fix;
  both reviews are re-requested on this fresh receipt.
