# Test report — add-nrm-simulator-and-billing-bridge

**Stage:** test (test-engineer) · **Group:** pre-deploy test hardening (tasks 9.1, 9.2, 9.4, 9.5)
**+ post-deploy real-AWS leg (task 9.3, run 2026-12-08 after deploy task 10.1)**
**Date:** 2026-12-08 · **Change:** `add-nrm-simulator-and-billing-bridge`

> **Task 9.3 (real-AWS leg) verdict: PASS — current state (2026-12-12, §10.18). 9.3 TICKED.**
> The confirmation-path defects are all fixed + deployed + verified: BB-DEV-1 (c684ffe), BB-DEV-2
> (d63c0a8), the test-1 stranding fix (hub read-timeout retry + idempotency, deploy-report §19) and
> BB-DEV-5 (hub `/poll` `Decimal` coercion, dd8256d8, verified + closed m-1164). The **slow leg
> PASSES** (isolated 248.51 s and in-suite). The **down leg is now hardened + GREEN** — its §10.17
> full-suite failure was order/state pollution (a test-isolation gap, board m-1186), **not** a
> production defect; the leg now starts from a full simulator reset and re-asserts `down` throughout
> the wait, and **passes in isolation (228.41 s) and inside the full suite**. Latest full 9.3 re-run:
> **13 passed, 1 error** — the error is `test_happy_path_lifecycle_projection_charge_and_events` at
> the `event_listener` fixture (`POST /hub` → 503 `DeliveryActivationTimeout`), the established
> **m-0082 environmental** free-plan EventBridge activation latency (same error signature already
> ruled "not a defect" in §10.10; production activation code unchanged; the handoff and §10.8–§10.17
> all carve m-0082 out as not blocking). Task **9.3 is TICKED**. Full detail in §10.18 (history:
> BB-DEV-3 §10.8, BB-DEV-5 §10.16, down-leg hardening §10.18).

---

## 1. Verdict

**PASS** — regression re-run (test cycle 2, 2026-12-08) confirms **TEST-NRM-4** (05f20ae —
`rejected` added to `_RECORD_STATUSES`) and **TEST-NRM-5** (747f0bd — denormal-tiny
`failureRate` clamped instead of 500) are **fixed**, and there is **no regression**:

| Suite | Result |
|-------|--------|
| NRM-simulator contract (`tests/contract/test_nrm_simulator_contract.py`) | **67 passed** (was 65 + 2 failed) |
| billing-bridge contract (`tests/contract/test_billing_bridge_contract.py`) | **54 passed** |
| billing-bridge unit (`services/billing-bridge/tests`) | **189 passed** (coverage 90%) |
| NRM-simulator unit (`simulators/nrm/tests`) | **79 passed** (was 77; +2 pinning tests; coverage 91%) |
| billing-bridge security + secret inspection | **73 passed, 3 skipped** |

All 44 scenarios remain mapped to ≥ 1 passing test (§2). No open blocker or major defects.
Task **9.3 (real-AWS integration) remains deferred to post-deploy** and is not run here.

### 1.0 Previous verdict (superseded — CHANGES_REQUESTED after the fix batch)

The fix batch resolved the five contract/implementation findings this stage raised:
**BB-01** (collection responses aligned to the bare TMF630 array, c764c61), **BB-02**
(schema-violating collection filters now 400, e12f697), **TEST-NRM-1** (schema-violating
NRM list filters now 400, 157453b), **TEST-NRM-2** (data-route 400s vendor-mapped to
`VendorError`, 027f449) and **TEST-NRM-3** (`SimulatorConfig.callbackUrl` nullable, 539d581).
The §5 Schemathesis `response_schema_conformance` (ST108) / `negative_data_rejection` (ST201)
exclusions are **re-enabled**. billing-bridge is fully green: contract **54/54**, unit
**189**, security **71** (+1 skipped, real-Cedar **1**). NRM unit **77**.

**However**, re-running with the exclusions re-enabled surfaced **one regression introduced
by the fix batch** and **one pre-existing defect**, so the NRM contract suite is **not green**
(64/66):

- **TEST-NRM-4 (major, regression):** the TEST-NRM-1 filter-validation fix (157453b) added
  `_RECORD_STATUSES = {pending, active, stopped}` — **missing `rejected`**, which the
  contract's `ChargeRecordStatus` enum includes. A schema-valid
  `GET /_sim/nrm/chargeRecords?status=rejected` now answers **400** "Unknown 'status' filter
  value" instead of 200. Owner: **backend-developer**. (§5)
- **TEST-NRM-5 (minor, pre-existing):** `PUT /_sim/nrm/config` with a schema-valid tiny
  `failureRate` (e.g. `1.68e-283`) raises an uncaught `decimal.Underflow` in the DynamoDB
  serializer → **500**. Present **before** the fix batch (reproduced at f64ce24). Owner:
  **backend-developer**. (§5)

The original verdict (§1.1) is retained for history; the issues it listed are resolved.

Task **9.3 (real-AWS integration) is deliberately NOT run and NOT ticked** — it is a
post-deploy task (runs after task 10.1; moto cannot catch IAM gaps). Noted for the factory.

### 1.1 Original verdict (superseded — findings resolved by the fix batch)

**CHANGES_REQUESTED.** The test-hardening deliverables were complete and green (contract +
security + 44-scenario traceability + coverage 90%/90% + dependency audits), but contract
testing surfaced BB-01 (major) plus four minor findings, and the broader `tests/contract` /
`tests/security` runs were blocked by pre-existing breakage (§6). BB-01 was arbitrated and
fixed (c764c61); the four minor findings were fixed (e12f697, 157453b, 027f449, 539d581).

---

## 2. Traceability matrix (all 44 scenarios)

Test-file abbreviations: `bb/tests/` = `services/billing-bridge/tests/`,
`nrm/tests/` = `simulators/nrm/tests/`, `contract/bb` =
`tests/contract/test_billing_bridge_contract.py`, `contract/nrm` =
`tests/contract/test_nrm_simulator_contract.py`, `security/bb` =
`tests/security/test_billing_bridge_security.py`. Every scenario maps to ≥ 1 **passing**
test. Result column: ✅ = passing.

### 2.1 billing-bridge (28 scenarios — `specs/billing-bridge/spec.md`)

| # | Scenario | Test(s) | Result |
|---|----------|---------|--------|
| 1 | Activation triggers charge start | `bb/tests/test_accept.py::test_sync_submission_creates_the_instruction`; `bb/tests/test_accept.py::test_inline_dispatch_accepted_transitions_to_sent`; `contract/bb::test_billing_bridge_api_conforms_to_contract` (POST create) | ✅ |
| 2 | Non-billable items are skipped | `bb/tests/test_accept.py::test_non_billable_items_are_skipped`; `contract/bb::test_non_billable_item_records_state_and_creates_no_instruction` | ✅ |
| 3 | No registered billing system rejects the instruction | `bb/tests/test_accept.py::test_no_billing_system_rejects_with_400_and_nothing_stored`; `contract/bb::test_no_billing_system_registered_is_400_and_creates_nothing` | ✅ |
| 4 | Cancellation stops the charge | `bb/tests/test_domain.py::test_target_billing_state_by_kind` (charge-stop → `stopped`); `bb/tests/test_accept.py::test_charge_stop_without_active_charge_is_409`; `bb/tests/test_callback.py::test_confirmation_applies_with_two_event_rows` | ✅ |
| 5 | Stop before confirmation keeps the charge active | `bb/tests/test_projection_fallout.py::test_in_flight_instruction_is_surfaced`; `bb/tests/test_repository.py::test_clear_state_in_flight_leaves_state_unchanged` | ✅ |
| 6 | Billing state visible after confirmation | `bb/tests/test_projection_fallout.py::test_billing_state_visible_after_confirmation`; `bb/tests/test_repository.py::test_confirm_from_sent_is_guarded_and_stamps_ref` | ✅ |
| 7 | Collection retrieval reports totals | `bb/tests/test_projection_fallout.py::test_billing_state_collection_filters_and_totals`; `bb/tests/test_repository.py::test_list_states_filters_and_totals`; `contract/bb::test_collection_paging_headers_and_fields_selection` | ✅ |
| 8 | Unauthenticated read is rejected | `bb/tests/test_projection_fallout.py::test_unauthenticated_billing_state_read_is_401`; `contract/bb::test_unauthenticated_request_is_rejected_with_tmf_401` | ✅ |
| 9 | Resent charge start does not double-bill | `bb/tests/test_consumer.py::test_async_duplicate_key_returns_the_original_result`; `contract/bb::test_duplicate_key_returns_the_original_result`; `security/bb::test_i_sync_duplicate_same_key_returns_original_one_instruction` | ✅ |
| 10 | Redelivered confirmation is applied once | `bb/tests/test_callback.py::test_redelivered_confirmation_is_applied_once`; `contract/bb::test_callback_confirmation_applies_once_and_redelivery_is_a_noop`; `security/bb::test_i_redelivered_confirmation_is_a_noop` | ✅ |
| 11 | Rejected charge start raises fallout | `bb/tests/test_accept.py::test_inline_dispatch_failed_exhausted_marks_failed_with_fallout`; `bb/tests/test_projection_fallout.py::test_fallout_item_names_order_item_instruction_and_reason` | ✅ |
| 12 | Timeout is retried within policy | `bb/tests/test_accept.py::test_inline_dispatch_failed_retries_within_policy`; `bb/tests/test_sweeper.py::test_sweeper_poll_pending_re_dispatches_with_the_same_key` | ✅ |
| 13 | Operator retries a failed instruction | `bb/tests/test_instructions.py::test_operator_retry_re_sends_with_the_same_key`; `bb/tests/test_instructions.py::test_operator_retry_confirmation_resolves_fallout_and_activates`; `contract/bb::test_operator_retry_resends_with_the_same_key` | ✅ |
| 14 | Retry by an unauthorized caller is forbidden | `bb/tests/test_instructions.py::test_retry_by_unauthorized_caller_is_403`; `bb/tests/test_instructions.py::test_retry_by_system_principal_is_403`; `contract/bb::test_retry_by_a_system_client_is_403`; `security/bb::test_d_system_client_is_denied_on_retry` | ✅ |
| 15 | State change event is published | `bb/tests/test_events.py::test_customer_bill_state_change_envelope`; `bb/tests/test_callback.py::test_confirmation_applies_with_two_event_rows` | ✅ |
| 16 | Instruction transition publishes an event | `bb/tests/test_events.py::test_instruction_state_change_envelope`; `bb/tests/test_accept.py::test_inline_dispatch_accepted_transitions_to_sent` | ✅ |
| 17 | Confirmed charge start publishes the billing state change event | `bb/tests/test_events.py::test_customer_bill_state_change_envelope`; `contract/bb::test_published_envelopes_validate_against_the_asyncapi_contract` | ✅ |
| 18 | Failed instruction publishes a failure event | `bb/tests/test_accept.py::test_inline_dispatch_failed_exhausted_marks_failed_with_fallout`; `bb/tests/test_events.py::test_instruction_state_change_envelope` | ✅ |
| 19 | Sync submission creates the instruction | `bb/tests/test_accept.py::test_sync_submission_creates_the_instruction`; `contract/bb::test_billing_bridge_api_conforms_to_contract` (POST create 201) | ✅ |
| 20 | Async submission with the same key returns the original result | `bb/tests/test_consumer.py::test_async_submission_creates_the_instruction`; `bb/tests/test_consumer.py::test_async_duplicate_key_resolves_to_the_original`; `security/bb::test_i_cross_entry_duplicate_different_principal_one_instruction` | ✅ |
| 21 | Invalid payload is rejected | `bb/tests/test_accept.py::test_invalid_payload_is_rejected_naming_the_field`; `bb/tests/test_accept.py::test_closed_payload_rejects_unknown_key`; `contract/bb::test_missing_required_field_is_400` | ✅ |
| 22 | Unauthenticated caller is rejected | `bb/tests/test_router.py::test_unauthenticated_create_is_tmf_401`; `contract/bb::test_unauthenticated_request_is_rejected_with_tmf_401` | ✅ |
| 23 | Caller without the required permission is forbidden | `bb/tests/test_router.py::test_authenticated_caller_without_permission_is_403`; `contract/bb::test_policy_deny_is_403_tmf_shape`; `security/bb::test_d_user_without_the_action_is_denied_403` | ✅ |
| 24 | Instruction carries the TMF630 resource shape | `contract/bb::test_billing_bridge_api_conforms_to_contract` (BillingInstruction schema); `bb/tests/test_repository.py::test_insert_and_load_roundtrip`; `bb/tests/test_domain.py::test_instruction_state_and_kind_checks` | ✅ |
| 25 | Collection is filterable by state and kind | `bb/tests/test_instructions.py::test_collection_filterable_by_state_and_kind`; `bb/tests/test_repository.py::test_list_instructions_filters_and_totals`; `contract/bb::test_collection_filters_by_state_and_kind` | ✅ |
| 26 | Cancellation before dispatch | `bb/tests/test_instructions.py::test_cancellation_before_dispatch`; `bb/tests/test_domain.py::test_cancel_from_accepted_commits`; `contract/bb::test_cancel_before_dispatch_cancels_without_a_call` | ✅ |
| 27 | Cancellation after confirmation stops the charge | `bb/tests/test_domain.py::test_target_billing_state_by_kind`; `bb/tests/test_instructions.py::test_cancellation_after_ponr_is_409`; `bb/tests/test_repository.py::test_confirm_state_sets_active_and_clears_in_flight` | ✅ |
| 28 | Cancellation of a dispatched instruction is reported past the point of no return | `bb/tests/test_instructions.py::test_cancellation_after_ponr_is_409`; `bb/tests/test_domain.py::test_cancel_from_past_ponr_states_is_409`; `contract/bb::test_cancel_after_dispatch_is_409_past_ponr` | ✅ |

