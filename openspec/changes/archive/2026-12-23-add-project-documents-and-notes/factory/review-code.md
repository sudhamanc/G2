# Code review: deploy-stage infra fixes (add-project-documents-and-notes)

**Verdict: PASS** (minors only — listed for follow-up)
Stage: review-code · agent: code-reviewer · date: 2026-12-23 · board: m-2609

Scope: the two deploy-stage commits that landed while deploying `Galaxy-dev-ProjectManagement`
to dev, per the factory handoff — **not** a re-review of the change (build/test/review already
passed). Reviewed against AGENTS.md §8.4 (Aurora DSQL) and §8.5 (code).

- `01094b77` — `infra/lib/project-management-stack.ts`: MigrationFunction timeout 5m → 10m.
- `b15b2f9b` — `infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/migrate.py`
  + `tests/test_migrations.py`: interrupted-run recovery for orphaned async indexes.

## Summary

Both fixes are correct, well-reasoned and evidence-based, and the deployed result verifies them
(deploy report §2.3: UPDATE_COMPLETE in 182 s, migrations 0029–0122 ledger-verified including the
0071 recovery, smoke + demo 25/25). The recovery path is triple-gated (statement shape → error
shape → `pg_indexes` verification) and cannot swallow a genuine failure; its ledger write is a
single DML in its own real transaction (the handler sets `autocommit = True`, so each
`transaction()` block is a genuine BEGIN/COMMIT — DSQL-compatible, no SAVEPOINT), and no
double-apply path exists. Five minor/nit findings below, none blocking; two of them matter for
the `galaxy_common.db.migrate` port (board m-2607, owner backend-developer) and are flagged there
explicitly.

## Exit-criteria verification

1. **Timeout headroom (01094b77) — justified, does not mask a deeper problem.** The diagnosis is
   evidence-based: the killed run had ledger-verified 0029–0070 and all `sys.jobs` completed
   (deploy report §2.1) — not a hang; ~15 async DDL jobs at an observed 10–45 s each cumulatively
   exceeded 300 s. 10 min is within the Lambda max (15 min) and the CFN custom-resource pattern is
   unchanged (ledger-guarded resumable re-run). The third attempt finished in 182 s. Caveat: the
   headroom is calibrated to observed job durations, not a worst-case bound (15 × 45 s = 675 s >
   600 s), and the underlying serialization is noted in RC-2 — but the failure mode of a residual
   timeout is a wasted, resumable attempt, not corruption, so this does not mask a defect.
2. **`_already_exists` duck-typing guard — correct.** Three independent gates must all pass before
   recovery: (a) the statement is `CREATE [UNIQUE] INDEX … ASYNC` (`_is_create_index_async`,
   comment-stripped); (b) the error is duplicate-like (SQLSTATE 42P07 — the correct PostgreSQL
   `duplicate_table` state, which covers index relations — or an "already exists" message);
   (c) the index is verified present in `pg_indexes` (parameterized, read-only). A genuine failure
   re-raises: missing index → `raise`; unparseable index name → `_index_exists` returns `False` →
   `raise`; non-index statement → never enters the path (test-pinned). With the migration bundle
   as the only DDL writer and index names unique per schema, a false positive on (b) plus a passing
   (c) has no plausible non-duplicate cause. Verified by execution that all 43 bundled async-index
   migrations parse to a name via `_index_name_of`, so the recovery is effective across the whole
   bundle (an unparseable name fails safe).
3. **Recovery ledger transaction — atomic and idempotent.** `handler._connect` sets
   `conn.autocommit = True` (handler.py:61, with the DSQL SAVEPOINT rationale), so the recovery
   path's `with conn.transaction(): INSERT INTO schema_migrations …` is a single DML in its own
   real BEGIN/COMMIT (DSQL rule 9 honoured; the `pg_indexes` SELECT before it runs in autocommit).
   Idempotency: the DDL failed with a duplicate, so nothing was applied; the ledger INSERT commits
   exactly once. Killed before the INSERT commits → next run re-runs the DDL → duplicate → recovery
   again (converges). Version already in the ledger (concurrent writer) → the INSERT fails loudly
   with a unique violation, consistent with the runner's documented no-OCC-retry design (operator
   re-deploys; the version is then skipped). No double-apply path exists.
4. **pg_indexes-verified orphaned-async-index recovery — sound, with one edge (RC-1).** The
   runner verifies against `pg_indexes` before recording the version, per the galaxy-dsql
   async-index rules; any other error or a missing index re-raises unchanged. Edge: `pg_indexes`
   proves the catalog entry, not that the orphaned async *job* completed successfully — see RC-1.
5. **Tests — genuine, 14/14.** Re-ran locally: `uv run pytest tests -q` → 14 passed; `ruff check`
   and `mypy --strict` clean. The three new tests assert behavior, not implementation: recovery
   records both versions and issues no `wait_for_job`; a duplicate without the index re-raises the
   original error; a `CREATE TABLE` duplicate is never recovered (scope guard). No signs of
   tests-written-to-pass. Coverage gaps are minor (RC-3).

