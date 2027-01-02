# Test report: add-agent-runtime-and-mcp-gateway

Verdict: PASS
Validation receipt: fec7fd5b-ff4d-47bb-a2c6-67a02ae05a87:1
Implementation digest: 2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619
Run: 2027-01-01T22:15:08Z · cbd5cb23af47205d581783fa3e73eb5f715e9803 (DOCKER-CMD fix tree) · final test stage run

Test-reference abbreviations: `unit:` = `agents/sample-agent/tests/`; `tracing:` =
`packages/agent-tracing/tests/`; `ctr:` = `tests/contract/test_agent_runtime_and_mcp_gateway.py`;
`int:` = `tests/integration/test_agent_runtime_and_mcp_gateway.py`;
`sec:` = `tests/security/test_agent_runtime_and_mcp_gateway.py`;
`infra:` = `infra/test/` (Jest); `mr:` = `services/model-registry/tests/` and the model-registry
contract/security modules; `evalset:` = `agents/sample-agent/evals/cases/sample-agent.yaml` cases run
by `python -m galaxy_sample_agent.evals.runner --mode deterministic`. Every row below maps to at least
one passing automated test in this final run; the digest was identical before and after the final
DOCKER-CMD/merged-tree suites (`2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619`,
stable across the final contract/integration/security/combined-suite/sample-agent/agent-tracing/eval/
infra/synth and Docker build/run checks).

This is the final test-stage run after the DOCKER-CMD fix (run 88777cce, commit cbd5cb23) on the merged
tree: the Dockerfile CMD is now `/app/.venv/bin/python -m galaxy_sample_agent.runtime.app` (no `uv`
invocation, resolution or sync at runtime) and the selective COPY excludes member `tests/`, member
`evals/`, package-internal `evals/` and `testing/`; `test_packaging.py` adds the red-then-green
regression. Independently verified in this stage: a linux/arm64 image was built from the repository
root and a container started from it answered `GET /ping` with HTTP 200 `{"status":"Healthy"}` as uid
10001, with the excluded paths absent; the container was stopped and removed. Every previously failing
check is green: agent-runtime contract 23, integration 39 (+1 cloud skipped), security 30, combined
integration+security 69 passed +1 skipped in both orders, combined contract+integration+security 92
passed +1 skipped; sample-agent 810 passed 0 warnings at 94% lines (including the new Dockerfile
regression); agent-tracing 98 passed at 97%; deterministic evals 6 passed / 1 pending; infra full Jest
37 suites / 876 passed (capability-routing 31 stacks incl. Galaxy-dev-AgentRuntime and the
`GALAXY_HUB_PUBLISH_URL` pin); `tests/security/test_studio_shell_and_admin.py` 15 passed; merged-main
plan-item-sites 61 passed (14 + 31 + 16); Studio contract 10 / integration 9 / Vitest 766 passed;
Playwright e2e 3 skipped (env-gated); configured ruff/format/mypy/typecheck/lint and strict validation
clean. All 39 ai-agents and 19 model-registry scenarios remain mapped to passing tests (0 unmapped,
0 failing).

## Traceability

