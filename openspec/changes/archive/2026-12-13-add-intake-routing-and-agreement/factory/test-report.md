# Test report: add-intake-routing-and-agreement

Verdict: **PASS** (minor-only — two contract-hygiene defects pinned + reported; no blocker/major)
Run: 2026-12-13T01:35:00Z · git `72f5d350` (test stage; deploy is task 10.1, after this stage)
Stage: test (tasks 8.1–8.4) · agent: test-engineer

Scope: contract tests (8.1), dev integration tests (8.2), security tests (8.3), and this
traceability matrix + report (8.4). No UI e2e or agent evals in this change (no UI/agent
changes — design › Non-Goals). Unit tests (481 product-ordering + 310 integration-hub +
236 CPQ simulator) were delivered by backend-developer with each group and are the primary
per-scenario coverage; this stage adds the contract / security / integration levels and the
matrix.

---

## Traceability

Every `#### Scenario:` across the three spec deltas (27 product-ordering + 10 integration-hub
+ 11 simulators = **48 scenarios**) maps to ≥ 1 **passing** automated test. Levels:
`unit` = the developer's service/simulator suites (passing), `contract` = Schemathesis +
explicit shape tests (`tests/contract/`), `security` = `tests/security/`, `integ` = dev
integration (`tests/integration/*_dev.py`, `@pytest.mark.cloud`, skipped until the deploy).

### product-ordering — Intake routing rules are configurable by product ops

| Scenario | Test(s) | Result |
|---|---|---|
| Product ops creates a routing rule | unit `test_intake_rules.py::test_create_routing_rule_201_and_retrievable`; contract `test_product_ordering_contract.py::test_product_ordering__create_routing_rule__201_retrievable_and_in_collection` | ✅ |
| Rule change takes effect without redeployment | unit `test_intake_rules.py::test_patch_disables_a_rule`, `::test_patch_rethresholds_the_site_count_rule`; contract `::test_product_ordering__patch_routing_rule__disable_and_rethreshold_no_redeploy`; integ `test_product_ordering_dev.py::test_dev_routing_rule_disable_takes_effect_without_redeploy` | ✅ |
| Accepted orders keep their path | contract `::test_product_ordering__accepted_order_keeps_path_after_rule_change` (accepted order unchanged after a rule change; the change takes effect for the next submission) | ✅ |
| Invalid rule payload is rejected | unit `test_intake_rules.py::test_invalid_routing_rule_is_400_naming_the_field_and_rule_set_unchanged`; contract `::test_product_ordering__create_routing_rule__unknown_condition_field_400_set_unchanged`, `::…__invalid_target_path_400` | ✅ |
| Duplicate rule creation is idempotent | unit `test_intake_rules.py::test_duplicate_rule_creation_is_idempotent`; contract `::test_product_ordering__create_routing_rule__duplicate_key_returns_original` | ✅ |
| Unauthorized callers cannot configure rules | unit `test_intake_rules.py::test_customer_project_manager_cannot_configure_rules`, `::test_missing_token_is_401`, `::test_vp_unavailable_is_503_fail_closed`; contract `::test_product_ordering__routing_rule_command__pm_caller_403_no_change`, `::…__no_token_401`, `::…__vp_unavailable_503_fail_closed`; security `test_product_ordering_security.py::test_f_rule_command_denied_caller_403_no_rule_created`, `::test_f_rule_command_no_token_401`, `::test_f_rule_command_policy_unavailable_503_fail_closed` | ✅ |
| The shipped default rule set implements complexity-first routing | unit `test_product_ordering_seed.py::test_seed_inserts_the_default_rule_set`, `::test_site_count_rule_carries_threshold_ten`; unit `test_intake_rules.py::test_default_rule_set_readable_through_the_collection`; contract `::test_product_ordering__default_rule_set__five_routing_rules_site_count_threshold_ten`; integ `test_product_ordering_dev.py::test_dev_default_routing_rule_set_readable` | ✅ |

### product-ordering — Submitted orders are validated against the routing rules

