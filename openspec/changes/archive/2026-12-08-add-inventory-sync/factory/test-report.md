# Test report: add-inventory-sync

Verdict: **PASS** (group 9 — test hardening; regression re-run after the review-cycle-1 fix batch: **PASS** — see "Regression verification" at the end)
Run: 2026-12-07 (UTC) · branch `change/add-inventory-sync` · HEAD `5fc03bc` + group-9 test commits

Group 9 of `tasks.md` is complete: Schemathesis contract tests against both
delivered contracts, the security/real-Cedar suite, the real-AWS integration
suite (written, cloud-marked; **run against dev** in the deploy-2
re-run — see "Real-AWS integration re-run" at the end), the dependency audits,
and this complete scenario→test traceability matrix (all **52** spec-delta
scenarios: 34 inventory-sync + 18 simulators) with local results and ≥80%
coverage on the changed packages.

**Scope note:** this report covers the test-engineer's group-9 tasks (9.1,
9.2, 9.4, 9.5 — and 9.3 written-but-pending). Task **9.3 is left unticked**:
its text requires the deployed dev environment (run after task 11.1), and the
handoff directs not to run it against dev yet. The dispatch-dependent legs of
the real-AWS suite additionally require a working hub seam (Defect TEST-IS-5 /
board red-flag m-0345).

---

## Traceability

Every `#### Scenario:` across the change's spec deltas maps to at least one
automated test. Local results are from the unit / contract / security suites
(run locally); the real-AWS integration legs (`tests/integration/test_inventory_sync_dev.py`)
are written, `@pytest.mark.cloud`-marked and **pending the deploy** — they are
listed as supplementary coverage, not as the local result.

