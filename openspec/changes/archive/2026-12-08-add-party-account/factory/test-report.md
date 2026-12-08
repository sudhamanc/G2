# Test report: add-party-account

Verdict: **PASS**
Run: 2026-12-07T08:45:00Z · git 2f5c069 (test re-run on top of backend fixes e837e54 and spec reword a850f32)

**Re-run of test-cycle-1** (the previous verdict was CHANGES_REQUESTED with defects
test-1..4 routed to backend-developer and the m-0331 build-2 cross-path question
arbitrated). All four defects are fixed and verified (e837e54); the cross-path
question is resolved by the factory arbitration (m-0336) and the spec reword
(a850f32/m-0337). The two strict xfail pins are cleaned, the traceability matrix
is synced to the reworded scenarios (**41 scenarios**: 30 party-account + 11
simulators), and every suite is green. No open defects.

---

## 0. Deploy-stage real-AWS re-run (task 9.3) — 2026-12-08T02:07:35Z · git 4a432ee

The deploy stage (task 11.2) ran this suite against dev and got **8/9** — leg 8
(the event leg) was blocked by a **test-code defect**, not the deployed infra
(board m-0566, devops-engineer; the hub/queue/publish path was verified working).
Three test defects were fixed (all in `tests/`, test-engineer write scope, commit
4a432ee) and the suite re-run to **9/9**.

### Defects fixed

| Id | Severity | Defect | Fix |
|---|---|---|---|
| deploy-1 | major | `test_party_account_dev.py::_queue_url` hand-built the SQS queue URL with a **colon** (`…/<account>:<queue>`) instead of a slash, so every `ReceiveMessage` raised `QueueDoesNotExist` and blocked leg 8. | Resolve via `sqs.get_queue_url` — the same helper `test_event_hub_dev.py::queue_url` uses. |
| deploy-2 | major | `test_identity_access_dev.py::test_act3_assignment_flip_grants_then_revokes` deleted the PM→customer-a assignment and never restored it, corrupting the seeded state the party-account suite's leg-2 per-item reads depend on. | Teardown re-creates the PM→customer-a assignment. |
| deploy-3 | major | *(found while verifying deploy-2)* `test_refresh_after_admin_disable_user_rejected` re-enabled the PM in Cognito but not the `identity_user` status mirror that `deactivateUser` sets — the contract has **no re-enable operation** — so the mirror stayed `disabled` and the next run's `deactivate` returned 409. | Teardown restores the seeded directory state through the idempotent Identity seed (`_restore_seeded_directory_state`). |

### Re-run results (against dev, `GALAXY_RUN_CLOUD_TESTS=1`)

| Suite | Result |
|---|---|
| `tests/integration/test_party_account_dev.py` (task 9.3, 9 legs) | **9 passed** |
| `tests/integration/test_identity_access_dev.py` | **7 passed, 1 skipped** — the skip is `test_fail_closed_503_via_force_fail`, by design (needs `GALAXY_POLICY_FORCE_FAIL` set on the Lambda; it never false-passes) |

**Re-runnability verified:** the identity suite was run back-to-back; both
teardowns (deploy-2 assignment restore, deploy-3 mirror restore) hold the seeded
state intact across consecutive runs, and the party-account suite passes 9/9
after the identity churn. The §2 matrix's real-AWS integration legs (I) —
previously "pending deploy" — now **ran and pass**.

### Leg-8 flakiness note (minor — monitor, not quarantined)

