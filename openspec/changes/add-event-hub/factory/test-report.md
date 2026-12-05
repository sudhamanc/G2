# Test Report — add-event-hub

**Stage:** test (pre-deploy hardening + post-deploy 7.3 verification) · **Agent:** test-engineer
**Run:** 2026-12-05T08:11Z · **git:** `ed4dfa9` (branch `change/add-identity-access`)
**Oracle:** `openspec/changes/add-event-hub/specs/event-hub/spec.md` (9 requirements, 21 scenarios)

## Verdict: CHANGES_REQUESTED — post-deploy 7.3 verification found two product defects

The pre-deploy hardening **passed** (7.1 contract, 7.2 envelope drift, 7.5
audits, build-2 smoke-probe; coverage ≥ 80%; 21/21 scenarios mapped). The
**7.3 real-AWS integration suite was then run against the deployed dev
environment** (`Galaxy-dev-EventHub`, us-east-2) and **does not fully pass:
4 of 9 checks pass, 5 fail — every failure traced to two product defects
outside the test-engineer write scope** (reported, not fixed; §4):

- **test-eh-2 (blocker):** hub-provisioned listener queues carry **no
  EventBridge delivery permission**, so a listener registered through the API
  never receives an event. Proven by experiment (§4). The CDK-pre-provisioned
  demo queue (which has the policy) works; the hub's own `provision_subscription`
  never sets it. Blocks scenarios 1, 3 (delivery leg), 8 and 9 (listener leg).
- **test-eh-3 (major):** `Boto3EventBridgeClient.disable_rule` /
  `describe_rule` omit `EventBusName`, so **every `DELETE /hub/{id}` (unregister)
  500s** against real AWS (the rule lives on the custom bus; the bus-less call
  hits the default bus → `ResourceNotFoundException`). Blocks scenario 3 and
  strands rows/rules/queues on every failed unregister.

The 4 passing checks include the **full poison → dead-letter → redrive →
dedupe story** (check 5), the unauthenticated **401** (6), the **scheduled**
sweeper recovery (7) and the **D10 unbound-source 403** (8) — so the dead-letter
cockpit, the outbox sweeper and the Cedar binding are proven against real AWS.

**Next:** backend-developer fixes test-eh-2/3/4/5 (§4) and devops-engineer
redeploys `Galaxy-dev-EventHub`; the 7.3 suite is then re-run (regression).
The two test-harness bugs the suite shipped with (custom consumer log group +
quoted `filterPattern`; bus-less `describe_rule`/`list_targets_by_rule`; the
wrong rule name) are **fixed** in `tests/integration/test_event_hub_dev.py`
(commits `862f7b1`, `2c3add6`, `ed4dfa9`).

Result key: ✅ pass · 🔬 verified against dev (7.3) · ⛔ blocked by a product defect (§4).

---

## 1. Traceability matrix (21 scenarios)

