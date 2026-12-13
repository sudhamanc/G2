# Code review: add-orchestration

Reviewer: code-reviewer · Date: 2026-12-12 · Branch `integrate/g2-publish` (HEAD `9b03b7bc`)
Scope: `services/orchestration/**` (17 src modules, migrations, outbox, tests incl. `tests/workflows/`), `infra/lib/orchestration-stack.ts`, `infra/lib/constructs/galaxy-{durable-function,python-function}.ts`, the additive platform-stack entries (`{component-identities,identity,event-hub,integration-hub,service-ordering}-stack.ts`, `infra/bin/galaxy.ts`), `infra/lambda/orchestration-{migrations,hub-registration}/`, `infra/test/orchestration-stack.test.ts`, `contracts/openapi/orchestration.yaml`, `contracts/asyncapi/orchestration.yaml`, `tests/contract/{orchestration_wsgi.py,test_orchestration_contract.py,test_orchestration_asyncapi.py}`, `tests/security/test_orchestration_security.py` — against `proposal.md`, `specs/orchestration/spec.md`, `design.md` (HLD+LLD), `factory/threat-model.md`, `factory/test-report.md`, `tasks.md`, ADR-0020 and AGENTS.md §2.2/§8.

## Verdict

**PASS** (post-deploy re-verification, 2026-12-13) — all post-review changes verified against the design/standards; the 8.4 real-AWS suite is sensitive and its two documented coverage gaps are acceptable. See "Post-deploy re-verification" below.

*Re-review cycle 1 (2026-12-12): PASS — RC-1..RC-9 fixed; m-1236 decided.*
*Initial verdict (2026-12-12): CHANGES_REQUESTED — 0 blockers, 5 majors, 4 minors, 3 nits.*

The architecture is genuinely sound and most of the hard parts are carried correctly: no order-level execution, coordinator-only plan transitions, projections-only status, the named-execution idempotency protocol, the service-issued `callbackId` resolution (m-1177), the `input_fingerprint` dedicated column (m-1166), the ORCH-DEFECT-1 re-run fix (verified below), parameterized SQL throughout, the producer-trust queue policy, the named-Client Cedar grants and the ARN-only cross-stack grant. But the review found **five major defects in the durable plan-item execution and the jeopardy lifecycle** — including a polling fallback that can never work against the real hub, an operator-wait dead-end bricked by a single mis-sequenced command, a spec scenario (jeopardy clears on recovery) that is not implemented at all, the missing durable step-retry layer the ADR pins, and a §8.3 violation in the saga's terminal write. All five are owned by backend-developer and are fixable without architectural change.

## Verification performed

- `uv run pytest services/orchestration/tests -q` → **509 passed** (package + durable local-runner suites; matches the test report).
- `uv run --with schemathesis pytest tests/contract/test_orchestration_contract.py tests/contract/test_orchestration_asyncapi.py -q` → **89 passed**.
- `uv run --with cedarpy pytest tests/security/test_orchestration_security.py -q` → **40 passed**.
- `ruff check src` + `mypy --strict src` → clean (17 modules). No `print`, no TODO/FIXME in src.
- `npx --yes @redocly/cli lint contracts/openapi/orchestration.yaml` → valid; `@asyncapi/cli validate contracts/asyncapi/orchestration.yaml` → valid (1 info).
- Read every source module, both stacks' deltas, the constructs, the migrations, the spec delta, the design (HLD+LLD), ADR-0020, the threat model and the test report; cross-checked the hub seam contract (`PollRequest.externalRef` `minLength: 1`, `integration-hub.yaml:2874-2884`), the installed durable SDK (`DurableContext.step` accepts `StepConfig.retry_strategy` — unused by the code) and the delivered service-ordering precedents (migration CR `properties: {}`, queue policy, consumer dedupe pattern).

## Summary

