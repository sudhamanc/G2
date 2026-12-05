# Test Report — add-event-hub

**Stage:** test (pre-deploy hardening) · **Agent:** test-engineer
**Run:** 2026-12-05T05:25Z · **git:** `23eec52` (branch `change/add-identity-access`)
**Oracle:** `openspec/changes/add-event-hub/specs/event-hub/spec.md` (9 requirements, 21 scenarios)

## Verdict: PASS — pre-deploy hardening

Tasks 7.1 (contract), 7.2 (envelope drift), 7.5 (dependency audits) and
build-2 (smoke-probe unit tests) **pass**; the 7.3 real-AWS integration
checks are **written and skip cleanly** (they run after the deploy stage,
task 9.2 — the m-0015 lesson); coverage is **≥ 80%** on both changed
packages (§3); the 21-scenario traceability matrix is **complete** (§1).

One **major product defect** was found outside the test-engineer write
scope and is reported, not fixed (§4): `scripts/demo-event-hub.py` publishes
an order-scoped event without `orderid`, which the hub boundary rejects —
the demo story fails at step 2. It does not affect the hub capability's
test surface (the integration checks pass `orderid` correctly) but it blocks
the deploy-stage demo (task 9.3). Owner: devops-engineer (board m-0035).

Result key: ✅ pass · ⏳ written, verification pending deploy (task 9.2).

---

## 1. Traceability matrix (21 scenarios)

