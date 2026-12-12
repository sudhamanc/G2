# Code review: add-nrm-simulator-and-billing-bridge (build: backend groups 1-7 + infra group 8)

Reviewer: code-reviewer · Date: 2026-12-08 · Scope: `services/billing-bridge/`, `simulators/nrm/`, `infra/lib/{billing-bridge-stack,nrm-simulator-stack}.ts` + the 8.1 additive entries, against `design.md`, `specs/billing-bridge/spec.md`, `specs/simulators/spec.md`, `factory/threat-model.md`, `contracts/openapi/billing-bridge.yaml`, `contracts/openapi/simulators/nrm.yaml`, `contracts/asyncapi/billing-bridge.yaml`, AGENTS.md §8.

## Verdict

**CHANGES_REQUESTED** — 1 major, 4 minor, 4 nit. No blockers. The architecture is sound and the review-focus invariants (PONR-at-dispatch, the three idempotency layers, same-key re-dispatch, split-secret topology, TM-IS-04 env/grant split, parameterized SQL, guarded transitions) are all genuinely carried in the code. The major is a contract violation on a valid input path that the (not-yet-written) Schemathesis suite would fail; the minors are narrow correctness/demo-fidelity gaps with cheap fixes.

## Verification performed

- `uv run pytest services/billing-bridge/tests simulators/nrm/tests` → **242 passed** (matches the build claim).
- `ruff check` + `mypy --strict` on both packages → clean.
- `npx jest test/billing-bridge-stack.test.ts test/nrm-simulator-stack.test.ts` → **45 passed** (incl. the TM-IS-01 "simulator role NEVER reads the receiver secret" and TM-IS-04 env-split assertions).
- Read every source module of both packages, both stacks, the three contracts, the spec deltas, the design and the threat model; cross-checked the hub seam (`/invoke`, `/poll`, `integrationSystem` list shape, `kind` filter, `_LIMIT_MAX=1000`) and py-common (`tmf_handler(exempt=…)`, `IdempotencyGateway` principal-scoped keys, `OutboxWriter` `assert_no_secrets`, OCC jittered retry) against the delivered code.

## Summary

The delivered build implements the design faithfully: one idempotent accept handler feeding both entries (sync gateway + DSQL `UNIQUE(idempotency_key)` + billing-system idempotency), registry resolution before any write, billability gate, PONR-at-dispatch via guarded atomic `UPDATE … WHERE state = <expected>` only, the shared guarded confirmation/failure transactions, the poll-first reconciliation sweeper that never creates or cancels, the HMAC callback receiver (constant-time, ±300 s replay window), the outbox-in-transaction event leg with absorbed publish failures, the M2M token provider that never logs/caches/returns the secret, the simulator's five deterministic scenarios with the split-secret callback signing and the CPQ-pattern `url_guard`, and two least-privilege stacks with the four additive entries. Tests are behavior-driven (guards, races, redeliveries, error paths — not implementation details). Findings below are the exceptions.

## Findings

### CR-BB-01 — major — charge-stop without `billingAccount` returns a contract-violating 201 (and the documented validation is missing)

- **File:** `services/billing-bridge/src/billing_bridge/accept.py:362-368, 428, 439`; `services/billing-bridge/src/billing_bridge/instructions.py:212-217`
- **Problem:** `BillingInstructionCreate` makes `billingAccount` optional (contract › BillingInstructionCreate `required: [kind, orderId, orderItemId]`), and a charge-stop without it is a valid request (the unit test at `tests/test_accept.py:433-441` exercises exactly this and asserts 201). The code records `billing_account_id=""` (`accept.py:428`) and `instruction_to_resource` unconditionally emits `"billingAccount": {"id": "", …}` — but the contract's `BillingInstruction` **resource** requires `billingAccount` and `BillingAccountRef.id` has `minLength: 1`. Every successful charge-stop submitted without `billingAccount` therefore returns a 201 body that violates the published response schema. Separately, the create contract's description promises "for `charge-stop` it is validated against the order item's recorded billing account when present" — no such validation exists (`accept.py:362-368` only re-checks the Pydantic-enforced non-empty id).
- **Why it matters:** contract-first is AGENTS.md §8.1 — a valid request producing a schema-violating response is contract drift, and the task 9.1 Schemathesis suite (which generates valid create bodies and validates responses) will fail on it. It also leaves the audit reference empty exactly where the contract says the recorded account governs.
- **Suggested fix:** `_resolve_charge_stop` already loads the `billing_state` entry — return its recorded `billing_account_id` alongside the charge ref; use it for the instruction when the payload omits `billingAccount` (m-0778 verbatim-recording is preserved for the submitted value when present), and when present validate the submitted `billingAccount.id` against the recorded one (disagreement → 409 `StateConflict`, matching the contract description). Add a unit test asserting the 201 resource's `billingAccount.id` is non-empty for a stop without `billingAccount`.
- **Owner:** backend-developer

