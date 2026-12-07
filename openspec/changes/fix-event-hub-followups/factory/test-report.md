# Test report: fix-event-hub-followups

Verdict: **FAIL** (task 6.2 real-AWS run found two open **major** defects — see
› Defects; the unit/contract/coverage verdict for 6.1/6.3/6.4 below is unchanged
and still PASS)
Run: 2026-12-07T14:04Z–14:35Z · task 6.2 real-AWS integration against the
deployed dev environment (`Galaxy-dev-EventHub`, us-east-2); test-hardening
tasks 6.1/6.3/6.4 run 2026-12-07T04:04Z · abc4baf

Scope: test-hardening tasks **6.1, 6.3, 6.4** (unit/contract/coverage/audits —
unchanged, still PASS) **plus task 6.2** (the real-AWS integration checks, run
now that the deploy is done). Task 6.2 extended
`tests/integration/test_event_hub_dev.py` with the three fix-story checks
(design › Test design hooks › Real-AWS integration) and ran the full cloud
suite against dev. **It does not pass**: check 12 fails on a defect in this
change (DEF-6.2-1) and check 4 fails on an external defect in the deployed dev
environment (DEF-6.2-2); check 7 is flaky as a result of DEF-6.2-2. The two
core fixes are proven on real AWS (checks 10 and 11 pass). Task 6.2 stays
**unticked** until the defects are fixed and the suite is re-run green.

## Traceability

All 8 spec scenarios of the delta (`specs/event-hub/spec.md`): 4 under the
MODIFIED registration requirement, 3 under "Registration is acknowledged only
when delivery is active", 1 under "A failed registration leaves no delivery
behind".

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| event-hub | TMF688 hub and listener registration | Listener receives matching events only | `services/event-hub/tests/test_provisioning.py::test_pattern_orderid_key`, `::test_pattern_event_type_key`, `::test_pattern_component_key`, `::test_pattern_subject_key`, `::test_pattern_source_key_exact`, `::test_pattern_empty_query_matches_all`, `::test_pattern_and_ed_all_keys` (the derived bus pattern is the delivery filter); `test_subscriptions.py::test_register_201_with_location_and_resource` (the rule carries the query-derived pattern). Real-AWS end-to-end: `tests/integration/test_event_hub_dev.py::test_publish_delivers_matching_event_and_not_non_matching` (cloud check 2) — PASS (a matching event is delivered, a non-matching one is not) | PASS |
| event-hub | TMF688 hub and listener registration | Registration returns the subscription resource | `services/event-hub/tests/test_subscriptions.py::test_register_201_with_location_and_resource`; contract: `tests/contract/test_event_hub_contract.py::test_register_returns_201_with_location_and_subscription_resource` | PASS |
| event-hub | TMF688 hub and listener registration | Unregistered listener stops receiving | `services/event-hub/tests/test_subscriptions.py::test_unregister_deletes_rule_before_retiring_and_deletes_queues` (the rule is deleted **before** the row is retired — no delivery path remains); contract: `tests/contract/test_event_hub_contract.py::test_unregister_removes_the_hub_owned_rule_from_the_bus` | PASS |
| event-hub | TMF688 hub and listener registration | Unregistration removes the hub-owned delivery rule | `services/event-hub/tests/test_subscriptions.py::test_unregister_deletes_rule_before_retiring_and_deletes_queues`, `test_provisioning.py::test_delete_delivery_rule_removes_the_rule`, `::test_delete_delivery_rule_resource_not_found_is_success`, `::test_delete_and_describe_target_the_custom_bus`; contract: `tests/contract/test_event_hub_contract.py::test_unregister_removes_the_hub_owned_rule_from_the_bus` (rule GONE, re-delete 404). Real-AWS end-to-end: **`tests/integration/test_event_hub_dev.py::test_unregister_removes_the_delivery_rule_from_the_bus` (task 6.2 check 11) — PASS** (after unregister `DescribeRule` raises `ResourceNotFoundException` — the rule is gone, not disabled; also `test_unregister_stops_delivery` check 3 updated from the stale `DISABLED` assertion to the rule-removed behavior — PASS) | PASS |
| event-hub | Registration is acknowledged only when delivery is active | Event-type-filtered listener receives every matching event published after acknowledgment | `services/event-hub/tests/test_provisioning.py::test_canary_matches_the_derived_pattern` (table-driven over the five query keys + empty: the canary matches the derived pattern field-for-field, so any event of that type matching the pattern is delivered by the bus), `::test_canary_defaults_per_query_shape`, `::test_verify_activation_happy_path`, `::test_verify_activation_rule_state_enabled_after_n_polls`; `test_subscriptions.py::test_register_swaps_targets_to_the_consumer_queue` (rule ENABLED + canary observed + consumer target attached **before** the 201). Real-AWS end-to-end: **`tests/integration/test_event_hub_dev.py::test_event_type_filter_registration_delivers_events_published_immediately` (task 6.2 check 10) — PASS** (register `eventType=ProductSpecificationStateChangeEvent` → 201 → two matching events published immediately after the acknowledgment → both delivered; the m-0082 silent-miss case is gone) | PASS |
| event-hub | Registration is acknowledged only when delivery is active | Acknowledged registration has an active delivery rule | `services/event-hub/tests/test_subscriptions.py::test_register_swaps_targets_to_the_consumer_queue`; `test_provisioning.py::test_verify_activation_happy_path`, `::test_swap_targets_adds_consumer_then_removes_probe`, `::test_verify_delivery_policy_hub_owned_ok` | PASS |
| event-hub | Registration is acknowledged only when delivery is active | Re-registration after unregistration with a different query succeeds | `services/event-hub/tests/test_subscriptions.py::test_unregister_then_reregister_with_different_query_converges` (rule removed → deterministic name free → new pattern is what the bus carries). Real-AWS end-to-end: **`tests/integration/test_event_hub_dev.py::test_reregister_with_different_query_delivers_new_not_old` (task 6.2 check 12) — FAIL (DEF-6.2-1)**: register → unregister → immediately re-register the same consumer with a different query returns **HTTP 500** (`QueueDeletedRecently`), not 201 — the spec scenario fails on real AWS | FAIL |
| event-hub | A failed registration leaves no delivery behind | Activation timeout fails the registration and leaves nothing behind | `services/event-hub/tests/test_subscriptions.py::test_register_activation_timeout_compensates_and_leaves_nothing` (503, non-empty code/reason, rule DELETED, queues deleted, row retired), `::test_activation_timeout_does_not_consume_the_idempotency_key` (same-key retry converges); `test_provisioning.py::test_verify_activation_stage_a_timeout`, `::test_verify_activation_stage_b_timeout`, `::test_verify_delivery_policy_missing_is_503`; contract: `tests/contract/test_event_hub_contract.py::test_activation_timeout_is_a_tmf_503_and_leaves_nothing_behind` | PASS |

