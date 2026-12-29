# Test report: add-appointment-flowback

Verdict: **PASS** (no defects in the change under test; the two dev-suite
fixture defects m-2216 and m-3095 raised by tech-writer were fixed in the
prior Stage 9 run and are verified still fixed here — see Defects; the
2026-12-16 pre-existing out-of-scope PM contract red suite is **green** on
main — see Suites).
Validation receipt: `6167c3f4-fa15-4493-b743-5437509c601e:1` (specDigest
`03b132ceb89f15340d976ad7baedaa167ff6f619cd0c81acd8872384a8fe7b39`; checked
before preparing tests and again after the runs — unchanged)
Implementation digest: `18cbe00044cad5ecd2964455880a9e26f1e4e2d7fe2dd278f7fdec874ebf21cd`
(checked with `evidence digest` immediately before and immediately after the
suite runs — identical)
Run: 2026-12-28T22:00:04Z · git sha: 03d4002e (base `change/add-appointment-flowback`;
working tree holds the landed tm-1 requirement, the RC-1/RC-2 backend fixes,
the contract reconciliation and docs refresh, plus the test-only edits; this
re-run adds no production change)

**Reason for this re-run:** the base merge moved the implementation digest
from `23fdcfb7…57d7` (the prior PASS) to `18cbe000…f21cd` after `main`
advanced with `3d768a93` (build/deploy/runtime perf) and `04985684`
(roadmap Writes scoping), merged into the branch as `9ac002b8`. **No
production change came from this stage** — the re-run re-verifies the same
delivered code and tests at the current digest and refreshes this report.
All suite counts, coverage figures and scenario mappings are unchanged from
the prior PASS; every cited test name (68) was re-confirmed present in the
tree and every suite re-run green.

Scope: Stage 9 re-test at the current digest. Oracle:
`specs/integration-hub/spec.md` (3 requirements, **8 scenarios**) +
`specs/project-management/spec.md` (5 requirements, **14 scenarios**,
including "Native mutations of externally sourced appointments are refused"
and its 3 scenarios) = **22 scenarios**; `design.md` › Test design hooks,
`## Review focus` in `tasks.md`, `factory/threat-model.md` (tm-1 landed;
tm-2/tm-3 folded into the build, tm-4 devops).

**Test-stage additions (prior Stage 9 run, test files only):** the three D8
scenario tests in `services/project-management/tests/test_appointment_flowback_guard.py`;
the two fixture fixes in `tests/integration/test_appointment_flowback_dev.py`
(m-2216: one minimal valid `Operation`; m-3095: registry entry created/ensured
before the mapping, then activate). This re-run modified **no** test file —
only this report. No production code, contracts, docs, specs, design or tasks
were modified.

---

## Traceability

Every `#### Scenario:` in both deltas (8 hub + 14 PM) maps to ≥1 named
**passing** test, plus the D8/tm-3 hooks, the RC-1/RC-2 reconciliation tests
and the `## Review focus` rows. Tests marked **deploy-gated** are the 7 legs
of `tests/integration/test_appointment_flowback_dev.py` (`@pytest.mark.cloud`
— collected and skipped by default, 7 skipped; they run at task 11.1 after a
deploy).

Test-location shorthand: **notif** = `services/integration-hub/tests/test_notifications.py`;
**reg** = `services/integration-hub/tests/test_registry.py`;
**m2m** = `services/integration-hub/tests/test_m2m.py`;
**mig** = `services/integration-hub/tests/test_migrations.py`;
**flow** = `services/project-management/tests/test_flowback.py`;
**fc** = `services/project-management/tests/test_flowback_consumer.py`;
**guard** = `services/project-management/tests/test_appointment_flowback_guard.py`;
**appt** = `services/project-management/tests/test_appointments.py` (delivered, unmodified);
**ext** = `packages/py-common/tests/test_envelope_extensions.py`;
**contract** = `tests/contract/test_appointment_flowback_contract.py`;
**hubcontract** = `tests/contract/test_integration_hub_contract.py` (delivered, unmodified);
**pmcontract** = `tests/contract/test_project_management_contract.py` (delivered, unmodified);
**dev** = `tests/integration/test_appointment_flowback_dev.py` (deploy-gated).

