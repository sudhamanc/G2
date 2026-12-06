# Test report: add-service-catalog

Verdict: **PASS**
Run: 2026-12-06T18:30Z · git ed4d985 (task 7.7 real-AWS suite added; prior local run 0f13d31)

The test hardening for group 7 (tasks 7.1–7.8) is complete. Every scenario in
both spec deltas maps to at least one passing automated test, coverage is 98% / 99%
on the two changed packages, and all suites — including the Schemathesis contract
suite — are green. The one blocking defect from the prior run (TEST-SC-1: a
malformed site id yielded a 500 where the design and contract require a 400) was
fixed by `backend-developer` in commit 0f13d31 and re-verified here: the contract
suite passes (184/184) and both repros return 400 (InvalidInput / InvalidSample)
naming the offending site. No open blocker or major defects remain (TEST-SC-2 and
TEST-SC-3 are minor, documented and non-blocking), so the stage verdict is PASS.
Task 7.7 (the real-AWS integration suite against the deployed dev environment) is
now **delivered and green** — 7/7 checks pass with `GALAXY_RUN_CLOUD_TESTS=1`
(see the "Real-AWS integration (task 7.7)" section below).

## Traceability

Capability key: **SC** = `service-catalog`, **FP** = `fulfillment-patterns`.
Test paths are relative to the repo root. "C" = `tests/contract/test_service_catalog_contract.py`,
"D" = `tests/contract/test_service_catalog_dsl_contract.py`, "SEC" =
`tests/security/test_service_catalog_security.py`, "CT" =
`services/service-catalog/tests/test_concurrency.py`, "U" = `services/service-catalog/tests/`,
"DSL" = `packages/fulfillment-dsl/tests/`.

### service-catalog

