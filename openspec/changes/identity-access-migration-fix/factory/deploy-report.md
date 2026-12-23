# Deploy report — identity-access-migration-fix (m-2665 devops follow-up)

- **Date:** 2026-12-23 (UTC)
- **Agent:** devops-engineer
- **Mode:** deploy (migration-Lambda re-sync + DSQL re-migration; NOT an API/Cognito stack change)
- **Context:** minor bug-fix tracking per AGENTS.md §3.1 — no OpenSpec change. Completes the
  m-2665 identity-access migration 0010 DESC fix (backend-developer ef839700, verified m-2671).

## 1. Stacks and status

| Stack | Action | Status |
|---|---|---|
| Galaxy-dev-Identity | `cdk deploy` (migration Lambda code + Migrations CR contentHash) | UPDATE_COMPLETE 2026-12-23T09:28:07Z |
| Galaxy-dev-Foundation | dependency check only | no differences |

No other stack touched. Galaxy-dev-IdentityAccess (the API stack) was NOT redeployed — this
change is the migration-Lambda bundle only.

## 2. What was found (dev-state check — broader than the handoff assumed)

Queried the shared dev DSQL cluster (`25ui3v6nlfd2mtvpbwljdyjvfa`, Foundation output) directly
via the `aurora_dsql_psycopg` connector (throwaway venv; read-only SELECTs + one self-cleaning
scratch diagnostic):

1. **0010–0012 ARE in the `schema_migrations` ledger** (applied 2026-12-04 23:50–23:55 UTC in one
   continuous runner pass) and **`idx_identity_audit_created` EXISTS** in `pg_indexes`. The
   handoff's expectation ("0010 could not have applied cleanly — DSQL rejects DESC") was wrong for
   dev: the Dec-4 run applied the DESC-carrying DDL successfully.
2. **DSQL behaviour drifted between Dec 4 and Dec 23.** A scratch diagnostic today (create/drop a
   throwaway table — no galaxy table touched) shows `CREATE INDEX ASYNC ... (created_at DESC)` is
   rejected TODAY with exactly the notifications error
   (`FeatureNotSupported: specifying sort order not supported for index keys`). So DSQL accepted
   DESC on Dec 4 and rejects it now. The corrected DDL (ef839700, DESC dropped) is what DSQL
   accepts today — the fix is correct and necessary for any fresh cluster.
3. **The real gap: 0013/0014 were NEVER applied.** `0013_identity_program_assignment` and
   `0014_idx_identity_program_assignment_pgm` (added by ecddb663, add-pm-assignment-and-checklists)
   were missing from the ledger, the `identity_program_assignment` table did not exist, and the
   infra bundle did not even contain the files (the bundle had 12 of 14 migrations — the parity
   test's set-equality assertion reddened on the missing files, not just the 0010 content). The
   pm-assignment backend was built against a table that did not exist on dev.
4. Because 0010–0012 were already correctly applied (index physically present, ledger recorded),
   the backend-developer's "0010 IS in the ledger → drop stale index + re-apply manually" branch
   did NOT apply: the index matches the corrected DDL and the ledger is truthful. No manual DDL
   surgery was needed — the idempotent ledger re-run applies exactly the missing 0013/0014.

## 3. Actions taken

1. **Bundle re-sync (commit c4740df4):** copied all 14 migrations from
   `services/identity-access/migrations/` into `infra/lambda/migrations/src/galaxy_migrations/sql/`
   (0010 DESC fix + the missing 0013/0014). Byte-identical (`cmp` clean).
2. **Test hardening (same commit):** `infra/lambda/migrations/tests/test_migrations.py` had
   hardcoded counts (12 migrations, 5 async-index waits) that would have reddened on the legitimate
   0013/0014 addition; made them dynamic (floor `>= 12`, DDL count `== len(expected)`, async-wait
   count derived from the bundled SQL, handler `applied` count derived from the directory).
   12/12 tests pass; ruff + format clean. Parity test GREEN.
3. **Deploy:** `npx cdk deploy Galaxy-dev-Identity --profile aws-toolkit --require-approval never`
   (human-approved via the opencode prompt). Diff gate: MigrationFunction code asset + Migrations
   CR `contentHash` property only; no replacements of real resources, no deletions. The CR ran
   UPDATE (not replacement) and re-invoked the idempotent runner.

## 4. Post-migration verification (all confirmed against the live cluster)

- Ledger: `0013_identity_program_assignment` applied 2026-12-23 09:27:56 UTC;
  `0014_idx_identity_program_assignment_pgm` applied 09:28:02 UTC (0010–0012 untouched, Dec 4).
- `identity_program_assignment` table EXISTS.
- `idx_identity_program_assignment_pgm` EXISTS (`ON identity_program_assignment (program_manager_user_id)`).
- `idx_identity_audit_created` EXISTS and unchanged (`ON identity_audit_entry (created_at)`).
- Stack: UPDATE_COMPLETE; Migrations CR UPDATE_COMPLETE 09:28:03Z.
- Health checks (no dedicated smoke suite exists for this tracking context):
  - identity-access API `GET /tmf-api/identityAccessManagement/v1/user` → 401 unauthenticated and
    401 with a bogus token (API Gateway + Cognito JWT authorizer live);
  - user pool `galaxy-dev-users` present (us-east-2_3BBv9iAnf); Cedar policy store present.

## 5. Endpoints / outputs

No new endpoints. `infra/cdk-outputs.dev.json` refreshed via `node scripts/merge-cdk-outputs.mjs
Galaxy-dev-Identity` (m-2515 lesson — deploy ran WITHOUT `--outputs-file`; 28 stacks intact).

## 6. Idle-cost assessment

None. The change touched one Lambda's code asset (scale-to-zero) and one custom-resource property.
No hourly/idle resources created or modified.

## 7. Rollback notes

- The migration re-run is forward-only by design (idempotent ledger). 0013/0014 are additive DDL
  (one new table + one async index); no existing object was altered.
- Rollback, if ever needed: `DROP INDEX idx_identity_program_assignment_pgm; DROP TABLE
  identity_program_assignment; DELETE FROM schema_migrations WHERE version IN
  ('0013_identity_program_assignment','0014_idx_identity_program_assignment_pgm');` — then the
  next CR run would re-apply them. Not expected to be needed.
- The Lambda code change is backward-compatible (the runner is version-agnostic).

## 8. Cleanup command (human decision only)

```
npx cdk destroy Galaxy-dev-Identity --profile aws-toolkit
```

(foundational — Cognito user pool, Cedar policy store, DSQL migrations; destroys the identity
stack only, never the shared DSQL cluster which lives in Galaxy-dev-Foundation).

## 9. Findings handed off

- **DSQL behaviour drift (DESC):** accepted Dec 4, rejected Dec 23 (scratch-proven). Any bundle
  still carrying DESC-on-index-key would fail on a fresh cluster. The identity bundle is now clean;
  the notifications bundle re-sync is the parallel m-2674 task's scope. Noted in the board reply to
  m-2665.
- **Parity-test gap was real but wider than reported:** the bundle was missing 0013/0014 entirely
  (not just drifted on 0010). The dynamic-count test hardening prevents the next legitimate
  migration addition from reddening the suite.