# Code review: add-party-account

Verdict: **PASS** (minors and nits listed for follow-up; no blocker/major findings)

Reviewer: code-reviewer · Date: 2026-12-07 · Scope: commits d7206d6..f6efa6d on
`change/add-party-account` (build groups 1–7, contract-gate fixes e837e54, spec
reword a850f32, test re-run 2f5c069).

---

## 1. Summary

The change delivers the `party-account` component (TMF629/632/666 read-only
reference resources, order party-context resolution, interaction recording,
scheduled + on-demand projection sync, PM visibility scoping, TMF632 party-role
events) and the party simulator, per the proposal, design and contracts. The
implementation is **correct against the specs and design**, follows the
TMF630 conventions (§8.1), the idempotency posture (§8.2 — principal-scoped
keys, queue-path dedupe per the reworded spec and the m-0336 arbitration), the
DSQL rules (§8.4 — parameterized SQL, typed filter columns, no jsonb filtering,
OCC retry, the transaction-boundary upsert-race retry, outbox in the same
transaction) and the code standards (§8.5 — `mypy --strict` clean, thin
handlers, no `print`, Pydantic at boundaries, the `without_none` omit-absent
convention). Contract-first conformance holds: the bundled migration SQL is
byte-identical to the sources (verified with `cmp`), the outbox DDL is derived
statement-for-statement from py-common `OUTBOX_DDL` (parity test), the
asyncapi references the event-hub envelope rather than redefining it, and
`npx openspec validate add-party-account --strict` passes.

I re-ran every suite on HEAD (f6efa6d): party-account unit **166 passed**,
party simulator unit **38 passed**, contract (Schemathesis) **59/59**, security
**24 passed + 1 skipped** (cedarpy absent; 25/25 with `--with cedarpy`),
`ruff check` + `ruff format --check` + `mypy --strict src` clean on both
packages. These match the test report exactly. The four cycle-1 defects
(test-1..4) are genuinely fixed and the fixes are pinned by tests, not
papered over. The two review-requests addressed to me (m-0331 build, m-0342
test re-run) are answered in-thread on the board.

The findings below are all **minor or nit** — none blocks the stage. They are
posted to the board addressed to their owners as non-blocking follow-ups (the
m-0217 precedent: PASS with minors listed).

---

## 2. What was done well

- **The sync routine is a genuinely clean failure-isolation design**: pull all
  three listings before any upsert, one transaction per batch, the party-role
  batch writes its outbox rows in the same transaction, publish after commit
  with failure absorbed (the sweeper recovers), and the sync-run ledger records
  `failed` + reason without touching a projection row. The test-4 fix
  (transaction-boundary retry instead of same-transaction conversion) is the
  *correct* call for real DSQL — the code docstring explains why the naive
  conversion cannot work, and the party-role work function now returns its
  outbox rows so an aborted attempt can never double-publish.
- **The authorization posture is layered correctly and matches the threat
  model**: collection decision once + PM row-filter pushed into SQL on typed
  columns (ICA-09); per-item decision for direct items and
  `resolveReferenceByExternalId` (TM-PA-01); `resolvePartyContext` row-filtered
  for User principals with out-of-scope reported `notFound` indistinguishable
  from unknown (TM-PA-02); the queue path runs no Cedar step but retains the
  idempotency gateway (TM-PA-03). The security suite verifies the deployed
  policy set two ways (a faithful named-Client fake + the real Cedar engine via
  cedarpy) with a drift guard against the stack — a strong pattern.
- **The `without_none` omit-absent convention** (test-1) is applied consistently
  across every resource mapper and the resolution matcher, matching the
  platform `exclude_none` convention; ST108 is green end-to-end.
- **The simulator's serve-seed `stale-data` scenario** is a clean way to
  demonstrate detectable staleness without mutating the seed snapshots, and the
  control API's all-or-nothing config validation (previous config retained) is
  exactly the spec's requirement.