The delivered build implements the design's backbone faithfully: the shared idempotent plan builder (sync REST + async hub event, one module, one result, `UNIQUE(service_order_id)` backstop), the plain event-driven coordinator (envelope validation TM-ORCH-04, dedupe claim/release, trigger-not-data-source on its own events, conditional-start state guards, separate plan/item transactions for the OCC hot spot, idempotent upstream reports with 409-retry), the durable plan-item execution (stable-tuple payload, named steps, service-issued `callbackId`, control-callback re-validation against the execution's own phase + PONR position, saga in reverse order, rollover guard + self-invoke), the jeopardy sweeper, the fallout actions with layered retries, the TMF701 read surface gated by `viewOrchestrationData` (never customerProjectManager — TM-ORCH-01), and the seven outbox-committed events with `assert_no_secrets` on every envelope. The tests are behavior-driven and use the real SDK local runner and the real router — they do not paper over the happy paths. The findings below are concentrated in the execution's *failure and recovery* corners, which is exactly where the first use of a new SDK bites.

## Findings

### RC-1 — major — the polling fallback always sends an empty `externalRef` to the hub's `/poll`

- **File:** `services/orchestration/src/orchestration/item_execution.py:1092` (`external_ref=str(ctx.get("external_ref") or "")`); the invoke result carrying the real ref is returned at `:762-767` but never merged into `ctx`; `contracts/openapi/integration-hub.yaml:2874-2884` (`PollRequest.externalRef` required, `minLength: 1`).
- **Problem:** `_run_polling` reads `ctx["external_ref"]`, but the `load-context` result never contains that key and the `invoke-system` step's result is not threaded back into the context (closure mutations inside steps are lost on replay — the design's own rule). Every poll therefore carries `externalRef: ""`, which the hub's contract rejects and which cannot locate the external work.
- **Why it matters:** spec scenario "Late callback falls back to polling … continues from there" is unachievable on the deployed stack: polls never correlate, the wait-for-condition exhausts and the item falls out. The durable tests pass only because `FakeHub.poll` ignores the ref (`tests/workflows/test_item_execution.py:83-96`) — the test papers over the defect.
- **Suggested fix:** thread the invoke result's `external_ref` into `_wait_for_completion`/`_run_polling` (a ctx copy or a parameter); handle the no-externalRef case explicitly; assert in the durable test that the poll carries the invoke's non-empty externalRef.
- **Owner:** backend-developer (board m-1208)

### RC-2 — major — an invalid control command during `wait-for-operator` ENDS the execution; the item dead-ends

- **File:** `services/orchestration/src/orchestration/item_execution.py:917-922` (`return {"status": "noop"}`); compare the correct re-entry loop at `:544-559`; the API retry path at `services/orchestration/src/orchestration/commands.py:858` (`reinvoke = not callback_id`); the sweeper's reconcile scope at `services/orchestration/src/orchestration/repository.py:339-342` (`execution_arn IS NULL` only).
- **Problem:** the design (Workflows › Control-callback validation) and the ADR-0020 addendum pin that an invalid command is "no-op + audit … re-enter the same wait phase with a fresh callback id … so the item keeps waiting instead of dying on a mis-sequenced command." `wait-for-completion` implements this; `wait-for-operator` returns and the execution ends.
- **Why it matters:** after the execution dies, the item keeps its stale `callback_id`; the API retry path then sends the retry control callback to the CLOSED execution (delivery fails, absorbed), leaving the item `running` with no execution — and the sweeper only reconciles running items with `execution_arn IS NULL`, which is not the case. One mistimed command (e.g. an `amend` landing during the operator wait) bricks the plan item forever.
- **Suggested fix:** mirror the wait-for-completion re-entry in `_wait_for_operator` (rollover guard → fresh callback → persist → re-wait); add a durable test: invalid command during operator wait → item keeps waiting → a subsequent valid retry/skip/cancel still lands.
- **Owner:** backend-developer (board m-1209)

### RC-3 — major — jeopardy is never cleared on recovery (spec scenario unimplemented; traceability overstates it)

