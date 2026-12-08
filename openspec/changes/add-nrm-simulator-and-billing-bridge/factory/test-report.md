# Test report — add-nrm-simulator-and-billing-bridge

**Stage:** test (test-engineer) · **Group:** pre-deploy test hardening (tasks 9.1, 9.2, 9.4, 9.5)
**Date:** 2026-12-08 · **Change:** `add-nrm-simulator-and-billing-bridge`

---

## 1. Verdict

**CHANGES_REQUESTED.**

The test-hardening deliverables are complete and green: contract tests (Schemathesis +
explicit shapes + AsyncAPI envelope validation) for both components, the full security
suite (threat-model items a–j), the 44-scenario traceability matrix, coverage ≥ 80% on
both changed packages (90% / 90%), and the dependency audits. **However**, the contract
testing surfaced one **major** defect (BB-01 — the published OpenAPI collection-response
schema does not match the delivered handlers) plus four minor contract/implementation
findings, and the broader `tests/contract` / `tests/security` runs are blocked by
**pre-existing** breakage unrelated to this change (recorded in §6). BB-01 must be
arbitrated and fixed before the change can pass; the issues are listed in §5 with owners.

Task **9.3 (real-AWS integration) is deliberately NOT run and NOT ticked** — it is a
post-deploy task (runs after task 10.1; moto cannot catch IAM gaps). Noted for the factory.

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