| Req | Scenario | Test(s) | Result |
|---|---|---|---|
| SC · TMF633/TMF630 management | Create a customer-facing service specification | C::create_cfs__returns_201_location_and_reads_back; U::test_specs.py::test_create_a_customer_facing_specification; U::test_api_specs.py::test_create_returns_201_location_and_tmf_identity | PASS |
| SC · TMF633/TMF630 management | Collection retrieval reports totals | C::collection_retrieval__reports_totals; U::test_api_specs.py::test_collection_reports_totals_in_headers | PASS |
| SC · TMF633/TMF630 management | Collection is filterable by role and state | C::collection_filterable__role_and_state; U::test_api_specs.py::test_collection_is_filterable_by_role_state_name_and_family | PASS |
| SC · TMF633/TMF630 management | Fields selection | C::fields_selection__identity_and_selection; U::test_api_specs.py::test_fields_selection_keeps_identity_and_required_members | PASS |
| SC · TMF633/TMF630 management | Partial update via merge-patch | C::partial_update__merge_patch_changes_only_description; U::test_specs.py::test_partial_update_via_merge_patch_changes_only_the_description | PASS |
| SC · TMF633/TMF630 management | Unknown specification and invalid payload | C::unknown_specification__tmf_404; C::invalid_creation_payload__rejected_400_nothing_created; U::test_api_specs.py::test_get_unknown_specification_is_404 | PASS |
| SC · lifecycle | Valid lifecycle progression | C::lifecycle_progression__valid_transitions_succeed; U::test_specs.py::test_valid_lifecycle_progression_and_events | PASS |
| SC · lifecycle | Invalid transition is rejected | C::invalid_transition__rejected_409_state_unchanged; U::test_specs.py::test_invalid_transitions_are_409_and_publish_nothing | PASS |
| SC · lifecycle | Retired specification cannot be reactivated | C::retired_terminal__cannot_reactivate; U::test_specs.py (lifecycle) | PASS |
| SC · lifecycle | Decomposition rule referencing a non-active service specification is rejected | C::rule_referencing_retired_spec__rejected_400; U::test_rules.py::test_rule_referencing_a_retired_or_inactive_service_specification_is_rejected | PASS |
| SC · rules map product→service | Save a valid decomposition rule | C::save_valid_rule__stored_draft_v1_retrievable; U::test_rules.py::test_save_a_valid_rule | PASS |
| SC · rules map product→service | Rule referencing a retired specification is rejected | C::rule_referencing_retired_spec__rejected_400; U::test_rules.py::test_rule_referencing_a_retired_or_inactive_service_specification_is_rejected | PASS |
| SC · rules map product→service | Rule referencing an unknown product specification version is rejected | C::rule_unknown_product_spec__rejected_400; U::test_rules.py::test_unknown_service_specification_and_product_specification | PASS |
| SC · rules map product→service | Rule condition referencing an undeclared characteristic is rejected | C::rule_undeclared_characteristic__rejected_400; U::test_rules.py::test_condition_referencing_an_undeclared_characteristic_is_rejected | PASS |
| SC · rules versioned/deterministic | Same input decomposes identically | C::same_input__decomposes_identically; DSL::test_evaluate.py::test_same_input_decomposes_identically | PASS |
| SC · rules versioned/deterministic | Activating a new version retires the previous one | C::activation_retires_predecessor__exactly_one_active; U::test_rules.py::test_activating_a_new_version_retires_the_previous_and_publishes_both_events; CT::test_ct1_two_activations_exactly_one_active_and_events_once | PASS |
| SC · rules versioned/deterministic | Editing an active rule version is refused | C::editing_active_rule__refused_409; U::test_rules.py::test_editing_an_active_rule_version_is_refused_without_an_upstream_call | PASS |
| SC · rules versioned/deterministic | Evaluation selects the matching condition | C::evaluation_selects_matching_condition; DSL::test_evaluate.py::test_evaluation_selects_the_matching_condition_and_stamps_version | PASS |
| SC · reference fulfillment patterns | Referencing an unpublished pattern is rejected | C::attach_unpublished_pattern__rejected_400; U::test_specs.py::test_attach_rejections | PASS |
| SC · reference fulfillment patterns | Attaching a published pattern makes the specification fulfillable | C::attach_published_pattern__fulfillable_true; U::test_specs.py::test_attaching_a_published_pattern_makes_the_specification_fulfillable | PASS |
| SC · reference fulfillment patterns | Specification without a pattern is not fulfillable | C::spec_without_pattern__not_fulfillable; U::test_specs.py::test_specification_without_a_pattern_is_not_fulfillable | PASS |
| SC · reference fulfillment patterns | Pattern of another service specification is rejected | C::attach_other_specs_pattern__rejected_400; U::test_specs.py::test_attach_rejections | PASS |
| SC · published as events | Service specification activation publishes an event | C::spec_activation__publishes_one_envelope; U::test_events.py::test_service_specification_activation_publishes_one_event | PASS |
| SC · published as events | Rule activation publishes an event | C::rule_activation__publishes_event; U::test_events.py::test_rule_activation_publishes_an_event_and_creation_does_not | PASS |
| SC · published as events | Activation that retires a predecessor publishes both events | C::rule_activation__publishes_event (two envelopes); U::test_events.py::test_activation_that_retires_a_predecessor_publishes_both_events_predecessor_first | PASS |
| SC · published as events | Rejected transition publishes nothing | C::rejected_transition__publishes_nothing; U::test_events.py::test_rejected_spec_transition_publishes_nothing | PASS |
| SC · published as events | A registered listener receives the event | Publish leg: U::test_events.py::test_deps_wire_the_real_outbox_sink_and_publisher_end_to_end + C::spec_activation__publishes_one_envelope. Hub-delivery leg: DEV::test_event_leg_listener_receives_one_envelope_per_transition (task 7.7, real AWS — a `component=service-catalog` listener receives exactly one envelope for the `draft→test` transition). | PASS |
| SC · versioned/immutable once active | New version does not mutate the old one | C::new_version__does_not_mutate_old; U::test_specs.py::test_new_version_numbers_and_explicit_conflict | PASS |
| SC · versioned/immutable once active | Editing an active version is refused | C::editing_active_spec__refused_409; U::test_specs.py::test_editing_an_active_version_is_refused_and_leaves_it_unchanged | PASS |
| SC · versioned/immutable once active | Retiring a specification used by an active rule is refused | C::retiring_spec_with_active_rule__refused_409; U::test_specs.py::test_retiring_a_specification_used_by_an_active_rule_is_refused; CT::test_ct2_activation_and_retirement_exactly_one_succeeds | PASS |
| SC · versioned/immutable once active | Deleting an unreferenced draft succeeds | C::deleting_unreferenced_draft__succeeds; U::test_specs.py::test_deleting_an_unreferenced_draft_succeeds | PASS |
| SC · typed characteristics | Characteristic with constraints is stored | C::characteristic_with_constraints__stored_readable; U::test_specs.py::test_characteristic_with_constraints_is_stored_and_read_back | PASS |
| SC · typed characteristics | Contradictory range is rejected | C::contradictory_range__rejected_400_naming; U::test_specs.py::test_contradictory_range_is_rejected_and_nothing_created | PASS |
| SC · typed characteristics | Characteristic mapping to a service characteristic | DSL::test_evaluate.py::test_characteristic_mapping_and_absent_source_omitted; C::evaluation_per_site_multiplicity; U::test_rules.py::test_evaluation_matches_stamps_the_version_and_expands_per_site | PASS |
| SC · typed characteristics | Mapping to an undeclared service characteristic is rejected | DSL::test_evaluate.py::test_mapping_to_undeclared_characteristic_is_rejected; U::test_rules.py::test_mappings_must_reference_declared_characteristics | PASS |
| SC · per-site multiplicity | Per-site target expands per site | C::evaluation_per_site_multiplicity; DSL::test_evaluate.py::test_per_site_target_expands_per_site_in_sample_order | PASS |
| SC · link to product catalog | Role mismatch is rejected | C::role_mismatch__rejected_400; U::test_rules.py::test_role_mismatch_is_rejected | PASS |
| SC · link to product catalog | Matching links are accepted | U::test_rules.py::test_matching_links_are_accepted_and_unlinked_targets_are_recorded | PASS |
| SC · service-designer role | Caller without the role is forbidden | C::authorization__caller_without_role_forbidden_403; U::test_api_router.py::test_a_denied_caller_is_forbidden_on_every_mutation_and_nothing_changes | PASS |
| SC · service-designer role | Unauthenticated caller | C::authorization__missing_token_401; U::test_api_router.py::test_unauthenticated_callers_get_a_tmf_401 | PASS |
| SC · service-designer role | Service designer is authorized | C::authorization__service_designer_authorized_201; U::test_api_router.py::test_service_designer_is_authorized_and_the_decision_names_the_action | PASS |
| SC · service-designer role | Any authenticated caller can read | C::authorization__any_authenticated_caller_can_read; U::test_api_router.py::test_any_authenticated_caller_can_read_without_a_policy_call | PASS |
| SC · duplicate creation | Re-submission with the same key | C::idempotency__same_key_returns_original_result; U::test_api_specs.py::test_resubmission_with_the_same_key_returns_the_original_result; CT::test_ct7_concurrent_replay_returns_the_original_body | PASS |
| SC · duplicate creation | Different keys create separate resources | C::idempotency__different_keys_create_separate; U::test_api_specs.py::test_different_keys_create_separate_resources | PASS |

