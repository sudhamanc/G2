# Test report: add-appointment-flowback

Verdict: **PASS** (no defects in the change under test; one pre-existing
out-of-scope red suite on main reported as a red-flag — see Defects)
Run: 2026-12-16T21:13:50Z · git sha: 32b0eb02 (build commit under test,
groups 1–7; HEAD c86c35be adds group 8 infra 65d3aa70 — **no service-code
change** between the two for the three changed packages, verified with
`git diff --stat 32b0eb02..HEAD`)

Scope: group 9 (test hardening) — tasks 9.1 (traceability), 9.2 (contract),
9.3 (integration). Oracle: `specs/integration-hub/spec.md` (3 requirements,
**8 scenarios**) + `specs/project-management/spec.md` (4 requirements,
**11 scenarios**), `design.md` › Test design hooks, `factory/threat-model.md`
(tm-1 carried, tm-2/tm-3 folded into the build, tm-4 devops). The build under
test is commit 32b0eb02 (backend-developer, groups 1–7).

**Test-stage additions (this stage):** the hub `m2m.py` unit suite (the build
left the new publisher-identity module at 0% coverage), the py-common
envelope-extensions unit suite (the additive `extensions` parameter's
platform-keys-win guarantee), the two PM consumer scenario legs the build left
to the test stage (reschedule read-visibility, cancellation upcoming-exclusion),
the new additive-surface contract module (AsyncAPI consts/extensions/no-orderid
+ both-directions envelope drift + the OpenAPI response tables), and the
deploy-gated dev suite (7 legs, `@pytest.mark.cloud` — the delivered dev-suite
precedent; written, not run — group 8 infra is committed but not yet deployed).
No production code was modified.

---

## Traceability

Every `#### Scenario:` in both deltas (8 hub + 11 PM) maps to ≥1 named
**passing** test, plus the two design/test-hook rows task 9.1 names (the D8
409 guard — tm-1 carried, no ADDED requirement yet — and the tm-3
mass-assignment proof) and the tm-2 documented-posture verification.

Test-location shorthand: **notif** = `services/integration-hub/tests/test_notifications.py`;
**m2m** = `services/integration-hub/tests/test_m2m.py` (new); **flow** =
`services/project-management/tests/test_flowback.py`; **fc** =
`services/project-management/tests/test_flowback_consumer.py`; **guard** =
`services/project-management/tests/test_appointment_flowback_guard.py`;
**ext** = `packages/py-common/tests/test_envelope_extensions.py` (new);
**contract** = `tests/contract/test_appointment_flowback_contract.py` (new);
**hubcontract** = `tests/contract/test_integration_hub_contract.py` (delivered,
unmodified); **pmcontract** = `tests/contract/test_project_management_contract.py`
(delivered, unmodified); **dev** = `tests/integration/test_appointment_flowback_dev.py`
(new, deploy-gated).