### integration-hub delta (3 requirements, 8 scenarios)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| H1 | Notifications received + authenticated | Endpoint accepts a signed notification | notif `test_signed_booking_is_accepted_and_published_once` (200 `accepted`); dev `test_dev_notification__signed_booking_is_accepted_and_redelivery_acks_duplicate` (deploy-gated) | PASS |
| H2 | Published as one event | Booked appointment notification is published as one event | notif `test_signed_booking_is_accepted_and_published_once` (exactly one envelope; `AppointmentCreateEvent`, hub source, `systemid`/`externalid`/`correlationid`, no `orderid`); notif `test_valid_participant_and_place_are_published_in_the_closed_shape` (RC-1 closed participant/place shape in the published payload); contract `test_code_envelopes_validate_against_the_asyncapi_schemas`; ext `test_component_extensions_are_merged_into_the_envelope` | PASS |
| H3 | Published as one event | Reschedule notification is published as a state-change event | notif `test_reschedule_publishes_a_state_change_event` (`AppointmentStateChangeEvent` + new window + `externalid`); contract `test_asyncapi_payload_consts_and_required_extensions` (both message consts) | PASS |
| H4 | Published as one event | Mapping update takes effect without redeploy | notif `test_mapping_activation_takes_effect_without_redeploy` (activate v2 → the very next delivery carries the mapping's fields; no-cache active-version read) | PASS |
| H5 | Invalid rejected without publishing | Re-delivered notification is not published twice | notif `test_redelivered_notification_is_not_published_twice` (first `accepted`, second `duplicate`, one envelope, one row); notif `test_notification_id_derivation_fixture` (derived stable id converges); notif `test_dedupe_hit_republishes_an_unpublished_row` (503 → retry → republish-once); notif `test_publish_failure_is_503_with_rows_committed`; dev duplicate leg (deploy-gated) | PASS |
| H6 | Invalid rejected without publishing | Notification from an unregistered system is rejected | notif `test_unregistered_system_is_404` + `test_registered_without_declaration_is_404` (404 TMF Error, zero envelopes); dev `test_dev_notification__unknown_system_is_rejected_404` (deploy-gated) | PASS |
| H7 | Invalid rejected without publishing | Unsigned notification is rejected | notif `test_unsigned_notification_is_401` (401, nothing mapped/audited/published); notif `test_shared_helper_verifies_identically_for_both_routes` (valid/tampered/stale/future/unsigned — both routes identical); dev `test_dev_notification__unsigned_notification_is_rejected_401` (deploy-gated) | PASS |
| H8 | Invalid rejected without publishing | Payload failing the active mapping is rejected and audited | notif `test_mapping_failure_is_rejected_and_audited` (400 `InvalidNotificationPayload` + audit row `outcome=rejected_mapping` + `payload_hash` + correlation id + zero envelopes); notif `test_malformed_participant_or_place_is_rejected_at_ingress` (RC-1 closed-model failure → 400 + audit + zero envelopes); notif `test_size_bound_is_checked_before_evaluation` (256 KB → 400 `PayloadTooLarge` pre-evaluation); notif `test_rejected_rows_with_nulls_are_distinct`; dev `test_dev_notification__oversized_body_is_rejected_400` (deploy-gated) | PASS |

### project-management delta (5 requirements, 14 scenarios)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| P1 | Flow back into the single view | Externally booked appointment appears in the project's appointment list | guard `test_external_row_appears_in_the_list_with_attribution` (attribution + `X-Total-Count`/`X-Result-Count` counting both rows); fc `test_create_notification_creates_the_appointment` (window/participants/place/category, `created_by = system:ext-sched`); dev `test_dev_flowback__external_booking_appears_in_the_pm_list_with_attribution` (deploy-gated) | PASS |
| P2 | Flow back into the single view | Redelivered notification does not duplicate the appointment | fc `test_duplicate_event_id_acks_with_no_effect` (eventId dedupe); fc `test_redelivery_with_a_fresh_event_id_updates_never_double_creates` (match backstop); dev re-delivery leg (deploy-gated) | PASS |
| P3 | Flow back into the single view | Unassigned project manager cannot see the external appointment | guard `test_unassigned_pm_gets_403_with_no_data` (403 TMF Error, no data, zero new policy — D11); dev `test_dev_flowback__unassigned_pm_cannot_see_external_appointment` (deploy-gated) | PASS |
| P4 | Unresolvable rejected + audited | Notification for an unknown project is rejected and audited | fc `test_unknown_project_is_rejected_and_audited` (no appointment, one `project_flowback_rejection` row `project-unresolvable` + correlation id, ack, no announcement); fc `test_unknown_site_is_rejected_and_audited` (`site-unresolvable`, project-scoped) | PASS |
| P5 | Lifecycle updates the single view | External reschedule is visible without re-entry | fc `test_external_reschedule_is_visible_in_the_subsequent_list` (confirmed record + reschedule → the next list read returns the new window); fc `test_applied_reschedule_publishes_nothing` (DB row + zero events); flow `test_confirmed_reschedule_applies_the_d7_bound` (policy); flow `test_initialized_reschedule_applies` | PASS |
| P6 | Lifecycle updates the single view | External completion flows back | fc `test_completion_applies_publishes_one_state_change_event_with_carried_correlation` (state `completed` + `completed_at`); flow `test_confirmed_forward_transitions_apply[completed]` | PASS |
| P7 | Lifecycle updates the single view | External cancellation removes it from upcoming appointments | fc `test_external_cancellation_flows_back_and_leaves_the_upcoming_view` (`cancelled` + `cancelled_at` + the delivered upcoming selection excludes it, with the pre-cancellation inclusion pinned); flow `test_confirmed_forward_transitions_apply[cancelled]` | PASS |
| P8 | Lifecycle updates the single view | Backward state transition is refused and recorded | fc `test_backward_transition_is_refused_and_recorded` (record unchanged, rejection row `state-transition-not-allowed`, ack, no event); flow `test_confirmed_backward_transition_is_refused` + `test_terminal_state_signals_are_refused_or_no_op` + `test_terminal_reschedule_is_refused` (policy, every closed reason) | PASS |
| P9 | Announced as events | External completion publishes a state-change event | fc `test_completion_applies_publishes_one_state_change_event_with_carried_correlation` (exactly one, appointment id as subject, `completed` payload, inbound correlation id carried — D9) | PASS |
| P10 | Announced as events | First ingestion publishes a create event once | fc `test_first_ingestion_publishes_a_create_event_once` (exactly one; re-apply publishes none); fc `test_create_notification_creates_the_appointment` (create event shape) | PASS |
| P11 | Announced as events | Rejected flowback publishes nothing | fc `test_rejected_flowbacks_publish_nothing` (parameterized over the closed reason set: project-unresolvable, site-unresolvable, initial-state-not-allowed, state-transition-not-allowed, terminal-reschedule-not-allowed — zero outbox rows, zero events) | PASS |
| P12 | Native mutations of externally sourced appointments are refused (tm-1, landed) | Native PATCH of an externally sourced appointment is refused | guard `test_d8_external_confirmed_patch_window_is_refused_409` (external `confirmed`, PATCH new window → 409 TMF Error `code` `409`, `reason` `StateConflict`, message naming `ext-sched`/`ext-appt-1`, window/state/source unchanged, zero events/outbox); guard `test_native_patch_on_an_external_record_is_refused_409`; dev `test_dev_flowback__native_patch_on_external_record_is_refused_409` (deploy-gated) | PASS |
| P13 | Native mutations of externally sourced appointments are refused (tm-1, landed) | Native cancellation of an externally sourced appointment is refused | guard `test_d8_external_confirmed_status_cancel_is_refused_409` (external `confirmed`, PATCH `status: cancelled` → 409 `409`/`StateConflict`, record remains `confirmed` with no `cancelled_at`, source unchanged, zero events/outbox) | PASS |
| P14 | Native mutations of externally sourced appointments are refused (tm-1, landed) | Same native mutation on a natively sourced appointment succeeds | guard `test_d8_native_initialized_patch_window_succeeds_200` (native `initialized`, PATCH new window → 200 with the new window, state `initialized`, source `native`, zero events); guard `test_native_patch_on_a_native_record_is_unchanged`; delivered `appt` suite (unmodified, green inside the 790) | PASS |

### Design/test-hook rows (task 9.1) + threat-model carry-forwards

| # | Hook | Test(s) | Result |
|---|---|---|---|
| D8 (design hook) | Native mutation of an externally sourced appointment is refused (design D8 / Handlers › 4) — now backed by the landed ADDED requirement (P12–P14) | guard `test_d8_external_confirmed_patch_window_is_refused_409`, `test_d8_external_confirmed_status_cancel_is_refused_409`, `test_d8_native_initialized_patch_window_succeeds_200`, `test_native_patch_on_an_external_record_is_refused_409`, `test_native_patch_on_a_native_record_is_unchanged`; dev `test_dev_flowback__native_patch_on_external_record_is_refused_409` (deploy-gated) | PASS |
| tm-3 (mass-assignment) | Merge-patch carrying the three readOnly source fields on a native record | guard `test_source_fields_cannot_be_set_via_merge_patch` (parameterized over `source`/`sourceSystemId`/`sourceExternalRef` — 400 naming the key, row unchanged, zero events) | PASS |
| tm-2 (rate-limit posture) | Ingress rate-limit documented posture (6.3 outcome) | Verified the committed paragraph: `services/integration-hub/README.md` › "Rate limiting and health checks" › "Inbound notification ingress — accepted rate-limit posture (tm-2…)" (no app-level bucket — callback-receiver parity; API Gateway throttling backstop; floods observable via `hub_notification`; identical re-deliveries effect-free) | PASS |
| tm-4 (sweeper quarantine) | Sweeper quarantine alarm covers `hub_outbox` | devops task 8.5 (group 8, commit 65d3aa70 — alarm description table-agnostic per m-1952); deploy-stage evidence is the 11.1 smoke item — **not this stage's scope** | n/a (devops) |

### RC reconciliation rows (RC-1 closed participant/place ingress; RC-2 prefixed inbound refs)

| # | Change | Test(s) | Result |
|---|---|---|---|
| RC-1 (m-2207) | Closed participant/place model at hub ingress (and re-validated by the PM consumer; asyncapi `relatedParty`/`relatedPlace` `additionalProperties: false`) | notif `test_related_party_and_place_follow_the_closed_pm_shape` (participant requires non-empty `id` + `role`, `name` optional; place allows only `id`/`name`; extra keys forbidden); notif `test_malformed_participant_or_place_is_rejected_at_ingress` (parameterized: party-no-id, party-no-role, party-empty-id, place-extra-key → 400 + audit + zero envelopes); notif `test_valid_participant_and_place_are_published_in_the_closed_shape`; flow `test_initialized_place_change_applies`, `test_initialized_participants_change_applies`; contract `test_code_envelopes_validate_against_the_asyncapi_schemas` (valid envelopes carry only closed keys) | PASS |
| RC-2 (m-2204) | Inbound notification declaration must use the prefixed `<systemId>/<mappingId>` ref; forward-looking prefixed ref accepted before the mapping exists; direction/ownership checked when the mapping exists; operation refs unchanged | reg `test_inbound_bare_mapping_ref_is_rejected_at_save`, `test_inbound_bare_mapping_ref_patch_is_rejected`, `test_prefixed_forward_looking_inbound_mapping_is_accepted`, `test_existing_inbound_mapping_must_be_notification_direction`, `test_existing_inbound_mapping_of_another_system_is_rejected`, `test_operation_bare_mapping_refs_remain_accepted`; contract `test_hub_mapping_direction_widened_and_inbound_declaration` (prefixed example); dev fixture `flowback_seed` declares the prefixed `ext-sched/appointment-notification` | PASS |

### `## Review focus` rows (tasks.md)

| # | Focus | Test(s) | Result |
|---|---|---|---|
| RF-1 | Vendor re-sends the same appointment under a fresh notification/event id → one appointment, later state/window applied, no duplicate row, no second `AppointmentCreateEvent` | fc `test_redelivery_with_a_fresh_event_id_updates_never_double_creates`; fc `test_duplicate_event_id_acks_with_no_effect`; dev re-delivery leg (deploy-gated) | PASS |
| RF-2 | Client round-trips and sends a native PATCH carrying the readOnly `source`/`sourceSystemId`/`sourceExternalRef` fields on a native record → unchanged, zero events (400 naming the key) | guard `test_source_fields_cannot_be_set_via_merge_patch`; delivered `appt` suite green unmodified; guard `test_d8_*` for the external record | PASS |
| RF-3 | Vendor sends no explicit notification id → stable identity so identical re-delivery acks `200 {result: duplicate}` with no second event | notif `test_notification_id_derivation_fixture`; notif `test_redelivered_notification_is_not_published_twice`; notif `test_dedupe_hit_republishes_an_unpublished_row` | PASS |
| RF-4 | Update notification for a terminal external appointment (or reporting the state the record already has) → record unchanged, `project_flowback_rejection` row (`terminal-reschedule-not-allowed` / `state-transition-not-allowed`; same-state/no-field-change is a no-op), no event | flow `test_terminal_state_signals_are_refused_or_no_op`, `test_terminal_reschedule_is_refused`, `test_terminal_create_redelivery_is_a_no_op`, `test_initialized_same_state_is_a_no_op`, `test_confirmed_same_state_is_a_no_op`; fc `test_backward_transition_is_refused_and_recorded`, `test_rejected_flowbacks_publish_nothing` | PASS |
| RF-5 | Immediate publish fails after commit (`503`) and the external system retries → exactly one event (dedupe branch republish-once, conditional `UPDATE ... WHERE published_at IS NULL`, sweeper republishes an unpublished row) | notif `test_publish_failure_is_503_with_rows_committed`; notif `test_dedupe_hit_republishes_an_unpublished_row`; mig `test_outbox_files_derived_from_outbox_ddl` (hub_outbox statement-for-statement parity) | PASS |

### Fixture fixes verified (m-2216, m-3095 — test files only, prior Stage 9 run)

| # | Defect | Fix | Verification (re-confirmed this re-run) | Result |
|---|---|---|---|---|
| m-2216 (minor) | `flowback_seed` seeded `"operations": []`, which the delivered `SystemCreate` (`operations: list[Operation] = Field(min_length=1)`) rejects 400 at the deployed route | Registry entry carries one minimal valid `Operation`: `{"name": "bookAppointment", "method": "POST", "path": "/appointments", "completion": "sync"}` (the contract's externalScheduling example shape) | Dev suite collects and skips by default: `7 skipped` (collection exercises the fixture's model validation path) | PASS |
| m-3095 (major) | `flowback_seed` created the mapping before the `ext-sched` registry entry; `mappings.create_mapping` requires a live registry entry (`repository.load_system(conn, body.systemId) is None` → `400 UnknownReference`, `mappings.py:250-273`) | Reordered fixture: (1) callback secret → (2) ensure/create `ext-sched` entry (prefixed `inbound.notification.mapping = ext-sched/appointment-notification`, accepted as a forward-looking declaration when the mapping row is absent) → (3) create `proposed` mapping when absent → (4) activate when `proposed` | Delivered `services/integration-hub/tests/test_mappings_lifecycle.py` asserts the `UnknownReference` reason (green in the 383); `registry.py` `_check_inbound_mapping` returns early when the mapping is absent and `_check_mapping_ref(..., require_prefix=True)` accepts `ext-sched/appointment-notification` (green in the 383, e.g. `test_prefixed_forward_looking_inbound_mapping_is_accepted`). Prefixed ref, cloud marker and 7 legs kept. Suite: `7 skipped` | PASS |

---

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `services/integration-hub` (ruff + format + mypy clean; `pytest --cov=integration_hub`) | 383 | 0 | 0 | 8.3s |
| `services/project-management` (ruff + format + mypy clean; `pytest --cov=project_management`) | 790 | 0 | 0 | 9.7s |
| `packages/py-common` (ruff + format + mypy clean; `pytest --cov=galaxy_common`) | 437 | 0 | 0 | 8.0s |
| `tests/contract/test_appointment_flowback_contract.py` | 11 | 0 | 0 | 0.75s |
| `tests/contract/test_integration_hub_contract.py` (delivered, unmodified) | 90 | 0 | 0 | 28.1s |
| `tests/contract/test_project_management_contract.py` (delivered, unmodified) | 193 | 0 | 0 (9 xfailed, 3 xpassed) | 66.9s |
| ↳ same, appointment legs only (`-k "appointment or Appointment"`) | 25 | 0 | 0 | 6.3s |
| `tests/integration/test_appointment_flowback_dev.py` (deploy-gated, `@pytest.mark.cloud`) | 0 | 0 | 7 | 0.06s |

Contract runs: `uv run --with schemathesis pytest …` (schemathesis ephemeral;
lockfiles untouched). The dev suite skips by default without
`GALAXY_RUN_CLOUD_TESTS=1` + a deployed environment (group 8 infra is
committed; task 11.1 runs the 7 legs after the human-approved deploy).

**PM contract suite status:** the 24 pre-existing failures reported on
2026-12-16 are **no longer failures**. Main carries the parallel cluster's
m-2010 mitigation (`a581a8db`: xfail the contract-ahead-of-router Schemathesis
cases + count test) and the `add-project-documents-and-notes` implementation +
pin lift (`6d566f05`), so the full delivered suite runs **193 passed / 9
xfailed / 3 xpassed / 0 failed** — the 9 xfails are the remaining
contract-ahead-of-router pins in `tests/contract/conftest.py`, and the 3
xpasses are non-strict pinned cases whose implementation now exists (still
green). The appointment legs are 25/25 green and the change under test touched
none of the PM contract/harness files. This is a pre-existing suite outside the
change's scope, reported as observed — not a defect of this change.

---

## Coverage

Threshold: ≥ 80% line coverage on the changed packages (AGENTS.md §8.7).

| Package | Lines % | Changed-module figures (this re-run) |
|---|---|---|
| `integration_hub` | **83%** | `notifications.py` 86%, `m2m.py` **100%**, `receiver.py` 81%, `registry.py` 90%, `repository.py` 96%, `mappings.py` 85%, `deps.py` 79%, `router.py` 58% |
| `project_management` | **87%** | `flowback.py` 99%, `flowback_consumer.py` 84%, `appointments.py` 86%, `events.py` 96%, `repository.py` 92%, `reads.py` 95% |
| `galaxy_common` | **94%** | `events.py` 91% (the additive `extensions` branches covered end-to-end by the hub suite + the ext suite) |

Notes: `router.py` 58% is the **whole-router** figure (the suite exercises the
notification arm through `router.handler` — every branch of the contract's
response table — while many delivered routes are only partially exercised in
this suite; the contract suite drives them through the WSGI harness). The
package-level threshold (the gate) is met on all three packages; every module
this change added or materially changed is ≥ 80% except `deps.py` (79%, the
publisher seam — one lazy-init branch) and `router.py` (above).

---

## Operational evidence

No load generators or live environment were used in this stage (the showcase
is serverless and dev is not deployed under the factory; deploy automation is
off — `.factory/config.json` `stages.deploy: false`). Locally measured /
pinned evidence for the affected paths:

- **Invalid and unauthorized requests:** unsigned → 401 (`test_unsigned_notification_is_401`;
  both routes identical in `test_shared_helper_verifies_identically_for_both_routes`,
  covering tampered, stale and future-stamped signatures); unknown system and
  registered-without-declaration → 404 (`test_unregistered_system_is_404`,
  `test_registered_without_declaration_is_404`); malformed participant/place
  and mapping failures → 400 + audit row, zero envelopes
  (`test_mapping_failure_is_rejected_and_audited`,
  `test_malformed_participant_or_place_is_rejected_at_ingress`); oversized
  body (>256 KB) → 400 `PayloadTooLarge` before any evaluation
  (`test_size_bound_is_checked_before_evaluation`); unassigned PM → 403 with
  no data (`test_unassigned_pm_gets_403_with_no_data`); native mutation of an
  external appointment → 409 `StateConflict` (P12/P13).
- **Duplicate delivery and exactly-once:** identical re-delivery →
  `200 duplicate`, one envelope, one `hub_notification` row
  (`test_redelivered_notification_is_not_published_twice`); derived
  notification identity converges (`test_notification_id_derivation_fixture`);
  NULL-bearing rejected rows stay distinct under the unique index
  (`test_rejected_rows_with_nulls_are_distinct`); consumer eventId dedupe
  acks with no effect (`test_duplicate_event_id_acks_with_no_effect`); fresh
  eventId redelivery updates the one record
  (`test_redelivery_with_a_fresh_event_id_updates_never_double_creates`).
- **Timeouts, bounded retries and recovery:** publish failure after commit →
  `503 ServiceUnavailable` with rows committed, no internal retries beyond
  OCC (`test_publish_failure_is_503_with_rows_committed`); a retry landing on
  the dedupe branch republishes an unpublished row once, conditional
  `UPDATE … WHERE published_at IS NULL` (`test_dedupe_hit_republishes_an_unpublished_row`);
  `hub_outbox` derives statement-for-statement from `OUTBOX_DDL` so the
  sweeper covers it (`test_outbox_files_derived_from_outbox_ddl`); consumer
  transient failure releases the claim and reports the batch item
  (`test_transient_failure_releases_the_claim_and_reports_the_item`, DLQ
  after 5); malformed envelope / unknown hub type are permanent acks
  (`test_malformed_envelope_is_a_permanent_ack`,
  `test_unknown_hub_type_is_deduped_and_logged`).
- **Latency / throughput:** not measured locally. The affected path's
  deploy-time latency is bounded by the dev suite's flowback settle budget
  (`FLOWBACK_SETTLE_S = 240`, polling every 6s) and the request timeout
  (30s); live latency/throughput, the concurrent re-delivery bus-duplicate
  observation, the hub-registration second-CR idempotency and the `hub_outbox`
  quarantine alarm evidence are recorded at the 11.1 deploy gate — flagged as
  **missing live evidence, deploy-gated**, not a local failure.

---

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner | Status |
|---|---|---|---|---|---|---|---|---|
| m-2216 | minor | (dev-suite fixture) H1/H2 deploy leg provisioning | `cd services/integration-hub && uv run python -c "from integration_hub.registry import SystemCreate; SystemCreate.model_validate({'…','operations': []})"` | Entry with one valid op accepted (201) at POST /integrationSystem | Pre-fix: `operations: []` violates `min_length=1` → 400; fixture assert 201 fails | `tests/integration/test_appointment_flowback_dev.py` | test-engineer | **Fixed (prior Stage 9 run)** — one `bookAppointment` Operation added; model-validated; re-confirmed this re-run |
| m-3095 | major | (dev-suite fixture) H1–H8 deploy leg provisioning | `cd services/integration-hub && uv run pytest tests/test_mappings_lifecycle.py -q -k unknown` | Mapping created after a live registry entry; 201 | Pre-fix: mapping POST before the entry → 400 `UnknownReference` (`mappings.py:250-273`); fixture assert 201 fails | `tests/integration/test_appointment_flowback_dev.py` | test-engineer | **Fixed (prior Stage 9 run)** — fixture reordered entry → mapping → activate; suite collects, 7 skipped; re-confirmed this re-run |

No defect in the change under test. All 22 spec scenarios + D8/tm-3/RC-1/RC-2
hooks + 5 review-focus rows pass; no flaky tests observed (suites run once this
re-run on a stable tree; no timing-sensitive tests added — the D8 tests are
pure fakedb fixtures).

**Pre-existing note (out of scope, resolved on main):** the delivered
`tests/contract/test_project_management_contract.py` suite was red on
2026-12-16 (24 conformance failures + the operation-count test) because the
integrated PM contract was ahead of the router; main now carries the m-2010
xfail mitigation (`a581a8db`) and the parallel cluster implementation
(`6d566f05`), so the suite is green (193 passed / 9 xfailed / 3 xpassed /
0 failed, appointment legs 25/25). Reported for completeness, not a defect of
this change.

---

## Bounded design readings (board m-1869 — tested against delivered behavior)

1. **Registry inbound save-time direction check** (m-1869 item 1, refined by
   RC-2/m-2204): the direction/ownership check applies only when the
   referenced mapping exists; a not-yet-existing **prefixed** mapping ref is
   accepted as a forward-looking declaration (`test_prefixed_forward_looking_inbound_mapping_is_accepted`),
   a bare ref is rejected (`test_inbound_bare_mapping_ref_is_rejected_at_save`),
   and delivery-time `resolve_active_mapping` is the enforcement point
   (`test_mapping_activation_takes_effect_without_redeploy`). The dev suite's
   `flowback_seed` now provisions the entry (prefixed declaration) before the
   mapping — matching the delivered save-time rules.
2. **Flowback state machine from `initialized`** (m-1869 item 2): the design
   table's parenthetical (all four non-initialized states apply from
   `initialized`) is implemented and pinned by flow
   `test_initialized_forward_transitions_apply`; no spec scenario covers
   `initialized → completed` directly, so no spec conflict. Tested as
   delivered.

