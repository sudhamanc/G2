# Test report: refactor-shared-outbox-sweeper

Verdict: **PASS** (re-verified after base merge `3d768a93`/`04985684`;
R-1/AD-1/T-ADV-1 resolved; no open blocker or major defects; pre-existing
repository/audit findings recorded in § Pre-existing findings)
Validation receipt: `d96a55ef-f9a1-4dca-ac01-7d2b8c55c3e6:1`
Implementation digest: `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee`
Run: **2026-12-28T21:12:21Z** · git `da8bb4d4` (branch
`change/refactor-shared-outbox-sweeper`; merged base = feature commit
`1e834ea7` + main merges `3d768a93` and `04985684`; test-stage re-run changes
only this report)

Change under test: behavior-preserving internal refactor — the shared
`galaxy_common` post-commit outbox publish tail, the validated SQL-composition
helpers, and the repository SQL-safety guard. Oracle:
`openspec/changes/refactor-shared-outbox-sweeper/specs/py-common/spec.md`
(5 ADDED requirements, 16 scenarios), `design.md` §A–§J, ADR-0032/ADR-0033,
`factory/threat-model.md` (SEC-TM-1, SEC-TM-2).

**Base merge impact (re-run cause):** the coordinator committed the feature at
`1e834ea7`, then merged main into the branch (head `da8bb4d4`), bringing
`3d768a93` ("perf: speed up build, deploy and runtime") and `04985684`
(roadmap Writes). `git show 3d768a93 --stat` reviewed: 64 files — parallel
`scripts/workspace-tasks.mjs` / `tests/run_all_pytest.py`, session-scoped moto
`conftest.py` fixtures in several services, `infra/lib/constructs/galaxy-python-function.ts`,
and perf-internal changes in notifications / product-ordering accept /
integration-hub health / simulators cpq, plus test/harness updates. None of
the changed service fixtures is used by this change's suites; the delivered
test files are unchanged since `1e834ea7`. No adaptation to test files,
service conftests or production code was needed; the merged tree is green for
all touched suites and the guard reports zero violations.

Test-stage deliverables (tasks 1.5, 1.6, 1.7, 4.1–4.3, 5.1–5.3):

- `tests/repo/test_no_fstring_sql.py` — pure detector
  `find_violations(source) -> list[Violation]` + tree test + §F.3 self-tests
  (8 tests) and the SEC-TM-2 accepted-residual docstring/reply;
- `tests/integration/test_shared_outbox_tail_contract.py` — local in-process
  cross-component suite (7 tests) pinning the twelve-emitter tail contract,
  the tail → sweep recovery chain and consumer dedupe;
- `packages/py-common/tests/test_common_outbox.py` and
  `packages/py-common/tests/test_sql_composition.py` — tasks 1.5/1.6 (§C.1
  12-case error matrix, §C.3 relocations, §C.2 helper matrix) — unchanged and
  re-run green;
- this `factory/test-report.md`;
- task 4.3's scratch file under `services/*/src` was created, observed to
  fail the guard, then removed from the checkout (see Operational evidence);
- **AD-1 docs update (log entry 51, tech-writer run
  `6cc9c1d3-8002-43df-98e6-f2d7b1d31d54`):** `packages/py-common/README.md`
  and `docs/demo/refactor-shared-outbox-sweeper.md` describe
  `tests/repo/test_no_fstring_sql.py` (8 tests) and
  `tests/integration/test_shared_outbox_tail_contract.py` (7 tests) as
  delivered (no "pending" wording); README examples (3) and demo offline
  Python snippets (2) execute under `uv run python`. Docs only; no code or
  test file changed.

No production code or service conftest was edited by the test engineer. On the
merged base the implementation digest was verified before and after the final
re-run suite: `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee`,
identical on both sides; the validation receipt is
`d96a55ef-f9a1-4dca-ac01-7d2b8c55c3e6:1` before and after.

Board actions this stage: all forwarded review-request threads acked
(`m-1779` was already acked; `m-3037`, `m-3043`, `m-3044`, `m-3048`, `m-3054`,
`m-3063`, `m-3069`, `m-3071`, `m-3072`, `m-3076`, `m-3084`, `m-3088`,
`m-3110`, `m-3143`, `m-3145`, `m-3157`, `m-3158`, `m-3159`, `m-3167`,
`m-3172`, `m-3180`, `m-3186`, `m-3187`, `m-3190`, `m-3194`, `m-3377`,
`m-3395`, `m-3398`, `m-3402`, `m-3416`, `m-3469`); reply `m-3545` in
`m-1585` with the accepted-residual text (task 4.2c); review-request
`m-3615` to `code-reviewer`; review-request `m-3614` to `security-reviewer`;
advisory red-flag `m-3616` (correction `m-3624`) to `tech-writer` for
T-ADV-1. T-ADV-1 was fixed by `tech-writer` in `packages/py-common/README.md`
(log entry 47, board reply `m-3649`); the fix was re-verified and thread
`m-3616` was verified and closed by the raiser (`test-engineer`). AD-1 was
fixed by `tech-writer` (entry 51, `m-3683`/`m-3704`); R-1 (`m-3684`) was
resolved by `backend-developer` with retro red→green evidence (entry 52,
`m-3714`), and this report records the corrected evidence and re-verification.

---

## Traceability

### Spec delta — `specs/py-common/spec.md` (5 requirements, 16 scenarios)

Every scenario has at least one named passing automated test; every suite run
recorded below is green for the touched packages.

| # | Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|---|
| 1 | py-common | Committed events are published after commit and marked only on success | Committed events publish in write order after commit | `packages/py-common/tests/test_common_outbox.py::test_publish_publishes_and_marks_rows_in_write_order`; `services/service-catalog/tests/test_service_catalog_events.py::test_the_outbox_row_is_written_inside_the_state_change_transaction`; `services/service-catalog/tests/test_service_catalog_events.py::test_occ_retry_publishes_only_the_committed_attempts_row` | PASS |
| 2 | py-common | Committed events are published after commit and marked only on success | Record is marked published only after a successful publish | `test_common_outbox.py::test_publish_publishes_and_marks_rows_in_write_order`; `services/model-registry/tests/test_events.py::test_publish_success_marks_the_row`; `services/service-ordering/tests/test_events.py::test_publish_rows_publishes_and_marks` | PASS |
| 3 | py-common | Committed events are published after commit and marked only on success | Failed publish leaves the record unpublished | `test_common_outbox.py::test_hub_publish_error_is_absorbed_and_metriced`; `services/product-ordering/tests/test_product_ordering_events.py::test_publish_failure_is_absorbed`; `services/orchestration/tests/test_events.py::test_publish_rows_absorbs_hub_publish_error`; `tests/integration/test_shared_outbox_tail_contract.py::test_shared_tail_contract__publish_failures_in_two_emitters_produce_the_same_observable_outcome` | PASS |
| 4 | py-common | Committed events are published after commit and marked only on success | Marking is conditional and idempotent | `test_common_outbox.py::test_mark_outbox_published_is_conditional` (10 registry tables); `test_common_outbox.py::test_mark_second_call_is_noop_for_published_row`; `test_common_outbox.py::test_mark_double_call_is_effect_free`; `packages/py-common/tests/test_sql_composition.py::test_golden_outbox_mark_is_byte_identical` | PASS |
| 5 | py-common | Shared-tail publish and marking failures never fail or roll back the state change | Publish failure is absorbed and the command succeeds | `services/billing-bridge/tests/test_events.py::test_publish_failure_is_absorbed` (201 unaffected); `services/service-catalog/tests/test_service_catalog_events.py::test_publish_failure_leaves_the_row_unpublished_and_the_response_unaffected`; `test_common_outbox.py::test_hub_publish_error_is_absorbed_and_metriced`; `test_shared_outbox_tail_contract.py::test_shared_tail_contract__publish_failures_in_two_emitters_produce_the_same_observable_outcome`; `services/orchestration/tests/test_events.py::test_publish_failure_warning_carries_status_and_correlation_id` | PASS |
| 6 | py-common | Shared-tail publish and marking failures never fail or roll back the state change | Unexpected publish exception is absorbed | `test_common_outbox.py::test_unexpected_publish_exception_is_absorbed_and_metriced`; `services/orchestration/tests/test_events.py::test_publish_rows_absorbs_unexpected_errors`; `services/model-registry/tests/test_events.py::test_publish_generic_error_is_absorbed`; `test_common_outbox.py::test_publish_never_raises_full_matrix` | PASS |
| 7 | py-common | Shared-tail publish and marking failures never fail or roll back the state change | Marking failure is absorbed and the record stays unpublished | `test_common_outbox.py::test_marking_failure_is_absorbed`; `services/orchestration/tests/test_events.py::test_publish_rows_absorbs_marking_failure`; `services/service-catalog/tests/test_service_catalog_events.py::test_marking_failure_is_absorbed` | PASS |
| 8 | py-common | Shared-tail publish and marking failures never fail or roll back the state change | One failing row does not block later rows | `test_common_outbox.py::test_hub_publish_error_is_absorbed_and_metriced`; `test_common_outbox.py::test_unexpected_publish_exception_is_absorbed_and_metriced`; `test_common_outbox.py::test_marking_failure_is_absorbed`; `test_common_outbox.py::test_publish_never_raises_full_matrix` | PASS |
| 9 | py-common | Shared-tail publish and marking failures never fail or roll back the state change | Missing publisher skips without a failure metric | `test_common_outbox.py::test_none_publisher_skips_without_metric`; `services/service-catalog/tests/test_service_catalog_events.py::test_none_publisher_skips_with_canonical_warning_without_failure_metric`; `services/service-catalog/tests/test_service_catalog_events.py::test_no_configured_publisher_is_not_an_error` | PASS |
| 10 | py-common | Unpublished records are recovered by the scheduled sweep | Sweep republishes a record left unpublished by a failed publish | `test_shared_outbox_tail_contract.py::test_unpublished_records_are_recovered_by_the_scheduled_sweep__sweep_republishes_a_record_left_unpublished_by_a_failed_publish`; `services/event-hub/tests/test_sweeper.py::test_unpublished_row_is_recovered` | PASS |
| 11 | py-common | Unpublished records are recovered by the scheduled sweep | Sweep ignores records already marked published | `test_shared_outbox_tail_contract.py::test_unpublished_records_are_recovered_by_the_scheduled_sweep__sweep_ignores_records_already_marked_published`; `services/event-hub/tests/test_sweeper.py::test_unpublished_row_is_recovered` (eligibility excludes published rows) | PASS |
| 12 | py-common | Unpublished records are recovered by the scheduled sweep | Publisher and sweep race keeps a single published marker | `test_shared_outbox_tail_contract.py::test_unpublished_records_are_recovered_by_the_scheduled_sweep__publisher_and_sweep_race_keeps_a_single_published_marker`; `test_common_outbox.py::test_mark_outbox_published_is_conditional`; `test_common_outbox.py::test_mark_double_call_is_effect_free` | PASS |
| 13 | py-common | Consumers apply a republished event at most once | Republished event carries the original event id | `test_shared_outbox_tail_contract.py::test_consumers_apply_a_republished_event_at_most_once__republished_event_carries_the_original_event_id`; `services/orchestration/tests/test_events.py::test_outbox_row_id_is_the_single_event_id`; `test_shared_outbox_tail_contract.py::test_consumers_apply_a_republished_event_at_most_once__sweep_republish_of_an_already_applied_event_has_no_double_effect` | PASS |
| 14 | py-common | Consumers apply a republished event at most once | Sweep republish of an already-applied event has no double effect | `test_shared_outbox_tail_contract.py::test_consumers_apply_a_republished_event_at_most_once__sweep_republish_of_an_already_applied_event_has_no_double_effect`; `services/event-hub/tests/test_demo_consumer.py::test_duplicate_event_skipped_with_no_double_effect` | PASS |
| 15 | py-common | The ten shared-tail emitters use the same publish-tail contract | Publish failures in two shared-tail emitters produce the same observable outcome | `test_shared_outbox_tail_contract.py::test_shared_tail_contract__publish_failures_in_two_emitters_produce_the_same_observable_outcome`; `services/orchestration/tests/test_events.py::test_publish_failure_warning_carries_status_and_correlation_id`; `services/model-registry/tests/test_events.py::test_hub_publish_failure_logs_status_and_emits_publish_failures_metric`; `services/service-catalog/tests/test_service_catalog_events.py::test_none_publisher_skips_with_canonical_warning_without_failure_metric` | PASS |
| 16 | py-common | The ten shared-tail emitters use the same publish-tail contract | Publish failure in orchestration emits the publish-failure count metric | `services/orchestration/tests/test_events.py::test_publish_failure_emits_publish_failures_metric`; `test_shared_outbox_tail_contract.py::test_shared_tail_contract__publish_failure_in_orchestration_emits_the_publish_failure_count_metric` | PASS |

All **16/16 scenarios** pass; no untestable scenario.

### Review focus (`tasks.md` `## Review focus`)