### CR-BB-02 — minor — callback correlation by `externalRef` is ambiguous between a charge-start and its charge-stop

- **File:** `services/billing-bridge/src/billing_bridge/callback.py:362-372`; `services/billing-bridge/src/billing_bridge/repository.py:422-427`
- **Problem:** a charge-stop instruction stores the **original charge's** external ref (`accept.py:431` ← `_resolve_charge_stop`), and the started charge-start instruction carries the **same** ref after `mark_sent`. `load_instruction_by_external_ref` returns `rows[0]` with no ordering, no kind filter and no `confirmationId` match. A redelivered start-confirmation callback (the hub redelivers completions up to 10 times — `services/integration-hub/src/integration_hub/delivery.py:18-19`) that arrives while a charge-stop for the same grain sits in `sent` can resolve to the stop instruction; the guarded `sent → confirmed` would then apply to the **stop**, moving the billing state to `stopped` while the charge is still active in the billing system — a T-2-class money-affecting misconfirmation. In practice the older (start) row usually wins a sequential scan, and the delivered simulator's stop is sync-completion, so the window is narrow — but the design's own principle is that the state guard, not row luck, is the real guard.
- **Why it matters:** the change's core integrity property is "no double-charge / no missed stop" (threat-model T-2/T-3); a confirmation landing on the wrong instruction breaks the projection's truthfulness.
- **Suggested fix:** load **all** instructions matching the external ref; apply the guarded confirmation to the first one in `sent` whose kind matches the confirmation's semantics (the callback leg carries startCharge completions); if none is `sent` and one is `confirmed`, no-op (the existing redelivery path); else 404. Alternatively match on `confirmationId` where the hub carries it. Add a unit test seeding a confirmed start + a `sent` stop sharing the ref and asserting the redelivered start callback is a no-op on both.
- **Owner:** backend-developer

### CR-BB-03 — minor — sweeper ignores a definitive poll `failed` and polls the wrong operation for charge-stops

- **File:** `services/billing-bridge/src/billing_bridge/sweeper.py:76-111`
- **Problem:** (a) Design §7.1 says a poll `failed` result goes to §3.5 (backoff, or failed+fallout when exhausted); the code treats `failed` like `pending` and re-dispatches immediately while attempts remain — a stronger action than the design specifies, on a definitive "the billing system says this failed" signal. (b) The poll always uses `START_CHARGE_OPERATION`, including for `charge-stop` instructions — the registry's `stopCharge` has no status path (design §4.2) and stops are sync-completion, so polling a stop's charge status through the start operation is at best meaningless and at worst maps a stopped charge to an undefined poll outcome.
- **Why it matters:** the sweeper is the reconciliation authority; deviating from §7.1 on the definitive-failure path and polling the wrong operation for stops erodes the "idempotent by construction" claim and can churn retries against a system that has already answered.
- **Suggested fix:** map `poll.status == "failed"` to `callback.fail_instruction` (the §3.5 path); for `charge-stop` instructions skip the poll (re-dispatch/exhaustion only) or poll the instruction's own operation once the registry supplies a stop status path. Add the two unit tests (poll-failed → backoff/failed; stop → no start-operation poll).
- **Owner:** backend-developer