### integration-hub delta (3 requirements, 8 scenarios)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| H1 | Notifications received + authenticated | Endpoint accepts a signed notification | notif `test_signed_booking_is_accepted_and_published_once` (200 `accepted`); dev `test_dev_notification__signed_booking_is_accepted_and_redelivery_acks_duplicate` (deploy-gated) | PASS |
| H2 | Published as one event | Booked appointment notification is published as one event | notif `test_signed_booking_is_accepted_and_published_once` (exactly one envelope; `AppointmentCreateEvent`, hub source, `systemid`/`externalid`/`correlationid`, no `orderid`); contract `test_code_envelopes_validate_against_the_asyncapi_schemas`; ext `test_component_extensions_are_merged_into_the_envelope` | PASS |
| H3 | Published as one event | Reschedule notification is published as a state-change event | notif `test_reschedule_publishes_a_state_change_event` (`AppointmentStateChangeEvent` + new window + `externalid`); contract `test_asyncapi_payload_consts_and_required_extensions[AppointmentStateChangeEvent…]` | PASS |
| H4 | Published as one event | Mapping update takes effect without redeploy | notif `test_mapping_activation_takes_effect_without_redeploy` (activate v2 → the very next delivery carries the mapping's fields; no-cache active-version read) | PASS |
| H5 | Invalid rejected without publishing | Re-delivered notification is not published twice | notif `test_redelivered_notification_is_not_published_twice` (first `accepted`, second `duplicate`, one envelope, one row); notif `test_notification_id_derivation_fixture` (derived stable id converges); notif `test_dedupe_hit_republishes_an_unpublished_row` (503 → retry → republish-once); dev duplicate leg (deploy-gated) | PASS |
| H6 | Invalid rejected without publishing | Notification from an unregistered system is rejected | notif `test_unregistered_system_is_404` + `test_registered_without_declaration_is_404` (404 TMF Error, zero envelopes); dev `test_dev_notification__unknown_system_is_rejected_404` (deploy-gated) | PASS |
| H7 | Invalid rejected without publishing | Unsigned notification is rejected | notif `test_unsigned_notification_is_401` (401, nothing mapped/audited/published); notif `test_shared_helper_verifies_identically_for_both_routes` (valid/tampered/stale/future/unsigned — both routes identical); dev `test_dev_notification__unsigned_notification_is_rejected_401` (deploy-gated) | PASS |
| H8 | Invalid rejected without publishing | Payload failing the active mapping is rejected and audited | notif `test_mapping_failure_is_rejected_and_audited` (400 `InvalidNotificationPayload` + audit row `outcome=rejected_mapping` + `payload_hash` + correlation id + zero envelopes); notif `test_size_bound_is_checked_before_evaluation` (256 KB → 400 `PayloadTooLarge` pre-evaluation); notif `test_rejected_rows_with_nulls_are_distinct`; dev `test_dev_notification__oversized_body_is_rejected_400` (deploy-gated) | PASS |

### project-management delta (4 requirements, 11 scenarios)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| P1 | Flow back into the single view | Externally booked appointment appears in the project's appointment list | guard `test_external_row_appears_in_the_list_with_attribution` (attribution + `X-Total-Count`/`X-Result-Count` counting both rows); fc `test_create_notification_creates_the_appointment` (window/participants/place/category, `created_by = system:ext-sched`); dev `test_dev_flowback__external_booking_appears_in_the_pm_list_with_attribution` (deploy-gated) | PASS |
| P2 | Flow back into the single view | Redelivered notification does not duplicate the appointment | fc `test_duplicate_event_id_acks_with_no_effect` (eventId dedupe); fc `test_redelivery_with_a_fresh_event_id_updates_never_double_creates` (match backstop); dev re-delivery leg (deploy-gated) | PASS |
| P3 | Flow back into the single view | Unassigned project manager cannot see the external appointment | guard `test_unassigned_pm_gets_403_with_no_data` (403 TMF Error, no data, zero new policy — D11); dev `test_dev_flowback__unassigned_pm_cannot_see_external_appointment` (deploy-gated) | PASS |
| P4 | Unresolvable rejected + audited | Notification for an unknown project is rejected and audited | fc `test_unknown_project_is_rejected_and_audited` (no appointment, one `project_flowback_rejection` row `project-unresolvable` + correlation id, ack, no announcement); fc `test_unknown_site_is_rejected_and_audited` (`site-unresolvable`, project-scoped) | PASS |
| P5 | Lifecycle updates the single view | External reschedule is visible without re-entry | fc `test_external_reschedule_is_visible_in_the_subsequent_list` (**new this stage** — confirmed record + reschedule → the next list read returns the new window); fc `test_applied_reschedule_publishes_nothing` (DB row + zero events); flow `test_confirmed_reschedule_applies_the_d7_bound` (policy) | PASS |
| P6 | Lifecycle updates the single view | External completion flows back | fc `test_completion_applies_publishes_one_state_change_event_with_carried_correlation` (state `completed` + `completed_at`); flow `test_confirmed_forward_transitions_apply[completed]` | PASS |
| P7 | Lifecycle updates the single view | External cancellation removes it from upcoming appointments | fc `test_external_cancellation_flows_back_and_leaves_the_upcoming_view` (**new this stage** — `cancelled` + `cancelled_at` + the delivered upcoming selection excludes it, with the pre-cancellation inclusion pinned); flow `test_confirmed_forward_transitions_apply[cancelled]` | PASS |
| P8 | Lifecycle updates the single view | Backward state transition is refused and recorded | fc `test_backward_transition_is_refused_and_recorded` (record unchanged, rejection row `state-transition-not-allowed`, ack, no event); flow `test_confirmed_backward_transition_is_refused` + `test_terminal_state_signals_are_refused_or_no_op` + `test_terminal_reschedule_is_refused` (policy, every closed reason) | PASS |
| P9 | Announced as events | External completion publishes a state-change event | fc `test_completion_applies_publishes_one_state_change_event_with_carried_correlation` (exactly one, appointment id as subject, `completed` payload, inbound correlation id carried — D9) | PASS |
| P10 | Announced as events | First ingestion publishes a create event once | fc `test_first_ingestion_publishes_a_create_event_once` (exactly one; re-apply publishes none); fc `test_create_notification_creates_the_appointment` (create event shape) | PASS |
| P11 | Announced as events | Rejected flowback publishes nothing | fc `test_rejected_flowbacks_publish_nothing` (parameterized over the closed reason set: project-unresolvable, site-unresolvable, initial-state-not-allowed, state-transition-not-allowed, terminal-reschedule-not-allowed — zero outbox rows, zero events) | PASS |

### Design/test-hook rows (task 9.1) + threat-model carry-forwards

| # | Hook | Test(s) | Result |
|---|---|---|---|
| D8 | Native mutation of an externally sourced appointment is refused (design D8 / Handlers › 4; **tm-1 carried — no ADDED spec requirement yet**, product-analyst adds it at archive) | guard `test_native_patch_on_an_external_record_is_refused_409` (409 `StateConflict`, message names system + reference, record unchanged, zero events); guard `test_native_patch_on_a_native_record_is_unchanged` (native path bit-for-bit — the delivered appointment suite `test_appointments.py` stays green unmodified, part of the 500); dev `test_dev_flowback__native_patch_on_external_record_is_refused_409` (deploy-gated) | PASS |
| tm-3 | Mass-assignment proof (merge-patch carrying the three readOnly source fields on a native record) | guard `test_source_fields_cannot_be_set_via_merge_patch` (parameterized over `source`/`sourceSystemId`/`sourceExternalRef` — 400 naming the key, row unchanged, zero events) | PASS |
| tm-2 | Ingress rate-limit posture (documented-posture option, 6.3 outcome) | Verified the committed paragraph: `services/integration-hub/README.md` › "Rate limiting and health checks" › "Inbound notification ingress — accepted rate-limit posture (tm-2…)" (no app-level bucket — callback-receiver parity; API Gateway throttling backstop; floods observable via `hub_notification`; identical re-deliveries effect-free) | PASS |
| tm-4 | Sweeper quarantine alarm covers `hub_outbox` | devops task 8.5 (group 8, commit 65d3aa70 — alarm description table-agnostic per m-1952); deploy-stage evidence is the 11.1 smoke item — **not this stage's scope** | n/a (devops) |

### Contract-level traceability (task 9.2)

| Surface | Test(s) | Result |
|---|---|---|
| AsyncAPI `integration-hub.yaml` — two produced channels, boundary-enforced consts, required extensions `systemid`/`externalid`/`correlationid`, **no** `orderid` | contract `test_asyncapi_declares_the_two_produced_channels`, `test_asyncapi_payload_consts_and_required_extensions` (both messages), `test_asyncapi_examples_validate_against_the_payload_schema` (contract → code drift); `npx @asyncapi/cli bundle` resolves clean (the v6 CLI's structural validation; the repo's semantic AsyncAPI precedent is the jsonschema envelope test, which this module extends) | PASS |
| Code → contract drift (the hub's real envelopes validate) | contract `test_code_envelopes_validate_against_the_asyncapi_schemas` (both types, `build_envelope` with the component extensions) | PASS |
| OpenAPI integration-hub v1.2.0 additive surface | contract `test_hub_contract_version_and_notification_route` (callback-receiver security schemes, never a user token), `test_hub_notification_response_table` (200/400/401/404/503/500, TMF Error on every failure, `NotificationResponse` enum), `test_hub_mapping_direction_widened_and_inbound_declaration` | PASS |
| OpenAPI project-management v1.4.0 additive surface | contract `test_pm_contract_version_and_readonly_source_fields` (three readOnly fields, additive), `test_pm_patch_appointment_declares_the_d8_409` | PASS |
| **Delivered-example regression (unmodified)** | hubcontract suite: **90 passed** (Schemathesis drives the whole v1.2.0 contract — the new `/notifications/{systemId}` path included — against the WSGI harness); pmcontract appointment legs: **25 passed** (`-k "appointment or Appointment"`) | PASS |
| py-common envelope extensions (additive, platform keys win) | ext `test_platform_controlled_keys_cannot_be_overridden`, `test_outbox_row_envelope_carries_the_extensions`, `test_no_extensions_parameter_behaves_as_before` | PASS |

---

## Suites

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `services/integration-hub` (full, incl. 5 new m2m) | 371 | 0 | 0 | 87s |
| `services/project-management` (full, incl. 2 new fc legs) | 500 | 0 | 0 | 122s |
| `packages/py-common` (full, incl. 4 new ext) | 397 | 0 | 0 | 30s |
| `tests/contract/test_appointment_flowback_contract.py` (new) | 11 | 0 | 0 | 2s |
| `tests/contract/test_integration_hub_contract.py` (delivered, unmodified) | 90 | 0 | 0 | 216s |
| `tests/contract/test_project_management_contract.py` (delivered, unmodified) | 136 | **24** | 0 | 382s |
| ↳ same, appointment legs only (`-k "appointment or Appointment"`) | 25 | 0 | 0 | 40s |
| `tests/integration/test_appointment_flowback_dev.py` (new, **deploy-gated**) | 0 | 0 | 7 | — |

Contract runs: `uv run --with schemathesis pytest …` (schemathesis ephemeral;
lockfiles untouched). The dev suite is `@pytest.mark.cloud` and skips by
default (`GALAXY_RUN_CLOUD_TESTS=1` + a deployed environment to run — group 8
infra is committed (65d3aa70) but not yet deployed; task 11.1 runs it).

**The 24 pmcontract failures are pre-existing on main and out of this
change's scope** (Defects §, red-flag): they are all on paths the parallel
PM-cluster changes committed into the integrated contract (c7f12ca0,
`add-project-documents-and-notes` LLD — an ancestor of the build commit that
landed **after** the contract suite 989c5f2d) but the delivered router does
not implement yet (`note`, `document*`, `auditRecord`, `projectChecklist*`,
`projectAcceptance`, `projectAssignmentRule`, `unassignedQueue`,
`overdueTask`, `myFollowUps`, `documentType`, `documentUploadPolicy`,
`documentRequirement*` + the `test_exactly_twenty_five_operations…` count
test). Commit 32b0eb02 touched none of those files (no contract, router or
contract-test change — `git show --stat 32b0eb02`), so the failures exist
identically at 32b0eb02's parent. Every appointment-flowback leg of the suite
passes (25/25).

## Coverage

Threshold: ≥ 80% line coverage on the changed packages (AGENTS.md §8.7).

| Package | Lines % | Changed modules (this stage's run) |
|---|---|---|
| `integration_hub` | **83%** | `notifications.py` 85%, `m2m.py` **100%** (was 0% — the new unit suite), `receiver.py` 81%, `registry.py` 86%, `repository.py` 96%, `mappings.py` 85%, `deps.py` 79%, `router.py` 58% |
| `project_management` | **92%** | `flowback.py` 99%, `flowback_consumer.py` 84%, `appointments.py` 86%, `events.py` 94%, `repository.py` 95%, `reads.py` 97% |
| `galaxy_common` | **93%** | `events.py` 91% (the new `extensions` branches covered end-to-end by the hub suite + the new ext suite) |

Notes: `router.py` 58% is the **whole-router** figure (the suite exercises the
notification arm through `router.handler` — every branch of the contract's
response table — while many delivered routes are only partially exercised in
this suite; the contract suite drives them through the WSGI harness). The
package-level threshold (the gate) is met on all three packages; every module
this change added or materially changed is ≥ 80% except `deps.py` (79%, the
publisher seam — one lazy-init branch) and `router.py` (above).

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| — | — | **None in the change under test.** All 19 spec scenarios + D8/tm-3 hooks pass; no flaky tests observed (every suite run twice where noted, stable). | — | — | — | — | — |

**Red-flag (pre-existing, out of scope — reported to the factory, not a
defect of this change):** the delivered
`tests/contract/test_project_management_contract.py` suite is red on main —
24 Schemathesis conformance failures + the operation-count test — because the
integrated PM contract (c7f12ca0, `add-project-documents-and-notes` LLD)
committed paths the delivered router does not implement yet. The owning
change's test stage must lift those pins / update the count test when its
implementation lands. This stage verified the appointment-flowback legs are
green (25/25) and that the build under test touched none of the affected
files.

## Bounded design readings (board m-1869 — tested against delivered behavior)

1. **Registry inbound save-time direction check** (m-1869 item 1): the
   direction/existence check applies only when the referenced mapping exists;
   a not-yet-existing mapping is accepted (forward-looking declaration), with
   delivery-time `resolve_active_mapping` as the enforcement point. Tested as
   delivered: notif `test_mapping_activation_takes_effect_without_redeploy`
   (no active version → 400 + audit) and the registry save-time tests; the
   dev suite's `flowback_seed` provisions the entry referencing the mapping
   in the contract's own example order.
2. **Flowback state machine from `initialized`** (m-1869 item 2): the design
   table's parenthetical (all four non-initialized states apply from
   `initialized`) is implemented and pinned by flow
   `test_initialized_forward_transitions_apply`; no spec scenario covers
   `initialized → completed` directly, so no spec conflict. Tested as
   delivered.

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
   guard `test_native_patch_on_an_external_record_is_refused_409` (zero
   commits, zero events) + the unmodified delivered appointment suite.
3. **Flowback policy readings** — see m-1869 above; pinned as delivered.
4. **Registry inbound check** — see m-1869 above.
5. **`hub_outbox` parity with `OUTBOX_DDL`** — the build's
   `test_migrations.py` parity test (hub suite, green); sweeper coverage is
   the `GALAXY_OUTBOX_TABLES` config (devops 8.2, committed 65d3aa70).
6. **Consumer claim ordering** (claim-before-process, release on transient) —
   pinned by fc `test_transient_failure_releases_the_claim_and_reports_the_item`
   (claim released, batch-item failure → redelivery → DLQ after 5).

## Agent evals

No agents, MCP tools or model work in this change (proposal scope; design ›
MCP and agents) — **n/a**.

## Gates re-verified this stage

- `uv run ruff check` + `ruff format --check` — clean on all five touched
  test files and the three packages.
- `uv run mypy --strict` — clean on `integration_hub` (20 files),
  `project_management` (22), `galaxy_common` (16).
- `npx --yes @redocly/cli lint` — integration-hub.yaml + project-management.yaml
  **valid** (2 pre-existing warnings on the always-refused `projectAcceptance`
  patch/delete operations from the parallel cluster — the build's m-1870 notes
  the same; not flowback, lint exit 0).
- `npx --yes @asyncapi/cli bundle contracts/asyncapi/integration-hub.yaml` —
  resolves clean; the jsonschema envelope tests (contract module) validate the
  semantics.
- `npx openspec validate add-appointment-flowback --strict` — **valid**.