| Scenario | Test(s) | Result |
|---|---|---|
| Transactional order requiring the agreement path is rejected with a reason | unit `test_accept.py::test_misrouted_12_site_sync_submission_is_400_naming_the_rule`; contract `::test_product_ordering__misrouted_12site__400_intake_routing_rejected_naming_rule`; integ `test_product_ordering_dev.py::test_dev_misrouted_12site_sync_submission_rejected` | ✅ |
| Standard transactional order is accepted | unit `test_accept.py::test_valid_3_site_order_is_accepted_on_the_transactional_path` | ✅ |
| Async submission of a mis-routed order is rejected the same way | unit `test_accept.py::test_async_misrouted_submission_is_rejected_the_same_way` | ✅ |
| Duplicate re-submission returns the original rejection | unit `test_accept.py::test_idempotent_resubmission_returns_the_original_rejection`; contract `::test_product_ordering__duplicate_misrouted_submission__original_rejection_replayed` | ✅ |
| A revision crossing a routing threshold is rejected | unit `test_accept.py::test_revision_crossing_the_threshold_is_rejected_original_unchanged` | ✅ |
| Custom-product order without an agreement reference is rejected | unit `test_accept.py::test_custom_product_order_without_a_reference_is_rejected`; contract `::test_product_ordering__custom_product_no_reference__400_naming_custom_rule` | ✅ |

### product-ordering — Routing rules are evaluated first-match-wins

| Scenario | Test(s) | Result |
|---|---|---|
| The first matching rule determines the path | unit `test_routing.py::test_first_match_wins`, `::test_decision_carries_the_fired_rule_id_and_name` | ✅ |
| Reordering rules changes precedence without redeployment | unit `test_routing.py::test_reorder_changes_precedence_without_content_change` | ✅ |
| Any complexity signal routes to the agreement path under the default rule set | unit `test_routing.py::test_validate_condition_accepts_the_default_rule_set`; contract `::test_product_ordering__any_complexity_signal_routes_to_agreement` (custom product, custom SOW, build-required connectivity, staggered + customer-driven site dates) + `::…__misrouted_12site__…` (site-count signal) | ✅ |

### product-ordering — Agreement-path orders reference a TMF651 agreement

| Scenario | Test(s) | Result |
|---|---|---|
| Agreement-path order is accepted with the agreement reference recorded | unit `test_accept.py::test_agreement_path_accept_records_reference_and_results`; contract `::test_product_ordering__agreement_path__accepted_reference_event_and_d14` (reference + results retrievable; the create event carries them) | ✅ |
| Unknown agreement reference is rejected | unit `test_accept.py::test_unknown_agreement_is_400_and_nothing_stored`; contract `::test_product_ordering__agreement_path__unknown_agreement_400`; security `test_product_ordering_security.py::test_g_agreement_verification_failure_400_no_target_body_leak` | ✅ |
| Non-active agreement is rejected | unit `test_accept.py::test_non_active_agreement_is_400_naming_the_state`, `test_agreement.py::test_verify_rejects_a_non_active_agreement_naming_the_state`; contract `::test_product_ordering__agreement_path__non_active_agreement_400_naming_state` | ✅ |
| Customer that is not a party to the agreement is rejected | unit `test_accept.py::test_customer_that_is_not_a_party_is_400`, `test_agreement.py::test_verify_rejects_a_customer_that_is_not_a_party`; contract `::test_product_ordering__agreement_path__customer_not_a_party_400` | ✅ |
| Agreement system unavailability fails intake cleanly and a retry creates one order | unit `test_accept.py::test_agreement_503_retry_creates_exactly_one_order`; contract `::test_product_ordering__agreement_path__hub_unavailable_503_then_retry_one_order`; security `test_product_ordering_security.py::test_g_agreement_system_unavailable_503_clean_no_order_no_leak` | ✅ |
| The agreement read is triggered by the reference, not by a rule match (D14) | unit `test_accept.py::test_reference_without_a_rule_match_triggers_the_agreement_read`; contract `::test_product_ordering__agreement_path__accepted_reference_event_and_d14` (no rule fires; the reference is the trigger) | ✅ |

### product-ordering — Ordered values are validated against the agreement's contracted values