Supporting (design › D3 reconciliation, threat-model T-3 — not a spec scenario
of this delta but delivered by it): `test_sweeper.py::test_reconciliation_runs_after_the_outbox_sweep`,
`::test_reconciliation_keeps_rules_with_an_active_row`, `::test_reconciliation_keeps_untagged_and_foreign_rules`,
`::test_reconciliation_skips_invalid_consumer_ids`, `::test_reconciliation_paginates_rules`,
`::test_reconciliation_failure_does_not_affect_republish_totals`.
TM-F1 canary skip: `test_demo_consumer.py::test_canary_message_is_skipped_with_no_dedupe_or_fault_interaction`,
`::test_canary_skip_is_logged_with_a_correlation_id`, `::test_normal_event_still_processed_after_a_canary`.

**Task 6.2 — real-AWS integration run (this report, 2026-12-07).** The three
fix-story legs were added to `tests/integration/test_event_hub_dev.py` as
checks 10–12 and the full cloud suite (12 checks) was run against the deployed
dev environment with `GALAXY_RUN_CLOUD_TESTS=1`. Results and defects are in
› Real-AWS integration run (task 6.2) below. The timeout/compensation path
remains covered deterministically by the unit fakes (recorded deviation, board
m-0312) — a deployed Lambda cannot have a per-test toggle, and the canary is
synthesized to match any valid pattern by construction.

## Real-AWS integration run (task 6.2)

Command: `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest
tests/integration/test_event_hub_dev.py -v` against the deployed dev
environment (`Galaxy-dev-EventHub`, us-east-2; API
`https://aewequ8r24.execute-api.us-east-2.amazonaws.com`, bus `galaxy-events`).
Secrets (the M2M client secret, the admin password) are read from **Secrets
Manager at run time** (the conftest fixtures) — never hard-coded. First full
run 2026-12-07T14:04–14:19Z (894 s); the three non-green checks were re-run
individually to rule out flakiness.

