# Code review: add-py-common-library

Verdict: **PASS** (re-review after review-cycle-1 fixes; see "Re-verification" below)
Reviewer: code-reviewer · 2026-12-04 · branch `change/add-py-common-library`
Cycle 1 @ `da81e13` → CHANGES_REQUESTED (1 major, 5 minor, 4 nit).
Re-review @ `4465fbb` (fixes `9b4b31c`, `b9945cf`; regression run `4465fbb`) → PASS.

## Summary

The change delivers `galaxy_common` (observability/correlation, TMF models, DSQL
access with bounded OCC retry, transactional outbox + CloudEvents envelope,
idempotency, secret hygiene, handler factory, testing module) and the
test-only sample handler, closely following the revised design (TM-01..07 all
implemented as specified: principal-scoped keys from verified JWT claims,
correlation-id validation at both boundaries, secret-access-key pattern,
secret guard before store write, TM-05 testing guards, constant-ARN invoke
rule, region in the connection cache key). §8.5 standards hold: mypy
--strict clean, Pydantic v2 at boundaries, Powertools logger/tracer/metrics,
no `print`, thin handlers. §8.4 holds: parameterized values everywhere,
attribute-based OCC retryability, outbox in the caller's transaction, table
names regex-validated (the only f-string SQL is the sanctioned identifier
interpolation). §8.2 holds for the required-key path. Tests are strong:
98 tests, behavior-asserting, hypothesis property tests, carry-forward
verifications, 91%/100% coverage; both suites re-run green by this review.

One **major** defect: the `IdempotencySpec(required=False)` path is broken —
it raises Powertools' `IdempotencyKeyError` instead of executing the command
without idempotency (verified by reproduction; the core is never called).
Five minors and four nits follow.

## Findings

### RC-01 — major — `required=False` idempotency path never executes the command