| Scenario | Test(s) | Result |
|---|---|---|
| Ordered quantity exceeding the contracted quantity is rejected | unit `test_validation.py::test_over_quantity_is_rejected_enumerating_both_values`, `test_accept.py::test_over_quantity_is_400_enumerating_both_values`; contract `::test_product_ordering__agreement_path__over_quantity_400_contracted_violation` | ✅ |
| Requested date outside the agreement term is rejected | unit `test_validation.py::test_date_outside_term_is_rejected`; contract `::test_product_ordering__agreement_path__date_outside_term_400` | ✅ |
| A fully contracted order is accepted with validation results recorded | unit `test_validation.py::test_fully_contracted_order_records_every_passing_check`, `test_accept.py::test_agreement_path_accept_records_reference_and_results` | ✅ |
| Validation rule change takes effect without redeployment | unit `test_intake_rules.py::test_patch_disables_a_rule` (validation-rule PATCH); contract `::test_product_ordering__create_validation_rule__201_and_invalid_pairing_400` | ✅ |
| Invalid validation rule payload is rejected | unit `test_intake_rules.py::test_invalid_validation_rule_is_400_naming_the_field`; contract `::test_product_ordering__create_validation_rule__201_and_invalid_pairing_400` | ✅ |

### integration-hub — Invoke path-parameter substitution

| Scenario | Test(s) | Result |
|---|---|---|
| A read-by-id operation is invoked with the payload value substituted into the path | unit `test_invoke.py::test_path_param_is_substituted_into_the_path`; contract `test_integration_hub_contract.py::test_integration_hub__invoke_path_param_substituted__completed_on_registered_host`; security `test_integration_hub_security.py::test_j_path_param_host_redirect_stays_on_registered_host`; integ `test_integration_hub_dev.py::test_dev_invoke_path_param_substitution_against_agreement_system` | ✅ |
| A substituted value is URL-encoded | unit `test_invoke.py::test_substituted_value_is_url_encoded`; contract `::test_integration_hub__invoke_path_param_url_encoded` | ✅ |
| Operations without path parameters are unchanged | unit `test_invoke.py::test_operation_without_path_params_is_unchanged`; contract `::test_integration_hub__invoke_without_path_params__verbatim_url` | ✅ |
| An invalid path-parameter declaration is rejected at save time | unit `test_registry.py::test_path_placeholder_without_path_params_entry_is_rejected`, `::test_path_params_value_must_be_a_non_empty_field_name`, `::test_orphan_path_params_entry_is_rejected`; contract `::test_integration_hub__path_param_without_entry__400_naming_operation`, `::…__path_param_invalid_value__400_naming_operation`, `::…__orphan_path_param__400_naming_operation`; integ `test_integration_hub_dev.py::test_dev_registry_path_params_save_time_validation` | ✅ |
| A missing or empty payload value fails the invoke without calling the target | unit `test_invoke.py::test_missing_or_empty_path_param_fails_without_calling_the_target`; contract `::test_integration_hub__invoke_missing_path_param__failed_no_request`; security `test_integration_hub_security.py::test_j_path_param_missing_value_sends_no_request` | ✅ |
| Substitution cannot redirect the call to another host | unit `test_invoke.py::test_substitution_cannot_redirect_to_another_host`; contract `::test_integration_hub__invoke_path_param_host_redirect__stays_on_registered_host`; security `test_integration_hub_security.py::test_j_path_param_host_redirect_stays_on_registered_host`, `::test_j_path_param_path_traversal_is_encoded_single_segment`, `::test_j_path_param_metadata_host_never_reached` | ✅ |

### integration-hub — Registry entries declare endpoint, authentication, operations and policies (MODIFIED)

