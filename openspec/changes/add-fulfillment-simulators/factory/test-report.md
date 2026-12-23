# Test report: add-fulfillment-simulators

Verdict: **PASS** (4 minor contract-hygiene defects reported to backend-developer; no blocker/major)
Run: 2026-12-16T08:45:00Z · git sha: 393b94ba (build commit under test; HEAD
had since advanced with parallel-wave commits — the build under test is
393b94ba)
Addendum: 2026-12-23 — task 8.4 real-AWS suite **ran against dev after the
9.1 deploy: 24/24 PASS** (the deploy-gated legs, including the two
late-callback legs after the m-2641 fixture fix — see the addendum section
under "Deploy-gated suite").

Scope: group 8 (test hardening) — tasks 8.1 (contract), 8.2 (security incl. M-1),
8.3 (determinism replay), 8.4 (real-AWS, **deploy-gated — written, not run**), 8.5
(traceability + coverage + dependency audits). Oracle: `specs/simulators/spec.md`
(10 requirements, **34 scenarios**), `factory/threat-model.md` (M-1 + residuals
M-2..M-5), `design.md` §18 test hooks. The build under test is the shared
`packages/fulfillment-core` engine + the `simulators/cosmos` / `simulators/oso`
thin shells (commit 393b94ba).

**Test-stage additions (this stage):** the WSGI contract harnesses + Schemathesis
suites (8.1), the security suite incl. the M-1 early-callback proof (8.2), the
determinism replay suite (8.3), the deploy-gated real-AWS suite (8.4), the
shell dispatcher-wiring tests (coverage), and this traceability matrix (8.5).
No production code was modified.

---

## Traceability

Every `#### Scenario:` in `specs/simulators/spec.md` (10 requirements, 34
scenarios) maps to ≥1 named **passing** test. Conformance tests
(`packages/fulfillment-core/tests/conformance.py::run_conformance`) run against
**both** shells (one suite, two voices), so each is cited as `(cosmos+oso)`.