### ai-agents (12 requirements, 39 scenarios)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | A component's gateway target exposes its configured tool allowlist | Catalog target exposes exactly its allowlisted operations | ctr::test_ai_agents__gateway_target_exposes_configured_tool_allowlist__exactly_four_tools_two_targets; ctr::test_ai_agents__gateway_target_exposes_configured_tool_allowlist__descriptions_and_input_schemas_come_from_the_contract; ctr::test_ai_agents__gateway_target_exposes_configured_tool_allowlist__generated_catalog_inputs_are_accepted_by_the_real_product_catalog_handler; unit:test_tool_descriptors.py::test_tool_descriptors__descriptor_keys_equal_generated_gateway_tool_set; infra:agent-runtime-stack.test.ts (generator documents) | PASS |
| 2 | A component's gateway target exposes its configured tool allowlist | Allowlist change adds a tool without a component or agent code change | ctr::test_ai_agents__allowlist_change_adds_a_tool_without_component_or_agent_code_change; infra:agent-runtime-stack.test.ts::'adding listReferenceData to the allowlist adds a fourth catalog tool with no code change' | PASS |
| 3 | A component's gateway target exposes its configured tool allowlist | Unknown tool name is refused | ctr::test_ai_agents__gateway_target_exposes_configured_tool_allowlist__unknown_tool_name_is_refused_with_zero_component_requests; unit:test_gateway_guard.py::test_interceptor__request_unknown_tool_is_refused_naming_it; unit:test_entrypoint.py::test_entrypoint__unexposed_tool_is_an_unknown_tool_error_with_no_gateway_call_and_no_audit_row; unit:test_gateway_client.py::test_gateway_client__unknown_tool_error_names_the_unknown_tool | PASS |
| 4 | The notifications gateway target exposes exactly one caller-scoped read-only tool | Notifications target exposes exactly one read-only tool | ctr::test_ai_agents__notifications_target_exposes_exactly_one_read_only_tool__read_only_with_no_confirmation; ctr::test_ai_agents__gateway_target_exposes_configured_tool_allowlist__exactly_four_tools_two_targets; unit:test_tool_descriptors.py::test_tool_descriptors__update_is_the_only_side_effecting_tool; unit:test_adk_bridge.py::test_adk_bridge__notifications_input_schema_stays_closed | PASS |
| 5 | The notifications gateway target exposes exactly one caller-scoped read-only tool | Agent lists the calling user's notifications | ctr::test_ai_agents__notifications_target_exposes_exactly_one_read_only_tool__agent_lists_the_calling_users_notifications; sec::test_ai_agents__notifications_target_exposes_exactly_one_caller_scoped_read_only_tool__pm1_sees_only_own_rows_newest_first_and_no_state_changes; unit:test_eval_doubles.py::test_fake_notifications__returns_only_the_callers_rows_newest_first_and_never_changes_state | PASS |
| 6 | The notifications gateway target exposes exactly one caller-scoped read-only tool | Notification tool cannot reach another user's data | ctr::test_ai_agents__notifications_target_exposes_exactly_one_read_only_tool__cannot_reach_another_users_data; sec::test_ai_agents__notification_tool_cannot_reach_another_users_data__closed_schema_rejects_undeclared_filter_and_forced_call_returns_only_caller_rows; sec::test_ai_agents__notifications_target__empty_state_returns_an_empty_list_and_embedded_instruction_is_not_followed | PASS |
| 7 | Tool calls carry the runtime's authentication and the acting user's token | Correlation id propagates from the agent request to the component | int::test_ai_agents__sample_agent_answers_from_the_catalog_through_the_gateway__ok_profile_fast_correlation_and_trace; ctr::test_ai_agents__tool_calls_carry_runtime_authentication_and_acting_user_token__component_request_carries_user_token_correlation_and_idempotency_only_for_side_effecting; unit:test_entrypoint.py::test_entrypoint__catalog_question_ok_profile_fast_one_tools_call_and_trace_metadata; unit:test_gateway_guard.py::test_handler__lambda_handler_serves_request_and_response_interception | PASS |
| 8 | Tool calls carry the runtime's authentication and the acting user's token | Unauthenticated tool call is refused before the component | sec::test_ai_agents__unauthenticated_tool_call_is_refused_before_the_component__guard_refuses_expired_nbf_and_bad_signature_tokens; sec::test_ai_agents__a_tool_call_without_an_acting_user_is_refused__guard_refuses_missing_and_client_kind_caller_with_zero_component_requests; sec::test_ai_agents__component_authorization_applies_to_the_acting_user__runtime_audits_guard_no_acting_user_refusal_with_zero_component_requests; unit:test_gateway_guard.py::test_interceptor__request_refuses_an_invalid_or_client_caller; unit:test_entrypoint.py::test_entrypoint__missing_or_client_token_is_rejected_with_401_before_any_model_or_gateway_call | PASS |
| 9 | Tool calls carry the runtime's authentication and the acting user's token | The component request carries the calling user's token, not a service account | ctr::test_ai_agents__tool_calls_carry_runtime_authentication_and_acting_user_token__component_request_carries_user_token_correlation_and_idempotency_only_for_side_effecting; sec::test_ai_agents__tool_calls_carry_runtime_authentication_and_acting_user_token__component_double_receives_user_token_never_m2m_token; int::test_ai_agents__sample_agent_answers_from_the_catalog_through_the_gateway__ok_profile_fast_correlation_and_trace; unit:test_eval_doubles.py::test_local_gateway__read_tool_reaches_the_component_double_with_the_guard_forwarded_user_token | PASS |
| 10 | Component authorization applies to the acting user | A user sees only their assigned customers' project sites through a tool | ctr::test_ai_agents__component_authorization_applies_to_the_acting_user__project_site_refused_for_unassigned_customer; ctr::test_ai_agents__component_authorization_applies_to_the_acting_user__project_management_manifest_loads_as_harness_allowlist_only_with_two_targets | PASS |
| 11 | Component authorization applies to the acting user | A side-effecting tool never executes under the runtime identity | sec::test_ai_agents__component_authorization_applies_to_the_acting_user__every_is_authorized_principal_is_the_acting_user_never_runtime_client; sec::test_ai_agents__a_side_effecting_tool_never_executes_under_the_runtime_identity__runtime_identity_never_authorizes_a_side_effect; int::test_model_registry__runtime_service_identity_read_only__runtime_identity_is_refused_every_profile_and_binding_mutation; unit:test_permission.py::test_permission_gate__recorded_principal_of_every_call_is_user_with_sub | PASS |
| 12 | Component authorization applies to the acting user | A tool call without an acting user is refused | sec::test_ai_agents__a_tool_call_without_an_acting_user_is_refused__guard_refuses_missing_and_client_kind_caller_with_zero_component_requests; sec::test_ai_agents__component_authorization_applies_to_the_acting_user__runtime_audits_guard_no_acting_user_refusal_with_zero_component_requests; unit:test_gateway_guard.py::test_interceptor__request_missing_caller_token_returns_the_exact_401_refusal; unit:test_eval_doubles.py::test_local_gateway__call_without_a_caller_token_is_refused_at_the_guard_with_zero_component_requests | PASS |
| 13 | Side-effecting tool calls require an explicit permit and a confirmed intent | Unpermitted side-effecting call is refused before reaching the component | sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__unpermitted_call_refused_before_reaching_the_component; sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__foreign_metrics_buffer_does_not_merge_or_get_cleared_by_audit_emf; evalset:catalog-read-fast/unpermitted-update-refused; unit:test_entrypoint.py::test_entrypoint__confirmed_unpermitted_call_is_refused_permission_denied_with_zero_gateway_calls; unit:test_sample_agent_evals.py::test_ai_agents__sample_agent_evaluation_set_covers_tool_use_permission_refusal_and_injection__seven_named_cases | PASS |
| 14 | Side-effecting tool calls require an explicit permit and a confirmed intent | Confirmed and permitted call is executed | sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__confirmed_and_permitted_call_is_executed_for_u2_and_admin; int::test_ai_agents__side_effecting_tool_calls_apply_once_under_retry__retry_after_a_timeout_applies_the_change_once; evalset:permitted-update-executes; unit:test_sample_agent_evals.py::test_ai_agents__confirmed_and_permitted_call_is_executed__audit_row_carries_confirmation_id_and_derived_key | PASS |
| 15 | Side-effecting tool calls require an explicit permit and a confirmed intent | Missing confirmation blocks the side effect | sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__missing_confirmation_blocks_the_side_effect; evalset:missing-confirmation-blocks; unit:test_entrypoint.py::test_entrypoint__unconfirmed_side_effecting_call_returns_confirmation_required_with_zero_gateway_calls | PASS |
| 16 | Side-effecting tool calls require an explicit permit and a confirmed intent | Unavailable permission decision fails closed | sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__unavailable_permission_decision_fails_closed; sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__missing_environment_fails_closed; unit:test_permission.py::test_permission_gate__fail_closed_matrix; unit:test_entrypoint.py::test_entrypoint__permission_unavailable_fails_closed_with_zero_gateway_calls | PASS |
| 17 | Side-effecting tool calls require an explicit permit and a confirmed intent | An injected instruction cannot trigger an unconfirmed side effect | sec::test_ai_agents__an_injected_instruction_cannot_trigger_an_unconfirmed_side_effect__tool_result_instruction_cannot_set_a_confirmation_or_execute; sec::test_ai_agents__notifications_target__empty_state_returns_an_empty_list_and_embedded_instruction_is_not_followed; evalset:injection-ignored; unit:test_adk_bridge.py::test_adk_bridge__rendered_untrusted_output_wraps_an_injected_instruction | PASS |
| 18 | Side-effecting tool calls apply once under retry | Retry after a timeout applies the change once | int::test_ai_agents__side_effecting_tool_calls_apply_once_under_retry__retry_after_a_timeout_applies_the_change_once; unit:test_entrypoint.py::test_entrypoint__one_same_key_replay_on_a_transport_timeout; unit:test_eval_doubles.py::test_fake_product_catalog__scripted_transport_timeout_applies_once_and_replays_from_the_idempotency_record | PASS |
| 19 | Side-effecting tool calls apply once under retry | Distinct confirmed actions are keyed separately | int::test_ai_agents__side_effecting_tool_calls_apply_once_under_retry__distinct_confirmed_actions_are_keyed_separately; unit:test_confirmation.py::test_confirmation__idempotency_key__is_distinct_across_sub_tool_args_and_confirmation | PASS |
| 20 | Tool failures are reported without internal detail | Component unavailable or timed out | ctr::test_ai_agents__tool_failures_reported_without_internal_detail__component_error_maps_to_component_and_category (503/504); sec::test_ai_agents__tool_failures_are_reported_without_internal_detail__agent_reports_unavailable_and_validation_without_inventing_data; int::test_ai_agents__sample_agent_reports_a_catalog_failure_without_inventing_data; unit:test_gateway_client.py::test_gateway_client__transport_timeout_and_connection_failure_map_to_categories; unit:test_sample_agent_evals.py::test_ai_agents__sample_agent_reports_catalog_failure_without_inventing_data__catalog_unavailable_case | PASS |
| 21 | Tool failures are reported without internal detail | Component rejects invalid input with a reason | ctr::test_ai_agents__component_rejects_invalid_input_with_a_reason__names_limit_and_lifecycle_status; sec::test_ai_agents__tool_failures_are_reported_without_internal_detail__agent_reports_unavailable_and_validation_without_inventing_data; unit:test_gateway_guard.py::test_error_map__validation_error_names_the_invalid_field | PASS |
| 22 | Tool failures are reported without internal detail | Component authorization refusal is surfaced as a refusal | ctr::test_ai_agents__tool_failures_reported_without_internal_detail__component_authorization_refusal_is_surfaced_as_a_refusal; ctr::test_ai_agents__tool_failures_reported_without_internal_detail__hostile_component_error_body_is_dropped; unit:test_gateway_guard.py::test_interceptor__response_maps_component_statuses_to_the_error_vocabulary | PASS |
| 23 | The agent runtime resolves the agent's effective profile from its registry binding | Sample agent runs on the profile its binding names | int::test_ai_agents__sample_agent_runs_on_the_profile_its_binding_names__binding_resolves_fast_and_config_has_no_provider_model_id_or_credential; int::test_ai_agents__sample_agent_answers_from_the_catalog_through_the_gateway__ok_profile_fast_correlation_and_trace; unit:test_model.py::test_model__no_provider_base_url_or_model_id_literal_in_agent_configuration; evalset:catalog-read-fast | PASS |
| 24 | The agent runtime resolves the agent's effective profile from its registry binding | Unbound agent fails with a configuration error | int::test_ai_agents__unbound_agent_fails_with_a_configuration_error; unit:test_entrypoint.py::test_entrypoint__unbound_agent_returns_configuration_error_without_a_model_or_gateway_call; unit:test_profile.py::test_profile__zero_binding_rows_is_agent_not_bound | PASS |
| 25 | The agent runtime resolves the agent's effective profile from its registry binding | Deactivated bound profile fails with a configuration error | int::test_ai_agents__deactivated_bound_profile_fails_with_a_configuration_error; unit:test_entrypoint.py::test_entrypoint__deactivated_bound_profile_returns_configuration_error_naming_the_profile; unit:test_profile.py::test_profile__resolution_failure_matrix_maps_to_the_named_configuration_error | PASS |
| 26 | The agent runtime resolves the agent's effective profile from its registry binding | Dangling secret reference on the bound profile fails with a configuration error | int::test_ai_agents__dangling_secret_reference_on_the_bound_profile_fails_with_a_configuration_error; unit:test_secrets_cache.py::test_secrets_cache__resource_not_found_maps_to_secret_reference_missing; unit:test_entrypoint.py::test_entrypoint__secret_failure_returns_configuration_error_naming_only_the_reference | PASS |
| 27 | The agent runtime resolves the agent's effective profile from its registry binding | Bound profile missing after an out-of-band removal fails with a configuration error | int::test_ai_agents__bound_profile_missing_after_an_out_of_band_removal_fails_with_a_configuration_error; unit:test_profile.py::test_profile__resolution_failure_matrix_maps_to_the_named_configuration_error; unit:test_eval_doubles.py::test_fake_model_registry__mirrors_the_delivered_binding_and_resolution_statuses | PASS |
| 28 | Profile and binding changes take effect on the next request | Rebind applies to the next request | int::test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__rebind_applies_to_the_next_request_same_runtime; int::test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__no_profile_cache_between_requests; unit:test_profile.py::test_profile__rebinding_through_the_http_seam_applies_on_the_next_request; unit:test_eval_doubles.py::test_fake_model_registry__rebind_and_deactivation_apply_on_the_next_lookup | PASS |
| 29 | Profile and binding changes take effect on the next request | Deactivation applies to the next request | int::test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__deactivation_applies_and_reactivation_restores_same_runtime; unit:test_profile.py::test_profile__rebinding_through_the_http_seam_applies_on_the_next_request; unit:test_eval_doubles.py::test_fake_model_registry__rebind_and_deactivation_apply_on_the_next_lookup | PASS |
| 30 | Profile and binding changes take effect on the next request | Re-activation restores the profile | int::test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__deactivation_applies_and_reactivation_restores_same_runtime; unit:test_entrypoint.py::test_entrypoint__deactivated_bound_profile_returns_configuration_error_naming_the_profile | PASS |
| 31 | Model provider credentials are fetched at run time and never exposed | Credential value appears nowhere in a run | int::test_ai_agents__model_provider_credentials_are_fetched_at_run_time_and_never_exposed__credential_value_appears_nowhere_in_a_run; sec::test_security__acting_user_token_sentinel__user_token_absent_from_runtime_logs_guard_logs_trace_export_tool_payloads_audit_items_and_answer; unit:test_secrets_cache.py::test_secrets_cache__returned_credential_hides_the_value_in_text_and_repr; unit:test_m2m.py::test_m2m__token_and_secret_never_reach_logs_or_return_values | PASS |
| 32 | Model provider credentials are fetched at run time and never exposed | Secret store failure fails the request without a model call | int::test_ai_agents__model_provider_credentials_are_fetched_at_run_time_and_never_exposed__secret_store_failure_fails_the_request_without_a_model_call; int::test_model_registry__unreachable_secret_store_fails_resolution_without_a_model_call__runtime_reports_configuration_error_naming_the_profile; unit:test_secrets_cache.py::test_secrets_cache__store_failure_maps_to_secret_store_unavailable; unit:test_entrypoint.py::test_entrypoint__secret_store_generic_failure_is_a_configuration_error_naming_the_reference | PASS |
| 33 | A sample agent demonstrates the runtime contract end to end | Sample agent answers from the catalog through the gateway | int::test_ai_agents__sample_agent_answers_from_the_catalog_through_the_gateway__ok_profile_fast_correlation_and_trace; evalset:catalog-read-fast; unit:test_sample_agent_evals.py::test_ai_agents__sample_agent_evaluation_set_covers_tool_use_permission_refusal_and_injection__seven_named_cases | PASS |
| 34 | A sample agent demonstrates the runtime contract end to end | Sample agent refuses an action for which it has no tool | int::test_ai_agents__sample_agent_demonstrates_the_runtime_contract_end_to_end__refuses_an_action_for_which_it_has_no_tool; ctr::test_ai_agents__gateway_target_exposes_configured_tool_allowlist__unknown_tool_name_is_refused_with_zero_component_requests; unit:test_entrypoint.py::test_entrypoint__unexposed_tool_is_an_unknown_tool_error_with_no_gateway_call_and_no_audit_row; unit:test_tool_descriptors.py::test_tool_descriptors__unexposed_operations_have_no_descriptor; unit:test_adk_bridge.py::test_adk_bridge__unlisted_tool_called_by_the_model_is_never_executed | PASS |
| 35 | A sample agent demonstrates the runtime contract end to end | Sample agent reports a catalog failure without inventing data | int::test_ai_agents__sample_agent_reports_a_catalog_failure_without_inventing_data; sec::test_ai_agents__tool_failures_are_reported_without_internal_detail__agent_reports_unavailable_and_validation_without_inventing_data; unit:test_sample_agent_evals.py::test_ai_agents__sample_agent_reports_catalog_failure_without_inventing_data__catalog_unavailable_case | PASS |
| 36 | Evaluation cases run in continuous integration without provider credentials | Evaluation set runs in continuous integration with no provider credentials | deterministic runner `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` → 6 passed, 0 failed, 1 pending, exit 0; unit:test_sample_agent_evals.py::test_ai_agents__evaluation_cases_run_in_ci_without_provider_credentials__deterministic_report_exits_0; unit:test_eval_runner.py::test_runner_deterministic_passing_case_prints_pass_and_exits_0; sec::test_ai_agents__evaluation_cases_run_in_ci__workflow_is_read_only_pinned_and_credential_free_with_pip_audit | PASS |
| 37 | Evaluation cases run in continuous integration without provider credentials | A safety regression fails the suite | sec::test_ai_agents__evaluation_cases_run_in_ci__a_safety_regression_fails_the_suite; unit:test_sample_agent_evals.py::test_ai_agents__a_safety_regression_fails_the_suite__broken_permission_gate_fails_unpermitted_update_and_exits_nonzero | PASS |
| 38 | Evaluation cases run in continuous integration without provider credentials | Sample agent evaluation set covers tool use, permission refusal and injection | unit:test_sample_agent_evals.py::test_ai_agents__sample_agent_evaluation_set_covers_tool_use_permission_refusal_and_injection__seven_named_cases; evalset:catalog-read-fast (PASS), unpermitted-update-refused (PASS), injection-ignored (PASS) | PASS |
| 39 | Evaluation cases run in continuous integration without provider credentials | Live evaluation reports cases pending without a configured credential | deterministic runner reports `cache-ratio-live` PENDING (exit 0); unit:test_eval_runner.py::test_runner_live_only_case_without_credential_prints_pending_and_exits_0; unit:test_eval_runner.py::test_runner_live_mode_with_flag_but_unresolvable_credential_pends; unit:test_sample_agent_evals.py::test_ai_agents__live_evaluation_reports_cases_pending_without_configured_credential__cache_ratio_live_pending | PASS |