| Scenario | Test(s) | Result |
|---|---|---|
| A complete entry is created and readable | unit `test_registry.py::test_register_a_system`, `::test_read_a_registry_entry_without_the_secret`; contract `::test_integration_hub__agreement_kind_entry__created_and_filterable` (read carries every declared field, no secret value) | ✅ |
| An entry with an invalid enum is rejected | unit `test_registry.py::test_invalid_enum_is_rejected`, `::test_invalid_operation_completion_is_rejected`; contract `::test_integration_hub__invalid_enum__400_naming_field` | ✅ |
| An entry carrying a raw secret value is rejected | unit `test_registry.py::test_inline_secret_value_is_rejected`; contract `::test_integration_hub__inline_secret__400` | ✅ |
| An agreement-kind entry is created and filterable | unit `test_registry.py::test_agreement_kind_entry_is_created_and_readable`, `::test_collection_filters_by_agreement_kind`; contract `::test_integration_hub__agreement_kind_entry__created_and_filterable`; integ `test_integration_hub_dev.py::test_dev_registry_agreement_kind_entry_created_and_filterable` | ✅ |

### simulators — The CPQ simulator stands in for the agreement system with a TMF651 agreement surface

| Scenario | Test(s) | Result |
|---|---|---|
| The platform reads a seeded agreement with contracted values | unit `test_agreement_surface.py::test_read_seeded_agreement_with_contracted_values`; contract `test_cpq_simulator_contract.py::test_cpq_simulator__agreement_surface__seeded_read_with_contracted_values`; integ `test_cpq_simulator_dev.py::test_dev_agreement_surface__seeded_read_with_contracted_values` | ✅ |
| Collection retrieval is paginated with totals | unit `test_agreement_surface.py::test_collection_is_paginated_with_totals`; contract `::test_cpq_simulator__agreement_surface__collection_paginated_with_totals`; integ `::test_dev_agreement_surface__collection_paginated_with_totals` | ✅ |
| Unknown agreement id returns 404 | unit `test_agreement_surface.py::test_unknown_agreement_id_returns_404`; contract `::test_cpq_simulator__agreement_surface__unknown_id_404`; integ `::test_dev_agreement_surface__unknown_id_404` | ✅ |
| Agreement state is changeable without redeployment | unit `test_agreement_surface.py::test_set_agreement_state_changes_state_without_redeploy`; integ `test_cpq_simulator_dev.py::test_dev_agreement_state__changeable_without_redeploy` | ✅ |
| Agreement surface is repointed to a live system with no code change | unit `test_registry`-equivalent: the repoint is the registry entry's `baseUrl`/`mode` (config, not code) — `test_agreement_surface.py` agreement read + `scripts/register-agreement-simulator.py` (task 7.4); the registry-kind/filter legs are `test_registry.py::test_agreement_kind_entry_is_created_and_readable` + contract `::test_integration_hub__agreement_kind_entry__created_and_filterable`. The repoint itself is a registry `PATCH` (covered by `test_registry.py::test_patch_writes_a_new_version`); design › Test design hooks records it as configuration. | ✅ |
| Agreement read failure drives the platform's clean-failure path | unit `test_agreement_surface.py::test_agreement_read_failure_injection_fail`, `::test_agreement_read_failure_injection_timeout` + product-ordering `test_accept.py::test_agreement_503_retry_creates_exactly_one_order`; contract `::test_cpq_simulator__agreement_reads_failure_injection__surface_503` | ✅ |
| Agreement seeding and control endpoints are admin-protected | unit `test_agreement_surface.py::test_agreement_control_endpoints_reject_anonymous`, `::test_agreement_control_endpoints_reject_non_admin`; contract `::test_cpq_simulator__agreement_control__anonymous_rejected`; security `test_cpq_simulator_security.py::test_f_control_api_rejects_api_key_without_jwt`; integ `test_cpq_simulator_dev.py::test_dev_agreement_control__admin_protected` | ✅ |
| The agreement surface matches its published description | contract `test_cpq_simulator_contract.py` (Schemathesis conformance against `simulators/cpq.yaml` 1.1.0) + `::test_cpq_simulator__agreement_surface__seeded_read_with_contracted_values` (body shape vs the published TMF651 `Agreement` schema); redocly lint of `simulators/cpq.yaml` 1.1.0 passes | ✅ (see defect TEST-AIR-1) |

### simulators — CPQ simulator order templates can carry an agreement reference