## Findings

### RC-1 · minor · `infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/migrate.py:128-134` · owner: devops-engineer
**Problem:** the recovery path records the version after the `pg_indexes` check alone. `pg_indexes`
proves the index's catalog entry exists, not that the orphaned async job finished successfully. If
a retry lands while the killed run's job is still processing (or the job later fails), the ledger
claims the version applied while the index may never become active — silent schema drift.
**Why it matters:** the ledger is the source of truth for schema state; a wrong "applied" row is
never re-checked. Impact is bounded (a missing index degrades query performance, not correctness;
DSQL jobs were observed completing in 10–45 s and the deploy verified all completed), so this is
minor — but it is exactly the kind of edge the m-2607 port would inherit.
**Suggested fix:** on the recovery path, also consult `sys.jobs` for `submitted`/`processing` jobs
touching that index (and wait via `sys.wait_for_job` when the job id is discoverable), or at minimum
emit a warning log when recovering. **Carry into the m-2607 port explicitly.**

### RC-2 · minor · `infra/lib/project-management-stack.ts:336-344` · owner: devops-engineer
**Problem:** the 10-minute headroom is calibrated to observed job durations (~15 jobs × 10–45 s),
not a worst-case bound (15 × 45 s = 675 s > 600 s), and the root cause of the cumulative wait —
the runner serializes jobs (submit → wait → next migration), so wall time is the *sum* of job
durations — remains. Submitting all async DDL and waiting at the end would let the jobs run
concurrently server-side, cutting wall time to roughly the slowest job.
**Why it matters:** a future batch with more or slower async jobs can time out again; the failure
mode is benign (resumable runner, wasted attempt), so this is not a defect in the fix — the fix is
correct and verified — but the serialization is the deeper problem the timeout papers over.
**Suggested fix:** none required for this change. For the m-2607 port (and any future large batch),
consider a submit-all-then-wait mode, or size the timeout from the batch's async-job count ×
observed p95 rather than a fixed bump.

### RC-3 · minor · `infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/migrate.py:122` + `tests/test_migrations.py:256-317` · owner: devops-engineer
**Problem:** two scope/test gaps. (a) Recovery covers `CREATE [UNIQUE] INDEX … ASYNC` only; the
same interrupted-run gap exists for `ALTER TABLE … ASYNC … VALIDATE CONSTRAINT` (the 0117 shape)
with no recovery — a killed run during async validation fails its retry. (b) The message-only
`_already_exists` path (an exception without `sqlstate`) and the `UNIQUE INDEX` recovery form are
untested; the fake error always carries `sqlstate = "42P07"`.
**Why it matters:** (a) is latent for any future PM async-validate migration; (b) leaves half the
duck-typing contract unpinned. Both are cheap to close and directly relevant to the m-2607 port.
**Suggested fix:** add a message-only-error test and a unique-index recovery test now; decide
whether the m-2607 port extends recovery to the async-validate shape (it would need an
"already validated" analogue + a `pg_constraint`/`sys.jobs` verification).

### RC-4 · nit · `infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/migrate.py:88-91` · owner: devops-engineer
**Problem:** the `run_migrations` docstring says "the connector defaults to `autocommit=False` —
psycopg3 autobegin — so without an explicit transaction the DDL would never commit", but the actual
handler sets `conn.autocommit = True` (handler.py:61). The explicit-`transaction()` rationale still
holds (DSQL rule 9; real BEGIN/COMMIT per statement), but the described configuration is not the
runtime one.
**Why it matters:** the m-2607 porter reads this docstring as the pattern's ground truth; a
misleading autocommit description could propagate a wrong transaction model into py-common.
**Suggested fix:** one-line docstring correction noting the handler's `autocommit = True` and why
(the DSQL SAVEPOINT constraint).

### RC-5 · nit · `infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/migrate.py:204-213` · owner: devops-engineer
**Problem:** `_index_exists` matches on `indexname` only — no `schemaname` or table/column check —
so a same-named index in another schema (or a same-named index over different columns) would pass
the verification.
**Why it matters:** negligible today (the migration bundle is the only DDL writer and index names
are unique per schema), but the port to py-common runs against every component's schema.
**Suggested fix:** optionally tighten to `WHERE schemaname = current_schema()` (or accept the
current behaviour and document the assumption).

## What was done well

- The recovery is fail-safe by construction: every ambiguous branch (unparseable name, missing
  index, non-index statement, other errors) re-raises unchanged; recovery only ever *adds* a ledger
  row after positive verification.
- The timeout comment records the diagnosis (which migration, which jobs, observed durations) so
  the next operator does not re-derive it; the deploy report's rollback verification (every new
  resource DELETE_COMPLETE after the first failed attempt) shows clean CFN hygiene.
- The cross-component gap was raised on the board (m-2607) instead of being silently left or
  worked around — exactly the right collaboration behaviour.
- Tests assert observable behavior (applied lists, ledger contents, re-raise of the original error,
  absence of `wait_for_job` on the recovery path) and the bundle-parity test keeps the SQL copies
  honest.