### fulfillment-patterns

| Req | Scenario | Test(s) | Result |
|---|---|---|---|
| FP · data-defined templates | Compose and store a pattern | U::test_patterns.py::test_compose_and_store_a_pattern; U::test_api_patterns.py::test_create_returns_201_with_identity_etag_and_references | PASS |
| FP · data-defined templates | Pattern references an unknown target | C::unknown_system__rejected_400_naming; DSL::test_validate.py::test_references; U::test_patterns.py::test_unknown_system_is_rejected | PASS |
| FP · data-defined templates | Dependency on an unknown step is rejected | DSL::test_validate.py::test_references; U::test_patterns.py::test_invalid_pattern_reports_phase_ordered_errors_and_stores_nothing | PASS |
| FP · data-defined templates | Cyclic dependencies are rejected | C::broken_pattern__phase_ordered_errors; DSL::test_validate.py::test_cycles_are_named; U::test_api_patterns.py::test_cycle_error_names_the_cycle_path | PASS |
| FP · data-defined templates | Duplicate step ids are rejected | DSL::test_validate.py::test_duplicate_step_ids_named_once | PASS |
| FP · retry/timeout/PONR | Step without retry policy fails validation | C::broken_pattern__phase_ordered_errors (MissingRetryPolicy); DSL::test_validate.py::test_step_without_retry_policy_or_timeout | PASS |
| FP · retry/timeout/PONR | Step without timeout fails validation | DSL::test_validate.py::test_step_without_retry_policy_or_timeout | PASS |
| FP · retry/timeout/PONR | Jeopardy interval must be shorter than the timeout | DSL::test_validate.py::test_jeopardy_interval_must_be_shorter_than_the_timeout | PASS |
| FP · retry/timeout/PONR | PONR flag is visible on the step | DSL::test_validate.py::test_ponr_flag_is_visible_on_the_step; U::test_api_patterns.py::test_get_returns_steps_with_compensation_and_an_etag | PASS |
| FP · lifecycle with dry run | Publish requires a successful dry run | C::publish_without_dry_run__409_dry_run_required; U::test_patterns.py::test_publish_requires_a_successful_dry_run | PASS |
| FP · lifecycle with dry run | Edit invalidates a prior dry run | C::edit_invalidates_dry_run__409; U::test_patterns.py::test_edit_invalidates_a_prior_dry_run | PASS |
| FP · lifecycle with dry run | Valid progression to published | C::valid_progression__draft_test_published; U::test_patterns.py::test_valid_progression_through_the_lifecycle | PASS |
| FP · lifecycle with dry run | Invalid transition is rejected | C::pattern_invalid_transition__409; U::test_patterns.py::test_invalid_transitions_are_409_and_publish_nothing | PASS |
| FP · lifecycle with dry run | Dry run returns a plan preview with no side effects | C::dry_run__preview_no_side_effects; SEC::test_b_dry_run_writes_no_outbox_row_and_publishes_no_event | PASS |
| FP · versioned/immutable once referenced | Editing a referenced published version is rejected | C::editing_referenced_published__rejected_409; U::test_patterns.py::test_editing_a_referenced_published_version_is_rejected | PASS |
| FP · versioned/immutable once referenced | In-flight plans keep their pattern version | U::test_patterns.py::test_new_version_leaves_the_old_one_intact_and_identity_is_stable; C::new_pattern_version__old_intact (v1 stays readable by id) | PASS |
| FP · versioned/immutable once referenced | New version leaves the old one intact | C::new_pattern_version__old_intact; U::test_patterns.py::test_new_version_leaves_the_old_one_intact_and_identity_is_stable | PASS |
| FP · versioned/immutable once referenced | Retiring a referenced version is rejected | C::retiring_referenced_pattern__rejected_409; U::test_patterns.py::test_retiring_a_referenced_version_is_rejected | PASS |
| FP · versioned/immutable once referenced | Pattern version identity is stable for plan building | U::test_patterns.py::test_new_version_leaves_the_old_one_intact_and_identity_is_stable; C::new_pattern_version__old_intact | PASS |
| FP · only published referenced | Referencing a draft pattern is rejected | C::attach_draft_pattern__rejected_400; U::test_specs.py::test_attach_rejections | PASS |
| FP · only published referenced | Referencing a published pattern succeeds | C::attach_published_pattern__fulfillable_true; U::test_specs.py::test_attaching_a_published_pattern_makes_the_specification_fulfillable | PASS |
| FP · published as events | Publication publishes an event | C::publication__publishes_event; U::test_events.py::test_publication_publishes_one_pattern_event_and_rejections_publish_nothing | PASS |
| FP · published as events | Rejected publication publishes nothing | C::rejected_publication__publishes_nothing; U::test_events.py::test_publication_publishes_one_pattern_event_and_rejections_publish_nothing | PASS |
| FP · published as events | A dry run publishes nothing | C::dry_run__preview_no_side_effects (published_envelopes == []); SEC::test_b_dry_run_writes_no_outbox_row_and_publishes_no_event | PASS |
| FP · step kinds carry fields | Call step without an operation is rejected | DSL::test_validate.py::test_each_kind_requires_its_fields; DSL::test_validate.py::test_call_and_timer_field_errors | PASS |
| FP · step kinds carry fields | Timer step with an invalid duration is rejected | DSL::test_validate.py::test_call_and_timer_field_errors | PASS |
| FP · step kinds carry fields | Each step kind can be stored | DSL::test_validate.py::test_each_step_kind_can_be_stored | PASS |
| FP · step kinds carry fields | Approval without an approver role is rejected | DSL::test_validate.py::test_each_kind_requires_its_fields | PASS |
| FP · compensation | Compensation for a call step is stored | DSL::test_validate.py::test_compensation_for_a_call_step_is_stored | PASS |
| FP · compensation | Compensation on a PONR step is rejected | DSL::test_validate.py::test_compensation_on_ponr_is_rejected | PASS |
| FP · compensation | Compensation of an unknown step is rejected | DSL::test_validate.py::test_compensation_target_rules | PASS |
| FP · dry run previews plan | Dry run expands fan-out per site | C::dry_run_fan_out__one_item_per_site; DSL::test_expand.py::test_dry_run_expands_fan_out_per_site_with_same_predecessors | PASS |
| FP · dry run previews plan | Preview marks PONR and timers | DSL::test_expand.py::test_preview_marks_ponr_timers_and_jeopardy | PASS |
| FP · dry run previews plan | Dry run has no side effects | SEC::test_b_dry_run_writes_no_outbox_row_and_publishes_no_event; C::dry_run__preview_no_side_effects | PASS |
| FP · dry run previews plan | Invalid sample is rejected | C::dry_run_invalid_sample__400_nothing_recorded; DSL::test_expand.py::test_invalid_sample_is_rejected | PASS |
| FP · dry run previews plan | Successful dry run enables publication | C::valid_progression__draft_test_published; U::test_patterns.py::test_successful_dry_run_enables_publication_and_publishes_one_event | PASS |
| FP · service-designer role | Caller without the role is forbidden | C::authorization__caller_without_role_forbidden_403; U::test_api_router.py::test_a_denied_caller_is_forbidden_on_every_mutation_and_nothing_changes | PASS |
| FP · service-designer role | Unauthenticated dry run | C::authorization__missing_token_401 (dry-run leg); U::test_api_router.py::test_unauthenticated_dry_run_is_rejected | PASS |
| FP · service-designer role | Service designer is authorized | C::authorization__service_designer_authorized_201; U::test_api_patterns.py::test_create_returns_201_with_identity_etag_and_references | PASS |
| FP · duplicate pattern creation | Re-submission with the same key | C::idempotency__pattern_same_key; U::test_api_patterns.py::test_resubmission_with_the_same_key_returns_the_original_result | PASS |
| FP · duplicate pattern creation | Different keys create separate versions | C::idempotency__pattern_same_key (second key → version 2); U::test_api_patterns.py::test_different_keys_create_separate_versions | PASS |