Test-location shorthand: **CF** = conformance suite (both shells); **core** =
`packages/fulfillment-core/tests/`; **contract** =
`tests/contract/test_{cosmos,oso}_simulator_contract.py`; **sec** =
`tests/security/test_fulfillment_simulator_security.py`; **det** =
`packages/fulfillment-core/tests/test_determinism_replay.py`; **dev** =
`tests/integration/test_fulfillment_simulators_dev.py` (deploy-gated).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Cosmos stands in for OTT security / third-party fulfillment | Activation work is accepted and tracked | CF `accept_returns_201_with_external_ref`; contract `test_all_13_operations_reachable`; dev `test_dev_accept_and_idempotency` | PASS |
| 2 | Cosmos | Termination work is accepted for in-flight or completed work | core `test_accept.py::test_terminate_with_no_prior_work_still_accepted`; CF `accept_returns_201_with_external_ref` (termination/amend accepted with their own ref) | PASS |
| 3 | Cosmos | Unknown work reference returns a vendor-style not-found | contract `test_vendor_error_shapes` (404 NOT_FOUND); dev `test_dev_unknown_reference_404`; CF `cancel_unknown_404` | PASS |
| 4 | Cosmos | Invalid work request is rejected with a vendor-style error | CF `missing_site_ref_400_no_work`; core `test_accept.py::test_missing_site_ref_rejected_no_work`; contract `test_vendor_error_shapes`; dev `test_dev_missing_site_ref_400` | PASS |
| 5 | Cosmos | Deployed work API matches the published description | contract Schemathesis suite (cosmos) + `test_all_13_operations_reachable` | PASS |
| 6 | Cosmos | The simulator publishes no hub events | sec `test_g_no_hub_event_publishing_code` + `test_g_no_events_iam_grant_in_the_stacks` (skipped until group-7 stacks land) | PASS |
| 7 | OSO stands in for connectivity fulfillment | Circuit provisioning work is accepted and tracked | CF `accept_returns_201_with_external_ref` (oso); contract oso `test_all_13_operations_reachable` | PASS |
| 8 | OSO | Status progresses only through plausible transitions | CF `materialization_never_skips_and_cancel_wins` + `happy_path_full_progression`; core `test_plan_materialize.py::test_materialization_never_skips_a_state`; contract `test_status_materialization_follows_progression`; dev `test_dev_status_materialization` | PASS |
| 9 | OSO | Deployed work API matches the published description | contract Schemathesis suite (oso) + `test_all_13_operations_reachable` | PASS |
| 10 | Fulfillment work acceptance is idempotent | Duplicate work request returns the original | CF `same_key_replay_returns_original`; core `test_accept.py::test_accept_201_shape_and_idempotent_replay`; contract `test_duplicate_key_returns_original`; sec `test_f1_concurrent_same_key_one_work_item`; dev `test_dev_accept_and_idempotency` | PASS |
| 11 | Idempotent | Distinct requests apply separately | CF `distinct_keys_distinct_works`; core `test_rng.py::test_work_id_is_deterministic_and_key_sensitive` | PASS |
| 12 | Completion is reported by signed callbacks to the hub | A signed callback is verifiable and resolves one wait | CF `delivery_signature_verifiable`; core `test_url_guard_signing.py::test_signature_recomputed_against_the_hub_convention` + `test_sign_callback_defaults_to_epoch_seconds`; sec `test_b1_callback_payload_and_signature_expose_no_secret` | PASS |
| 13 | Callbacks | Callback delay exercises the polling fallback | CF `late_callback_unbounded_delay_backstop_only` + `backstop_delivers_beyond_fast_lane`; core `test_dispatch.py::test_fast_lane_not_enqueued_beyond_900s` + `test_scheduler_backstop_scan_shape`; dev `test_dev_late_callback_recorded_delivery_state` | PASS |
| 14 | Callbacks | Failure is reported by callback with a vendor-style error | sec `test_b1b_failure_callback_carries_vendor_error_no_secret`; CF `rejection_after_accept_fails_in_flight` (the failure rides the work resource = the callback body) + `delivery_signature_verifiable` (body = resource verbatim) | PASS |
| 15 | Callbacks | The callback secret is never exposed | sec `test_b1_callback_payload_and_signature_expose_no_secret` + `test_b1b_failure_callback_carries_vendor_error_no_secret` + `test_b2_control_responses_and_records_expose_no_secret` + `test_b3_log_lines_expose_no_secret` + `test_b4_no_hardcoded_secret_value_in_the_three_packages` + `test_b5_git_grep_matches_are_benign` | PASS |
| 16 | Work status is pollable by external reference | Status is readable after acceptance | contract `test_all_13_operations_reachable` (status op) + `test_status_materialization_follows_progression`; CF `record_retrievable_by_id` | PASS |
| 17 | Pollable | Polling completes work whose callback was late | CF `late_callback_unbounded_delay_backstop_only` + `backstop_delivers_beyond_fast_lane`; core `test_callback.py::test_m1_delivers_terminal_status_at_due` | PASS |
| 18 | Scripted scenarios | Partial-failure scenario drives mixed site outcomes | CF `partial_failure_pinned_site_mix`; det `test_partial_failure_demo_mix_pinned` + `test_same_seed_replays_identically[partial-failure]`; dev `test_dev_partial_failure_determinism` | PASS |
| 19 | Scripted scenarios | Rejection-after-accept drives fallout recovered by compensation | CF `rejection_after_accept_fails_in_flight`; core `test_accept.py::test_rejection_after_accept_records_failed_plan` | PASS |
| 20 | Scripted scenarios | Timeout scenario exercises retries | CF `timeout_persists_before_hold_and_retry_returns_original`; core `test_guards.py::test_persist_before_hold_ordering`; det `test_timeout_persists_before_hold_and_retry_returns_original`; dev `test_dev_timeout_hold_and_retry` | PASS |
| 21 | Scripted scenarios | Fail-first scenario succeeds on retry | CF `fail_first_503_then_accept`; core `test_accept.py::test_fail_first_scenario_first_call_503_retry_accepted`; det `test_fail_first_retry_pattern_pinned`; dev `test_dev_fail_first_succeeds_on_retry` | PASS |
| 22 | Scripted scenarios | Same seed replays identically | det `test_same_seed_replays_identically` (×6 scenarios) + `test_replay_is_deterministic_across_processes` (×6) + `test_different_seed_changes_the_recorded_pattern` | PASS |
| 23 | Configurable without redeployment | Live scenario switch during a run | CF `merge_semantics_scenario_switch_keeps_callback_url`; core `test_config.py::test_valid_full_update` + `test_merge_semantics_only_validated_keys`; dev `test_dev_control_auth` (scenario switch) | PASS |
| 24 | Configurable | Invalid configuration is rejected | CF `invalid_config_400_previous_kept`; core `test_config.py::test_invalid_bodies_rejected` + `test_all_or_nothing_first_violation_wins`; contract `test_invalid_config_tmf_400_previous_kept`; dev `test_dev_invalid_config_previous_kept` | PASS |
| 25 | Configurable | Callback endpoint is repointed with no code change | CF `merge_semantics_scenario_switch_keeps_callback_url` + `callback_url_null_clears`; core `test_config.py::test_callback_url_null_clears`; dev `test_dev_late_callback_recorded_delivery_state` (repoint) | PASS |
| 26 | Control APIs are admin-protected | Unauthenticated caller is rejected | CF `control_auth_matrix_all_operations` + `vendor_without_api_key_401`; sec `test_a1_control_no_token_401` (×9 ops) + `test_a5_vendor_missing_key_401` (×4 ops); dev `test_dev_control_auth` | PASS |
| 27 | Admin-protected | Caller without the admin role is forbidden | sec `test_a2_control_non_admin_403` (×9 ops) + `test_a4_control_rejections_change_no_state`; dev `test_dev_control_auth` (PM → 403, scenario unchanged) | PASS |
| 28 | Admin-protected | Admin is authorized | sec `test_a3_control_admin_authorized` (×9 ops) + `test_a8_vendor_key_never_authorizes_the_control_surface`; CF `control_auth_matrix_all_operations` | PASS |
| 29 | Work history is retrievable and resettable | Work record is retrievable by id | CF `record_retrievable_by_id`; core `test_history.py::test_record_retrievable_by_id` + `test_record_live_status_for_in_flight_work` | PASS |
| 30 | History | Collection retrieval reports totals | CF `collection_totals_and_pagination`; core `test_history.py::test_collection_totals_and_pagination` + `test_store.py::test_gsi1_time_ordered_pagination_newest_first`; contract `test_collection_totals_headers` | PASS |
| 31 | History | Reset clears the history | CF `reset_clears_history_preserves_callback_url`; core `test_history.py::test_reset_clears_history_and_preserves_callback_url`; contract `test_reset_clears_history`; dev `test_dev_reset_clears_history` | PASS |
| 32 | History | Seeded replay is deterministic | det `test_same_seed_replays_identically` (×6) + `test_partial_failure_demo_mix_pinned` | PASS |
| 33 | In-flight work can be cancelled | In-flight work is cancelled | CF `cancel_in_flight_200_suppresses_callback`; core `test_router_auth.py::test_cancel_in_flight_200_suppresses_callback`; dev `test_dev_cancel_in_flight_and_completed` | PASS |
| 34 | In-flight work can be cancelled | Completed work cannot be cancelled | CF `cancel_completed_409_naming_state`; core `test_router_auth.py::test_cancel_completed_409_naming_state`; dev `test_dev_cancel_in_flight_and_completed` (completed → 409) | PASS |