Suites: `eh` = `services/event-hub/tests/` · `pc` = `packages/py-common/tests/`
· `ct` = `tests/contract/` (Schemathesis + direct WSGI calls) ·
`int` = `tests/integration/` (cloud — 🔬 verified against dev in the 7.3 run,
or ⛔ blocked by a product defect §4) ·
`scripts` = `tests/scripts/` (node --test).

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | TMF688 hub and listener registration | Listener receives matching events only | int `test_publish_delivers_matching_event_and_not_non_matching`; eh `test_provisioning.py::test_pattern_event_type_key`, `::test_pattern_orderid_key`, `::test_pattern_and_ed_all_keys` (rule-pattern derivation); ct conformance | ⛔ int (test-eh-2) / ✅ unit |
| 2 | TMF688 hub and listener registration | Registration returns the subscription resource | ct `test_event_hub_contract.py::test_register_returns_201_with_location_and_subscription_resource`; eh `test_subscriptions.py::test_register_201_with_location_and_resource`, `::test_list_hub_paging_headers_and_fields` | ✅ |
| 3 | TMF688 hub and listener registration | Unregistered listener stops receiving | int `test_unregister_stops_delivery`; eh `test_subscriptions.py::test_unregister_disables_rule_before_retiring_and_deletes_queues`, `test_provisioning.py::test_disable_delivery_rule_calls_disable_rule` | ⛔ int (test-eh-2/3) / ✅ unit |
| 4 | Event envelope follows the platform convention | Well-formed event passes | ct `test_publish_valid_envelope_is_accepted_and_put_on_the_bus`; eh `test_publish.py::test_valid_envelope_passes`, `::test_put_events_mapping` | ✅ |
| 5 | Event envelope follows the platform convention | Malformed envelope is rejected | ct `test_publish_missing_correlationid_is_rejected_naming_the_field`; eh `test_publish.py::test_missing_correlationid_is_named` (+ every other named-field rule test) | ✅ |
| 6 | Event envelope follows the platform convention | Non-order event without orderid is accepted | ct `test_publish_non_order_event_without_orderid_is_accepted`; eh `test_publish.py::test_non_order_event_without_orderid_is_accepted`, `::test_order_scope_uses_the_type_name_heuristic`; drift `test_build_envelope_validates_against_the_asyncapi_schema` | ✅ |
| 7 | Each consumer has an isolated delivery queue with a dead-letter | Poison message lands in the dead-letter after five attempts | int `test_full_demo_story_poison_dead_letter_redrive_dedupe`; eh `test_provisioning.py::test_provision_hub_owned_sets_redrive_policy` (maxReceiveCount=5), `test_demo_consumer.py::test_fault_releases_the_claim_and_raises` | 🔬 int / ✅ unit |
| 8 | Each consumer has an isolated delivery queue with a dead-letter | A slow consumer does not block others | int `test_slow_consumer_does_not_block_others`; eh `test_provisioning.py::test_provision_hub_owned_sets_redrive_policy` (per-registration isolated pipeline, D2) | ⛔ int (test-eh-2) / ✅ unit |
| 9 | The outbox sweeper republishes unpublished events | Unpublished event is recovered | int `test_sweeper_recovers_unpublished_outbox_row`; eh `test_sweeper.py::test_unpublished_row_is_recovered`, `::test_handler_returns_totals` | 🔬 int (check 7 scheduled-sweeper) / ⛔ int check 4 (test-eh-2) / ✅ unit |
| 10 | The outbox sweeper republishes unpublished events | Sweeper does not duplicate published events | eh `test_sweeper.py::test_success_clears_existing_state` (conditional `published_at IS NULL` update), `test_demo_consumer.py::test_duplicate_event_skipped_with_no_double_effect` (consumer dedupe makes a rare double-publish effect-free); int dedupe-skip leg of `test_full_demo_story_poison_dead_letter_redrive_dedupe` | ✅ unit / 🔬 int |
| 11 | Consumers are idempotent on event id | Redelivered event has no double effect | eh `test_demo_consumer.py::test_duplicate_event_skipped_with_no_double_effect`, `::test_first_processing_claims_the_event`; int `test_full_demo_story_poison_dead_letter_redrive_dedupe` (dedupe-skip leg) | ✅ unit / 🔬 int |
| 12 | Operators can redrive dead-lettered messages | Redrive after fixing the consumer | eh `test_dead_letters.py::test_redrive_happy_path_with_audit_row`, `test_demo_consumer.py::test_redrive_after_fixing_reprocesses`; int `test_full_demo_story_poison_dead_letter_redrive_dedupe` | ✅ unit / 🔬 int |
| 13 | Operators can redrive dead-lettered messages | Redrive of an unknown message is rejected | ct `test_redrive_of_an_unknown_message_is_404`; eh `test_dead_letters.py::test_redrive_unknown_message_id_is_404_and_touches_nothing` | ✅ |
| 14 | Operators can redrive dead-lettered messages | Unauthorized redrive is forbidden | ct `test_redrive_without_permission_is_403_and_message_stays` (deny-policy client; message stays in the DLQ); eh `test_router.py::test_cedar_deny_is_403`; pc `test_policy.py::test_explicit_deny_raises_403_and_writes_denied_audit` | ✅ |
| 15 | Correlation survives the whole event path | Correlation id reaches consumer logs | eh `test_demo_consumer.py::test_correlation_and_orderid_reach_the_logs`; int demo-story log observations | ✅ unit / 🔬 int |
| 16 | Correlation survives the whole event path | Order id reaches the consumer alongside the correlation id | eh `test_demo_consumer.py::test_correlation_and_orderid_reach_the_logs`, `::test_non_order_event_logs_without_orderid`; int demo story | ✅ unit / 🔬 int |
| 17 | Listener registration is idempotent and validated | Duplicate registration returns the original result | ct `test_duplicate_idempotency_key_returns_the_original_result`; eh `test_subscriptions.py::test_duplicate_idempotency_key_returns_original_result`, `::test_missing_idempotency_key_is_rejected` | ✅ |
| 18 | Listener registration is idempotent and validated | Invalid query is rejected with a TMF error | ct `test_invalid_query_is_rejected_with_a_tmf_400`, `test_invalid_callback_is_rejected_with_a_tmf_400`; eh `test_subscriptions.py::test_invalid_query_key_is_rejected_without_a_row`, `test_provisioning.py::test_validate_query_rejects_unknown_key` | ✅ |
| 19 | Hub APIs are authenticated and authorized from day one | Missing token is rejected with a TMF error | ct `test_missing_token_is_rejected_with_a_tmf_401`; eh `test_router.py::test_missing_token_is_401`; int `test_unauthenticated_hub_call_is_tmf_401`; scripts `smoke-test-event-hub.test.mjs` (the deployed 401 probe) | ✅ / 🔬 int |
| 20 | Hub APIs are authenticated and authorized from day one | Caller without hub permission is forbidden | ct `test_register_without_hub_permission_is_403_and_registers_nothing`; eh `test_router.py::test_cedar_deny_is_403`; pc `test_policy.py::test_explicit_deny_raises_403_and_writes_denied_audit` | ✅ |
| 21 | Hub APIs are authenticated and authorized from day one | Policy-service outage fails closed | eh `test_router.py::test_policy_outage_fails_closed_503`, `test_publish.py::test_policy_outage_fails_closed`; pc `test_policy.py::test_vp_error_fails_closed_503_with_failed_audit` | ✅ |