| # | Review-focus item | Test(s) | Result |
|---|---|---|---|
| RF-1 | A malformed or request-derived identifier reaches a composer — uppercase, leading digit, dot, quote, empty string, trailing newline (`"product_ordering_outbox\n"`) or a hostile sort term (`"1=1"`, `"created_at; DROP TABLE x"`, `"created_at DESC; --"`) — raises `ValueError` before SQL text exists without echoing the value; a real term such as `"generated_at DESC"` composes byte-identically; residual catalog reference-data/promotion and project-management rule/checklist/item/acceptance list filters keep captured statement text with bound values; a non-retention table to notifications `delete_older_than` raises `ValueError` before SQL | `packages/py-common/tests/test_sql_composition.py::test_safe_identifier_rejects`; `::test_safe_identifier_rejects_trailing_newline_sec_tm_1`; `::test_safe_identifier_message_never_echoes_value`; `::test_order_by_clause_accepts`; `::test_order_by_clause_emits_term_as_passed`; `::test_order_by_clause_rejects`; `services/project-management/tests/test_repository.py::test_paged_query_rejects_hostile_order_by_term`; `services/project-management/tests/test_assignment_domain.py::test_list_helpers_compose_captured_sql`; `services/project-management/tests/test_checklist_domain.py::test_list_helpers_compose_captured_sql`; `services/notifications/tests/test_repository.py::test_retention_rejects_non_retention_table_before_any_sql`; `::test_retention_rejects_hostile_table_without_echo_and_no_sql` | PASS |
| RF-2 | A secret-shaped outbox payload/envelope fails closed with `SecretLeakError` before any row is written, and no derived value appears in a log line (only `eventId`/`status`/`error_type` extras) | `packages/py-common/tests/test_common_outbox.py::test_write_passes_through_to_owned_writer`; `::test_tail_logs_carry_no_payload`; `packages/py-common/tests/test_common_events.py::test_secret_shaped_payload_raises_and_writes_no_row`; `::test_secret_in_orderid_extension_raises_and_writes_no_row`; `services/orchestration/tests/test_events.py::test_secret_in_event_payload_is_rejected_and_never_logged`; `::test_publish_failure_logs_carry_no_payload`; `services/service-catalog/tests/test_service_catalog_events.py::test_secret_shaped_event_data_is_refused_before_any_row_is_written` | PASS |
| RF-3 | `GALAXY_OUTBOX_TABLE` set/changed for model-registry: env-resolved table name unchanged (`outbox_table()`, import-time resolution, binding receives resolved constant); invalid value fails closed at construction | `services/model-registry/tests/test_events.py::test_outbox_table_reads_env_with_constant_default`; `::test_env_outbox_table_resolved_at_import_and_bound_to_outbox`; `::test_invalid_env_outbox_table_fails_closed_at_binding_construction` | PASS |
| RF-4 | Integration-hub appointment-notification ingress retryable `503`, committed `hub_outbox`/`hub_notification` rows and absence of `PublishFailures` metric unchanged by the SQL-only migration (ingress excluded from the spec delta) | `services/integration-hub/tests/test_notifications.py::test_publish_failure_is_503_with_rows_committed`; `::test_redelivered_notification_is_not_published_twice`; `::test_dedupe_hit_republishes_an_unpublished_row`; full integration-hub suite 374 passed | PASS |
| RF-5 | Guard boundary: statically-constant concatenation (`_SELECT_X + " WHERE id = %s"`) unflagged; accepted residual recorded; helper fail-closed `ValueError` remains runtime backstop; `delete_from`/`insert_select_if_absent` ride validated composers with hostile table/column/fragment rejection and no allow-list widening | `tests/repo/test_no_fstring_sql.py::test_guard__synthetic_negatives__leave_non_sql_and_static_forms_unflagged`; `::test_guard__synthetic_positives__flag_sql_shaped_construction`; `::test_guard__accepted_residual_classes_are_not_flagged_within_contract`; `::test_guard__docstring_records_the_accepted_residual_and_allowlist_policy`; `::test_guard__production_tree_has_no_fstring_or_concatenation_built_sql`; `packages/py-common/tests/test_sql_composition.py::test_golden_delete_older_than_is_byte_identical`; `::test_insert_select_if_absent_rejects_hostile_fold_fragment`; `::test_delete_from_rejects_terminator_and_comments`; `::test_extension_composer_messages_never_echo_rejected_identifier` | PASS |

### Design / ADR contract traceability

#### §A.2 error-semantics matrix → §C.1 cases

| §A.2 row | §C.1 case | Test |
|---|---|---|
| Publisher factory returns `None` | 4 | `test_common_outbox.py::test_none_publisher_skips_without_metric` |
| `HubPublishError` from publish | 2 | `test_common_outbox.py::test_hub_publish_error_is_absorbed_and_metriced` |
| Any other exception from publish | 3 | `test_common_outbox.py::test_unexpected_publish_exception_is_absorbed_and_metriced` |
| Publish succeeded → conditional mark in own transaction | 1, 9 | `test_common_outbox.py::test_publish_publishes_and_marks_rows_in_write_order`; `::test_provider_argument_wins_over_provider_default`; `services/model-registry/tests/test_events.py::test_publish_success_marks_the_row` |
| Marking fails (any exception) | 5 | `test_common_outbox.py::test_marking_failure_is_absorbed`; `services/orchestration/tests/test_events.py::test_publish_rows_absorbs_marking_failure` |
| `rows` empty | 7 | `test_common_outbox.py::test_empty_rows_is_noop`; `services/orchestration/tests/test_events.py::test_publish_rows_empty_is_a_no_op` |

C.1 cases 6, 8, 10, 11, 12: `test_publish_never_raises_full_matrix`,
`test_publisher_factory_resolved_per_call`, `test_publisher_factory_resolved_per_row`,
`test_binding_rejects_invalid_table_at_construction`,
`test_write_passes_through_to_owned_writer`, `test_tail_logs_carry_no_payload`
(all in `packages/py-common/tests/test_common_outbox.py`, all PASS).

#### §B composition semantics → §C.2 unit tests

`packages/py-common/tests/test_sql_composition.py`: identifier accept/reject
matrix incl. the SEC-TM-1 trailing-newline case
(`test_safe_identifier_rejects_trailing_newline_sec_tm_1`), non-echo messages
(`test_safe_identifier_message_never_echoes_value`), `column_list` /
`order_by_clause` accept/reject and as-passed emission golden
(`test_order_by_clause_emits_term_as_passed`, threat-model §5.1 pin),
`select_from` / `count_from` / `insert_into` / `update_from` shapes and
fragment `;`/`--`/`/*` rejection (`test_fragments_reject_terminator_and_comments`),
byte-shape goldens (`test_golden_select_plan_by_id_is_byte_identical`,
`test_golden_outbox_mark_is_byte_identical`,
`test_golden_outbox_insert_is_byte_identical`), composer extension goldens
and rejections (`test_delete_from_minimal_and_empty_where`,
`test_golden_delete_older_than_is_byte_identical`,
`test_insert_select_if_absent_minimal_shape`,
`test_golden_audit_fold_insert_select_if_absent_order_shape`,
`test_golden_audit_fold_insert_select_if_absent_catalog_shape`,
`test_extension_composers_reject_bad_tables`,
`test_insert_select_if_absent_rejects_bad_columns`,
`test_insert_select_if_absent_rejects_hostile_fold_fragment`,
`test_extension_composer_messages_never_echo_rejected_identifier`,
`test_new_composers_import_cleanly_and_are_curated`). All PASS.

`OutboxWriter` INSERT migration byte-identity:
`packages/py-common/tests/test_common_events.py::test_outbox_insert_text_is_byte_identical_to_legacy_form`
+ the secret fail-closed cases. PASS.

#### §C.3 relocated conditional-mark scenarios (12 call sites / 10 services)

All in `packages/py-common/tests/test_common_outbox.py`, retargeted at the
shared `mark_outbox_published`:

| §C.3 source | Test |
|---|---|
| canonical scenario, parameterized over all 10 registry tables | `test_mark_outbox_published_is_conditional` (10 params) |
| orchestration hostile row id | `test_mark_hostile_row_id_is_bound_parameter` |
| service-catalog `EVIL` row id | `test_mark_evil_row_id_is_bound_parameter` |
| service-catalog combined `test_guards` mark portion | `test_mark_combined_guard_assertion` |
| model-registry return-`None` second-call shape | `test_mark_returns_none_on_second_call` |
| inventory-sync / billing-bridge / project-management second-call / untouched-row shapes | `test_mark_second_call_is_noop_for_published_row`; `test_mark_double_call_is_effect_free`; `test_mark_leaves_other_rows_untouched`; `test_mark_where_clause_is_parameterized` |
| product-catalog single-row shape | `test_mark_product_catalog_shape` |

`service-catalog`'s `find_active_rule` portion stays in
`services/service-catalog/tests/test_guards.py::test_find_active_rule`.
All PASS.

#### §E.3 per-group byte-shape goldens (12 Phase C groups + §E.0.5 residuals)

| Group | Goldens / tests (all PASS) |
|---|---|
| 1 product-catalog | `services/product-catalog/tests/test_product_catalog_repository.py::test_select_spec_by_id_golden`, `::test_audit_select_goldens`, `::test_list_specifications_paged_sql_goldens`, `::test_list_audit_records_paged_sql_goldens`; §8.2 `test_product_catalog_reference_data.py::test_entry_columns_and_select_constants_goldens`, `::test_list_entries_paged_sql_goldens`; `test_promotions.py::test_promotion_columns_and_select_constants_goldens`, `::test_list_promotion_requests_paged_sql_goldens` |
| 2 product-ordering | `services/product-ordering/tests/test_product_ordering_repository.py::test_composed_select_constants_are_byte_identical`, `::test_composed_load_order_selects_are_byte_identical`, `::test_composed_paged_list_sql_is_byte_identical`, `::test_composed_rule_list_sql_is_byte_identical`, `::test_composed_patch_update_sql_is_byte_identical`, `::test_composed_audit_list_sql_is_byte_identical`; §8.3 `test_audit.py::test_write_reject_fold_sql_golden_is_byte_identical` |
| 3 service-ordering | `services/service-ordering/tests/test_repository.py::test_order_select_goldens_are_byte_identical`, `::test_list_service_orders_sql_goldens_are_byte_identical`, `::test_update_service_order_content_sql_golden` |
| 4 orchestration | `services/orchestration/tests/test_repository.py::test_migrated_select_statement_goldens`, `::test_paged_collection_sql_goldens` |
| 5 inventory-sync | `services/inventory-sync/tests/test_repository.py::test_golden_column_constants_render_captured_text`, `::test_golden_select_constants_match_captured_text`, `::test_golden_list_helpers_execute_captured_sql`, `::test_golden_filtered_list_sql_matches_captured_shape`, `::test_golden_sweeper_and_batch_scans_execute_captured_sql` |
| 6 billing-bridge | `services/billing-bridge/tests/test_repository.py::test_composed_select_goldens_byte_identical`, `::test_composed_paged_instruction_goldens_byte_identical`, `::test_composed_paged_state_goldens_byte_identical`, `::test_composed_paged_fallout_goldens_byte_identical` |
| 7 service-catalog | `services/service-catalog/tests/test_service_catalog_repository.py::test_migrated_select_constants_are_byte_identical`, `::test_paged_list_statements_are_byte_identical`; §8.4 `test_service_catalog_reference_data.py::test_composed_statement_select_constants_are_byte_identical`, `::test_composed_statement_list_entries_are_byte_identical`; `test_sc_promotions.py::test_composed_statement_select_constants_are_byte_identical`, `::test_composed_statement_list_promotion_requests_are_byte_identical` |
| 8 integration-hub | `services/integration-hub/tests/test_repository.py::test_composed_statement_constants_are_byte_identical`, `::test_paging_queries_are_byte_identical_to_the_captured_goldens` |
| 9 project-management | `services/project-management/tests/test_repository.py::test_paged_collections_compose_the_captured_sql_byte_identical`, `::test_paged_query_where_fragments_join_byte_identically`, `::test_paged_query_rejects_hostile_order_by_term`, `::test_insert_statements_compose_the_captured_sql_byte_identical`, `::test_update_site_fields_composes_the_captured_sql_byte_identical`, `::test_upcoming_appointments_composes_the_captured_sql_byte_identical`; §8.5 `test_assignment_domain.py::test_composed_select_constants_match_captured_sql`, `::test_list_helpers_compose_captured_sql`; `test_checklist_domain.py::test_composed_select_constants_match_captured_sql`, `::test_list_helpers_compose_captured_sql` |
| 10 party-account | `services/party-account/tests/test_repository.py::test_paged_collection_sql_goldens_unfiltered`, `::test_paged_collection_sql_goldens_filtered`, `::test_resolution_read_sql_goldens`, `::test_hostile_paged_column_is_rejected_at_composition_time`, `::test_hostile_resolution_column_is_rejected_at_composition_time` |
| 11 model-registry | `services/model-registry/tests/test_repository.py::test_list_profiles_sql_goldens_are_byte_identical`, `::test_list_bindings_sql_goldens_are_byte_identical`, `::test_list_audit_sql_goldens_are_byte_identical`, `::test_update_profile_sql_goldens_are_byte_identical`, `::test_hostile_profile_column_identifier_is_rejected_at_composition_time`, `::test_hostile_patch_fragment_is_rejected_at_composition_time` |
| 12 identity-access | `services/identity-access/tests/test_audit_entries.py::test_audit_select_constants_are_byte_identical`, `::test_list_audit_sql_goldens_are_byte_identical` |
| §8.1 py-common audit + notifications retention | `packages/py-common/tests/test_sql_composition.py::test_golden_delete_older_than_is_byte_identical`, `::test_golden_audit_fold_insert_select_if_absent_order_shape`, `::test_golden_audit_fold_insert_select_if_absent_catalog_shape`; `packages/py-common/tests/test_audit.py::test_golden_write_sql_order_shape_is_byte_identical`, `::test_golden_write_sql_catalog_shape_is_byte_identical`, `::test_golden_write_if_absent_sql_order_shape_is_byte_identical`, `::test_golden_write_if_absent_sql_catalog_shape_is_byte_identical`, `::test_write_if_absent_rejects_hostile_fold_fragment_before_any_sql`; `services/notifications/tests/test_repository.py::test_golden_delete_older_than_sql_is_byte_identical`, `::test_retention_rejects_non_retention_table_before_any_sql`, `::test_retention_rejects_hostile_table_without_echo_and_no_sql` |

#### §F guard (tasks 4.1, 4.2, 4.3)