The twelve `@pytest.mark.cloud` checks (9 delivered task-7.3 checks + the 3 new
task-6.2 fix-story checks):

| # | Check | Result | Notes |
|---|---|---|---|
| 1 | `test_register_listener_provisions_queue_dlq_and_rule` | PASS | queue + DLQ (`maxReceiveCount=5`) + rule with the derived pattern |
| 2 | `test_publish_delivers_matching_event_and_not_non_matching` | PASS | matching delivered, non-matching not |
| 3 | `test_unregister_stops_delivery` | PASS | **updated this task**: the stale `DISABLED` assertion replaced with the rule-removed behavior (`ResourceNotFoundException`) per D2/ADR-0011 |
| 4 | `test_sweeper_recovers_unpublished_outbox_row` | **FAIL** | **DEF-6.2-2** (external): the direct sweeper invoke returns `FunctionError: UndefinedTable: relation "service_ordering_outbox" does not exist` — the deployed sweeper registry references a table that does not exist in DSQL. The `demo_outbox` republish itself still happens (it is swept before the missing table), but the invocation errors |
| 5 | `test_full_demo_story_poison_dead_letter_redrive_dedupe` | PASS | publish → deliver → poison → dead-letter → redrive → dedupe skip |
| 6 | `test_unauthenticated_hub_call_is_tmf_401` | PASS | TMF-shaped 401 |
| 7 | `test_sweeper_demo_mode_is_recovered_by_the_scheduled_sweeper` | FLAKY | failed the first full run, **passed the single re-run**. The scheduled sweeper republishes the `demo_outbox` row before crashing on the missing `service_ordering_outbox` (DEF-6.2-2), so recovery works but the window is tight; the crash makes the scheduled sweeper unreliable. Not a consistent defect — tracked under DEF-6.2-2 |
| 8 | `test_unbound_source_publish_is_forbidden_403` | PASS | D10 binding vs real Cedar |
| 9 | `test_slow_consumer_does_not_block_others` | PASS | isolation |
| 10 | `test_event_type_filter_registration_delivers_events_published_immediately` **(new, task 6.2)** | **PASS** | the m-0082 case: register `eventType=ProductSpecificationStateChangeEvent` → 201 (delivery verified active) → two matching events published immediately → **both delivered**; no silent miss |
| 11 | `test_unregister_removes_the_delivery_rule_from_the_bus` **(new, task 6.2)** | **PASS** | after unregister `DescribeRule` raises `ResourceNotFoundException` — the rule is **gone**, not disabled (the m-0093 orphan case) |
| 12 | `test_reregister_with_different_query_delivers_new_not_old` **(new, task 6.2)** | **FAIL** | **DEF-6.2-1** (this change): register → unregister → immediately re-register the same consumer with a different query returns **HTTP 500** (`QueueDeletedRecently`), not 201 — the spec scenario *Re-registration after unregistration with a different query succeeds* fails on real AWS |

**The two core fixes are proven on real AWS:** check 10 (m-0082 activation
guarantee) and check 11 (m-0093 rule removal) both pass. The re-registration
scenario (check 12) — a new spec requirement of this change — fails on DEF-6.2-1.

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| event-hub unit (incl. new `test_deps.py`) | `uv run pytest services/event-hub/tests -q` | 198 | 0 | 0 | ~1 s |
| Contract (all components, incl. 3 new event-hub tests) | `uv run --with schemathesis pytest tests/contract -q` | 259 | 0 | 1 | 103 s |
| Root collection (zero collection errors, task 2.2 invariant) | `uv run pytest --collect-only -q` | 1841 collected, 0 errors | — | — | <1 s |
| OpenSpec validation | `npx openspec validate fix-event-hub-followups --strict` | valid | — | — | — |
| **Real-AWS integration (task 6.2, dev)** | `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_event_hub_dev.py -q` | **9** (+1 flaky passed on re-run) | **2** (checks 4, 12) | 0 | 894 s |