---

## Risky spots from the build review-request (m-1870) — verification notes

1. **Dedupe-hit convergence** — the sequential 503-then-retry path is pinned
   (notif `test_dedupe_hit_republishes_an_unpublished_row`: republish-once +
   `200 duplicate` + one row). Under *concurrent* re-delivery the unique key
   admits one winner and the losers' best-effort republish can duplicate the
   envelope on the bus — the documented at-least-once guarantee with consumer
   `eventId` dedupe (design › Security › Replay; asyncapi contract states
   consumers MUST dedupe). Not a defect; the concurrency leg is a deploy-smoke
   observation, not locally testable with the single-threaded fakedb.
2. **D8 guard ordering** (after Cedar, before any transaction) — pinned by
   guard `test_d8_external_confirmed_patch_window_is_refused_409`,
   `test_d8_external_confirmed_status_cancel_is_refused_409` (zero commits,
   zero events) + the unmodified delivered appointment suite; the landed
   requirement now makes the external-source guard a spec obligation.
3. **Flowback policy readings** — see m-1869 above; pinned as delivered.
4. **Registry inbound check** — see m-1869 + RC-2 above; pinned as delivered.
5. **`hub_outbox` parity with `OUTBOX_DDL`** — the build's
   `test_migrations.py` parity test (hub suite, green); sweeper coverage is the
   `GALAXY_OUTBOX_TABLES` config (devops 8.2).