- **Tests assert behavior, not implementation**: the contract suite drives the
  real router through a WSGI harness with fakes only at the `deps.py` seams;
  the isolation tests would fail if cross-path dedupe were (incorrectly)
  implemented *and* if queue-path dedupe broke; the counting-wrapper pattern
  cleans up its gateway cache in `finally`.

---

## 3. Findings

Severity key: blocker / major / minor / nit. None is a blocker or major, so the
verdict is PASS; the minors are listed for follow-up.

### CR-1 — minor — design.md §2 OCC table is stale vs the test-4 fix
- **file:line**: `openspec/changes/add-party-account/design.md:987`
- **problem**: The §2 "OCC hot spots" table still says a `UniqueViolation` on
  INSERT "is caught and converted to the UPDATE path (upsert)" — the pre-test-4
  mechanism. The implementation (e837e54) propagates the violation to the
  transaction boundary and retries the batch (`sync._batch_transaction`),
  because real DSQL/Postgres aborts the transaction on 23505 so a
  same-transaction conversion cannot work. The code docstring documents the
  deviation, but the design has not been updated since (last design touch
  b03310f predates e837e54).
- **why it matters**: design.md is the authoritative build reference; an agent
  following §2 literally would re-introduce the broken same-transaction
  conversion. This is the same class as the already-tracked TM-PA-04 stale
  diagram (tasks.md › Workflow follow-up).
- **suggested fix**: Update the §2 table row to describe the
  transaction-boundary rollback + bounded batch retry (and note the party-role
  outbox rows return from the work function so an aborted attempt never
  double-publishes). Fold into the next design touch / archive prep, alongside
  TM-PA-04.
- **owner**: technical-designer