### CR-SIM-01 — minor — the simulator's charge history loses the start record when a stop is processed

- **File:** `simulators/nrm/src/nrm_simulator/apply.py:362-373`; `simulators/nrm/src/nrm_simulator/store.py:340-351`; `contracts/openapi/simulators/nrm.yaml` › ChargeRecord.id
- **Problem:** `write_record` keys records on `RECORD#<record["id"]>`, and `stop_charge` writes its record with `id = charge_id` — the **same** PK as the start record for that charge. After a start+stop, the history holds only the stop record: the start record (its idempotency key, timestamps, kind) is overwritten, and `GET /_sim/nrm/chargeRecords/<chargeId>` returns the stop's kind. The spec requires "a record of **every** charge instruction it processed"; the contract's ChargeRecord.id description ("the charge id for starts; the stop's charge id") documents the collision, so the contract needs the one-line fix too.
- **Why it matters:** the charge history is the demo/test assertion surface for "no charge exists" / "exactly one charge" / the operator-retry leg; a lost start record makes post-stop assertions about the start instruction impossible and contradicts the spec's "every instruction".
- **Suggested fix:** give records distinct ids (e.g. `<chargeId>#stop`, or a record uuid with the charge id as a field) in `apply.stop_charge`, update the contract's ChargeRecord.id description, and add a test asserting both records coexist after a start+stop.
- **Owner:** backend-developer

### CR-SIM-02 — minor — the `late-confirmation` callback can never fire (delay == function timeout)