| Contract | Test / evidence | Result |
|---|---|---|
| Pure detector + synthetic positives/negatives (§F.3) | `tests/repo/test_no_fstring_sql.py::test_guard__synthetic_positives__flag_sql_shaped_construction`, `::test_guard__synthetic_negatives__leave_non_sql_and_static_forms_unflagged`, `::test_guard__nested_plus_chain_reports_once_at_the_outermost_node`, `::test_guard__violation_names_the_line_of_the_construction` | PASS |
| SEC-TM-2 refinement (dynamic `.join` flagged; non-SQL fixed-literal joins unflagged) | `::test_guard__synthetic_positives__flag_sql_shaped_construction` (`dynamic_join_with_sql_literal`); `::test_guard__synthetic_negatives__leave_non_sql_and_static_forms_unflagged` (`non_sql_join_of_fixed_literals`, `non_sql_dynamic_join`, `dynamic_join_non_sql_fragments`) | PASS |
| Accepted-residual docstring + two-entry allow-list | `::test_guard__docstring_records_the_accepted_residual_and_allowlist_policy`; `::test_guard__allowlist_is_exactly_the_two_sanctioned_entries`; `::test_guard__accepted_residual_classes_are_not_flagged_within_contract`; board reply `m-3545` in `m-1585` | PASS |
| Tree test (zero violations, allow-list = `db.py` + `event_hub/sweeper.py`) | `::test_guard__production_tree_has_no_fstring_or_concatenation_built_sql`; `uv run pytest --collect-only -q tests/repo` collected 8 tests; `uv run pytest tests/repo -q` → 8 passed | PASS |
| Negative demonstration (task 4.3) | § Operational evidence — temporary scratch file failed naming `services/.../_guard_demo_scratch.py:2 [f-string]`; deleted; tree test green again | PASS |

#### §G convergence pins and integration-hub ingress exclusion

| Contract | Test(s) | Result |
|---|---|---|
| §G.1 orchestration gains `PublishFailures` metric | `services/orchestration/tests/test_events.py::test_publish_failure_emits_publish_failures_metric`; `::test_publish_failure_warning_carries_status_and_correlation_id`; new integration test for two emitters | PASS |
| §G.2 service-catalog sink-owned binding / `None`-publisher skip canonical | `services/service-catalog/tests/test_service_catalog_events.py::test_none_publisher_skips_with_canonical_warning_without_failure_metric`; `::test_no_configured_publisher_is_not_an_error`; `::test_deps_wire_the_real_outbox_sink_and_publisher_end_to_end`; `services/service-catalog/tests/test_service_catalog_repository.py::test_outbox_sink_publishes_through_a_sink_owned_shared_binding`; `::test_repository_has_no_outbox_mark_copy_and_no_module_level_binding` | PASS |
| §G.4 model-registry env table preserved | `services/model-registry/tests/test_events.py::test_env_outbox_table_resolved_at_import_and_bound_to_outbox`, `::test_invalid_env_outbox_table_fails_closed_at_binding_construction`; `::test_outbox_table_reads_env_with_constant_default` | PASS |
| §G.5 unified tail log content / no test asserts exact text | `packages/py-common/tests/test_common_outbox.py::test_tail_logs_carry_no_payload`; `services/orchestration/tests/test_events.py::test_publish_failure_logs_carry_no_payload` | PASS |
| Integration-hub appointment-notification ingress 503 exclusion | `services/integration-hub/tests/test_notifications.py::test_publish_failure_is_503_with_rows_committed`; `::test_redelivered_notification_is_not_published_twice`; `::test_dedupe_hit_republishes_an_unpublished_row` (integration-hub suite 374 passed) | PASS |
| Ten emitter bindings/shims | `services/product-ordering/tests/test_product_ordering_repository.py::test_outbox_binding_wires_the_product_ordering_registry_table`, `::test_publish_rows_delegates_to_the_shared_outbox_binding`; `services/orchestration/tests/test_repository.py::test_publish_tail_uses_the_shared_outbox_binding`; `services/product-catalog/tests/test_product_catalog_repository.py::test_publish_state_change_uses_the_shared_outbox_binding`; `services/service-ordering/tests/test_repository.py::test_publish_rows_delegates_to_the_shared_outbox_binding`; `services/inventory-sync/tests/test_repository.py::test_publish_rows_delegates_to_shared_outbox_binding`; `services/billing-bridge/tests/test_repository.py::test_publish_rows_resolves_publisher_per_row`; `services/model-registry/tests/test_repository.py::test_publish_tail_uses_the_shared_outbox_binding`; `services/service-catalog/tests/test_service_catalog_repository.py::test_outbox_sink_publishes_through_a_sink_owned_shared_binding`; plus service-catalog/party-account/project-management/billing-bridge emitter tests (`test_events.py`/`test_sync.py`) | PASS |

### Build TDD evidence summary

From `factory/log.md` (entries 1–52):

- **Phase A — tasks 1.1–1.4 (retro-verified red→green; `backend-developer`
  run `c4ef6212-4db3-4c65-bbf7-1172ac1416a3`, log entry 52, board `m-3684`
  reply `m-3714`, against pre-Phase-A baseline `2b922140` = `6be65d8c~1`;
  temp copy removed, no checkout source/test file changed):**
  - **1.1 validated SQL-composition helpers (`packages/py-common/src/galaxy_common/db.py`):**
    baseline `pytest <tmp>/packages/py-common/tests/test_sql_composition.py -q`
    → exit 2, `ImportError: cannot import name 'SQL_IDENTIFIER_RE' from
    'galaxy_common.db'` (helpers absent); current tree: `test_sql_composition.py`
    **116 passed**.
  - **1.2 SEC-TM-1 trailing-newline pin:** baseline `pytest ... -k
    trailing_newline -q` → exit 2, same `ImportError` for
    `test_safe_identifier_rejects_trailing_newline_sec_tm_1`; current tree:
    **1 passed**; current `db.py:350` validates identifiers with
    `SQL_IDENTIFIER_RE.fullmatch`.
  - **1.3 `OutboxWriter` INSERT migration to `insert_into`:** the byte-identity
    golden `test_outbox_insert_text_is_byte_identical_to_legacy_form` is green
    on both trees by design (the legacy f-string emits identical text — a
    preservation pin, not a migration discriminator); the distinguishing red
    is a temporary composition probe
    `test_outbox_writer_insert_is_composed_through_insert_into` asserting
    `OutboxWriter`'s INSERT delegates to `insert_into` → baseline **FAIL**
    `AssertionError: events.py does not compose OutboxWriter INSERT through
    insert_into`; current tree probe **PASS**; current `test_common_events.py`
    **14 passed** (golden **1 passed**).
  - **1.4 `galaxy_common/outbox.py` `OutboxBinding` + publish tail +
    `mark_outbox_published`:** baseline
    `pytest <tmp>/packages/py-common/tests/test_common_outbox.py -q` → exit 2,
    `ImportError: cannot import name 'outbox' from 'galaxy_common'`; current
    tree: `test_common_outbox.py` **35 passed**.
  - Current tree `uv run --no-sync pytest packages/py-common/tests -q` → **475
    passed**; the evidence run changed no checkout files (temp copy removed).
- **Phase B (tasks 2.1–2.13, entries 13–25):** every entry records TDD
  red/green on a changed test for the service group or convergence pin
  (including the orchestration `PublishFailures` pin in 2.4, model-registry
  env-table pins in 2.11 and service-catalog/sink pins in 2.12/2.13).
- **Phase C (tasks 3.1–3.12, entries 26–37):** every entry records TDD
  red/green (captured-SQL goldens plus a fail-closed composition test or
  equivalent) for its repository group.