- **File:** `services/orchestration/src/orchestration/item_execution.py:939-966` (`complete-item` does not touch the jeopardy flag; `_UPDATE_ITEM_STATE` has no jeopardy column, `repository.py:154-159`); `services/orchestration/src/orchestration/sweeper.py:102-103` (clears only when `now > due_date`); `services/orchestration/src/orchestration/coordinator.py:280,302-315` (the plan/order flags derive from ALL items, completed included).
- **Problem:** spec scenario "Jeopardy clears on recovery" — "GIVEN an item in jeopardy WHEN the item completes within its due date THEN jeopardy is cleared on the item and its order" — has no implementation path. An item that completed within its due date keeps `jeopardy=true` forever; the coordinator's roll-up keeps the plan and the `orchestration_order_status` projection in jeopardy for the life of the order.
- **Why it matters:** the spec requirement says jeopardy "MUST clear when the item recovers or the due date is met"; only the second branch exists. The test report maps scenario 20 to `test_jeopardy_clears_on_recovery_sweeper_leg`, but that test exercises the OVERDUE branch (due date passed), not completes-within-due-date — the 57-scenario matrix overstates coverage here.
- **Suggested fix:** clear the item's jeopardy with a `PlanJeopardyClearedEvent` outbox row (reason e.g. `completed-within-due-date`) in `complete-item` when the item was in jeopardy; the roll-up then drops the plan/order flags naturally. Add the durable test the scenario names (exactly one cleared event; item + order projection cleared).
- **Owner:** backend-developer (board m-1210)

### RC-4 — major — the durable step-retry layer is missing; the pattern `retryPolicy` is never applied

- **File:** `services/orchestration/src/orchestration/item_execution.py:786-804` (`_handle_failure`: the retryable branch is a `pass` falling through to fallout); `:392` (`retry_policy` loaded into ctx, never read again); no `context.step(...)` call passes a `StepConfig` (the installed SDK supports `StepConfig.retry_strategy` — verified against the installed package).
- **Problem:** spec requirement 6 ("Retries MUST be layered — durable step retries, then event redelivery, then fallout"), ADR-0020 decision 5 ("Durable step retries live inside the execution (the pattern's retry policy)") and design step 2 ("failed + retryable → the SDK retries the step per the pattern's RetryPolicy") all pin a retry layer that does not exist. A retryable hub blip goes straight to a human-actionable fallout task.
- **Why it matters:** the layering is the change's own reliability story (and the demo's); without it, every transient failure escalates immediately, and the `retryPolicy` fields in every published pattern are dead data.
- **Suggested fix:** map the pattern's `retryPolicy` onto the invoke step's `StepConfig.retry_strategy` — resolve the current SDK retry-strategy API via Context7 first (AGENTS.md §8.9; do not code from memory); keep `nonRetryable` codes going straight to fallout; add a durable test (retryable failure retries per policy then falls out; non-retryable falls out immediately).
- **Owner:** backend-developer (board m-1211)

### RC-5 — major — the compensation saga's terminal state update + outbox write runs OUTSIDE a durable step (§8.3)

- **File:** `services/orchestration/src/orchestration/item_execution.py:1153-1164` (`db.transaction(work, ...)` called directly in `_run_compensation`, not wrapped in `context.step`; every other terminal path — complete-item, skip, finalize-failed, fallout, rollover — is a named step).
- **Problem:** AGENTS.md §8.3: I/O only inside steps; side effects outside steps repeat on every replay. If the invocation is retried after the transaction commits but before the handler returns, the handler replays: the checkpointed compensation steps return their results, but the non-step transaction re-runs — inserting a second outbox row with a NEW `eventId` (consumers dedupe on `eventId`, so they cannot dedupe this) → a duplicate `PlanItemStateChangeEvent` on the bus.
- **Why it matters:** this is the repository's first durable function; the pattern it sets matters, and the duplicate-event consequence defeats the platform's dedupe contract.
- **Suggested fix:** wrap the terminal transaction in a named step (e.g. `compensate-finalize`), matching the other terminal paths; extend a durable replay test to assert exactly one outbox row.
- **Owner:** backend-developer (board m-1212)

### RC-6 — minor — amendment-added items are never started by any trigger