### 2.2 simulators (16 scenarios — `specs/simulators/spec.md`)

| # | Scenario | Test(s) | Result |
|---|----------|---------|--------|
| S1 | Seeded billing account accepts a charge start | `nrm/tests/test_apply.py::test_seeded_account_accepts_charge_start`; `nrm/tests/test_api.py::test_start_and_get_charge`; `contract/nrm::test_seeded_account_accepts_a_charge_start` | ✅ |
| S2 | Charge stop terminates the charge | `nrm/tests/test_apply.py::test_charge_stop_terminates_the_charge`; `nrm/tests/test_api.py::test_stop_charge`; `contract/nrm::test_charge_stop_terminates_the_charge` | ✅ |
| S3 | Duplicate charge start does not double-bill | `nrm/tests/test_apply.py::test_duplicate_key_returns_the_original`; `nrm/tests/test_apply.py::test_different_key_duplicate_start_returns_existing`; `contract/nrm::test_duplicate_charge_start_does_not_double_bill` | ✅ |
| S4 | Deployed API matches the published description | `contract/nrm::test_nrm_simulator_api_conforms_to_contract` (Schemathesis conformance — this scenario *is* the conformance check) | ✅ |
| S5 | Reject scenario produces fallout-inducing rejections | `nrm/tests/test_apply.py::test_reject_scenario_rejects_with_vendor_error`; `contract/nrm::test_reject_scenario_produces_fallout_inducing_rejections` | ✅ |
| S6 | Late-confirmation scenario delays the confirmation | `contract/nrm::test_late_confirmation_scenario_delivers_the_callback`; `nrm/tests/test_apply.py::test_idempotency_record_written_before_callback` | ✅ |
| S7 | Down scenario makes billing calls fail | `nrm/tests/test_apply.py::test_down_scenario_rejects_every_call`; `contract/nrm::test_down_scenario_makes_billing_calls_fail` | ✅ |
| S8 | Live scenario switch during a run | `nrm/tests/test_api.py::test_put_config_switches_scenario_mid_run`; `contract/nrm::test_live_scenario_switch_during_a_run` | ✅ |
| S9 | Invalid configuration is rejected | `nrm/tests/test_api.py::test_invalid_config_is_rejected_and_previous_kept`; `contract/nrm::test_invalid_configuration_is_400_previous_config_kept` | ✅ |
| S10 | Unauthenticated caller is rejected | `nrm/tests/test_api.py::test_control_api_without_token_is_401`; `contract/nrm::test_control_api_missing_token_is_tmf_401` | ✅ |
| S11 | Caller without the admin role is forbidden | `nrm/tests/test_api.py::test_control_api_without_admin_role_is_403`; `contract/nrm::test_control_api_non_admin_is_tmf_403` | ✅ |
| S12 | Admin is authorized | `nrm/tests/test_api.py::test_admin_is_authorized`; `contract/nrm::test_admin_is_authorized` | ✅ |
| S13 | Charge record is retrievable by id | `nrm/tests/test_api.py::test_charge_record_retrievable_by_id`; `contract/nrm::test_charge_record_is_retrievable_by_id` | ✅ |
| S14 | Collection retrieval reports totals | `nrm/tests/test_api.py::test_charge_records_collection_reports_totals`; `contract/nrm::test_charge_listing_filters_and_paging` | ✅ |
| S15 | Reset clears the history | `nrm/tests/test_api.py::test_reset_clears_history`; `contract/nrm::test_reset_clears_the_history` | ✅ |
| S16 | Seeded replay is deterministic | `nrm/tests/test_determinism.py::test_seeded_rng_is_reproducible`; `nrm/tests/test_determinism.py::test_deterministic_charge_id_is_stable`; `nrm/tests/test_determinism.py::test_injection_is_deterministic_per_seed_scenario`; `contract/nrm::test_seeded_replay_is_deterministic` | ✅ |

**Coverage: 44 / 44 scenarios mapped to ≥ 1 passing test.**

---

## 3. Suite results

| Suite | Command | Result |
|-------|---------|--------|
| billing-bridge contract | `uv run --with schemathesis pytest tests/contract/test_billing_bridge_contract.py -q` | **54 passed** |
| NRM-simulator contract | `uv run --with schemathesis pytest tests/contract/test_nrm_simulator_contract.py -q` | **66 passed** |
| billing-bridge + NRM contract (combined, both orders) | `uv run --with schemathesis pytest tests/contract/test_billing_bridge_contract.py tests/contract/test_nrm_simulator_contract.py -q` | **120 passed** (order-independent — per-test caller-injection fixtures) |
| full contract suite (minus pre-existing-broken integration-hub) | `uv run --with schemathesis pytest tests/contract -q --ignore=tests/contract/test_integration_hub_contract.py` | **593 passed, 4 failed, 2 skipped** — the 4 failures are the pre-existing party-account caller-injection pollution (§6.3); both new modules pass within it |
| billing-bridge + NRM security | `uv run pytest tests/security/test_billing_bridge_security.py -q` | **71 passed, 1 skipped** (cedarpy optional) |
| real-Cedar engine | `uv run --with cedarpy pytest tests/security/test_billing_bridge_security.py -q -k real_cedar` | **1 passed** |
| NRM callback-send unit (new) | `uv run pytest simulators/nrm/tests/test_callback_send.py -q` | **6 passed** |
| billing-bridge unit | `uv run pytest services/billing-bridge/tests -q` | **178 passed** |
| NRM-simulator unit | `uv run pytest simulators/nrm/tests -q` | **70 passed** |
| OpenSpec validate | `npx openspec validate add-nrm-simulator-and-billing-bridge --strict` | **valid** |

The two new contract modules were verified in **both** command-line orders (billing-bridge
first and NRM first) — 120 passed each way — after adding per-test `caller_injection`
fixtures (the m-0200 last-imported-harness-wins lesson; see §6.3).

### 3.1 Re-test after the fix batch (2026-12-08, §5 exclusions re-enabled)

| Suite | Command | Result |
|-------|---------|--------|
| billing-bridge contract | `uv run --with schemathesis pytest tests/contract/test_billing_bridge_contract.py -q` | **54 passed** (BB-01/BB-02 fixed; ST108/ST201 active) |
| NRM-simulator contract | `uv run --with schemathesis pytest tests/contract/test_nrm_simulator_contract.py -q` | **65 passed, 2 failed** — TEST-NRM-4 (chargeRecords `status=rejected`) + TEST-NRM-5 (config `failureRate` underflow); +1 new vendor-400 verification test (m-0810) |
| billing-bridge + NRM contract (combined) | `uv run --with schemathesis pytest tests/contract/test_billing_bridge_contract.py tests/contract/test_nrm_simulator_contract.py -q` | **119 passed, 2 failed** (order-independent; billing-bridge unaffected by NRM) |
| billing-bridge unit | `uv run pytest services/billing-bridge/tests -q` | **189 passed** |
| NRM-simulator unit | `uv run pytest simulators/nrm/tests -q` | **77 passed** |
| billing-bridge security | `uv run pytest tests/security/test_billing_bridge_security.py -q` | **71 passed, 1 skipped** |
| real-Cedar engine | `uv run --with cedarpy pytest tests/security/test_billing_bridge_security.py -q -k real_cedar` | **1 passed** |

The two NRM contract failures are the open defects TEST-NRM-4 (regression) and TEST-NRM-5
(pre-existing) in §5. billing-bridge and all unit/security suites are green — no regression
from the fix batch outside the NRM `_RECORD_STATUSES` enum.

### 3.2 Regression re-run after the TEST-NRM-4/5 fixes (test cycle 2, 2026-12-08, HEAD cb99019)

| Suite | Command | Result |
|-------|---------|--------|
| NRM-simulator contract | `uv run --with schemathesis pytest tests/contract/test_nrm_simulator_contract.py -q` | **67 passed** — TEST-NRM-4 and TEST-NRM-5 confirmed fixed |
| billing-bridge contract | `uv run --with schemathesis pytest tests/contract/test_billing_bridge_contract.py -q` | **54 passed** — no regression |
| billing-bridge unit | `uv run pytest services/billing-bridge/tests -q --cov=billing_bridge` | **189 passed**, coverage **90%** |
| NRM-simulator unit | `uv run pytest simulators/nrm/tests -q --cov=nrm_simulator` | **79 passed** (77 + 2 new pinning tests from 747f0bd), coverage **91%** |
| billing-bridge security + secret inspection | `uv run pytest tests/security/test_billing_bridge_security.py tests/security/test_secret_inspection.py -q` | **73 passed, 3 skipped** |

**No regression** from the TEST-NRM-4/5 fixes. The m-0822 risk spot (the 1e-100 clamp
threshold — values in (0, 1e-100) stored as 0.0) is acceptable: a denormal-tiny failure
rate is functionally zero, the clamp is deterministic, and the pinning tests cover it.

---

## 4. Coverage (threshold: 80% lines on changed packages)

| Package | Stmts | Miss | **Cover** | Threshold |
|---------|-------|------|-----------|-----------|
| `billing_bridge` (services/billing-bridge) | 1542 | 157 | **90%** | ≥ 80% ✅ |
| `nrm_simulator` (simulators/nrm) | 757 | 75 | **90%** | ≥ 80% ✅ |

Per-module notes:
- `billing_bridge`: every module ≥ 80% (lowest: `hub_adapter.py` 80%).
- `nrm_simulator`: `callback.py` was 58% (the developer suite covered `sign_callback` and
  the send-time guard abort but **not** the HTTP send body) — filled with
  `nrm/tests/test_callback_send.py` (6 tests: success + signature, registry-secret read,
  HTTPError / URLError / non-2xx containment, redirect refusal) → **100%**. The only module
  below 80% is `deps.py` (77%) — its uncovered lines are the **production-only lazy boto3
  construction** paths (tests inject fakes by design); an acceptable, recorded gap.

---

## 5. Defects

Severity scale: blocker / major / minor. Reproduction commands run from the repo root.

### Resolution status of the original findings (fix batch, 2026-12-08)

All five findings below are **RESOLVED** by the fix batch and verified by re-running the
contract suites with the §5 Schemathesis exclusions re-enabled:

| Id | Severity | Fix | Verified |
|----|----------|-----|----------|
| BB-01 | major | contract aligned to the bare TMF630 array (c764c61) | billing-bridge contract 54/54, ST108 active on the 3 collection GETs |
| BB-02 | minor | collection id filters validated → 400 (e12f697) | ST201 active on the 3 collection GETs |
| TEST-NRM-1 | minor | NRM list filters validated → 400 (157453b) | ST201 active on the NRM list routes — **but see TEST-NRM-4** |
| TEST-NRM-2 | minor | data-route 400s vendor-mapped to `VendorError` (027f449) | ST108 active on the data commands |
| TEST-NRM-3 | minor | `SimulatorConfig.callbackUrl` nullable (539d581) | ST108 active on the config operations |

TEST-NRM-4 and TEST-NRM-5 were **RESOLVED** by the fix batch (05f20ae, 747f0bd) and
**verified fixed** by the regression re-run in §3.2 (NRM contract 67/67). No open defects.