**Coverage of the matrix:** 44/44 service-catalog scenarios and 42/42 fulfillment-patterns
scenarios map to at least one passing test. The only leg not exercisable locally is the
event-hub **listener delivery** for "A registered listener receives the event" — the
service-catalog publish leg is tested, and the hub delivery leg is event-hub's
responsibility, verified end-to-end by task 7.7 (deploy-gated).

## Concurrency (CT-1…CT-7, tasks 7.3/7.4)

| ID | Test | Result |
|---|---|---|
| CT-1 | CT::test_ct1_two_activations_exactly_one_active_and_events_once (+ mutation check test_ct1_mutation_check_removing_the_head_write_breaks_the_invariant) | PASS |
| CT-2 | CT::test_ct2_activation_and_retirement_exactly_one_succeeds | PASS |
| CT-3 | CT::test_ct3_attach_and_retire_exactly_one_succeeds | PASS |
| CT-4 | CT::test_ct4_concurrent_pattern_creations_get_distinct_versions; CT::test_ct4_concurrent_spec_creations_get_distinct_versions | PASS |
| CT-5 | CT::test_ct5_publish_racing_a_content_edit_is_refused | PASS |
| CT-6 | CT::test_ct6_conflict_on_every_attempt_is_503_with_no_outbox_row | PASS |
| CT-7 | CT::test_ct7_concurrent_replay_returns_the_original_body; CT::test_ct7_concurrent_replay_over_budget_is_503_command_in_progress | PASS |