### Capability: inventory-sync (34 scenarios)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Inventory updates are applied to the source of truth | Product activation updates product inventory | `services/inventory-sync/tests/test_dispatch.py::test_product_activation_body`; `tests/contract/test_inventory_tmf_conformance.py::test_tmf__outbound_bodies_conform_to_the_published_schemas` (+`::test_tmf__outbound_bodies_carry_the_order_item_reference`); cloud: `test_inventory_sync_dev.py::test_happy_path_lifecycle_projection_and_events` | pass |
| 2 | 〃 | Update targets the registered system, not a hard-coded one | `tests/contract/test_inventory_sync_contract.py::test_inventory_sync__assignment__put_replace_redirects_subsequent_updates`; cloud: `test_inventory_sync_dev.py::test_assignment_is_read_and_changed` | pass |
| 3 | 〃 | Service assignment updates service inventory | `test_dispatch.py::test_service_activation_body`; `test_inventory_tmf_conformance.py::test_tmf__outbound_bodies_conform_to_the_published_schemas` | pass |
| 4 | 〃 | Unassigned inventory type is rejected at submission | `services/inventory-sync/tests/test_accept.py::test_unassigned_inventory_type_is_rejected`; `tests/contract/test_inventory_sync_contract.py::test_inventory_sync__create__unassigned_type_is_400_naming_the_type` | pass |
| 5 | Local projection reflects confirmed inventory state | Projection updates after confirmation | `test_repository.py::test_confirm_projection_updates_state_and_clears_in_flight`; `test_callback.py::test_confirmation_applies`; contract: `test_inventory_sync_contract.py::test_inventory_sync__projection__confirmed_state_is_queryable_with_headers`; cloud: happy-path leg | pass |
| 6 | 〃 | Projection is unchanged while confirmation is pending | `test_repository.py::test_upsert_projection_pending_creates_then_touches` | pass |
| 7 | 〃 | Failed update does not change the projection | `test_repository.py::test_clear_projection_in_flight_leaves_confirmed_state`; `test_dispatch.py::test_failed_permanent_marks_failed_with_fallout` | pass |
| 8 | 〃 | Projection is queryable by order and site | `test_projection_assignment_fallout.py::test_projection_is_queryable_by_order_and_site`; contract: `test_inventory_sync_contract.py::test_inventory_sync__projection__confirmed_state_is_queryable_with_headers` | pass |
| 9 | Duplicate updates are idempotent | Resent update does not double-apply | `test_accept.py::test_resent_update_does_not_double_apply`; `test_repository.py::test_unique_idempotency_key_raises_non_retryably`; contract: `test_inventory_sync_contract.py::test_inventory_sync__create__duplicate_key_returns_the_original_result`; cloud: async leg | pass |
| 10 | 〃 | Redelivered confirmation is applied once | `test_callback.py::test_redelivered_confirmation_is_applied_once`; contract: `test_inventory_sync_contract.py::test_inventory_sync__callback__redelivery_is_a_noop`; security: `test_inventory_sync_security.py::test_callback_valid_signature_applies_once` | pass |
| 11 | Downstream failure raises fallout, not silent loss | Rejected update creates a fallout item | `test_dispatch.py::test_failed_permanent_marks_failed_with_fallout`; security: `test_inventory_sync_security.py::test_classification_end_to_end_permanent_reject_marks_failed_with_fallout`; cloud: reject+retry leg | pass |
| 12 | 〃 | Timed-out update is retried within policy | `test_sweeper.py::test_poll_pending_re_dispatches_same_key`; `test_accept.py::test_inline_dispatch_failed_retryable_stays_accepted`; security: `test_inventory_sync_security.py::test_classification_end_to_end_retryable_failure_stays_for_the_sweeper`; cloud: timeout leg | pass |
| 13 | 〃 | Operator retries a failed update | `test_updates.py::test_operator_retries_a_failed_update`; cloud: reject+retry leg | pass |
| 14 | 〃 | Retry by an unauthorized caller is forbidden | `test_updates.py::test_retry_by_unauthorized_caller_is_403` | pass |
| 15 | Inventory state is visible to order and project views | Order view shows inventory state | contract: `test_inventory_sync_contract.py::test_inventory_sync__projection__confirmed_state_is_queryable_with_headers`; cloud: happy-path leg | pass |
| 16 | 〃 | Collection retrieval is paginated with totals | `test_updates.py::test_collection_retrieval_is_paginated_with_totals`; `test_repository.py::test_list_updates_paging_headers_consistent`; contract: `test_inventory_sync_contract.py::test_inventory_sync__list__paging_headers_consistent` | pass |
| 17 | 〃 | Unauthenticated read is rejected | `test_router.py::test_unauthenticated_read_is_tmf_401`; contract: `test_inventory_sync_contract.py::test_inventory_sync__unauthenticated_read_or_command_is_tmf_401` | pass |
| 18 | Update instructions are accepted over sync and async entry with one idempotent handler | Sync submission creates the instruction | `test_accept.py::test_sync_submission_creates_the_instruction`; contract: `test_inventory_sync_contract.py::test_inventory_sync__create__201_accepted_with_tmf_shape_and_retrievable` | pass |
| 19 | 〃 | Async submission with the same key returns the original result | `test_consumer.py::test_async_submission_with_same_key_returns_original`; cloud: `test_inventory_sync_dev.py::test_async_entry_same_key_creates_no_second_instruction` | pass |
| 20 | 〃 | Invalid payload is rejected | `test_accept.py::test_missing_required_field_is_rejected_naming_it`; `test_accept.py::test_inventory_type_mismatch_is_rejected`; contract: `test_inventory_sync_contract.py::test_inventory_sync__create__missing_required_field_is_400_naming_it` | pass |
| 21 | 〃 | Unauthenticated caller is rejected | `test_router.py::test_unauthenticated_create_is_tmf_401`; contract: `test_inventory_sync_contract.py::test_inventory_sync__unauthenticated_read_or_command_is_tmf_401` | pass |
| 22 | 〃 | Caller without the required permission is forbidden | `test_router.py::test_authenticated_caller_without_permission_is_403`; security: `test_inventory_sync_security.py::test_explicit_deny_is_403_with_no_state_change` | pass |
| 23 | Update instructions are TMF630-style resources with a defined state machine | Instruction carries the TMF630 resource shape | contract: `test_inventory_sync_contract.py` (Schemathesis validates the `InventoryUpdate` schema) + `::test_inventory_sync__create__201_accepted_with_tmf_shape_and_retrievable` | pass |
| 24 | 〃 | Collection is filterable by state | `test_updates.py::test_collection_is_filterable_by_state`; contract: `test_inventory_sync_contract.py::test_inventory_sync__list__state_filter_returns_only_that_state` | pass |
| 25 | The source of truth is assigned per inventory type and switchable | Assignment is read and changed | `test_projection_assignment_fallout.py::test_assignment_is_read_and_changed`; contract: `test_inventory_sync_contract.py::test_inventory_sync__assignment__put_replace_redirects_subsequent_updates`; cloud: assignment leg | pass |
| 26 | 〃 | Unauthorized assignment change is forbidden | `test_projection_assignment_fallout.py::test_assignment_replace_by_system_client_is_403`; security: `test_inventory_sync_security.py::test_cedar_manage_assignment_excludes_system_clients` (+`::test_explicit_deny_is_403_with_no_state_change`); cloud: `test_inventory_sync_dev.py::test_unauthorized_assignment_change_is_forbidden` | pass |
| 27 | 〃 | Assignment collection reports every type | `test_projection_assignment_fallout.py::test_assignment_collection_reports_every_type`; contract: `test_inventory_sync_contract.py::test_inventory_sync__assignment__collection_reports_every_type` | pass |
| 28 | Cancellation before dispatch cancels; after the point of no return, termination is instructed | Cancellation before dispatch | `test_updates.py::test_cancellation_before_dispatch`; `test_domain.py::test_cancel_from_accepted_applies`; cloud: `test_inventory_sync_dev.py::test_cancel_before_dispatch_cancels_without_a_call` | pass |
| 29 | 〃 | Cancellation after confirmation terminates inventory | `test_domain.py::test_target_projection_state`; `test_dispatch.py::test_product_termination_body`; cloud: `test_inventory_sync_dev.py::test_termination_after_confirmation_terminates_the_projection` | pass |
| 30 | 〃 | Cancellation of a dispatched update is reported past the point of no return | `test_updates.py::test_cancellation_past_ponr_is_409`; `test_domain.py::test_cancel_past_ponr_is_409`; contract: `test_inventory_sync_contract.py::test_inventory_sync__cancel_past_ponr_is_409`; cloud: `test_inventory_sync_dev.py::test_cancel_after_dispatch_is_past_ponr` | pass |
| 31 | Inventory state changes are announced as events | Instruction transition publishes an event | `test_events.py::test_state_change_envelope`; `test_events.py::test_envelope_extensions_and_ids`; cloud: happy-path event leg | pass |
| 32 | 〃 | Confirmed activation publishes the inventory state change event | `test_events.py::test_confirmation_specs_two_events`; `test_events.py::test_confirmation_transaction_writes_two_rows`; cloud: happy-path event leg | pass |
| 33 | 〃 | Confirmed termination publishes the inventory state change event | `test_events.py::test_confirmation_specs_service_and_resource` (terminated state) | pass |
| 34 | 〃 | Failed update publishes a failure event | `test_dispatch.py::test_failed_permanent_marks_failed_with_fallout` (failure event carries `lastError`) | pass |