6. **Consumer claim ordering** (claim-before-process, release on transient) —
   pinned by fc `test_transient_failure_releases_the_claim_and_reports_the_item`
   (claim released, batch-item failure → redelivery → DLQ after 5).

---

## Agent evals

No agents, MCP tools or model work in this change (proposal scope; design ›
MCP and agents) — **n/a**.

---

## Gates re-verified this re-run

- `services/integration-hub`: `uv run ruff check .` + `uv run ruff format --check .`
  clean; `uv run mypy --strict src` clean (20 files); `uv run pytest -q --cov=integration_hub`
  — **383 passed**, coverage 83%.
- `services/project-management`: `uv run ruff check .` + `uv run ruff format --check .`
  clean; `uv run mypy --strict src` clean (33 files); `uv run pytest -q --cov=project_management`
  — **790 passed**, coverage 87%.
- `packages/py-common`: `uv run ruff check .` + `uv run ruff format --check .`
  clean; `uv run mypy --strict src` clean (17 files); `uv run pytest -q --cov=galaxy_common`
  — **437 passed**, coverage 94%.
- `uv run --with schemathesis pytest tests/contract/test_appointment_flowback_contract.py -q`
  — **11 passed**; `test_integration_hub_contract.py` — **90 passed**;
  `test_project_management_contract.py` — **193 passed, 9 xfailed, 3 xpassed,
  0 failed**; appointment legs **25/25 passed**.
- `npx --yes @redocly/cli lint contracts/openapi/integration-hub.yaml contracts/openapi/project-management.yaml`
  — **valid**, exit 0 (2 pre-existing warnings on the always-refused
  `projectAcceptance` patch/delete operations from the parallel cluster — not
  flowback).
- `npx --yes @asyncapi/cli bundle contracts/asyncapi/integration-hub.yaml` —
  exit 0; `npx --yes @asyncapi/cli validate contracts/asyncapi/integration-hub.yaml`
  — **valid** (0 errors, 0 warnings, 1 informational "latest AsyncAPI is 3.1.0").
- `npx openspec validate add-appointment-flowback --strict` — **valid**.
- Dev suite collection: `uv run pytest tests/integration/test_appointment_flowback_dev.py -q`
  — **7 skipped** (default, `@pytest.mark.cloud`).
- `evidence digest add-appointment-flowback` before and after the suites —
  identical (`18cbe00044cad5ecd2964455880a9e26f1e4e2d7fe2dd278f7fdec874ebf21cd`);
  `validation check` before and after — same key
  (`6167c3f4-fa15-4493-b743-5437509c601e:1`).