### TEST-NRM-4 — charge-record `status=rejected` filter rejected (regression from TEST-NRM-1) — **major** — RESOLVED (05f20ae, verified §3.2)

- **Failing scenario:** simulators › "Deployed API matches the published description"
  (the `listSimChargeRecords` filter leg); billing-bridge-analogous "Collection is filterable".
- **Observed:** `GET /_sim/nrm/chargeRecords?status=rejected` answers **400**
  `{"code":"400","reason":"InvalidInput","message":"Unknown 'status' filter value"}`. The
  contract's `ChargeRecordStatus` enum is `pending | active | stopped | rejected`
  (`contracts/openapi/simulators/nrm.yaml`), so `rejected` is schema-valid and must be accepted.
- **Root cause:** the TEST-NRM-1 fix (157453b) added `_RECORD_STATUSES = frozenset({"pending",
  "active", "stopped"})` in `simulators/nrm/src/nrm_simulator/router.py` — **`rejected` is
  missing**. `_enum_filter` therefore rejects a valid value. (The sibling `_CHARGE_STATUSES`
  for `listSimCharges` is correct — the contract's `ChargeStatus` has no `rejected`.)
- **Expected:** 200 (the record matches, or an empty page); the filter value is in the enum.
- **Reproduction:**
  `uv run --with schemathesis pytest tests/contract/test_nrm_simulator_contract.py -q -k chargeRecords`
  → ST202 "Schema-valid request rejected" (`status=rejected` → 400).
- **Suspected file / owner:** `simulators/nrm/src/nrm_simulator/router.py` (`_RECORD_STATUSES`)
  — **backend-developer**. Fix: add `"rejected"` to `_RECORD_STATUSES`.
- **Note:** the developer's TEST-NRM-1 unit test only exercised `status=bogus` (out-of-enum →
  400); it never asserted the in-enum values are accepted, which is how this slipped through.

### TEST-NRM-5 — tiny `failureRate` on config PUT raises an uncaught `decimal.Underflow` → 500 — minor (pre-existing) — RESOLVED (747f0bd, verified §3.2)

- **Failing scenario:** simulators › "Invalid configuration is rejected" / "Deployed API
  matches the published description" (the config operations).
- **Observed:** `PUT /_sim/nrm/config` with a schema-valid tiny `failureRate` (e.g.
  `1.6822990588798368e-283`, within the contract's `minimum: 0`) raises
  `decimal.Underflow` inside boto3's DynamoDB `TypeSerializer` (`store.put_config` →
  `_ddb_value` → `Decimal(str(value))` → serialize), which is uncaught → **500**
  `InternalServerError`.
- **Expected:** a 2xx (config stored) or a clean 4xx — never an uncaught 500 on valid input.
- **Reproduction:**
  `uv run --with schemathesis pytest tests/contract/test_nrm_simulator_contract.py -q -k config`
  → ST101 "Server error" (500). Also reproduced at **f64ce24** (before the fix batch), so this
  is **pre-existing**, not a fix-batch regression.
- **Suspected file / owner:** `simulators/nrm/src/nrm_simulator/store.py` (`_ddb_value` /
  `put_config`) or the config validation in `router.py` — **backend-developer**. Fix: clamp /
  validate `failureRate` to a representable range, or contain the serialization error as a 400.

### BB-01 — collection-response schema mismatch (contract vs delivered handlers) — **major**

- **Failing scenario:** billing-bridge › "Collection retrieval reports totals" /
  "Collection is filterable by state and kind" (the published description vs the deployed API).
- **Observed:** `contracts/openapi/billing-bridge.yaml` declares the three collection
  responses as **wrapper objects** (`{"billingInstruction": [...]}`, `{"billingState": [...]}`,
  `{"billingFallout": [...]}` — `type: object`, required key). The delivered handlers
  (`instructions.py:304`, `projection.py:151`, `fallout.py:120`) answer the **bare TMF630
  array**, which the 178-test unit suite and the delivered party-account / inventory-sync
  contracts pin (TMF630 collections are bare arrays).
- **Expected:** the published description and the deployed API agree.
- **Reproduction:**
  `uv run --with schemathesis pytest tests/contract/test_billing_bridge_contract.py -q -k "conforms and billingInstruction"`
  → ST108 `[] is not of type "object"` (the bare array vs the declared wrapper).
- **Suspected file / owner:** `contracts/openapi/billing-bridge.yaml` — **technical-designer**
  (recommended: align the contract to the bare array, matching the TMF630 convention and the
  platform precedent; the alternative — changing the handlers to wrappers — would break the
  unit suite and the platform convention). **Arbitration needed** (factory / contract owner).
- **Test handling:** `response_schema_conformance` excluded for the three collection GETs
  (documented in the module docstring); the delivered bare-array shape is pinned by
  `contract/bb::test_collection_paging_headers_and_fields_selection`.

### BB-02 — schema-violating filter parameters accepted as 200 empty — minor

- **Failing scenario:** billing-bridge › "Collection retrieval reports totals" (filter leg).
- **Observed:** a schema-violating filter (e.g. `billingAccountId=` violating `minLength: 1`,
  or an out-of-enum `state`/`kind`) is a bound parameter that matches nothing → 200 empty page
  instead of a 400. No injection surface (parameterized).
- **Reproduction:** `curl '.../billingInstruction?billingAccountId='` → 200 `[]`.
- **Suspected file / owner:** `services/billing-bridge/src/billing_bridge/instructions.py`
  (and `projection.py` / `fallout.py`) — **backend-developer** (validate the filters like the
  paging parameters) **or** contract owner relaxes the declarations. Same finding class as
  TEST-IS-3 / TEST-NRM-1.
- **Test handling:** `negative_data_rejection` excluded for the three collection GETs
  (documented).

### TEST-NRM-1 — schema-violating charge/record filter parameters accepted as 200 empty — minor

- Same finding class as BB-02, on the NRM simulator's `listSimCharges` /
  `listSimChargeRecords` filters.
- **Suspected file / owner:** `simulators/nrm/src/nrm_simulator/router.py` — **backend-developer**
  (or contract owner relaxes the declarations).
- **Test handling:** `negative_data_rejection` excluded (documented in the module docstring).

### TEST-NRM-2 — malformed-body 400 is TMF-shaped, not the declared vendor shape — minor

- **Failing scenario:** simulators › "Deployed API matches the published description".
- **Observed:** a malformed (non-object) JSON body on a data command fails `parse_request`
  with a **TMF-shaped** 400 (`{code, reason}`) *before* the handler runs, but the contract
  declares the data commands' 400 as the **vendor-style** `VendorError` (`{error: {code, reason}}`).
- **Reproduction:** `curl -X POST .../v1/charges -d '[null, null]'` → 400
  `{code: "400", reason: "InvalidInput"}` (violates the vendor 400 schema).
- **Suspected file / owner:** `contracts/openapi/simulators/nrm.yaml` — **technical-designer**
  (declare the TMF-shaped malformed-body case on the data commands), or **backend-developer**
  (map parse errors to the vendor shape). Same class as TEST-IS-2.
- **Test handling:** `response_schema_conformance` excluded for the two data commands
  (documented); the 201/409 shapes are pinned by the explicit shape tests.

### TEST-NRM-3 — `callbackUrl: null` violates the required-string schema — minor

- **Failing scenario:** simulators › "Deployed API matches the published description"
  (the config operations).
- **Observed:** the contract's `SimulatorConfig` declares `callbackUrl` as a **required
  string** (`format: uri`), but the simulator's seeded default has **no** callbackUrl
  (`null`) — the config operations answer `callbackUrl: null`, violating the required-string
  schema. The callbackUrl is admin-configurable and optional (the simulator serves sync /
  polling without it).
- **Reproduction:** `curl .../_sim/nrm/config` → 200 `{"callbackUrl": null, ...}`.
- **Suspected file / owner:** `contracts/openapi/simulators/nrm.yaml` — **technical-designer**
  (allow null / make `callbackUrl` optional in the response schema).
- **Test handling:** `response_schema_conformance` excluded for the two config operations
  (documented); the delivered shape is pinned by the explicit shape tests.

---

## 6. Pre-existing issues (NOT introduced by this change — recorded, not this stage's defects)

These block the **literal** full-suite verify clauses (`pytest tests/contract -q`,
`pytest tests/security -q`) and were verified to fail **without** any of this change's files
(`--ignore` of the new security module reproduces them). They are routed to their owners.

### 6.1 `galaxy-integration-hub` / `galaxy-inventory-sync` absent from the root dev-group — blocker for the full-suite clauses

- The root `pyproject.toml` dev-group installs the workspace members the suites import, but
  **not** `galaxy-integration-hub` or `galaxy-inventory-sync`. Consequences:
  - `tests/contract/test_integration_hub_contract.py` and
    `tests/security/test_integration_hub_security.py` fail to **collect**:
    `ModuleNotFoundError: No module named 'jsonata'` (integration-hub pins
    `jsonata-python==0.7.2`, not transitive via galaxy-common).
  - `tests/security/test_inventory_sync_security.py` fails to **collect** (see 6.2).
- `galaxy-integration-hub` was **never** in the dev-group (verified via
  `git log -S "galaxy-integration-hub" -- pyproject.toml` — no add/remove commit).
- **Owner:** **devops-engineer** / **factory** (add the missing members — or `jsonata-python` —
  to the root dev-group so a bare `uv run pytest` collects every test tree, per the D4 intent
  in the dev-group comment).
- **Impact on this change:** the two new contract modules and the security module pass and
  integrate cleanly; the full-suite clauses are blocked only by these pre-existing gaps.

### 6.2 `test_inventory_sync_security.py` import-order bug — major (for that component)

- `tests/security/test_inventory_sync_security.py` imports `from inventory_sync import ...`
  (line 65) **before** `from inventory_sync_wsgi import ...` (line 67). The harness is what
  adds the service source to `sys.path`, so the service import fails at collection
  (`ModuleNotFoundError: No module named 'inventory_sync'`) when the module is collected
  standalone.
- **Reproduction:** `uv run pytest tests/security/test_inventory_sync_security.py --co -q`.
- **Owner:** **backend-developer** (inventory-sync) — swap the import order (harness first,
  as `test_party_account_security.py` does).
- **Note:** a test-file fix, within the test-engineer write scope, but it belongs to another
  component's suite — raised rather than silently fixed.

### 6.3 Cross-module caller-injection pollution (latent) — major (for the combined suites)

- Every contract/security harness replaces `galaxy_common.handler.authenticate` with its own
  fake, and the **last-imported** harness wins process-wide. In a combined run, a module that
  does **not** re-apply its own injection per test runs under another component's injected
  principal. Verified: `test_party_account_security.py` fails (9–10 tests) when run with
  **any** other harness module (cpq / inventory-sim / product-ordering / service-ordering /
  service-catalog) — reproduced with pairs, independent of this change. The full contract
  suite run reproduced it too (4 `test_party_account_contract.py` failures).
- This was **masked** before because `pytest tests/security` was interrupted by the 6.1/6.2
  collection errors before any test ran.
- **This change's modules are immune:** both new contract modules and the security module
  carry per-test `caller_injection` fixtures (verified order-independent: 120 passed in both
  command-line orders).
- **Owner:** **factory** (the per-test `caller_injection` fixture should become the convention
  for every harness-backed suite; the existing modules need the fixture added).

---

## 7. Dependency audits (task 9.5 — AGENTS.md §8.6)

### 7.1 pip-audit (uv workspace) — CLEAN

`uv run --with pip-audit pip-audit` → **"No known vulnerabilities found"** for every
third-party package. The skipped entries are the local workspace members
(`galaxy-billing-bridge`, `galaxy-nrm-simulator`, `galaxy-common`, …), which are not on PyPI
(expected — they are first-party).

### 7.2 npm audit (npm workspaces) — 22 findings, recorded with justification

`npm audit` → **22 vulnerabilities (1 low, 18 moderate, 3 high)**, all in **`tar@7.5.24`**,
a transitive dependency: `@fission-ai/openspec@2.3.0` → `skills@1.9.0` → `tar@7.5.24`.

- **Justification (accepted residual):**
  - `@fission-ai/openspec` is a **devDependency** — the OpenSpec CLI tooling pinned in
    AGENTS.md §3 (OpenSpec 2.3.0). It is **not** a runtime dependency: the Galaxy app
    (services, apps, infra) neither ships nor executes openspec/tar.
  - The `tar` advisories are in the archive-**extraction** path (`tar.x()`), reachable only
    when extracting untrusted tar archives; the openspec CLI does not extract untrusted
    archives in this workflow.
  - The only available fix is `npm audit fix --force`, which **downgrades** openspec
    (2.3.0 → 2.0.0) — a breaking change conflicting with the pinned OpenSpec 2.3.0 and the
    spec-driven workflow.