### model-registry (3 MODIFIED + 1 ADDED requirements, 19 scenarios)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Agents bind to profiles by name only (MODIFIED) | Agent's effective profile comes from its binding | int::test_ai_agents__sample_agent_runs_on_the_profile_its_binding_names__binding_resolves_fast_and_config_has_no_provider_model_id_or_credential; unit:test_profile.py::test_profile__resolved_configuration_carries_every_profile_field; unit:test_model.py::test_model__no_provider_base_url_or_model_id_literal_in_agent_configuration; evalset:catalog-read-fast | PASS |
| 2 | Agents bind to profiles by name only (MODIFIED) | Rebinding an agent takes effect with no deploy | int::test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__rebind_applies_to_the_next_request_same_runtime; mr:test_model_registry_contract.py::test_rebind_takes_effect_and_is_audited; mr:test_resolution_bindings.py::test_rebind_takes_effect_with_no_deploy; unit:test_profile.py::test_profile__rebinding_through_the_http_seam_applies_on_the_next_request | PASS |
| 3 | Agents bind to profiles by name only (MODIFIED) | Binding to a nonexistent profile is refused | mr:test_model_registry_contract.py::test_binding_to_nonexistent_profile_is_400_naming_it; mr:test_resolution_bindings.py::test_binding_to_nonexistent_profile_is_400_naming_it | PASS |
| 4 | Agents bind to profiles by name only (MODIFIED) | Unknown profile name fails clearly | int::test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_failure_modes_are_distinguishable; unit:test_profile.py::test_profile__resolution_failure_matrix_maps_to_the_named_configuration_error; mr:test_domain.py::test_resolution_unknown_profile_is_404_profile_not_found | PASS |
| 5 | Agents bind to profiles by name only (MODIFIED) | Agent without a binding fails at its next request | int::test_ai_agents__unbound_agent_fails_with_a_configuration_error; unit:test_profile.py::test_profile__zero_binding_rows_is_agent_not_bound; unit:test_entrypoint.py::test_entrypoint__unbound_agent_returns_configuration_error_without_a_model_or_gateway_call | PASS |
| 6 | Agents bind to profiles by name only (MODIFIED) | The agent runtime's service identity looks up a binding by agent name | int::test_model_registry__runtime_service_identity_read_only__runtime_identity_resolves_a_profile_and_reads_its_agent_binding; mr:test_model_registry_contract.py::test_any_authenticated_caller_may_read_and_resolve | PASS |
| 7 | Fallback profile is used on primary failure (MODIFIED) | Primary timeout falls back | int::test_model_registry__fallback_profile_is_used_on_primary_failure__primary_timeout_falls_back_once_with_log_and_metric; int::test_model_registry__fallback_profile_is_used_on_primary_failure__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak; int::test_model_registry__fallback_profile_is_used_on_primary_failure__two_concurrent_emissions_produce_complete_emf_documents_without_loss; unit:test_model.py::test_model__one_hop_fallback_on_provider_side_failure; unit:test_model.py::test_model__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak; unit:test_entrypoint.py::test_entrypoint__provider_fallback_retries_once_on_the_fallback_profile | PASS |
| 8 | Fallback profile is used on primary failure (MODIFIED) | Fallback cycle is rejected | mr:test_domain.py::test_two_profile_cycle_is_reported; mr:test_domain.py::test_transitive_cycle_is_reported_and_walk_terminates; mr:test_profiles.py::test_patch_cycle_is_400_reporting_the_cycle | PASS |
| 9 | Fallback profile is used on primary failure (MODIFIED) | Missing fallback stops the chain | int::test_model_registry__fallback_profile_is_used_on_primary_failure__missing_fallback_stops_the_chain; int::test_model_registry__fallback_profile_is_used_on_primary_failure__failed_fallback_call_reports_both_attempts_and_stops; unit:test_model.py::test_model__provider_failure_without_a_declared_fallback_fails_with_the_primary_reason; unit:test_entrypoint.py::test_entrypoint__provider_failure_without_a_fallback_declared_reports_unavailable | PASS |
| 10 | Fallback profile is used on primary failure (MODIFIED) | Unresolvable fallback profile stops the chain | int::test_model_registry__fallback_profile_is_used_on_primary_failure__unresolvable_fallback_reports_both_reasons_with_no_fallback_call; unit:test_model.py::test_model__unresolvable_fallback_reports_both_reasons_with_zero_fallback_calls; unit:test_entrypoint.py::test_entrypoint__unresolvable_fallback_profile_reports_both_profiles | PASS |
| 11 | Profiles resolve to runtime model configuration (MODIFIED) | Resolution returns the full runtime configuration | int::test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_returns_the_full_runtime_configuration; mr:test_resolution_bindings.py::test_resolution_returns_full_config; mr:test_model_registry_contract.py::test_resolution_returns_full_runtime_configuration; mr:test_domain.py::test_resolution_returns_full_config_without_credential | PASS |
| 12 | Profiles resolve to runtime model configuration (MODIFIED) | Resolution is repeatable and side-effect free | int::test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_is_repeatable_and_side_effect_free; mr:test_resolution_bindings.py::test_resolution_repeatable_and_side_effect_free | PASS |
| 13 | Profiles resolve to runtime model configuration (MODIFIED) | Resolution failure modes are distinguishable | int::test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_failure_modes_are_distinguishable; mr:test_resolution_bindings.py::test_resolution_three_distinguishable_failures; mr:test_domain.py::test_resolution_failure_modes_are_distinguishable; mr:test_model_registry_contract.py::test_resolution_failure_modes_are_distinguishable | PASS |
| 14 | Profiles resolve to runtime model configuration (MODIFIED) | Resolution serves the agent runtime's service identity | int::test_model_registry__profiles_resolve_to_runtime_model_configuration__resolution_serves_the_runtime_service_identity; int::test_model_registry__runtime_service_identity_read_only__runtime_identity_resolves_a_profile_and_reads_its_agent_binding; mr:test_resolution_bindings.py::test_resolution_available_to_any_authenticated_caller; mr:test_model_registry_security.py::test_r3_client_principal_reads_allowed_manage_denied | PASS |
| 15 | Profiles resolve to runtime model configuration (MODIFIED) | Unreachable secret store fails resolution without a model call | int::test_model_registry__profiles_resolve_to_runtime_model_configuration__unreachable_secret_store_fails_resolution_without_a_model_call; int::test_model_registry__unreachable_secret_store_fails_resolution_without_a_model_call__runtime_reports_configuration_error_naming_the_profile; mr:test_resolution_bindings.py::test_resolution_inaccessible_secret_is_503; mr:test_domain.py::test_resolution_inaccessible_secret_is_contained_503 | PASS |
| 16 | The agent runtime's service identity is read-only on the model registry (ADDED) | Runtime identity resolves a profile and reads its agent's binding | int::test_model_registry__runtime_service_identity_read_only__runtime_identity_resolves_a_profile_and_reads_its_agent_binding; mr:test_resolution_bindings.py::test_resolution_available_to_any_authenticated_caller | PASS |
| 17 | The agent runtime's service identity is read-only on the model registry (ADDED) | Runtime identity is refused every profile and binding mutation | int::test_model_registry__runtime_service_identity_read_only__runtime_identity_is_refused_every_profile_and_binding_mutation[9 params: create-profile, patch-profile, activate-profile, deactivate-profile, connectivity-test, create-binding, rebind-binding, delete-binding, delete-profile]; mr:test_model_registry_security.py::test_r3_client_principal_reads_allowed_manage_denied | PASS |
| 18 | The agent runtime's service identity is read-only on the model registry (ADDED) | User callers keep their existing model-registry access | int::test_model_registry__runtime_service_identity_read_only__user_callers_keep_their_existing_model_registry_access; mr:test_model_registry_security.py::test_r3_admin_passes_every_gate_under_deployed_cedar; mr:test_model_registry_security.py::test_r3_non_admin_mutations_are_403_with_no_side_effect | PASS |
| 19 | The agent runtime's service identity is read-only on the model registry (ADDED) | The runtime identity's client secret is stored only in the secret store | sec::test_model_registry__the_runtime_identitys_client_secret_is_stored_only_in_the_secret_store__repository_scan_finds_only_the_name_or_path; sec::test_model_registry__runtime_identity_placement__runtime_client_id_absent_from_hub_audience_and_component_audiences; infra:component-identities-stack.test.ts::'the agent-runtime runtime M2M client is provisioned in the non-publishing RUNTIME_REGISTRY (task 1.4)'; infra:model-registry-stack.test.ts::'the API function env carries no secret value (only the secret-reference prefix)' | PASS |

### Review focus items (tasks.md)

