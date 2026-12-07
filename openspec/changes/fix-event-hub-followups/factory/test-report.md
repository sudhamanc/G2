# Test report: fix-event-hub-followups

Verdict: **PASS**
Run: 2026-12-07T04:04Z · abc4baf (test commit on `change/fix-event-hub-followups`; build base 700c340)

Scope: test-hardening tasks **6.1, 6.3, 6.4**. Task **6.2** (real-AWS integration
checks) is deferred to after the deploy stage (task 8.2) per the handoff — its
test code exists in `tests/integration/test_event_hub_dev.py` (the nine
`@pytest.mark.cloud` checks) and the three fix-story legs are specified in
design › Test design hooks; they are **not run here** and 6.2 stays unticked.

## Traceability

All 8 spec scenarios of the delta (`specs/event-hub/spec.md`): 4 under the
MODIFIED registration requirement, 3 under "Registration is acknowledged only
when delivery is active", 1 under "A failed registration leaves no delivery
behind".

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| event-hub | TMF688 hub and listener registration | Listener receives matching events only | `services/event-hub/tests/test_provisioning.py::test_pattern_orderid_key`, `::test_pattern_event_type_key`, `::test_pattern_component_key`, `::test_pattern_subject_key`, `::test_pattern_source_key_exact`, `::test_pattern_empty_query_matches_all`, `::test_pattern_and_ed_all_keys` (the derived bus pattern is the delivery filter); `test_subscriptions.py::test_register_201_with_location_and_resource` (the rule carries the query-derived pattern). Real-AWS end-to-end delivery: task 6.2 leg (deferred; existing cloud check 2 in `tests/integration/test_event_hub_dev.py` covers matching vs non-matching delivery) | PASS |
| event-hub | TMF688 hub and listener registration | Registration returns the subscription resource | `services/event-hub/tests/test_subscriptions.py::test_register_201_with_location_and_resource`; contract: `tests/contract/test_event_hub_contract.py::test_register_returns_201_with_location_and_subscription_resource` | PASS |
| event-hub | TMF688 hub and listener registration | Unregistered listener stops receiving | `services/event-hub/tests/test_subscriptions.py::test_unregister_deletes_rule_before_retiring_and_deletes_queues` (the rule is deleted **before** the row is retired — no delivery path remains); contract: `tests/contract/test_event_hub_contract.py::test_unregister_removes_the_hub_owned_rule_from_the_bus` | PASS |
| event-hub | TMF688 hub and listener registration | Unregistration removes the hub-owned delivery rule | `services/event-hub/tests/test_subscriptions.py::test_unregister_deletes_rule_before_retiring_and_deletes_queues`, `test_provisioning.py::test_delete_delivery_rule_removes_the_rule`, `::test_delete_delivery_rule_resource_not_found_is_success`, `::test_delete_and_describe_target_the_custom_bus`; contract: `tests/contract/test_event_hub_contract.py::test_unregister_removes_the_hub_owned_rule_from_the_bus` (rule GONE, re-delete 404) | PASS |
| event-hub | Registration is acknowledged only when delivery is active | Event-type-filtered listener receives every matching event published after acknowledgment | `services/event-hub/tests/test_provisioning.py::test_canary_matches_the_derived_pattern` (table-driven over the five query keys + empty: the canary matches the derived pattern field-for-field, so any event of that type matching the pattern is delivered by the bus), `::test_canary_defaults_per_query_shape`, `::test_verify_activation_happy_path`, `::test_verify_activation_rule_state_enabled_after_n_polls`; `test_subscriptions.py::test_register_swaps_targets_to_the_consumer_queue` (rule ENABLED + canary observed + consumer target attached **before** the 201). Real-AWS end-to-end: task 6.2 leg 1 (deferred) | PASS |
| event-hub | Registration is acknowledged only when delivery is active | Acknowledged registration has an active delivery rule | `services/event-hub/tests/test_subscriptions.py::test_register_swaps_targets_to_the_consumer_queue`; `test_provisioning.py::test_verify_activation_happy_path`, `::test_swap_targets_adds_consumer_then_removes_probe`, `::test_verify_delivery_policy_hub_owned_ok` | PASS |
| event-hub | Registration is acknowledged only when delivery is active | Re-registration after unregistration with a different query succeeds | `services/event-hub/tests/test_subscriptions.py::test_unregister_then_reregister_with_different_query_converges` (rule removed → deterministic name free → new pattern is what the bus carries). Real-AWS end-to-end: task 6.2 leg 3 (deferred) | PASS |
| event-hub | A failed registration leaves no delivery behind | Activation timeout fails the registration and leaves nothing behind | `services/event-hub/tests/test_subscriptions.py::test_register_activation_timeout_compensates_and_leaves_nothing` (503, non-empty code/reason, rule DELETED, queues deleted, row retired), `::test_activation_timeout_does_not_consume_the_idempotency_key` (same-key retry converges); `test_provisioning.py::test_verify_activation_stage_a_timeout`, `::test_verify_activation_stage_b_timeout`, `::test_verify_delivery_policy_missing_is_503`; contract: `tests/contract/test_event_hub_contract.py::test_activation_timeout_is_a_tmf_503_and_leaves_nothing_behind` | PASS |

Supporting (design › D3 reconciliation, threat-model T-3 — not a spec scenario
of this delta but delivered by it): `test_sweeper.py::test_reconciliation_runs_after_the_outbox_sweep`,
`::test_reconciliation_keeps_rules_with_an_active_row`, `::test_reconciliation_keeps_untagged_and_foreign_rules`,
`::test_reconciliation_skips_invalid_consumer_ids`, `::test_reconciliation_paginates_rules`,
`::test_reconciliation_failure_does_not_affect_republish_totals`.
TM-F1 canary skip: `test_demo_consumer.py::test_canary_message_is_skipped_with_no_dedupe_or_fault_interaction`,
`::test_canary_skip_is_logged_with_a_correlation_id`, `::test_normal_event_still_processed_after_a_canary`.

**Deferred (task 6.2, runs after deploy 8.2):** the real-AWS end-to-end legs
(register-with-eventType-filter → immediate publish → delivered; unregister →
`DescribeRule` raises `ResourceNotFoundException`; re-register with a different
query → new delivers, old does not). The timeout/compensation path is covered
deterministically by the unit fakes above (recorded deviation, board m-0312).

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| event-hub unit (incl. new `test_deps.py`) | `uv run pytest services/event-hub/tests -q` | 192 | 0 | 0 | ~1 s |
| Contract (all components, incl. 3 new event-hub tests) | `uv run --with schemathesis pytest tests/contract -q` | 259 | 0 | 1 | 103 s |
| Root collection (zero collection errors, task 2.2 invariant) | `uv run pytest --collect-only -q` | 1841 collected, 0 errors | — | — | <1 s |
| OpenSpec validation | `npx openspec validate fix-event-hub-followups --strict` | valid | — | — | — |

No flaky tests observed (no test needed a re-run).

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
| — | — | — | — | — | — | — | — |

No open defects. Observations (not defects, no action required for this change):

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