### Capability: simulators (18 scenarios)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | The inventory simulator accepts TMF637/638/639 inventory updates | Product activation is accepted and confirmed | `simulators/inventory/tests/test_apply.py::test_product_activation_is_accepted_and_confirmed`; contract: `test_inventory_simulator_contract.py::test_inventory_simulator__apply__valid_key_applies_and_confirms` | pass |
| 2 | 〃 | Termination updates the inventory item | `test_apply.py::test_termination_updates_the_inventory_item` | pass |
| 3 | 〃 | Recorded update carries the order item reference | `test_apply.py::test_recorded_update_carries_the_order_item_reference`; `test_inventory_tmf_conformance.py::test_tmf__recorded_updates_conform_to_the_published_schemas` | pass |
| 4 | 〃 | The simulator publishes no hub events | `test_inventory_simulator_contract.py::test_inventory_simulator__publishes_no_hub_events` (state-table scan: no EVENT/OUTBOX entity — CPQ precedent) | pass |
| 5 | The inventory simulator applies updates idempotently | Duplicate update is applied once | `test_apply.py::test_duplicate_update_is_applied_once`; contract: `test_inventory_simulator_contract.py::test_inventory_simulator__apply__duplicate_key_returns_the_original_result` | pass |
| 6 | 〃 | Distinct updates apply separately | `test_apply.py::test_distinct_updates_apply_separately` | pass |
| 7 | The inventory simulator supports scripted scenarios | Reject scenario drives fallout | `test_apply.py::test_reject_scenario_returns_tmf_409`; fallout side: `test_inventory_sync_security.py::test_classification_end_to_end_permanent_reject_marks_failed_with_fallout`; cloud: reject+retry leg | pass |
| 8 | 〃 | Timeout scenario exercises retries | `test_apply.py::test_timeout_scenario_applies_and_withholds`; cloud: timeout leg | pass |
| 9 | 〃 | Late-confirm scenario exercises the polling fallback | `test_apply.py::test_late_confirm_scenario_defers_application`; `test_apply.py::test_late_confirm_retry_during_delay_returns_original`; cloud: late-confirm leg | pass |
| 10 | 〃 | Same seed replays identically | `test_determinism.py::test_same_inputs_produce_the_same_sequence`; `test_determinism.py::test_item_id_is_deterministic` | pass |
| 11 | The inventory simulator's state and update history are retrievable | Inventory item is retrievable by id | `test_data_endpoints.py::test_retrieve_item_by_id`; contract: `test_inventory_simulator_contract.py::test_inventory_simulator__retrieve__item_by_id_shows_state_and_order_item` | pass |
| 12 | 〃 | Update history is paginated | `test_control_api.py::test_update_history_is_paginated`; contract: `test_inventory_simulator_contract.py::test_inventory_simulator__history__paginated_with_totals` | pass |
| 13 | 〃 | Reset clears state | `test_control_api.py::test_reset_clears_state`; contract: `test_inventory_simulator_contract.py::test_inventory_simulator__reset__clears_state` | pass |
| 14 | The inventory simulator control API is admin-protected | Unauthenticated caller is rejected | `test_control_api.py::test_unauthenticated_control_call_is_401`; contract: `test_inventory_simulator_contract.py::test_inventory_simulator__control__missing_token_is_tmf_401` | pass |
| 15 | 〃 | Caller without the admin role is forbidden | `test_control_api.py::test_non_admin_is_403`; contract: `test_inventory_simulator_contract.py::test_inventory_simulator__control__non_admin_is_tmf_403_no_state_change` | pass |
| 16 | 〃 | Admin is authorized | `test_control_api.py::test_admin_is_authorized`; contract: `test_inventory_simulator_contract.py::test_inventory_simulator__control__admin_selects_scenario` | pass |
| 17 | The inventory simulator publishes its API description and conformant payloads | Deployed API matches the published description | `test_inventory_simulator_contract.py::test_inventory_simulator_api_conforms_to_contract` (Schemathesis generated suite vs `contracts/openapi/simulators/inventory.yaml`) | pass |
| 18 | 〃 | Accepted payloads conform to the TMF schemas | `test_inventory_tmf_conformance.py` (recorded + outbound bodies validate against the published TMF637/638/639 schemas, with mutation checks) | pass |

**All 52 scenarios map to at least one passing local test.** The real-AWS
integration legs (cloud-marked, pending deploy) supplement the dispatch- and
event-dependent scenarios.

