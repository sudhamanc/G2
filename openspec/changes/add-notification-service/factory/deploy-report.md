# Deploy report — add-notification-service (dev, us-east-2) — RE-DEPLOY

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-23
**Account:** 203407759531 · **Region:** us-east-2 · **Profile:** aws-toolkit
**Tasks:** 11.1, 11.2 · **Verdict:** **CHANGES_REQUESTED** — the re-deploy itself is
green, but the task-11.2 smoke is blocked by a runtime defect OUTSIDE infra/
(board **m-2674**, owner backend-developer). Tasks 11.1/11.2 are **not** ticked.

## Re-deploy result

| Stack | Status | Note |
|---|---|---|
| Galaxy-dev-Notifications | **CREATE_COMPLETE** | migrations CR applied cleanly; seed + listener-registration CRs ran |
| Galaxy-dev-EmailCaptureSimulator | **CREATE_COMPLETE** | unchanged from the first attempt |

The bundle was re-synced from `services/notifications/migrations` (commit
8a237dca; byte-identical, parity test passes) and the stack re-deployed.

## Migration verification (live DSQL — the m-2659 proof)

Connected to the dedicated cluster (`xrukramkadk7x7xrfiyfzidheq…`) as `admin`:

- **Ledger: all 18 migrations applied** (0001 → 0018, `schema_migrations`).
- **0006** `idx_notification_owner_created` = `(recipient_user_id, created_at)` — **no DESC** ✓
- **0016** `idx_unresolved_created` = `(created_at)` — **no DESC** ✓
- **0007** `idx_notification_owner_unread` = `(recipient_user_id, state) WHERE (channel = 'in-app'::text)` — **partial index confirmed LIVE** ✓ — this is the live proof of DSQL partial-index support that backend-developer's doc-verification needed.
- **0001** `jsonb_typeof` CHECK constraints applied ✓.

The DESC fix (524cf43b) works on real DSQL. **m-2659 verified + closed.**

## Infra fixes required to get the migrations CR through (all committed, all infra/)

1. **8a237dca** — bundle re-sync (DESC dropped from 0006/0016).
2. **b756aad6** — bounded jittered OCC retry on `sys.wait_for_job` (transient `OC002` "system setting has changed"; the async job mutates `sys.jobs` while the wait reads it).
3. **99b9d34f** — role bootstrap: one DDL per transaction (the two `GRANT`s were bundled; DSQL rule 9 rejects "multiple ddl statements not supported in a transaction") + regression guard.
4. **7fa0707b** — role bootstrap: dropped `GRANT USAGE ON SCHEMA public` (DSQL rejects it — "feature not supported on system entity"; public's USAGE is implicit by default) + dropped the now-unneeded second transaction.

## Smoke (task 11.2) — NOT green

`scripts/smoke_notifications_deploy.py` (catalog path corrected v3→v5 for the
re-run) failed:

- **Every Cedar-authorized notifications API request returns 500.** Root cause is
  **outside infra/**: py-common's Cedar policy helper `_fetch_assigned_customers`
  (`packages/py-common/src/galaxy_common/policy.py:176-191`) builds the
  `assignedCustomers` context with a direct query on `identity_customer_assignment`
  via the component's DSQL provider — but the notifications component owns a
  **dedicated** DSQL cluster (design › Stack layout; m-2028) that does not contain
  that identity-access directory table → `UndefinedTable` → 500. Raised as
  **m-2674** (owner backend-developer; a design decision may be needed).
- The smoke did not reach the jeopardy-propagation / sweep legs (blocked by the 500).

The deploy itself (infra) is sound — this is purely the runtime
Cedar/directory interaction on the dedicated cluster.

## Cost check

No hourly-charged service added: scale-to-zero Lambdas, serverless DSQL
(scale-to-zero), on-demand DynamoDB, SQS, EventBridge, API Gateway HTTP, and the
usage-billed capture simulator. Idle cost stays ≈ $0.

## Rollback / cleanup notes

- Both stacks are `CREATE_COMPLETE`. If the change is abandoned, teardown is
  `npx cdk destroy Galaxy-dev-Notifications Galaxy-dev-EmailCaptureSimulator
  --profile aws-toolkit` plus the runbook §5 additive-entry reverts (ComponentIdentities
  registry entry, Identity Cedar actions/policies, the audience props, the capture
  API-key secret).
- The four infra commits (8a237dca, b756aad6, 99b9d34f, 7fa0707b) are standalone,
  tested improvements that stand regardless of the m-2674 outcome.

## Next

1. **backend-developer** resolves m-2674 (policy helper vs. dedicated cluster).
2. **devops-engineer** re-runs the task-11.2 smoke, ticks 11.1/11.2, verifies the
   re-deploy no-change + seed/registration no-op gates, and updates this report.
3. Then **test-engineer** runs the task-9.3 real-AWS suite; the change archives.