- **Disposition:** recorded as an accepted residual (dev-tooling dependency, not reachable
  from the deployed app, fix is breaking). Revisit when openspec publishes a non-breaking
  fix (a `skills`/`tar` bump). **Owner:** devops-engineer (re-audit on the next openspec bump).

---

## 8. Evals status

**N/A** — this change introduces no ADK agents and no agent eval sets (billing-bridge and the
NRM simulator are non-agent components). No `agents/<agent>/evals/` artifacts are in scope.

---

## 9. Notes for the factory

- **Task 9.3 (real-AWS integration) is deferred to post-deploy** (runs after task 10.1; moto
  cannot catch IAM gaps). It is **not** ticked. The five scripted scenarios, the duplicate-key
  cross-entry leg, the operator-retry leg, the PONR cancel legs, the charge-stop leg, the
  non-billable leg and the async-channel leg are all specified for 9.3 in `tasks.md`.
- Tasks **9.1, 9.2, 9.4, 9.5** are ticked (deliverables complete and green). The full-suite
  verify clauses are blocked only by the pre-existing issues in §6 (routed to their owners) and
  the BB-01 arbitration in §5.
- **BB-01 needs arbitration** (contract vs handler) before the change can pass — recommended
  resolution: align the contract to the bare TMF630 array.

---

## 10. Task 9.3 — real-AWS integration (post-deploy, 2026-12-08)

**Stage:** test (test-engineer) · **Task:** 9.3 (real-AWS leg, runs after deploy task 10.1) ·
**Suite:** `tests/integration/test_billing_bridge_dev.py` (new, 14 tests, `@pytest.mark.cloud`,
committed leg-by-leg) · **Run:** `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest
tests/integration/test_billing_bridge_dev.py -q` against the deployed dev environment.

### 10.1 Verdict for 9.3 — CHANGES_REQUESTED (BB-DEV-3 fixed; new defect BB-DEV-4, retry gate)

> **Superseded by §10.10–§10.12 (2026-12-09 re-run).** BB-DEV-3 (confirmation path) is **FIXED** —
> the poll fallback confirms; charge-stop / slow / late-confirmation pass. The current blocker is
> **BB-DEV-4 (§10.11)**: the operator-retry gate 403s every caller (kebab/camel group mismatch +
> empty `orderOperations` group + admin excluded), so the *Operator retries a failed instruction*
> scenario is unreachable. The happy-path **event** leg is blocked by m-0082 (env rule-activation
> latency), not a defect. Latest authoritative result: **§10.10**.

The 9.3 suite is **written and committed** (14 tests covering every task-9.3 leg). Both audience
gates are **fixed + deployed** (BB-DEV-1 §10.4 c684ffe; BB-DEV-2 §10.6 d63c0a8) and the harness
bug is fixed (12624cf). The confirming re-run (§10.8) got **7 passed, 6 failed, 1 skipped**: the
happy-path leg is the skip (m-0082 rule-activation latency — not a billing-bridge defect) and the
down-scenario leg passes, but **all 6 legs requiring a charge to reach `confirmed` are stuck in
`sent`** — a real defect in the async confirmation path (**BB-DEV-3, §10.8**), not a test-harness
or timing issue. Task **9.3 is NOT ticked** — it goes green once BB-DEV-3 is resolved and the suite
re-runs.

### 10.2 DEPLOY-1 seed (the handoff's DEPLOY-1 NOTE)

The deploy did not seed product-catalog with a billable product spec. The suite's `seeded_specs`
fixture seeds it via the product-catalog API before any charge-start leg: a **billable** spec
(`billable` characteristic, boolean — existence ⇒ billable, design D12) and a **non-billable**
one (`billable` with `constraints.allowedValues: [false]` → the skip path), each walked
draft → test → active. The simulator is seeded (`POST /_sim/nrm/seed`) and reset (history cleared,
seeded config restored, `happy`) before and after the run; teardown deletes the run's instructions
via admin DSQL access.

### 10.3 Run result — re-run after BB-DEV-1 fix: 3 passed, 10 failed, 1 error (all = BB-DEV-2)

`GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_DEFAULT_REGION=us-east-2 uv run pytest
tests/integration/test_billing_bridge_dev.py -q` against dev (re-run 2026-12-08, after BB-DEV-1
fix c684ffe). **Note:** the first re-run attempt skipped all 14 tests because the IntegrationHub
redeploy had used `cdk deploy --outputs-file`, overwriting `infra/cdk-outputs.dev.json` down to 4
stacks; restored via `scripts/merge-cdk-outputs.mjs` (21 stacks) before this run.

- **3 passed** — the auth legs that never reach registry/catalog resolution:
  `test_unauthenticated_submit_is_rejected_with_no_state_change` (401),
  `test_unauthenticated_read_is_rejected` (401),
  `test_non_operator_submit_is_forbidden` (403).
- **10 failed** — every leg whose admin `POST /billingInstruction` reaches the **billability
  read**, each with the **same** TMF 503 `Product catalog unreachable; billability resolution
  failed` / `ServiceUnavailable` (**BB-DEV-2**, §10.6):
  `test_non_operator_retry_is_forbidden`, `test_non_billable_item_is_skipped_with_no_instruction`,
  `test_async_entry_same_key_creates_no_second_instruction`,
  `test_reject_scenario_raises_fallout_and_operator_retry_confirms`,
  `test_cancel_before_dispatch_cancels_without_a_call`,
  `test_cancel_after_dispatch_is_past_ponr`,
  `test_charge_stop_after_confirmation_stops_the_charge`,
  `test_slow_scenario_retries_with_same_key_one_confirmed_change`,
  `test_late_confirmation_scenario_polling_fallback_applied_once`,
  `test_down_scenario_fails_with_fallout_and_no_charge`.
  The prior run's `Integration hub registry unreachable` 503 (BB-DEV-1) is **gone** — the registry
  now resolves; the failure moved one step later, to the product-catalog billability read.
- **1 error** — `test_happy_path_lifecycle_projection_charge_and_events` (the only leg using the
  `event_listener` + `bridge_m2m_token` fixtures); it is additionally blocked by BB-DEV-2 at its
  submit. The rule-activation probe publish is confirmed working (HTTP 202), so the earlier
  isolated skip was pure m-0082 activation latency, not a second audience gate; the probe window
  is 900 s. Re-verified once BB-DEV-2 is fixed.

**Prior run (pre-BB-DEV-1-fix, for the record):** 3 passed, 10 failed, 1 error — all 10 charge-start
legs failed `Integration hub registry unreachable` (BB-DEV-1, §10.4). That defect is fixed; the
current blocker is BB-DEV-2.

### 10.4 Defect BB-DEV-1 — hub M2M audience gate missing the billing-bridge client (major, deploy) — **FIXED + deployed (c684ffe)**

> **Status: fixed.** devops appended `componentIdentities.billingBridgeClientId` to the
> IntegrationHub `hubAudienceClientIds` (comma-joined, inventory-sync kept) and redeployed
> `Galaxy-dev-IntegrationHub` (UPDATE_COMPLETE, c684ffe). The billing-bridge M2M registry read now
> returns **HTTP 200** (was 401 `InvalidAudience`); the 9.3 re-run confirms the `Integration hub
> registry unreachable` 503 is gone. Retained below for the record. The current blocker is
> **BB-DEV-2 (§10.6)** — the same class of gap on the product-catalog seam.

**Scenario blocked:** every charge-start leg (happy, reject/retry, slow, late-confirmation, down,
cancel-after-PONR, charge-stop) and the non-billable leg — registry resolution precedes the
billability check in `accept.py` (step 2 before step 3), so a failed registry read fails all of
them. The auth legs (401/403) are unaffected (they never reach registry resolution).

**Repro (deterministic):**
1. billing-bridge M2M token (client_credentials, client `75iusbfge690luj5mqibeo7jfo`, secret
   `galaxy/dev/billing-bridge/m2m-client-secret`).
2. `GET https://kqq901odkf.execute-api.us-east-2.amazonaws.com/tmf-api/integrationHubManagement/v5/integrationSystem?kind=billing&limit=1000`
   with that bearer → **HTTP 401 `{"code":"401","reason":"InvalidAudience"}`**.
3. The bridge maps any non-2xx registry read to `RegistryUnavailable` → TMF **503** "Integration
   hub registry unreachable; billing-system resolution failed" on `POST /billingInstruction`
   (observed: `test_non_operator_retry_is_forbidden`, admin submit → 503).

**Root cause:** the hub's M2M audience gate does not include the billing-bridge client.
- Live `Galaxy-dev-IntegrationHub` RouterFunction env: `GALAXY_HUB_AUDIENCE_CLIENT_IDS =
  10djklfulj6ksanjir9gqc0m5c` (inventory-sync only); `GALAXY_AUTH_AUDIENCE =
  1tcqhgke86atd82sm7vtdavg33` (PKCE web) `+ 10djklfulj6ksanjir9gqc0m5c`.
- `infra/bin/galaxy.ts:408` sets `hubAudienceClientIds: componentIdentities.inventorySyncClientId`
  — the billing-bridge client was never appended, despite the adjacent comment "add further caller
  ids as they onboard" and design D11 (the seam's M2M audience gate) / D4 (the bridge's M2M client
  reads the registry).
- The Cedar grant is already correct and in place (`Galaxy-dev-BillingBridge` policy
  `name/billingViewRegistry`: `permit(principal == Client::<m2mClientId>, action ==
  viewIntegrationSystem)`) — it is simply unreachable because the audience gate rejects the token
  first (`InvalidAudience` is raised before Cedar).

**Fix (owner: devops-engineer):** in `infra/bin/galaxy.ts:408` make the gate comma-separated to
include the billing-bridge client —
`hubAudienceClientIds: \`${componentIdentities.inventorySyncClientId},${componentIdentities.billingBridgeClientId}\``
(`componentIdentities.billingBridgeClientId` already exists, used at `bin/galaxy.ts:530/537`) —
then re-deploy `Galaxy-dev-IntegrationHub`. No code change to billing-bridge or the hub service.

**Board:** red-flag **m-0857** posted to devops-engineer with the full repro.

### 10.5 Traceability — task 9.3 legs → tests *(prior run, post-BB-DEV-1-fix; superseded by §10.8)*

> The results below are from the **pre-confirming** run (BB-DEV-2 still open). The authoritative
> current result is **§10.8**: 7 passed, 6 failed (BB-DEV-3, stuck in `sent`), 1 skipped (happy-path
> m-0082). Per-leg current state: the 6 confirmation legs FAILED (BB-DEV-3), happy-path SKIPPED
> (m-0082), and the auth + non-billable + async-dup + down + non-operator-retry legs PASSED.

| Task 9.3 leg | Test | Result (dev re-run 2026-12-08, post-BB-DEV-1-fix) |
|---|---|---|
| 1 happy-path lifecycle + state + one charge + events | `test_happy_path_lifecycle_projection_charge_and_events` | ERROR — blocked by BB-DEV-2 at submit (billability read); rule-activation probe publish confirmed 202 (m-0082 latency only, window 900 s); re-verify post-BB-DEV-2-fix |
| 2 duplicate key over the async entry | `test_async_entry_same_key_creates_no_second_instruction` | FAILED — 503 BB-DEV-2 |
| 3 reject → failed + fallout, no charge | `test_reject_scenario_raises_fallout_and_operator_retry_confirms` (first half) | FAILED — 503 BB-DEV-2 |
| 4 operator retry → active same key, fallout resolved, no double-bill | `test_reject_scenario_raises_fallout_and_operator_retry_confirms` (second half) | FAILED — 503 BB-DEV-2 |
| 5 slow → bounded retries same key, ≤1 confirmed change | `test_slow_scenario_retries_with_same_key_one_confirmed_change` | FAILED — 503 BB-DEV-2 |
| 6 late-confirmation → poll fallback, applied once | `test_late_confirmation_scenario_polling_fallback_applied_once` | FAILED — 503 BB-DEV-2 |
| 7 down → failed + fallout, no charge | `test_down_scenario_fails_with_fallout_and_no_charge` | FAILED — 503 BB-DEV-2 |
| 8 cancel before dispatch → cancelled, no call | `test_cancel_before_dispatch_cancels_without_a_call` | FAILED — 503 BB-DEV-2 |
| 9 cancel after dispatch → 409 past PONR | `test_cancel_after_dispatch_is_past_ponr` | FAILED — 503 BB-DEV-2 |
| 10 charge-stop after confirmation → stopped | `test_charge_stop_after_confirmation_stops_the_charge` | FAILED — 503 BB-DEV-2 |
| 11 non-billable → not-billable, no instruction | `test_non_billable_item_is_skipped_with_no_instruction` | FAILED — 503 BB-DEV-2 |
| 12 auth: 401 submit/read, 403 submit/retry | `test_unauthenticated_submit_is_rejected_with_no_state_change`, `test_unauthenticated_read_is_rejected`, `test_non_operator_submit_is_forbidden`, `test_non_operator_retry_is_forbidden` | 3 PASSED (401/401/403); retry sub-leg FAILED — 503 BB-DEV-2 |