Suites: `eh` = `services/event-hub/tests/` · `pc` = `packages/py-common/tests/`
· `ct` = `tests/contract/` (Schemathesis + direct WSGI calls) ·
`int` = `tests/integration/` (cloud, ⏳ until 9.2) ·
`scripts` = `tests/scripts/` (node --test).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | TMF688 hub and listener registration | Listener receives matching events only | int `test_publish_delivers_matching_event_and_not_non_matching`; eh `test_provisioning.py::test_pattern_event_type_key`, `::test_pattern_orderid_key`, `::test_pattern_and_ed_all_keys` (rule-pattern derivation); ct conformance | ⏳ int / ✅ unit |
| 2 | TMF688 hub and listener registration | Registration returns the subscription resource | ct `test_event_hub_contract.py::test_register_returns_201_with_location_and_subscription_resource`; eh `test_subscriptions.py::test_register_201_with_location_and_resource`, `::test_list_hub_paging_headers_and_fields` | ✅ |
| 3 | TMF688 hub and listener registration | Unregistered listener stops receiving | int `test_unregister_stops_delivery`; eh `test_subscriptions.py::test_unregister_disables_rule_before_retiring_and_deletes_queues`, `test_provisioning.py::test_disable_delivery_rule_calls_disable_rule` | ⏳ int / ✅ unit |
| 4 | Event envelope follows the platform convention | Well-formed event passes | ct `test_publish_valid_envelope_is_accepted_and_put_on_the_bus`; eh `test_publish.py::test_valid_envelope_passes`, `::test_put_events_mapping` | ✅ |
| 5 | Event envelope follows the platform convention | Malformed envelope is rejected | ct `test_publish_missing_correlationid_is_rejected_naming_the_field`; eh `test_publish.py::test_missing_correlationid_is_named` (+ every other named-field rule test) | ✅ |
| 6 | Event envelope follows the platform convention | Non-order event without orderid is accepted | ct `test_publish_non_order_event_without_orderid_is_accepted`; eh `test_publish.py::test_non_order_event_without_orderid_is_accepted`, `::test_order_scope_uses_the_type_name_heuristic`; drift `test_build_envelope_validates_against_the_asyncapi_schema` | ✅ |
| 7 | Each consumer has an isolated delivery queue with a dead-letter | Poison message lands in the dead-letter after five attempts | int `test_full_demo_story_poison_dead_letter_redrive_dedupe`; eh `test_provisioning.py::test_provision_hub_owned_sets_redrive_policy` (maxReceiveCount=5), `test_demo_consumer.py::test_fault_releases_the_claim_and_raises` | ⏳ int / ✅ unit |
| 8 | Each consumer has an isolated delivery queue with a dead-letter | A slow consumer does not block others | int `test_slow_consumer_does_not_block_others`; eh `test_provisioning.py::test_provision_hub_owned_sets_redrive_policy` (per-registration isolated pipeline, D2) | ⏳ int / ✅ unit |
| 9 | The outbox sweeper republishes unpublished events | Unpublished event is recovered | int `test_sweeper_recovers_unpublished_outbox_row`; eh `test_sweeper.py::test_unpublished_row_is_recovered`, `::test_handler_returns_totals` | ⏳ int / ✅ unit |
| 10 | The outbox sweeper republishes unpublished events | Sweeper does not duplicate published events | eh `test_sweeper.py::test_success_clears_existing_state` (conditional `published_at IS NULL` update), `test_demo_consumer.py::test_duplicate_event_skipped_with_no_double_effect` (consumer dedupe makes a rare double-publish effect-free); int dedupe-skip leg of `test_full_demo_story_poison_dead_letter_redrive_dedupe` | ✅ unit / ⏳ int |
| 11 | Consumers are idempotent on event id | Redelivered event has no double effect | eh `test_demo_consumer.py::test_duplicate_event_skipped_with_no_double_effect`, `::test_first_processing_claims_the_event`; int `test_full_demo_story_poison_dead_letter_redrive_dedupe` (dedupe-skip leg) | ✅ unit / ⏳ int |
| 12 | Operators can redrive dead-lettered messages | Redrive after fixing the consumer | eh `test_dead_letters.py::test_redrive_happy_path_with_audit_row`, `test_demo_consumer.py::test_redrive_after_fixing_reprocesses`; int `test_full_demo_story_poison_dead_letter_redrive_dedupe` | ✅ unit / ⏳ int |
| 13 | Operators can redrive dead-lettered messages | Redrive of an unknown message is rejected | ct `test_redrive_of_an_unknown_message_is_404`; eh `test_dead_letters.py::test_redrive_unknown_message_id_is_404_and_touches_nothing` | ✅ |
| 14 | Operators can redrive dead-lettered messages | Unauthorized redrive is forbidden | ct `test_redrive_without_permission_is_403_and_message_stays` (deny-policy client; message stays in the DLQ); eh `test_router.py::test_cedar_deny_is_403`; pc `test_policy.py::test_explicit_deny_raises_403_and_writes_denied_audit` | ✅ |
| 15 | Correlation survives the whole event path | Correlation id reaches consumer logs | eh `test_demo_consumer.py::test_correlation_and_orderid_reach_the_logs`; int demo-story log observations | ✅ unit / ⏳ int |
| 16 | Correlation survives the whole event path | Order id reaches the consumer alongside the correlation id | eh `test_demo_consumer.py::test_correlation_and_orderid_reach_the_logs`, `::test_non_order_event_logs_without_orderid`; int demo story | ✅ unit / ⏳ int |
| 17 | Listener registration is idempotent and validated | Duplicate registration returns the original result | ct `test_duplicate_idempotency_key_returns_the_original_result`; eh `test_subscriptions.py::test_duplicate_idempotency_key_returns_original_result`, `::test_missing_idempotency_key_is_rejected` | ✅ |
| 18 | Listener registration is idempotent and validated | Invalid query is rejected with a TMF error | ct `test_invalid_query_is_rejected_with_a_tmf_400`, `test_invalid_callback_is_rejected_with_a_tmf_400`; eh `test_subscriptions.py::test_invalid_query_key_is_rejected_without_a_row`, `test_provisioning.py::test_validate_query_rejects_unknown_key` | ✅ |
| 19 | Hub APIs are authenticated and authorized from day one | Missing token is rejected with a TMF error | ct `test_missing_token_is_rejected_with_a_tmf_401`; eh `test_router.py::test_missing_token_is_401`; int `test_unauthenticated_hub_call_is_tmf_401`; scripts `smoke-test-event-hub.test.mjs` (the deployed 401 probe) | ✅ / ⏳ int |
| 20 | Hub APIs are authenticated and authorized from day one | Caller without hub permission is forbidden | ct `test_register_without_hub_permission_is_403_and_registers_nothing`; eh `test_router.py::test_cedar_deny_is_403`; pc `test_policy.py::test_explicit_deny_raises_403_and_writes_denied_audit` | ✅ |
| 21 | Hub APIs are authenticated and authorized from day one | Policy-service outage fails closed | eh `test_router.py::test_policy_outage_fails_closed_503`, `test_publish.py::test_policy_outage_fails_closed`; pc `test_policy.py::test_vp_error_fails_closed_503_with_failed_audit` | ✅ |

