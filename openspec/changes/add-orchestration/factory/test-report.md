# Test report: add-orchestration

Verdict: **PASS** (test-stage gate met; ORCH-DEFECT-1 fixed + verified — see §4;
regression after review fixes RC-1..RC-8 clean — see §9; real-AWS integration
task 8.4 ran against dev and passed — see §6)
Run: 2026-12-12T07:08:32Z (initial) · re-test cycle 1 2026-12-12 · git `b9f313e4`
· regression after review fixes 2026-12-12 · git `6b609ac2` · real-AWS 8.4
2026-12-12 (branch `integrate/g2-publish`)

The test-stage deliverables (tasks 8.1, 8.2, 8.3, 8.4, 8.5) are complete: the
contract, AsyncAPI-envelope, security and real-AWS integration suites are written
and green, the 57-scenario traceability matrix below maps every scenario, coverage
is 86% (≥ 80%), and the dependency audits are run. The initial verdict was
**CHANGES_REQUESTED** because the build-2 assessment (task handoff, m-1178) found
an open **major** defect (ORCH-DEFECT-1: the simplified `amend`/`retry`
control-command re-run legs did not realize the re-run the spec and design
require). The owner fixed it in `be0defc9` + `b9f313e4`; I independently verified
the fix and re-ran the affected suites — all green (§4 verification). The verdict
is now **PASS**. Task 8.4 (real-AWS integration) ran against the converged dev
stack after the deploy and passed (8 tests, §6); its checkbox is ticked.

---

## 1. Suites