- **Phase C re-audit (tasks 8.1–8.5, entries 40–44):** every entry records
  TDD red/green (composer extension, catalog/PM/ordering goldens, audit fold
  AST pin).
- **Test-stage tasks 4.1–4.3 / 5.1–5.3:** test code only; task 4.3 serves as
  the guard's red demonstration (scratch file failed the tree test, then
  deleted and green).
- **AD-1 docs fix (entry 51):** docs only (`packages/py-common/README.md`,
  `docs/demo/refactor-shared-outbox-sweeper.md`); no code/test change.
- **Exemption:** the only exemption is the R-1 evidence-only remediation
  (log entry 52: `changed=[]`; no code or behavior changed — retro
  verification against baseline `2b922140` in a temporary copy).

---

## Suites

All touched-package suites are green on the merged base. Commands were run in
the assigned checkout under the repository `uv` environment (Python 3.13.15).
The canonical per-process sweep is `uv run python tests/run_all_pytest.py`;
the bare root pytest `testpaths` (`services`, `packages`, `tests`) still fails
collection at baseline due to duplicate test-module basenames (see
§ Pre-existing findings, PRE-1).

| Suite | Passed | Failed | Skipped | Duration |
|---|---:|---:|---:|---|
| `packages/py-common/tests` | 475 | 0 | 0 | 9.34 s |
| `services/billing-bridge/tests` | 204 | 0 | 0 | 0.89 s |
| `services/identity-access/tests` | 138 | 0 | 0 | 0.57 s |
| `services/integration-hub/tests` | 374 | 0 | 0 | 8.35 s |
| `services/inventory-sync/tests` | 324 | 0 | 0 | 1.65 s |
| `services/model-registry/tests` | 210 | 0 | 0 | 0.94 s |
| `services/notifications/tests` | 263 | 0 | 0 | 3.58 s |
| `services/orchestration/tests` | 568 | 0 | 0 | 26.41 s |
| `services/party-account/tests` | 175 | 0 | 0 | 2.83 s |
| `services/product-catalog/tests` | 360 | 0 | 0 | 1.60 s |
| `services/product-ordering/tests` | 637 | 0 | 0 | 6.10 s |
| `services/project-management/tests` | 817 | 0 | 0 | 11.74 s |
| `services/service-catalog/tests` | 710 | 0 | 0 | 5.84 s |
| `services/service-ordering/tests` | 396 | 0 | 0 | 8.16 s |
| `tests/repo` (new guard) | 8 | 0 | 0 | 0.59 s |
| `tests/integration/test_shared_outbox_tail_contract.py` (new) | 7 | 0 | 0 | 0.52 s |
| `tests/integration` + `tests/repo` combined | 74 | 0 | 270 (cloud-marked) | 9.69 s |
| `tests/contract` | 17 | 0 | 27 (schemathesis/ephemeral skipped) | 0.77 s |
| `tests/security` (tree combined) | 575 | 19 | 13 | 56.10 s — failures are pre-existing combined-run interference/assertions (standalone security files pass; see § Pre-existing findings) |
| `tests` tree combined (`run_all_pytest.py` target) | 690 | 36 | 310 (+1 xfailed) | 101.56 s — pre-existing cross-module/DB/security issues; new repo + integration tests are within the 690 passed; see § Pre-existing findings |
| `uv run python tests/run_all_pytest.py` (per-package sweep) | all 17 service suites + py-common 475 + fulfillment-core 180 + fulfillment-dsl 166 + agent-tracing 87 + simulators (cosmos 49, cpq 241, email-capture 22, inventory 110, nrm 83, oso 49, party 46) | 2 targets: packages/api-clients (no tests ran) and `tests` target (36 pre-existing failures) | — | exit 1 only for those pre-existing targets |
| bare root `uv run pytest` | 27 skipped | 72 collection errors (pre-existing duplicate basenames; PRE-1) | — | 3.68 s |
| `npm run lint` — all 60 workspaces | 60/60 PASS | 0 | 0 | — |
| `npm run typecheck` — all 60 workspaces | 60/60 PASS | 0 | 0 | — |
| `uv run mypy --strict src` — 14 touched workspaces | 14/14 PASS | 0 | 0 | — |
| `uv run ruff check` + `ruff format --check` — 14 touched workspaces | 14/14 PASS | 0 | 0 | — |
| `npx openspec validate refactor-shared-outbox-sweeper --strict` | valid (exit 0) | 0 | 0 | — |
| `ruff check` + `ruff format --check` — declared test files | clean | 0 | 0 | — |

Warnings observed in suites (not failures): Powertools metrics
`Dimension ... has already been added` warnings and idempotency remaining-time
warnings in existing suites; no test asserts exact tail log text, and no
warning suppresses a failure.

## Coverage

Threshold: **80% line coverage** per changed package. Measured per package
with `uv run pytest <package>/tests -q --cov=<package>/src/<module> --cov-report=term`.

| Package | Lines % | Notes |
|---|---:|---|
| `galaxy_common` | 94% | 1508 statements, 94 missed; `outbox.py` and all new `db.py` symbols covered by the 12-case matrix + §C.3 relocations + §B goldens |
| `billing_bridge` | 90% | 1572 stmts, 159 missed |
| `identity_access` | 89% | 1016 stmts, 115 missed |
| `integration_hub` | 83% | 2890 stmts, 505 missed; SQL-only change, ingress unchanged |
| `inventory_sync` | 91% | 2561 stmts, 221 missed |
| `model_registry` | 91% | 1078 stmts, 92 missed |
| `notifications` | 89% | 2475 stmts, 269 missed |
| `orchestration` | 92% | 3113 stmts, 264 missed |
| `party_account` | 94% | 1196 stmts, 75 missed |
| `product_catalog` | 93% | 1819 stmts, 128 missed |
| `product_ordering` | 90% | 2898 stmts, 287 missed |
| `project_management` | 88% | 5541 stmts, 649 missed |
| `service_catalog` | 96% | 2954 stmts, 131 missed |
| `service_ordering` | 93% | 1628 stmts, 120 missed |

All 14 changed packages are **≥ 80%** lines on the merged base (minimum 83%);
no coverage regression from the pre-build baselines observed in the package
test runs.

## Operational evidence