- **File:** `simulators/nrm/src/nrm_simulator/seed.py:37`; `infra/lib/nrm-simulator-stack.ts:150`
- **Problem:** the `late-confirmation` default `callbackDelayMs` is 300000 ms and the simulator function timeout is 300 s. The callback sleep happens **inside** the invocation (`apply.py:260-273`), so the invocation is killed at the timeout before `callback_sender` runs — the signed callback is never sent (and the 201 response is never returned either; the hub times out at its 15 s read timeout and the same-key retry returns the IDEM record, so the platform leg still works). The spec scenario says the confirmation "arrives after the configured delay, letting the platform demonstrate its polling fallback" — the polling fallback does retrieve it, but the callback leg itself is dead in the delivered configuration.
- **Why it matters:** the scenario exists to demonstrate the poll-then-late-callback race (and the receiver's redelivery no-op); as configured it demonstrates only half of it, and a future reader tuning `callbackDelayMs` upward hits a silent dead callback.
- **Suggested fix:** set the `late-confirmation` default below the remaining invocation budget (e.g. 180000 ms with the 300 s timeout — still beyond the platform's 120 s confirmation deadline), or raise the function timeout above delay + latency. Note the interaction in the seed comment.
- **Owner:** backend-developer

### CR-BB-04 — nit — retry backoff has no jitter, the docstring claims a caller that does not exist, and the first failure waits one coefficient too long

- **File:** `services/billing-bridge/src/billing_bridge/config.py:97-105`; `services/billing-bridge/src/billing_bridge/callback.py:266`
- **Problem:** `RetryConfig.backoff_for` is explicitly "unjittered … the caller applies jitter (deterministic tests inject it)" — but no caller applies jitter (`dispatch_retry_time` and `fail_instruction` use it raw). Also `fail_instruction` schedules `backoff_for(attempts + 1)` with `attempts` already post-increment, so the first failure waits `initial × coefficient` (4 s) rather than `initial` (2 s). Sweeper-quantized deadlines (1-minute ticks) make the missing jitter mostly moot, but instructions failing together all re-fire on the same tick.
- **Suggested fix:** apply a deterministic-or-random jitter at the two call sites (or drop the docstring's claim), and use `backoff_for(attempts)` post-increment.
- **Owner:** backend-developer

### CR-BB-05 — nit — the consumer re-adds the Powertools `outcome` dimension per record in one invocation

- **File:** `services/billing-bridge/src/billing_bridge/consumer.py:140-196`
- **Problem:** `add_dimension("outcome", …)` runs per record; within one batch invocation the second record overwrites the first (Powertools warns — visible as the 30 warnings in the test run). The `IntakeOutcomes` metric values still accumulate, but the dimension on a multi-outcome batch is whichever record was processed last.
- **Suggested fix:** emit the metric without the per-record dimension (or aggregate outcomes per batch and emit once).
- **Owner:** backend-developer

### CR-BB-06 — nit — the sweeper's worst-case run exceeds its 300 s timeout

- **File:** `services/billing-bridge/src/billing_bridge/sweeper.py:67`; `infra/lib/billing-bridge-stack.ts:564`
- **Problem:** batch 50 × (poll 10 s + re-dispatch 10 s + transactions) can exceed the 5-minute function timeout; the remainder is simply retried next run (idempotent by construction), so this is a latency-of-reconciliation nit, not a correctness one.
- **Suggested fix:** a wall-clock budget guard in the loop (stop starting new instructions past ~240 s) or a smaller batch.
- **Owner:** backend-developer

### CR-SIM-03 — nit — the `slow` scenario's jittered latency can land under the hub's read timeout

- **File:** `simulators/nrm/src/nrm_simulator/domain.py:95-97`; `simulators/nrm/src/nrm_simulator/seed.py:35`
- **Problem:** `slow` sets `latencyMs: 16000` "beyond the hub's 15 s read timeout", but the ±25 % deterministic jitter yields 12000–20000 ms — roughly a quarter of seeds draw a latency the hub does **not** time out on, so the timeout-retry demo leg depends on the seed. The outcome pattern is still deterministic per seed (the spec's replay requirement holds); this is demo-tuning fidelity.
- **Suggested fix:** raise the `slow` base above the jitter ceiling (e.g. 22000 ms) or document the seed-dependent leg.
- **Owner:** backend-developer

## What was done well

- **The three idempotency layers are real, not decorative:** principal-scoped gateway keys, the global `UNIQUE(idempotency_key)` guard with the rollback→load-original→return-original path, and the simulator's `IDEM#` + `CHARGEIDX#orderitem#` duplicate-start guard; every dispatch and re-dispatch provably carries the instruction's own key (no key generation anywhere in the dispatch path).
- **PONR-at-dispatch is enforced structurally:** every state change is one atomic guarded `UPDATE … WHERE state = <expected>`; cancel is guarded `accepted → cancelled` only; the inline sync-confirmation writes `sent` then `confirmed` in one guarded transaction; lost races are clean no-ops or 409s, never double events.
- **The callback receiver is textbook:** constant-time compare, ±300 s replay window, malformed-timestamp rejection, closed payload checks, unknown-ref 404 + log, redelivery no-op — with tests for each rejection path.
- **Secret hygiene:** the M2M secret is read at run time, never logged/cached/returned (error paths name only the exception type, with a dedicated test); the TM-IS-01/04 split is asserted in the jest stack tests (simulator role provably cannot read the receiver secret; consumer/sweeper drop the env and the grant).
- **Parameterized SQL throughout**, `fields=` as a post-query projection that never reaches SQL text (with a test proving filter/id values are bound parameters), async-only indexes, no jsonb filtering, no TTL on audit-relevant tables, and the outbox parity test against py-common's DDL.
- **Tests assert behavior, not implementation:** guarded-transition races, redelivered confirmations, per-message consumer classification, exhaustion→fallout naming, same-key re-dispatch, poll/callback race applying once — and the suite is genuinely green (242) with ruff/mypy --strict clean.
- **Infra discipline:** least-privilege per function, scoped queue policy (submitter role only, queue ARN only), SSL-only queue, documented cdk-nag acknowledgments, the four additive Cedar policies interpolating consumed client-id tokens, and the hub_caller seed as a CR (save-time validation + audit, the m-0380 lesson).

## Handoff

```handoff
status: CHANGES_REQUESTED
change: add-nrm-simulator-and-billing-bridge
stage: review-code
agent: code-reviewer
summary: The build is architecturally sound — PONR-at-dispatch, the three idempotency layers, same-key re-dispatch, the split-secret topology and the TM-IS-04 split are all genuinely carried, and 242 unit tests + 45 infra tests verify green with lint/type checks clean. One major finding: a charge-stop submitted without billingAccount (valid per the create contract) returns a 201 whose billingAccount.id is "" — violating the BillingInstruction resource schema — and the contract's documented validate-against-recorded-account behavior is missing. Four minors (callback externalRef ambiguity between a start and its stop; sweeper ignoring definitive poll-failed and polling the wrong operation for stops; simulator history overwriting the start record on stop; the late-confirmation callback that can never fire because its delay equals the function timeout) plus four nits. All findings posted to the board, owned by backend-developer.
artifacts:
  - openspec/changes/add-nrm-simulator-and-billing-bridge/factory/review-code.md
issues:
  - id: review-code-1
    severity: major
    owner: backend-developer
    detail: CR-BB-01 — charge-stop without billingAccount returns a contract-violating 201 (billingAccount.id "") and the documented validate-against-recorded-account is missing; accept.py:362-368,428,439 + instructions.py:212-217. Fix: resolve the recorded billing account from the billing_state entry in _resolve_charge_stop, use/validate it, add a unit test.
  - id: review-code-2
    severity: minor
    owner: backend-developer
    detail: CR-BB-02 — callback correlation by externalRef can resolve a redelivered start confirmation to a charge-stop instruction sharing the same external_charge_ref (misconfirming a sent stop); callback.py:362-372, repository.py:422-427. Fix: load all matches, prefer the sent instruction of the matching kind, no-op on confirmed.
  - id: review-code-3
    severity: minor
    owner: backend-developer
    detail: CR-BB-03 — sweeper treats a definitive poll 'failed' as pending (re-dispatches instead of §3.5) and polls startCharge for charge-stop instructions; sweeper.py:76-111. Fix: map poll-failed to fail_instruction; skip/own-operation polling for stops.
  - id: review-code-4
    severity: minor
    owner: backend-developer
    detail: CR-SIM-01 — the simulator's stop record overwrites the start record (same RECORD#<chargeId> PK), losing the start's history; apply.py:362-373, store.py:340-351 + the nrm.yaml ChargeRecord.id description. Fix: distinct record ids; test both records coexist.
  - id: review-code-5
    severity: minor
    owner: backend-developer
    detail: CR-SIM-02 — late-confirmation callbackDelayMs (300000) equals the simulator function timeout (300 s), so the signed callback never fires; seed.py:37, nrm-simulator-stack.ts:150. Fix: delay below the invocation budget or raise the timeout.
  - id: review-code-6
    severity: minor
    owner: backend-developer
    detail: Nits CR-BB-04..06 + CR-SIM-03 (backoff jitter/doc mismatch + off-by-one; consumer metrics dimension overwrite; sweeper worst-case time budget; slow-scenario jitter under the hub timeout) — listed for follow-up in review-code.md; non-blocking.
questions: []
next: factory
```

---

## Cycle-2 verification addendum (fix batch) — 2026-12-08

Reviewer: code-reviewer · Scope: the fix commits on `change/add-nrm-simulator-and-billing-bridge` (43ce5e5, 94116cc, 9ef42c1, 5c9f9d4, cfb593f, 9069317, e12f697, 157453b, 027f449, c764c61, 539d581) against the cycle-1 findings, the security-review minors (SEC-01/SEC-02) and the test-stage findings (BB-01, BB-02, TEST-NRM-1/2/3). The original build was NOT re-litigated.

### Verdict: **PASS**

All cycle-1 blockers/majors/minors in the batch are genuinely fixed; the suites are green; no regressions found in the new diff.

### Per-finding verification (checked in the tree, not the summaries)

| Finding | Commit | Verified |
|---|---|---|
| CR-BB-01 (major) — charge-stop 201 with empty `billingAccount.id` | 43ce5e5 | ✅ `_resolve_charge_stop` returns `(ref, recorded_billing_account_id)` from `billing_state`; omitted account resolves from the recorded state, submitted account validated against it (disagreement → 409), unresolvable → 409. `billing_account_id` is never `""`; m-0778 verbatim preserved. Tests: stop-without-account → `ba-77`, matching/disagreeing/unresolvable cases. |
| CR-BB-02 / SEC-02 — callback correlation ambiguity | 94116cc | ✅ `list_instructions_by_external_ref` returns all matches (`ORDER BY created_at ASC`); `_correlate` scopes a confirmed callback to the charge-start only (sent → guarded transition; confirmed → redelivery no-op; never a sent stop) and a failed callback to the in-flight sent row. Test: redelivered start callback is a no-op on a confirmed start + sent stop sharing the ref. |
| CR-BB-03 — sweeper poll-failed / stop polling | 9ef42c1 | ✅ Poll runs only for `kind == charge-start`; a definitive poll `failed` routes to `callback.fail_instruction` (§3.5: backoff or failed+fallout) with a target-detail `last_error`, not an immediate re-dispatch. Both tests present. |
| CR-SIM-01 — stop record overwrites start record | 5c9f9d4 + 539d581 | ✅ Stop record id is `<chargeId>#stop`; start record keeps the charge id; both coexist (test `test_start_and_stop_records_coexist`). Contract `ChargeRecord.id` description updated by technical-designer. |
| CR-SIM-02 — late-confirmation delay ≥ timeout | cfb593f | ✅ Default `callbackDelayMs` 300000 → 180000 (< 300 s function timeout, > 120 s platform deadline); interaction documented in the seed comment; test pins 120 s < delay < 300 s. |
| SEC-01 — unencoded catalog spec id (path injection) | 9069317 | ✅ `urllib.parse.quote(spec_id, safe='')` on the path segment; test pins `../../admin?x=1#frag` → fully encoded, no raw `/ ? #`. |
| BB-01 (test-stage major) — contract wrapper vs bare array | c764c61 | ✅ Contract aligned to the bare TMF630 array (`type: array, items: $ref` + bare-array examples) per factory arbitration; headers/`fields=` semantics unchanged; no handler touched. |
| BB-02 — present-but-empty id filters → misleading 200 | e12f697 | ✅ `query_filter` (absent → no filter; present-but-empty → 400 naming the parameter) applied to all three billing-bridge collection GETs; tests pin the 400s. |
| TEST-NRM-1 — simulator list filters | 157453b | ✅ `_query_filter` / `_enum_filter` (minLength-1 + contract enums) on `listSimCharges` / `listSimChargeRecords`; tests pin the 400s. |
| TEST-NRM-2 — data-route 400 shape | 027f449 + 539d581 | ✅ Data cores wrapped in `_vendor_400` (every data-surface 400 answers the vendor `{error:{code,reason}}` shape, incl. malformed/non-object bodies via `_data_body_is_object` before the shared TMF parse); control API stays TMF-shaped; contract declares `VendorBadRequest` on the collection GETs. |
| TEST-NRM-3 — nullable `callbackUrl` | 539d581 | ✅ Contract: `SimulatorConfig.callbackUrl` optional `[string, null]`; update accepts null; examples show the delivered null default. |

### Regression check

- `uv run pytest services/billing-bridge/tests` → **189 passed** (as claimed).
- `uv run pytest simulators/nrm/tests` → **77 passed** (as claimed).
- The CR-BB-05 Powertools `outcome`-dimension warning is still visible in the billing-bridge run — consistent with the deferred nit (below), not a regression.

### Deferred follow-ups (non-blocking, unchanged from cycle 1)

CR-BB-04 (backoff jitter/doc mismatch + off-by-one), CR-BB-05 (consumer metrics dimension overwrite), CR-BB-06 (sweeper worst-case time budget), CR-SIM-03 (slow-scenario jitter under the hub 15 s timeout) — deferred to a follow-up batch per m-0802; factory to schedule.

### Board

Threads m-0785..m-0790 answered in-thread with the verification and resolved; m-0783/m-0784 (SEC-01/SEC-02, security-reviewer's threads) answered with verification; m-0791 (BB-01, technical-designer's) was already resolved and its contract fix independently verified here.