| Suite | Command | Passed | Failed | Skipped | Notes |
|---|---|---|---|---|---|
| orchestration package (unit + durable local runner) | `uv run pytest services/orchestration/tests -q` | 517 | 0 | 0 | developer suites; `tests/workflows/` uses the Durable Functions SDK local runner; includes the 8 RC-1..RC-8 regression tests (§9) |
| contract (Schemathesis, task 8.1) | `uv run --with schemathesis pytest tests/contract/test_orchestration_contract.py -q` | 72 | 0 | 0 | 14 operations × generated cases + 38 explicit shape tests |
| AsyncAPI envelope + drift (task 8.2) | `uv run --with schemathesis pytest tests/contract/test_orchestration_asyncapi.py -q` | 17 | 0 | 0 | 7 produced events validated + drift guards |
| security (task 8.3) | `uv run --with cedarpy pytest tests/security/test_orchestration_security.py -q` | 40 | 0 | 0 | 39 always + 1 real-Cedar-engine (cedarpy); 39 pass + 1 skip without `--with cedarpy` |
| integration / real-AWS (task 8.4) | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_orchestration_dev.py -q` | 8 | 0 | 0 | the deployed dev stack (orchestration + catalog + ordering + hub stub); secrets from Secrets Manager at run time; ~4.5 min |
| `npx openspec validate add-orchestration --strict` | — | valid | — | — | passes |

Note (m-1253 follow-up, commit `6946030c`): the security suite's `_record` helper
now sets the SQS `eventSourceARN` (derived from the event type via the
coordinator's `_CONSUMER_COMPONENTS`, matching the hub's
`galaxy-eventhub-<consumerId>` queue naming). Before the three-queue change the
helper omitted it, so the envelope legs passed via the coordinator's fail-closed
unknown-queue path; they now genuinely exercise the named scenarios — wrong-source
permanent reject and spoofed-payload → DSQL re-read — each with a sensitivity
assertion that fails without the fix. Suite stays green (40).

Pre-existing, out of scope: the full `tests/contract` run shows 4 failures in
`test_party_account_contract.py` (cross-module caller-injection interference).
They reproduce with the orchestration modules **ignored** (853 passed, same 4
failures), so they pre-date this change and are not introduced by it; they are
noted here for the factory's awareness only.

## 2. Coverage (changed package: `orchestration`)

`uv run pytest services/orchestration/tests -q --cov=orchestration` → **86% lines**
(2835 stmts, 395 miss). Threshold ≥ 80% — **met**.

| Module | Lines % | Note |
|---|---|---|
| domain.py | 100% | |
| events.py | 99% | |
| repository.py | 97% | |
| reads.py | 95% | |
| plan_builder.py | 94% | |
| sweeper.py | 94% | |
| commands.py | 91% | |
| coordinator.py | 92% | |
| router.py | 92% | |
| item_execution.py | 84% | |
| deps.py | 84% | |
| catalog_client.py | 71% | client seam — below per-module ideal, package ≥ 80% |
| upstream_client.py | 54% | client seam — exercised via fakes; real transport in 8.4 |
| m2m.py | 47% | token provider — Secrets-Manager path, not unit-reachable |
| hub_client.py | 33% | real hub transport — exercised via FakeHub in the durable tests; real `/invoke`+`/poll` in 8.4 |

The package meets the ≥ 80% threshold. The four sub-80% modules are the network
client seams (hub/upstream/catalog/m2m) whose real transports are exercised by
the deploy-gated 8.4 suite and the client unit tests; the contract/security
suites add further coverage of the router/read/command/coordinator/item paths
through the real handlers.

## 3. Traceability matrix (57 scenarios → tests)

Legend: **pkg** = `services/orchestration/tests/`, **wf** = `…/tests/workflows/`,
**ctr** = `tests/contract/test_orchestration_contract.py`, **aio** =
`tests/contract/test_orchestration_asyncapi.py`, **sec** =
`tests/security/test_orchestration_security.py`. All mapped tests pass.

### Req 1 — An orchestration plan is built from decomposition and patterns and stored

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 1 | Plan is built and persisted | pkg/test_plan_builder.py::test_plan_is_built_and_persisted; ctr::test_orchestration__trigger__builds_and_returns_the_plan | pass |
| 2 | Multi-site fan-out produces per-site items | pkg/test_plan_builder.py::test_multi_site_fan_out_produces_per_site_items | pass |
| 3 | Service-order creation event triggers plan building asynchronously | pkg/test_coordinator.py::test_service_order_create_triggers_plan_building | pass |
| 4 | Synchronous trigger returns the original result | pkg/test_plan_builder.py::test_synchronous_trigger_returns_the_original_result; ctr::test_orchestration__trigger__duplicate_returns_the_original | pass |
| 5 | Duplicate creation event creates no duplicate plan | pkg/test_plan_builder.py::test_duplicate_creation_event_creates_no_duplicate_plan; pkg/test_coordinator.py::test_duplicate_creation_event_creates_no_duplicate_plan; ctr::test_orchestration__trigger__duplicate_returns_the_original | pass |

### Req 2 — Each plan item runs as its own durable execution coordinated by events

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 6 | Completing an item starts its dependents | pkg/test_coordinator.py::test_completing_an_item_starts_its_dependents | pass |
| 7 | An order open over 12 months keeps progressing | pkg/test_coordinator.py::test_order_open_over_12_months_keeps_progressing | pass |
| 8 | A redelivered completion event does not double-start dependents | pkg/test_coordinator.py::test_redelivered_completion_event_does_not_double_start | pass |
| 9 | Starting an item is idempotent | pkg/test_coordinator.py::test_starting_an_item_is_idempotent | pass |

### Req 3 — Waits use callbacks with polling fallback and a one-year guardrail

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 10 | Callback completes the wait | wf/test_item_execution.py::test_callback_completes_the_wait; sec::test_c_invalid_control_command_is_noop_and_item_keeps_waiting; int::test_happy_chain_proves_tm_orch_03_and_coordinator_advance (real-stack TM-ORCH-03: hub `/invoke` + the stub's signed callback complete the durable wait end to end) | pass |
| 11 | Late callback falls back to polling | wf/test_item_execution.py::test_late_callback_falls_back_to_polling_and_completes | pass |
| 12 | Polling exhausted falls out | wf/test_item_execution.py::test_wait_timeout_raises_jeopardy_then_falls_out | pass |
| 13 | Callback for an unknown item changes nothing | hub callback-correlation store (delivered, threat-model TM-ORCH-03 — an unmatched external-ref callback is stored for audit and never reaches an orchestration wait); orchestration-side no-op for a gone item: wf/test_item_execution.py load-context missing-item path. **No dedicated orchestration unit test** — see §5 note N-1 | covered (indirect) |
| 14 | Wait near the one-year limit restarts safely | wf/test_item_execution.py::test_rollover_guard_persists_resume_state_and_self_invokes; wf/test_item_execution.py::test_rollover_continuation_g1_resumes_without_duplicated_work | pass |

### Req 4 — PONR governs cancellation and amendment of plan items

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 15 | Pre-PONR item is cancelled in place | pkg/test_coordinator.py::test_cancellation_mid_flight; wf/test_item_execution.py::test_pre_ponr_cancellation_runs_compensations_in_reverse; int::test_control_callback_cancel_pre_ponr_item_reaches_cancelled (real-stack pre-PONR control-callback cancel → `cancelled`, the m-1288/SEC-R2-01 grant proof) | pass |
| 16 | Pre-PONR cancellation runs compensations in reverse order | wf/test_item_execution.py::test_pre_ponr_cancellation_runs_compensations_in_reverse; pkg/test_commands.py::test_compensate_pre_ponr_sends_the_control_callback; int::test_control_callback_cancel_pre_ponr_item_reaches_cancelled (the control callback drives the empty saga to `cancelled`) | pass |
| 17 | Post-PONR amendment creates follow-on work | pkg/test_domain.py::test_diff_post_ponr_change_is_follow_on_or_reject; pkg/test_commands.py::test_amendment_rejected_past_ponr_publishes_nothing (the delivered realization is the TMF-shaped rejection — m-1167 risky-spot 4; the spec's "realized **or** rejected" allows it) | pass |
| 18 | Post-PONR cancellation is reported, not silently dropped | pkg/test_coordinator.py::test_post_ponr_cancellation_is_reported_not_cancelled; pkg/test_commands.py::test_cancellation_post_ponr_item_is_reported_not_cancelled; pkg/test_domain.py::test_post_ponr_cancellation_is_reported_not_silently_dropped; int::test_cancellation_mid_flight_stops_the_plan (real-stack plan-level cancellation command) | pass |

### Req 5 — Jeopardy is raised on timers and visible

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 19 | At-risk item raises jeopardy | wf/test_item_execution.py::test_wait_timeout_raises_jeopardy_then_falls_out | pass |
| 20 | Jeopardy clears on recovery | wf/test_item_execution.py::test_rc3_jeopardy_clears_on_recovery (completion leg — completes within due date, the branch the scenario names); related: pkg/test_sweeper.py::test_jeopardy_clears_on_recovery_sweeper_leg (overdue leg) | pass |
| 21 | Scheduled check raises jeopardy for items without timers | pkg/test_sweeper.py::test_scheduled_check_raises_jeopardy_for_items_without_timers | pass |
| 22 | Jeopardy transitions are published | pkg/test_events.py::test_jeopardy_raised_event_envelope; pkg/test_events.py::test_jeopardy_cleared_event_envelope | pass |

### Req 6 — Failed items become fallout with human actions

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 23 | Exhausted retries create a fallout task | wf/test_item_execution.py::test_exhausted_retries_create_fallout_task | pass |
| 24 | Operator retries a fallout item | pkg/test_commands.py::test_operator_retries_a_fallout_item; ctr::test_orchestration__fallout__operator_retries_a_fallout_item (API-level); wf/test_item_execution.py::test_retry_resumes_from_failed_step_with_new_attempt (the "re-runs from its failed step" control-callback re-run leg — ORCH-DEFECT-1 fixed, §4); int::test_scripted_failure_fallout_operator_retry_resumes (real-stack scripted failure → fallout → operator retry resumes to completion) | pass |
| 25 | Operator skips a fallout item | pkg/test_commands.py::test_operator_skips_a_fallout_item; wf/test_item_execution.py::test_operator_skips_a_fallout_item; ctr::test_orchestration__fallout__operator_skips_a_fallout_item | pass |
| 26 | Duplicate fallout action returns the original result | pkg/test_commands.py::test_duplicate_fallout_action_returns_the_original_result; ctr::test_orchestration__fallout__duplicate_action_returns_the_original | pass |
| 27 | Action on an unknown fallout task is rejected | pkg/test_commands.py::test_action_on_unknown_fallout_task_is_404; ctr::test_orchestration__fallout__unknown_task_is_404 | pass |

### Req 7 — Status comes from event-fed projections

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 28 | Status reflects events, not execution queries | pkg/test_reads.py::test_reads_module_never_references_durable_execution_apis; pkg/test_reads.py::test_reads_run_with_only_the_dsql_seam; ctr::test_orchestration__order_status__served_from_the_projection | pass |
| 29 | Projection update is idempotent | pkg/test_coordinator.py::test_redelivered_completion_event_does_not_double_start; pkg/test_coordinator.py::test_redelivered_progress_report_key_is_stable | pass |
| 30 | Plan graph is served from the projection | pkg/test_reads.py::test_retrieve_plan_by_id_returns_the_graph; ctr::test_orchestration__read__plan_by_id_returns_the_graph | pass |

### Req 8 — Order state is rolled up from plan-item states

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 31 | All items complete and the order completes | pkg/test_coordinator.py::test_all_items_complete_and_order_completes; pkg/test_domain.py::test_rollup_all_completed | pass |
| 32 | Failed items with no work left yield a partial order | pkg/test_coordinator.py::test_failed_items_with_no_work_left_yield_partial; pkg/test_domain.py::test_rollup_partial_with_failures | pass |
| 33 | A hold freezes progress | pkg/test_commands.py::test_a_hold_freezes_progress; pkg/test_domain.py::test_hold_freezes_progress; ctr::test_orchestration__hold__freezes_progress | pass |
| 34 | A redelivered progress report changes nothing | pkg/test_coordinator.py::test_redelivered_progress_report_key_is_stable; pkg/test_coordinator.py::test_report_409_is_retried_via_redelivery | pass |

### Req 9 — Amendments diff against the running plan

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 35 | Revision adds a site | pkg/test_coordinator.py::test_revision_adds_a_site; pkg/test_domain.py::test_diff_revision_adds_a_site; int::test_amendment_adds_a_site_increments_generation (real-stack sync amendment via a product-ordering supplement — the diff/apply command works end to end) | pass |
| 36 | Pre-PONR change amends in place | pkg/test_domain.py::test_diff_pre_ponr_change_amends_in_place (diff classification); wf/test_item_execution.py::test_amend_reruns_load_context_and_continues_with_amended_inputs (the "continues with the amended inputs" re-run leg — ORCH-DEFECT-1 fixed, §4) | pass |
| 37 | Post-PONR change is realized or rejected | pkg/test_domain.py::test_diff_post_ponr_change_is_follow_on_or_reject; pkg/test_commands.py::test_amendment_rejected_past_ponr_publishes_nothing | pass |
| 38 | Duplicate revision notification changes nothing | pkg/test_coordinator.py::test_duplicate_revision_notification_changes_nothing; pkg/test_commands.py::test_amendment_duplicate_revision_changes_nothing; ctr::test_orchestration__amendment__duplicate_revision_changes_nothing | pass |
| 39 | Sync and async entries share one result | pkg/test_coordinator.py::test_sync_and_async_entries_share_one_result | pass |

### Req 10 — Cancellation stops the plan

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 40 | Cancellation before any item starts | pkg/test_coordinator.py::test_cancellation_before_any_item_starts; pkg/test_commands.py::test_cancellation_before_any_item_starts; pkg/test_domain.py::test_cancellation_before_any_item_starts | pass |
| 41 | Cancellation mid-flight | pkg/test_coordinator.py::test_cancellation_mid_flight; pkg/test_commands.py::test_cancellation_mid_flight; pkg/test_domain.py::test_cancellation_mid_flight | pass |
| 42 | Duplicate cancellation changes nothing | pkg/test_coordinator.py::test_duplicate_cancellation_changes_nothing; pkg/test_commands.py::test_duplicate_cancellation_changes_nothing; ctr::test_orchestration__cancellation__duplicate_changes_nothing | pass |

### Req 11 — Plans and plan items are exposed as TMF701 resources with TMF630 retrieval

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 43 | Read plan by id returns the graph | pkg/test_reads.py::test_retrieve_plan_by_id_returns_the_graph; ctr::test_orchestration__read__plan_by_id_returns_the_graph | pass |
| 44 | Collection retrieval is paginated with totals | pkg/test_reads.py::test_collection_retrieval_is_paginated_with_totals; ctr::test_orchestration__read__collection_is_paginated_with_totals | pass |
| 45 | Collection is filterable by order | pkg/test_reads.py::test_collection_is_filterable_by_order; ctr::test_orchestration__read__collection_is_filterable_by_order | pass |
| 46 | Unknown id returns 404 | pkg/test_reads.py::test_unknown_id_returns_404; ctr::test_orchestration__read__unknown_plan_id_is_404 | pass |

### Req 12 — Orchestration publishes its events in the platform convention

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 47 | Item completion publishes exactly one event | wf/test_item_execution.py::test_item_completion_publishes_exactly_one_event; pkg/test_events.py::test_item_state_change_event_envelope | pass |
| 48 | Plan completion publishes exactly one event | pkg/test_events.py::test_plan_state_change_event_envelope; pkg/test_coordinator.py::test_all_items_complete_and_order_completes (plan → completed roll-up) | pass |
| 49 | A milestone step publishes a milestone event | wf/test_item_execution.py::test_milestone_step_publishes_exactly_one_milestone_event; pkg/test_events.py::test_named_step_publishes_exactly_one_milestone_event; aio::test_milestone_rule_is_the_single_source_of_the_d13_semantics | pass |
| 50 | A rejected command publishes nothing | pkg/test_events.py::test_400_publishes_nothing / test_403_publishes_nothing / test_404_publishes_nothing / test_409_publishes_nothing; pkg/test_commands.py::test_amendment_rejected_past_ponr_publishes_nothing | pass |

### Req 13 — Orchestration commands and reads require orchestration authorization

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 51 | Unauthenticated command is rejected | pkg/test_router.py::test_missing_token_is_401_tmf_shape_on_every_route; ctr::test_orchestration__auth__missing_token_is_401_on_every_route | pass |
| 52 | Caller without orchestration authorization is forbidden | pkg/test_router.py::test_customer_project_manager_is_forbidden_on_commands; pkg/test_commands.py::test_customer_project_manager_is_denied_commands; ctr::test_orchestration__auth__customer_pm_is_forbidden_on_commands; sec::test_a_customer_pm_is_forbidden_on_commands | pass |
| 53 | Authorized caller is accepted | pkg/test_router.py::test_authorized_caller_is_accepted; sec::test_a_order_operations_accepted_on_commands_and_reads | pass |
| 54 | Caller without read authorization cannot read | pkg/test_router.py::test_customer_project_manager_is_forbidden_on_reads; pkg/test_reads.py::test_customer_project_manager_is_denied_every_read; ctr::test_orchestration__auth__customer_pm_is_forbidden_on_reads; sec::test_a_customer_pm_is_forbidden_on_every_read_with_no_data | pass |
| 55 | Caller authorized for reads can read | sec::test_a_order_operations_accepted_on_commands_and_reads; ctr (Schemathesis generated reads answer 200 per contract) | pass |

### Req 14 — New products need catalog data and patterns, not code

| # | Scenario | Test(s) | Result |
|---|---|---|---|
| 56 | New pattern drives a new plan without deploy | pkg/test_plan_builder.py::test_new_pattern_drives_a_new_plan_without_deploy | pass |
| 57 | In-flight plan keeps its pattern version | pkg/test_plan_builder.py::test_in_flight_plan_keeps_its_pattern_version | pass |

**Coverage of the matrix:** 56 of 57 scenarios map directly to passing tests.
Scenario 13 ("Callback for an unknown item changes nothing") is covered
indirectly by the hub's delivered callback-correlation store (TM-ORCH-03) and
the orchestration missing-item no-op path, but has **no dedicated orchestration
unit test** (note N-1, §5). Scenarios 24 and 36 now map to passing tests for
their **full** behavior — the amend/retry re-run legs were ORCH-DEFECT-1 and are
fixed + verified (§4), each pinned by a durable local-runner test.

## 4. Defects

| Id | Severity | Scenario | Repro | Expected | Observed | Suspected file | Owner | Status |
|---|---|---|---|---|---|---|---|---|
| **ORCH-DEFECT-1** | **major** | "Pre-PONR change amends in place" (#36) and "Operator retries a fallout item" (#24) — the control-command **re-run** legs | See the build-2 assessment below | The item **continues with the amended inputs** (amend) / **re-runs from its failed step** (retry), per spec + design Flow 4 / D7-D8 | `amend` returns `{"status":"amended"}` without re-running `load-context`; `retry` (execution-waiting path) marks running + new attempt and ends the execution without re-invoking the failed step. Neither re-run leg has a test | `services/orchestration/src/orchestration/item_execution.py` (`_act_on_control` amend leg L569-572; `_run_retry` L576-582) | backend-developer | **FIXED + VERIFIED** (commits `be0defc9` + `b9f313e4`; board m-1184 verified+closed by the raiser — see the verification below) |

### Build-2 assessment (m-1178) — the simplified amend/retry control-command re-run legs

The handoff asked whether the simplified `amend`/`retry` re-run legs are
acceptable or a defect. **Assessment: defect (major).** Evidence:

1. **Spec/design require the re-run.** Spec scenario "Pre-PONR change amends in
   place": *"the item receives an amend control callback **and continues with the
   amended inputs**."* Design Flow 4 sequence: `C->>DUR: control callback
   {command: amend}` → `DUR->>DUR: continues with amended inputs`. Spec scenario
   "Operator retries a fallout item": *"the item **re-runs from its failed
   step**."* Design D7: retry *"re-runs the item from its failed step — via a
   `retry` control callback when the execution is still waiting."*
2. **The implementation does not re-run.** `_act_on_control`'s `amend` leg returns
   `{"status": "amended"}` — the adjacent comment says *"Re-run load-context with
   the amended inputs … continue from the fresh context"*, but the code does not.
   `_run_retry` marks the item running + new attempt (`retry-item` step) and
   returns; it does not re-invoke the failed step.
3. **No reconciling mechanism closes the gap.** The coordinator's amendment
   branch sends the `amend` control callback but never re-invokes the item. The
   API retry path re-invokes only when the execution has **ended**
   (`reinvoke = not callback_id`); when the execution is **waiting** (the
   wait-for-operator case) it sends the `retry` control callback instead — and the
   execution then ends without a successor. The sweeper re-invokes only *unconfirmed*
   starts (`execution_arn` null), and `retry_item` does not clear `execution_arn`,
   so a retried item whose execution ended is not reconciled. (The "item left
   running with no execution" consequence is inferred from the code and should be
   confirmed by the owner.)
4. **No test covers the re-run.** The durable workflow tests cover
   cancel/compensate/skip/invalid-control but not the amend or retry re-run.

**Nuance (why this is not a blocker):** the state-marking, the auditable diff,
the generation increment, the control-callback send and the events all work; the
"execution has ended" retry path realizes the re-run via a fresh named invoke;
and the core flows (plan build, execution, completion, cancellation, jeopardy,
fallout) are green. The defect is specifically the **re-run** in the
control-callback path. **Recommended resolution:** either implement the re-run
(amend → re-run `load-context` and continue; retry → re-invoke from the failed
step) **or** have technical-designer/product-analyst amend the spec/design to
record the simplification — the current state leaves the spec unmet. Owner:
backend-developer (board thread posted).

### ORCH-DEFECT-1 verification (re-test, cycle 1 — 2026-12-12)

The owner fixed the defect in commits `be0defc9` (realize the re-run legs) +
`b9f313e4` (keep the invalid-control wait callback name stable) and marked board
m-1184 fixed. I independently verified the fix and re-ran the affected suites:

1. **The amend leg realizes the re-run.** `_run_amend` (item_execution.py) now
   re-runs `load-context` against the amended plan as a fresh named step
   (`load-context-amend-r<k>`), refreshes the item's `input_fingerprint` to the
   amended build inputs via the new `repository.update_item_input_fingerprint`
   (D8), then re-invokes the system with the amended payload (a distinct
   idempotency key `<planItemId>-a<attempt>-r<k>`) and re-waits — "continues with
   the amended inputs" per spec #36 / design Flow 4. Pinned by
   `wf/test_item_execution.py::test_amend_reruns_load_context_and_continues_with_amended_inputs`
   (fingerprint refreshed to the amended value; the amended invoke carries the new
   characteristics; two invokes with distinct keys).
2. **The retry leg re-runs the failed step.** `_run_retry` now marks the item
   running + new attempt (`retry-item`) **and** re-invokes the failed step with a
   fresh idempotency key (`<planItemId>-a<new_attempt>-r<k>`) and re-waits —
   "re-runs from its failed step" per spec #24 / design D7. Pinned by
   `wf/test_item_execution.py::test_retry_resumes_from_failed_step_with_new_attempt`
   (attempt=2; the failed step re-invoked with a distinct key; completes).
3. **The reconciliation claim holds.** The re-invoked step runs **inside the same
   execution** (a fresh named invoke + wait), so the execution self-heals the
   control-callback path — no sweeper/coordinator reconciliation is needed (pinned
   in the `_invoke_and_wait` docstring). The "item left running with no execution"
   consequence I inferred pre-fix is closed.
4. **Replay safety of the `-r<k>` naming.** I independently confirmed the durable
   test runner **replays** the handler on each resume (a probe counting handler
   invocations across an amend re-entry recorded **3** invocations), and the SDK's
   `validate_checkpoint` (identifier.py) raises `NonDeterministicExecutionError`
   on any operation-name mismatch at a position. The `-r<k>` re-entry suffix is
   derived from the checkpointed callback payload, so the name at each operation
   position is stable across replays. Pinned by
   `wf/test_item_execution.py::test_amend_then_retry_reentry_names_stay_deterministic`
   (an amend→fail→retry re-entry chain completes under the runner's replay).
5. **Suites re-run, all green:** durable local-runner + package
   `uv run pytest services/orchestration/tests -q` → **509 passed** (506 + the 3
   new re-run tests); security `uv run --with cedarpy pytest
   tests/security/test_orchestration_security.py -q` → **40 passed** (the
   TM-ORCH-02 invalid-control leg `test_c` stays green — `b9f313e4` kept the
   `wait-for-completion-<iteration>` callback name it waits on); contract +
   AsyncAPI `uv run --with schemathesis pytest
   tests/contract/test_orchestration_contract.py
   tests/contract/test_orchestration_asyncapi.py -q` → **89 passed**. ruff check +
   format + mypy --strict (src) clean.

**Verdict on ORCH-DEFECT-1: RESOLVED.** The fix is sound; board m-1184 verified +
closed by the raiser (test-engineer). Scenarios #24 and #36 now map to passing
tests for their full behavior (the re-run legs are implemented and tested).

## 5. Notes

- **N-1 (scenario 13, minor):** "Callback for an unknown item changes nothing"
  has no dedicated orchestration unit test. The behavior is delivered by the
  integration-hub callback-correlation store (delivered component, TM-ORCH-03 —
  an unmatched external-ref callback is stored for audit and never routed to an
  orchestration wait) plus the orchestration missing-item no-op path. Not a
  defect; flagged for completeness. The real-AWS leg (a late/unknown callback
  against the deployed hub) belongs to the deploy-gated 8.4 suite.
- **Threat-model remediations carried (task 8.3):** TM-ORCH-01 (real-Cedar
  gates — `DeployedCedarSemantics` + cedarpy engine + drift guard), TM-ORCH-02
  (control-callback rule table + durable no-op leg), TM-ORCH-04/06 (envelope
  validation + spoofed-payload no-transition), TM-ORCH-05 (named-Client report
  grants + queue-policy producer trust), TM-ORCH-06 (redaction), TM-ORCH-08/09
  (mass assignment + injection). All carried in
  `tests/security/test_orchestration_security.py`.
- **Pre-existing mypy:** the 23 `mypy --strict` errors in
  `services/orchestration/tests/` are known (src is clean) and were not touched.
- **N-2 (pre-existing, out of scope):** `tests/integration/test_integration_hub_local.py`
  has drifted — it calls `integration_hub_stub.handler.make_handler(...,
  sync_callback=True)` (line 164), a kwarg the stub's current `make_handler`
  signature no longer accepts, so the module fails standalone (3 failed, 12
  errors). Flagged by backend-developer in board **m-1292**; it fails identically
  **without** this change's fixes (add-orchestration touches neither the stub nor
  this file), so it is a pre-existing test-infrastructure drift, **not** a defect
  of this change and not test-engineer's to fix here. Recorded for the factory's
  awareness; owner: backend-developer (integration-hub-stub).

## 6. Real-AWS integration (task 8.4 — RUN against dev, PASS)

Task 8.4 (`tests/integration/test_orchestration_dev.py`) ran against the
converged dev stack after the deploy (tasks 10.1/10.2) — **8 passed**,
reproducible across three runs (the last: `8 passed in 341.42s`), secrets read
from Secrets Manager at run time, marked `@pytest.mark.cloud` (skips by default;
`GALAXY_RUN_CLOUD_TESTS=1` to run). The legs and their real-stack evidence:

| Leg | Test | What it proves on the real stack |
|---|---|---|
| Guard rails | `test_guard_rails_no_token_401_and_cpm_403` | tokenless → TMF 401; CPM-role → 403 on reads AND commands (TM-ORCH-01, real Cedar) |
| Happy chain — **TM-ORCH-03** | `test_happy_chain_proves_tm_orch_03_and_coordinator_advance` | two-site order → 6 items all `completed`; the hub `/invoke` + the stub's signed callback complete the durable wait end to end (the TM-ORCH-03 cross-stack grant) and the coordinator **ADVANCE** starts the dependents (the m-1253 proof); plan graph + order-status projections read back |
| Sync trigger + duplicate | `test_sync_trigger_builds_plan_and_duplicate_returns_original` | `planBuildingTrigger` builds/returns the plan; a duplicate returns the **original** (no second plan) |
| Fallout → retry | `test_scripted_failure_fallout_operator_retry_resumes` | unknown-operation failure → fallout task + `PlanItemFalloutEvent` → operator registers the op (config, no deploy) + `retry` resumes to completion |
| Jeopardy probe | `test_jeopardy_probe_inline_callback_stub_resolves_the_wait` | **documented expected-false** — the stub delivers its callback inline, so the live raise/clear needs the change-#8 slow-timer hook; the mechanism is proven by the durable local runner (§3 Req 5) |
| Control callback — **pre-PONR cancel** | `test_control_callback_cancel_pre_ponr_item_reaches_cancelled` | the `cancel` control callback on the version-qualified durable-execution resource delivers end to end (the m-1288/SEC-R2-01 grant) → item `cancelled` |
| Amendment adds a site | `test_amendment_adds_a_site_increments_generation` | a product-ordering supplement → the sync amendment command diffs/applies, generation increments |
| Cancellation mid-flight | `test_cancellation_mid_flight_stops_the_plan` | the plan-level cancellation command stops the plan (no item left in-flight) |

**Teardown / cleanup:** the fallout leg reverts the stub registry in a `finally`
(the `failOnce` operation removed); the throwaway catalog/order state is unique
per run. As in the service-catalog suite, an `active`/`published` spec or pattern
cannot be deleted (the delete guards) and the DSQL plan rows accumulate in dev by
design — recorded, not a leak of concern.

**Coverage notes (honest gaps):**
- The `OrchestrationPlanCreateEvent` **on a `component=orchestration` listener**
  (tasks.md 8.4's sync-trigger leg) is not given a dedicated real-stack listener
  leg: a freshly-registered listener's EventBridge bus rule takes 3–12 min to
  activate in this environment (the service-catalog suite's probe pattern), which
  is disproportionate for one event. The event's **publication** is exercised by
  the plan-build path the sync-trigger leg drives, its **envelope** is validated
  against `contracts/asyncapi/orchestration.yaml` (task 8.2), and the
  **real-stack delivery-to-a-listener** pattern is proven by
  `tests/integration/test_service_catalog_dev.py`'s event leg. Flagged for the
  factory; a dedicated leg can be added if desired.
- Scenario **#13** ("Callback for an unknown item changes nothing") remains
  covered indirectly (§5 N-1); the happy chain's hub-completed wait exercises the
  callback-correlation path on the real stack, but an unmatched-external-ref
  callback leg is not separately asserted here.
- The jeopardy **raise/clear** live leg is expected-false (above); scenarios #19/#20
  are proven by the durable local runner, not the live stack.

This strengthens the matrix's real-stack evidence for #10 (TM-ORCH-03), #15/#16
(pre-PONR cancel), #18 (cancellation), #24 (fallout retry) and #35 (amendment) —
the rows now carry the `int::` legs alongside the unit/durable/contract tests.

## 7. Dependency audits (task 8.5, AGENTS.md §8.6)

- **pip-audit** (`uvx pip-audit`, uv workspace incl. the durable SDK pin
  `aws-durable-execution-sdk-python>=3.1,<3.2`): **No known vulnerabilities.**
- **npm audit** (npm workspaces): **22 vulnerabilities (1 low, 18 moderate,
  3 high)** — all in **dev/build tooling** (`node-tar` via `skills` via
  `@fission-ai/openspec`). `npm audit --omit=dev` → **0 vulnerabilities**. These
  are **pre-existing** (identical count/severity to the set tracked in board
  red-flag m-0941, verified against the merge-base lockfile) and are **not
  introduced by this change** — the change touches no dependency manifest (only
  test files). **Justified** as pre-existing dev-tooling; tracked in m-0941
  (owner devops-engineer). No action within this change.

## 8. Agent evals

N/A — this change delivers no ADK agents (the orchestration agent + MCP tools
are roadmap #10, per the proposal's Out of scope). No eval sets to run.

---

## 9. Regression after review fixes (RC-1..RC-8) — 2026-12-12

The code review (`factory/review-code.md`) raised **RC-1..RC-8** (board
m-1208..m-1215, all raised by code-reviewer, owned by backend-developer). The owner
fixed them in `72d7419c` + `6b609ac2`. This section records the regression run and
the spot-checks required by the regression handoff.

### 9.1 Suite results (all green)

| Suite | Command | Result |
|---|---|---|
| orchestration package | `uv run pytest services/orchestration/tests -q` | **517 passed** (509 + 8 RC regression tests) |
| security | `uv run --with cedarpy pytest tests/security/test_orchestration_security.py -q` | **40 passed** |
| contract + AsyncAPI | `uv run --with schemathesis pytest tests/contract/test_orchestration_contract.py tests/contract/test_orchestration_asyncapi.py -q` | **89 passed** (72 + 17) |
| ruff (lint + format) | `uv run ruff check services/orchestration/src` / `ruff format --check` | clean (17 files) |
| mypy --strict (src) | `uv run mypy --strict src` (from `services/orchestration/`, package config) | **Success: no issues in 17 source files** |

Note: a root-level `uv run mypy --strict services/orchestration/src` reports 2
`[import-untyped]` errors for `botocore` — an artifact of the root invocation not
picking up the package's `ignore_missing_imports` override for `boto3.*`/`botocore.*`
(`services/orchestration/pyproject.toml`). Run from the package directory it is
clean; this is an environment/invocation detail, not a code defect.

### 9.2 RC-3 fix verified against the spec scenario (matrix corrected)

The reviewer flagged that the traceability matrix mapped scenario 20 "Jeopardy clears
on recovery" to the **wrong branch**. The spec scenario is:

> GIVEN an item in jeopardy WHEN the item **completes within its due date** THEN
> jeopardy is cleared on the item and its order.

That is the **completion** leg, not the sweeper's overdue leg. The prior mapping
(`pkg/test_sweeper.py::test_jeopardy_clears_on_recovery_sweeper_leg`) exercises the
OVERDUE branch (`now > due_date`), so it overstated coverage.

**Fix verified.** `item_execution.py::_make_complete_item` now clears the item's
jeopardy (`repository.set_item_jeopardy(..., jeopardy=False, raised_at=None)`) and
writes exactly one `PlanJeopardyClearedEvent` outbox row when the completing item was
in jeopardy; the coordinator's roll-up then drops the plan/order flags naturally. The
regression test `wf/test_item_execution.py::test_rc3_jeopardy_clears_on_recovery`
seeds `jeopardy=True` with a **future** due date (+10 days), completes the item within
it, and asserts the flag clears with exactly one cleared event — the branch the
scenario names. **Matrix row 20 corrected** to map to this test (sweeper leg kept as a
related secondary for the overdue branch).

### 9.3 RC-1..RC-8 regression tests — present and sensitive

All eight fixes carry a dedicated regression test; spot-checks confirm sensitivity:

| RC | Board | Regression test | Sensitivity check |
|---|---|---|---|
| RC-1 empty `externalRef` on poll | m-1208 | `wf/test_item_execution.py::test_rc1_polling_fallback_carries_the_invoke_external_ref` | **FakeHub now rejects an empty `externalRef`** (mirrors the real hub's `PollRequest` minLength 1, `test_item_execution.py:94-107`), closing the reviewer's blind spot; the test asserts every poll carries the invoke's non-empty `ext-1`. |
| RC-2 invalid control ends the wait | m-1209 | `wf/test_item_execution.py::test_rc2_invalid_control_during_operator_wait_reenters` | Asserts the execution **re-enters** the wait (fresh `wait-for-operator-2` callback) and a later valid command still lands — not bricked. |
| RC-3 jeopardy never cleared | m-1210 | `wf/test_item_execution.py::test_rc3_jeopardy_clears_on_recovery` | See §9.2 — completion-within-due-date leg. |
| RC-4 step-retry layer missing | m-1211 | `wf/test_item_execution.py::test_rc4_retryable_failure_retries_before_falling_out` + `test_rc4_non_retryable_failure_falls_out_immediately` | Retryable failure retries then completes; non-retryable falls out immediately. |
| RC-5 saga terminal write outside a step | m-1212 | `wf/test_item_execution.py::test_rc5_saga_terminal_write_is_a_durable_step` | Terminal state + outbox run inside a durable step. |
| RC-6 amendment-added items never started | m-1213 | `test_coordinator.py::test_revision_adds_a_site` | Asserts the ready added item is `running` (advance core starts it after `apply_amendment`), dependents stay `pending`, existing item untouched. |
| RC-7 re-entry wait uncapped | m-1214 | `wf/test_item_execution.py::test_rc7_invalid_command_reentry_applies_the_rollover_guard` | Re-entry wait applies the rollover guard. |
| RC-8 skip always reports `previousState: fallout` | m-1215 | `wf/test_item_execution.py::test_rc8_skip_in_wait_for_completion_reports_actual_previous_state` | Skip in wait-for-completion reports the actual previous state. |

Targeted re-run of the RC tests: `8 passed` (RC-1, RC-2, RC-3, RC-4 ×2, RC-5, RC-7,
RC-8) + `1 passed` (RC-6 coordinator).

**RC-6 sync-path note (m-1236).** The owner raised an open challenge (m-1236) that
the **sync REST** amendment path lacks the plan-item `InvokeFunction` grant, so the
advance-after-apply fix covers the **async** revision branch only; the sync path needs
an out-of-scope change. That thread is addressed to **code-reviewer** for a decision —
not to test-engineer — so it is recorded here for awareness and does not block this
regression verdict. The async path (the normal amendment route) is verified green.

### 9.4 Regression verdict

**PASS.** All affected suites green after RC-1..RC-8 (package 517, security 40,
contract+AsyncAPI 89; ruff + mypy --strict clean), the RC-3 fix implements the spec
scenario with the traceability mapping corrected, and the RC regression tests are
present and sensitive. No new defects.

---

### Verdict rationale

Tasks 8.1/8.2/8.3/8.4/8.5 are complete and green (contract 72, AsyncAPI 17,
security 40, real-AWS integration 8, package 517 after the ORCH-DEFECT-1 fix and
the RC-1..RC-8 review fixes; coverage 86%; audits run; `openspec validate
--strict` passes). The initial
**CHANGES_REQUESTED** was solely because of the **major** defect ORCH-DEFECT-1 (the
amend/retry control-command re-run legs did not realize the spec/design re-run and
were untested). The owner fixed it in `be0defc9` + `b9f313e4`; I independently
verified the fix (the amend leg re-runs `load-context` + refreshes the fingerprint +
re-invokes with the amended payload; the retry leg re-runs the failed step; the
execution self-heals; the `-r<k>` naming is replay-safe — confirmed by a
handler-invocation probe and the SDK's `validate_checkpoint`) and re-ran the
affected suites (package 509, security 40, contract+AsyncAPI 89 — all green; ruff +
mypy --strict clean). ORCH-DEFECT-1 is **resolved** (board m-1184 verified + closed
by the raiser). The code review then raised RC-1..RC-8; the owner fixed them
(`72d7419c`, `6b609ac2`) and I regression-verified them (§9 — all green, the RC-3
traceability mapping corrected). Task 8.4 (real-AWS integration) then ran against
the converged dev stack after the deploy (tasks 10.1/10.2) and **passed** — 8
tests, reproducible across three runs, secrets from Secrets Manager at run time
(§6); its checkbox is ticked. The verdict is **PASS** — the test-stage gate is met.