- **File:** `services/orchestration/src/orchestration/commands.py:434-508` (`apply_amendment` publishes only `OrchestrationPlanStateChangeEvent`, which the coordinator does not consume — `coordinator.py:87-95`); `services/orchestration/src/orchestration/coordinator.py:462-465` (no `_advance_plan` after applying); pinned by `tests/test_coordinator.py:737-739` ("not started by the amendment branch").
- **Problem:** design Flow 4 says "new items pending → coordinator starts eligible ones". As built, the new items start only when some OTHER item later emits an event that triggers the advance branch; if no in-flight item remains, they sit `pending` forever (and the plan never rolls up).
- **Why it matters:** a narrow but real stall in the amendment flow the demo exercises ("a revision that adds a site").
- **Suggested fix:** run the advance core after a successful amendment (coordinator branch calls `_advance_plan`; the sync path needs a trigger the coordinator consumes), or record the simplification in the design. Test: revision adds an independent item → it starts without any further item event.
- **Owner:** backend-developer (board m-1213)

### RC-7 — minor — the invalid-command re-entry callback uses the UNCAPPED wait (rollover guard skipped on re-entry)

- **File:** `services/orchestration/src/orchestration/item_execution.py:550-555` (`CallbackConfig(timeout=... float(ctx["wait_seconds"]))` — the raw value, not the rollover-capped wait; the initial wait is capped at `:506-515`).
- **Problem:** the design pins "re-enter the same wait phase with a fresh callback id (the rollover guard applies)". For an execution near the 1-year cap, a mis-sequenced command re-enters a wait that can exceed the durable limit — defeating the guard's invariant.
- **Why it matters:** low probability (near-cap wait AND a mis-sequenced command) but it is exactly the case the rollover guard exists for.
- **Suggested fix:** run the rollover guard before each re-entry callback (or reuse the capped wait), rolling over instead of re-entering when the cap would be hit.
- **Owner:** backend-developer (board m-1214)

### RC-8 — minor — `_make_skip` always publishes `previousState: "fallout"`

- **File:** `services/orchestration/src/orchestration/item_execution.py:969-984`; the rule table accepts `skip` in `wait-for-completion` too (`domain.py:636`), where the committed state is `running`/`waiting`.
- **Problem:** the event misreports the transition (`fallout → skipped` when the row went `running → skipped`). Events feed the projections and the audit trail; a wrong previousState makes event-fed views disagree with the tables.
- **Suggested fix:** use the item's actual committed prior state (read the row in the skip step); pin with a durable test (skip accepted in wait-for-completion → previousState matches).
- **Owner:** backend-developer (board m-1215)

### RC-9 — minor — design-text reconciliation: `input_fingerprint` "never overwritten" vs the amend-leg refresh

- **File:** `openspec/changes/add-orchestration/design.md` › Data model (input_fingerprint paragraph: "written **once** … and never overwritten") vs the delivered amend leg (`item_execution.py:663-669`, `repository.update_item_input_fingerprint`; documented in `factory/test-report.md` §4 as part of the ORCH-DEFECT-1 fix).
- **Problem:** the behavior is correct (the fingerprint must track the amended build inputs, or the next revision re-flags an already-amended item), but the design text now contradicts it — a future reader reconciling against the design would "fix" it back to the broken state.
- **Suggested fix:** technical-designer amends the paragraph: the fingerprint tracks the item's current build inputs; the "never overwritten" guarantee applies to the rollover writer (which must not touch the column — the footgun the dedicated column removes).
- **Owner:** technical-designer (board m-1216)

### Nits (follow-up list, no action required this cycle — board m-1217)

1. The sweeper raises jeopardy for timer-carrying items too; design D6 scopes the raise to items "without a step timer" (`sweeper.py:62-91`). Harmless (idempotent flag) but the wording differs.
2. `_run_retry` ignores `retry_item`'s return value and computes the new attempt from the stale invoke-payload attempt (`item_execution.py:703-708`); no functional break today (the `-r<k>` key suffix prevents hub replay) but the attempt bookkeeping should come from the committed row.
3. The router audience includes the M2M client id (`orchestration-stack.ts:328-331`) while `config.py:29-31`'s docstring says the M2M client never calls this API — cosmetic; align one way.

## What was done well