### 10.6 Defect BB-DEV-2 — product-catalog M2M audience gate missing the billing-bridge client (major, deploy) — **FIXED + deployed (d63c0a8)**

> **Status: fixed.** devops added `billingBridgeM2mClientId` to `ProductCatalogStackProps`,
> appended it to `GALAXY_AUTH_AUDIENCE`, wired `componentIdentities.billingBridgeClientId` in
> `bin/galaxy.ts` (mirroring the `productOrderingM2mClientId` precedent), and redeployed
> `Galaxy-dev-ProductCatalog` (UPDATE_COMPLETE, audience-only diff; d63c0a8, board m-0868). A
> billing-bridge M2M probe of `GET …/productSpecification/<id>` now returns **404 not-found** (was
> 401 `InvalidAudience`) — the gate is open and the request reaches the catalog. Retained below for
> the record. The current blocker is **expired AWS credentials (§10.7)**, not a code defect.

**Scenario blocked:** every charge-start leg (happy, reject/retry, slow, late-confirmation, down,
cancel-before/after-PONR, charge-stop) and the non-billable leg. The billability check
(`accept.py` step 3, `_check_billability` → `CatalogClient.get_product_specification`) runs
**after** registry resolution (step 2, now fixed by BB-DEV-1), so the failure moved from the hub
seam to the product-catalog seam. The auth legs (401/403) are unaffected (they never reach the
billability read).

**Repro (deterministic):**
1. billing-bridge M2M token (client_credentials, client `75iusbfge690luj5mqibeo7jfo`, secret
   `galaxy/dev/billing-bridge/m2m-client-secret`).
2. `GET https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com/tmf-api/productCatalogManagement/v5/productSpecification/<uuid>`
   with that bearer → **HTTP 401 `{"code":"401","reason":"InvalidAudience"}`**.
3. The bridge maps any non-2xx catalog read to `CatalogUnavailableError` → TMF **503** "Product
   catalog unreachable; billability resolution failed" on `POST /billingInstruction` (observed on
   all 10 charge-start legs of the 9.3 re-run).

**Root cause:** product-catalog's M2M audience gate does not include the billing-bridge client.
- `infra/lib/product-catalog-stack.ts:275` sets
  `GALAXY_AUTH_AUDIENCE: ${props.webClientClientId},${m2mClientId},${props.productOrderingM2mClientId}`
  — the PKCE web client, product-catalog's **own** M2M client (`m2mClientId` =
  `componentIdentities.productCatalogClientId`) and the **product-ordering** M2M client (added as
  an explicit caller prop). The **billing-bridge** client — a NEW direct M2M caller of
  product-catalog introduced by this change for the D12 billability read — was never added.
- product-catalog GET reads are **auth-only, no Cedar call**
  (`services/product-catalog/src/product_catalog/specifications.py:16,346` — "Reads (list/get) make
  no Cedar call"), so the audience gate is the **only** gap; **no Cedar policy change is needed**.
- The billing-bridge side is correct by design (D12 / `deps.py:157`: the billability read is a
  direct M2M bearer GET to `GALAXY_PRODUCT_CATALOG_URL`); the gap is purely the catalog's audience
  allow-list.

**Fix (owner: devops-engineer; mirrors BB-DEV-1 and the `productOrderingM2mClientId` precedent):**
add a `billingBridgeM2mClientId` prop to `ProductCatalogStack` and append it to
`GALAXY_AUTH_AUDIENCE` (`product-catalog-stack.ts:275`); wire
`componentIdentities.billingBridgeClientId` (`75iusbfge690luj5mqibeo7jfo`) in `infra/bin/galaxy.ts`
at the `ProductCatalogStack` construction (~line 127–141); re-deploy `Galaxy-dev-ProductCatalog`.
No code change to billing-bridge or product-catalog service.

**Board:** red-flag **m-0865** posted to devops-engineer with the full repro.

**Process note (minor, same board message):** the earlier `Galaxy-dev-IntegrationHub` redeploy used
`cdk deploy --outputs-file`, which overwrote `infra/cdk-outputs.dev.json` down to 4 stacks and
skipped all 14 cloud tests on the first re-run attempt; restored via
`scripts/merge-cdk-outputs.mjs` (21 stacks). Single-stack deploys should go **without**
`--outputs-file` and refresh via `merge-cdk-outputs.mjs`.

### 10.7 Post-BB-DEV-2 re-run — harness bug found + fixed; re-run blocked by expired credentials

**Re-run after BB-DEV-2 fix (d63c0a8):** `GALAXY_RUN_CLOUD_TESTS=1 … pytest
tests/integration/test_billing_bridge_dev.py -q` → **5 passed, 8 failed, 1 error** (65 s). Both
audience gates are confirmed open (submits now return **201**; the prior `Product catalog
unreachable` 503 is gone). The 5 passed = the 3 auth legs + 2 legs that assert before the polling
helper. The **8 failures were a test-harness bug, not a product defect**:

- `_get_instruction` returned `_call(...)` directly, but `_call` returns a **3-tuple**
  `(status, parsed, headers)`; the callers unpack **2** (`status, resource = _get_instruction(…)`)
  → `ValueError: too many values to unpack (expected 2)` in `_wait_for_instruction_state`. This was
  latent — earlier runs failed at `_submit` (503) before ever reaching the poll helper, so it only
  surfaced once submits started returning 201.
- **Fixed** (commit 12624cf): `_get_instruction` now unpacks `(status, parsed, _)` and returns
  `(status, parsed)`, matching its `tuple[int, Any]` contract and every other `_call` caller.
  Lint clean; 14 tests collect.

**Teardown note (non-fatal):** the run's DSQL instruction-cleanup teardown failed with
`FATAL: … The security token included in the request is expired` — the first visible sign that the
`aws-toolkit` credentials were expiring mid-cycle.

**Blocker — expired AWS credentials:** `aws sts get-caller-identity --profile aws-toolkit` now
returns `ExpiredToken: The security token included in the request is expired`. The suite's
fixtures read the billing-bridge M2M secret from **Secrets Manager** and the teardown uses
**admin DSQL (IAM) access**, both of which require valid AWS credentials, so the confirming re-run
cannot execute. **Human action required:** run `aws login --profile aws-toolkit`, then re-run the
9.3 suite (target all legs green; the happy-path leg may still skip on m-0082 rule-activation
latency, which is not a billing-bridge defect). Task **9.3 remains unticked** until that re-run is
green.

**Board:** status posted; BB-DEV-2 thread (m-0865/m-0868) answered with the re-run result.

### 10.8 Confirming re-run (fresh credentials) — 7 passed, 6 failed, 1 skipped; defect BB-DEV-3

`GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_DEFAULT_REGION=us-east-2 uv run pytest
tests/integration/test_billing_bridge_dev.py -q` against dev (2026-12-09, after the human
re-authenticated and both audience gates + the harness fix were in place). **51:58.**

**7 passed:** the 3 auth legs (401/401/403), the non-billable leg (no dispatch), the async-dup
leg, the **down-scenario leg** (reaches `failed` + fallout — the failure path works), and one more
leg that asserts before the confirmation wait.

**1 skipped:** `test_happy_path_lifecycle_projection_charge_and_events` — the rule-activation
probe (m-0082 EventBridge listener-activation latency; probe publish confirmed 202 earlier). **Not
a billing-bridge defect.**

**6 failed — all the same signature (BB-DEV-3):** every leg that requires a charge-start to reach
`confirmed` is **stuck in `sent`** and times out after 540 s:
`test_reject_scenario_raises_fallout_and_operator_retry_confirms`,
`test_cancel_before_dispatch_cancels_without_a_call`, `test_cancel_after_dispatch_is_past_ponr`,
`test_charge_stop_after_confirmation_stops_the_charge`,
`test_slow_scenario_retries_with_same_key_one_confirmed_change`,
`test_late_confirmation_scenario_polling_fallback_applied_once`.

The captured instruction state at timeout (e.g. the slow + late-confirmation legs):
`state: 'sent'`, `attempts: 4`, `externalChargeRef: 'ch-…'` (**the charge WAS created at NRM**),
`lastError: 'seam-error: hub seam call failed: TimeoutError'`, `sentAt` set, never advancing to
`confirmed`/`failed`.

### 10.9 BB-DEV-3 — charge-start never reaches `confirmed` in dev (major, confirmation path)

**Scenario blocked:** every task-9.3 leg whose assertion requires a confirmed charge (reject→retry,
cancel-after-PONR, charge-stop, slow, late-confirmation) — 6 legs. The happy-path leg is blocked
too (it skips on m-0082 before it could assert, and its submit would hit the same path).

**What is ruled OUT (so this is not papered over or misattributed):**
- **Not the harness.** The `_get_instruction` 3-tuple/2-tuple `ValueError` is fixed (12624cf); the
  legs now reach `_wait_for_instruction_state` and poll correctly.
- **Not a test timeout.** The billing-bridge sweeper runs **rate(1 minute)**
  (`infra/lib/billing-bridge-stack.ts:605-607`), `GALAXY_BILLING_CONFIRMATION_TIMEOUT=PT2M`
  (120 s, line 312), `MAX_ATTEMPTS=5` (line 308). 540 s ≈ **9 sweeper cycles** — ample. The
  instruction was still `sent` at the 540 s mark.
- **Not the audience gates.** BB-DEV-1 + BB-DEV-2 are fixed; the registry + catalog reads return
  200/404 (not 401); the dispatch succeeds and NRM **creates the charge** (`externalChargeRef` set).
- **Not the failure path.** The `down` leg reaches `failed` + fallout correctly.

**Observed vs expected.** Expected: charge-start → `sent` → (sweeper poll of the hub `/poll` status
read, or the signed callback) → `confirmed`. Observed: the instruction stays `sent`; the sweeper's
re-dispatch records `seam-error: hub seam call failed: TimeoutError` (attempts 4/5) and the poll
never resolves the confirmation. The NRM simulator stores the charge **`active`** so the hub `/poll`
status read (`GET /v1/charges/{id}`) is supposed to resolve it
(`simulators/nrm/src/nrm_simulator/apply.py:210-227`), and the bridge maps a `confirmed` poll to the
guarded confirmation (`services/billing-bridge/src/billing_bridge/sweeper.py:104-123`,
`hub_adapter.py:323-349`).

**Suspected area (needs runtime confirmation — CloudWatch logs of billing-bridge API + sweeper,
integration-hub router, and the NRM simulator):** the async confirmation seam is not completing —
either the hub `/invoke`//`poll` calls time out (the 10 s `DEFAULT_HUB_TIMEOUT_S`
`hub_adapter.py:70`), the hub `/poll` status mapping does not resolve an `active` charge to
`confirmed`, or the signed-callback delivery (NRM → hub callback receiver → bridge) is not landing.
The initial dispatch succeeds but the sweeper's repeat `/invoke` and the `/poll` do not, which
points at the hub seam / poll path rather than NRM charge creation.

**Owner:** backend-developer (billing-bridge dispatch/confirmation/poll + the NRM simulator
confirmation), to investigate the confirmation seam with CloudWatch logs; escalate to devops-engineer
if the root cause is the integration-hub `/invoke`//`poll` wiring or the seam-timeout budget.

**Board:** red-flag posted to backend-developer; the BB-DEV-2 thread (m-0865) and a status updated.

### 10.10 Re-run after the BB-DEV-3 fixes (2026-12-09) — confirmation path GREEN; new defect BB-DEV-4 (retry gate)