The real-AWS suite is the only non-green suite: check 12 fails on DEF-6.2-1
(this change) and check 4 fails on DEF-6.2-2 (external, deployed dev
environment). Check 7 is flaky under DEF-6.2-2 (passed the single re-run).
The event-hub unit count is 198 now (was 192 at abc4baf) — the six added tests
came from the build-stage fixes (a74e5ba canary re-publish, 3642df0/e0e77a2
rule-delete path), all green.

Flakiness: the unit/contract suites needed no re-runs. In the real-AWS run,
check 7 (`test_sweeper_demo_mode_is_recovered_by_the_scheduled_sweeper`) failed
the first full run and passed the single re-run — flaky under DEF-6.2-2 (the
scheduled sweeper crashes on the missing `service_ordering_outbox` after
republishing the `demo_outbox` row, so recovery works but the window is tight).
Tracked under DEF-6.2-2, not a separate test defect.

## Coverage

`services/event-hub` (changed package), `uv run pytest services/event-hub/tests --cov=event_hub`:

| Module | Lines % | Notes |
|---|---|---|
| `config.py` | 100% | |
| `dead_letters.py` | 92% | |
| `demo/consumer.py` | 92% | |
| `demo/m2m.py` | 90% | |
| `demo/publisher.py` | 97% | |
| `deps.py` | 100% | was 61% — the new `test_deps.py` covers the boto3 adapter translation (test-eh-3 `EventBusName` lesson, SQS lowercase `tags` vs EventBridge `{Key,Value}` `Tags`, lazy production seams incl. STS under moto) |
| `provisioning.py` | 90% | |
| `publish.py` | 97% | |
| `router.py` | 97% | |
| `subscriptions.py` | 91% | |
| `sweeper.py` | 94% | |
| `tmf_helpers.py` | 83% | |
| **TOTAL** | **93%** | threshold 80% — met; every module ≥ 80% |

## Dependency audits (task 6.4, AGENTS.md §8.6)

- **pip-audit** (`uv run --with pip-audit pip-audit`, full uv workspace incl. the
  new root dev group): **No known vulnerabilities found.** The 11 skipped
  dependencies are the workspace members themselves (`galaxy-*`, local packages
  absent from PyPI) — expected, not a gap.
- **npm audit** (npm workspaces, 525 packages): **22 findings, all dev-tooling;
  `npm audit --omit=dev` reports 0 vulnerabilities** — every production/runtime
  dependency is clean. Findings and justification:
  - `@fission-ai/openspec` (high, via `skills` → `tar`): the OpenSpec CLI is
    **pinned to 2.3.0 by AGENTS.md §3**; it is a local spec tooling CLI, never
    deployed. Fixing requires an AGENTS.md pin change (factory/human decision),
    out of this change's scope. Re-audit when the factory next bumps openspec.
  - `jest` tree (moderate, via `glob`/`minimatch`): infra **test** dependency
    (`infra/package.json`), never shipped; `npm audit fix` (non-breaking) does
    not resolve it, `--force` would downgrade jest (breaking).
  - `aws-cdk-lib` (low, bundled `minimatch@11.0.9`): CDK is a build tool; the
    fix needs a newer aws-cdk-lib release — flagged for the next infra bump.
  - Recorded per the task's "fixed **or recorded with a justification**"
    criterion; no lockfile churn was made for a non-fixing `npm audit fix`.

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| DEF-6.2-1 | major | Re-registration after unregistration with a different query succeeds (spec delta, ADDED req "Registration is acknowledged only when delivery is active") | `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest tests/integration/test_event_hub_dev.py::test_reregister_with_different_query_delivers_new_not_old -q` (dev) | register → unregister → re-register the same consumer with a different query → **201** | **HTTP 500** `{'code':'500','reason':'InternalServerError'}` — `botocore QueueDeletedRecently: You must wait 60 seconds after deleting a queue before you can create another with the same name`. Unregister deletes the hub-owned queue; SQS's 60 s name cooldown blocks the re-create; `_ensure_queue` handles `QueueAlreadyExists`/`QueueNameExists` but **not** `QueueDeletedRecently`, so it re-raises as an unhandled 500 (not even a TMF-shaped 503). Board **m-0366** | `services/event-hub/src/event_hub/provisioning.py` (`_ensure_queue`), `services/event-hub/src/event_hub/subscriptions.py` (`unregister_listener` queue deletion) | backend-developer |
| DEF-6.2-2 | major | Unpublished event is recovered (sweeper) — integration check 4; also kills the D3 reconciliation in dev | `GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit uv run pytest tests/integration/test_event_hub_dev.py::test_sweeper_recovers_unpublished_outbox_row -q` (dev); or read the sweeper log group — `[ERROR] UndefinedTable` every minute | the sweeper republishes the unpublished `demo_outbox` row and the invoke succeeds | the deployed sweeper's `GALAXY_OUTBOX_TABLES` includes `service_ordering_outbox`, but that table **does not exist in DSQL** (`Galaxy-dev-ServiceOrdering` is not among the ten deployed stacks — the migration never ran). `_sweep_table`'s initial `conn.execute` is outside any try/except, so `UndefinedTable` aborts the whole sweep → `FunctionError`. The `demo_outbox` republish still happens (swept before the missing table), but the invocation errors and the **D3 reconciliation (after the loop) never runs**. Board **m-0367**. External — this branch's CDK registry does NOT include `service_ordering_outbox`; the entry comes from the stacked `change/add-service-ordering` | `infra/lib/event-hub-stack.ts` (deployed registry env), `services/event-hub/src/event_hub/sweeper.py` (no per-table error containment) | devops-engineer (dev env state) + backend-developer (per-table containment hardening) |
| DEF-6.2-3 | major | D3 orphan-rule reconciliation (design › D3) — not a spec-delta scenario, but a delivered-by-this-change feature | read the sweeper log group — `AccessDeniedException ... events:ListRules` every minute (pre-DEF-6.2-2) | the scheduled sweeper lists the hub's rules and deletes orphans | the sweeper role's `events:ListRules` grant is scoped to the bus ARN, but the service evaluates `ListRules` against `rule/<bus>/*` → `AccessDeniedException`; reconciliation never succeeds. Board **m-0364**. (Currently masked by DEF-6.2-2, which crashes the sweep before reconciliation — both must be fixed for D3 to work.) | `infra/lib/event-hub-stack.ts` (sweeper `events:ListRules` resource) | devops-engineer |