**Coverage of scenarios: 21/21 have ≥ 1 passing test.** Scenarios 1, 3, 7–12,
15, 16, 19 additionally have cloud integration tests that execute after
deploy 9.2 (written; ⏳).

The Schemathesis contract suite (§2) is a cross-cutting conformance check
over all 8 operations (status conformance, TMF `Error` bodies, resource
schemas, paging headers, `Idempotency-Key`); it is **green (51/51 with the
other contract modules)** against the delivered code.

---

## 2. Suite results (final run, `23eec52`)

| Suite | Command | Result |
|---|---|---|
| event-hub unit | `uv run pytest services/event-hub/tests -q --cov=event_hub` | **126 passed** |
| py-common unit | `uv run pytest packages/py-common/tests -q --cov=galaxy_common` | **160 passed** (1 Powertools warning) |
| contract (7.1 + 7.2) | `uv run --with schemathesis pytest tests/contract -q` | **51 passed** (health 1, identity 21, event-hub contract 25, envelope drift 4) |
| integration (7.3) | `uv run pytest tests/integration -q` | **17 skipped** (9 event-hub + 8 identity; cloud, post-9.2) — skips cleanly |
| smoke-script tests (build-2) | `node --test tests/scripts/` | **16 passed / 0 failed** (11 baseline + 5 new event-hub probe) |
| specs | `npx openspec validate add-event-hub --strict` | **valid** |
| pip-audit (7.5) | `uv run --with pip-audit pip-audit` | **clean** — no known vulnerabilities (5 workspace-local packages skipped: not on PyPI) |
| npm audit (7.5) | `npm audit` | **22 findings (1 low, 18 moderate, 3 high)** — all pre-existing dev-tooling transitive deps; recorded with justification (§5, board m-0034) |

Contract-suite detail (7.1): the WSGI harness (`tests/contract/event_hub_wsgi.py`)
drives the real `event_hub.router.handler` with fakes for every `deps.py`
seam (DSQL, VP, EventBridge, SQS, account id) and a moto-backed idempotency
table. The cross-file `identity-access.yaml` `$ref`s are inlined into the
served copy (the WSGI loader resolves file refs against the CWD; the
on-disk contract stays the oracle). Generated cases exercised 200/201/202/
400/404/409 (no 500s); the direct-call tests add the 401/403/409 shapes,
`Idempotency-Key` behavior on register/redrive and the paging headers.
403/503 are proven by the deny-path direct-call tests and the unit suites
(the healthy harness's policy client always allows, by design — the
identity-access precedent).

---

## 3. Coverage (threshold: 80% lines on changed packages)

| Package | Lines % | Notes |
|---|---|---|
| `event_hub` (services/event-hub) | **90%** (1069 stmts, 112 miss) | every module ≥ 83% except `deps.py` (65% — the boto3 adapter translation layer; the unit suites exercise the protocols via fakes, the adapters are thin camelCase translation) |
| `galaxy_common` (packages/py-common) | **92%** (1083 stmts, 91 miss) | `events.py` 90% (build_envelope, OutboxWriter, HubPublisher all covered) |

Both changed packages meet the ≥ 80% threshold.

---

## 4. Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| test-eh-1 | **major** | Demo story (proposal › Demo story; task 9.3) — not one of the 21 spec scenarios | `python scripts/demo-event-hub.py --admin-token $TOKEN` against dev (after 9.2) | the demo story runs end to end (register → publish → deliver → …) | step 2 fails: `invoke_publisher` (scripts/demo-event-hub.py:305-323) sends `eventType="ProductOrderStateChangeEvent"` **without `orderid`**; the event type is order-scoped (contains `Order`), so the hub boundary rejects the envelope with `400 InvalidEnvelope` ("missing required extension: orderid (order-scoped event)", publish.py rule 4); `HubPublisher` raises on 400 → the demo publisher invoke fails (FunctionError) | `scripts/demo-event-hub.py` (fix: pass `orderid=subject` in `invoke_publisher` — the reference implementation is `tests/integration/test_event_hub_dev.py::invoke_publisher`) | devops-engineer (board m-0035; scripts/ is outside the test-engineer write scope — **not fixed by me**) |