| Area | Evidence (measured / observed) |
|---|---|
| **Guard negative demonstration (4.3, re-run after merge)** | Created temporary `services/product-ordering/src/product_ordering/_guard_demo_scratch.py` containing `return f"SELECT {columns} FROM product_order"`. `uv run pytest tests/repo -q` → **1 failed, 7 passed**; failure printed `services/product-ordering/src/product_ordering/_guard_demo_scratch.py:2 [f-string] return f"SELECT {columns} FROM product_order"` plus the remediation pointer. Cleanup: the current agent shell profile refuses `rm`/`unlink` commands (not a repo restriction), so the scratch file was moved out of the checkout to the approved temp path `/private/var/folders/2q/m9zz4csj0rs2lyfr3_09l1wc0000gn/T/opencode/guard_demo_scratch.py.outside-repo` (outside the repo; needs external removal); `git status` showed no scratch file in the repo; `uv run pytest tests/repo -q` → **8 passed** (exit 0). |
| **Failure absorption / duplicate delivery / recovery** | New integration suite (7 passed, re-run on merged base) measured: two emitters with 503 → two `PublishFailures` Count 1 records, two warning records with `eventId` + `status=503` + `correlation_id`, both rows `published_at IS NULL`; sweep after failed publish → `swept=1 republished=1 failures=0`, exactly one bus PutEvents carrying the same `id`/`data.eventId`/envelope, row marked published; sweep over already-marked row → `swept=0 republished=0`, bus empty, `published_at` unchanged; publish-ok/mark-lost race → both deliveries same event id/envelope, `_mark_count == 1`, single `published_at`; consumer redelivery → 1 processed effect, 1 duplicate skip, one dedupe claim; publisher/sweeper race → single mark, no error. |
| **Bounded retries / quarantine / recovery unchanged** | `services/event-hub/tests` **206 passed** (unchanged); existing `test_quarantine_after_5_attempts`, `test_quarantined_rows_are_excluded_from_the_next_sweep`, `test_unpublished_row_is_recovered`, `test_success_clears_existing_state` pass. The shared tail adds no retry layer and no idempotency layer; `_QUARANTINE_AFTER = 5` untouched. |
| **Invalid / unauthorized input and error paths** | Identifier validation matrix: uppercase, leading digit, dot, quote, space, `;`, `--`, empty, trailing newline (`"product_ordering_outbox\n"`), hostile `"1=1"`, `"created_at; DROP TABLE x"`, `"created_at DESC; --"` rejected fail-closed with non-echoing `ValueError` (`test_sql_composition.py`); hostile row ids (`EVIL`, `hostile`) bound as parameters (10-table parameterized mark + injection cases); notifications non-retention table rejected before any SQL; integration-hub appointment-notification ingress returns retryable `503` with committed rows (unchanged, suite 374 passed). No new endpoint or authorization surface exists. |
| **T-ADV-1 re-verification (docs fix entry 47 / m-3649)** | Only `packages/py-common/README.md` changed since the prior digest; README example text unchanged in meaning (order_by_clause expression wrapped). Re-run: `cd packages/py-common && uv run ruff format --check .` → 39 files already formatted (exit 0); `uv run ruff check .` → All checks passed! (exit 0); three README Python examples (SQL composition block 4, shim block 7, OutboxBinding tail block 8) executed under `uv run python` → 3/3 ok; `uv run pytest packages/py-common/tests -q` → 475 passed; `uv run pytest tests/repo -q` → 8 passed; `npx openspec validate refactor-shared-outbox-sweeper --strict` → valid (exit 0). |
| **AD-1 docs fix + R-1 report-correction re-verification (entry 51, m-3683/m-3704; entry 52, m-3684/m-3714; pre-merge run)** | Only the two AD-1 docs files changed (`packages/py-common/README.md`, `docs/demo/refactor-shared-outbox-sweeper.md`; docs only) and R-1 is evidence-only (`changed=[]`). README now describes guard (8 tests) and integration (7 tests) as delivered; demo offline snippets (2) and README examples (3) execute under `uv run python`. Re-run: `cd packages/py-common && uv run ruff format --check .` → 39 files already formatted (exit 0); `uv run ruff check .` → All checks passed! (exit 0); `uv run pytest packages/py-common/tests -q` → 475 passed; `uv run pytest tests/repo -q` → 8 passed; `uv run pytest tests/integration/test_shared_outbox_tail_contract.py -q` → 7 passed; `npx openspec validate refactor-shared-outbox-sweeper --strict` → valid (exit 0); baseline `2b922140` spot-checked as the pre-Phase-A commit (`git rev-parse 6be65d8c~1` = `2b9221407e9dca87981c60cffe128cfdfeab9ebe`). Superseded by the merged-base re-run below. |
| **Merged-base re-verification (task 5.1; head da8bb4d4; feature commit 1e834ea7 + main merges 3d768a93/04985684)** | Base merge impact reviewed (`git show 3d768a93 --stat`, 64 files): parallel workspace runner/run_all_pytest, session-scoped moto conftests, infra construct, notifications/product-ordering/integration-hub perf paths, simulators cpq; no fixture used by this change's suites changed and no test/ production adaptation needed. Targeted re-runs: guard 8 passed; new integration 7 passed; py-common outbox+SQL 151 passed; py-common suite 475 passed; 14/14 touched package suites green (counts in § Suites). Full sweep: bare root `uv run pytest` → 72 collection errors, pre-existing duplicate module basenames (PRE-1); canonical `uv run python tests/run_all_pytest.py` → all 17 service suites, py-common 475 and all other non-empty packages/simulators green, exit 1 only for packages/api-clients (empty target) and `tests` target 36 pre-existing failures; `tests/contract` 17 passed/27 skipped; `tests/integration`+`tests/repo` 74 passed/270 skipped; `tests/security` 575 passed/19 failed/13 skipped pre-existing; `npm run lint` 60/60 workspaces PASS; `npm run typecheck` 60/60 PASS; `uv run mypy --strict src` 14/14 touched PASS; `npx openspec validate --strict` valid (exit 0). Evidence digest before/after = `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee` (unchanged); validation receipt `d96a55ef-f9a1-4dca-ac01-7d2b8c55c3e6:1` unchanged. |
| **Phase A exit gate (1.7)** | `uv run pytest packages/py-common/tests -q` → **475 passed** (re-run on merged base); no service `src` or test file touched by the test stage — `git status` shows only this report changed by test-engineer (feature/test files clean; the only other worktree changes are pre-existing `.opencode/agents/*` sync edits and an untracked board message). |
| **Dependency audits (5.1)** | `uv run --with pip-audit pip-audit` → 1 known vulnerability `pillow 13.0.0` `CVE-2026-137940` (pre-existing, via `fpdf2` in project-management; no dependency files changed). `npm audit` → 27 vulnerabilities (1 low, 19 moderate, 5 high, 2 critical), all dev/build tooling; `npm audit --omit=dev` → 0 vulnerabilities. Recorded as pre-existing in PRE-6. |
| **Load / latency / throughput** | **Not measured / not applicable:** behavior-preserving refactor with no new network hops, no batching change (one conditional mark transaction per row preserved), no new resources or always-on compute, and no latency/throughput budget in `design.md` §NFRs (stated unchanged). No load test was required or run; this is an explicit exclusion, not missing evidence for a changed path. |
| **Live AWS checks** | Not run (`stages.deploy: false`; operator gate in `tasks.md` §7). No `tests/smoke` post-deploy evidence in this stage; deploy-gated `@pytest.mark.cloud` integration tests remain skipped (270 skipped in `tests/integration`+`tests/repo`). |
| **Agent evals / Playwright / durable workflows / contracts** | **Not applicable:** no agent, MCP, UI, workflow, envelope, event-type or contract delta (`contracts/**` untouched). `tests/contract` ran 17 passed / 27 skipped (unchanged contracts). |

## Defects