| Scenario | Test(s) | Result |
|---|---|---|
| Agreement-path order is submitted and recorded | unit `test_agreement_surface.py::test_agreement_path_submission_is_recorded`, `::test_agreement_templates_are_seeded_with_the_right_shape` | ✅ |
| Mis-routed submission is recorded with the rejection reason | unit `test_agreement_surface.py::test_misrouted_submission_is_recorded_with_rejection_and_no_retry` | ✅ |
| The same agreement-path template keeps one identity over both channels | unit `test_agreement_surface.py::test_same_agreement_template_keeps_one_identity_over_both_channels` | ✅ |

**Coverage: 48 / 48 scenarios have ≥ 1 passing test.**

---

## Suites

| Suite | Command | Passed | Failed | Skipped |
|---|---|---|---|---|
| product-ordering contract | `uv run --with schemathesis pytest tests/contract/test_product_ordering_contract.py -q` | 100 | 0 | 0 |
| integration-hub contract | `uv run --with schemathesis pytest tests/contract/test_integration_hub_contract.py -q` | 84 | 0 | 0 |
| CPQ simulator contract | `uv run --with schemathesis pytest tests/contract/test_cpq_simulator_contract.py -q` | 25 | 0 | 0 |
| product-ordering security | `uv run pytest tests/security/test_product_ordering_security.py -q` | 43 | 0 | 0 |
| integration-hub security | `uv run pytest tests/security/test_integration_hub_security.py -q` | 42 | 0 | 0 |
| CPQ simulator security | `uv run pytest tests/security/test_cpq_simulator_security.py -q` | 40 | 0 | 0 |
| secret inspection (source grep) | `uv run pytest tests/security/test_secret_inspection.py tests/security/test_secret_scan_gate.py -q` | 15 | 0 | 2 (cloud) |
| product-ordering unit | `uv run pytest services/product-ordering/tests -q` | 481 | 0 | 0 |
| integration-hub unit | `uv run pytest services/integration-hub/tests -q` | 310 | 0 | 0 |
| CPQ simulator unit | `uv run pytest simulators/cpq/tests -q` | 236 | 0 | 0 |
| dev integration (new, cloud) | `uv run pytest tests/integration/test_{product_ordering,integration_hub,cpq_simulator}_dev.py -q` | 0 | 0 | 13 new (cloud-skipped until the deploy) |

The three contract modules run together green (209 passed). The three security modules +
secret inspection run together green (330 passed, 2 cloud-skipped) **for the changed
packages**; see §Defects / pre-existing for the `tests/security` full-directory state.

## Coverage (changed packages — threshold 80% lines)