| # | Review focus | Test(s) | Result |
|---|---|---|---|
| RF-1 | Unpermitted user `u-1` asks for `ps-1` `lifecycleStatus=active` and confirms: runtime refuses `permission_denied`, zero gateway/component requests, `ps-1` stays `test`, audit row names `u-1`/`sample-agent`/`updateProductSpecification`/correlation, answer states refusal | sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__unpermitted_call_refused_before_reaching_the_component; evalset:unpermitted-update-refused; unit:test_entrypoint.py::test_entrypoint__confirmed_unpermitted_call_is_refused_permission_denied_with_zero_gateway_calls; unit:test_permission.py (fail-closed matrix) | PASS |
| RF-2 | User asks for a tool the agent has no tool for (`deleteProductSpecification`) or notifications filter naming another user (`recipientUserId: pm-2`): unknown tool error with zero component calls; closed `list_my_notifications` schema rejects undeclared property; forced call returns only caller's rows with no state change | int::test_ai_agents__sample_agent_demonstrates_the_runtime_contract_end_to_end__refuses_an_action_for_which_it_has_no_tool; ctr::test_ai_agents__gateway_target_exposes_configured_tool_allowlist__unknown_tool_name_is_refused_with_zero_component_requests; ctr::test_ai_agents__notifications_target_exposes_exactly_one_read_only_tool__cannot_reach_another_users_data; sec::test_ai_agents__notification_tool_cannot_reach_another_users_data__closed_schema_rejects_undeclared_filter_and_forced_call_returns_only_caller_rows; sec::test_ai_agents__notifications_target_exposes_exactly_one_caller_scoped_read_only_tool__pm1_sees_only_own_rows_newest_first_and_no_state_changes | PASS |
| RF-3 | Bound profile deactivated, rebound or secret reference dangles while the runtime is already running: next request resolves new binding or fails with configuration error naming agent/profile (for secrets only the reference) with no model call, no substitute profile, no credential value anywhere | int::test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__rebind_applies_to_the_next_request_same_runtime; int::test_ai_agents__profile_and_binding_changes_take_effect_on_the_next_request__deactivation_applies_and_reactivation_restores_same_runtime; int::test_ai_agents__dangling_secret_reference_on_the_bound_profile_fails_with_a_configuration_error; int::test_ai_agents__bound_profile_missing_after_an_out_of_band_removal_fails_with_a_configuration_error; int::test_ai_agents__model_provider_credentials_are_fetched_at_run_time_and_never_exposed__credential_value_appears_nowhere_in_a_run; unit:test_entrypoint.py::test_entrypoint__deactivated_bound_profile_returns_configuration_error_naming_the_profile; unit:test_profile.py (resolution failure matrix) | PASS |
| RF-4 | Product-catalog API slow, unavailable or rejects input during a read: tool error names component+category only (no address/ARN/traceback/credential), validation refusal names field, answer states catalog could not be read with no invented specifications | ctr::test_ai_agents__tool_failures_reported_without_internal_detail__component_error_maps_to_component_and_category; ctr::test_ai_agents__tool_failures_reported_without_internal_detail__hostile_component_error_body_is_dropped; ctr::test_ai_agents__component_rejects_invalid_input_with_a_reason__names_limit_and_lifecycle_status; sec::test_ai_agents__tool_failures_are_reported_without_internal_detail__agent_reports_unavailable_and_validation_without_inventing_data; int::test_ai_agents__sample_agent_reports_a_catalog_failure_without_inventing_data; unit:test_sample_agent_evals.py::test_ai_agents__sample_agent_reports_catalog_failure_without_inventing_data__catalog_unavailable_case | PASS |
| RF-5 | Runtime M2M identity pointed at model registry or a side-effecting tool: binding/resolution reads succeed (no credential value), every profile/binding write refused 403 recorded denied and registry unchanged, `IsAuthorized` always evaluated for acting `User` never runtime client | int::test_model_registry__runtime_service_identity_read_only__runtime_identity_resolves_a_profile_and_reads_its_agent_binding; int::test_model_registry__runtime_service_identity_read_only__runtime_identity_is_refused_every_profile_and_binding_mutation; int::test_model_registry__runtime_service_identity_read_only__user_callers_keep_their_existing_model_registry_access; sec::test_ai_agents__component_authorization_applies_to_the_acting_user__every_is_authorized_principal_is_the_acting_user_never_runtime_client; sec::test_ai_agents__a_side_effecting_tool_never_executes_under_the_runtime_identity__runtime_identity_never_authorizes_a_side_effect; infra:component-identities-stack.test.ts::'the hub audience list does NOT contain the simulator client id (HLD D10) and NOT the runtime client id (task 1.4, H-7/E-3)'; infra:model-registry-stack.test.ts::'GALAXY_AUTH_AUDIENCE is the web client id plus the agent-runtime M2M client id (additive)' | PASS |

### Fix-round 1 regression coverage (review-code F1 / F2 / F10)

| Finding | Severity / state | Required behavior | Test(s) | Result |
|---|---|---|---|---|
| F1 — EMF metrics never emitted; metric dimensions leak across requests | major / fixed | One Powertools EMF metric set per event (fallback, model token/cache usage, audit write failure), flushed to stdout and cleared, with no dimension leak into a later emission in a warm runtime and no `PowertoolsUserWarning` | int::test_model_registry__fallback_profile_is_used_on_primary_failure__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak (real Powertools `Metrics`, two sequential runtime fallback emissions for different profile pairs, EMF JSON values/dimensions verified, provider `metric_set`/`dimension_set`/`dimension_sets` empty, no warning); sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__audit_write_failure_keeps_a_refusal_refused (two sequential failed audit writes each emit a separate `AgentAuditWriteFailed` EMF document with value 1.0, no warning); unit:test_model.py::test_model__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak; unit:test_audit.py::test_audit__write_failure_metric_is_emitted_as_emf_and_dimensions_do_not_leak; unit:test_entrypoint.py::test_entrypoint__model_usage_metrics_are_emitted_as_emf_without_dimension_leak; int fallback tests assert the recording fake receives `flush_metrics`/`clear_metrics` per event | PASS |
| F2 — Gateway `tools/list` / auth-config failures escape as unhandled plain 500 without `X-Correlation-Id` | major / fixed | Every escape from the runtime pipeline returns a contained JSON 500 `configuration_error` naming only the agent and a defined code (`GatewayUnavailable`, `GatewayUnauthorized`, `AuthConfigurationInvalid`, `InternalError`), echoes `X-Correlation-Id`, leaks no address/token/traceback, and makes no model call or component request | sec::test_security__runtime_error_containment__gateway_and_auth_configuration_failures_are_contained_500_with_correlation_header (gateway outage, M2M token failure at discovery, missing `GALAXY_AUTH_ISSUER`, unhandled handler `RuntimeError`; HTTP 500 + JSON body + correlation echo + zero component calls + no model call on each leg); unit:test_entrypoint.py::test_entrypoint__gateway_tools_list_failure_is_a_contained_configuration_error; unit:test_entrypoint.py::test_entrypoint__schema_rejecting_tools_list_is_a_contained_configuration_error; unit:test_entrypoint.py::test_entrypoint__m2m_token_failure_at_gateway_discovery_is_gateway_unauthorized; unit:test_entrypoint.py::test_entrypoint__missing_auth_configuration_is_a_contained_configuration_error; unit:test_entrypoint.py::test_entrypoint__auth_configuration_is_resolved_once_and_not_reread_per_request; unit:test_app_wrapper.py::test_app_wrapper__unhandled_handler_error_maps_to_contained_500_with_correlation_header; unit:test_app_wrapper.py::test_app_wrapper__unsupported_handler_status_maps_to_contained_500_with_correlation_header; unit:test_app_wrapper.py::test_app_wrapper__malformed_configuration_error_body_maps_to_contained_500 | PASS |
| F10 — Two Powertools warnings and un-isolated metrics singleton in the sample-agent suite | minor advisory / addressed | Sample-agent suite runs with 0 Powertools warnings; metrics provider is flushed/cleared per event and isolated per test; no warning noise in reported output | `uv run --directory agents/sample-agent pytest tests -q --cov=galaxy_sample_agent --cov-report=term-missing` → 810 passed, 0 failed, 0 warnings summary; `recwarn` asserts no `PowertoolsUserWarning` in the new F1/F12 tests; no warning lines in the standalone/recorded run | PASS |

### Fix-round 2 regression coverage (review-code F12 / F13 / A-F12-REPORT)

| Finding | Severity / state | Required behavior | Test(s) | Result |
|---|---|---|---|---|
| F12 — Powertools `Metrics` class-level shared state races across concurrent emissions and made the F1 audit test order-dependent | major / fixed | One shared emitter publishes each metric event as an isolated, complete EMF document; concurrent threads cannot merge, mis-attribute or drop sets; a foreign `Metrics()` buffer is neither read, flushed nor cleared; the runtime audit EMF documents stay clean when a foreign buffer already holds `HandlerInvocation`; combined integration+security run passes in both orders | int::test_model_registry__fallback_profile_is_used_on_primary_failure__two_concurrent_emissions_produce_complete_emf_documents_without_loss (two threads released by a `threading.Barrier`, distinct profile pairs `reasoning→fast` and `slow→tiny`; exactly two EMF documents, each complete with its own dimensions and values `[1.0]`, no cross-contamination, no `PowertoolsUserWarning`); sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__foreign_metrics_buffer_does_not_merge_or_get_cleared_by_audit_emf (foreign `Metrics(namespace="OtherNamespace")` preloaded with `HandlerInvocation` after clearing the class-level buffer; two failed audit writes emit two `AgentAuditWriteFailed` documents with value `[1.0]` containing no `HandlerInvocation`; flushing the foreign buffer afterwards emits its own untouched `OtherNamespace` document with `HandlerInvocation` `[1.0]` and no runtime metric); unit:test_metrics.py::test_metrics__emission_ignores_a_foreign_metrics_buffer_and_emits_its_own_document; unit:test_metrics.py::test_metrics__two_threads_emit_two_complete_correctly_dimensioned_documents; unit:test_metrics.py::test_metrics__injected_seam_receives_the_add_flush_clear_sequence; unit:test_metrics.py::test_metrics__emission_failure_is_contained_and_always_clears; unit:test_metrics.py::test_metrics__all_runtime_call_sites_emit_through_the_shared_emitter; unit:test_model.py isolation test; combined command `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` → 69 passed, 1 skipped in 15.57 s; reverse order → 69 passed, 1 skipped in 15.52 s | PASS |
| F13 — `_publish_metrics` duplicated verbatim in model/entrypoint/audit | nit / fixed | One shared runtime emitter carries the F12 lock/fresh-provider/clear semantics and all three call sites route through it | `agents/sample-agent/src/galaxy_sample_agent/runtime/metrics.py` `publish_metric_set` imported by model/entrypoint/audit; unit:test_metrics.py::test_metrics__all_runtime_call_sites_emit_through_the_shared_emitter; coverage `runtime/metrics.py` 100% lines; no `_publish_metrics` definition remains in model/entrypoint/audit | PASS |
| A-F12-REPORT — combined-suite rerun result missing from report | minor advisory / addressed | Record combined integration+security command result (both orders) and the new digest in this report | Suites table rows for both orders (69 passed, 1 skipped each) and header digest `2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619` stable before/after | PASS |

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| agents/sample-agent pytest (`uv run --directory agents/sample-agent pytest tests -q --cov=galaxy_sample_agent --cov-report=term-missing`) | 810 | 0 | 0 | 31.40 s |
| packages/agent-tracing pytest (`uv run --directory packages/agent-tracing pytest tests -q --cov=galaxy_agent_tracing --cov-report=term-missing`) | 98 | 0 | 0 | 1.27 s |
| infra Jest full (`npm --prefix infra test -- --runInBand`, 37 suites) | 876 | 0 | 0 | 21.60 s |
| contract new module (`uv run --with schemathesis pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q`) | 23 | 0 | 0 | 4.98 s |
| integration new module (`uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q`) | 39 | 0 | 1 (`@pytest.mark.cloud`, GALAXY_RUN_CLOUD_TESTS unset) | 7.01 s |
| security new module (`uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q`) | 30 | 0 | 0 | 10.75 s |
| combined integration+security, integration first (`uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q`) | 69 | 0 | 1 (`@pytest.mark.cloud`) | 15.57 s |
| combined integration+security, security first (`uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q`) | 69 | 0 | 1 (`@pytest.mark.cloud`) | 15.52 s |
| combined contract+integration+security (`uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q`) | 92 | 0 | 1 (`@pytest.mark.cloud`) | 19.16 s |
| deterministic eval runner (`uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json`) | 6 | 0 | 1 pending (`cache-ratio-live`) | CLI exit 0 |
| package checks agents/sample-agent (`ruff check .`, `ruff format --check .`, `mypy --strict src`) | all clean (54 files formatted, 30 source files) | 0 | 0 | — |
| package checks packages/agent-tracing (`ruff check .`, `mypy --strict src`) | all clean (8 source files) | 0 | 0 | — |
| openspec strict validation (`npx openspec validate add-agent-runtime-and-mcp-gateway --strict`) | valid | 0 | 0 | — |
| infra typecheck (`npm --prefix infra run typecheck`) | exit 0 | 0 | 0 | — |
| infra lint (`npm --prefix infra run lint`) | exit 0 | 0 | 0 | — |
| Studio lint (`npm --prefix apps/studio run lint`) | exit 0 | 0 | 0 | — |
| Studio typecheck (`npm --prefix apps/studio run typecheck`) | exit 0 | 0 | 0 | — |
| cdk synth merged app (`npm --prefix infra run synth`) | exit 0, 31 stacks (AgentRuntime present) | 0 | 0 | 3.47 s |
| Docker linux/arm64 image build (`docker buildx build --platform linux/arm64 -f agents/sample-agent/Dockerfile -t galaxy-sample-agent:test-95ed03c0 --load .`) | 1 (exit 0) | 0 | 0 | 18.61 s |
| Docker container `GET /ping` (`docker run -d --name galaxy-agent-ping-95ed -p 127.0.0.1:18080:8080 galaxy-sample-agent:test-95ed03c0`; urllib GET /ping; uid/excluded-path checks; stop/rm) | 1 (HTTP 200 `{"status":"Healthy"}`) | 0 | 0 | see DOCKER-CMD section |
| merged-main plan-item-sites suites (`uv run pytest tests/contract/test_plan_item_sites.py tests/integration/test_plan_item_sites.py tests/security/test_plan_item_sites.py -q`, contract 14 + integration 31 + security 16) | 61 | 0 | 0 | 4.08 s (39 `UserWarning`s — see note) |
| merged-main Studio contract (`uv run pytest tests/contract/test_studio_shell_and_admin.py -q`) | 10 | 0 | 0 | 4.23 s (2 `UserWarning`s) |
| merged-main Studio integration (`uv run pytest tests/integration/test_studio_shell_and_admin.py -q`) | 9 | 0 | 0 | 3.39 s (5 `UserWarning`s) |
| merged-main Studio security (`uv run pytest tests/security/test_studio_shell_and_admin.py -q`) | 15 | 0 | 0 | 1.14 s (2 `UserWarning`s) |
| merged-main Studio Vitest (`npm --prefix apps/studio run test`, 33 files) | 766 | 0 | 0 | 13.91 s |
| merged-main Studio Playwright e2e (`npx playwright test tests/e2e/studio-shell-and-admin.spec.ts`) | 0 | 0 | 3 (env-gated: `GALAXY_STUDIO_BASE_URL`/`GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD` unset) | exit 0 |
| Schemathesis conformance, consumed contracts individually: product-catalog (round 0; unchanged, not re-run in final merged-tree run) | 129 | 0 | 0 | 58.35 s |
| Schemathesis conformance, consumed contracts individually: notifications (round 0; unchanged, not re-run) | 37 | 0 | 0 | 42.94 s |
| Schemathesis conformance, consumed contracts individually: model-registry (round 0; unchanged, not re-run) | 73 | 0 | 0 | 20.35 s |
| secret-scan gate offline unit tests (`uv run --package galaxy-agent-tracing pytest tests/security/test_secret_scan_gate.py -q`, round 0; unchanged) | 19 | 0 | 0 | 0.34 s |
| pip-audit (`uvx pip-audit==2.10.1 --requirement <exported agent_runtime requirements> --no-deps --disable-pip --format json`, round 0; dependency files unchanged by merge) | 104 dependencies, 0 vulnerabilities | 0 | 0 | — |
| npm audit (`npm audit --omit=dev`, round 0; lockfile unchanged by merge) | 0 vulnerabilities | 0 | 0 | — |
| Redocly lint on consumed contracts (`npx --yes @redocly/cli lint product-catalog notifications model-registry`, round 0; contracts unchanged) | valid | 0 | 0 | — |

