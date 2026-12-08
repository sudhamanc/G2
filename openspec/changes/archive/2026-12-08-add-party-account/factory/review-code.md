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

---

# Verification re-review — minor follow-up batch (SEC-PA-01, CR-2..CR-7)

Reviewer: code-reviewer · Date: 2026-12-07 · Scope: the seven fix commits
(5777a71, 29b87f0, a1f6ee9, 8a5c368, 9e46c6a, c629ef6) plus the ruff chore
7981571, verified at HEAD b2dcff1. Trigger: backend-developer review-request
m-0376.

## 6.1 Verdict

**CHANGES_REQUESTED** — all seven follow-up fixes are genuinely fixed and
verified (§6.2), and the m-0376 ordering question is ruled **safe as-is**
(§6.3), but the batch introduced a lint regression against the canonical
per-package gate (**CR-8, major**) and left the CR-2 fix's 409 response
undeclared in the OpenAPI contract (**CR-9, minor**). CR-8 blocks the stage
exit criteria ("suites re-run green … ruff") and the §8.7 DoD lint gate; it
must land before archive. The fix is trivial (the m-0190 `known-first-party`
pattern) and test-file-only.

## 6.2 The seven fixes — verified in the shipped code

| Finding | Commit | Verified | Test |
|---|---|---|---|
| SEC-PA-01 (simulator paging) | 5777a71 | `_parse_paging_int` validates non-negative integers; `VendorError(400, "invalid_request")` for non-integer/negative — no `ValueError`→500 on the unauthenticated data API, no negative slicing | valid paging + offset-beyond-end; 6 parametrized bad values; negative-slicing regression case |
| CR-2 (ambiguous external-id) | 29b87f0 | Lookups renamed `customers/party_roles/accounts_by_external_id`, return **every** match `ORDER BY system_of_record`; `resolution._unique_match` raises 404 (zero) / **409 StateConflict** (>1) — no arbitrary pick, mirroring `resolvePartyContext`'s ambiguous outcome | dual-system-of-record repository test; 409 resolution test |
| CR-3 (stale running sync-run) | a1f6ee9 | `reconcile_stale_sync_runs` (parameterized UPDATE, inside the start transaction) + `STALE_RUNNING_SECONDS=300` ≥ the sync Lambda's 300 s timeout — a legitimately running sync is never touched | stale→failed/Interrupted; fresh→untouched (both directions) |
| CR-4 (dead config fn) | 8a5c368 | `deps.get_source_client` reads via `config.party_system_base_url` — single seam | refactor; existing source-client tests guard |
| CR-5 (dup `_iso`) | 8a5c368 | `domain.iso` is the single helper; events/interactions/repository/sync_runs import it; grep confirms no duplicate `_iso` remains | refactor; existing mapper tests guard |
| CR-6 (paging tie-break) | 9e46c6a | `order_by="started_at DESC, id DESC"`; fakedb learned multi-key stable sort (least-significant-first — correct Postgres emulation) | tie-break test asserts no duplicate/skip across pages |
| CR-7 (hygiene) | c629ef6 | `reads.authorize_item` public (in `__all__`; resolution calls the public name); interactions raises `RuntimeError` instead of `assert`; `consumer._process` takes the correlation id from the handler (computed once) | refactor; existing tests guard the paths |

Test counts match the batch's claim exactly: party-account 166→**171** (+5),
party simulator 38→**46** (+8).

## 6.3 m-0376 ordering question — ruled **safe as-is**

Question: `resolution._unique_match` raises the 409 **before** the per-item
Cedar gate — does that leak the existence of an ambiguous external id to an
unauthorized caller?

**Ruling: safe as-is. No fix required.**