- **File:** `packages/py-common/src/galaxy_common/idempotency.py:210-212` (with `:185-189`)
- **Problem:** `IdempotencyGateway.execute` documents "required=False and no
  key: run the core without idempotency" and calls `self._invoke(event,
  context)` on an event **without** the stamped `_galaxy_idempotency_key`.
  But the gateway's single `IdempotencyConfig` is built with
  `raise_on_no_idempotency_key=True`, so Powertools raises
  `IdempotencyKeyError` ("No data found to create a hashed idempotency_key")
  before the core runs. The exception is not caught anywhere (only
  `IdempotencyAlreadyInProgressError` is), so in a `tmf_handler` it falls to
  the catch-all and the caller gets a contained **500** instead of the
  command executing. Verified empirically: `core calls: 0`,
  `RAISED: aws_lambda_powertools...IdempotencyKeyError`.
- **Why it matters:** this is a shipped library API (`IdempotencySpec.required`
  is public and documented) that ~15 services will consume; the first
  component to declare `required=False` gets 500s on keyless commands. The
  existing test `test_required_false_returns_none` only exercises
  `resolve_idempotency_key`, not the gateway path — a test written to the
  implementation rather than the behavior, which is how the gap survived.
- **Suggested fix:** for the no-key path, bypass the stamped-key decorator —
  either call the undecorated core directly, or build a second
  `IdempotencyConfig(raise_on_no_idempotency_key=False)` for it (Powertools
  then warns and skips persistence, which matches the documented semantics);
  alternatively catch `IdempotencyKeyError` in `execute` and run the core.
  Add a gateway-level test: `required=False`, no key → core executes, no
  DynamoDB record written.
- **Owner:** backend-developer

### RC-02 — minor — `migrate()` never commits against a real DSQL connection

- **File:** `packages/py-common/src/galaxy_common/db.py:297-317`
- **Problem:** `migrate()` runs DDL and bookkeeping inserts through bare
  `conn.execute(...)` with no `conn.transaction()`/commit. The
  `aurora-dsql-python-connector` defaults to `autocommit=False`
  (`aurora_dsql_psycopg/connection_class.py:18`), and psycopg3 in
  transaction mode autobegins — so against a real connection the migration
  DDL would never commit and would leave an open transaction. Only the fake
  exercises this path today, and the design defers real-table usage to the
  first component change, but the runner ships as the platform convention.
- **Why it matters:** the first component change that adds real tables will
  hit silently uncommitted migrations (or a confusing open-transaction error)
  and debug against a fake that cannot show the problem.
- **Suggested fix:** wrap each migration statement (and its
  `schema_migrations` insert) in `conn.transaction()`, or set/document
  autocommit for the migration path; add a note in the docstring and a
  real-cluster verification step to the first consumer change's tasks.
- **Owner:** backend-developer

### RC-03 — minor — the request event is parsed twice per invocation

- **File:** `packages/py-common/src/galaxy_common/handler.py:165-166, 186`
- **Problem:** `handler` parses the event into a `TmfRequest` (line 186),
  then the idempotency gateway's `core` re-parses the same raw event
  (`core = lambda event: _execute(parse_request(event))`). Every idempotent
  command pays base64/JSON parsing twice.
- **Why it matters:** small per-request waste in the hottest library path,
  and two parse sites that can drift.
- **Suggested fix:** have the gateway's core accept the already-parsed
  `TmfRequest` (stamp the key into the event separately), or parse once in
  `handler` and pass the result through.
- **Owner:** backend-developer

### RC-04 — minor — `IDEMPOTENCY_TABLE_NAME` missing → opaque `KeyError` at import

- **File:** `packages/py-common/src/galaxy_common/idempotency.py:180-182`
- **Problem:** the persistence layer is built eagerly in
  `IdempotencyGateway.__init__` with `os.environ["IDEMPOTENCY_TABLE_NAME"]`.
  The sample handler builds its handler at module import
  (`app.py:137`), so a deployment or tooling that imports the module without
  the env var fails with a bare `KeyError: 'IDEMPOTENCY_TABLE_NAME'` and no
  context.
- **Why it matters:** the design's Configuration table calls the variable
  "required when any handler uses idempotency" — a misconfigured environment
  should fail with a clear message, not an import-time KeyError.
- **Suggested fix:** resolve the table name lazily on first use, or raise a
  `RuntimeError` naming the variable and its purpose.
- **Owner:** backend-developer

### RC-05 — minor — duplicated table-creation code in `testing.py`

- **File:** `packages/py-common/src/galaxy_common/testing.py:200-240`
- **Problem:** `idempotency_table()` (context manager) and
  `create_idempotency_table()` contain the same `create_table` call twice;
  the context manager's `delete_table` in `finally` is also unnecessary under
  moto (state is per-`mock_aws`).
- **Why it matters:** two copies of the schema convention can drift; the
  design's test-hooks section lists one fixture.
- **Suggested fix:** have one delegate to the other (or drop the context
  manager).
- **Owner:** backend-developer

### RC-06 — nit — `_rows_of` fallback branch has the wrong shape

- **File:** `packages/py-common/src/galaxy_common/db.py:267-275`
- **Problem:** when a result has no `fetchall`, `[tuple(result)] if
  isinstance(result, (list, tuple))` wraps a *list of rows* as a single row.
  Currently unreachable (all fakes return `FakeResult`), but a latent trap
  for the next fake author.
- **Suggested fix:** handle list-of-rows explicitly (`[tuple(r) for r in
  result]`) or delete the branch.
- **Owner:** backend-developer

### RC-07 — nit — response header casing can duplicate `content-type`

- **File:** `packages/py-common/src/galaxy_common/handler.py:237-242`
- **Problem:** `_shape` adds lowercase `content-type` while a business
  function's `TmfResponse.headers` could carry `Content-Type` (or
  `X-Correlation-Id` in another casing), yielding two header entries for one
  logical header.
- **Suggested fix:** normalize header keys (e.g. drop case-insensitive
  duplicates before adding the factory's own).
- **Owner:** backend-developer

### RC-08 — nit — repeated query-string parameters collapse to the first value

- **File:** `packages/py-common/src/galaxy_common/handler.py:98-101`
- **Problem:** `parse_request` keeps only `values[0]` per query key; TMF
  `fields=` selection and future multi-value params will need the full list.
- **Suggested fix:** keep `dict[str, list[str]]` or document the limitation
  until a consumer needs it.
- **Owner:** backend-developer

### RC-09 — nit — `invoke_async` client is typed `Any`

- **File:** `packages/py-common/src/galaxy_common/observability.py:197-203`
- **Problem:** the injectable boto3 client is `Any`, weakening the one typed
  seam the design gives for invocation targets (TM-06 is docstring-enforced
  only). Acceptable for now; a `Protocol` with `invoke(...)` would let mypy
  catch signature drift.
- **Owner:** backend-developer

### RC-10 — nit — public surface grows beyond the design's curated list

- **File:** `packages/py-common/src/galaxy_common/__init__.py:44-50`
- **Problem:** `IdempotencyGateway`, `build_effective_key`,
  `resolve_principal` are re-exported beyond the design's curated
  `__all__`. Reasonable (tests and components need them), but the design's
  list is the stability gate — keep the two in sync when the surface grows.
- **Owner:** technical-designer (design note only; no code change required)

## What was done well

- **Design conformance is high.** All seven threat-model closures are
  implemented as specified: principal-scoped keys read only from verified
  authorizer claims (spoofing-header tests included), correlation-id
  validation at both inbound boundaries with redacted rejection logs, the
  40-char secret-access-key pattern, `assert_no_secrets` inside the decorated
  function before persistence (key-not-consumed proven), TM-05's three
  testing guards, region in the connection cache key.
- **§8.4 discipline:** retryability is attribute-based (a message merely
  mentioning "40001" provably does not retry), full-jitter backoff asserted
  against the ceiling in tests, outbox row written inside the caller's
  transaction with commit/rollback proven both ways, table names validated,
  values parameterized.
- **Contained 500 is structurally safe:** `TmfError` has no field that can
  carry exception text, and the tests assert absence of stack traces,
  exception text and config values in the body while the full detail is
  logged under the correlation id.
- **Test quality:** tests assert behavior (side-effect counts, stored bodies,
  jitter bounds, envelope fields), cover error paths (OCC exhaustion, wait
  budget → 503, secret-leak fail-closed, false-positive trade-off asserted
  explicitly), are deterministic (injectable sleep, moto, threads with
  barriers), and the hypothesis property tests strengthen the OCC bound,
  envelope shape and secret guard meaningfully.
- **The mypy/populate_by_name ergonomics note from the build stage is
  handled acceptably:** the `model_validate(dict)` workaround in the sample
  handler is commented, runtime-correct and mypy-clean; no action needed
  beyond keeping the comment.
- Zero root-tooling configuration change verified both ways (clean checkout
  and deliberate failure), per the test report.

## Follow-ups (non-blocking, listed for the record)

- RC-02..RC-10 above are minors/nits; RC-02 in particular should be picked
  up by the first component change that adds real tables if not fixed here.

---

## Re-verification (review-cycle-1 fixes, 2026-12-04, git `4465fbb`)

Scope: the fix commits `9b4b31c` (idempotency & handler) and `b9945cf`
(db, events, testing, observability) plus the test-engineer's regression
commit `4465fbb`, and the security review's SEC-01/SEC-02/SEC-03 (SEC-03 is
the same defect as RC-01). Verified in code and independently re-run:
**98 py-common + 6 sample-handler tests pass, `mypy --strict` clean on both
workspaces, ruff clean** (this review, not the build's report).

| Finding | Status | Verification |
|---|---|---|
| RC-01 / SEC-03 (major) — `required=False` no-key path | **FIXED** | `execute` now calls the undecorated `self._core(request)` directly, bypassing the stamped-key decorator (`idempotency.py:246-248`). My original reproduction script, which previously raised `IdempotencyKeyError` with `core calls: 0`, now returns the core's response with `core calls: 1`. Gateway-level regression test `test_required_false_no_key_executes_core_without_idempotency` asserts the core executes once and no DynamoDB record is written; the test report's mutation check proves it non-vacuous (reintroducing the defect fails with the same `IdempotencyKeyError`). Bypassing `_apply_guards` on this path is correct — the guards protect the idempotency store write, and no store write occurs. |
| RC-02 (minor) — `migrate()` never commits | **FIXED** | Every statement (bookkeeping DDL, each migration DDL, each `schema_migrations` insert) now runs in its own `conn.transaction()` (`db.py:297-328`), honouring the connector's `autocommit=False` default and DSQL rule 9 (one DDL per transaction, DML separate). `FakeExecutor` was updated to track in-transaction statements; new test `test_migrate_commits_each_statement_in_its_own_transaction` asserts all committed, nothing rolled back. |
| RC-03 (minor) — event parsed twice | **FIXED** | The handler parses once; the gateway's core is now `_execute(request)` and receives the parsed request through a module-level `ContextVar` set in `execute` and reset in `finally` (`idempotency.py:77-81, 252-258`). Scrutinised for new defects: ContextVar is thread-safe (the concurrent-duplicate test uses threads), nesting-safe (token reset), and the `_wait_for_duplicate` re-invoke path runs inside the `try` so the context is still set. All gateway call sites updated (handler factory + three test helpers). |
| RC-04 (minor) — opaque `KeyError` on missing table name | **FIXED** | Persistence resolves lazily in `_ensure_decorated()` with a clear `RuntimeError` naming `IDEMPOTENCY_TABLE_NAME` (`idempotency.py:196-210`); regression test asserts the message. Import-time handler construction no longer fails. |
| RC-05 (minor) — duplicated testing helper | **FIXED** | `idempotency_table()` now delegates to `create_idempotency_table()`; the redundant `delete_table` is gone with a docstring note. |
| RC-06 (nit) — `_rows_of` fallback shape | **FIXED** | The fallback now normalises each row (`db.py:275-277`). |
| RC-07 (nit) — header casing | **FIXED** | `_shape` lower-cases business header keys and drops any case-insensitive `x-correlation-id` duplicate before setting the canonical headers (`handler.py:241-252`). |
| RC-08 (nit) — repeated query params | **ADDRESSED (doc-only)** | Limitation documented on `TmfRequest.query` with the pointer to `dict[str, list[str]]` when a consumer needs it. Acceptable. |
| RC-09 (nit) — `invoke_async` client `Any` | **FIXED** | New `LambdaClient` Protocol seam (`observability.py:197-204`); structural match for boto3, enforced by mypy --strict. |
| RC-10 (nit) — public surface beyond design list | **RECORDED** | No code change; design-note only, as recommended. |
| SEC-01 (minor, security review) — outbox guard covered `data` only | **FIXED** | `assert_no_secrets` now runs on the **full envelope** including the caller-derived `orderid` extension (`events.py:149-154`); regression test places a 40-char secret only in `order_id` and asserts no row is written. |
| SEC-02 (minor, security review) — stored response headers unguarded | **FIXED** | `_apply_guards` now also guards the proxy headers (`idempotency.py:337-339`); regression tests cover a secret-shaped header (rejected, key not consumed) and a clean-header control (persists and replays). Checked for false positives on common header names/keys — none of the patterns match bare header names. |

**No new defects introduced by the fixes.** Points specifically checked:
the ContextVar pass-through (thread/nesting safety, reset discipline); the
`_shape` header normalisation (canonical `X-Correlation-Id` still wins,
tests assert it); the `FakeExecutor` tracking change (migrate tests still
assert correct commit/rollback records); the lazy persistence resolution
(`_wait_for_duplicate` re-asserts it, with a pragma-no-cover guard); and
the sample handler (untouched by the fixes; its 6 tests pass unchanged,
confirming the core-signature change is behaviour-preserving).

The test report's regression section is accurate: additions-only test diff,
mutation checks proving each defect-catching test non-vacuous, coverage
92%/100% (≥ 80% threshold), zero root-tooling configuration change.

**Final verdict: PASS.** Cycle-1 findings all resolved; no blocker or major
remains. Remaining follow-ups are design-record items only (RC-08 query
params when a consumer needs them; RC-10 keep the design's curated export
list in sync as the surface grows; the change-3 binding follow-up on
principal-claim extraction stands as recorded in the design).

---

```handoff
status: PASS
change: add-py-common-library
stage: review-code
agent: code-reviewer
summary: Re-review of the review-cycle-1 fixes (9b4b31c, b9945cf, 4465fbb): all six code findings (RC-01..06), the security review's SEC-01/SEC-02 (SEC-03 = RC-01) and nits RC-07..09 are verified fixed in code, and no new defects were introduced. The major required=False defect is confirmed fixed both by the new gateway regression test and by re-running my original reproduction script (core now executes, no IdempotencyKeyError). Full gate re-run independently: 98+6 tests pass, mypy --strict and ruff clean on both workspaces.
artifacts:
  - openspec/changes/add-py-common-library/factory/review-code.md
issues: []
next: factory
```