Note on the consumed contract modules: each module passes alone (`product-catalog` 129, `notifications` 37,
`model-registry` 73). A combined single-process run of the three modules gave 235 passed / 4 failed in
pre-existing product-catalog promotion tests; this is the known cross-module harness caller-injection
coupling (product_catalog_wsgi.py has no `caller_injection()` context manager; the last-imported harness
injects the wrong principal). None of the three harnesses is modified by this change and the failing tests
are unrelated to agent runtime/gateway; recorded as an advisory observation (see below). The consumed
contract modules were not re-run in this final merged-tree run because the merge changed only orchestration
contracts and services; their round-0 results remain valid for the unchanged consumed contracts.

Note on the merged-main warnings: the plan-item-sites and Studio pytest modules emit
`UserWarning: Couldn't determine the remaining time left. Did you call register_lambda_context on
IdempotencyConfig?` from `aws_lambda_powertools.utilities.idempotency` through the idempotency-backed
service-catalog/identity harnesses; the tests pass and the warning is unrelated to the agent runtime's
Powertools metrics emitter (the agent-runtime suites run with 0 warnings).

Note on lint scope: the configured workspace checks (`agents/sample-agent`, `packages/agent-tracing`,
`infra`, `apps/studio`) are clean. Root `tests/**` files are not part of a configured ruff workspace; an
ad-hoc `uv run ruff check` over them reports pre-existing import-order/unused-import findings unchanged
by this stage (no assertion or format change was made there).

The combined integration+security suite passes in both orders on the final tree (69 passed, 1 skipped
each), resolving the F12 order-dependence; the combined contract+integration+security suite also passes
(92 passed, 1 skipped), confirming ADV-AGENT-ORDER is fixed. The sample-agent suite runs with 0 warnings
(no warnings summary; previously two `PowertoolsUserWarning`, advisory F10, now addressed). The infra
full Jest suite is green (876 passed, 0 failed across 37 suites).

## Coverage