1. **No new leak class.** The endpoint's designed posture already discloses
   existence: unknown id → 404, existing-but-unauthorized → 403. That
   404-vs-403 oracle is **recorded as designed behavior** in
   review-security.md §2 Observations ("designed behavior … Recorded, no
   action"). A 409 discloses no more *existence* than the 403 does — both mean
   "the id exists," which the caller already learns from 403-vs-404.
2. **The only additional information is the ambiguity flag** (the id exists in
   ≥2 systems of record) — a data-topology detail, not item data. The 409
   message echoes only the **caller-supplied** `external_id` and resource type;
   it carries no name, id, or customer key (verified in `_unique_match`).
3. **The state cannot arise in the demo** (single system of record), so the
   leak is unreachable today.
4. **The alternative is worse.** Moving the check behind the gate would require
   per-match Cedar decisions (`authorize_item` needs `target_customer` from the
   row; ambiguous = multiple rows, possibly different customers) — added
   complexity and latency for an unreachable state. Making the 409
   indistinguishable (403/404) would **break the CR-2 fix** for authorized
   callers, who need the ambiguity signal.

**Follow-up note (not a finding):** if a future change projects a second system
of record (making ambiguity reachable), security-reviewer should revisit — at
that point per-match authorization becomes a real design decision. Recorded in
the m-0376 reply so it is not lost.

The other two m-0376 risky spots are cleared: (2) the 300 s reconcile bound is
sound — the sync Lambda timeout is exactly 300 s
(infra/lib/party-account-stack.ts:204), so a legitimately running sync can
never exceed the bound; the UPDATE is parameterized, small, and idempotent
under concurrent runs. (3) the fakedb multi-key ORDER BY is a correct Postgres
emulation (stable least-significant-first sort), test-only.

## 6.4 Suite re-run at HEAD (b2dcff1)

| Check | Result |
|---|---|
| party-account unit | **171 passed** ✅ |
| party simulator unit | **46 passed** ✅ |
| Security suite | 24 passed + 1 skipped ✅ |
| Contract (Schemathesis) | 59 passed ✅ |
| `mypy --strict src` (both packages) | clean (16 + 7 files) ✅ |
| `ruff format --check` (both packages) | clean ✅ |
| `ruff check` — **per-package** (`uv run ruff check .` from each package dir) | **RED — 14 I001** (11 party-account tests + 3 party simulator tests) ❌ → **CR-8** |
| `ruff check` — root-level (`uv run ruff check services/party-account simulators/party`) | green ✅ |

## 6.5 New findings

### CR-8 — major — per-package `ruff check` red at HEAD: 7981571 flipped the m-0190 import-order disagreement; both packages lack the `known-first-party` config
- **file:line**: `services/party-account/pyproject.toml`, `simulators/party/pyproject.toml` (missing `[tool.ruff.lint.isort] known-first-party`); introduced by 7981571
- **problem**: At the original review's HEAD (f6efa6d) the canonical **per-package** `uv run ruff check .` was green and the root-level run was red (same 11 I001). Commit 7981571 ("ruff import-sort fixes in test modules") removed the blank lines between the third-party and first-party import blocks in 14 test files — making the **root-level** run green but the **per-package** run red (ruff, run from the package dir, classifies `party_account`/`party_simulator` as first-party via the `src/` layout and requires a blank line before them). The batch's "all checks green: ruff" claim (m-0376) holds only for the root-level invocation.
- **why it matters**: This is exactly the config-disagreement class board **m-0190** already resolved for the cpq simulator: ruff's first-party detection differs by cwd, and the team's fix is `[tool.ruff.lint.isort] known-first-party = [...]` in the package pyproject so **both runs agree** (see `simulators/cpq/pyproject.toml`, which carries the explanatory comment). The party-account and party simulator packages never adopted that pattern. The per-package gate is the one the previous review and the test report used, and §8.7 DoD requires lint green before archive — a red per-package gate blocks the change.
- **suggested fix**: Add `[tool.ruff.lint.isort] known-first-party = ["party_account"]` to `services/party-account/pyproject.toml` and `known-first-party = ["party_simulator"]` to `simulators/party/pyproject.toml` (mirroring cpq), then restore the blank lines (or `uv run ruff check --fix` per-package after the config) so **both** invocations are green. Verify with both.
- **owner**: backend-developer
- **severity note**: the underlying config gap predates the batch (m-0190 class) and the fix is trivial, but it is a regression against the recorded per-package baseline and blocks the stage exit criteria + DoD lint gate — hence major. Board: **m-0385**.

### CR-9 — minor — the CR-2 fix's 409 StateConflict response is undeclared in the `resolveReferenceByExternalId` contract
- **file:line**: `contracts/openapi/party-account.yaml:568-626` (operation declares 200/400/401/403/404/500/503 — no 409)
- **problem**: The CR-2 fix (29b87f0) makes `resolveReferenceByExternalId` return a TMF **409** (`StateConflict`) when an external id is ambiguous across systems of record, but the OpenAPI contract does not declare a 409 response. §8.1 is contract-first: every response the handler can produce should be declared (the TM-PA-01 fix set the precedent by explicitly adding the 403 response to this operation, 3c65294). The spec delta also has no scenario for the ambiguous direct-lookup case, so the new 409 test maps to no spec scenario (traceability gap, DoD item 1).
- **why it matters**: The contract is the source of truth for generated clients; an undeclared response means clients do not know 409 is possible. The state is unreachable in the demo and the contract suite is green (Schemathesis never hits it), so impact is latent — but it is real contract drift to close before archive.
- **suggested fix**: Declare a `409` response (shared `Error` schema, `reason: StateConflict`, an "ambiguous external id" example) on `resolveReferenceByExternalId`; optionally add a spec-delta scenario for the ambiguous case so the 409 test has a traceability anchor. (Contract is technical-designer's write scope; the spec delta is product-analyst's — factory to route.)
- **owner**: technical-designer
- Board: **m-0386**.

## 6.6 What was done well (follow-up batch)

- The CR-2 fix is the **consistent** choice (a): deterministic, ambiguity-aware, mirroring `resolvePartyContext` — and the `_unique_match` docstring explains why an arbitrary pick is a silent invention.
- The CR-3 reconcile is correctly bounded (300 s ≥ the sync Lambda timeout) and the tests cover **both** directions — the fresh-direction test is the one that proves a live sync is never harmed.
- The CR-6 tie-break test asserts the actual paging invariant (no duplicate/skip across page boundaries), not just the ORDER BY clause.
- The SEC-PA-01 fix mirrors the service's `reads.parse_paging` discipline and the tests pin the vendor-style 400 body, not just the status.

## 6.7 Board record

- **m-0376** (backend-developer review-request): answered in-thread (m-0377) — 7/7 fixes verified, all three risky spots ruled on (ordering safe as-is; 300 s bound sound; fakedb ORDER BY correct).
- **m-0344, m-0348..m-0353** (the seven finding threads): replied in-thread with the re-check detail and **resolved** (fixes verified at the cited commits).
- **m-0385** (new red-flag, @backend-developer): CR-8 per-package ruff regression.
- **m-0386** (new red-flag, @technical-designer): CR-9 contract drift (409 undeclared).
---

## 7. Re-review addendum — post-review fixes (2026-12-08)

**Scope:** the three commits after the original PASS — `017cdd3` (fix infra: Cedar policy syntax), `4a432ee` (fix tests: deploy-1/2/3), `94ca0a4` (test report + board). Board review-requests m-0567 (devops-engineer) and m-0570 (test-engineer). Original findings not re-litigated.

### 7.1 Cedar policy fix (017cdd3) — verified correct, no scope broadening

- **Syntax:** `permit(principal, action == GalaxyIdentity::Action::"readPartyData", resource) when { … resource is PartyCollection … }` — the type constraint moved from the (invalid) resource slot into the `when` clause. Semantically identical to the original intent; accepted by the VP API (deploy CREATE_FAILED → UPDATE_COMPLETE, deploy-report §1).
- **Bare type names are correct, not a weakening:** the identity-stack Cedar schema defines the entity types bare (`PartyCollection: entityType()`, `PartyRecord: entityType()` — `infra/lib/identity-stack.ts:821-822`), and py-common `authorize()` sends the resource string verbatim as `entityType` (`packages/py-common/src/galaxy_common/policy.py:275`; `services/party-account/src/party_account/reads.py:71-72` pass bare `"PartyCollection"`/`"PartyRecord"`). A fully-qualified `is`-check could never match the wire convention.
- **Least privilege unchanged:** same principal class (User), same action, same role gate (`customerProjectManager`), same per-item assigned-customer gate (`context.assignedCustomers.contains(context.targetCustomer)`). `recordInteraction`, `triggerSync`, the TM-PA-01 named-Client permit and the publish binding are untouched. Live-verified: assigned PM ALLOW, unassigned PM 403.
- **Tests:** jest assertions updated to pin the new shape (`resource is PartyCollection` / `resource is PartyRecord` + the role and context gates); 278/278 infra tests, synth nag-clean per the commit and deploy-report.

### 7.2 Test fixes (4a432ee) — correct, no logic weakened

- **deploy-1** (`test_party_account_dev.py`): `_queue_url` now resolves via `sqs.get_queue_url` (same helper as the event-hub suite); the hand-built colon URL and the `_account_id` helper are removed with no dangling references. Leg 8 passes 9/9.
- **deploy-2** (`test_identity_access_dev.py` act3): the PM→customer-a restore is inside the `finally` (step 6), so it runs even when the step-4 grant assertion fails; idempotency-keyed POST; assertions unchanged.
- **deploy-3** (disable test): `_restore_seeded_directory_state` invokes the Identity seed custom-resource Lambda with `RequestType: "Update"` — the handler treats any non-Delete request as a seed run (`infra/lambda/seed/src/galaxy_seed/handler.py:47-62`) and the seed is idempotent get-or-create, mirrors both users `active` (`seed.py:178-179`) and re-creates the PM→customer-a assignment (`seed.py:189`). The hardcoded emails match `identity-stack.ts:46-47`; the `Galaxy-dev-Identity-SeedFunction` prefix correctly excludes `OrderOperationsSeedFunction`. Raising `RuntimeError` on a missing function / `FunctionError` is the right call — a silently-skipped restore would re-corrupt shared dev state.
- **No assertion weakened:** the only assertion changes are cosmetic (unused `raw` → `_`, reformatting).

### 7.3 Nits (follow-up, non-blocking)

- **N-1 (nit, test-engineer):** in act3, if the step-5 403 assertion inside the `finally` fails, the step-6 restore is skipped and the PM is left unassigned. A nested `try/finally` around the restore would make cleanup unconditional. Same pattern (restore inside `finally`) is fine in the disable test.
- **N-2 (nit, test-engineer):** `_restore_seeded_directory_state` hardcodes the seeded emails, duplicating `identity-stack.ts` constants — drift risk if they change; a comment cross-ref already exists, acceptable for a dev-only suite.
- **N-3 (nit, technical-designer, already noted by devops):** LLD §6 policy texts still show the resource-slot/fully-qualified form; fold into the next design touch (deploy-report §1 design note).

### 7.4 Verdict

**PASS.** The Cedar fix is semantically equivalent with no broadened grants and matches the schema + wire convention; the test fixes restore seeded state correctly without weakening any assertion. No blocker/major findings.

### 7.5 Board record

- **m-0567** (devops-engineer review-request): answered in-thread — Cedar semantics, jest pins and the 9/9 re-run all verified; resolved.
- **m-0570** (test-engineer review-request): answered in-thread — the three risky spots ruled on (seed invoke acceptable; RuntimeError surfacing correct; teardowns do not mask failures except nit N-1); resolved.
