# Code review: add-service-ordering

Reviewer: code-reviewer · Date: 2026-12-07 · Branch `change/add-service-ordering` @ `ded2915`
Inputs: `proposal.md`, `design.md` (HLD + LLD), `specs/service-ordering/spec.md` (32 scenarios),
`contracts/openapi/service-ordering.yaml`, `contracts/asyncapi/service-ordering.yaml`,
`factory/test-report.md`, `factory/threat-model.md`, `factory/review-security.md`, AGENTS.md §8.
Board: `threads --open --to code-reviewer` — none open; both review-requests (m-0350, m-0352) read
and their named risky spots checked (see §Risky spots).

## Verdict

**CHANGES_REQUESTED** — one **major** correctness finding (CR-SO-01, a concurrency gap against the
design's explicit OCC guarantee in the cancellation event path). No blockers. Four minors and four
nits listed for follow-up. Known-minor DEF-SO-01/DEF-SO-02 confirmed as recorded (not re-raised).

## Summary

The implementation is a faithful, high-quality build of the design. I verified every claim in the
handoff and test report myself:

- **Suites (re-run on this worktree):** unit **383/383**, contract **69/69** (Schemathesis, 10
  operations), security **57/57**; `mypy --strict src` clean (15 files); `npx openspec validate
  add-service-ordering --strict` valid.
- **Correctness vs specs:** all 9 requirements / 32 scenarios are implemented as designed — dual
  entry over one idempotent handler (`decomposition_run UNIQUE(product_order_id)` + principal-scoped
  `IdempotencyGateway`), two-phase all-or-nothing decomposition, whole-order failure with durable
  report + exactly one `DecompositionFailedEvent`, the 11-state TMF641 machine with 409 on
  disallowed edges, hold freeze, PONR-aware revision diff (source item + spec + site, pre/post PONR)
  and cancellation propagation with the PONR-blocked row and the immediate-cancel three-event case.
- **TMF630 conventions (§8.1):** `id`/`href`/`@type` identity, `offset`/`limit` with
  `X-Total-Count`/`X-Result-Count` (count query shares the filter), `fields=` as a post-query
  projection (unknown attribute → 400, never in SQL text), `application/merge-patch+json` with a
  closed allowlist + state guard, TMF `Error` bodies on every failure path, `cancelServiceOrder` as
  the published TMF641 v4.2 resource with `X-ServiceOrderState`.
- **Idempotency (§8.2):** sync and async entries share one handler; keys required on
  decomposition/report/cancel; failed commands do not consume their key; the unique-key guard is
  cross-entry and cross-principal; retry ownership is layered (no in-path client retries; SQS
  redelivery + DLQ only on the async entry; consumer classification per §3.6 verified against the
  code).
- **DSQL (§8.4):** every statement a fixed literal with `%s` parameters; the PATCH `SET` clause is
  built from a module-constant dict; no jsonb filtering (typed columns for every filter/sort);
  text+CHECK enums; `CREATE INDEX ASYNC` only; no TRUNCATE/temp tables; OCC via
  `galaxy_common.db.transaction`; outbox rows written in the same transaction as the state change
  with `assert_no_secrets` (py-common) and conditional `published_at` marking.
- **Code standards (§8.5):** thin handlers (parse → domain → map), Pydantic v2 closed models at
  every boundary, Powertools logging/metrics with correlation ids, no `print`, no TODOs, no dead
  code; migrations match the design DDL statement-for-statement with strong migration tests
  (incl. the unique-key, 11-state CHECK and async-index tests).
- **Contract-first:** Schemathesis runs against the real contract; the three excluded checks are
  documented with rationale; the harness's `_HarnessDSQL` UNIQUE enforcement mirrors the deployed
  `decomposition_run` unique key (risk spot 1 of m-0352 — confirmed correct).
- **Security posture:** fail-closed Cedar `manageServiceOrder` on every command before any work;
  reads auth-only; TM-SO-01 state gate and TM-SO-02 UUID validation + percent-encoding implemented
  at every boundary; the M2M secret is only read from Secrets Manager and never echoed (sentinel
  tests); no caller-supplied URL is fetched.

The one major finding is a race-window correctness gap that the design explicitly guards against;
the fix is small and local.

## Findings

### CR-SO-01 — major — cancellation event path applies transitions from a stale state read

- **File:** `services/service-ordering/src/service_ordering/cancellation.py:390-409`
  (`propagate_cancellation`), consumed at `:154` and `:230` (`apply_cancellation`).
- **Problem:** `propagate_cancellation` loads the product order's service orders in one transaction
  (lines 390-395) and then passes each **pre-loaded dict** into `apply_cancellation`, which runs in
  a *separate* transaction (line 409). Inside `apply_cancellation`, the active-cancellation check
  and the item PONR facts are re-read inside the transaction, but the **service order's state is
  taken from the stale dict** (line 154) and the state update is an unconditional
  `UPDATE … SET state = %s` (line 230, `repository.update_service_order_state`). If a concurrent
  state change (status report, hold, patch, another cancellation) commits between the load and the
  apply transaction, the propagation plans from the stale state and overwrites the fresh one:
  e.g. an order read as `acknowledged` is concurrently advanced to `inProgress`, then the
  propagation applies the immediate-cancel plan and writes `cancelled` — a transition
  (`inProgress → cancelled`) that `ALLOWED_TRANSITIONS` does not allow — bypassing
  `pendingCancellation`, and publishing a `ServiceOrderStateChangeEvent` claiming a transition that
  never validly happened.
- **Why it matters:** this violates the design's explicit OCC guarantee — design §2's OCC table
  ("The service order is **re-loaded inside the transaction** and the transition re-validated
  against the **fresh** state on every attempt, so a lost race becomes a clean 409 or a no-op,
  never a double event") and threat-model T-16 ("Yes (D8/§3.1/§3.2/§2)"). The state machine is the
  component's core invariant (threat model §1: "the state machine is the invariant"); a silent
  disallowed transition plus a misleading event corrupts exactly what change 6's coordinator and
  change 9's projections consume. The direct-command path (`create_cancellation`) is safe — it
  loads inside the transaction — so the gap is specific to the event path, which is the primary
  cancellation trigger.
- **Suggested fix:** re-load the service order row by id **inside** `apply_cancellation`'s
  transaction (pass `order_id` instead of the dict, or reload at the top of the function) and
  derive `state` from the fresh row; optionally make `update_service_order_state` conditional
  (`WHERE id = %s AND state = %s`) and treat a zero-row update as a conflict/no-op. Add a unit test
  that mutates the stored state between the load and the apply transaction (the FakeDSQL seam
  supports it) asserting the propagation no-ops or 409s instead of overwriting.
- **Owner:** backend-developer. **Board:** posted (red-flag addressed to @backend-developer).

### CR-SO-02 — minor — `tests/test_clients_transport.py` fails the repo's lint convention

- **File:** `services/service-ordering/tests/test_clients_transport.py:20` (ruff `I001`), plus a
  `ruff format` violation (line ~240 wrapping, missing trailing newline).
- **Problem:** `cd services/service-ordering && uv run ruff check .` reports 1 error and
  `ruff format --check .` reports 1 file — the only failures in the service (product-ordering is
  clean under the same per-directory convention). The test report's "Lint (new files) … clean" row
  does not hold for this file.
- **Why it matters:** AGENTS.md §8.7 requires lint to pass on every change; the per-service
  invocation is the repo convention (the root-level invocation misclassifies first-party imports
  for every service, pre-existing — product-ordering shows the same 14 root-level errors, so this
  is not a finding against the build).
- **Suggested fix:** `uv run ruff check --fix . && uv run ruff format .` in the service directory.
- **Owner:** test-engineer. **Board:** posted.

### CR-SO-03 — minor — `_bounded_sites` silently drops malformed place entries

- **File:** `services/service-ordering/src/service_ordering/decomposition.py:136-154`.
- **Problem:** place entries that are not dicts or lack a string `id` are silently skipped. If an
  upstream order ever carries a malformed site, the per-site expansion quietly under-decomposes
  (a site's work is never created) with no error, no log and no failure report — the opposite of
  the change's "failures are reported, not silent" posture.
- **Why it matters:** the delivered product-ordering contract requires a place `id`, so this is
  defense-in-depth territory — but silent data loss is the wrong defense. A log line (or a 400
  naming the entry) keeps the guard without the silence.
- **Suggested fix:** log a warning (with the order id) for each dropped entry, or reject the order
  with a TMF 400 naming the offending place entry.
- **Owner:** backend-developer. **Board:** posted.

### CR-SO-04 — minor — `list_service_orders` loads items with an N+1 query pattern

- **File:** `services/service-ordering/src/service_ordering/orders.py:405-412`.
- **Problem:** the collection handler loads each page's items with one query per order (up to
  `limit` = 1000 queries, in a second transaction). The design accepts this at showcase volumes
  ("showcase volumes make the extra round-trip negligible"), and the volumes are indeed tiny
  (≤ 1,000 orders), so this is recorded as a follow-up, not a blocker — but the review checklist
  (§Performance) flags N+1 DSQL access, and a single `WHERE service_order_id = ANY(%s)` child load
  would remove it.
- **Why it matters:** bounded today, but it grows linearly with page size and is the kind of
  pattern that survives into change 9's projections.
- **Suggested fix:** batch the child load (`= ANY(%s)` over the page's order ids) in one query.
- **Owner:** backend-developer. **Board:** posted.

### Nits (no board threads; follow-up only)

- **N-1** `cancellation.py:327-331` — the cancel 201 body forces `state: "accepted"` (and clears
  the effective date) even for the immediate case where the committed record is `done`. Documented
  and contract-driven (the contract's 201 example), and `GET /cancelServiceOrder/{id}` returns the
  true state — but the response does not reflect the committed record. Consider aligning the
  contract example or the body in a later change.
- **N-2** `deps.py:75,152` — `region_name="us-east-2"` hard-coded for the Secrets Manager and
  DynamoDB clients while every other edge is env-configured. Consistent with AGENTS §7 (single
  region) but inconsistent with the config-driven pattern; a `GALAXY_AWS_REGION`-style env (or
  py-common helper) would unify.
- **N-3** `assert` used on production paths (`decomposition.py:521,618,776`,
  `cancellation.py:327`) — stripped under `python -O`. Lambda does not run `-O`, so this is
  acceptable; prefer explicit raises if the code is ever reused outside Lambda.
- **N-4** `service_catalog_client._encode_segment` reuses `canonical_product_order_id` for service
  *specification* ids (a non-UUID spec id would surface as 404 rather than a distinct diagnostic).
  Catalog ids are server-assigned UUIDs, so this is fine today; a shared `canonical_id` helper
  would name the intent.

## Known-minor confirmations (not re-raised)

- **DEF-SO-01** (contract-example null-member drift, technical-designer): confirmed —
  `_run_to_resource` omits null optional members while emitting `referencedProductOrderId: null`;
  cosmetic, not a schema violation. Severity minor confirmed.
- **DEF-SO-02** (nested mass-assignment diagnostic names the container field,
  backend-developer): confirmed — `validation_error` uses `loc[0]` for `extra_forbidden`; the
  rejection is correct, the diagnostic is imprecise. Severity minor confirmed.

## Risky spots named in the review-requests (m-0350, m-0352) — checked

1. **`decomposition.py` two-phase flow / UniqueViolation path / revision diff / state gate /
   UUID validation** — verified against design §3.4 steps 1-10; the gate sits before the
   create/revision branch; the UniqueViolation → original-result path is non-retryable and
   publishes no second event; the diff match key and pre/post-PONR handling match D10.
2. **`consumer.py` dedupe claim/release + classification + batch isolation** — verified: claim
   before processing, released on transient only, permanent (incl. committed business failure,
   state-gate no-op, non-UUID orderid) acked; `ReportBatchItemFailures` with per-message
   classification; `test_batch_isolates_failures` covers the one-bad-message case.
3. **`repository.py` parameterized SQL / `fields=` never in SQL / unique key surfaced
   non-retryably** — verified (fixed literals + bound params; post-query projection; the
   `UniqueViolation` catch is outside the OCC retry).
4. **`cancellation.py` §3.3 mapping incl. the PONR-blocked row and the three-event immediate
   case** — verified; **this is where CR-SO-01 lives** (the event path's stale state read).
5. **Security (TM-SO-01/02, fail-closed Cedar, sentinel-secret, `assert_no_secrets`)** — verified
   in code and corroborated by the security suite + `review-security.md` (PASS).
6. **Contract harness `_HarnessDSQL` UNIQUE enforcement (m-0352 spot 1)** — mirrors the migration's
   `UNIQUE(product_order_id)`; rollback semantics match `_Txn` (the violation propagates out of
   `execute`, the handler rolls back).
7. **Schemathesis exclusions + per-case idempotency reset (m-0352 spot 2)** — the three excluded
   checks carry documented rationale; the per-case reset is gated on the module's moto table being
   active.
8. **Integration suite async race handling + catalog-unavailable override (m-0352 spot 3)** —
   sync legs assert the exactly-one-set invariant (not which entry won); the
   `GALAXY_SERVICE_CATALOG_API_URL` override is restored in a `finally` (m-0322 pattern).

## What was done well

- The design-to-code traceability is exceptional: every module docstring cites its design
  section/decision, and the migration tests pin the DDL against the design (unique key, 11-state
  CHECK, async-only indexes, no TTL anywhere).
- The two-phase all-or-nothing decomposition with the committed-failure semantics (400 + durable
  report + exactly one event, permanent on the async entry) is implemented exactly as designed,
  including the subtle "failed commands do not consume their key" interaction.
- Error classification (§3.6) is a small pure predicate with unit tests on both sides — the
  layered-retry discipline (AGENTS §2.4) is visibly respected (no in-path client retries).
- Test quality: tests assert observable behavior (statuses, stored state, published envelopes),
  cover the error paths (400/401/403/404/409/503, malformed bodies, traversal-shaped ids), and the
  transport tests close the real-`http.client` gap rather than only testing fakes.
- The contract harness's UNIQUE enforcement and the m-0200 caller-scoping show the team learned
  from prior changes' test-infra findings.

## Board

- CR-SO-01 → red-flag `@backend-developer` (posted; verify fix in-thread before PASS).
- CR-SO-02 → red-flag `@test-engineer` (posted).
- CR-SO-03, CR-SO-04 → red-flags `@backend-developer` (posted; minors, non-blocking).

---

```handoff
status: CHANGES_REQUESTED
change: add-service-ordering
stage: review-code
agent: code-reviewer
summary: The add-service-ordering build is a faithful, well-tested implementation of the design — all 32 spec scenarios covered, suites re-run green (unit 383, contract 69, security 57, mypy --strict clean, openspec valid), TMF630/DSQL/idempotency standards met. One major finding: the cancellation event path (propagate_cancellation) plans from a service-order state read in a separate earlier transaction and applies an unconditional UPDATE, so a concurrent state change can be silently overwritten with a disallowed transition — violating the design's explicit in-transaction reload/re-validate OCC guarantee (T-16). Fix is small (reload the order row inside apply_cancellation's transaction). Four minors and four nits listed for follow-up; DEF-SO-01/02 confirmed as recorded.
artifacts:
  - openspec/changes/add-service-ordering/factory/review-code.md
issues:
  - id: review-code-1
    severity: major
    owner: backend-developer
    detail: CR-SO-01 — services/service-ordering/src/service_ordering/cancellation.py:390-409 (propagate_cancellation) + :154/:230 (apply_cancellation): the event path applies cancellation transitions from a stale state read (loaded in a separate transaction) with an unconditional UPDATE; a concurrent state change committing in between is silently overwritten with a disallowed transition (e.g. inProgress→cancelled bypassing pendingCancellation) plus a misleading event. Violates design §2 OCC table and threat-model T-16 ("re-loaded inside the transaction … re-validated against the fresh state"). Fix: reload the service order by id inside apply_cancellation's transaction and re-derive state (optionally conditional UPDATE + zero-row = conflict); add a race unit test.
  - id: review-code-2
    severity: minor
    owner: test-engineer
    detail: CR-SO-02 — services/service-ordering/tests/test_clients_transport.py:20 fails ruff check (I001) and ruff format --check under the per-service convention (the only failures in the service; product-ordering is clean). Auto-fixable.
  - id: review-code-3
    severity: minor
    owner: backend-developer
    detail: CR-SO-03 — services/service-ordering/src/service_ordering/decomposition.py:136-154 (_bounded_sites) silently drops malformed place entries, under-decomposing without any error or log; log a warning or reject with a TMF 400 naming the entry.
  - id: review-code-4
    severity: minor
    owner: backend-developer
    detail: CR-SO-04 — services/service-ordering/src/service_ordering/orders.py:405-412 loads collection items with an N+1 query pattern (up to 1000 queries/page); design accepts it at showcase volumes, but a batched = ANY(%s) child load would remove it. Follow-up.
questions: []
next: factory
```

---

# Re-review (cycle 2): add-service-ordering

Reviewer: code-reviewer · Date: 2026-12-07 · Branch `change/add-service-ordering` @ `54560aa`
Scope: the review-cycle-1 fix commits only — `ddc5fa0` (CR-SO-01, CR-SO-03, DEF-SO-02),
`5b142ee` (CR-SO-02, spot-check), `d1f8b15` (DEF-SO-01, spot-check) — plus what they touch.
Board: `threads --open --to code-reviewer` — none open at start; the developers' fix answers
(m-0363/m-0364/m-0365) and review-request m-0366 read; all three risky spots named in m-0366
checked (below).

## Verdict

**PASS** — CR-SO-01 (major) is genuinely fixed and proven by the new race tests; CR-SO-03 and
DEF-SO-02 are fixed; CR-SO-02 (test-engineer) and DEF-SO-01 (technical-designer) spot-checked
green; CR-SO-04 remains a design-accepted follow-up as recorded. No new findings.

## CR-SO-01 (major) — verified fixed (commit `ddc5fa0`)

Every element of the suggested fix is present and correct:

- **In-transaction reload:** `apply_cancellation` now takes `order_id` and re-loads the service
  order row **inside the caller's transaction** (`cancellation.py:166`), deriving `state` from
  the fresh row (`:169`). No pre-loaded dict crosses a transaction boundary any more.
- **Conditional UPDATE:** `repository.update_service_order_state` gained `expected_state`
  (`repository.py:671-693`) using `_UPDATE_ORDER_STATE_IF_STATE`
  (`UPDATE … SET state = %s … WHERE id = %s AND state = %s`); `apply_cancellation` calls it with
  the freshly re-loaded state and raises `STATE_CONFLICT` on zero rows so the transaction rolls
  back (`cancellation.py:245-254`). The cancellation record insert and the outbox rows are
  inside the same transaction, so the rollback leaves nothing behind.
- **Event path is a clean no-op:** `propagate_cancellation` passes **only ids** to the apply
  transactions (`cancellation.py:426-428`) and catches `TmfApiError` with
  `kind is TmfErrorKind.STATE_CONFLICT` as a logged no-op; **any other** `TmfApiError` still
  propagates (fail loud, `:455`). The direct command keeps its in-transaction load for the 404
  (`:322-327`) and maps the conflict to a clean 409 through the standard error mapping.
- **Race tests prove the guarantee** (`test_cancellation.py`, three new tests):
  1. a concurrent `acknowledged → inProgress` commit between the load and the apply makes the
     apply re-plan from the **fresh** state → `pendingCancellation` (never the disallowed
     `inProgress → cancelled` immediate-cancel), exactly one state-change event;
  2. a concurrent commit to a **final** state → skipped: stored state untouched, no events, no
     cancellation record;
  3. a state change between the in-transaction reload and the UPDATE (zero-row conditional
     match) → conflict → rollback: stored state untouched, no cancellation record, no events.
  The FakeDSQL seam genuinely exercises the zero-row path: `_update` parses SET params first
  (`state = %s`; `updated_at = now()` is a literal) so the WHERE params are
  `(order_id, expected_state)`, and `rowcount = len(live)` is the WHERE-matched count
  (`fakedb.py:255-296`) — the parameter order and rowcount semantics are correct, not just
  plausible.
- The docstrings and the design §2 OCC table / threat-model T-16 text now match the code.

## CR-SO-03 (minor) — verified fixed (commit `ddc5fa0`)

`_bounded_sites` (`decomposition.py:136-176`) logs a warning naming the product order id for
every dropped malformed place entry (non-object entry, or missing/empty/non-string `id`, each
with its index) and for a present-but-non-list place; an absent (`None`) place stays silent,
which is legitimate. Two unit tests assert the warnings name the order and the count matches
the dropped entries.

## DEF-SO-02 (minor) — verified fixed (commit `ddc5fa0`)

`orders.validation_error` now joins the **full loc path** for nested `extra_forbidden` keys
(`orders.py:464-475`, e.g. `serviceOrder.state`); the new test asserts the nested offender path
appears in the message.

## Spot-checks (not my findings)

- **CR-SO-02** (test-engineer, `5b142ee`): diff is formatting/import-order only; I re-ran
  `uv run ruff check .` and `uv run ruff format --check .` in `services/service-ordering` —
  clean across all 33 files. Resolved on the board.
- **DEF-SO-01** (technical-designer, `d1f8b15`): contract examples now omit absent optional
  members (matching the handler's omit-absent behavior) while keeping
  `referencedProductOrderId: null`; descriptions aligned; `npx openspec validate --strict`
  valid and the Schemathesis suite passes against the updated contract.
- **CR-SO-04** (minor, follow-up): left untouched per the factory handoff — design-accepted at
  showcase volumes; remains a recommended follow-up for change 9's projections work. Thread
  resolved as answered/follow-up.

## Gates re-run by me on this worktree

| Gate | Result |
|---|---|
| Unit suite (`services/service-ordering`) | **389 passed** |
| Contract (Schemathesis, `tests/contract/test_service_ordering_contract.py`) | **69 passed** |
| Security (`tests/security/test_service_ordering_security.py`) | **57 passed** |
| `mypy --strict src` | clean (15 files) |
| `ruff check .` + `ruff format --check .` (per-service) | clean (33 files) |
| `npx openspec validate add-service-ordering --strict` | valid |

## Board

- m-0356 (CR-SO-01) — verified in-thread (m-0367), **resolved**.
- m-0357 (CR-SO-02, spot-check) — verified in-thread (m-0371), **resolved**.
- m-0358 (CR-SO-03) — verified in-thread (m-0368), **resolved**.
- m-0359 (CR-SO-04) — answered as design-accepted follow-up (m-0369), **resolved**.
- m-0366 (review-request) — answered with the risky-spot verification (m-0370).
- `threads --open --to code-reviewer` — none open after this review.

---

```handoff
status: PASS
change: add-service-ordering
stage: review-code
agent: code-reviewer
summary: Re-review (cycle 2) of the review-cycle-1 fixes: CR-SO-01 (major, stale-state cancellation event path) is genuinely fixed in ddc5fa0 — apply_cancellation re-loads the service order inside the caller's transaction, derives state from the fresh row, uses a conditional UPDATE (WHERE id AND state) with zero-row -> STATE_CONFLICT rollback, and propagate_cancellation passes only ids and catches the conflict as a clean logged no-op; the three new race tests prove a concurrent state change is re-planned, no-oped or rolled back, never overwritten with a disallowed transition. CR-SO-03 (dropped malformed place entries now logged) and DEF-SO-02 (nested extra keys named by full loc path) are fixed; CR-SO-02 and DEF-SO-01 spot-checked green; CR-SO-04 remains a design-accepted follow-up. All gates re-run by me: unit 389, contract 69, security 57, mypy --strict, ruff, openspec --strict — all green. No new findings; all board threads verified and resolved.
artifacts:
  - openspec/changes/add-service-ordering/factory/review-code.md
issues: []
questions: []
next: factory
```

---

# Re-review addendum — post-review product-code fixes (cycle 3)

Reviewed after the cycle-2 PASS above: two product-code commits landed post-gate.
Scope limited to these commits and what they touch; cycle-2-reviewed changes not re-litigated.

## d657c52 — `fix(service-ordering): read place[].code for decomposition sites (m-0437)`

**Verdict: correct, no findings.**

- Implements factory arbitration m-0440 exactly: `_bounded_sites` (services/service-ordering/src/service_ordering/decomposition.py:171-190) now reads `place[].code` as the canonical site id, with a non-empty string `id` kept as a robustness fallback and `code` winning when both are present. Verified against contracts/openapi/product-ordering.yaml — `Place` entries are TMF622 v5 `GeographicSite` carrying `code` (examples at :288, :384); the product-ordering contract and CPQ simulator are unchanged, as arbitrated.
- The bounded-sites / malformed-entry handling is intact: non-list `place`, non-object entries and entries with neither `code` nor `id` are still dropped, each with a warning naming the product order (CR-SO-03 preserved; the drop message now names both fields).
- Regression tests are behavioral, not implementation-coupled: `test_cpq_shaped_order_place_code_fans_out_per_site` proves a CPQ-shaped 3-site order (code, no id) fans out to 3 per-site CFS + 1 per-item RFS and that the catalog receives the codes as site ids (new `FakeServiceCatalogClient.site_calls` recording); `test_bounded_sites_reads_code_canonically_with_id_fallback` covers code-wins / id-fallback / drop-with-warning in one unit test.
- Gates re-run by me on this worktree: service-ordering unit **391 passed** (was 389, +2 as claimed); `ruff check` and `mypy --strict src` clean.

## 73fd545 — `fix(cpq-simulator): async channel used an empty correlation id`

**Verdict: correct, no findings.**

- Root cause confirmed: the async channel read `request.headers.get("x-correlation-id", "")` — an absent header yielded `""`, and SQS rejects an empty String message-attribute value (`InvalidParameterValue`) at target_client.py:231-234. The fix (simulators/cpq/src/cpq_simulator/router.py:730-743) uses `get_correlation()` — the context `tmf_handler` activates via `use_correlation` before dispatch (packages/py-common/src/galaxy_common/handler.py:238-240), already validated by `resolve_correlation_id` (TM-02/TM-03) or freshly generated — so the channel now carries the SAME id the request logs carry, never empty.
- The `new_correlation_id()` fallback is sound (non-empty UUID; only reachable if no context is active, which cannot happen through `tmf_handler`). Both call sites (async and sync channels) use it.
- No empty-value path remains: I grepped the whole repo for raw `x-correlation-id` header reads with empty defaults — the only other hit (services/product-catalog/src/product_catalog/router.py:134) is the TM-03 length-bound check, not an attribute value. No secrets in the change (correlation ids only).
- Gates re-run by me: cpq-simulator unit **209 passed**; `ruff check` and `mypy --strict src` clean. Cloud suite 22/22 and demo legs 2+7 verified by the factory per the handoff (not re-run here — real-AWS).

## Board

- `threads --open --to code-reviewer` — none open.
- m-0437 (red-flag) / m-0440 (arbitration) / m-0441 (backend-developer answer) — the answer cites d657c52 and matches what I verified; no finding threads to open.

## Final verdict

**PASS.** No new findings. The change's code carries a clean review verdict; the only open items are the design-accepted follow-ups already recorded (CR-SO-04).

```handoff
status: PASS
change: add-service-ordering
stage: review-code
agent: code-reviewer
summary: Re-review of the two post-review product fixes: d657c52 correctly implements arbitration m-0440 (place[].code canonical, id fallback, CR-SO-03 drop-logging intact, behavioral regression tests) and 73fd545 correctly fixes the empty-correlation-id async-channel defect via the active correlation context with a sound non-empty fallback; no empty-value path remains anywhere and no secrets are involved. Gates re-run by me: service-ordering unit 391, cpq-simulator unit 209, ruff and mypy --strict clean on both. No findings; no open board threads addressed to me.
artifacts:
  - openspec/changes/add-service-ordering/factory/review-code.md
issues: []
questions: []
next: factory
```
