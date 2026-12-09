# Code review: add-inventory-sync

Verdict: **PASS** (re-review, cycle 2 — all six cycle-1 findings verified fixed; see § Re-review verification at the end)
Reviewer: code-reviewer · Date: 2026-12-07 · Branch `change/add-inventory-sync` · HEAD `48369f1` (cycle 1) → `52c4ac5` (cycle 2)
Board: findings m-0349…m-0354 (one message per finding, `@backend-developer:`); review-request m-0346 answered in-thread (m-0355). Fix-batch review-request m-0364 answered; all six finding threads verified and resolved in-thread.

---

## Summary

The add-inventory-sync implementation is a high-quality delivery: the dual-entry
idempotent accept (sync REST + SQS, one handler, `UNIQUE(idempotency_key)` as the
cross-entry guard), the guarded-transition state machine with the single
reconciliation deadline (`confirm_by`), the projection-updated-only-after-confirmation
transaction, the §3.5 error classification, the TM-IS-02 divergence recording, the
HMAC callback receiver with the split-secret topology (TM-IS-01/04), the TMF630
conventions (id/href/@type, paging + totals headers, `fields=` allow-lists, closed
payloads, TMF `Error` bodies), the DSQL rules (parameterized SQL only, `text`+CHECK
enums, `CREATE INDEX ASYNC`, no jsonb filtering, outbox in the same transaction),
the simulator's deterministic scenarios and url_guard, and the two CDK stacks with
documented cdk-nag suppressions — all match the design and the spec deltas closely.
All local suites re-run green on this review (below).

One **major** finding blocks the verdict, and it is in the seam code itself (which
the handoff explicitly allowed noting): `HttpHubSeam` never sends the M2M bearer
that ADR-0016 (Accepted) and the delivered hub's `/invoke`//poll gate require. The
known stub-seam deploy dependency (TEST-IS-5 / m-0345) is **not** re-litigated —
this is a distinct defect that would break the task-10.3 flip even after the hub
lands.

## What was checked

- **Inputs:** proposal.md, design.md (HLD + LLD), tasks.md, both spec deltas,
  factory/test-report.md, factory/threat-model.md, `contracts/openapi/inventory-sync.yaml`,
  `contracts/openapi/simulators/inventory.yaml`, `contracts/asyncapi/inventory-sync.yaml`.
- **Code:** all of `services/inventory-sync/src/inventory_sync/` (17 modules + 15
  migrations + 2 outbox files), all of `simulators/inventory/src/inventory_simulator/`,
  `infra/lib/inventory-sync-stack.ts`, `infra/lib/inventory-simulator-stack.ts`,
  and the additive entries (`bin/galaxy.ts` wiring, ComponentIdentities registry
  entry, Identity Cedar-schema actions, EventHub `GALAXY_OUTBOX_TABLES`).
- **Skills applied:** `galaxy-tmf-apis` (TMF630 conventions, TMF637/638/639 shapes),
  `galaxy-dsql` (rules 1–10, outbox, migrations).