**Coverage of scenarios: 21/21 have ≥ 1 passing test** (unit + contract — the
oracle is satisfied at the unit level for every scenario). The 7.3 real-AWS
integration run (against dev, `ed4dfa9`) **verifies 4 of the 9 checks**: the
full poison→dead-letter→redrive→dedupe story (scenarios 7, 10, 11, 12, 15, 16),
the unauthenticated 401 (19), the scheduled-sweeper recovery (9) and the D10
unbound-source 403 (20's binding). **5 checks are blocked by product defects**
test-eh-2 (hub-owned queues have no EventBridge delivery permission) and
test-eh-3 (unregister 500s): scenarios 1, 3, 8 and the listener leg of 9 —
their integration checks are written but cannot pass until those defects are
fixed and `Galaxy-dev-EventHub` is redeployed (§4).

The Schemathesis contract suite (§2) is a cross-cutting conformance check
over all 8 operations (status conformance, TMF `Error` bodies, resource
schemas, paging headers, `Idempotency-Key`); it is **green (51/51 with the
other contract modules)** against the delivered code.

---

## 2. Suite results

Pre-deploy hardening run (`23eec52`) and the post-deploy 7.3 verification
run (`ed4dfa9`, against the deployed `Galaxy-dev-EventHub`):

| Suite | Command | Result |
|---|---|---|
| event-hub unit | `uv run pytest services/event-hub/tests -q --cov=event_hub` | **136 passed** (`ed4dfa9`; 126 at `23eec52`) |
| py-common unit | `uv run pytest packages/py-common/tests -q --cov=galaxy_common` | **160 passed** (1 Powertools warning) |
| contract (7.1 + 7.2) | `uv run --with schemathesis pytest tests/contract -q` | **51 passed** (health 1, identity 21, event-hub contract 25, envelope drift 4) |
| **integration (7.3) — against dev** | `GALAXY_RUN_CLOUD_TESTS=1 uv run … pytest tests/integration/test_event_hub_dev.py -q` | **4 passed / 5 failed** (`ed4dfa9`, 16 min). Passed: full poison→dead-letter→redrive→dedupe story, unauthenticated 401, scheduled-sweeper recovery, D10 unbound-source 403. Failed (checks 1,2,3,4,9): every failure is product defect test-eh-2 (delivery blocked) and/or test-eh-3 (unregister 500) — no test-harness defect remains. |
| integration (7.3) — pre-deploy | `uv run pytest tests/integration -q` | 17 skipped (cloud, pre-9.2) — skipped cleanly |
| smoke-script tests (build-2) | `node --test tests/scripts/` | **16 passed / 0 failed** (11 baseline + 5 new event-hub probe) |
| specs | `npx openspec validate add-event-hub --strict` | **valid** |
| pip-audit (7.5) | `uv run --with pip-audit pip-audit` | **clean** — no known vulnerabilities (5 workspace-local packages skipped: not on PyPI) |
| npm audit (7.5) | `npm audit` | **22 findings (1 low, 18 moderate, 3 high)** — all pre-existing dev-tooling transitive deps; recorded with justification (§5, board m-0034) |

7.3 run history: run 1 (`862f7b1`-era harness) hit the two log-polling bugs
the demo had just fixed (custom consumer log group + quoted `filterPattern`)
and the bus-less `describe_rule`; run 2 (`2c3add6`) surfaced defect test-eh-2
(queues empty despite ENABLED rules) and test-eh-3/4/5 (unregister 500, DLQ
list 500 + duplicate pages); run 3 (`ed4dfa9`, after the harness fixes and
recreating the one DLQ a prior manual cleanup had removed) is the result of
record: **4 passed / 5 failed**, all 5 failures attributable to test-eh-2/3.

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
| `event_hub` (services/event-hub) | **88%** (1116 stmts, 131 miss; 136 unit tests pass) | every module ≥ 83% except `deps.py` (the boto3 adapter translation layer; the unit suites exercise the protocols via fakes, the adapters are thin camelCase translation). Moved 90% → 88% since the pre-deploy run (`23eec52`, 1069 stmts) because the deploy-smoke fix commits (`53a2ad1` Boto3DdbClient adapter, etc.) added code; still ≥ 80%. |
| `galaxy_common` (packages/py-common) | **92%** (1083 stmts, 91 miss; 160 unit tests pass) | `events.py` 90% (build_envelope, OutboxWriter, HubPublisher all covered) |

Both changed packages meet the ≥ 80% threshold (re-confirmed at `ed4dfa9`).

---

## 4. Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|
| test-eh-1 | ~~major~~ **resolved** | Demo story (task 9.3) — not one of the 21 spec scenarios | `python scripts/demo-event-hub.py --admin-token $TOKEN` against dev | the demo story runs end to end | **FIXED** — the demo now passes end-to-end (7.3 handoff); `scripts/demo-event-hub.py` passes `orderid` and resolves the custom log group + quoted filterPattern | `scripts/demo-event-hub.py` | devops-engineer (board m-0035) — closed |
| **test-eh-2** | **blocker** | 1 *Listener receives matching events only*; 3 (delivery leg); 8 *A slow consumer does not block others*; 9 (listener leg) | `GALAXY_RUN_CLOUD_TESTS=1 uv run … pytest tests/integration/test_event_hub_dev.py::test_publish_delivers_matching_event_and_not_non_matching -q` against dev | a listener registered via `POST /hub` receives the matching event on its queue | the hub-provisioned delivery queue is **empty** although its bus rule is ENABLED with the correct pattern + target. **Proven by experiment:** adding the same EventBridge resource policy the CDK puts on the demo queue (`infra/lib/event-hub-stack.ts:595-605`) to a stranded hub-owned queue made the event deliver immediately (3 at-least-once copies = the retries of the earlier rejected deliveries). `provision_subscription` (`services/event-hub/src/event_hub/provisioning.py:343-397`) creates the queue with retention+tags only and never grants `sqs:SendMessage` to `events.amazonaws.com`; `GALAXY_EVENT_RULE_ROLE_ARN` is unset so the rule target carries no RoleArn. The design's provisioning steps (design.md:781-791) omit the delivery grant. Invisible to unit/contract suites (fakes don't enforce queue policies) — the m-0015 lesson. | `services/event-hub/src/event_hub/provisioning.py` (fix: `SetQueueAttributes` an EventBridge resource policy on hub-owned queues, mirroring the CDK demo-queue policy; the API function already has `sqs:SetQueueAttributes`) | **backend-developer** (board m-0045; production code — **not fixed by me**) |
| **test-eh-3** | **major** | 3 *Unregistered listener stops receiving* | `… pytest tests/integration/test_event_hub_dev.py::test_register_listener_provisions_queue_dlq_and_rule -q` (teardown unregister) | `DELETE /hub/{id}` returns 204 and disables the rule | **500** on every unregister: `botocore ResourceNotFoundException "Rule galaxy-eventhub-<consumer> does not exist on EventBus default"` from `deps.py:172` — `disable_rule` calls `self._client.disable_rule(Name=name)` with **no `EventBusName`**; the rules live on the custom bus `galaxy-events`, so EventBridge searches the default bus. `describe_rule` (`deps.py:168-169`) has the same gap and breaks the `RuleAlreadyExists` retry path (`provisioning.py:331`). Because unregister disables the rule *before* retiring the row (subscriptions.py:362), every failed unregister strands an active row + ENABLED rule + queues. | `services/event-hub/src/event_hub/deps.py` (fix: pass `EventBusName` in `disable_rule` and `describe_rule` — extend the protocol or read the bus from config like `create_rule` does) | **backend-developer** (board m-0044; production code — **not fixed by me**) |
| **test-eh-4** | **major** | 12 *Redrive after fixing the consumer* (DLQ discovery) | inspect `GET /deadLetter?consumerId=demo-consumer` on a DLQ holding ≥ 2 distinct messages | the list surfaces every dead-lettered message | `_receive_pages` (`dead_letters.py:141-160`) uses `_VIEW_VISIBILITY_S = 0`; with visibility 0 the messages stay immediately re-visible and SQS hands back the **same oldest messages repeatedly** — the live view returned 30 copies of one message from a 2-message DLQ and the pages never advance to newer messages, so an operator (or the redrive search) with any stale DLQ message cannot see the current ones. | `services/event-hub/src/event_hub/dead_letters.py` (fix: a real short visibility window for the view receives, or dedupe by MessageId and stop paging when a page adds nothing new) | **backend-developer** (board m-0046; production code — **not fixed by me**) |
| **test-eh-5** | minor | 12 *Redrive after fixing the consumer* (cockpit availability) | `GET /deadLetter?consumerId=…` while any active registration's DLQ does not exist | the listing skips the missing DLQ (log + metric) and returns the rest | `_search_all` (`dead_letters.py:184-193`) calls `GetQueueUrl` on **every** active registration's DLQ; one missing DLQ raises `QueueDoesNotExist` and **500s the whole listing** (observed: 500 for 900 s straight because a stranded active row from a failed unregister pointed at a deleted DLQ). The design contemplates orphaned queues (`OrphanQueue` metric) and stranded rows, so the listing must tolerate a missing DLQ. | `services/event-hub/src/event_hub/dead_letters.py` (fix: catch `QueueDoesNotExist` per registration, log + metric, continue) | **backend-developer** (board m-0046; production code — **not fixed by me**) |