- **The §2.2 guardrails are structural, not aspirational:** no order-level execution anywhere (the coordinator is plain; `tests/test_reads.py` AST-scans `reads.py` for durable-execution APIs); every plan transition is made by an event-driven actor committing row + outbox in one transaction; status is served only from the plan tables and the roll-up projection.
- **The callback-id resolution (m-1177) is the right call:** `context.create_callback` (checkpointed, replay-stable) instead of a caller UUIDv4 — the module docstring records why, and the hub's `SendDurableExecutionCallbackSuccess` routing works with it.
- **ORCH-DEFECT-1 is genuinely fixed and verified:** the amend leg re-runs `load-context` as a fresh named step, refreshes the fingerprint, re-invokes with a distinct key and re-waits; the retry leg re-runs the failed step with a new attempt; the `-r<k>` naming is replay-safe (pinned by `test_amend_then_retry_reentry_names_stay_deterministic`); the execution self-heals the control-callback path.
- **The `input_fingerprint` dedicated column (m-1166)** removes the merge-vs-replace footgun cleanly, with a test proving the rollover writer never touches it.
- **DSQL discipline throughout:** fixed SQL literals with `%s` placeholders everywhere, typed columns for every filtered/sorted field, `CREATE INDEX ASYNC`, `text + CHECK` enums, the monotonic `past_ponr = past_ponr OR %s` guard, conditional starts/retries/skips with rowcount guards, plan/item transactions split for the OCC hot spot.
- **Security posture is carried:** every route authenticates and Cedar-gates (fail closed), reads exclude customerProjectManager (TM-ORCH-01), the named-Client report grants are pinned by test (never blanket `principal is Client`, TM-ORCH-05), the queue policy enforces producer trust + TLS (m-0919/m-1119), the cross-stack hub grant is ARN-only (TM-ORCH-03), `assert_no_secrets` guards every external-origin path with sentinel tests, and the M2M secret never leaves Secrets Manager.
- **Test quality is high where it exists:** the durable suites use the real SDK local runner with replay, the contract harness drives the real router, and the security suite carries the threat-model remediations with a real-Cedar-engine leg. The gaps found (RC-1's FakeHub blind spot, RC-3's mislabeled scenario) are the exceptions, not the rule.

## Re-review (cycle 1, 2026-12-12)

The owner fixed RC-1..RC-8 in `72d7419c` + `6b609ac2` (8 regression tests in
`tests/workflows/test_item_execution.py` + the updated `test_revision_adds_a_site`);
technical-designer reconciled the RC-9 design text in `9ca50c75`; test-engineer ran the
regression (`95ccabfe`, `factory/test-report.md` §9). I independently re-ran the suites
(**package 517, security 40, contract+AsyncAPI 89 — all green; ruff + mypy --strict
clean**) and verified each fix against my finding at file:line:

| RC | Fix verified | Evidence |
|---|---|---|
| RC-1 | Sound | `external_ref` threaded `_invoke_and_wait` → `_wait_for_completion` → `_run_polling` (item_execution.py:593, 604, 644, 1236-1271); falls back to the item's persisted `external_refs`, else falls out with a clear reason; `FakeHub.poll` now rejects an empty ref (closes the blind spot); `test_rc1` asserts every poll carries the non-empty invoke ref. |
| RC-2 | Sound | `_wait_for_operator` is a re-entering loop — a rejected command (or stray result) is no-op + audit and re-enters with a fresh callback id, rollover guard per iteration (item_execution.py:984-1058); the fresh id is persisted so the recovery path reaches the live wait; `test_rc2` asserts re-entry + a subsequent valid skip lands. |
| RC-3 | Sound | `complete-item` clears the jeopardy flag + writes exactly one `PlanJeopardyClearedEvent` (item_execution.py:1098-1117); the coordinator roll-up then drops the plan/order flags; `test_rc3` seeds jeopardy + a future due date, completes within it, asserts the clear; matrix row 20 corrected (test-report §9.2). |
| RC-4 | Sound | `_make_retry_strategy` maps the pattern `retryPolicy` onto the SDK's `create_retry_strategy` (verified against the installed SDK); the invoke step raises `RetryableInvokeError` only for retryable failures outside `nonRetryableErrors`; `StepConfig(retry_strategy=…)`; exhausted retries (`StepError`) → fallout; `test_rc4` ×2 (3 attempts retryable / 1 non-retryable). |
| RC-5 | Sound | the saga's terminal write is a named durable step `compensate-finalize` (item_execution.py:1346, 1350-1369); `test_rc5` asserts the step + exactly one state event. |
| RC-6 | Sound (async path) | `_amendment_branch` runs `_advance_plan` after a successful `apply_amendment` (coordinator.py:465-471); `test_revision_adds_a_site` asserts the ready added item is `running`, dependents `pending`. Sync-path decision below. |
| RC-7 | Sound | the re-entry wait runs the rollover guard with the capped wait, rolling over instead of re-entering (item_execution.py:623-633); `test_rc7` asserts the guard step. |
| RC-8 | Sound | `_make_skip` reads the committed prior state as `previousState` (item_execution.py:1125-1148); `test_rc8` asserts `running` when skipped from wait-for-completion. |
| RC-9 | Sound | design.md reconciled: the fingerprint tracks the item's current build inputs; the amend leg refreshes it; the rollover writer never touches it (`9ca50c75`). |