The CT-1 mutation check confirms the test is sensitive to the guard: with the rule-head
write suppressed, the same interleaving yields two active rules (the invariant is
violated), so the CT-1 assertions would fail without the guard write.

## DSL / event contract (task 7.2)

| Test | Result |
|---|---|
| D::test_dsl_model_schema_covers_the_openapi_step_contract | PASS |
| D::test_mutation_dropping_a_step_kind_breaks_the_dsl_contract_check | PASS |
| D::test_mutation_dropping_a_required_field_breaks_the_dsl_contract_check | PASS |
| D::test_mutation_dropping_an_enum_value_breaks_the_dsl_contract_check | PASS |
| D::test_published_envelope_validates_against_the_asyncapi_contract (×3 event types) | PASS |
| D::test_mutation_dropping_an_envelope_field_breaks_validation | PASS |
| D::test_mutation_wrong_source_breaks_validation | PASS |
| D::test_event_specs_are_order_free_and_subject_is_the_version_id | PASS |

## Security (task 7.5)

| Test | Result |
|---|---|
| SEC::test_a_forwarded_bearer_never_leaks_on_upstream_failure | PASS |
| SEC::test_a_forwarded_bearer_never_leaks_through_the_real_client | PASS |
| SEC::test_a_forwarded_bearer_never_leaks_on_rule_activation_failure | PASS |
| SEC::test_b_dry_run_service_takes_only_repository_and_known_systems | PASS |
| SEC::test_b_dry_run_writes_no_outbox_row_and_publishes_no_event | PASS |
| SEC::test_c_policy_force_fail_is_never_set_in_the_stack | PASS |
| SEC::test_d_mass_assignment_is_rejected_in_every_state | PASS |
| SEC::test_d_traversal_and_non_uuid_product_spec_ids_make_no_upstream_call (×5) | PASS |
| SEC::test_e_secret_shaped_pattern_values_are_rejected_and_never_echoed (×6) | PASS |
| SEC::test_e_secret_shaped_value_under_an_innocuous_key_is_still_caught | PASS |