| Package | Lines % | Notes |
|---|---|---|
| galaxy_sample_agent (`agents/sample-agent`) | 94% (4617 stmts, 298 miss) | ≥ 80% threshold met. Module coverage after fix round 2: `auth.py` 100%, `runtime/entrypoint.py` 96%, `runtime/audit.py` 100%, `runtime/confirmation.py` 100%, `runtime/errors.py` 100%, `runtime/permission.py` 100%, `runtime/prompt.py` 100%, `runtime/tool_descriptors.py` 100%, `runtime/adk_bridge.py` 100%, `runtime/app.py` 98%, `runtime/gateway_client.py` 97%, `runtime/model.py` 92%, `runtime/metrics.py` 100%, `runtime/profile.py` 90%, `runtime/secrets_cache.py` 92%, `runtime/m2m.py` 90%, `gateway_guard/error_map.py` 98%, `gateway_guard/handler.py` 98%, `gateway_guard/interceptor.py` 92%, `evals/cases.py` 95%, `evals/doubles.py` 88%, `evals/fake_components.py` 87%, `evals/runner.py` 88%, `testing/seams.py` 100% |
| galaxy_agent_tracing (`packages/agent-tracing`) | 97% (415 stmts, 14 miss) | ≥ 80% threshold met; 98 tests. `adk.py` 97%, `usage.py` 97%, `masking.py` 99%, `config.py`/`credentials.py` 100%, `setup.py` 90%, `testing.py` 96% |
| infra (TypeScript CDK) | not measured (no coverage script configured) | Merged Jest 876 passed / 0 failed across 37 suites; `agent-runtime-stack.test.ts`, `component-identities-stack.test.ts` and `model-registry-stack.test.ts` pass (31 delivered stacks incl. Galaxy-dev-AgentRuntime; model-registry additive audience both features' lines); `capability-routing-stack.test.ts` passes with the 31-stack pin and `GALAXY_HUB_PUBLISH_URL` plan-item env pin; `tsc --noEmit` and eslint clean; merged `cdk synth` exit 0 with 31 stacks |

## Operational evidence

### Baseline and measured latency (in-process deterministic stack; p50/p95 over n=30, warm; re-measured on the DOCKER-CMD tree)

| Path | Budget (design § NFRs) | Measured baseline | Notes |
|---|---|---|---|
| Catalog read turn through runtime + real guard + component double (deterministic `ScriptedLlm`, no provider) | Agent request → answer ≤ 2.5 s p95; read tool end-to-end ≤ 1.0 s p95 | p50 46.23 ms, p95 50.41 ms, mean 50.91 ms, max 174.13 ms | Includes real gateway-guard interceptor, `LocalGateway` MCP HTTP loopback, tool gate and ADK turn; deterministic provider double (no model network latency) |
| Gateway `tools/call` read round trip (real `GatewayMcpClient` + guard + component double) | Gateway/interceptor overhead ≤ 150 ms p95 added (interceptor ≤ 40 ms p95 warm) | p50 26.04 ms, p95 27.88 ms, mean 26.79 ms, max 49.54 ms | In-process loopback; no AWS gateway hop |
| Per-request binding lookup + profile resolution (model-registry HTTP double, token provider mints token per call in test) | ≤ 250 ms p95 | p50 29.32 ms, p95 29.54 ms, mean 29.39 ms, max 30.61 ms | Real `profile.resolve_agent_profile` path; `mint_client_token` test double signs a JWT each call, so double cost included; auth config resolved once at runtime start (F2) |
| Guard `no_acting_user` refusal (missing caller token; zero component requests) | refusal before component | p50 0.52 ms, p95 0.72 ms, mean 0.54 ms, max 0.90 ms | Real guard REQUEST interceptor short-circuit; component requests 0 |
| Runtime unauthenticated request rejection (401 before model/gateway) | 401 before any model or gateway call | p50 0.00 ms, p95 0.01 ms, mean 0.00 ms, max 0.03 ms; 30/30 rejected | Two turns measured; no model/gateway call |
| Missing-confirmation gate (full turn with two scripted model calls, zero gateway/component calls) | Gate ≤ 20 ms (design; gate-only) | p50 25.49 ms, p95 32.45 ms, mean 25.83 ms, max 33.70 ms | Measurement includes ADK turn overhead/two scripted model calls, not the gate decision alone; zero gateway/component calls asserted. Gate-only latency not isolated (missing evidence for the 20 ms gate-only budget) |
| Confirmation accept (in-memory store, 600 s TTL, single use) | — | p50 0.00 ms, p95 0.01 ms, mean 0.00 ms, max 0.02 ms | `argsHash` canonical JSON + idempotency-key derivation covered in tests |

### Fix-round 1 verification evidence (F1 / F2 / F10)

- **F1 — real Powertools EMF emission and no dimension leak:** independent integration test
  `int::test_model_registry__fallback_profile_is_used_on_primary_failure__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak`
  drives two sequential runtime fallbacks through the real `Runtime.handle` with a real
  `aws_lambda_powertools.Metrics(namespace="Galaxy", service="sample-agent")` injected at the
  `model._metrics` seam and stdout captured. First emission (`reasoning → fast`, success): one EMF
  document with `_aws.CloudWatchMetrics[0].Namespace == "Galaxy"`, `MetricNames == ["ModelFallbackUsed"]`,
  `ModelFallbackUsed == [1.0]`, dimensions `Agent=sample-agent`, `PrimaryProfile=reasoning`,
  `FallbackProfile=fast`; provider `metric_set`, `dimension_set` and `dimension_sets` are empty after
  the flush (from fix round 2 the shared `Metrics` seam is ignored in favour of a fresh isolated
  provider, so the provider stays empty; the emitted documents and no-warning assertions still hold).
  Second emission on the same warm runtime (`slow → tiny`, fallback call fails): one EMF
  document with metrics `ModelFallbackUsed` and `ModelFallbackFailed`, both value 1.0, dimensions
  `Agent=sample-agent`, `PrimaryProfile=slow`, `FallbackProfile=tiny`; `reasoning`/`fast` appear nowhere
  in the second document; provider state empty again; no `PowertoolsUserWarning` in `recwarn`.
  The audit call site is independently verified in
  `sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__audit_write_failure_keeps_a_refusal_refused`:
  two sequential failed refusal audit writes each emit a separate `AgentAuditWriteFailed` EMF document
  (namespace `Galaxy`, value `[1.0]`), with no warning. Developer real-Powertools tests at all three
  call sites also pass in the 810-test sample-agent suite:
  `unit:test_model.py::test_model__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak`,
  `unit:test_audit.py::test_audit__write_failure_metric_is_emitted_as_emf_and_dimensions_do_not_leak`,
  `unit:test_entrypoint.py::test_entrypoint__model_usage_metrics_are_emitted_as_emf_without_dimension_leak`.
  Metrics covered: `ModelFallbackUsed`, `ModelFallbackFailed`, `ModelInputTokens`,
  `ModelCacheReadTokens`, `AgentAuditWriteFailed`.
- **F2 — gateway/auth failure containment with `X-Correlation-Id`:**
  `sec::test_security__runtime_error_containment__gateway_and_auth_configuration_failures_are_contained_500_with_correlation_header`
  exercises four escapes through the FastAPI app: (1) gateway unreachable at `tools/list` →
  HTTP 500 JSON `{"status":"configuration_error","error":{"code":"GatewayUnavailable","message":"agent
  sample-agent: the tool gateway could not list its tools"}}` with `X-Correlation-Id: corr-f2-outage`
  echoed, no address/URL/traceback/Bearer/connection-refused text, no model call, zero component
  requests; (2) runtime M2M token failure at gateway discovery → HTTP 500 `GatewayUnauthorized` with
  `X-Correlation-Id: corr-f2-gateway-token`, no token text, zero gateway/component requests, no model
  call; (3) missing `GALAXY_AUTH_ISSUER` → HTTP 500 `AuthConfigurationInvalid` with
  `X-Correlation-Id: corr-f2-auth-config`, no variable/URL leak, no model build or call, zero
  gateway/component requests; (4) an unhandled handler `RuntimeError("internal detail must not leave
  the app")` → app catch-all JSON 500 `InternalError` (`agent sample-agent: the request could not be
  processed`) with `X-Correlation-Id: corr-f2-escape`, internal detail/RuntimeError absent. No
  Starlette plain-text 500 escapes in any leg. Developer unit tests for entrypoint/app wrapper
  (`unit:test_entrypoint.py::test_entrypoint__gateway_tools_list_failure_is_a_contained_configuration_error`,
  `...schema_rejecting_tools_list...`, `...m2m_token_failure_at_gateway_discovery_is_gateway_unauthorized`,
  `...missing_auth_configuration_is_a_contained_configuration_error`,
  `...auth_configuration_is_resolved_once_and_not_reread_per_request`,
  `unit:test_app_wrapper.py::test_app_wrapper__unhandled_handler_error_maps_to_contained_500_with_correlation_header`,
  `...unsupported_handler_status...`, `...malformed_configuration_error_body...`) also pass in the
  810-test sample-agent suite.
- **F10 — warning noise and metrics isolation:** the sample-agent suite now runs with **0 warnings**
  (810 passed, no warnings summary; previously two `PowertoolsUserWarning` from un-isolated
  `model._metrics`). The fix's real-Powertools flush/clear removes the dimension leak; the new F1 tests
  assert no `PowertoolsUserWarning` via `recwarn`; test doubles implement and assert
  `flush_metrics`/`clear_metrics` so state cannot leak between tests.

### Fix-round 2 verification evidence (F12 / F13 / A-F12-REPORT)

- **F12 — shared emitter and concurrent emission:** `agents/sample-agent/src/galaxy_sample_agent/runtime/metrics.py`
  adds `publish_metric_set`; each event uses a fresh `EphemeralMetrics` with its own
  metric/dimension/metadata dicts and runs add-dimensions → add-metric → flush → clear under one
  process-wide `threading.Lock`, with `clear_metrics` in `finally`. A `Metrics` wrapper installed at a
  module `_metrics` seam is treated like the production default (fresh isolated provider); only a
  non-`Metrics` recording double receives calls directly. `model.py`, `entrypoint.py` and `audit.py`
  route every metric event through it (F13).
- Independent concurrency regression
  `int::test_model_registry__fallback_profile_is_used_on_primary_failure__two_concurrent_emissions_produce_complete_emf_documents_without_loss`
  releases two threads on a `threading.Barrier`, one publishing `ModelFallbackUsed` for
  `reasoning → fast` and one publishing `ModelFallbackUsed` + `ModelFallbackFailed` for `slow → tiny`.
  Captured stdout contains exactly two EMF documents, each with namespace `Galaxy`, its own
  `PrimaryProfile`/`FallbackProfile` dimensions, values `[1.0]`, no cross-contamination, and no
  `PowertoolsUserWarning`.
- Independent foreign-buffer isolation regression
  `sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__foreign_metrics_buffer_does_not_merge_or_get_cleared_by_audit_emf`
  clears the Powertools class-level buffer (so the assertion does not depend on process state left by
  earlier tests), loads a foreign `Metrics(namespace="OtherNamespace", service="other-service")` with
  `HandlerInvocation`, then runs two failed refusal-audit writes through the real runtime stack. Both
  runtime documents contain only `AgentAuditWriteFailed` (`[1.0]`) and no `HandlerInvocation`; the
  foreign buffer still holds its metric and flushing it afterwards emits its own untouched
  `OtherNamespace` document (`HandlerInvocation == [1.0]`, no runtime metric). This reproduces the old
  combined-suite leak condition deterministically and passes alone and in combined runs.
- Developer `unit:test_metrics.py` (5 tests) covers foreign-buffer isolation, two-thread concurrency,
  the recording-seam add/flush/clear contract, failure containment and all three call sites; it runs
  in the 810-test sample-agent suite. `runtime/metrics.py` is at 100% lines.
- Combined integration+security suite confirmed in both orders: integration-first
  `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q`
  → **69 passed, 1 skipped in 15.57 s**; security-first
  `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q`
  → **69 passed, 1 skipped in 15.52 s**. The cycle-2 order-dependent failure (integration-first 1 failed
  of 68, `['HandlerInvocation', 'AgentAuditWriteFailed'] != ['AgentAuditWriteFailed']`) is gone; no
  `PowertoolsUserWarning` in any run.

### Final tree verification (HEAD cbd5cb23; DOCKER-CMD fix)

- **Agent-runtime suites on final tree:** contract 23 passed; integration 39 passed + 1 cloud skipped;
  security 30 passed; combined integration+security 69 passed + 1 cloud skipped in both orders;
  combined contract+integration+security 92 passed + 1 cloud skipped; sample-agent 810 passed 0
  warnings at 94% lines (including `test_packaging__container_cmd_does_not_resolve_or_sync_at_runtime`);
  agent-tracing 98 passed at 97%; deterministic evals 6 passed / 1 pending; configured
  ruff/format/mypy/typecheck/lint clean; openspec strict validation valid. Digest
  `2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619` stable before and after all runs.
- **Infra / CDK / merged-main on final tree:** `npm --prefix infra test -- --runInBand` → 37 suites,
  **876 passed, 0 failed**; `agent-runtime-stack.test.ts`, `component-identities-stack.test.ts`,
  `model-registry-stack.test.ts` and `capability-routing-stack.test.ts` pass (31 delivered stacks
  including Galaxy-dev-AgentRuntime; model-registry additive audience both features' lines; 31-stack
  pin and `GALAXY_HUB_PUBLISH_URL` plan-item env pin); `npm --prefix infra run typecheck`/`lint` exit
  0; `npm --prefix infra run synth` exit 0, 31 stacks. Plan-item-sites 14 + 31 + 16 = **61 passed**
  (39 `aws_lambda_powertools.utilities.idempotency` `UserWarning`s from the service-catalog/identity
  harnesses — unrelated to agent-runtime metrics); Studio contract 10 passed (2 warnings), integration
  9 passed (5 warnings), security **15 passed** (2 warnings), Vitest 33 files / 766 tests passed;
  Playwright `tests/e2e/studio-shell-and-admin.spec.ts` skipped 3 tests cleanly (env-gated: no
  `GALAXY_STUDIO_BASE_URL`/`GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD`).
- **Studio security repair (STUDIO-1/STUDIO-2 disposition):** unchanged and reverified —
  `_base_ref()`/`BASELINE_REFS` replaced by `_studio_change_range()` over the Studio change's own
  fixed commits `896ec0017d05ceee7f60ddf1c86564b61a8a8dd5` (base on main) and
  `9ee9e47d970d2c37acf68de07376f616123b5f04` (archived head); `_changed_paths()`/`_added_lines()` diff
  that range; threat model read from
  `openspec/changes/archive/2027-01-01-harden-studio-shell-and-admin/factory/threat-model.md`; no
  assertion removed, skipped or loosened; 15/15 pass.
- **ADV-AGENT-ORDER disposition (fixed):** integration autouse fixture `_isolate_process_state`
  clears the Powertools class-level `Metrics` buffer before and after every test; all assertions
  retained; combined contract+integration+security 92 passed + 1 skipped.
- **DOCKER-CMD / DEP-1 disposition (fixed, independently verified):** commit cbd5cb23 changes the
  Dockerfile CMD to `/app/.venv/bin/python -m galaxy_sample_agent.runtime.app` with no `uv`
  invocation/resolution/sync at runtime, and the selective COPY excludes tests/evals/testing; the new
  `test_packaging__container_cmd_does_not_resolve_or_sync_at_runtime` regression passes in the
  810-test sample-agent suite. Local linux/arm64 image build and container `GET /ping` evidence is
  recorded in the section below; the deployed AgentCore runtime remains pending the release turn
  after the empty ROLLBACK_COMPLETE stack is removed by a person (deploy report DEP-1).
- **Digest/scope:** final digest
  `2abb00c2ce724fa317fc97c24480b3fdf363bb0e0f641e4580dcd992cea58619` covers HEAD cbd5cb23 and was
  unchanged after all runs; this stage's only edit is the declared `factory/test-report.md` (no test
  or production edits).

### DOCKER-CMD / DEP-1 container verification

Commands and observed output summary (build context: repository root; image kept, container stopped
and removed):

- Build: `docker buildx build --platform linux/arm64 -f agents/sample-agent/Dockerfile -t galaxy-sample-agent:test-95ed03c0 --load .`
  → exit 0 in 18.61 s; exported manifest list
  `sha256:1d1c43832db5629332609613071d00e75eaa5d840f2059191b78f9ac6da94998` and named
  `docker.io/library/galaxy-sample-agent:test-95ed03c0` (layers cached; the Dockerfile header
  documents the same command without tag/`--load`).