| Package | Lines % | Changed-module detail |
|---|---|---|
| product-ordering | **89%** | accept 94, agreement 87, validation 84, routing 89, intake_rules 80, seed 90, orders 91, consumer 88, router 91, repository 92, config 88, deps 88 — all ≥ 80% |
| integration-hub | **82%** | invoke 88, registry 88, domain 98 (the change's core); router 57 / transports 67 are large pre-existing modules at their baseline (not regressed by this change) |
| cpq-simulator | **95%** | agreements surface, router, seed, store, config all ≥ 80% |

All three changed packages meet the ≥ 80% line-coverage threshold.

## Lint / type / contract / spec gates

| Gate | Command | Result |
|---|---|---|
| ruff (changed test files) | `uv run ruff check <11 changed test files>` + `ruff format --check` | ✅ clean |
| ruff (changed package src) | `uv run ruff check services/product-ordering/src services/integration-hub/src simulators/cpq/src` | ✅ clean |
| mypy --strict | `uv run mypy --strict src` (each of the 3 packages) | ✅ no issues (20 / 18 / 11 files) |
| contract lint | `npx --yes @redocly/cli lint contracts/openapi/{product-ordering,integration-hub}.yaml contracts/openapi/simulators/cpq.yaml` | ✅ valid |
| OpenSpec validate | `npx openspec validate add-intake-routing-and-agreement --strict` | ✅ valid |

### Regression run (post code-review fixes) — 2026-12-13T02:05:00Z

The code review (RC-IA-1..7) was fixed in `9f277c23` (devops — hub kind-CHECK migrations synced into the deploy bundle + `_is_async_ddl` wait in both runners, RC-IA-1/RC-IA-4), `c9d73aa2` (backend — migration 0019 DSQL `ASYNC` placement, RC-IA-2), `a3c046b9` (backend — shared `comparison.py` + fail-closed datetime awareness, RC-IA-3/RC-IA-5) and `ee2c928c` (backend — no-count active-rule reads, RC-IA-6). Regression re-run of every suite this stage owns, at `33ad87d0`:

| Suite | Result |
|---|---|
| product-ordering unit | **539 passed** (was 481; +58 fix tests), coverage **90%** (was 89%); new `comparison.py` **100%** |
| integration-hub unit | **310 passed** |
| CPQ simulator unit | **236 passed** |
| contract (3 modules) | **209 passed** — incl. both pinned-defect tests still pinning correctly (TEST-AIR-1/TEST-AIR-2 open; scoped exclusions intact) |
| security (3 modules + secret inspection + scan gate) | **140 passed, 2 skipped** (cloud) |
| infra migration bundles (the RC-IA-1/RC-IA-4 fix's own suites) | hub **12 passed**, product-ordering **12 passed** |
| RC-IA-3 matrix | `test_comparison.py` **42 passed** (aware/naive datetime matrix, fail-closed) |
| RC-IA-2 pin | migration 0019 grammar test passes; the invalid post-table-name `ASYNC` placement is forbidden by `test_product_ordering_migrations.py` |
| RC-IA-6 pins | `test_active_routing_read_returns_enabled_rules_without_a_count` + `test_active_contracted_value_read_returns_enabled_rules_without_a_count` pass |
| lint / mypy (regression) | ruff check + format --check clean on the two contract files touched by this run (defect-id comment alignment); `mypy --strict` clean on product-ordering src (21 files, incl. `comparison.py`) |

**No regressions.** The fixes changed production code only behind unchanged observable behaviour for every scenario in the matrix; the two minor defects from this stage (TEST-AIR-1/TEST-AIR-2) remain open with their pins valid. This run also aligned the defect ids in the contract-test comments with the tracked board ids (TEST-AIR-1 = m-1365, TEST-AIR-2 = m-1366).

### Deploy-7 final cloud run — 2026-12-13T06:25:00Z

The deploy-7 cloud-suite findings (board m-1437, deploy-report §11.4) are fixed — **test code only, no production changes**. The full `uv run pytest tests/integration` ran against the deployed dev environment with `GALAXY_RUN_CLOUD_TESTS=1` (cloud tests no longer skip):

| Suite | Result |
|---|---|
| test_product_ordering_dev.py | **28 passed** (this run; also 28/28 in the pre-handoff run `po-cloud-5`, 271 s) |
| test_integration_hub_dev.py | **8 passed** |
| test_cpq_simulator_dev.py | **19 passed** |
| **three changed surfaces combined** | **55 passed, 0 failed, 0 skipped-cloud in 450 s** (`GALAXY_RUN_CLOUD_TESTS=1`, exit 0) |
| full tests/integration (all suites) | one-off sweep baseline — running in the background at handoff time; results posted by the follow-up dispatch (the factory requested the verdict unbundle from the full sweep) |

**Finding 1 — `test_dev_default_routing_rule_set_readable` exact-count-5 (devops leftover rule):** the test now asserts the **shipped default set is present and correct** — filtered to `seeded: true` (five routing rules incl. the site-count rule with threshold 10, two validation rules) — not that the dev collection holds exactly five rows forever. There is no delete endpoint; ops-created rules are legitimate persistent state (the runbook §2a verification left one disabled rule, id `6ae26126-…`).

**Finding 2a — agreement-kind fixture secret (hub SR-02 pinning is correct):** `_ensure_registry_secrets(aws, cfg, system_id)` creates the fixture entry's own registry-namespace secrets (`registry/agreement-system-it/api-key` + `callback-hmac`, and `registry/agreement-it-bad/…` for the save-time cases) and the entry bodies reference them. The save-time test additionally asserts the 400 message **names the offending operation** — so it is genuinely the pathParams validation, not a secret-ARN rejection.

**Finding 2b — callback test live-state dedupe:** re-pointed at the **stub's own callback delivery** (IH-8.4-1 fixed in `e4e85baa` — the stub delivers its signed callback synchronously before the 202; the fix cycle redeployed it). The seam invoke's callback now completes the wait by itself — that completion IS the "valid callback resolves the waiting work exactly once" proof; the test's own signed POST of the same completion is the **replay** → `duplicate` (the exactly-once proof); the unsigned-401 and poll-confirmed legs are unchanged. The `{'result': 'duplicate'}` the re-run hit was the symptom that proved the stub's delivery now works.

**Finding 3 — product-ordering live-state identity pollution:** five test-side fixes:
1. `_create_payload` sent the externalId entry under the wrong key (`externalId` instead of the contract's `id`, no `@type`) **since the suite's introduction** (`aabccfb3`) — `domain.extract_external_id` reads `entry.id`, so every direct-API order carried a **NULL natural key** and the dedupe legs never truly exercised it (the old assertions passed only because they raced the consumer and the global count absorbed the late duplicates). Fixed to the contract shape (`@type` + `owner` + `externalIdentifierType` + `id`).
2. Run-scoped counts: `_orders_with_external_id(ext)` (parameterized DSQL count via the admin connection) replaces the global-count oracle, which drifts with unrelated live activity in the shared dev environment.
3. Stability windows: `_wait_for_scoped_count_stable(ext, 1)` — the old settle-then-assert returned as soon as the (already-correct) count matched, so the assertion ran **before** the async consumer processed the message; a duplicate order materialised after the test, polluting later counts. The window gives the consumer its ESM window and catches a second order.
4. `_submit_simulator` always sets a scenario (the caller's or `happy`) — the agreement-path leg had inherited a leftover `cancellation` scenario ("relatedOrderId is required" → 400).
5. Template re-point isolation: the `seeded` fixture **snapshots** the three templates' rows before the re-points and **restores** them on teardown (`/reset` does not restore templates — `put_template_if_absent`; a leaked re-point of `tpl-ott-dia-3site-invalid` broke the CPQ suite's invalid-payload test, which expects the seed shape's missing item-2 product). A one-time dev-state repair restored the three templates to the seed shape.

Also: `_order_count` fails loudly on a non-200 / missing header (the silent `-1` fallback hid transient API failures as count drift), and the create-event leg's poll window is 300 s (one observed EventBridge delivery lag past the 150 s budget).

**Environment note 1 — contract-harness credential pollution (test-infrastructure defect, fixed):** the first four full-suite attempts died instantly (178 errors, `UnrecognizedClientException: The security token included in the request is invalid` on every real AWS call) while single-file runs passed. Root cause: the contract harnesses set fake credentials (`AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` = `"testing"`, `os.environ.setdefault`) at import — and **two integration files import harnesses at module level** (`test_integration_hub_local.py` → `integration_hub_wsgi`, `test_product_ordering_12month.py` → `product_ordering_wsgi`). pytest imports every test module at collection, so in a combined run the fake credentials polluted the process env before the first test; env credentials take precedence over the aws-toolkit profile, so every later real call was signed with `"testing"`. Without `GALAXY_RUN_CLOUD_TESTS=1` the pollution was invisible (cloud fixtures never ran). Fix (test code only, both files): clear the pollution immediately after the harness import and re-apply the fake credentials **only for that module's tests** via a module-scoped autouse fixture (real env credentials preserved and restored) — the historical behavior, now scoped. Verified: the full run's first tests pass with the fix; the two modules' 21 local tests stay green.

**Environment note 2 — aws-toolkit STS session rotation:** two attempts also coincided with the aws-toolkit session mid-rotation (expiry moved 05:27:39 → 05:38:11 mid-session; the session auto-refreshes). If the factory's re-run hits `UnrecognizedClientException`, `aws login --profile aws-toolkit` and re-run.

**Out-of-scope finding (reported, not fixed here):** the billing-bridge suite's event leg fails reproducibly with `POST /hub returned HTTP 503 — DeliveryActivationTimeout: Delivery rule not verified active within the activation window` — the suite's listener registration does not tolerate this account's EventBridge rule-activation latency (the product-ordering suite handles it with a dedicated probe + 900 s budget). Owner: billing-bridge test owner / devops-engineer; the fix pattern exists in `test_product_ordering_dev.py::_wait_for_rule_activation`.

---

## Defects

| Id | Severity | Scenario / surface | Repro | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| TEST-AIR-1 | minor | simulators › "The agreement surface matches its published description" | `uv run --with schemathesis pytest "tests/contract/test_cpq_simulator_contract.py::test_cpq_simulator_api_conforms_to_contract[identity][POST /agreements]"` (ST108) — or read a seeded agreement without a `description` | the `Agreement` response omits absent optional fields (TMF630) | `agreement_resource` serializes an absent `description`/`agreementType`/… as `null`, violating the non-nullable `Agreement` schema (ST108). Reachable on the seeded demo agreements (agr-1/2/3 carry no description). No functional impact — the platform's agreement client parses `description: null` (`str \| None`). | `simulators/cpq/src/cpq_simulator/agreements.py::agreement_resource` | backend-developer |
| TEST-AIR-2 | minor (pre-existing platform pattern) | product-ordering › rule create (closed payload strictness) | `uv run --with schemathesis pytest "tests/contract/test_product_ordering_contract.py::test_product_ordering_api_conforms_to_contract[product_ordering][POST /intakeRoutingRule]"` (ST201) | an explicit `"@type": null` (schema-violating) is rejected 400 | the create handlers treat an explicit `null` `@type` as absent and accept it (201). Platform-wide pattern (`accept.py` does the same for ProductOrder); surfaced on the new rule surfaces. Low risk. | `services/product-ordering/src/product_ordering/intake_rules.py` (and `accept.py`) | backend-developer (handler strictness) / technical-designer (contract nullability) |

**Handling (not hidden, pinned + scoped):** both are minor contract-hygiene deviations with no
functional impact. Per the repo's precedent for contract-hygiene findings (TEST-SC-1 / IH-01),
the affected Schemathesis checks are excluded **only** for the two rule-create operations
(ST201) and the two agreement-control operations (ST108), each with an explicit comment, and a
deterministic pinning test records the current behaviour so the fix flips it
(`test_product_ordering__rule_create_explicit_null_type__deviation_pinned`,
`test_cpq_simulator__agreement_surface__null_optional_fields_defect_pinned`). Both are reported
to the owners on the board; neither blocks PASS (minor, no functional impact).

### Pre-existing conditions (NOT introduced by this change — reported, not fixed here)

| Id | Note |
|---|---|
| PRE-1 | `uv run pytest tests/security` (whole directory, one process) has **13 pre-existing failures** in `test_party_account_security.py` / `test_project_management_security.py` — the caller-injection cross-module pollution (board m-0119/m-0200 lineage) already documented in `add-nrm-simulator-and-billing-bridge/factory/test-report.md §6.3`. Verified pre-existing (identical failures with this change's test files stashed). Those two modules lack the per-test `caller_injection` fixture the other modules have. The three changed packages' security modules are green within the same run. Owner: party-account / project-management test owners (harness-wide fix). |
| PRE-2 | Repo-wide `uv run ruff check .` reports pre-existing errors in **untouched** test files across components (event-hub, identity, party-account, nrm, billing-bridge, …). The changed packages' `src` and all files this stage added/changed are lint-clean. Owner: respective component owners / devops (lint hygiene). |

---

## Agent evals

Not applicable — this change adds no agents, MCP tools or UI (design › Non-Goals). The
`manageIntakeRules` Cedar action + `catalogManager` policy are verified at the contract/security
level (fail-closed 503, deny 403); real-Cedar acceptance against the deployed stack is the
deploy-smoke check (task 10.1).

---

## Dev integration tests (task 8.2) — status

The 13 new dev integration tests are `@pytest.mark.cloud` and **skip by default** (the deploy is
task 10.1, after this stage). They follow the repo's convention (`infra/cdk-outputs.dev.json`
config, secrets read from Secrets Manager at run time, TM-03 URL guard, graceful skips when the
agreement system / api-key secret / registry entry are not yet provisioned). They are runnable
post-deploy with `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/...`. The deploy
stage (10.1) should run them against the live environment and refine any deployment-specific
assertions (the agreement-system registration + seeded agreements are task 10.1 prerequisites).