**m-1236 decision (RC-6 sync path): the async amendment path suffices.** The spec
scenario requires the added items "added as pending with their dependencies" (both paths
conform); the async hub revision notification is the production/demo amendment path; the
residual sync gap is narrow and self-healing (an active plan almost always has in-flight
items whose events trigger the advance — a permanent stall needs an active plan with zero
in-flight items, a transient state); and closing the sync path costs more than it buys
(an added router InvokeFunction grant widening its blast radius, or a new consumed event
type + redundant-advance guard work — both out of scope for this additive change).
Recorded as a known limitation/follow-up: if sync-path immediacy ever matters, dispatch
the router grant + advance-core call as a small additive change. Board: decision reply
m-1240, thread closed.

**Board:** m-1208..m-1216 verified + closed (I am the raiser); m-1236 decided + closed;
m-1238 answered. **Re-review verdict: PASS — the review gate is met.** The three nits
(m-1217) remain a follow-up list, not gate items.

## Post-deploy re-verification (2026-12-13, board m-1414)

The change is deployed and proven by the task 8.4 real-AWS suite. I re-reviewed every
post-review change at file:line and re-ran the gates (orchestration package +
integration-hub-stub: **549 passed**; `infra` jest orchestration-stack: **30 passed**):

| Change | Verdict | Evidence |
|---|---|---|
| LEG3 execution-stamp clear (`a7b6b230` + `7afe7ea4`) | Sound | `retry_item` splits into `_RETRY_ITEM` / `_RETRY_ITEM_CLEAR_STAMP` (both parameterized); the clear is scoped to the execution-ended leg (`commands.apply_fallout_action` passes `clear_execution_stamp=not callback_id`) and the live self-heal leg (`item_execution._run_retry`) keeps the stamp — so the sweeper reconciles a dead-execution retry but never re-invokes a second named execution while the first is alive. Both legs pinned: `test_retry_without_a_waiting_execution_reinvokes`, `test_retry_with_a_waiting_execution_keeps_the_execution_stamp`, `test_retry_reinvoke_degrades_when_the_router_lacks_the_arn`. |
| TM-ORCH-03 grant shape (`d560630e`) + SEC-R2-01/m-1288 control-callback grants (`85158f06`) | Sound | both grants now carry the version/path wildcard `…:function:galaxy-dev-orchestration-plan-item:*` — scoped to the plan-item function NAME (no other function, no InvokeFunction), which is the IAM shape the version-qualified durable-execution resource (`function:<name>:<version>/durable-execution/…`) requires. Proven on the real stack: the 10.2 smoke LEG6 control-callback leg (`control_callback_delivered: true`) and 8.4 leg 6 (cancel control callback → item `cancelled`). |
| m-1353 read budget (`d6b42e47`) | Sound | catalog/upstream clients: 20 s read budget AND the response-header wait now carries it (`conn.sock.settimeout(self._read)` before `getresponse()` — catalog_client.py:334-339, upstream_client.py:314-318), matching the m-1255/226305b1 hub_client precedent (which already carries `_INVOKE_READ_TIMEOUT_S = 20.0`). The cold-chain timeout that cost ~10 min per redelivery is closed. |
| m-1292 stub callback delivery (`a8862b3d`) | Sound | `_deliver_callback`: bounded inline retry (3 attempts, 0.5/1.0 s backoff, 10 s budget — IH-8.4-1 inline, not a durable function), never raises, and the activation flips to `completed` ONLY on a 2xx — a lost delivery stays visible instead of lying. Payload is idempotent at the hub, so retries are safe. |
| Warm-up custom resource (`e5f75e79`) | Sound | one-shot coordinator invoke with an empty SQS batch (the handler's no-op path) at deploy; least privilege (InvokeFunction on the coordinator only); best-effort (a warm-up blip never fails the deploy). |
| Logging levels (`e834ec89`, `95c87b1a`) | Sound | explicit root/level INFO in the registration + warm-up lambdas (the Lambda runtime pre-configures the root logger, so `basicConfig` alone does not set the level) — deploy-time evidence reaches CloudWatch. |
| Smoke harness (`093790e0`, `9b79fa2a`) | Sound | the ADVANCE flag now checks the transition dict's VALUES (it unpacked KEYS — always False); LEG3 pre-cleans a leftover `failOnce`; the 600 s window tolerates the redelivery. |
| 8.4 real-AWS suite (`eab0f095`) | Sound | drives the real deployed stack through real code paths with sensitive assertions: the happy chain asserts all 6 items complete + the coordinator ADVANCE (dependents started) + the order-status projection reads back; the amendment leg asserts the generation increments; the cancellation leg asserts no item left in-flight; the fallout leg pre-cleans the registry and reverts it in a `finally`; the control-callback leg proves the SEC-R2-01 grant end to end. Secrets from Secrets Manager at run time; TM-03 URL guard; `@pytest.mark.cloud` (skips by default). Teardown is adequate (registry revert in `finally`; throwaway catalog state unique per run; published specs/patterns and DSQL plan rows accumulate by design, matching the service-catalog precedent). |

**The two documented coverage gaps (test-report §6) are acceptable:**
1. `OrchestrationPlanCreateEvent` on a live listener — the event's publication is driven
   by the sync-trigger leg, its envelope is contract-validated (task 8.2), and the
   real-stack delivery-to-a-listener pattern is proven by the service-catalog suite; a
   dedicated leg would cost 3–12 min of EventBridge rule-activation latency for one
   event. No dedicated leg required.
2. Scenario #13 (unmatched-callback) — owned by the hub's delivered callback-correlation
   store; the happy chain exercises the correlation path on the real stack. Indirect
   coverage is sufficient for this change.

The jeopardy live leg is honestly documented expected-false (the stub's inline callback
cannot fire `jeopardyAfter`; the mechanism is proven by the durable local runner and
needs the change-#8 simulator hook). No new findings; the three nits (m-1217) remain a
follow-up list. **Post-deploy re-verification verdict: PASS.**

```handoff
status: PASS
change: add-orchestration
stage: review-code
agent: code-reviewer
summary: Post-deploy re-verification complete. Every post-review change is sound at file:line — the LEG3 execution-stamp clear is correctly scoped to the execution-ended path (both legs pinned by tests), the TM-ORCH-03 and SEC-R2-01 grants carry the version/path wildcard scoped to the plan-item function name and are proven end to end on the real stack (smoke LEG6 + 8.4 leg 6), the m-1353 read budget + header-wait fix matches the hub_client precedent, the m-1292 stub fix retries bounded and flips completed only on 2xx, the warm-up CR is least-privilege and best-effort, and the 8.4 real-AWS suite drives real code paths with sensitive assertions and adequate teardown. The two documented coverage gaps (listener leg, scenario #13) are acceptable. Gates re-run green: package + stub 549 passed, infra jest 30 passed. No new findings. Review gate met; the change is deploy-proven.
artifacts:
  - openspec/changes/add-orchestration/factory/review-code.md
issues: []
questions: []
next: factory
```