### CR-2 — minor — external-id-only direct lookups are non-deterministic when an external id exists in two systems of record
- **file:line**: `services/party-account/src/party_account/repository.py:356-390` (`get_customer_by_external_id`, `get_party_role_by_external_id`, `get_account_by_external_id`)
- **problem**: These return `rows[0]` with no `ORDER BY` when the same
  `external_id` exists under two `system_of_record` values — a state the design
  explicitly allows (§2: "the same external id may exist in two systems of
  record"; the UNIQUE key is `(system_of_record, external_id)`).
  `resolveReferenceByExternalId` then returns an **arbitrary** reference, while
  `resolvePartyContext` reports the same data state as `unresolvable`
  `ambiguous` — two inconsistent answers for one projection state.
- **why it matters**: The spec requires "no reference is ever invented" and
  explicit ambiguity reporting; an arbitrary pick is a silent invention. Impact
  is bounded (the demo has a single system of record, so the state cannot
  arise today), but it is a real correctness gap the moment a second source of
  truth is projected.
- **suggested fix**: Either (a) make the direct path deterministic and
  ambiguity-aware — detect >1 match and return a TMF 409/404 (or an
  `ambiguous`-shaped error) mirroring `resolvePartyContext`, or (b) document the
  single-system-of-record assumption at the lookup and add a guard/test. Owner
  to choose; (a) is the consistent behavior.
- **owner**: backend-developer

### CR-3 — minor — a sync-run interrupted mid-flight leaves a stale `running` ledger record
- **file:line**: `services/party-account/src/party_account/sync.py:188-196` (INSERT `running` before the pulls); `infra/lib/party-account-stack.ts:251` (API function 30 s timeout)
- **problem**: The on-demand trigger runs the sync **synchronously** inside the
  API Lambda (design D3). Worst case is three source reads at the 10 s client
  timeout plus upsert batches against a 30 s API-function timeout (and the API
  Gateway HTTP API ~29 s integration limit). If the Lambda is killed mid-sync,
  the `party_sync_run` row stays `status='running'` forever — nothing
  reconciles stale running records — and the caller gets a 504 with no ledger
  update. The projection itself is safe (committed batches are idempotent and
  the next scheduled sweep retries), so this is an operational-hygiene gap, not
  a data-integrity one.
- **why it matters**: The sync-run ledger is the failure-isolation observability
  surface; a permanently-`running` record is misleading and would confuse the
  Studio operations cockpit when it lands.
- **suggested fix**: Reconcile stale running records — e.g. the sync entry (or
  the start of `run_sync`) marks any `running` record older than the function
  timeout as `failed` with reason `Interrupted` — or document the accepted
  behavior. Low priority at showcase scale (the design targets ≤2 s).
- **owner**: backend-developer

### CR-4 — nit — `config.party_system_base_url` is dead code
- **file:line**: `services/party-account/src/party_account/config.py:56-58`
- **problem**: Exported but never called — `deps.get_source_client()` reads
  `PARTY_SYSTEM_BASE_URL` from the environment directly.
- **why it matters**: Dead exports mislead readers about the configuration
  seam.
- **suggested fix**: Remove the function (and its `__all__` entry), or route
  `deps.get_source_client()` through it so there is one reader.
- **owner**: backend-developer

### CR-5 — nit — the `_iso` helper is duplicated across five modules
- **file:line**: `domain.py:162`, `repository.py:65`, `events.py:77`, `interactions.py:108`, `sync_runs.py:121`
- **problem**: Five identical `_iso` definitions.
- **why it matters**: Minor duplication; a future change to timestamp formatting
  must touch five places.
- **suggested fix**: Hoist one `iso` helper (e.g. into `domain.py` or a small
  `tmf` util) and import it.
- **owner**: backend-developer

### CR-6 — nit — `list_sync_runs` paging is not tie-broken
- **file:line**: `services/party-account/src/party_account/repository.py:749` (`order_by="started_at DESC"`)
- **problem**: Two runs started at the same instant can swap across pages
  (no secondary sort key). `timestamptz` has microsecond precision so ties are
  rare, but the design calls this "newest-first **stable** paging".
- **why it matters**: Unstable paging can duplicate or skip a record across
  page boundaries under concurrency.
- **suggested fix**: Append `, id DESC` (or `created_at`) as a tie-breaker.
- **owner**: backend-developer

### CR-7 — nit — small code-hygiene items
- **file:line**: `resolution.py:238,250,262` (calls the private `reads._authorize_item`); `interactions.py:164` (`assert row is not None` as control flow); `consumer.py:254-264` (the correlation id is computed in `handler` and again inside `_process`)
- **problem**: (a) a cross-module call into a private helper; (b) `assert` is
  stripped under `python -O` and reads as a debug check rather than a handled
  branch; (c) duplicated correlation-id resolution.
- **why it matters**: Readability/maintainability only; no behavioral impact.
- **suggested fix**: Expose a public `authorize_item` in `reads`; replace the
  `assert` with an explicit `if row is None: raise`; let `_process` return the
  correlation id it computed instead of recomputing in `handler`.
- **owner**: backend-developer

**Note (not a new finding):** the party simulator's `offset`/`limit` parsing
(`simulators/party/src/party_simulator/router.py:200-202`) is already flagged by
the security reviewer as **SEC-PA-01** (board m-0344, minor, non-blocking —
non-integer values 500 on the unauthenticated data API; negative values slice
unexpectedly). I concur and do not duplicate it; it is owned by
backend-developer as a follow-up.

---

## 4. Verification performed

| Check | Result |
|---|---|
| party-account unit suite | 166 passed |
| party simulator unit suite | 38 passed |
| Contract (Schemathesis, task 9.1) | 59/59 passed |
| Security suite (no cedarpy) | 24 passed + 1 skipped |
| `ruff check` + `ruff format --check` (both packages) | clean |
| `mypy --strict src` (both packages) | clean (16 + 7 files) |
| `npx openspec validate add-party-account --strict` | valid |
| Bundled migration SQL parity (`infra/lambda/party-account-migrations/.../sql` vs `services/party-account/{migrations,outbox}`) | all 15 files byte-identical (`cmp`) |
| `print(` / `TODO` / `FIXME` in src | none |
| TMF630 conventions (id/href/@type, X-Total-Count/X-Result-Count, fields=, Error schema, closed payloads, required Idempotency-Key) | present in contract and enforced by handlers |
| DSQL rules (parameterized SQL, typed filter columns, no jsonb filtering, OCC retry, outbox same-transaction, conditional publish mark) | honored |
| Idempotency (§8.2) | principal-scoped keys; queue-path dedupe tested; consumer retains `IDEMPOTENCY_TABLE_NAME` |
| Secrets (§8.5/§8.6) | M2M secret read from Secrets Manager at run time; sentinel caplog test; `assert_no_secrets` on the outbox path |

---

## 5. Board record

- **m-0331** (backend-developer review-request, build groups 1–7): answered
  in-thread — the seven risky spots are verified; the upsert-race concern is
  fixed by e837e54; the cross-path idempotency question is resolved by the
  m-0336 arbitration + a850f32 reword; the SyncRunTrigger contract gap (m-0324)
  is closed by b03310f (verified `additionalProperties: false` at
  party-account.yaml:1987).
- **m-0342** (test-engineer review-request, test re-run 2f5c069): answered
  in-thread — the five risky spots are verified (counting-wrapper cleanup,
  isolation assertions match the reworded scenarios, harness-first import order
  guard is sound, removed imports are unused, traceability matrix maps all 41
  scenarios).
- Findings CR-1..CR-7 posted to the board addressed to their owners
  (CR-1 → technical-designer; CR-2..CR-7 → backend-developer), each marked
  non-blocking follow-up.

---

```handoff
status: PASS
change: add-party-account
stage: review-code
agent: code-reviewer
summary: Reviewed the add-party-account implementation against its specs, design, contracts and AGENTS.md §8 standards. The change is correct against the TMF629/632/666 behavior, the sync-run lifecycle and the party simulator; TMF630 conventions, principal-scoped idempotency, DSQL rules and code standards all hold, and every suite re-ran green on HEAD (unit 166+38, contract 59/59, security 24+1, ruff/mypy/openspec clean). No blocker or major findings — seven minor/nit findings (stale design §2 OCC row, non-deterministic cross-source external-id lookup, stale running sync-run records, and four hygiene nits) are listed for follow-up and posted to the board. Verdict PASS.
artifacts:
  - openspec/changes/add-party-account/factory/review-code.md
issues:
  - id: review-code-1
    severity: minor
    owner: technical-designer
    detail: design.md §2 OCC table (line 987) still describes the pre-test-4 same-transaction UniqueViolation conversion; update it to the transaction-boundary retry (CR-1).
  - id: review-code-2
    severity: minor
    owner: backend-developer
    detail: external-id-only direct lookups return rows[0] with no ORDER BY when an external id exists in two systems of record, inconsistent with resolvePartyContext's ambiguous reporting (CR-2).
  - id: review-code-3
    severity: minor
    owner: backend-developer
    detail: a sync interrupted mid-flight (API Lambda timeout) leaves a permanently 'running' party_sync_run record; reconcile stale running records (CR-3).
  - id: review-code-4
    severity: nit
    owner: backend-developer
    detail: config.party_system_base_url is dead code (CR-4).
  - id: review-code-5
    severity: nit
    owner: backend-developer
    detail: _iso helper duplicated across five modules (CR-5).
  - id: review-code-6
    severity: nit
    owner: backend-developer
    detail: list_sync_runs paging lacks a tie-breaker on started_at DESC (CR-6).
  - id: review-code-7
    severity: nit
    owner: backend-developer
    detail: private cross-module _authorize_item call, assert-as-control-flow, duplicated correlation-id resolution in consumer (CR-7).
questions: []
next: factory
```