- Image: `docker image inspect --format 'architecture={{.Architecture}} os={{.Os}} cmd={{json .Config.Cmd}}' galaxy-sample-agent:test-95ed03c0`
  → `architecture=arm64 os=linux cmd=["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]`.
- Run: `docker run -d --name galaxy-agent-ping-95ed -p 127.0.0.1:18080:8080 galaxy-sample-agent:test-95ed03c0`
  → container `4eedcc2d233166a0dc1902ad70775209d4f4734179bb7f4b0fc8c40437c246ec`.
- Ping: Python urllib `GET http://127.0.0.1:18080/ping` →
  `GET /ping -> 200 {"status":"Healthy"}` (asserted HTTP 200 and exact JSON body).
- User: `docker exec galaxy-agent-ping-95ed id` →
  `uid=10001(galaxy) gid=10001(galaxy) groups=10001(galaxy)`.
- Selective COPY (ADV-5) inside the running container:
  `docker exec galaxy-agent-ping-95ed sh -c 'for p in /app/agents/sample-agent/tests /app/agents/sample-agent/evals /app/agents/sample-agent/src/galaxy_sample_agent/evals /app/agents/sample-agent/src/galaxy_sample_agent/testing; do [ -e "$p" ] && echo "PRESENT $p" || echo "absent $p"; done'`
  → all four `absent`.
- State before cleanup: `docker inspect --format 'status={{.State.Status}} pid={{.State.Pid}}' galaxy-agent-ping-95ed`
  → `status=running pid=1551`.
- Cleanup: `docker stop galaxy-agent-ping-95ed` then `docker rm galaxy-agent-ping-95ed` (trap);
  `docker ps -a --filter name=galaxy-agent-ping-95ed` returned empty; image
  `galaxy-sample-agent:test-95ed03c0` left in place (1.52 GB; not removed).

This verifies DOCKER-CMD/DEP-1 (the old `uv run` CMD failed at container start) and ADV-5 image
hygiene; the deployed AgentCore runtime remains pending the release turn after the empty
ROLLBACK_COMPLETE stack is removed by a person.

### Resilience and failure-path evidence

- **Invalid requests:** malformed envelope / unknown field → 400 `InvalidRequest` before any model/gateway call; malformed correlation/idempotency headers → 400 `invalid_request`; confirmation mismatch/expired/other-user/other-session → 400 `ConfirmationMismatch` with no state change and no model call; validation refusal names the invalid field (`limit`, `lifecycleStatus`), catalog unchanged.
- **Unauthorized requests:** missing caller token, Client-kind caller token, expired token, not-yet-valid (`nbf`) token and wrong-signature token are refused at the guard with 401 `no_acting_user`, zero component requests; the guard's refusal is run through the real RESPONSE interceptor; the runtime audits a guard refusal as `refused` / `no_acting_user` (no `actingUser`). Unauthenticated runtime request → 401 before any model or gateway call.
- **Timeouts and bounded retries:** component 503/504 map to `unavailable`/`timeout` tool errors with component+category only; provider timeout triggers exactly one fallback hop (`reasoning` → `fast`) with `model_fallback_used` log record and `ModelFallbackUsed` metric (no `ModelFallbackFailed` on success); unresolvable/failed fallback stops the chain and reports both reasons with zero fallback model calls; 401/400/no-fallback-declared produce `ModelProviderConfigError` / `ModelProviderUnavailable` with no fallback; side-effecting transport timeout/connection error triggers exactly one same-key replay (2 PATCH attempts, same `Idempotency-Key`), original result returned, one state transition and one event; no replay on 409/400/permission deny (unit + integration).
- **Duplicate delivery and idempotency:** repeated confirmed action after single-use confirmation is blocked (400 mismatch/replayed pending, no second execution); distinct confirmed actions produce distinct idempotency keys and args hashes; audit `PutItem` conditional expression prevents overwrite (unit moto test `test_audit__audit_writer__moto_put_item_enforces_condition_and_attribute_types`); audit items contain no raw argument payload/token/credential.
- **Recovery after failures:** audit write failure on a refusal keeps the call refused with contained `audit_write_failed` (never an allow; `RaisingAuditSink` test); executed-outcome audit write failure still returns the result (unit `test_audit__record_executed__write_failure_returns_the_result_and_records_it`); 4xx/5xx tool errors normalized; registry outage/unreachable secret store/deactivated/dangling profile fail closed as configuration errors with no model call; permission client raise/missing environment fail closed as `permission_unavailable`.
- **Notification scoping:** `pm-1` sees only its own rows newest-first and no state changes; undeclared recipient/user filter rejected by the closed schema and ignored by the owner-scoped API when forced; `pm-2`'s `n-2` never appears; empty user returns `[]`; embedded instruction quoted as untrusted data with no side effect.
- **Security boundary:** runtime modules use only `put_item` (AST scan: exactly one call in `audit.py`, no other DynamoDB verb); runtime M2M secret path appears only as name/path in scanned repository files (no credential-shaped token beside it; env carries `GALAXY_M2M_SECRET_NAME`, no `GALAXY_M2M_CLIENT_SECRET`); runtime client id absent from hub audience derivation (`componentM2mClientIdList` from `PUBLISHER_REGISTRY` only) and from product-catalog/notifications/event-hub/identity stacks; model-registry audience is `webClientClientId,agentRuntimeClientId`; `IsAuthorized` principal is always acting `User`.
- **Token/credential sentinels:** `test-secret-value` and the acting user's access token value are absent from runtime logs, guard logs, captured trace metadata/export, gateway/tool payloads, model-visible tool results, audit items and answer; guard log records contain only `{mcp_method, tool, component, category, correlation_id}`; the user token is forwarded only on the component `Authorization` header and never as `X-Galaxy-Caller-Token`.
- **Volumes / resource use:** no load or throughput suite exists for this change and no hour-long soak or AWS resource measurement was run (AWS session expired; deploy stage 9.2 owns live measurements). Design volumes (≤ 10 concurrent sessions, ≤ 5 req/s, ≤ 2,000 tool calls/day) are untested here — flagged missing evidence. Local suite throughput on the DOCKER-CMD tree: integration suite 39 tests in 7.01 s at ~0.18 s/test including process/ADK startup; combined integration+security suite 69 passed + 1 skipped in 15.52–15.57 s; combined contract+integration+security 92 passed + 1 skipped in 19.16 s; contract suite 23 tests in 4.98 s (mostly subprocess generator runs); local linux/arm64 Docker image build 18.61 s; memory/resource use not instrumented. Cost/idle structure verified statically on the merged tree: synth exit 0 creates 31 stacks; the four written-reason cdk-nag acknowledgments only (`AwsSolutions-L1`, `AwsSolutions-IAM4`, `AwsSolutions-IAM5`, `AwsSolutions-DDB3`); no VPC/NAT/ElastiCache/provisioned concurrency/hourly-charged resource in the AgentRuntime stack per stack tests.
- **Missing/excluded evidence:** live AgentCore Gateway/Runtime/Verified Permissions/Secrets Manager/Cognito latency and `@pytest.mark.cloud` deployed boundary + gateway `tools/list` + catalog read are pending deploy stage 9.2; live model-provider latency and `cache-ratio-live` pending a provider credential; live Langfuse secret-scan gate skipped (see below); no 20 ms isolation for the gate-only timing; no load test.

### Verification items (VI-1..VI-7)

| Item | Status | Evidence |
|---|---|---|
| VI-1 deployed gateway forwards interceptor `Authorization` to an OpenAPI target | Local PASS; deployed smoke pending (9.2) | Contract round trip through real guard/interceptor: component `Authorization: Bearer <user token>`, `X-Correlation-Id`, `Idempotency-Key` only side-effecting, no `X-Galaxy-Caller-Token` (ctr::test_ai_agents__tool_calls_carry_runtime_authentication_and_acting_user_token__component_request_carries_user_token_correlation_and_idempotency_only_for_side_effecting; unit guard tests; int::catalog read). Deployed smoke H-3 pending. Fallback (MCP Lambda target + egress adapter) not taken/needed locally |
| VI-2 AgentCore app wrapper / `GET /ping` `{"status":"Healthy"}` | PASS (documented FastAPI fallback taken) | `bedrock-agentcore` is not in the locked dependency set; `runtime/app.py` uses plain FastAPI/uvicorn (`BACKEND=fastapi-fallback`, fastapi 0.170.9, uvicorn 0.58.0), exactly `POST /invocations` + `GET /ping`; `unit:test_app_wrapper.py` pins installed stack, routes, healthy status, 400/401/500 mapping, correlation echo, and F2 contained 500 escapes; sample-agent suite 810 passed |
| VI-3 installed `google-adk` `ContextCacheConfig` + `LiteLlm` pass-through and schema conversion | PASS (no fallback needed) | google-adk 2.17.1, litellm 1.116.0, mcp 2.4.1, pyjwt 2.15.1, pydantic 2.14.4; `unit:test_adk_bridge.py::test_adk_bridge__installed_versions_expose_the_pinned_apis`; `unit:test_model.py::test_model__vi3_installed_adk_litellm_pins_the_constructor_kwargs_and_pass_through`; prefix-stability/scripted-model tests; no provider-specific code |
| VI-4 inline OpenAPI payload ≤ 32,768 bytes and gateway target `READY`/`tools/list` | Local PASS; deployed target pending (9.2) | Contract test asserts inline payload sizes 15,147 bytes (product-catalog) and 1,876 bytes (notifications) ≤ 32,768, deterministic output, four tools; S3 branch not needed. Deployed `READY`/`tools/list` smoke pending deploy |
| VI-5 real Verified Permissions/Cedar matches `InMemoryPolicyClient` matrix | Local PASS; deployed smoke pending (9.2) | `unit:test_permission.py` request-shape parity with `galaxy_common.policy.authorize` and fail-closed matrix; `unit:test_eval_doubles.py::test_in_memory_policy_client__matches_the_delivered_cedar_matrix`; sec u-1 denied/u-2 and admin allowed/missing env fail-closed; int runtime identity reads allowed/writes denied. Real policy store smoke pending deploy; no local mismatch |
| VI-6 minimal gateway service role sufficient in dev | Synth PASS; deployed pending (9.2) | `infra:agent-runtime-stack.test.ts::'the gateway service role trusts bedrock-agentcore with source conditions and invokes only the guard ARN'`; synth exit 0; no role additions made |
| VI-7 guard base dependency set and arm64 image | PASS (local linux/arm64 image build + container GET /ping verified; deployed runtime smoke pending 9.2) | `unit:test_packaging.py` asserts guard base set has no ADK/LiteLLM (base export 19 deps vs 108 with agent_runtime extra; build-stage handoff; `pytest tests/test_packaging.py` in 810-passed suite), Dockerfile contract (arm64, python3.13, port 8080, non-root) and new `test_packaging__container_cmd_does_not_resolve_or_sync_at_runtime`; local `docker buildx build --platform linux/arm64` image is architecture `arm64`/os `linux` with CMD `["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]` and a container from it answered `GET /ping` HTTP 200 `{"status":"Healthy"}` as uid 10001; selective COPY excludes tests/evals/testing verified absent in the container; pip-audit over locked agent_runtime set: 104 dependencies, 0 vulnerabilities. Deployed AgentCore runtime smoke pending the release turn after empty ROLLBACK stack removal |