## Real-AWS integration (task 7.7)

`tests/integration/test_service_catalog_dev.py` — 7 checks against the **deployed
dev environment** (`Galaxy-dev-ServiceCatalog`, `Galaxy-dev-EventHub`,
`Galaxy-dev-ProductCatalog`, `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-Identity`),
marked `@pytest.mark.cloud` and run with `GALAXY_RUN_CLOUD_TESTS=1`. These prove what
moto cannot: real IAM grants, real Cedar decisions, real Cognito groups, real hub
listener delivery and the real publish binding (threat-model E1/S2/T-IAM). Secrets
(seeded users' passwords, the service-catalog M2M client secret) are read from
**Secrets Manager at run time** and never hard-coded (TM-06). Throwaway
`serviceDesigner` / `catalogManager` Cognito users are created at run time via the
Cognito admin API (no seeded user carries those groups) and deleted in teardown.

| # | Check | Test | Result |
|---|---|---|---|
| 1 | serviceDesigner creates CFS+RFS, authors a fan-out pattern, dry-runs a 3-site sample (6 preview items, fan-out expanded per site), publishes, activates the CFS, attaches the pattern (`fulfillable` true) | test_service_designer_full_flow__cfs_rfs_pattern_dryrun_publish_activate_attach | PASS |
| 2 | `catalogManager`-only and `galaxy-pm` get 403 on **every** mutation (12 mutations: spec create/patch/delete, rule create/patch/delete, pattern create/patch/delete, dry run, pattern attach/detach); reads stay 200; nothing changed | test_catalog_manager_only_and_pm_get_403_on_every_mutation | PASS |
| 3 | idempotent create through the deployed stack (real DynamoDB idempotency store): duplicate `Idempotency-Key` → original result, exactly one resource — for both specs and patterns | test_idempotent_create_through_deployed_stack | PASS |
| 4 | rule create/activate against the **real** product-catalog dev API (cross-component read, ADR-0005): product spec with `bandwidthMbps` created through product-catalog; rule v1 activated, v2 supersedes it (v1 retired, exactly one active); deterministic 3-site evaluation (CFS per-site ×3, RFS per-item ×1), identical on re-evaluation | test_rule_create_and_activate_against_real_product_catalog | PASS |
| 5 | event leg: a `component=service-catalog` hub listener receives **exactly one envelope per transition** — the spec `draft→test` transition and the rule activation that retires its predecessor (two events, one per rule version) — each with the version id as `subject`, the request's `correlationid`, and no `orderid` | test_event_leg_listener_receives_one_envelope_per_transition | PASS |
| 6 | unauthenticated 401 (TMF-shaped) on a read and on a rule creation | test_unauthenticated_call_is_tmf_401 | PASS |
| 7 | publish binding (E1/S2): the service-catalog M2M client claiming `urn:galaxy:product-catalog` → **403** on real Verified Permissions; the positive control (its own source) → 202 | test_publish_binding_service_catalog_client_claiming_other_source_is_403 | PASS |

Run: `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest
tests/integration/test_service_catalog_dev.py -q` → **7 passed** (~60 s; the event
leg's EventBridge rule activated within the probe window on this run).

One test-side fix during the run: the publish-binding positive control must carry
`data.eventId == id` (the hub's envelope-consistency rule, `InvalidEnvelope`); the
403 binding check itself passed on the first run. No production code was changed.

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| service-catalog unit + concurrency | `uv run pytest services/service-catalog/tests packages/fulfillment-dsl/tests -q` | 698 | 0 | 0 | ~9 s |
| contract (Schemathesis + explicit) | `uv run --with schemathesis pytest tests/contract -q` | 184 | 0 | 0 | ~53 s |
| security | `uv run pytest tests/security -q` | 21 | 0 | 2 (cloud) | ~36 s |
| **real-AWS integration (task 7.7)** | `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest tests/integration/test_service_catalog_dev.py -q` | **7** | 0 | 0 | ~60 s |

The contract suite is green: the prior run's single failure
(`test_service_catalog_api_conforms_to_contract[POST /decompositionEvaluation]`,
Schemathesis ST101) was defect TEST-SC-1, fixed in 0f13d31 and re-verified —
`tests/contract/test_service_catalog_contract.py` alone is 83 passed, ST101 clean.
The unit count rose from 687 to 698 because the fix added regression tests
(`test_common.py` plus cases in `test_rules.py`, `test_patterns.py` and
`packages/fulfillment-dsl/tests/test_evaluate.py`).

## Coverage

| Package | Lines % | Notes |
|---|---|---|
| `service_catalog` | **98%** (1845 stmts, 39 miss) | unit + concurrency + contract + security; every module ≥ 94% |
| `galaxy_fulfillment_dsl` | **99%** (825 stmts, 10 miss) | every module ≥ 94% |

Both changed packages are far above the 80% threshold (AGENTS.md §8.7). Coverage was
merged across the three suite groups (`--cov-append`) because the suites carry colliding
`conftest`/`fakedb` module basenames and cannot share one pytest process.

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| TEST-SC-1 — **RESOLVED** (fix 0f13d31, re-verified 17:35Z) | minor (blocked 7.1) | SC · rules / FP · dry run — malformed sample | `uv run python -c "import sys; sys.path.insert(0,'tests/contract'); from service_catalog_wsgi import call; print(call('POST','/tmf-api/serviceCatalogManagement/v5/decompositionEvaluation', json_body={'productSpecificationVersionId':'e3e70682-c209-1cac-a29f-6fbed82c07cd','sites':[{'id':[]}]}) )"` | 400 (InvalidInput/InvalidSample) naming the site — design.md:777 and the contract `Site.id` (`type: string`, pattern `^[A-Za-z0-9._-]{1,64}$`) require validation | ~~500~~ **fixed**: `parse_sites` now validates each site id is a string matching the contract pattern and raises 400 InvalidInput naming `sites[<i>].id`; `validate_evaluation_input` type-checks each id before the uniqueness `set()`. Re-test: decompositionEvaluation → 400 InvalidInput, dryRun → 400 InvalidSample, contract suite 184/184 green | `services/service-catalog/src/service_catalog/common.py` (`parse_sites`) and/or `packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/evaluate.py` (`validate_evaluation_input`) | backend-developer |
| TEST-SC-2 | minor | contract conformance (headers) | `uv run --with schemathesis pytest tests/contract/test_service_catalog_contract.py -q` (ST201 on `X-Correlation-Id`/`Idempotency-Key`) | the contract's `maxLength` on the two header parameters is either enforced or not stated | handler substitutes an over-length `X-Correlation-Id` (design rc-3, intended) and accepts an over-length `Idempotency-Key`; ST201 fires | `contracts/openapi/service-catalog.yaml` (header `maxLength`) | technical-designer |
| TEST-SC-3 | minor | dependency audit (7.6) | `npm audit` | clean or fixed | 22 findings (1 low, 18 moderate, 3 high) in `node-tar` via `@fission-ai/openspec@2.3.0` → `skills@1.9.0` → `tar@7.5.24`; the only auto-fix downgrades the AGENTS.md-pinned OpenSpec CLI (breaking); `tar@7.5.24` is the latest 7.x and the fix is in tar@8.x, outside `skills`' `^7.5.22` range | `package.json` / `package-lock.json` (dev-tool chain) | devops-engineer |

**TEST-SC-1 was the only defect that blocked a stage exit criterion** (7.1 requires
the contract suite to pass). It was fixed by `backend-developer` in commit 0f13d31
and re-verified in the 17:35Z run: both repros return 400 naming the offending site,
and the contract suite is green. TEST-SC-2 and TEST-SC-3 are recorded with
justification and do not block (ST201 is excluded with a documented rationale; the
npm findings are a justified dev-tool chain with no non-breaking fix).

Board threads: m-0139 (TEST-SC-2 → technical-designer), m-0140 (TEST-SC-1 →
backend-developer), m-0141 (TEST-SC-3 → devops-engineer).

## Agent evals

No agents are delivered in this change (design › Workflows/Integration/MCP/UI are all
N/A; the catalog is plain Lambdas). No ADK eval sets apply.

## Notes

- Task 7.7 (real-AWS integration suite) is **delivered and green** — 7/7 checks pass
  against the deployed dev environment with `GALAXY_RUN_CLOUD_TESTS=1` (see the
  "Real-AWS integration (task 7.7)" section). It is no longer deploy-gated.
- The contract suite excludes `negative_data_rejection` (ST201) for the two header
  parameters only, with the rationale documented in the test module (TEST-SC-2); all
  other Schemathesis checks run, and closed **body** payloads (T1) are pinned by explicit
  tests.
- `services/service-catalog/tests/memstore.py` was adjusted so its `attach_pattern`
  rejection messages match the real repository (naming both specifications); no
  production code was changed.