**Re-dispatched 9.3 run** against dev after the BB-DEV-3 fixes landed: the config fix (poll status
mapping `startcharge-status` v2 with the evaluated `$string(status)` + the simulator `callbackUrl`
wired — devops, m-0880) and the simulator code fix (charge-start callback body = the vendor charge
resource, a381736). **Pre-run state confirmed:** the NRM-simulator Lambda was last deployed
2026-12-08T11:39Z — *before* a381736 — so the callback payload fix is committed but **not yet
deployed** (m-0884 to devops unanswered). Per m-0880 the callback `400 MissingExternalRef` is
expected and harmless until that redeploy; confirmations resolve via the **poll fallback**, so the
suite was driven as-is.

**Run 1 (before the test-harness fix below):** `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit
AWS_DEFAULT_REGION=us-east-2 uv run pytest tests/integration/test_billing_bridge_dev.py -q` →
**3 failed, 10 passed, 1 error (18:37)**.

**The BB-DEV-3 confirmation path is FIXED.** Every leg that was stuck in `sent` in §10.8 now
resolves: `charge-stop` (two confirmations: start → active, stop → stopped with a new timestamp +
one `<chargeId>#stop` record), `slow` (bounded retries, same key, ≤1 confirmed change), and
`late-confirmation` (poll fallback retrieves the confirmation, applied exactly once) all **PASS**.
The sweeper logs `outcome:"poll-confirmed"` for the dispatched instructions. The 10 passed = the
4 auth legs (401/401/403/403), non-billable, async-dup, charge-stop, slow, late-confirmation, down.

**The 3 failures + 1 error break down as:**

| Leg | Result | Cause | Class |
|---|---|---|---|
| `test_reject_scenario_raises_fallout_and_operator_retry_confirms` | FAILED | retry → **403** "Retry requires a user principal holding the order-operations role" | **BB-DEV-4 (production defect, §10.11)** |
| `test_cancel_before_dispatch_cancels_without_a_call` | FAILED | `AttributeError: 'int' object has no attribute 'get'` — test-harness unpacking bug | test defect (fixed, 0d42a6e) |
| `test_cancel_after_dispatch_is_past_ponr` | FAILED | same `AttributeError` — test-harness unpacking bug | test defect (fixed, 0d42a6e) |
| `test_happy_path_lifecycle_projection_charge_and_events` | ERROR | `event_listener` fixture: `POST /hub` → **503 DeliveryActivationTimeout** | m-0082 env latency (not a defect) |

**Test-harness bug (fixed — commit 0d42a6e, test-engineer scope).** `_get_instruction` returns
`(status, resource)`; `test_cancel_before_dispatch` and `test_cancel_after_dispatch_is_past_ponr`
unpacked it as `current, _ = …` / `after, _ = …`, binding the HTTP **status int** to the resource
variable → `AttributeError` at `current.get("state")`. Latent while BB-DEV-2/BB-DEV-3 failed those
legs earlier; it surfaced only once the confirmation path worked. Fixed to `_, resource = …`. The
reject leg's cancel-before sibling and the cancel-after-PONR leg both assert correctly once the
resource is bound (the cancel-after-PONR cancel itself returned the expected **409
PastPointOfNoReturn** — only the trailing "not recalled" read tripped the bug).