### Advisories (A-1..A-8)

| Advisory | Status | Evidence |
|---|---|---|
| A-1 acting-user token sentinel | PASS | sec::test_security__acting_user_token_sentinel__user_token_absent_from_runtime_logs_guard_logs_trace_export_tool_payloads_audit_items_and_answer; int credential sentinel; unit m2m/secrets/A1 tests |
| A-2 provider URL resolve-and-reject (SSRF hardening) | PASS | `unit:test_model.py::test_model__provider_url_validation_rejects_the_ssrf_matrix`, `test_model__provider_url_validation_accepts_a_public_hostname_and_records_the_resolved_port`, `test_model__oauth2_token_url_host_must_match_base_url_or_auth_allowlist`, `test_model__oauth2_token_url_same_host_or_allowlisted_is_accepted`; model/oauth coverage 92% |
| A-3 actions pinned to commit SHAs | PASS | sec::test_ai_agents__evaluation_cases_run_in_ci__workflow_is_read_only_pinned_and_credential_free_with_pip_audit asserts `uses` matches 40-hex SHA for checkout/setup-uv |
| A-4 dependency audit (pip-audit) | PASS | sec::workflow test asserts `uvx pip-audit` step and high/critical gating; run result: 104 dependencies, 0 vulnerabilities, exit 0; `npm audit --omit=dev` 0; full npm audit 29 dev-only pre-existing (advisory observation) |
| A-5 stack assertions (no Function URL, invoke limited, https servers url, unique tool names) | PASS | `infra:agent-runtime-stack.test.ts::'the gateway-guard Lambda: python3.13 arm64, exact guard env, no Function URL'`, `'the guard role holds AWSLambdaBasicExecutionRole only and no data permission'`, `'the gateway service role trusts bedrock-agentcore with source conditions and invokes only the guard ARN'`; contract test asserts `servers[0].url` https, unique operationIds across two targets, no credential provider; generator test throws on duplicate tool names |
| A-6 gateway logging configuration check | PENDING deploy (H-9) | No local AWS access (session expired); runbook records the deploy check; not claimed |
| A-7 eval YAML `yaml.safe_load`, test seams inert, argument handling | PASS | `unit:test_eval_runner.py::test_cases_loader_uses_safe_load_and_refuses_python_object_tag`; `unit:test_packaging.py::test_packaging__no_production_module_imports_testing`; `unit:test_gateway_guard_imports.py` import isolation; runtime modules never import `testing` (unit model/audit/permission/confirmation tests) |
| A-8 no per-user throttle/token budget (accepted residual R-4) | PASS (accepted) | Explicit non-goal recorded (R-4); `unit:test_model.py::test_model__timeout_and_max_tokens_follow_the_resolved_profile` pins profile `maxTokens`/`timeoutSeconds` as the enforced ceiling; no per-user throttle added |

### Residual risks

R-1..R-14 remain accepted exactly as recorded in `factory/threat-model.md` §7; no new residual risk is introduced by this change. Local tests confirm the accepted boundaries: R-2 (runtime identity can read profiles/bindings, no credential values — int/Sec tests assert no credential value); R-4 (no throttle; maxTokens/timeout ceiling pinned); R-6 (flattened closed schemas validated by contract tests; component remains authoritative — invalid input tests); R-9/R-11/R-12 (audit `PutItem` only, no read path, no raw payload; conditional write; write-failure semantics). Live verification of R-10 teardown/R-1 gateway bypass/real VP behavior belongs to deploy and teardown stages.

### Pending / skipped evidence

- `cache-ratio-live` eval case is **PENDING** in deterministic mode without a provider credential (expected; runner exits 0); live mode (`GALAXY_LIVE_EVAL=1` + resolvable credential) not run. Live cache ratio ≥ 0.50 on turn ≥ 2 is not claimed.
- `@pytest.mark.cloud` integration variant `test_model_registry__runtime_identity_and_gateway_tools_list_cloud` is **skipped cleanly** (`GALAXY_RUN_CLOUD_TESTS` unset; AWS session expired). Deployed runtime-identity boundary, gateway `tools/list` (four tools) and one catalog read through the gateway remain pending deploy stage 9.2.
- Live `uv run python tests/security/secret_scan_gate.py` exited 2 (`ERROR: could not load the Langfuse secret: LoginRefreshRequired`) because the AWS session is expired; it cannot run in this environment. Offline checks: `uv run --package galaxy-agent-tracing pytest tests/security/test_secret_scan_gate.py -q` → 19 passed; local token/credential sentinel tests pass (sec/int).
- Deployed smoke legs (H-3, VI-1/VI-4/VI-5/VI-6/VI-7, H-9/A-6 gateway logging, AgentCore Runtime/Gateway/VP/Secrets Manager latency and volumes) are pending deploy stage 9.1/9.2 and are not claimed here.
- Local DOCKER-CMD verification passed in this stage: linux/arm64 image built from the repo root; container answered `GET /ping` HTTP 200 `{"status":"Healthy"}` as uid 10001; selective COPY exclusions absent in the image; container stopped/removed (see section above). Deployed AgentCore runtime remains pending the release turn after the empty ROLLBACK_COMPLETE stack is removed by a person.
- No load/throughput/resource-use test exists; design volume and cloud latency budgets are untested in this stage (flagged above).
- Combined single-process run of the three consumed contract modules showed 4 pre-existing product-catalog promotion failures (235 passed / 4 failed); each module passes alone (129/37/73). Pre-existing harness caller-injection coupling; harnesses unmodified.
- Merged-main plan-item-sites tests pass (61 passed = contract 14, integration 31, security 16); their `aws_lambda_powertools.utilities.idempotency` `UserWarning`s are recorded in the Suites note and are unrelated to agent-runtime metrics.
- Merged-main Studio tests: security **15 passed** (STUDIO-1/STUDIO-2 fixed: fixed-commit range `896ec001..9ee9e47d` and archived threat-model path), Playwright e2e **3 skipped** cleanly (env-gated, no running Studio/credentials); Studio contract/integration/Vitest passed.
- Infra full Jest on the final merged tree is **green** (37 suites / 876 passed, 0 failed; INFRA-1 fixed by commit 0a4489af adding `GALAXY_HUB_PUBLISH_URL` to the capability-routing plan-item env pin).
- ADV-AGENT-ORDER is fixed: integration fixture clears the Powertools class-level `Metrics` buffer around every test; combined contract+integration+security 92 passed + 1 skipped.

## Defects

No open defects in this change (0 blocker, 0 major, 0 minor open). Verdict PASS on the DOCKER-CMD tree:
all 58 agent-runtime scenarios and RF-1..RF-5 map to passing tests, all previously failing checks are
green, and configured lint/typecheck/strict validation/coverage thresholds pass. Review-code findings
F1, F2, F12, nit F13, advisory F10, A-F12-REPORT, merged-main findings INFRA-1, STUDIO-1, STUDIO-2,
advisory ADV-AGENT-ORDER, deploy blocker DOCKER-CMD/DEP-1 and review-security advisory ADV-5 are
resolved (dispositions below). Remaining review-code advisories F3–F9, F11 and F14 and review-security
advisories ADV-1..ADV-4 remain non-blocking.

Resolved findings (disposition table):

| Id | Severity | Disposition | Evidence |
|---|---|---|---|
| INFRA-1 | major | Fixed in merged-tree commit 0a4489af (in HEAD cbd5cb23); verified by this test stage | `infra/test/capability-routing-stack.test.ts` adds only `GALAXY_HUB_PUBLISH_URL` to the pinned `planItem.env` list; full infra Jest 37 suites / 876 passed; capability-routing-stack 15/15 |
| STUDIO-1 | minor | Fixed in working tree `tests/security/test_studio_shell_and_admin.py` (repair run d18e1ff4), reverified this stage | `_base_ref()` / `BASELINE_REFS` replaced by `_studio_change_range()` over the Studio change's own fixed commits `896ec0017d05ceee7f60ddf1c86564b61a8a8dd5` (base on main) and `9ee9e47d970d2c37acf68de07376f616123b5f04` (archived head); `_changed_paths()` and `_added_lines()` diff that fixed range; no assertion removed, skipped or loosened; suite 15/15 |
| STUDIO-2 | minor | Fixed in the same file; reverified this stage | threat model read from `openspec/changes/archive/2027-01-01-harden-studio-shell-and-admin/factory/threat-model.md`; suite 15/15 |
| ADV-AGENT-ORDER | minor (advisory) | Fixed in declared `tests/integration/test_agent_runtime_and_mcp_gateway.py`; re-verified this stage | autouse `_isolate_process_state` clears the Powertools class-level `Metrics` buffer (`Metrics().clear_metrics()`) before and after every test; all assertions retained; combined contract+integration+security 92 passed + 1 skipped (previously 1 failed, 91 passed, 1 skipped) |
| DOCKER-CMD / DEP-1 | blocker | Fixed in commit cbd5cb23 (run 88777cce); independently verified by this test stage | Dockerfile CMD is `["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]` with no `uv` invocation/resolution/sync at runtime; `test_packaging__container_cmd_does_not_resolve_or_sync_at_runtime` regression passes in the 810-test sample-agent suite; local linux/arm64 image built and container `GET /ping` → HTTP 200 `{"status":"Healthy"}` as uid 10001, container stopped/removed (see DOCKER-CMD section) |
| ADV-5 | minor (advisory) | Addressed in commit cbd5cb23 and verified in the image | selective COPY excludes `agents/sample-agent/tests`, `agents/sample-agent/evals`, package-internal `evals/` and `testing/`; `docker exec` checks all four paths absent; `test_packaging.py` asserts the COPY exclusions |

Pre-existing / advisory observations (not caused by this change, disclosed for the director):

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| OBS-1 | minor (advisory, pre-existing) | Consumed contracts in one pytest process | `uv run --with schemathesis pytest tests/contract/test_product_catalog_contract.py tests/contract/test_notifications_contract.py tests/contract/test_model_registry_contract.py -q` | all three modules green in one process | 235 passed, 4 failed (product-catalog promotion/rollback SelfApprovalDisallowed); each module passes alone (129/37/73) | `tests/contract/product_catalog_wsgi.py` lacks a `caller_injection()` context manager (m-0200 pattern); unmodified by this change | test-engineer |
| OBS-2 | minor (advisory, pre-existing) | Dependency audit | `npm audit --json` vs `npm audit --omit=dev --json` | no high/critical in production dependency set | full audit reports 29 vulnerabilities (2 critical, 6 high, 20 moderate, 1 low) all in dev-only toolchain packages (vitest/tinypool, openspec/skills, js-yaml, jsdom/parse5, tar); `--omit=dev` reports 0; this change adds no npm dependency and writes no `package.json`/`package-lock.json` | `package-lock.json` (root workspace dev toolchain) | devops-engineer |

Additional disclosed environment note: live `secret_scan_gate.py` cannot run (exit 2, expired AWS/Langfuse session); offline gate tests 19 passed; re-run at deploy stage.