Three open **major** defects → verdict **FAIL**. DEF-6.2-1 is this change's
(re-registration scenario, a new spec requirement of the delta). DEF-6.2-2 and
DEF-6.2-3 are the deployed dev environment's sweeper (DEF-6.2-2 external — from
the stacked `change/add-service-ordering`; DEF-6.2-3 this change's IAM grant).
All three are on the board (m-0366, m-0367, m-0364).

Observations (not defects, no action required for this change):

1. `tests/contract/test_event_hub_contract.py` carries **pre-existing** ruff
   deviations (I001 import order, 4× RUF100 unused noqa, RUF059, one format
   split) that predate this change and are not flagged by the repo's lint gate
   (the gate does not run plain ruff over `tests/contract`). My additions are
   lint/format/mypy clean; the new `test_deps.py` is fully clean.
2. `config.activation_budget_s()` guards only unparseable values (the delivered
   int-guard style); a negative `GALAXY_EVENTHUB_ACTIVATION_BUDGET_S` parses and
   is used as-is (an operational misconfiguration would make the activation
   window expire immediately — visible as 503s, not silent). Pinned by
   `test_deps.py::test_config_reads_the_activation_env_with_the_int_guard`.

## Agent evals

N/A — this change has no agent work (design › MCP and agents: N/A; no
`agents/**` files changed).

## New/changed test files

- `tests/contract/test_event_hub_contract.py` — +3 tests (activation-timeout
  503 + key-not-consumed retry convergence; unregister rule removal; contract
  503 examples vs the TMF Error schema) + module docstring update.
- `services/event-hub/tests/test_deps.py` — new, 14 tests (boto3 adapter
  translation + lazy production seams).
- `tests/integration/test_event_hub_dev.py` — **task 6.2**: +3 real-AWS checks
  (`test_event_type_filter_registration_delivers_events_published_immediately`,
  `test_unregister_removes_the_delivery_rule_from_the_bus`,
  `test_reregister_with_different_query_delivers_new_not_old`); check 3
  (`test_unregister_stops_delivery`) updated from the stale `DISABLED`
  assertion to the rule-removed behavior (`ResourceNotFoundException`); new
  `rule_describe_code` helper; registration client timeout raised to 30 s (the
  activation check is bounded by a 20 s budget); module docstring updated
  (nine → twelve checks).