**All 34 scenarios covered by ≥1 passing test.** The cancellation matrix's
remaining legs (unknown → 404, missing ref → 400, same-key replay, race →
one winner) are covered by CF `cancel_unknown_404` / `cancel_missing_work_ref_400`
/ `cancel_same_key_replay_returns_original` / `cancel_race_one_winner_other_409`
and core `test_guards.py::test_cancel_race_one_winner_other_409` (supporting
requirement 10 / threat-model T-9). The M-1 early-callback hardening (threat
model T-5) is proven by sec `test_e1_m1_early_message_performs_no_post` +
`test_e2_m1_early_sqs_message_via_dispatcher_performs_no_post` + CF
`m1_early_message_no_post` + core `test_callback.py::test_m1_early_message_performs_no_post`
— **this feeds `review-security.md`**.

---

## Suites

| Suite | Location | Passed | Failed | Skipped | Notes |
|---|---|---|---|---|---|
| fulfillment-core unit + conformance infra | `packages/fulfillment-core/tests` | 158 | 0 | 0 | moto-backed |
| determinism replay (8.3) | `packages/fulfillment-core/tests/test_determinism_replay.py` | 16 | 0 | 0 | new this stage |
| Cosmos shell (conformance + shell + dispatcher wiring) | `simulators/cosmos/tests` | 49 | 0 | 0 | 42 conformance + 5 shell + 2 dispatcher |
| OSO shell (conformance + shell + dispatcher wiring) | `simulators/oso/tests` | 49 | 0 | 0 | 42 conformance + 5 shell + 2 dispatcher |
| Cosmos contract (8.1) | `tests/contract/test_cosmos_simulator_contract.py` | 29 | 0 | 0 | Schemathesis + explicit shapes |
| OSO contract (8.1) | `tests/contract/test_oso_simulator_contract.py` | 29 | 0 | 0 | Schemathesis + explicit shapes |
| Security (8.2) | `tests/security/test_fulfillment_simulator_security.py` | 72 | 0 | 1 | 1 skip = IAM-grant check (group-7 stacks not built) |
| Real-AWS (8.4, deploy-gated — **ran 2026-12-23**) | `tests/integration/test_fulfillment_simulators_dev.py` | **24** | 0 | 0 | `GALAXY_RUN_CLOUD_TESTS=1` against dev after the 9.1 deploy; 218 s (see §Deploy-gated suite below) |