---

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| inventory-sync unit | `uv run pytest services/inventory-sync/tests -q` | 219 | 0 | 0 | ~2 s |
| inventory-simulator unit | `uv run pytest simulators/inventory/tests -q` | 84 | 0 | 0 | ~5 s |
| inventory-sync contract (Schemathesis + explicit) | `uv run --with schemathesis pytest tests/contract/test_inventory_sync_contract.py -q` | 51 | 0 | 0 | ~110 s |
| inventory-simulator contract (Schemathesis + explicit) | `uv run --with schemathesis pytest tests/contract/test_inventory_simulator_contract.py -q` | 39 | 0 | 0 | ~25 s |
| TMF637/638/639 conformance | `uv run --with jsonschema pytest tests/contract/test_inventory_tmf_conformance.py -q` | 19 | 0 | 0 | ~2 s |
| inventory-sync security | `uv run pytest tests/security/test_inventory_sync_security.py -q` | 46 | 0 | 0 | ~1 s |
| inventory-simulator security | `uv run pytest tests/security/test_inventory_simulator_security.py -q` | 31 | 0 | 0 | ~1 s |
| security — full dir (regression) | `uv run pytest tests/security -q` | 160 | 0 | 2 (cloud) | ~14 s |
| real-AWS integration (written, pending deploy) | `uv run pytest tests/integration/test_inventory_sync_dev.py -q` | 0 | 0 | 14 (cloud-marked) | — |