- **Board:** open threads read before starting; m-0346 (review-request) answered
  in-thread; m-0347 (the seam author's answer on m-0345) read and taken into account.

## Suites re-run (this review, green)

| Suite | Command | Result |
|---|---|---|
| inventory-sync unit | `uv run pytest services/inventory-sync/tests -q` | 219 passed |
| inventory-simulator unit | `uv run pytest simulators/inventory/tests -q` | 84 passed |
| inventory-sync contract | `uv run --with schemathesis pytest tests/contract/test_inventory_sync_contract.py -q` | 51 passed |
| inventory-simulator contract | `uv run --with schemathesis pytest tests/contract/test_inventory_simulator_contract.py -q` | 39 passed |
| TMF637/638/639 conformance | `uv run --with jsonschema pytest tests/contract/test_inventory_tmf_conformance.py -q` | 19 passed |
| security (both files) | `uv run pytest tests/security/test_inventory_sync_security.py tests/security/test_inventory_simulator_security.py -q` | 77 passed |
| lint | `uv run ruff check` (all changed/new test + src paths) | clean |

`mypy --strict src` per workspace reports `import-untyped` errors for `pydantic`/`boto3`
— **pre-existing and identical on the delivered product-ordering service** (same
`Class cannot subclass "BaseModel"` pattern); it is a tooling/environment artifact,
not introduced by this change. Recorded, not a finding.

## Findings

### REV-IS-1 — major — `HttpHubSeam` never sends the M2M bearer (board m-0349)

- **File:** `services/inventory-sync/src/inventory_sync/deps.py:113`,
  `services/inventory-sync/src/inventory_sync/hub_adapter.py:121-123`
- **Problem:** `deps.get_hub_seam()` builds `HttpHubSeam(base_url=...)` with **no**
  `token_provider`, and `_post` adds an `Authorization` header only when a token
  provider was passed. The seam therefore never authenticates.
- **Why it matters:** ADR-0016 (Accepted, `change/add-integration-hub`) fixes the
  contract as `POST {GALAXY_HUB_URL}/invoke` and `/poll` **"(M2M bearer)"**, and the
  delivered hub router requires "M2M bearer + `hub_caller` gate" on both seam routes
  (401 without a token; 403 `CallerNotRegistered` when unregistered). Design §11
  trust boundary 4: "Lambda → integration-hub (M2M token)". The ADR even describes
  the adapter as posting "with an M2M bearer" — the code does not. When the seam
  flips to `http` (task 10.3, the m-0345 resolution), **every** invoke/poll gets a
  401, which `_post` maps to `failed(retryable)` → 3 attempts → fallout for every
  instruction. This is distinct from the known stub-seam deploy dependency
  (TEST-IS-5, not re-litigated): it is a defect in the seam code that survives the
  flip.
- **Suggested fix:** wire `token_provider=m2m.m2m_token_provider()` in
  `deps.get_hub_seam()` — all three functions (API, consumer, sweeper) already carry
  `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT` and the `m2m-client-secret`
  `GetSecretValue` scope. Add a unit test asserting the `Authorization` header on
  the invoke/poll requests.
- **Owner:** backend-developer

### REV-IS-2 — minor — state-change events built from the stale pre-transition row (board m-0350)

- **File:** `services/inventory-sync/src/inventory_sync/dispatch.py:293-298`,
  `services/inventory-sync/src/inventory_sync/updates.py:379-384`
- **Problem:** the `accepted → sent` event is written from the in-hand
  (pre-transition) `update` dict: the body carries `attempts=0` (the row is now 1)
  and omits `externalRef` (the row now has it) — design §8's event body includes
  both. Same class in `_retry_core`: the `failed → sent` event carries the
  pre-reset attempt count while the DB resets `attempts` to 0. The `state` field
  itself is correct (passed explicitly).
- **Why it matters:** event consumers (future orchestration, Studio cockpit) see
  instruction facts that do not match the committed row.
- **Suggested fix:** reload the row inside the transaction after the guarded update
  (or merge the new field values into the spec input) before
  `write_state_change_event`.
- **Owner:** backend-developer

### REV-IS-3 — minor — the inline sync-completed path drops `ConnectorResult.external_ref` (board m-0351)

- **File:** `services/inventory-sync/src/inventory_sync/dispatch.py:249-260`,
  `services/inventory-sync/src/inventory_sync/events.py:140`
- **Problem:** on the inline `completed` path, `result.external_ref` is used only as
  the `confirmation_id` fallback and never persisted (`confirm_from_accepted` does
  not set `external_ref`), so the instruction keeps `external_ref` NULL and
  `confirmation_specs` falls back to the projection entry id for the state-change
  body's `id` — while design §8 says that id is "the SoT's inventory item id (the
  external reference)". The callback/poll paths are correct.
- **Why it matters:** sync-confirmed instructions cannot be polled/correlated by SoT
  ref, and their `Product/Service/ResourceStateChangeEvent` carries a
  Galaxy-internal id instead of the SoT item id.
- **Suggested fix:** persist `result.external_ref` on the instruction in the
  confirmation transaction (add `external_ref` to the confirm UPDATE, or stamp it
  before `apply_confirmation`).
- **Owner:** backend-developer

### REV-IS-4 — minor — timeout budgets leave no headroom (board m-0352)

- **File:** `services/inventory-sync/src/inventory_sync/hub_adapter.py:131`,
  `infra/lib/inventory-sync-stack.ts:281`
- **Problem:** `HttpHubSeam._post` hardcodes `urlopen(timeout=30)` and the API
  function's Lambda timeout is 30 s. The inline dispatch runs synchronously in the
  same invocation after the accept transaction + publish, so a hub that hangs for
  its full 30 s consumes the entire function budget: the caller gets a gateway 502
  even though the instruction committed (the idempotent retry recovers — bounded,
  but the design's NFR says the dispatch "never gates the 201"). Same shape on the
  consumer: 60 s function timeout vs batch 10 × 30 s worst case (a timed-out batch
  redelivers everything; the UNIQUE guard makes it safe, just wasteful).
- **Suggested fix:** make the seam read timeout configurable (env, e.g.
  `GALAXY_HUB_TIMEOUT_S`) and default it below the function timeout (10–15 s), or
  raise the function timeouts; document the budget.
- **Owner:** backend-developer

### REV-IS-5 — nit — stale "alias live" docstring in the sweeper (board m-0353)

- **File:** `services/inventory-sync/src/inventory_sync/sweeper.py:3-5`
- **Problem:** the delivered truth is "invoking the sweeper function by its
  function ARN directly — no alias" (design §7, board m-0330,
  `inventory-sync-stack.ts:536-546`), but the module docstring still reads
  "invoking the sweeper Lambda (qualified ARN, alias `live`)". Stale docstring only
  — the code and stack are correct.
- **Owner:** backend-developer

### REV-IS-6 — nit — simulator apply path passes the raw inbound correlation header (board m-0354)

- **File:** `simulators/inventory/src/inventory_simulator/router.py:253`
- **Problem:** `_apply_core` passes `request.headers.get("x-correlation-id", "")` —
  the raw inbound header — into `apply_update`, while the `tmf_handler` factory
  already resolved and validated the correlation id for the request
  (`resolve_correlation_id` substitutes malformed values, never echoes raw). Same
  class as the CPQ finding m-0217 (minor, non-blocking); the surface is API-key
  gated, so impact is negligible — consistency/hygiene.
- **Suggested fix:** use the validated correlation from the request scope
  (`galaxy_common.observability.get_correlation`), as m-0217's suggested fix does.
- **Owner:** backend-developer

## Already-routed items (not re-raised)

- **TEST-IS-1…4** (minor contract-hygiene/robustness) — recorded with owners in
  `factory/test-report.md`; stay as routed follow-ups.
- **TEST-IS-5 / m-0345** (the deployed stack's `GALAXY_HUB_SEAM='stub'` vs
  `get_hub_seam()` raising) — known deploy-time dependency, resolved by m-0347
  (the seam author's answer: flip to `http` at task 10.3 once the hub deploys).
  **Not re-litigated.** REV-IS-1 above is the separate, code-level defect that
  would still break the flip.
- The contract-suite check exclusions are scoped and justified (per-operation where
  needed, each citing its defect id) — verified per the review-request m-0346.

## What was done well

- The guarded-transition design is executed cleanly everywhere: every state change
  is one atomic `UPDATE … WHERE id = %s AND state = <expected>`, and the lost-race
  outcomes (no-op / 409 / divergence recording) are exactly as designed — including
  the TM-IS-02 cancel-vs-dispatch race, which is recorded (log + metric + fallout)
  rather than silently dropped.
- The cross-entry idempotency story (D3) is coherent end to end: gateway fast path
  on the sync entry, `UNIQUE(idempotency_key)` as the complete cross-entry guard,
  the required `Idempotency-Key` message attribute on the async entry, and the
  unique-violation path returning the original 201-shaped result with the outbox
  row rolled back with the transaction.
- DSQL discipline is exemplary: fixed statement literals with bound parameters
  everywhere, `fields=` as a post-query projection that never reaches SQL text,
  `text`+CHECK enums, `CREATE INDEX ASYNC`, the `''` site sentinel keeping the
  unique grain total, and the outbox DDL proven at parity with py-common.
- The secret topology (TM-IS-01/04) is implemented and continuously asserted: the
  receiver secret is read only by the API function, the simulator's role reads only
  its API key + the registry-entry callback secret, and the jest stack tests pin
  the split.
- The simulator's determinism (seeded-RNG derivation, deterministic item ids,
  IDEM-record-before-sleep) and the url_guard (config-write + send-time, fail
  closed, no redirects) follow the CPQ precedent faithfully.
- The CDK stacks are thorough: least-privilege per function, scoped cross-stack
  grants, documented cdk-nag suppressions with written reasons, and the additive
  platform entries (ComponentIdentities, Cedar schema, outbox registry) are all in
  place.

## Verdict rationale

One **major** finding (REV-IS-1) exists in delivered code: the hub seam cannot
authenticate to the hub that ADR-0016 fixes as the contract, so the task-10.3 flip
would fail every dispatch. Per the verdict rules (any major → CHANGES_REQUESTED),
the verdict is **CHANGES_REQUESTED** with REV-IS-1 as the blocking issue owned by
backend-developer; REV-IS-2…4 (minor) and REV-IS-5…6 (nit) are listed for
follow-up in the same pass. All six findings are posted to the board
(m-0349…m-0354) and stay open until the fixes are verified in-thread.

```handoff
status: CHANGES_REQUESTED
change: add-inventory-sync
stage: review-code
agent: code-reviewer
summary: The add-inventory-sync implementation closely matches its specs, design and AGENTS.md standards — dual-entry idempotent accept, guarded transitions, projection-after-confirmation, TMF630 conventions, DSQL discipline, the split-secret callback topology and the deterministic simulator are all well executed, and every local suite re-runs green (219+84 unit, 90 contract, 19 conformance, 77 security). One major finding blocks: HttpHubSeam never sends the M2M bearer that ADR-0016 and the hub's /invoke//poll gate require, so the task-10.3 seam flip would 401 every dispatch (distinct from the known stub-seam deploy dependency, which was not re-litigated). Three minors (stale event bodies, dropped external_ref on the inline-completed path, timeout budgets) and two nits follow in the same pass. All findings are posted to the board and owned by backend-developer.
artifacts:
  - openspec/changes/add-inventory-sync/factory/review-code.md
issues:
  - id: review-code-1
    severity: major
    owner: backend-developer
    detail: REV-IS-1 (board m-0349) — deps.get_hub_seam() builds HttpHubSeam without a token_provider, so the seam never sends the M2M bearer ADR-0016 and the hub's /invoke//poll gate require; the task-10.3 flip would 401 every dispatch. Wire token_provider=m2m.m2m_token_provider() and add a header-assertion test.
  - id: review-code-2
    severity: minor
    owner: backend-developer
    detail: REV-IS-2 (board m-0350) — sent/retry state-change events are built from the stale pre-transition row (externalRef omitted, attempts pre-increment/pre-reset); reload or merge before write_state_change_event.
  - id: review-code-3
    severity: minor
    owner: backend-developer
    detail: REV-IS-3 (board m-0351) — the inline sync-completed path drops ConnectorResult.external_ref; the instruction keeps external_ref NULL and the state-change event's id falls back to the projection entry id instead of the SoT item id.
  - id: review-code-4
    severity: minor
    owner: backend-developer
    detail: REV-IS-4 (board m-0352) — the seam's hardcoded 30 s urlopen timeout equals the API function's 30 s timeout (and the consumer's 60 s vs batch 10 × 30 s), leaving no headroom; make it configurable and below the function timeout.
  - id: review-code-5
    severity: nit
    owner: backend-developer
    detail: REV-IS-5 (board m-0353) — sweeper.py docstring still says "qualified ARN, alias live", contradicting design §7 / m-0330 / the stack.
  - id: review-code-6
    severity: nit
    owner: backend-developer
    detail: REV-IS-6 (board m-0354) — the simulator apply path passes the raw inbound x-correlation-id header (same class as m-0217); use the validated correlation from the request scope.
next: factory
```

---

## Re-review verification (cycle 2, 2026-12-07, HEAD `52c4ac5`)

Scope: the review-cycle-1 fix batch only (commits 8330996, fc82a02, ee4b102,
d0e81ba, 159e65f, 75d0f8d + style 13198d9) plus what it touches, per the
re-review rules. Inputs read first: board threads m-0349…m-0354 (all answered
by backend-developer in m-0357…m-0362), the fix-batch review-request m-0364
(its four named risky spots all covered below), and the test-engineer's
regression answer m-0369.

### Per-finding verification

| Finding | Fix commit | Verified in shipped code | Verdict |
|---|---|---|---|
| REV-IS-1 (major) — seam never sent the M2M bearer | 8330996 | `deps.get_hub_seam()` now builds `HttpHubSeam(base_url=…, token_provider=m2m.m2m_token_provider())` (deps.py:113-120). Header-assertion tests: `test_http_seam_sends_m2m_bearer_on_invoke_and_poll` (asserts `Authorization: Bearer` on BOTH /invoke and /poll requests), `test_http_seam_without_token_provider_sends_no_bearer`, `test_deps_get_hub_seam_wires_m2m_token_provider` (the deps wiring leg, via `m2m._get_token`). | **FIXED** |
| REV-IS-2 (minor) — stale pre-transition event bodies | fc82a02 | Both sites reload the committed row inside the transaction after the guarded update before `write_state_change_event`: `dispatch.apply_dispatch_result` (accepted→sent, `committed = repository.load_update(conn, update_id) or update`) and `updates._retry_core` (failed→sent). Tests assert the committed facts in the event bodies: sent event `attempts=1` + `externalRef=inv-1` (test_dispatch), retry sent event `attempts=0` (test_updates). | **FIXED** |
| REV-IS-3 (minor) — inline-completed path dropped `external_ref` | ee4b102 | `apply_confirmation` takes `external_ref`; the guarded confirm UPDATE stamps it via new fixed statement literals `_CONFIRM_FROM_ACCEPTED_WITH_REF` / `_CONFIRM_FROM_SENT_WITH_REF` (parameterized, guard clauses unchanged — checked parameter order against the placeholders). `callback.apply_confirmation` merges the ref into the event input only when the in-hand row lacks it, so the callback/poll paths (which call `apply_confirmation` without `external_ref` — verified at callback.py:367 and sweeper.py:87) are unchanged. `events.py:140` keeps its projection-id fallback but the merge means the inline path never reaches it. Tests: `test_completed_outcome_confirms_inline` asserts the persisted `external_ref`, the `ProductStateChangeEvent` id == `inv-1` and the instruction event's `externalRef`; `test_operator_retries_a_failed_update` covers the retry-of-a-never-established leg. | **FIXED** |
| REV-IS-4 (minor) — timeout budgets left no headroom | d0e81ba | Seam read timeout is now configurable (`GALAXY_HUB_TIMEOUT_S`) with `DEFAULT_HUB_TIMEOUT_S = 10.0`, documented at the constant with the full budget (API 30 s inline; consumer 60 s vs batch 10, redelivery-safe via the UNIQUE guard). Malformed env raises `RuntimeError` at construction. Tests: default-below-30 assertion, env override (7.5), invalid-env raise. No infra change needed — the default applies as-is. | **FIXED** |
| REV-IS-5 (nit) — stale "alias live" sweeper docstring | 159e65f | Docstring now reads "by its function ARN directly — no alias (design §7; board m-0330)". Docstring-only, as scoped. | **FIXED** |
| REV-IS-6 (nit) — simulator apply path echoed the raw correlation header | 75d0f8d | `_apply_core` uses `get_correlation()` from the request scope (the id the `tmf_handler` factory resolved and validated — `handler.py:235-239` confirms the factory wraps the handler in `use_correlation`), falling back to `""` only when no context exists. Regression tests: malformed header substituted, valid header passed through (`test_data_endpoints.py:203,221`). | **FIXED** |

### Suites re-run (this re-review, green)

| Suite | Command | Result |
|---|---|---|
| inventory-sync unit | `uv run pytest services/inventory-sync/tests -q` | 225 passed |
| inventory-simulator unit | `uv run pytest simulators/inventory/tests -q` | 86 passed |
| contract (both) | `uv run --with schemathesis pytest tests/contract/test_inventory_sync_contract.py tests/contract/test_inventory_simulator_contract.py -q` | 90 passed |
| TMF637/638/639 conformance | `uv run --with jsonschema pytest tests/contract/test_inventory_tmf_conformance.py -q` | 19 passed |
| security (both files) | `uv run pytest tests/security/test_inventory_sync_security.py tests/security/test_inventory_simulator_security.py -q` | 77 passed |
| lint + format | `uv run ruff check` / `ruff format --check` (both workspaces) | clean |

The 2 red security tests named in m-0364 were the pre-existing `Fn::Join`
helper defect (m-0363), fixed by test-engineer in 46e0412 — the suite is now
fully green here, confirming that.

### Verdict

All six cycle-1 findings are genuinely fixed in the shipped code, each with a
behavior-asserting regression test; the fix batch introduces no new findings
(the new SQL literals are fixed statements with bound parameters, the
in-transaction reloads keep transactions small, and the timeout default is
below every calling function's budget). No blocker or major remains.

**Verdict: PASS.** All six board threads (m-0349…m-0354) verified and resolved
in-thread; review-request m-0364 answered.

```handoff
status: PASS
change: add-inventory-sync
stage: review-code
agent: code-reviewer
summary: Re-review of the review-cycle-1 fix batch: all six findings (REV-IS-1 major, REV-IS-2/3/4 minor, REV-IS-5/6 nit) are genuinely fixed in the shipped code — the hub seam now wires the M2M bearer with header-assertion tests on both seam routes, sent/retry events are built from the committed row, the inline-completed path persists the SoT external_ref with the event id carrying the SoT item id, the seam read timeout is configurable with a 10 s default below the function budget, the sweeper docstring is corrected, and the simulator apply path uses the validated correlation id. All local suites re-run green (225+86 unit, 90 contract, 19 conformance, 77 security, ruff clean). No new findings in the fix batch.
artifacts:
  - openspec/changes/add-inventory-sync/factory/review-code.md
issues: []
next: factory
```

---

## Re-review addendum — commit 649a700 (simulator idempotency fix)

Reviewed the single post-review product commit (2026-12-08, code-reviewer).

**Scope:** `simulators/inventory/src/inventory_simulator/apply.py` (reject path
no longer writes the IDEM record) + 2 pinning tests in `tests/test_apply.py`
plus one assertion added to the existing reject test.

**Checks:**
1. **Correctness:** confirmed in the shipped code — IDEM records are written
   only on the four 2xx arms (late-confirm 202, timeout 201, happy-path
   callback 202, sync 201). The reject 409, injected-failure 503 and parse 400
   paths all skip the record, so a same-key retry re-processes. The rationale
   holds: a rejected update was never applied, so "applied exactly once" does
   not bind it; the operator-retry scenario requires the re-attempt.
2. **No regression to the guarantee:** the duplicate-submission path (line 218)
   is untouched; a duplicate SUCCESSFUL submission still returns the original
   cached result and applies nothing.
3. **Tests pin both directions:** `test_reject_409_not_cached_so_operator_retry_reprocesses`
   (409 not cached → same-key retry after the condition clears returns 201,
   one item, retry now cached) and `test_success_2xx_is_cached_under_the_idempotency_key`
   (201 cached → duplicate returns identical body, one item). Both assert
   behavior, not implementation.
4. **Security:** the IDEM record stores only the TMF status/body; no secrets,
   no key material. No new attack surface.

**Verification:** simulator suite re-run locally — 88 passed (matches the
handoff); `test_apply.py` alone 16 passed.

**Verdict: PASS** (unchanged). No findings; no board threads open against
code-reviewer.

```handoff
status: PASS
change: add-inventory-sync
stage: review-code
agent: code-reviewer
summary: Re-reviewed commit 649a700 (inventory-simulator idempotency fix): only 2xx successes are cached under the idempotency key; the reject 409 (and the pre-existing 503/400 skips) are not cached, so a same-key retry re-processes while a duplicate successful submission still returns the original applied-once result. The two new tests genuinely pin both directions; simulator suite 88 green locally. No findings, no open threads.
artifacts:
  - openspec/changes/add-inventory-sync/factory/review-code.md
issues: []
next: factory
```