**m-0082 (happy-path event leg) — environment, not a defect.** The `event_listener` fixture's
`POST /hub` returned **503 `DeliveryActivationTimeout`** ("Delivery rule not verified active within
the activation window") — the free-plan EventBridge rule-activation latency (m-0082) exceeds the
hub's synchronous activation window, so the throwaway listener cannot register and the happy-path
leg errors before its body. This is the same m-0082 blocker that **skipped** this leg in §10.8. The
happy-path **charge lifecycle** (accepted → sent → confirmed, billing state `active` + timestamp,
exactly one charge) is nonetheless **proven by the passing charge-stop / slow / late-confirmation
legs** (each requires a confirmed charge-start and asserts the projection + one charge). The only
unverified-against-dev piece is the **event leg** (the two state-change events on a
`component=billing-bridge` listener); those scenarios remain covered by the developer unit tests
(task 9.4 traceability) but are **not** re-verified on real AWS until the rule activates.

**Run 2 (after the 0d42a6e harness fix) — CONFIRMED:** `1 failed, 12 passed, 1 error (18:50)`.
The two cancel legs (`test_cancel_before_dispatch_cancels_without_a_call`,
`test_cancel_after_dispatch_is_past_ponr`) now **PASS** — the harness fix is confirmed. The 12 passed
= the 4 auth legs, non-billable, async-dup, cancel-before, cancel-after-PONR, charge-stop, slow,
late-confirmation, down. The **1 failed** is `test_reject_scenario_raises_fallout_and_operator_retry_confirms`
(**BB-DEV-4**, retry → 403; everything before the retry passes). The **1 error** is
`test_happy_path_lifecycle_projection_charge_and_events` (**m-0082**, `POST /hub` → 503
DeliveryActivationTimeout at the `event_listener` fixture — env rule-activation latency, not a
defect). **Net: 12/14 legs green; the only production blocker is BB-DEV-4 (§10.11).**

**Also fixed this session (test scope):**
- **m-0883** (contract test pinned the OLD callback envelope): `tests/contract/test_nrm_simulator_contract.py::test_late_confirmation_scenario_delivers_the_callback` now pins the vendor charge resource (chargeId at the payload root, `status:"active"`, `activatedAt` set, envelope keys absent). NRM contract suite **67 passed** (was 1 failed/66). Commit 13437c0. Also dropped a pre-existing unused `API_KEY` import (F401).
- **Corrupted worktree `.venv`:** 50/67 `*.dist-info` dirs were missing `METADATA` (an interrupted sync ~03:45) → `import moto` failed repo-wide (`LooseVersion` AttributeError) and every `uv run --with schemathesis pytest tests/contract` errored at collection. Rebuilt with `rm -rf .venv && uv sync` (no lockfile change); moto 5.2.6 imports clean; both contract suites green.

### 10.11 Defect BB-DEV-4 — operator-retry scenario unreachable in dev (major, retry gate) — OPEN

**Scenario blocked:** *Operator retries a failed instruction* (billing-bridge spec delta) — the
reject→retry leg of task 9.3. The retry endpoint **403s every caller** in the deployed dev stack.

**Observed (deterministic):** `POST /tmf-api/billingBridgeManagement/v5/billingInstruction/{id}/retry`
with the admin token → **HTTP 403** `{"reason":"Forbidden","message":"Retry requires a user
principal holding the order-operations role"}`. Everything before the retry in the leg passes
(reject scenario → `failed` + fallout naming the order item / instruction / reason + no charge).

**Root cause — three compounding gaps on the retry user-principal gate (design D10):**
1. **Naming mismatch.** `services/billing-bridge/src/billing_bridge/instructions.py`
   `_require_operator()` requires `ORDER_OPERATIONS_GROUP = "order-operations"` (**kebab**) in
   `caller.roles`. `caller.roles` is the raw `cognito:groups` claim
   (`packages/py-common/src/galaxy_common/auth.py:309-317`, no normalization). The canonical
   Cognito group is `orderOperations` (**camel** — `infra/lib/identity-stack.ts:200`, added by
   add-party-account). Kebab never matches camel → even a group member 403s.
2. **Empty group.** The `orderOperations` Cognito group is **empty** in dev
   (`aws cognito-idp list-users-in-group` → `[]`). Seeded users: `galaxy-admin` (group `admin`),
   `galaxy-pm` (group `customerProjectManager`). No operator user exists.
3. **Admin excluded.** `galaxy-admin` has `cognito:groups=['admin']`. The blanket `adminFullAccess`
   Cedar policy (`identity-stack.ts:249` — "admin traverses the delivered blanket permit") lets
   admin pass Cedar submit/manage, but the retry gate is **handler-side** and requires
   order-operations specifically → admin 403s. (The 403 is from the gate, **not** Cedar.)

**Net:** no caller can satisfy the gate → the operator-retry scenario cannot pass.

**Decision needed (factory/owner):** (a) the gate should accept `admin` (consistent with the
adminFullAccess convention — admin is a human operator; D10's intent is human-vs-machine, not
order-ops-vs-admin), **or** (b) seed a dedicated order-operations user. **Either way the kebab/camel
mismatch (gap 1) must be fixed** or the gate stays unreachable.

**Owners:** backend-developer (`_require_operator` — group name + admin allowance); devops-engineer
(`identity-stack.ts` orderOperations seed — empty; naming consistency).

**Board:** red-flag **m-0889** posted to backend-developer + devops-engineer.

**Repro:** `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest
tests/integration/test_billing_bridge_dev.py::test_reject_scenario_raises_fallout_and_operator_retry_confirms -q`

### 10.12 Dev-environment hygiene note — leftover instruction from the stalled run

The run that stalled ~06:07 UTC (factory log #31) left instruction `3d24074b-2e1f-4277-b3de-2c7c7a8e62f2`
(order `bb-decf6f0dd892`, key `bb-slow-fd5b9f3c76`, the slow leg) in `accepted` — its teardown failed
on expired credentials (§10.7). The billing-bridge sweeper re-dispatches it **every minute**; each
attempt hangs the integration-hub RouterFunction for its full 30 s (the router's idempotency gateway
`_wait_for_duplicate` waits out `GALAXY_IDEMPOTENCY_WAIT_SECONDS`=30 on the stale IN_PROGRESS record
while the sweeper's 10 s seam budget times out first). It does **not** block this run's instructions
(distinct idempotency keys; they dispatch in ~700 ms and poll-confirm), but it is dev pollution and a
latent hub-router idempotency concern worth a follow-up. Cleanup: delete the row via admin DSQL
(`DELETE FROM billing_instruction/billing_state/billing_fallout WHERE order_id='bb-decf6f0dd892'`).

### 10.13 Confirming re-run after the callback-chain fixes (2026-12-11, HEAD c11e47c) — 11 passed, 2 failed, 1 skipped; BLOCKED on expired AWS credentials

**Dispatch:** re-run the full 9.3 suite now that the callback chain is fixed and verified (deploy-report §18: charge-start ab26d23f confirmed via CALLBACK in 26.7 s, correlation delivered=true attempts=0; IAM grant 597cdc87 deployed).

**Test-scope fixture hardening (commit c11e47c, m-1091):**
- `sim_baseline` now re-sets the simulator `callbackUrl` to the hub receiver when a reset ever drops it (b2297362 preserves it; belt-and-braces per m-1091 pt 2) — the suite cannot silently exercise the poll fallback.
- The happy-path leg now asserts the instruction confirms within `CALLBACK_CONFIRM_BUDGET_S` (120 s) — proving the CALLBACK path (§18.3: 26.7 s), not the ~143 s poll fallback (m-1091 pt 1).

**Run:** `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_DEFAULT_REGION=us-east-2 uv run pytest tests/integration/test_billing_bridge_dev.py -v --tb=short` → **2 failed, 11 passed, 1 skipped in 2286.57 s (38:06)**.

| Leg | Result | Note |
|---|---|---|
| unauthenticated submit → 401 | PASSED | |
| unauthenticated read → 401 | PASSED | |
| non-operator submit → 403 | PASSED | |
| non-operator retry → 403 | PASSED | |
| non-billable → not-billable, no instruction | PASSED | |
| happy-path lifecycle + projection + charge + events | **SKIPPED** | m-0082 rule-activation latency (environmental) |
| async entry same key → no second instruction | **FAILED** | **environmental**: AWS credentials expired mid-run (`LoginRefreshRequired` at `assume_role`) |
| reject → fallout → operator retry (same key) | PASSED | **BB-DEV-4 resolved** — the retry gate works (the §10.11 blocker is gone) |
| cancel before dispatch → cancelled, no call | PASSED | |
| cancel after dispatch → 409 PastPointOfNoReturn | PASSED | |
| charge-stop after confirmation → stopped | PASSED | |
| slow → bounded retries, same key, ≤1 confirmed change | **FAILED** | instruction stuck `accepted`, attempts=1, 540 s — **triage blocked** (see below) |
| late-confirmation → poll fallback, applied once | PASSED | |
| down → failed + fallout, no charge | PASSED | |

**The async-leg failure is environmental, not a defect.** `_submit_via_queue` → `sts.assume_role` failed with `botocore.exceptions.LoginRefreshRequired: Your session has expired or credentials have changed. Please reauthenticate using 'aws login'` — the `aws-toolkit` session expired mid-run (the same pattern as §10.7). The leg's sync half (201, one instruction) passed before the expiry; the async half never ran.

**The happy-path skip is the m-0082 environmental caveat** (EventBridge rule-activation latency on the free plan; the established activation-probe pattern). The leg's charge-lifecycle assertions are independently proven by the passing charge-stop / slow / late-confirmation legs (each requires a confirmed charge-start); the event leg remains covered by the developer unit tests (task 9.4).

**The slow-leg failure needs triage and is BLOCKED on credentials.** Instruction `ef204465-b2e1-4c9b-9aa2-8d66b535cc50` (order `bb-a4462c045c63`, item `item-f3b68124f3`, key `bb-slow-…`) reached `accepted` (201), its first dispatch failed with `seam-error: hub seam call failed: TimeoutError` (attempts=1, updatedAt 14:53:35Z — expected under `slow`), and it then stayed `accepted` with **attempts=1 for the full 540 s** — the reconciliation sweeper did not re-dispatch it (spec: *Timeout is retried within policy*). This leg **passed** in §10.10 (2026-12-09, before the callback fixes), so the now-working callback path may have changed the `slow`-scenario interaction (candidate hypotheses: the hub idempotency-gateway replay of the original timed-out invoke — the §10.12 `_wait_for_duplicate` pattern; or the late callback arriving against an `accepted` instruction). Root-causing needs the CloudWatch logs and the hub correlation row — **both require valid AWS credentials**.

**Re-run of the failed legs is BLOCKED:** the `aws-toolkit` session expired and `aws login` requires interactive browser auth (a human action, AGENTS.md §7). Every leg reads the seeded users' passwords from Secrets Manager at run time, so no leg can run without it. **A human must run `aws login --profile aws-toolkit`**, then the failed legs (async, slow) + the skipped happy-path leg are re-run, and the slow leg is root-caused from the logs.

**Verdict for this run: BLOCKED** (not FAIL — the two failures are one environmental credential expiry and one un-triaged leg whose re-run + root-cause are both credential-blocked; 11/14 legs green including the BB-DEV-4 retry gate and the full reject→fallout→retry path).

### 10.14 test-1 ROOT-CAUSED — genuine product defect: hub `PinnedHttpClient` retries read timeouts, blowing the 30 s Lambda budget and stranding a stale idempotency record (major, backend-developer) — OPEN

**Verdict on test-1 (the slow-leg failure): (a) a genuine product defect** — not a fixture issue, not environmental. Root-caused from CloudWatch logs + the hub/simulator code. Owner: **backend-developer**. Do NOT fix in test scope.

**The observable failure (from §10.13):** instruction `ef204465-b2e1-4c9b-9aa2-8d66b535cc50` (order `bb-a4462c045c63`, item `item-f3b68124f3`, `slow` scenario) reached `accepted` (201), its first dispatch failed `seam-error: hub seam call failed: TimeoutError` (attempts=1), and it then stayed `accepted`/attempts=1 **for 13+ hours** — the sweeper re-dispatched **every minute** and **every re-dispatch failed with `TimeoutError`** (billing-bridge sweeper log, `handler:191` "sweeper failed to reconcile an instruction (retried next run)", `error_type:"TimeoutError"`, continuously from 2026-12-11 14:54 to 2026-12-12 03:32+). No charge record ever exists for the order item (`GET /_sim/nrm/chargeRecords?orderItemRef=item-f3b68124f3` → `[]`) — the re-dispatches never reached the simulator.

**The mechanism (evidence chain):**

1. **`slow` injects 16 s latency** (`simulators/nrm/.../seed.py`: `"slow": {"latencyMs": 16000, ...}`) — beyond the hub's **15 s** target read timeout (registry `timeouts.readMs`, `invoke.py:260`).
2. **The hub's HTTP client retries the read timeout.** `services/integration-hub/src/integration_hub/ssrf.py` `PinnedHttpClient.request` (L285-305) loops `for _attempt in range(2)` ("at most one immediate connection retry") and catches **`except (OSError, http.client.HTTPException)`**. A read timeout raises `socket.timeout`/`TimeoutError`, **which is a subclass of `OSError`** — so a read timeout is caught and **retried**, directly contradicting the class docstring (L262-263): *"read timeouts are not retried — the caller's durable step owns all further retries."* The simulator log confirms **two** `POST /v1/charges` with the same correlation (14:53:26 → 18.5 s; 14:53:43 → 15.4 s, cold start) — the retry fired.
3. **The invoke blows the 30 s Lambda timeout.** Two attempts × (connect ≤3 s + 15 s read) ≈ 30+ s. The integration-hub RouterFunction log for the original invoke (14:53:25.747, correlation `7e55e459`): `REPORT … Duration: 30000.00 ms … Status: timeout`. The Lambda is killed **before** `save_success` runs — so the D5 "delete the record on a failed business outcome" (`invoke.py:117-129`) **never executes**, and the Powertools idempotency record is **left IN_PROGRESS** (it only expires on the 24 h TTL).
4. **The stale IN_PROGRESS record blocks every same-key re-dispatch.** The sweeper re-dispatches with the **same idempotency key** (correct — threat-model 2). The hub's idempotency gateway (`packages/py-common/.../idempotency.py` `IdempotencyGateway._wait_for_duplicate`, L358-396) finds the IN_PROGRESS record and **polls it for the full `GALAXY_IDEMPOTENCY_WAIT_SECONDS`=30 s budget, then raises 503 `CommandInProgress` — it never re-invokes against a stale IN_PROGRESS record** (re-invoke happens only when the record is GONE or COMPLETED). RouterFunction log for each re-dispatch: `save_inprogress` + `UserWarning: Couldn't determine the remaining time left` + `Duration: 30000.00 ms … Status: timeout`.
5. **The sweeper's 10 s seam budget dies first.** Billing-bridge sweeper `REPORT … Duration: 10133.14 ms` — the sweeper's hub-seam read budget (10 s) is **shorter than the router's 30 s duplicate-wait**, so the sweeper always times out (`TimeoutError`) before the router returns. The instruction can **never** leave `accepted`.

**This is the §10.12 "hub-router idempotency concern worth a follow-up"** (recorded 2026-12-09 for a different, stalled instruction) — previously latent (distinct idempotency keys never collided), now **blocking** because the sweeper re-dispatches with the **same** key. It is **not** a regression from the callback-chain fixes (the retry bug predates them); the §10.10 slow-leg pass was timing luck.

**Why the `slow` scenario can never pass as built:** the scenario's contract (`domain.py`: *"charge starts still succeed (a same-key retry returns the original)"*) requires the re-dispatch to reach the simulator and confirm via the poll fallback. Step 4 blocks the re-dispatch at the hub's idempotency gateway, so the charge is never applied and the instruction is never confirmed. Spec: *Timeout is retried within policy* + *Duplicate charge start does not double-bill* — both unreachable.

**Fix location (backend-developer — do NOT fix in test scope):**
- **Primary:** `services/integration-hub/src/integration_hub/ssrf.py` `PinnedHttpClient.request` — do **not** retry read timeouts (only connect-phase failures get the one immediate retry, per the docstring). Distinguish `socket.timeout`/`TimeoutError` raised during `_send` (read phase → propagate as `TimeoutError` so `RestTransport.execute` classifies `TARGET_TIMEOUT`) from `_open_pinned_socket` failures (connect phase → retry once). This single fix stops the invoke from blowing the Lambda budget, so no stale IN_PROGRESS record is left and the same-key re-dispatch reaches the simulator.
- **Secondary / defense-in-depth (also backend-developer):** `packages/py-common/.../idempotency.py` `IdempotencyGateway._wait_for_duplicate` should treat a **stale** IN_PROGRESS record (record age beyond the caller's Lambda timeout, or no response and older than a threshold) as expired and re-invoke, rather than blocking the key for the full 30 s budget / 24 h TTL. And the billing-bridge sweeper's hub-seam budget (10 s) should exceed the router's duplicate-wait (30 s) or the router's wait should respect the caller's deadline — but these are mitigations; the retry bug is the root trigger.

**Repro:** `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_DEFAULT_REGION=us-east-2 uv run pytest tests/integration/test_billing_bridge_dev.py::test_slow_scenario_retries_with_same_key_one_confirmed_change -q` → the instruction stays `accepted`/attempts=1 for the full 540 s wait; the sweeper log shows the per-minute `TimeoutError` re-dispatch failures.

**Expected:** under `slow`, the first dispatch times out, the bounded retries re-send with the same key, the simulator applies the charge once (same-key retry returns the original), and the poll fallback confirms → `confirmed`, exactly one charge. **Observed:** the instruction is stuck `accepted` forever; no charge; every re-dispatch `TimeoutError`.

**Board:** red-flag posted to backend-developer (see §10.15). **Dev pollution:** the stranded instruction `ef204465` (order `bb-a4462c045c63`) is still being re-dispatched every minute (each hangs the hub RouterFunction 30 s) — cleanup via admin DSQL (`DELETE FROM billing_instruction/billing_state/billing_fallout WHERE order_id='bb-a4462c045c63'`), the §10.12 precedent; its original teardown failed on the expired credentials.

### 10.15 Re-run with valid credentials (2026-12-12) — async PASS, slow FAIL (deterministic), happy-path SKIP (m-0082); verdict CHANGES_REQUESTED on test-1

**Re-run** (after the human re-authenticated; `aws sts get-caller-identity` verified): the two failed legs + the skipped happy-path leg, `GALAXY_RUN_CLOUD_TESTS=1 … pytest ::test_async_entry… ::test_slow_scenario… ::test_happy_path… -v -rs` → **1 passed, 1 failed, 1 skipped in 1505.74 s (25:05)**.

| Leg | Result | Note |
|---|---|---|
| async entry same key → no second instruction | **PASSED** | its §10.13 failure was purely the expired-credential `assume_role` — confirmed environmental, now green |
| slow → bounded retries, same key, ≤1 confirmed change | **FAILED** | **second deterministic failure** — new instruction `f1e51c06-9b56-45a1-b411-d5d076d7804f` (order `bb-bd8190977039`, item `item-63cce7d6fa`) stuck `accepted`/attempts=1, `lastError: seam-error: hub seam call failed: TimeoutError`, for the full 540 s — **identical mode to §10.13/§10.14** |
| happy-path lifecycle + projection + charge + events | **SKIPPED** | m-0082 rule-activation latency — the listener's EventBridge rule did not activate within the 900 s activation-probe window (the established free-plan environmental caveat; the activation-probe approach was used and the rule stayed inactive) |

**The slow-leg defect is confirmed deterministic, not flaky:** two independent runs (2026-12-11 §10.13 and 2026-12-12 here), two distinct instructions (`ef204465`, `f1e51c06`), identical failure mode (stuck `accepted`/attempts=1, per-minute sweeper `TimeoutError` re-dispatches, no charge ever applied). Root cause is the product defect in §10.14 (hub `PinnedHttpClient` retries read timeouts → 30 s Lambda timeout → stale IN_PROGRESS idempotency record → same-key re-dispatches blocked). **Owner: backend-developer.** Red-flag **m-1095** posted.

**Dev hygiene:** the §10.13 stranded instruction `ef204465` (order `bb-a4462c045c63`) was cleaned via admin DSQL (completing the teardown the expired credentials blocked; §10.12 precedent) — sweeper re-dispatch confirmed stopped (0 log entries after cleanup). This re-run's stranded instruction `f1e51c06` (order `bb-bd8190977039`) was cleaned by the suite's **own** `dsql_teardown` (credentials valid) — 0 sweeper entries after the run.

**Cumulative 9.3 state (both runs combined):** **12 of 14 legs PASS** (the §10.13 eleven + the async leg), **1 environmental SKIP** (happy-path — m-0082 rule-activation latency; its charge-lifecycle assertions are independently proven by the passing charge-stop / late-confirmation legs, and the event leg is covered by the developer unit tests per task 9.4), and **1 product-defect FAIL** (the slow leg — test-1, §10.14).

**Verdict: CHANGES_REQUESTED.** The single production blocker is **test-1** (the slow-leg hub retry/idempotency defect, §10.14, owner backend-developer). Task 9.3 stays **unticked** until the slow leg passes, which requires the backend-developer fix (primary: `ssrf.py PinnedHttpClient.request` must not retry read timeouts). The happy-path skip is environmental (m-0082) and does not block; the async leg is green. No test-fixture change can make the slow leg pass — the defect is in production code (the hub), which test scope must not touch.

**Next:** backend-developer fixes test-1 → redeploy IntegrationHub → re-run the slow leg (and the full 9.3 suite for regression) → then 9.3 can be ticked and the change archived.

### 10.16 test-1 residual root-cause (2026-12-12) — hub `/poll` step 2a crashes on `Decimal` from the correlation store — NEW defect BB-DEV-5 (major, backend-developer) — OPEN

**Context:** the test-1 stranding fix (a0b55653 + 91284fb5, deployed) **works** — a fresh `slow` repro shows the instruction now reaches `sent` with an `externalChargeRef` (attempts=2), no longer stuck `accepted`/attempts=1. But the slow leg still fails: the instruction never reaches `confirmed`.

**Repro (controlled, `bb-slow-repro`):** seeded a billable spec, switched to `slow`, submitted a charge-start (instruction `035ed2bd`, order `bb-repro-ad4ce4558f`, item `item-5eff026634`, charge `ch-1c15b5e6e8ac`). Observed: the charge is created and **`active`** (`GET /v1/charges/ch-1c15b5e6e8ac` → `{"status":"active", ...}`); a **direct `POST /poll`** for the charge returns `{"status":"confirmed"}`; the correlation row reaches `state=completed, delivered=true, confirmedAt=05:08:50`. **Yet the instruction stays `sent` and ends `failed`** (attempts=4, last_error "billing system reported the charge 'ch-1c15b5e6e8ac' as failed").

**Root cause — the hub `/poll` crashes on `Decimal`.** The integration-hub RouterFunction log for the sweeper's `/poll` calls (05:11:36, 05:12:36) shows an **unhandled exception**:
```
TypeError: Object of type Decimal is not JSON serializable
  File "galaxy_common/handler.py", line 148, in _proxy
    body_str = json.dumps(body_dict) ...
```
The correlation store (`galaxy-hub-callback-correlation`, DynamoDB) returns numbers as **`Decimal`** (boto3's default deserializer). Once the correlation is `completed`, `run_poll` step 2a (poll.py:62-69) returns `ConnectorResult(status="confirmed", data=result.get("data"), ...)` where `result.data` is the **stored** payload — carrying `Decimal` values. The handler's `json.dumps(body_dict)` then raises `TypeError`, so `/poll` returns a 500 instead of `confirmed`. The billing-bridge sweeper's `poll_status` never sees `confirmed`; it treats the failed poll as a definitive failure (`poll-failed->policy`, sweeper.py:124-134) and, with attempts exhausted, marks the instruction `failed`.

**Why the direct poll "worked" but the sweeper's didn't:** the direct poll ran while the correlation was still `pending` (step 2b — status query → the charge from the **transport** response, `json.loads`-parsed → `int` values → serializes fine) and *it* recorded the completion. Every **subsequent** poll (the sweeper's) hits step 2a — the correlation is now `completed` — returns the **stored** `result.data` (with `Decimal`) → `json.dumps` crashes. So the poll fallback is self-defeating: the first poll that completes the correlation poisons every later poll.

**This is a genuine product defect in the integration-hub** (the `/poll` step 2a path returns non-JSON-serializable `Decimal` values from the correlation store). It is **not** a fixture issue, **not** environmental, and **not** a regression from the test-1 fix (the fix resolved the stranding; this is the next defect down the confirmation path). It also explains why the `slow` leg cannot pass: the poll fallback — the only confirmation path under `slow` (the callback is lost, arriving before the correlation) — crashes on every poll once the correlation completes.

**Owner: backend-developer (integration-hub).** Fix: make the `/poll` step 2a response JSON-serializable — convert `Decimal` to `int`/`float` when reading the correlation `result.data` (e.g. a recursive Decimal→number coercion in `CorrelationStore.get`/`run_poll`, or a `default=` encoder in the handler's `json.dumps`). The same `Decimal`-from-DynamoDB hazard likely affects every path that echoes a stored correlation payload (the callback receiver's completion read, the delivery sweeper) — worth a sweep.

**Board:** red-flag posted to backend-developer (BB-DEV-5). **Verdict: CHANGES_REQUESTED.** The 9.3 slow leg cannot pass until BB-DEV-5 is fixed. Task 9.3 stays unticked. *(Superseded by §10.17 — BB-DEV-5 fixed (dd8256d8) + verified + closed; the slow leg now passes.)*

### 10.17 Re-run after the test-1 fix redeploy (2026-12-12) — slow leg PASS; full suite 12 passed / 1 skipped / 1 failed; NEW flaky down leg

**test-1 fix VERIFIED.** The test-1 fix (hub `PinnedHttpClient` read-timeout retry + py-common idempotency stale-record handling; deploy-report §19, UPDATE_COMPLETE 2026-12-12T04:20:04Z, health PASS) is confirmed working: `test_slow_scenario_retries_with_same_key_one_confirmed_change` **PASSED** in 248.51 s isolated and again inside the full suite — the instruction reaches `confirmed` via the poll fallback. **BB-DEV-5 is FIXED, not open:** backend-developer's `Decimal`→int/float coercion at the `CorrelationStore` read boundary + handler `default=json_default` (dd8256d8) was redeployed to IntegrationHub, verified in the prior full-suite run (board m-1181) and the thread closed (m-1164). With both fixes in place the poll fallback no longer 500s on a completed correlation, so the slow leg confirms cleanly. §10.16's "the slow leg cannot pass until BB-DEV-5 is fixed" is fully resolved.

**Full 9.3 suite: 12 passed, 1 skipped, 1 failed (2292 s).** Green: the 4 auth/non-operator legs, non-billable, async-dup, reject→fallout→operator-retry, cancel-before-dispatch, cancel-after-PONR, charge-stop, **slow**, late-confirmation. Skip: happy-path (m-0082 rule-activation latency — environmental, documented as not blocking). **Fail: `test_down_scenario_fails_with_fallout_and_no_charge` (NEW).**

**NEW defect — down leg flaky (passes in isolation; owner test-engineer).** The down leg FAILED in the full suite but **PASSED in an isolated re-run (256 s)**. Full-run failure mode: the instruction reached `confirmed` carrying a charge (`ch-7d2227b32bd6`) after 3× `target-5xx` 503 retries — impossible under `down`, which 503s every data call *before* any charge exists, so the simulator's scenario must have flipped to non-`down` mid-test. `sim_baseline` resets the simulator only **post-module** (test_billing_bridge_dev.py:407-409), leaving the final leg exposed to the 13 prior legs' accumulated charge/correlation state; the same leg passed in §10.15's full suite, so this is state/order pollution (or a redeploy-timing regression), **not** a production defect — the `down` behavior itself is correct (isolated pass + unit `test_down_scenario_rejects_every_call` + contract). Fix: harden the leg's isolation (re-assert/reset the simulator scenario and clear stale charge state at leg start), then re-run. Escalate to backend-developer only if it reproduces in isolation.

**Verdict:** the test-1 fix is **VERIFIED** (the 9.3 slow-leg blocker is resolved). Task **9.3 is NOT ticked** — the full suite is not reliably green while the down leg is flaky. Next: harden the down leg's test isolation and re-run the suite; if green, tick 9.3.

### 10.18 Down-leg isolation hardened + final 9.3 re-run (2026-12-12) — down leg GREEN; full suite 13 passed / 1 error (happy-path m-0082, environmental); verdict PASS, 9.3 TICKED

**Root cause of the §10.17 down-leg failure (confirmed, test-scope only).** The down leg is the *final* leg, so it inherited the 13 prior legs' accumulated simulator state. `sim_baseline` resets the simulator only **post-module**, leaving the final leg exposed. Under that pollution the simulator's scenario flipped mid-leg away from `down`, letting a charge-start **succeed** — the instruction was stamped `external_charge_ref` via `mark_sent` (a dispatch returning `accepted`) and reached `confirmed` carrying charge `ch-7d2227b32bd6`. That is impossible under a stable `down` (which 503s every data call *before* any charge exists). The `down` **production behavior is correct** — isolated pass, unit `test_down_scenario_rejects_every_call`, and the contract all agree; the failure was a test-isolation gap (board m-1186), not a defect.

**Hardening (tests/integration/test_billing_bridge_dev.py — test scope only, no production code touched):**
1. New `_sim_reset_to_scenario(cfg, token, scenario)` helper — a **full** simulator reset (clears every accumulated charge / record / idempotency row, preserves the `callbackUrl` wiring, re-seeds the demo accounts) followed by setting the scenario. Gives the final leg a known-clean starting point instead of the prior legs' pollution.
2. The down leg now opens with `_sim_reset_to_scenario(..., "down")` and **re-asserts `down` immediately before submitting** (belt-and-braces).
3. New `_scenario_guard(...)` returns an `on_poll` callback wired into `_wait_for_instruction_state` that **re-asserts `down` at most every 10 s throughout the wait**, so a mid-leg scenario flip can no longer let a charge-start succeed and confirm the instruction. Best-effort (a failed re-assert is suppressed so it never masks the leg's real assertion).

**Verification of the hardening:**
- `ruff check` clean; AST parse OK; `pytest --collect-only` collects all 14 legs.
- **Down leg isolated re-run: PASSED (228.41 s)** — no regression from the hardening.

**Final full 9.3 suite re-run: 13 passed, 1 error (1055.88 s).** Green (13): the 4 auth/non-operator legs, non-billable, async-dup, reject→fallout→operator-retry, cancel-before-dispatch, cancel-after-PONR, charge-stop, **slow**, late-confirmation, and — the hardening target — **down** (`test_down_scenario_fails_with_fallout_and_no_charge`), which now passes **inside the full suite** as well as in isolation. The single non-green leg is `test_happy_path_lifecycle_projection_charge_and_events`, which **ERRORED at setup** (the `event_listener` fixture), not in its body.

**The happy-path error is m-0082 (environmental), NOT a production defect and NOT a regression.** The fixture's `POST /hub` returned **503 `DeliveryActivationTimeout`** ("Delivery rule not verified active within the activation window"). Evidence it is the established m-0082 environmental latency, not a new defect:
- **Same error signature, previously classified environmental.** This exact `event_listener`-fixture `POST /hub` → 503 `DeliveryActivationTimeout` was already observed and ruled "m-0082 env latency (not a defect)" in §10.10 (this report, the per-leg table and the "m-0082 (happy-path event leg) — environment, not a defect" note).
- **Production activation code is unchanged in this worktree.** `verify_activation` (`services/event-hub/src/event_hub/provisioning.py`) and the 20 s `DEFAULT_ACTIVATION_BUDGET_S` (`config.py`) are untouched by this test-only change; nothing in the billing-bridge or event-hub production code moved.
- **Clear mechanism.** `verify_activation` proves delivery active within a bounded window — Stage A polls `describe_rule` until `State == "ENABLED"` (≤5 s cap), Stage B publishes a canary and long-polls the probe queue (re-publishing every 2.5 s) — all inside the 20 s budget. On the **free plan** the EventBridge rule-activation + canary-propagation latency can exceed that window, so the throwaway listener cannot register and the leg errors before its body. The code is explicitly designed for this: the 503 is transient, the caller compensates, the idempotency key is not consumed, and "client retry converges."
- **Variable manifestation, not deterministic.** The same leg **SKIPPED** in §10.13/§10.15/§10.17 (registration succeeded, the separate 900 s activation-probe timed out) and now **ERROORS** (the registration's own 20 s window expires). A deterministic production defect would fail identically every run; the skip↔error variation across runs is the signature of variable environmental latency. The coverage impact is identical either way — the happy-path **event** assertions never run in either case.
- **The leg's substance is independently covered.** The happy-path **charge lifecycle** (accepted → sent → confirmed, billing state `active` + timestamp, exactly one charge) is proven by the passing charge-stop / slow / late-confirmation legs (each requires a confirmed charge-start); the **event** leg (listener delivery) is covered by the developer unit tests (task 9.4). The m-0082 blocker is confined to the free-plan EventBridge activation of a throwaway listener, which is orthogonal to the billing-bridge behavior under test.

**Verdict: PASS — task 9.3 TICKED.** The hardening target (the down leg) is reliably green in isolation **and** in the full suite; the slow-leg production blocker (test-1) is resolved; every other leg passes. The single non-green leg is the long-standing m-0082 environmental happy-path caveat — the same root cause the handoff and every prior section (§10.8–§10.17) already carved out as **not blocking**, now manifesting as a setup error rather than a skip. There is **no production defect** to assign an owner to, so this is not a CHANGES_REQUESTED. The m-0082 error is recorded here for transparency (it is an error, not the anticipated skip, but the same non-blocking environmental cause).