Contract-suite check exclusions (documented in each module's docstring, per
the CPQ/identity precedent): `unsupported_method` (the router answers a TMF
404 for undeclared methods), `ignored_auth` (the harness injects a verified
caller; JWT content verification is proven in py-common), `positive_data_acceptance`
(ST202 — the `fields=` allow-list, the unassigned resource seed and the
simulator's API-key/SSRF-guard controls reject schema-valid requests by design),
`negative_data_rejection` (ST201 — the lenient collection filters, defect
TEST-IS-1/TEST-IS-3), `status_code_conformance` for the three simulator apply
operations (defect TEST-IS-2) and `not_a_server_error` for `updateSimConfig`
(defect TEST-IS-4).

---

## Coverage

Line coverage on the changed packages (unit suites; the contract/security
suites exercise the same code and add further coverage):

| Package | Lines % | Threshold | Notes |
|---|---|---|---|
| `inventory_sync` (services/inventory-sync) | **93%** | 80% ✅ | 1418 stmts, 102 miss; every module ≥81% (lowest: projection 81%, hub_adapter 82%) |
| `inventory_simulator` (simulators/inventory) | **89%** | 80% ✅ | 840 stmts, 91 miss; every module ≥77% (callback 77%, deps 77% — the send-time guard / lazy-client paths) |

---

## Defects

| Id | Severity | Scenario / area | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| TEST-IS-1 | minor | Collection filters (`inventoryType` enum, `orderId`/`orderItemId`/`siteId` minLength) are not validated — a schema-violating filter value returns 200 with an empty page, while the `state` filter is validated (400). Inconsistent enforcement of the declared constraints (ST201). No injection surface (the value is a bound parameter — T-7 holds). | `uv run --with schemathesis pytest tests/contract/test_inventory_sync_contract.py -k "GET /inventoryUpdate"` (ST201) | a schema-violating filter is rejected (400) like `state`, or the contract relaxes the declarations | 200 with an empty page | `services/inventory-sync/src/inventory_sync/updates.py` (and projection/fallout list handlers) | backend-developer |
| TEST-IS-2 | minor | The three simulator **apply** operations answer a TMF-shaped **400** the contract does not declare (a non-object JSON body fails `parse_request` *before* the API-key check; a missing order item reference / missing `Idempotency-Key` also 400). Documented: 201/202/401/409/500. | `curl -X POST .../tmf-api/productInventory/v4/product -d '[null, null]'` → 400 | the apply operations declare `BadRequest` | 400 undeclared (ST103) | `contracts/openapi/simulators/inventory.yaml` (applyProductUpdate/applyServiceUpdate/applyResourceUpdate) | technical-designer |
| TEST-IS-3 | minor | The simulator's list filters (`orderId` minLength, `inventoryType` enum) are not validated — same lenient-filter class as TEST-IS-1 (ST201). | `uv run --with schemathesis pytest tests/contract/test_inventory_simulator_contract.py` (ST201 on listUpdates/listItems) | a schema-violating filter is rejected, or the contract relaxes the declarations | 200 with an empty page | `simulators/inventory/src/inventory_simulator/router.py` (list handlers) | backend-developer |
| TEST-IS-4 | minor | `PUT /_sim/inventory/config` with a schema-valid tiny `failureRate` (below ~1e-100, e.g. `3.5e-208`) passes the handler's `0.0 <= v <= 1.0` validation and then crashes the DynamoDB serialization with `decimal.Underflow` — contained as a 500 (ST101). | `curl -X PUT .../_sim/inventory/config -d '{"failureRate": 3.5e-208}'` | the value is clamped/rounded or the serialization failure maps to a 400 | 500 on valid input | `simulators/inventory/src/inventory_simulator/store.py` (`put_config`) / `router.py` (`_put_config_core`) | backend-developer |
| TEST-IS-5 | **major (deploy-stage dependency, raised — not a test defect)** | The deployed `Galaxy-dev-InventorySync` stack sets `GALAXY_HUB_SEAM='stub'`, but `inventory_sync.deps.get_hub_seam()` raises `RuntimeError` for any seam other than `http` and the test-scoped stub is never bundled (only `src/` ships). The deployed component therefore **accepts but does not dispatch** — the instruction stays `accepted` (the sweeper re-raises). This blocks the dispatch-dependent legs of task 9.3 (happy-path confirmation, reject→fallout, timeout/late-confirm, the type events, termination, the assignment-switch redirect) against the current dev deploy, and contradicts design §14 / task 9.3 ("full flows against the deployed stack … passes against dev") vs Migration Plan step 0 ("until changes 6–7, the build uses the test-scoped stub"). | n/a (runtime, post-deploy) | the dev deploy dispatches (seam `http` + `GALAXY_HUB_URL`, i.e. change 7's hub, or a stack fix) | the deployed Lambda cannot dispatch | `infra/lib/inventory-sync-stack.ts` (`GALAXY_HUB_SEAM: 'stub'`) + `services/inventory-sync/src/inventory_sync/deps.py` (`get_hub_seam`) | **factory arbitration** (devops-engineer / backend-developer / technical-designer) — board red-flag **m-0345** |

TEST-IS-1…4 are minor contract-hygiene / robustness findings recorded with
justification (the contract suites pass locally with the documented check
exclusions). TEST-IS-5 is the one **major** item: it is a deploy-stage
dependency raised as a red-flag (m-0345) for factory arbitration, **not** a
defect in the group-9 test work — task 9.3 is explicitly a post-deploy task and
is left unticked.

### Pre-existing findings (outside this change — recorded, not blockers)

- **CPQ TMF622 conformance suite broken (board red-flag m-0344):**
  `tests/contract/test_cpq_tmf622_conformance.py` fails 19/20 standalone on
  this branch — `dce4e9e` (add-product-ordering, m-0280) changed
  `build_product_order()` / `build_cancel_product_order()` signatures
  (dropped `creation_date`) without updating the conformance test. Not caused
  by add-inventory-sync; the group-9 suites are green. Owner: backend-developer.
- **Root `uv run pytest` basename collision:** the root run (testpaths
  `services packages tests`) hits an `import file mismatch` between
  `services/health/tests/test_handler.py` and `packages/py-common/tests/test_handler.py`
  (pre-existing; reproduced with the group-9 files removed). The established
  convention (prior test reports) and the CI gate (`scripts/workspace-tasks.mjs`)
  run pytest **per workspace / per directory**, which is green. Recorded for
  the record; not a group-9 defect.

---

## Dependency audits (task 9.5)

- **pip-audit (uv workspace):** `uv run --with pip-audit pip-audit` →
  **"No known vulnerabilities found"** in all third-party dependencies. The
  only skips are the first-party `galaxy-*` workspace packages (not on PyPI —
  expected, not auditable).
- **npm audit (npm workspaces):** `npm audit` → **22 vulnerabilities
  (1 low, 18 moderate, 3 high)**, all in **dev tooling**, none in shipped
  runtime code, all **pre-existing** (`package-lock.json` unchanged since the
  prior change; add-inventory-sync adds no npm dependency):
  - `@fission-ai/openspec` (high) → `skills` → `tar` (node-tar advisories) —
    the **pinned** OpenSpec CLI (AGENTS.md §3 pins 2.3.0);
  - the `jest` chain (moderate) via `glob` / `minimatch` / `test-exclude` —
    the test framework;
  - `aws-cdk-lib` (low) via `minimatch` — the IaC tooling.

  **Justification (recorded per task 9.5):** the only offered fix is
  `npm audit fix --force`, which **downgrades** `@fission-ai/openspec` from the
  pinned 2.3.0 to 2.0.0 (a breaking change conflicting with AGENTS.md §3).
  These are dev-time-only attack surfaces (build/test/IaC tooling, not
  production runtime); the showcase posture is to record rather than force a
  breaking downgrade of a pinned tool. No shipped-code vulnerability.

---

## Agent evals

N/A — this change delivers **no agents/MCP tools/UI** (proposal scope; the
contract is kept as the future AgentCore Gateway tool surface for change 12,
and the UIs are changes 19–23). There are no `agents/<agent>/evals/` sets to
run for add-inventory-sync.

---

## Verdict rationale

- **Every one of the 52 spec-delta scenarios maps to at least one passing
  local test** (unit / contract / security); the dispatch- and event-dependent
  scenarios additionally have real-AWS integration legs written (cloud-marked,
  pending deploy).
- **All group-9 suites are green** (219 + 84 unit, 109 contract, 77 security);
  the full security directory is green (160 passed, 2 cloud-skipped).
- **Coverage ≥ 80%** on both changed packages (93% / 89%).
- **Audits:** pip-audit clean; npm audit findings recorded with justification
  (dev tooling, pre-existing, breaking fix conflicts with the pinned openspec).
- **No open blocker/major defect in the group-9 test scope.** The one major
  item (TEST-IS-5, the hub-seam deploy dependency) is a flagged risk for
  factory arbitration (m-0345), not a test defect; task 9.3 is a post-deploy
  task and is left unticked as the handoff directs.

**PASS** for group 9 (test hardening). Task 9.3 remains pending the deploy
stage (task 11.1) and a resolution of the hub-seam dependency (m-0345).
---

## Regression verification — review-cycle-1 fix batch (REV-IS-1..6 + SEC-IS-01)

Run: 2026-12-07 10:03 UTC · branch `change/add-inventory-sync` · HEAD `7df916e`
(input: fix commits 8330996, fc82a02, ee4b102, d0e81ba, 159e65f, 75d0f8d, 13198d9;
board m-0363 red-flag + m-0364 review-request)

**Verdict: PASS** — the fix batch broke nothing; every fix is pinned by a
passing test; the pre-existing test-helper defect (m-0363) is fixed.

### m-0363 — the `_secret_scopes` Fn::Join test-helper fix (test-engineer)

`tests/security/test_inventory_simulator_security.py::_secret_scopes` crashed
on the current synth output because CDK emits secret ARNs as intrinsic
functions (`Fn::Join` with a `Ref` part; the consumer/sweeper policies carry a
**bare dict**, not a list — `list(dict)` yielded the key `"Fn::Join"`). Fix:
a new `_flatten_intrinsic` helper concatenates the literal parts of
`Fn::Join`/`Fn::Sub` (the secret path always rides them; `Ref` becomes a
`<intrinsic:...>` placeholder) and single-dict `Resource` values are wrapped
before iteration. The TM-IS-01/TM-IS-04 assertions now read the real ARNs and
**pass against the synthesized templates** — the security property holds as
built: the simulator role reads only its API key + the registry callback
secret (never the receiver secret); of the inventory-sync functions only the
API role reads the receiver secret; consumer/sweeper hold the M2M scope only.
No production code touched (tests + report only).

### Fix-batch regression tests (all pass)

| Finding | Pinning test(s) | Result |
|---|---|---|
| REV-IS-1 / SEC-IS-01 (M2M bearer on the hub seam) | `services/inventory-sync/tests/test_hub_adapter.py::test_http_seam_sends_m2m_bearer_on_invoke_and_poll`, `::test_http_seam_without_token_provider_sends_no_bearer`, `::test_deps_get_hub_seam_wires_m2m_token_provider` | pass |
| REV-IS-2 (sent/retry events from the committed row) | `test_dispatch.py::test_accepted_outcome_marks_sent` (sent event carries the bumped attempts + externalRef); `test_updates.py::test_operator_retries_a_failed_update` (retry sent event attempts reset to 0) | pass |
| REV-IS-3 (SoT external_ref persisted on inline confirm) | `test_dispatch.py::test_completed_outcome_confirms_inline` (instruction `external_ref` stamped; type event id = SoT item id, no projection-id fallback); `test_updates.py::test_operator_retries_a_failed_update` (retry-of-never-established case) | pass |
| REV-IS-4 (configurable hub-seam read timeout) | `test_hub_adapter.py::test_http_seam_default_timeout_below_function_timeout`, `::test_http_seam_timeout_from_env`, `::test_http_seam_invalid_timeout_env_raises` | pass |
| REV-IS-5 (sweeper docstring) | docstring-only; no test surface (verified in the diff) | n/a |
| REV-IS-6 (simulator apply uses the validated correlation) | `simulators/inventory/tests/test_data_endpoints.py::test_apply_uses_validated_correlation_not_raw_header`, `::test_apply_passes_valid_correlation_header_through` | pass |

Targeted run of the 11 pinning tests: **11 passed**.

### Full local suites (re-run)

| Suite | Command | Passed | Failed | Skipped |
|---|---|---|---|---|
| inventory-sync unit | `uv run pytest services/inventory-sync/tests -q` | 225 | 0 | 0 |
| inventory-simulator unit | `uv run pytest simulators/inventory/tests -q` | 86 | 0 | 0 |
| contract (Schemathesis + explicit, both) | `uv run --with schemathesis pytest tests/contract/test_inventory_sync_contract.py tests/contract/test_inventory_simulator_contract.py -q` | 90 | 0 | 0 |
| TMF637/638/639 conformance | `uv run --with jsonschema pytest tests/contract/test_inventory_tmf_conformance.py -q` | 19 | 0 | 0 |
| security — full dir | `uv run pytest tests/security -q` | 160 | 0 | 2 (cloud) |
| inventory-sync + simulator security (the 77-suite) | `uv run pytest tests/security/test_inventory_sync_security.py tests/security/test_inventory_simulator_security.py tests/security/test_secret_inspection.py -q` | 79 | 0 | 2 |
| lint (change scope) | `uv run ruff check` + `ruff format --check` on `services/inventory-sync`, `simulators/inventory`, the change's tests | clean | — | — |
| types | `uv run mypy --strict src` — simulator: clean; inventory-sync: 9 pre-existing pydantic `import-untyped` artifacts (identical class to product-ordering's 20; recorded in review-code) | — | — | — |
| specs | `npx openspec validate add-inventory-sync --strict` | valid | — | — |

Coverage re-measured on the changed packages: `inventory_sync` **93%**
(1442 stmts), `inventory_simulator` **89%** (842 stmts) — both ≥ 80%.

**Repo-wide lint note (pre-existing, not from this batch):** a root
`uv run ruff check .` reports 182 errors — the identical count at `ff7fb3d`
(before the fix batch) and in files this change never touched (packages/,
scripts/, other changes' tests). The CI gate (`scripts/workspace-tasks.mjs`)
runs ruff/mypy/pytest **per Python workspace**, which is green for both
changed workspaces. Recorded for the record; not a regression.

### Defects

None new. TEST-IS-1..5 stand as recorded above (minor contract-hygiene
findings + the m-0345 deploy-stage dependency, unchanged by this batch).
M-0363 (test-helper defect) is **fixed** — closed in-thread on the board.

**PASS** — regression verified; ready for code-reviewer re-review (m-0364).

---

## Real-AWS integration re-run — deploy-2 harness fix (task 9.3)

Run: 2026-12-08 ~04:37 UTC · branch `change/add-inventory-sync` · HEAD `3d01d13` + harness-fix commit
Command: `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_inventory_sync_dev.py -q`
Environment: dev (us-east-2), all 18 `Galaxy-dev-*` stacks healthy (deploy-report, devops, 7938c49). Seam flip verified live on the API function: `GALAXY_HUB_SEAM='http'` + `GALAXY_HUB_URL` = the IntegrationHub `ApiUrl`.

**Verdict: CHANGES_REQUESTED** — the deploy-2 harness defect is fixed and the suite now runs end-to-end against dev: **9 passed / 1 skipped / 4 failed**. No leg fails on a harness error any more; the 4 failures + 1 skip are blocked by two **product/deploy** defects (TEST-IS-6 empty hub registry — primary; TEST-IS-7 listener-activation 503 — secondary). Task 9.3 stays unticked until the suite is green.

### Harness fix (deploy-2, test-engineer — tests/ scope only, no production code touched)

The deploy-2 run (5 pass / 9 fail) attributed all 9 failures to `_get_instruction` returning `is_call`'s 3-tuple while callers unpack 2. The re-run showed the bug class was wider — **five** instances, all in `tests/integration/test_inventory_sync_dev.py`:

| # | Location | Bug | Fix |
|---|---|---|---|
| 1 | `_get_instruction` | returned `is_call`'s 3-tuple `(status, body, headers)`; 4 call sites unpack 2 → `ValueError: too many values to unpack` | unpack and return `(status, parsed)` |
| 2 | `_assignment` | declared `tuple[int, Any]` but returns the 3-tuple (callers unpack 3 — runtime OK, type annotation wrong) | annotation corrected to `tuple[int, Any, dict[str, str]]` |
| 3 | `test_unauthorized_assignment_change_is_forbidden` | direct `is_call` unpacked as 2 → `ValueError` (this was the 9th deploy-2 failure, mis-attributed to `_get_instruction`) | unpack 3 |
| 4 | `test_cancel_before_dispatch_cancels_without_a_call` | `current, _ = _get_instruction(...)` bound the **int status** to `current` → `AttributeError: 'int' object has no attribute 'get'` (latent — masked by #1's `ValueError`) | `current_status, current = ...` + status assert |
| 5 | `test_cancel_after_dispatch_is_past_ponr` | same as #4 (`after` bound to the int status) | `after_status, after = ...` + status assert |

After the fixes the helper convention is consistent: `_get_instruction` → `(status, resource)`, matching `_wait_for_instruction_state` and the async leg. `ruff check` + `ruff format --check` clean; 14 tests collect.

### Suite result (final run)

`9 passed, 1 skipped, 4 failed in 400s`. Every leg executes against the deployed stack; none fails on a harness error.

| Leg | Result | Cause |
|---|---|---|
| auth-a no-token 401 | pass | — |
| auth-b non-operator 403 | pass | — |
| auth-c submitter M2M 201 | pass | — |
| 11 unauthorized assignment 403 | pass (was harness bug #3) | — |
| 10a assignment collection | pass | — |
| 10b assignment read + switch | pass | stamps the new system id; the dispatch **redirect** to the new system is pending TEST-IS-6 |
| 7 cancel before dispatch | **skip** | the instruction dispatches immediately (seam live) and reaches `failed` (TEST-IS-6) before the cancel → the leg's own skip guard fires |
| 8 cancel after dispatch (PONR) | pass* | *the wait accepts `sent/confirmed/failed`; it got `failed` (TEST-IS-6). Cancel-of-`failed` → 409 `PastPointOfNoReturn` holds, but the `sent` scenario is not exercised until dispatch works |
| 1 happy-path + events | **fail** | TEST-IS-7 (503 at listener registration, before dispatch) |
| 9 termination + events | **fail** | TEST-IS-7 (same) |
| 3+4 reject → fallout → retry | **fail** | TEST-IS-6 — `lastError: "no live registry entry 'inventory-simulator'"` |
| 5 timeout same-key | pass* | *vacuous — the leg's assertion is gated on `confirmed`; the instruction failed on TEST-IS-6, so `applied ≤ 1` holds trivially |
| 6 late-confirm polling | **fail** | TEST-IS-6 — state `failed`, never `confirmed` |
| 2 async same-key | pass | — |

### Defects (new)

| Id | Severity | Scenario / area | Repro | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| TEST-IS-6 | **major** | All dispatch-dependent legs (happy-path confirm, reject→fallout, timeout, late-confirm, cancel-after-dispatch, assignment-switch redirect) | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_inventory_sync_dev.py -k reject` | the instruction dispatches to the simulator and confirms | the hub returns `no live registry entry 'inventory-simulator'`; the instruction → `failed` | integration-hub system registry (empty) — design › Migration Plan step 4 ("register it in the hub registry … as the source of truth") was not executed at deploy | **devops-engineer** — register the simulator via the hub management API **and codify it** (seed migration or runbook step) so a fresh deploy works |
| TEST-IS-7 | minor | happy-path + termination event legs (listener registration) | full-suite run; `POST /tmf-api/event/v4/hub` with `component=inventory-sync` | 201 registration | intermittent `503 DeliveryActivationTimeout` ("Delivery rule not verified active within the activation window") — recurred in 3/3 suite runs on both listener legs; a standalone 3-attempt probe returned 201/201/201 | `services/event-hub/src/event_hub/provisioning.py` (rule-activation wait window) | backend-developer (event-hub) — investigate the activation window / retry convergence; related to the m-0082 EventBridge free-plan eventual-consistency caveat |

TEST-IS-6 evidence: `GET <hub>/tmf-api/integrationHubManagement/v5/integrationSystem?limit=50` → `X-Total-Count: 0`, `{"integrationSystem": []}` — the registry holds **no** systems at all (neither `inventory-simulator` nor the `inventory-simulator-2` the assignment-switch leg names). The seam itself is verified working: `GALAXY_HUB_SEAM='http'` + `GALAXY_HUB_URL` on the live API function, and dispatch reaches the hub (the error is the hub's `UNKNOWN_SYSTEM`, not a seam failure).

**Not papered over:** the registry was **not** populated by the test engineer. Registering the simulator is design step 4's deploy obligation; doing it by hand from the suite would mask the gap and a fresh deploy would fail identically. The dispatch legs cannot be meaningfully verified until devops registers (and codifies) the entry — after which this suite re-runs to confirm the full path.

### What is proven vs. pending against dev

- **Proven (real passes):** the full auth surface (401 / 403 / submitter M2M), handler-side Cedar on commands and the assignment, the assignment collection / read / replace with the switch stamping the new system id, the dual-entry idempotency guard across the sync + async (SQS) entry, and the TMF error shapes — all against the real Cognito / Verified Permissions / DSQL / SQS stack.
- **Pending (TEST-IS-6):** every dispatch-dependent scenario — confirmation, projection-after-confirm, fallout + operator retry, timeout same-key, late-confirm polling, cancel-after-dispatch PONR (the `sent` case), termination, the type state-change events, and the assignment-switch dispatch redirect.
- **Pending (TEST-IS-7):** the two event legs' listener registration (happy-path, termination).

---

## Real-AWS integration final run — deploy-1 + deploy-2 harness fixes (task 9.3)

Run: 2026-12-08 ~08:40 UTC · branch `change/add-inventory-sync` · HEAD `b0796ea`
Command: `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_inventory_sync_dev.py -q`
Environment: dev (us-east-2), 18 stacks healthy; hub registry entry live (TEST-IS-6 closed, m-0384), dispatch-400 fixed (m-0389), simulator idempotency fixed (m-0391, deploy-3).

**Verdict: PASS — the real-AWS integration suite is green: 13 passed / 0 failed / 1 skipped in 146 s.** Task 9.3's cloud-suite criterion is met (the factory ticks 9.3 on this result).

### Harness fixes (test-engineer — tests/ scope only, no production code touched; commit `b0796ea`)

| Defect | Bug | Fix |
|---|---|---|
| deploy-1 (happy-path event leg) | the leg read the product state at `data.state`/`data.status`, but the contract (`contracts/asyncapi/inventory-sync.yaml`, ProductStateChangeEvent) places it at `data.event.product.status`; the event was emitted correctly all along | extraction path corrected to `data.event.product.status`; the event wait is additionally scoped by the envelope `orderid` extension (stronger than before — the leg now proves *its own order's* event) |
| deploy-2 (timeout + late-confirm legs) | `len(applied) <= 1` counted **all** simulator records with the shared `orderItemId="1"`; the module-scoped simulator reset lets earlier legs' applied records accumulate, inflating the count (both legs passed in isolation) | the assertion is scoped per-leg: `_sim_updates(..., order_id=order_id)` (server-side filter) + a client-side `u.get("orderId") == order_id` check. Assertion strength unchanged (`<= 1`), now proving exactly what the scenario claims: at most one applied change **for this order** |

### Per-leg summary (final run)

| Leg | Result |
|---|---|
| auth-a no-token 401 / auth-b non-operator 403 / auth-c submitter M2M 201 | pass |
| 11 unauthorized assignment 403 · 10a assignment collection · 10b assignment read + switch | pass |
| 7 cancel before dispatch | skip — the leg's own guard: with the seam live the instruction dispatches immediately and reaches a terminal state before the cancel; the pre-dispatch cancel path is proven by the unit/contract suites |
| 8 cancel after dispatch (PONR 409) | pass |
| 1 happy-path lifecycle + projection + both events (deploy-1) | **pass** — `data.event.product.status == "active"` on the order-scoped event |
| 9 termination after confirmation + event | pass |
| 3+4 reject → fallout → operator retry → confirmed (deploy-3 simulator fix) | pass |
| 5 timeout same-key, at most one applied (deploy-2) | **pass** — non-vacuous: the instruction reached `confirmed` and the per-order applied count is ≤ 1 |
| 6 late-confirm polling fallback, applied once (deploy-2) | **pass** — reached `confirmed`; per-order applied count ≤ 1 |
| 2 async same-key, no second instruction | pass |

### Defect status

- **TEST-IS-6 (major):** closed — registry registered + codified (m-0384, `scripts/register-inventory-simulator.py`); dispatch verified end-to-end by this run.
- **TEST-IS-7 (minor, m-0381):** did **not** recur in this run (listener registration succeeded on both event legs; also absent from the deploy-report 9.2 run). Remains open with backend-developer/event-hub as a known intermittent activation-window issue — not a blocker for this verdict.
- TEST-IS-1..4: unchanged minor contract-hygiene findings (documented check exclusions).
- No new defects. No product failure observed in any leg.

**PASS** — cloud-suite verdict flipped to PASS. Ready for factory to tick task 9.3 and proceed.