No open defects. **T-ADV-1** (minor, advisory, `tech-writer`) is **resolved**:
the over-long `order_by_clause` example in `packages/py-common/README.md` was
wrapped across three lines with the same expression and meaning by the docs
fix (log entry 47; board reply `m-3649`). Re-verified:
`cd packages/py-common && uv run ruff format --check .` → `39 files already
formatted` (exit 0); `uv run ruff check .` → `All checks passed!` (exit 0); the
SQL-composition / shim / OutboxBinding README examples executed under
`uv run python` (3/3 ok, exit 0); `uv run pytest packages/py-common/tests -q`
→ 475 passed. Thread `m-3616` verified and closed by the raiser
(`test-engineer`).

Review findings resolved this stage: **R-1** (major, code review `m-3684`) —
this report's Phase A tasks 1.1–1.4 entry now records the retro-verified
red→green evidence against baseline `2b922140` (backend-developer run
`c4ef6212`, log entry 52, `m-3714`), with the earlier non-red/green framing
removed; the only exemption is the evidence-only R-1 remediation
(`changed=[]`). **AD-1** (advisory, tech-writer, `m-3683`/`m-3704`, log entry
51) — `packages/py-common/README.md` and
`docs/demo/refactor-shared-outbox-sweeper.md` now describe the delivered
guard (8 tests) and integration suite (7 tests); docs lint and examples pass.
No blocker or major defects remain in the change; no production code defects
found. The merged-base re-run after main merges `3d768a93` / `04985684` found
no new defects and no change in delivered behavior.

### Pre-existing findings (not introduced by this change; recorded for transparency)

| Id | Area | Repro / observed | Owner |
|---|---|---|---|
| PRE-1 | Bare root `uv run pytest` collection | `uv run pytest -q` → 72 collection errors (`ImportPathMismatchError` / duplicate `test_*.py` basenames across packages); pre-existing repo-wide issue (was 76 pre-merge); canonical per-process sweep `uv run python tests/run_all_pytest.py` is used. | `devops-engineer` (test infra) |
| PRE-2 | `npm run lint` → `services/identity-access` | **Resolved by base merge `3d768a93`:** identity-access conftest/test import grouping was fixed in the merge and `npm run lint` now passes all 60 workspaces; the touched workspace also passes ruff check/format clean. | closed by merge |
| PRE-3 | Root `uv run ruff check` | 198 errors across untouched trees (`tests/stubs`, `tests/contract`, etc.) — root invocation still does not apply per-workspace isort config; canonical lint is per-workspace `npm run lint` (all 60 workspaces pass). | `devops-engineer` (lint hygiene) |
| PRE-4 | `tests` / `tests/security` combined tree | `uv run pytest tests -q` → 690 passed, 36 failed, 310 skipped, 1 xfailed; `tests/security` alone → 575 passed, 19 failed, 13 skipped. Failures are pre-existing cross-module harness interference (standalone files pass, e.g. `test_party_account_security.py` 24 passed/1 skipped, `test_model_registry_security.py` 20 passed/1 skipped), plus standalone pre-existing assertions (`test_billing_bridge_security.py::test_d_cedar_policy_text_matches_the_stack` vs infra stack, `test_secret_inspection.py::test_no_hardcoded_secrets_in_source` on untouched `scripts/`/`tests/contract/` fixtures, `tests/service_catalog` DB-backed tests needing local PostgreSQL, `tests/integration/test_reference_data_local.py` idempotency local-harness interaction). None touch this change's files; `tests/integration`+`tests/repo` run green together (74 passed/270 skipped). | respective component owners / `devops-engineer` |
| PRE-5 | Root-venv dependency gaps | Merge `3d768a93` fixed the root-venv deps for agent-tracing (87 passed) and simulators cosmos (49), oso (49), party (46), inventory (110); remaining: `packages/api-clients/tests` reports "no tests ran" (empty target). `packages/py-common/tests` and all touched suites green. | `devops-engineer` |
| PRE-6 | Dependency audits | `uv run --with pip-audit pip-audit` → 1 known vulnerability: `pillow 13.0.0` `CVE-2026-137940` (transitive via `fpdf2` in `project-management`; no dependency files changed in this worktree). `npm audit` → 27 vulnerabilities (1 low, 19 moderate, 5 high, 2 critical) all dev/build tooling; `npm audit --omit=dev` → **0 vulnerabilities**. Pre-existing baseline, no dependency delta in this change. | `devops-engineer` |

## Agent evals / UI e2e / workflows / contract lint

- **Agent evals:** not applicable — no agent, MCP tool, model profile or eval
  set changed (`proposal.md` › Impact).
- **Playwright / UI e2e:** not applicable — no UI change.
- **Durable workflows:** not applicable — no step/coordinator/durable code
  changed.
- **Contract lint / Schemathesis:** contracts untouched (`contracts/**`
  clean); `tests/contract` 17 passed / 27 skipped (schemathesis ephemeral,
  skipped by default).

## Verdict rationale

- All 5 spec-delta requirements / **16 scenarios** and all 5 review-focus items
  map to at least one named passing automated test; the new cross-component
  integration suite pins the contract across product-ordering + orchestration
  + event-hub sweeper + demo consumer (7 passed), and the new guard self-tests
  + tree test pass with zero violations (8 passed).
- All 14 touched package suites are green on the merged base (both
  independently and in the per-package sweep); coverage is **≥ 80%** on every
  changed package (`galaxy_common` 94%, touched services 83–96%);
  `mypy --strict src` clean on all 14 touched workspaces; `npm run lint` and
  `npm run typecheck` clean on all 60 workspaces;
  `npx openspec validate refactor-shared-outbox-sweeper --strict` valid;
  new/changed test files clean under `ruff check` + `ruff format --check`.
- SEC-TM-1 and SEC-TM-2 are pinned: trailing-newline rejection test, guard
  `.join` refinement, accepted-residual docstring and allow-list integrity;
  the 4.3 negative demonstration is re-run and recorded.
- R-1 (major, code review `m-3684`) is **resolved** in this report: Phase A
  tasks 1.1–1.4 record retro-verified red→green evidence against baseline
  `2b922140` (log entry 52, `m-3714`, backend-developer run `c4ef6212`; the
  byte-identity golden for 1.3 is a preservation pin, with the distinguishing
  red supplied by the composition probe), and the earlier non-red/green
  framing is removed. AD-1 (docs, entry 51, `m-3683`/`m-3704`) and T-ADV-1
  (entry 47, `m-3649`, `m-3616` closed) are resolved; pre-existing
  repository/audit findings (§ Pre-existing findings) remain recorded; no
  open blocker or major defect.
- Base merges `3d768a93` (perf) and `04985684` (roadmap Writes) into the
  coordinator feature commit `1e834ea7` (head `da8bb4d4`) did not alter
  delivered behavior: no test/fixture used by this change changed, all
  targeted suites and the guard tree re-ran green unchanged, and no service
  source or conftest was edited by the test stage. The current implementation
  digest is
  `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee`, verified
  identical before and after the re-run suite; validation receipt
  `d96a55ef-f9a1-4dca-ac01-7d2b8c55c3e6:1`. Per the verdict rules the test
  stage verdict is **PASS**.