Task 6.4's verify clause was `py_compile` + `--help` only, so test-eh-1 was
never exercised; it is now resolved (the demo passes end-to-end).

**test-eh-2 … test-eh-5 are open and block the 7.3 verdict.** All four are
production-code defects outside the test-engineer write scope (tests/ only) —
reported, not fixed. test-eh-2 is a **blocker**: the change's headline
capability (register a listener through the API → receive its events) does not
work against real AWS; the showcase demo only passes because it uses the
CDK-pre-provisioned demo queue (which carries the delivery policy), not a
hub-provisioned one. The npm-audit findings (§5) are recorded acceptances, not
change defects.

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

## 7. The 7.3 real-AWS integration run (against dev — RESULT)

The 9 checks (`tests/integration/test_event_hub_dev.py`,
`@pytest.mark.cloud`) were run against the deployed `Galaxy-dev-EventHub`
(`ed4dfa9`): **4 passed / 5 failed**.

| # | Check | Result |
|---|---|---|
| 1 | `test_register_listener_provisions_queue_dlq_and_rule` — queue + DLQ (`maxReceiveCount=5`) + rule with the derived pattern | ⛔ provisioning assertions **pass**; teardown unregister 500s (test-eh-3) |
| 2 | `test_publish_delivers_matching_event_and_not_non_matching` — real EventBridge rule matching | ⛔ matching event not delivered (test-eh-2); unregister 500 (test-eh-3) |
| 3 | `test_unregister_stops_delivery` — rule disabled + hub queues deleted | ⛔ delivery blocked (test-eh-2); unregister 500 (test-eh-3) |
| 4 | `test_sweeper_recovers_unpublished_outbox_row` — sweeper-demo row recovered | ⛔ republished event not delivered to the listener queue (test-eh-2); unregister 500 (test-eh-3) |
| 5 | `test_full_demo_story_poison_dead_letter_redrive_dedupe` — the full story (~6–10 min) | ✅ **PASS** — poison → 5 failed receives → dead-letter → redrive → processed → dedupe-skip, all against real AWS |
| 6 | `test_unauthenticated_hub_call_is_tmf_401` | ✅ **PASS** |
| 7 | `test_sweeper_demo_mode_is_recovered_by_the_scheduled_sweeper` | ✅ **PASS** — the scheduled sweeper recovered the unpublished row |
| 8 | `test_unbound_source_publish_is_forbidden_403` — the D10 binding against real Cedar | ✅ **PASS** |
| 9 | `test_slow_consumer_does_not_block_others` — per-consumer isolation | ⛔ the backed-up consumer's queue never received (test-eh-2); unregister 500 (test-eh-3) |

**Every failure is test-eh-2 (delivery blocked) and/or test-eh-3 (unregister
500)** — no test-harness defect remains in the suite. Check 5 passing is the
strongest signal: the dead-letter cockpit, the outbox sweeper, the redrive and
the consumer dedupe all work against real AWS once the DLQ state is clean.

Run with `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_event_hub_dev.py -q`.
Re-runnable: throwaway listeners use unique consumer ids and are unregistered
in teardown (once test-eh-3 is fixed — until then a failed unregister strands
the row/rule/queues, which is itself the defect); the poison story purges the
demo queues and reuses the fixed `demo-consumer` registration idempotently and
always clears the fault flag. Demo secrets are read from Secrets Manager at run
time, never hard-coded. **Re-run after test-eh-2/3 are fixed and
`Galaxy-dev-EventHub` is redeployed** (regression: the 4 passing checks must
stay green).