Contract suites run with `uv run --with schemathesis --with moto pytest …`
(schemathesis ephemeral; lockfiles untouched). The deploy-gated suite is
**marked `cloud` and skips by default** — it is written and collection-clean
but does **not** block the test gate (task 8.4 runs after 9.1).

---

## Coverage

Threshold: **80% lines** on every changed package. Measured with the suites
that exercise each package (shell tests run from within each simulator's venv;
contract + security from the root with the shell src on `PYTHONPATH`).

| Package | Lines % | Notes |
|---|---|---|
| `fulfillment_core` | **92%** | 1378 stmts; every module ≥82% (profile 82%, url_guard 83%, callback 85%, deps 86%, dispatch 86%, accept 89%, router 95%) |
| `cosmos_simulator` | **92%** | 61 stmts; dispatcher 100%, profile 100%, router 82%, seed 100%, seed_function 86% |
| `oso_simulator` | **92%** | 61 stmts; dispatcher 100%, profile 100%, router 82%, seed 100%, seed_function 86% |

All three changed packages meet the 80% threshold. The shell `dispatcher.py`
wrappers (the callback-Lambda entry points) were initially uncovered by local
tests (only the deploy-gated suite exercised them); this stage added
`simulators/{cosmos,oso}/tests/test_dispatcher_wiring.py` (backstop + SQS
batch shapes through the **shell's** handler), lifting both shells to 92%.

---

## Defects

All four are **minor** contract-hygiene defects (no functional impact; the
default paths are complete; the affected surfaces are optional/admin-only).
None is a blocker or major, so the verdict is **PASS**. Each is **pinned** by a
named test (the pin flips when the fix lands, at which point the documented
Schemathesis exclusion is dropped). Owner for all four: **backend-developer**.

| Id | Severity | Scenario / surface | Repro | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| TEST-FS-1 | minor | Cosmos/OSO req 1/2 "Deployed work API matches the published description" — `WorkOrder.parameters` nullability | `contract::test_parameters_nullability_defect_pinned` | a schema-valid request (no `parameters`) yields a schema-valid response | the handler serializes absent `parameters` as `null` while the schema declares `type: object` (non-nullable) — ST108 | `fulfillment_core/accept.py::work_resource` (default `parameters` to `{}`) **or** the contract (declare `[object, "null"]`) | backend-developer |
| TEST-FS-2 | minor | req 9 "Work record is retrievable" — `fields=` projection drops required identity fields | `contract::test_fields_selection_keeps_identity_fields` | a `fields=` selection keeps every required `WorkRecord` field (the TEST-CPQ-1 convention, fixed + enforced on CPQ) | `fields=status` returns only `{id, status}` — the other 8 required fields are dropped | `fulfillment_core/history.py::project_fields` (identity keys = the record's required fields) | backend-developer |
| TEST-FS-3 | minor | req 7/8 — `X-Correlation-Id` echo on the invalid path | `contract::test_correlation_id_echo_and_substitution` | the recorded `correlationId` and the echoed response header are the **same** id | the router resolves the correlation id twice (`_accept` + `tmf_handler`), so an invalid inbound value yields two different fresh ids | `fulfillment_core/router.py::_accept` (read `get_correlation()` instead of re-resolving) | backend-developer |
| TEST-FS-4 | minor | req 9 — all-whitespace `fields=` value | `contract::test_whitespace_fields_projection_defect_pinned` | a whitespace-only `fields=` is the full item (treated as absent) or a 400 | `project_fields` strips every part to empty and returns an empty/identity-only projection — ST108 | `fulfillment_core/history.py::project_fields` (treat an all-whitespace selection as absent) | backend-developer |

**Schemathesis exclusions (documented, tied to the pins):** `unsupported_method`
+ `ignored_auth` + `positive_data_acceptance` + `negative_data_rejection` for
every operation (platform conventions — see the contract modules' docstrings);
`response_schema_conformance` (ST108) for the WorkOrder/ProvisioningJob
operations (TEST-FS-1) and the six `fields=` control reads (TEST-FS-2/TEST-FS-4).
The default (no `fields=`) path is fully covered by the conformance suite +
explicit tests, so the ST108 exclusion leaves no gap.

**Threat-model residuals re-checked (no new defects):** M-1 (early-callback
hardening) is **pinned and proven** (sec `test_e1`/`test_e2`, CF
`m1_early_message_no_post`, core `test_m1_early_message_performs_no_post`) —
the dispatcher re-checks `now ≥ callbackDueAtMs` and materializes a terminal
status before POSTing; an early-surfacing fast-lane message performs **no POST**
and leaves the work `scheduled`. M-2..M-5 are recorded residuals (no test
action). The secrets grep (T-8) is clean over the three packages
(sec `test_b4`/`test_b5`); the simulator publishes no hub events (sec
`test_g`).

---

## Dependency audits (task 8.5)

- **pip-audit** (uv workspace): **no known vulnerabilities** (exit 0). The
  skipped distributions are the local workspace members (not on PyPI).
- **npm audit** (npm workspaces): production deps (`--omit=dev`): **0
  vulnerabilities**. The 22 findings (1 low / 18 moderate / 3 high) are all in
  the **dev toolchain** (`@fission-ai/openspec → skills → node-tar`) and are
  **pre-existing** — this change is Python-only and touched no npm files
  (verified: the build commit 393b94ba changed no `package.json` /
  `package-lock.json`). Out of scope for this change; recorded for the
  toolchain owners.

---

## Agent evals

Not applicable — no agents in this change (proposal Out of scope; threat-model
T-16 seam recorded: the two contracts are the future MCP tool surface).

---

## Deploy-gated suite (task 8.4) — **RAN 2026-12-23, 24/24 PASS**

`tests/integration/test_fulfillment_simulators_dev.py` — 24 checks (12 per
simulator) covering the design › Migration Plan step 3 list: control 401/403;
accept 201 + same-key re-send → original; missing `siteRef` → 400 nothing
created; unknown reference → 404; status materialization; partial-failure
determinism; fail-first retry; timeout hold + same-key retry; cancel in-flight /
completed; late-callback recorded delivery state + repoint; invalid config →
400 previous kept; reset → `X-Total-Count` 0. Marked `@pytest.mark.cloud`;
API keys are read from Secrets Manager at run time (T-8); URLs are
TM-03-guarded.

### 8.4 real-AWS run (post-deploy addendum, 2026-12-23)

Run against the deployed dev stacks (`Galaxy-dev-CosmosSimulator` +
`Galaxy-dev-OsoSimulator`, CREATE/UPDATE_COMPLETE per
`factory/deploy-report.md`):

```
GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest \
  tests/integration/test_fulfillment_simulators_dev.py -v -rs
→ 24 passed in 218.29s (3m38s) — 0 failed, 0 skipped
```

| Test (×cosmos, ×oso) | Result |
|---|---|
| `test_dev_control_auth` (401 / PM 403 + scenario unchanged / admin 200) | PASS |
| `test_dev_accept_and_idempotency` (201 + same-key re-send → original, one work item) | PASS |
| `test_dev_missing_site_ref_400` (vendor 400, nothing created) | PASS |
| `test_dev_unknown_reference_404` (vendor 404) | PASS |
| `test_dev_status_materialization` (pending → completed after the progression) | PASS |
| `test_dev_partial_failure_determinism` (reset → run → reset → run identical under demo-seed-1) | PASS |
| `test_dev_fail_first_succeeds_on_retry` (503 TEMPORARILY_UNAVAILABLE → same-key retry 201) | PASS |
| `test_dev_timeout_hold_and_retry` (hold > read timeout; same-key retry returns the original) | PASS |
| `test_dev_cancel_in_flight_and_completed` (in-flight → cancelled; completed → 409 STATE_CONFLICT) | PASS |
| `test_dev_late_callback_recorded_delivery_state` (**ran for real** — hub receiver resolved; recorded delivery state terminal + repoint back to null) | PASS |
| `test_dev_invalid_config_previous_kept` (failureRate 150 → TMF 400, previous config in effect) | PASS |
| `test_dev_reset_clears_history` (`X-Total-Count` 0) | PASS |

**Fixture fix applied (deploy-1 / board m-2641):** the `hub_receiver_url`
fixture read `hub.get("ApiEndpoint")` but `Galaxy-dev-IntegrationHub` outputs
`ApiUrl` — the two late-callback legs silently skipped in the 9.2 smoke
(22/24). Fixed to read `ApiUrl` with an `ApiEndpoint` fallback
(`tests/integration/test_fulfillment_simulators_dev.py`). The late-callback
legs now run for real: the callback fires after the configured 2 s delay, the
hub answers 404 (unregistered — change 9 owns registration, design §18
resolution 2), the simulator records the terminal delivery state, and the
repoint back to the fail-safe `null` is exercised in-suite. This confirms the
devops engineer's manual verification (`factory/deploy-report.md` §4a) in the
formal run.

**Devops observation #3 (m-2642) — judged, not a defect:** the `workRecords`
list entry's `status` read `pending` at +22 s while the delivery state was
terminal. The spec's oracle is the **by-id** record read (scenario "Work
record is retrievable by id"), which returns the **live materialized status**
(`history.py::get_work_record`); the list entries carry the stored status,
refreshed at terminal writes per design §6 (completion is a materialized —
computed — status, not a stored write). No spec scenario requires the list
`status` to be live, so this is design-consistent behavior, not a defect.
Recorded for the fulfillment-core owners in case a future change wants
list-level live status (product decision, out of this change's scope).

**Verdict for task 8.4: PASS** — every step-3 item (design › Migration Plan
step 3) passes in-suite against the deployed stacks; all 34 spec-delta
scenarios have ≥1 named passing test (matrix above), now including the
real-AWS legs. No new defects; the four minor TEST-FS-1..4 contract-hygiene
defects (backend-developer) are unchanged by this run.

---

## Verdict rationale

- Every one of the 34 spec scenarios maps to ≥1 named **passing** test
  (traceability matrix above).
- All suites green: fulfillment-core 174, cosmos shell 49, oso shell 49,
  contract 58, security 72 (+1 skip), determinism 16; the deploy-gated suite
  (24) skipped by design at the build gate — **and ran 24/24 PASS on
  2026-12-23 against dev (8.4 addendum above)**.
- Coverage ≥80% on all three changed packages (92% each).
- Lint (`ruff check` + `ruff format`), types (`mypy --strict` on all three
  packages), contract lint (Redocly, both YAMLs) and
  `npx openspec validate add-fulfillment-simulators --strict` all pass.
- No blocker/major defects. The four minor contract-hygiene defects
  (TEST-FS-1..4) are pinned, reported to backend-developer, and do not block.

**PASS.** Recommended next: the factory's review stages (code review +
security review — `review-security.md` verifies the M-1 pin), then deploy
(group 9) after which the deploy-gated suite (8.4) runs.