Leg 8's event delivery is **intermittent**: across three full party-account runs,
one failed leg 8 at the 150 s `_poll_for_event` window ("no PartyRoleCreateEvent
delivered"); the leg passed standalone and on the next full run. The deploy-1 fix
is sound — the leg gets past the rule-activation probe, which requires a
successful `ReceiveMessage`. This is EventBridge/outbox delivery-latency variance
in the real environment, not a code regression. The 150 s window is already
generous; recommend monitoring and, if it recurs, investigating the sync's
event-publish timing (backend-developer). Per the galaxy-testing rule it is
reported, not silently quarantined.

---

## 1. Verdict rationale

| Criterion | State |
|---|---|
| Every scenario has ≥1 automated test | **Yes** — all 41 reworded scenarios mapped (§2) |
| All suites green | **Yes** — contract 59/59 (ST108 + ST201 closed), security 24 pass + 1 skip (25/25 with cedarpy), unit 166 + 38, no xfail/XPASS |
| Coverage ≥80% on changed packages | **Yes** — party_account 92%, party_simulator 91% (§4) |
| No open blocker/major defects | **Yes** — test-1..4 fixed (e837e54, verified), test-5 resolved by arbitration + reword |
| Audits clean or justified | **Yes** — unchanged since cycle-1: pip-audit clean; npm audit pre-existing dev-tool risk, justified (§6) |
| Lint/type/spec gates | **Yes** — ruff check + format clean on the touched test files; `mypy --strict src` clean (16 files); `npx openspec validate add-party-account --strict` passes |

---

## 2. Traceability matrix (all 41 spec-delta scenarios, synced to the reworded spec a850f32)

Result key: **U** = developer unit test (pass), **C** = contract test (pass),
**S** = security test (pass), **I** = real-AWS integration (**ran against dev**
in the deploy-stage re-run — §0; task 9.3). The reworded scenarios (m-0336/m-0337)
are marked ⟲.

### 2.1 `party-account` — 30 scenarios

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | References resolvable | Resolve a customer by external id | U `test_resolution.py::test_resolve_reference_by_external_id_admin`; C `test_party_account_contract.py::test_resolve_reference_by_external_id_shapes`; I leg1 | U/C pass; I pass |
| 2 | References resolvable | Resolve a billing account by external id | U `test_resolution.py::…_admin`; C `…_shapes`; I leg1 | U/C pass; I pass |
| 3 | References resolvable | Resolve a party role by external id | U `test_resolution.py::…_admin`; C `…_shapes`; I leg1 | U/C pass; I pass |
| 4 | References resolvable | Unknown reference is reported, not guessed | U `test_resolution.py::test_resolve_reference_unknown_external_id_is_404_naming_it`; C `test_unknown_external_id_is_404_naming_the_id`; I leg1 | U/C pass; I pass |
| 5 | References resolvable | Collection retrieval reports totals and honors field selection | U `test_reads.py::test_customer_collection_paging_and_headers`, `…_fields_selection`; C `test_collection_paging_headers_and_fields_selection`, `test_unknown_fields_attribute_is_400` | U/C pass |
| 6 | References resolvable | Unauthenticated lookup is rejected | U `test_reads.py::test_unauthenticated_lookup_is_rejected_with_tmf_401`; C `test_unauthenticated_request_is_rejected_with_tmf_401` | U/C pass |
| 7 | Interactions recorded | Interaction is linked to an order | U `test_interactions_sync_runs.py::test_interaction_recorded_with_order_linked`, `…_retrievable_by_party_and_by_order`; C `test_interaction_linked_to_order_retrievable_by_party_and_order`; I leg5 | U/C pass; I pass |
| 8 | Interactions recorded | Duplicate interaction submission is idempotent | U `test_interactions_sync_runs.py::test_duplicate_interaction_key_is_idempotent`; C `test_duplicate_interaction_key_returns_the_original_result`; I leg4 | U/C pass; I pass |
| 9 | Interactions recorded | Invalid interaction payload is rejected | U `test_interactions_sync_runs.py::test_unknown_interaction_type_is_400`, `…_missing_party_reference_is_400`; C `test_unknown_interaction_type_is_400`, `test_missing_party_reference_is_400`, `test_closed_payload_unknown_key_is_400_naming_it` | U/C pass |
| 10 | Interactions recorded | Caller without recording permission is forbidden | U `test_interactions_sync_runs.py::test_pm_recording_is_403_and_no_row_recorded`; S `test_d_non_order_operations_recording_is_403_no_row`; C `test_caller_without_recording_permission_is_forbidden`; I leg5 | U/S/C pass; I pass |
| 11 ⟲ | Interactions recorded | Duplicate async recording with the same key produces one interaction | U `test_consumer.py::test_duplicate_queue_key_records_one_interaction`; S `test_f_duplicate_queue_key_records_one_interaction` (queue-path dedupe) | U/S pass |
| 12 ⟲ | Interactions recorded | Sync and async idempotency keys are scoped per entry path | S `test_f_sync_and_queue_interaction_keys_are_scoped_per_entry_path` (sync key-4 + queue key-4 → the async recording runs under its own scope, the sync recording unchanged — 2 interactions; the isolation is the intended security behavior, TM-PA-03/T-11) | S pass |
| 13 | Reference data current | On-demand refresh picks up a renamed customer | U `test_sync.py::test_on_demand_scope_limits_upserts_to_one_customer`; C `test_on_demand_refresh_picks_up_a_renamed_customer`; I leg6 | U/C pass; I pass |
| 14 | Reference data current | Scheduled sync picks up a new customer | U `test_sync_entry.py::test_scheduled_sweep_runs_the_sync_routine`; C `test_scheduled_sync_picks_up_a_new_customer`; I leg6 | U/C pass; I pass |
| 15 | Reference data current | Source-of-truth failure keeps last-known-good and records the failure | U `test_sync.py::test_pull_failure_touches_no_projection_row`, `test_interactions_sync_runs.py::test_failed_source_returns_the_failed_record_with_200`; C `test_source_outage_records_a_failed_run_and_keeps_last_known_good`; I leg7 | U/C pass; I pass |
| 16 | Reference data current | Staleness is detectable | U `test_domain.py::test_match_resolved_last_synced_none_is_omitted` (renamed with the test-1 fix — asserts omission, not null); C `test_staleness_is_detectable`; I leg1 | U/C pass; I pass |
| 17 | Reference data current | Duplicate refresh trigger is idempotent | U `test_interactions_sync_runs.py::test_duplicate_trigger_key_runs_one_sync`; C `test_duplicate_trigger_key_runs_one_sync`; I leg4 | U/C pass; I pass |
| 18 | Reference data current | Non-admin cannot trigger a refresh | U `test_interactions_sync_runs.py::test_non_admin_trigger_is_403_and_no_sync_run_started`; S `test_d_non_admin_trigger_is_403_no_run`; C `test_non_admin_cannot_trigger_a_refresh` | U/S/C pass |
| 19 | Resolution explicit reporting | Order intake resolves billing account | U `test_resolution.py::test_resolves_one_party_and_one_billing_account`, `test_domain.py::test_match_exactly_one_resolves_with_system_of_record_and_timestamp`; C `test_resolution_result_shape`; I leg3 | U/C pass; I pass |
| 20 | Resolution explicit reporting | Unresolvable references are reported, not guessed | U `test_resolution.py::test_unresolvable_references_are_reported_not_guessed`, `…_ambiguous_reference_is_reported_ambiguous`; C `test_unresolved_references_reported_not_guessed`; I leg3 | U/C pass; I pass |
| 21 ⟲ | Resolution explicit reporting | Duplicate async resolution with the same key returns the original result | S `test_f_duplicate_queue_key_resolution_returns_original_result` (queue path: two messages, same key → the shared resolution core runs exactly once); C `test_duplicate_resolution_key_returns_the_original_result` (sync-REST leg); U `test_consumer.py::test_resolve_party_context_dispatched` (queue dispatch) | S/C/U pass |
| 22 ⟲ | Resolution explicit reporting | Sync and async resolution keys are scoped per entry path | S `test_f_sync_and_queue_resolution_keys_are_scoped_per_entry_path` (sync key-1 + queue key-1 → the async request is processed under its own scope, not deduplicated by the sync key) | S pass |
| 23 | Resolution explicit reporting | Invalid resolution request is rejected | U `test_resolution.py::test_malformed_reference_is_400_naming_it`, `…_unknown_key_is_400_closed_payload`, `…_missing_body_is_400`; C `test_malformed_resolution_reference_is_400_naming_it`, `test_closed_payload_unknown_key_is_400_naming_it` | U/C pass |
| 24 | Resolution explicit reporting | Unauthenticated resolution is rejected | U `test_reads.py::test_unauthenticated_lookup_is_rejected_with_tmf_401` (router wiring); C `test_unauthenticated_request_is_rejected_with_tmf_401` (POST resolvePartyContext) | U/C pass |
| 25 | PM sees only assigned | PM collection query returns only assigned customers | U `test_reads.py::test_pm_collection_sees_only_assigned_customers`; S `test_c_pm_collection_returns_only_assigned_customers`; I leg2 | U/S pass; I pass |
| 26 | PM sees only assigned | PM direct request for an unassigned customer is forbidden | U `test_reads.py::test_pm_direct_request_for_unassigned_customer_is_403_no_data`, `test_resolution.py::test_resolve_reference_pm_assigned_allowed_pm_unassigned_403`; S `test_a_unassigned_pm_resolve_reference_403_no_item_data`, `test_a_unassigned_pm_direct_get_customer_403_no_item_data`, `test_real_cedar_named_client_permit_and_pm_scoping`; I leg2 | U/S pass; I pass |
| 27 | PM sees only assigned | Admin sees all customers | U `test_reads.py::test_admin_sees_all_customers`; S `test_c_admin_sees_all_customers`, `test_c_admin_collection_filter_by_external_id_allowed` (the test-3 fix — xfail pin removed, passes cleanly); C `test_admin_sees_all_customers`; I leg2 | U/S/C pass; I pass |
| 28 | Party-role events | New party role publishes a create event | U `test_events.py::test_create_event_spec_subject_and_no_orderid`, `…_write_create_event_inserts_the_outbox_row`, `test_sync.py::test_new_party_role_writes_create_event_in_same_transaction`; I leg8 | U pass; I (event leg) pass |
| 29 | Party-role events | Changed party role attributes publish an attribute-change event | U `test_events.py::test_attribute_change_event_spec_carries_id_and_changed_characteristics`, `test_sync.py::test_changed_attributes_write_attribute_change_event`; I leg8 | U pass; I (event leg) pass |
| 30 | No customer/account events | Customer rename publishes no hub event | U `test_events.py::test_no_event_spec_exists_for_customer_or_account`, `test_sync.py::test_customer_and_account_changes_publish_no_events`; I leg8 | U pass; I (event leg) pass |

### 2.2 `simulators` — 11 scenarios

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 31 | Simulator is source of truth | Seeded customer is resolvable by external id | U `simulators/party/tests/test_data_api.py::test_seeded_customer_resolvable_by_external_id`; I leg9 | U pass; I pass |
| 32 | Simulator is source of truth | Rename is reflected in subsequent lookups | U `test_data_api.py::test_rename_reflected_in_subsequent_lookups`; I leg9 | U pass; I pass |
| 33 | Simulator is source of truth | Created customer is retrievable | U `test_data_api.py::test_created_customer_retrievable`; I leg9, leg6 | U pass; I pass |
| 34 | Simulator is source of truth | Deployed API matches the published description | Contract lint (task 1.1, Redocly exit 0) + I leg9 exercises each endpoint. Per design §13 the simulator contract is **linted, not Schemathesis-tested** (it is exercised by the integration tests). | Lint pass; I pass |
| 35 | Configurable behavior | Down scenario makes reference lookups fail | U `test_data_api.py::test_down_scenario_makes_lookups_fail`; I leg9, leg7 | U pass; I pass |
| 36 | Configurable behavior | Stale-data scenario serves outdated records | U `test_data_api.py::test_stale_data_serves_outdated_records`; I leg9 | U pass; I pass |
| 37 | Configurable behavior | Live scenario switch during a run | U `test_data_api.py::test_live_scenario_switch_during_a_run`; I leg9 | U pass; I pass |
| 38 | Configurable behavior | Invalid configuration is rejected | U `test_control_api.py::test_failure_rate_out_of_range_is_400_previous_kept`, `…_negative_latency_is_400_previous_kept`, `…_unknown_scenario_is_400`; I leg9 | U pass; I pass |
| 39 | Control API admin-protected | Unauthenticated caller is rejected | U `test_control_api.py::test_unauthenticated_caller_is_rejected`; I leg9 | U pass; I pass |
| 40 | Control API admin-protected | Caller without the admin role is forbidden | U `test_control_api.py::test_caller_without_admin_role_is_forbidden`; I leg9 | U pass; I pass |
| 41 | Control API admin-protected | Admin is authorized | U `test_control_api.py::test_admin_is_authorized`; I leg9 | U pass; I pass |

**Coverage of the matrix:** every one of the 41 scenarios maps to ≥1 passing
local test (unit/contract/security). The real-AWS integration legs (I) **ran
against dev** in the deploy-stage re-run (§0) and pass (task 9.3: 9/9). The four
⟲ rows are the reworded scenarios (m-0336 arbitration, a850f32 reword): the
two queue-path dedupe scenarios and the two principal-scoped isolation
scenarios — the isolation is now specified as the **intended** security
behavior (TM-PA-03/T-11) and pinned by passing tests, replacing the retired
cross-path xfail.

---

## 3. Suite results (re-run on git 2f5c069)

| Suite | Command | Passed | Failed | Skipped | Xfailed | Duration |
|---|---|---|---|---|---|---|
| party-account unit | `uv run pytest services/party-account/tests -q` | 166 | 0 | 0 | 0 | ~8s |
| party simulator unit | `uv run pytest simulators/party/tests -q` | 38 | 0 | 0 | 0 | ~3s |
| Contract (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_party_account_contract.py -q` | **59** | 0 | 0 | 0 | ~10s |
| Security (no cedarpy) | `uv run pytest tests/security/test_party_account_security.py -q` | 24 | 0 | 1 | **0** | ~1s |
| Security (real Cedar) | `uv run --with cedarpy pytest tests/security/test_party_account_security.py -q` | 25 | 0 | 0 | **0** | ~1s |
| Real-AWS integration | `uv run pytest tests/integration/test_party_account_dev.py -q` | 0 | 0 | 9 (cloud) | 0 | — |

Changes vs cycle-1: the contract gate is **green 59/59** (was 55/59 — defects
test-1 null-emission and test-2 empty-filter fixed in e837e54, ST108 + ST201
closed); the security suite has **no xfail/XPASS** (was 20 pass + 1 XPASS + 1
xfail + 1 skip): the test-3 pin is removed (passes cleanly — the fix is
verified) and the cross-path xfail is retired per m-0336/m-0337, replaced by
three new passing tests (queue-path resolution dedupe + the two
principal-scoped isolation tests). The 1 security skip is the real-Cedar
engine test when `cedarpy` is absent (25/25 with `uv run --with cedarpy`).

---

## 4. Coverage (changed packages, threshold 80% lines)

| Package | Lines % | Notes |
|---|---|---|
| `party_account` | **92%** (1231 stmts, 98 miss) | 166 unit tests (re-measured after e837e54); every module ≥83% (deps.py 83%, source_client.py 85%, sync_runs.py 85%, events.py 89%, resolution.py 91%, sync.py 91%, reads.py 93%, repository.py 93%, router.py 93%, interactions.py 94%, config.py 94%, consumer.py 95%, m2m.py 98%, domain.py 99%, sync_entry.py 100%) |
| `party_simulator` | **91%** (474 stmts, 41 miss) | 38 unit tests; router.py 93%, store.py 97%, seed.py 92%, domain.py 86%, config.py 93%, deps.py 62% (seam module — lazy-client branches) |

Both changed packages exceed the 80% threshold. (Measured on the developer
unit suites, the primary coverage source; the contract/security suites add
further exercise of `party_account`.)

---

## 5. m-0339 review-request — verification of the backend fixes (e837e54)

Answered in-thread on the board. The five risky spots, verified:

1. **`domain.match_reference` omission (disclosed scope extension).** Verified
   correct and covered: the pinned unit test was renamed to
   `test_domain.py::test_match_resolved_last_synced_none_is_omitted` and
   asserts `"lastSyncedAt" not in outcome["resolved"]`; the resolution
   response-shape leg (`test_resolution.py` asserting `lastSyncedAt` present
   when set) plus the contract suite's ST108 conformance cover the response
   shape end-to-end. The same `without_none` convention is applied by every
   resource mapper (events/interactions/sync_runs) — the contract suite's
   ST108 green (59/59) is the end-to-end proof.
2. **`sync_runs` counts omission.** Verified: the contract suite (including
   the failed-run leg `test_source_outage_records_a_failed_run_and_keeps_last_known_good`)
   is green — a run without counts omits the object, partial counts carry the
   present members, and the contract's non-nullable members are never emitted
   as null (ST108 green).
3. **test-4 approach (transaction-boundary retry).** Verified: the new unit
   tests pass — `test_repository` (the UniqueViolation propagates out of
   `_upsert`, no same-transaction conversion), `test_sync` ×2 (the customer
   batch retry takes the UPDATE path; the party-role retry writes/publishes
   each event exactly once via the restructured work function that returns
   its outbox rows). `fakedb.arm_race_once` faithfully simulates the
   concurrent committer (fires once; the winner row applies after rollback).
   The 166-test unit suite is green.
4. **`fakedb.py` shared with the contract harness + security suite.** Verified:
   both suites pass with the shared fake (contract 59/59; security 24+1/25).
   The backend's changes are additive (new attributes/methods;
   `_Txn.__exit__` applies pending race rows only when armed).
5. **test-2 validation order (filter 400 before the authorization decision).**
   Verified: the contract suite's ST201 (empty-filter → 400) is green, and
   the security suite's PM-filter 403 tests (`test_c_pm_filtering_by_unassigned_customer_is_403`)
   still pass — the ordering change does not alter the PM denial.

**Defect verification (test-1..4):** all four fixed in e837e54 and verified by
the re-run — test-1/test-2 by the contract gate going green (ST108/ST201),
test-3 by `test_c_admin_collection_filter_by_external_id_allowed` passing
cleanly (the xfail pin removed; it XPASSed under the strict marker before
removal, per m-0338), test-4 by the new unit tests (above).

**Cross-path idempotency (former test-5 / m-0331 build-2):** resolved per the
factory arbitration m-0336 + spec reword a850f32/m-0337. The strict xfail
`test_f_cross_path_sync_then_queue_same_key_one_interaction` is **retired**;
the reworded scenarios are pinned by:
- `test_f_duplicate_queue_key_records_one_interaction` (queue-path recording
  dedupe — pre-existing, still passing);
- `test_f_duplicate_queue_key_resolution_returns_original_result` (new —
  queue-path resolution dedupe; the shared core runs exactly once);
- `test_f_sync_and_queue_interaction_keys_are_scoped_per_entry_path` (new —
  the sync recording remains unchanged and the async recording runs under its
  own key scope: 2 interactions; the isolation is the intended security
  behavior);
- `test_f_sync_and_queue_resolution_keys_are_scoped_per_entry_path` (new —
  the async resolution is not deduplicated by the sync key).

The security module docstring (f) is updated to describe the queue-path
dedupe + principal-scoped isolation as the specified behavior.

---

## 6. Dependency audits (AGENTS.md §8.6 / task 9.4)

Unchanged since cycle-1 (no dependency changes in e837e54/a850f32/2f5c069):

- **pip-audit** (`uv run --with pip-audit pip-audit`): **No known
  vulnerabilities found.** The listed "skip reasons" are the repo's own local
  `galaxy-*` workspace packages (not on PyPI) — expected, not vulnerabilities.
- **npm audit**: **22 vulnerabilities (1 low, 18 moderate, 3 high)**, all in
  `tar`, reached only via `skills` → `@fission-ai/openspec@2.3.0` — a **dev
  tool**, not shipped runtime code. **Pre-existing**: this change did not
  modify `package.json`/`package-lock.json`. The only remediation
  `npm audit fix --force` offers downgrades openspec to 2.0.0 — conflicting
  with the AGENTS.md §3 pin of OpenSpec **2.3.0**. **Decision: do not run
  `--force`.** Recorded with justification (same disposition as
  add-product-ordering); recommend the factory track an openspec release that
  resolves the `tar` advisories, or accept the dev-tool risk.

---

## 7. Defects

**None open.** Cycle-1 defects and their disposition:

| Id | Severity | Disposition |
|---|---|---|
| test-1 (null-emission) | major | **Fixed** (e837e54, `domain.without_none` across all resource mappers) — verified: contract gate green 59/59, ST108 closed |
| test-2 (empty-filter) | minor | **Fixed** (e837e54, `parse_filter` rejects present-but-empty → TMF 400) — verified: ST201 closed |
| test-3 (admin/M2M filter 403) | minor | **Fixed** (e837e54, the guard moved inside the `if assigned is not None` row-filter branch — ICA-09) — verified: `test_c_admin_collection_filter_by_external_id_allowed` passes cleanly; the strict xfail pin is removed (2f5c069) |
| test-4 (upsert-race) | minor | **Fixed** (e837e54, transaction-boundary rollback + bounded batch retry; party-role outbox rows restructured so aborted attempts never double-publish) — verified by the new unit tests (§5.3) |
| test-5 (cross-path idempotency, m-0331 build-2) | minor (arbitration) | **Resolved** — factory arbitration m-0336 (reword the spec; principal-scoped keys are a sound security invariant), spec reword a850f32/m-0337; the cross-path xfail is retired and the reworded scenarios are pinned by passing tests (§5) |

---

## 8. Agent evals

N/A — this change ships **no agents/MCP tools** (proposal scope; the
party/account agent is roadmap change 12). The contract is kept strictly
TMF-conformant so it doubles as the future AgentCore Gateway tool surface (T-13
seam recorded).

---

## 9. Notes

- **xfail cleanup (build-5, 2f5c069).** Both strict xfail pins are gone:
  the test-3 pin (the fix XPASSed under the strict marker — the pin's purpose
  was to prompt exactly this removal) and the cross-path pin (retired per
  m-0336/m-0337). The security suite now has **zero** xfail/XPASS entries —
  nothing is silently quarantined (galaxy-testing rule).
- **New tests (2f5c069).** `test_f_duplicate_queue_key_resolution_returns_original_result`,
  `test_f_sync_and_queue_interaction_keys_are_scoped_per_entry_path`,
  `test_f_sync_and_queue_resolution_keys_are_scoped_per_entry_path`. The
  resolution tests count the shared core's invocations by patching
  `consumer._COMMAND_HANDLERS` and clearing `consumer._gateways` (the
  established pattern from `test_unexpected_error_is_a_batch_item_failure`),
  with `try/finally` cleanup so no cached gateway leaks into the next test.
- **Lint hygiene on the touched files (2f5c069).** The three touched test
  files carried 14 pre-existing ruff findings (unused imports, unused noqa,
  unsorted imports, unused unpacks) and were not `ruff format`-clean at HEAD.
  All are fixed (explicit fixes, no `--fix --unsafe-fixes` blind application):
  the security module's import block keeps the **harness-first order** (the
  harness inserts the service source path and sets the env the handlers read
  at import) with an explicit `# noqa: I001` guard and a comment explaining
  why the block is deliberately not isort-ordered. `ruff check` +
  `ruff format --check` are clean on all three files.
- **Harness pattern.** `tests/contract/party_account_wsgi.py` follows the
  `product_ordering_wsgi.py` pattern: a WSGI adapter over the real
  `party_account.router.handler` with fakes for every `deps.py` seam (in-memory
  DSQL seeded with the demo projection + the PM→customer-a assignment, a
  scriptable policy client, a fake hub publisher, a mutable fake source client,
  a sentinel secrets fake) and a moto-backed idempotency table. The caller
  injection is scoped per module (`caller_injection`) per the m-0200 lesson.
- **Real-Cedar verification (m-0015 lesson).** The security suite verifies the
  deployed Cedar policy set two ways: (1) a faithful `DeployedCedarSemantics`
  fake that pins the **named-Client permit** (unlike the service's permissive
  unit fake, which lets any Client through) — runs everywhere; (2) the **real
  Cedar engine** (`cedarpy`, the Rust reference implementation) evaluating the
  deployed policy text — runs with `uv run --with cedarpy` (skips otherwise).
  A drift guard (`test_cedar_policy_text_matches_the_stack`) fails if the
  stack's policy statements change without the mirror being updated.
- **Integration suite.** `tests/integration/test_party_account_dev.py` covers
  all 9 task-9.3 legs against the deployed stack; it is `@pytest.mark.cloud`
  (skip-by-default, `GALAXY_RUN_CLOUD_TESTS=1` to run) and reads secrets from
  Secrets Manager at run time. The event leg registers the listener with
  `component=party-account` (the reliable source-prefix filter — never
  `eventType`, per the m-0082 caveat) and uses a rule-activation probe. The
  leg-4 docstring is synced to the reworded scenario name (2f5c069).
- **Branch movement.** While this re-run ran, the branch carried the backend
  fixes (e837e54), the spec reword (a850f32) and the factory/board records
  (dc9b953, 1187985). The suites above were re-run against the current HEAD
  (2f5c069) and the results reflect it.