Task 6.4's verify clause was `py_compile` + `--help` only, so the defect was
never exercised. It does not affect the hub capability's test surface: the
task-7.3 integration checks pass `orderid` correctly and are unaffected.

No other defects are open. The npm-audit findings (§5) are recorded
acceptances, not change defects.

---

## 5. Dependency audits (7.5, AGENTS.md §8.6)

**pip-audit** (`uv run --with pip-audit pip-audit`): **clean** — "No known
vulnerabilities found". The 5 skipped packages (`galaxy-common`,
`galaxy-event-hub`, `galaxy-health`, `galaxy-identity-access`,
`galaxy-sample-handler`) are workspace-local members, not on PyPI — nothing
to audit.

**npm audit**: **22 findings (1 low, 18 moderate, 3 high)** — all
**pre-existing** (none introduced by add-event-hub) and all in **dev-time
tooling**, none shipped:

| Finding | Severity | Chain | Justification |
|---|---|---|---|
| `tar@7.5.24` | high | `@fission-ai/openspec@2.3.0` → `skills@1.9.0` → `tar` | openspec is **pinned to 2.3.0 by AGENTS.md §3** (a hard project constraint); the CLI is a dev-time spec tool, never deployed; the advisories are tar-extraction attacks (malicious archives), not the CLI's usage. A fix needs tar 8.x (major) via skills — outside this change's scope. |
| `jest@30.5.2` family (jest, @jest/*, jest-config, jest-runtime, babel-jest, babel-plugin-istanbul, test-exclude, glob, minimatch) | moderate | `infra` devDependency `jest@^30.5.2` → `glob <=14.0.5` | the infra stack-test runner; npm's suggested fix is a **downgrade** to jest@30.4.2 (breaking for the 64 infra jest tests). A non-breaking fix needs a jest/glob release that addresses the advisories — a follow-up dependency-bump change (owner: devops-engineer). |
| `aws-cdk-lib@2.278.0` | low | `infra` dependency `^2.278.0` | low severity; a CDK bump is a follow-up change (owner: devops-engineer) — CDK bumps touch every stack and need their own verification. |

Recorded on the board (m-0034) for the devops-engineer/factory to route;
none is fixable within the test-engineer write scope (tests/ only).

---

## 6. Agent evals

**N/A** — add-event-hub has no agents, MCP tools or model profiles (design ›
MCP and agents: N/A; proposal out-of-scope).

---

## 7. What runs after deploy (task 9.2)

The 9 real-AWS integration checks (`tests/integration/test_event_hub_dev.py`,
`@pytest.mark.cloud`, skip cleanly without `GALAXY_RUN_CLOUD_TESTS`):

1. `test_register_listener_provisions_queue_dlq_and_rule` — queue + DLQ
   (`maxReceiveCount=5`) + rule with the derived pattern (real IAM — the
   m-0015 lesson);
2. `test_publish_delivers_matching_event_and_not_non_matching` — real
   EventBridge rule matching on the custom bus;
3. `test_unregister_stops_delivery` — rule disabled + hub queues deleted;
4. `test_sweeper_recovers_unpublished_outbox_row` — sweeper-demo row
   recovered (bus delivery; `published_at` asserted directly when DSQL
   access is configured);
5. `test_full_demo_story_poison_dead_letter_redrive_dedupe` — the full story
   (~6–10 min: 5 × 60 s visibility);
6. `test_unauthenticated_hub_call_is_tmf_401`;
7. `test_sweeper_demo_mode_is_recovered_by_the_scheduled_sweeper`;
8. `test_unbound_source_publish_is_forbidden_403` — the D10 binding against
   real Cedar;
9. `test_slow_consumer_does_not_block_others` — per-consumer isolation.

Run with `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_event_hub_dev.py -q`
after task 9.2. They are re-runnable: throwaway listeners use unique
consumer ids and are unregistered in teardown; the demo story reuses the
fixed `demo-consumer` registration idempotently and always clears the fault
flag. Demo secrets are read from Secrets Manager at run time, never
hard-coded.