# Deploy report — add-notification-service (dev, us-east-2)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-23
**Account:** 203407759531 · **Region:** us-east-2 · **Profile:** aws-toolkit
**Tasks:** 11.1, 11.2 · **Verdict:** **CHANGES_REQUESTED** (blocked — see below)

## Verdict

The deploy is **blocked by a migration-SQL defect that is outside the devops
write scope** (`services/notifications/migrations/**`, owner backend-developer,
raised as board **m-2659**, severity blocker). `Galaxy-dev-EmailCaptureSimulator`
deployed **CREATE_COMPLETE**; `Galaxy-dev-Notifications` cannot complete — its
migrations custom resource fails and CloudFormation rolls back cleanly every
attempt. Two genuine defects were found; **one is fixed (infra, my scope)** and
**one is handed to its owner (app SQL)**. Tasks 11.1/11.2 are **not** ticked and
the task-11.2 smoke has **not** run (it is deploy-gated).

## Stack statuses (final)

| Stack | Status | Note |
|---|---|---|
| Galaxy-dev-EmailCaptureSimulator | **CREATE_COMPLETE** | deployed on the first attempt; capture API + API-key secret provisioned |
| Galaxy-dev-Notifications | **ROLLBACK_COMPLETE** | blocked at the migrations CR; CFN rolled back cleanly (no partial resources) on every attempt |

All other `Galaxy-dev-*` stacks are untouched by this change (the notifications
stack only reads their APIs/events). The identity-access split
(`Galaxy-dev-IdentityAccess`, task 8.4 / m-2029) was **already deployed** on dev
and was **not** re-deployed here, per the dispatch note.

## Defects found during the deploy

### 1. FIXED (infra — my scope): no OCC retry on `sys.wait_for_job`

The first failure was a **transient** DSQL serialization conflict:
`psycopg.errors.SerializationFailure: system setting has changed (OC002)`,
raised inside `sys.wait_for_job` while the async index job concurrently mutates
`sys.jobs`. The bundled migration runner
(`infra/lambda/notifications-migrations/src/galaxy_notifications_migrations/migrate.py`)
had **no retry** on that idempotent wait.

**Fix (commit `b756aad6`, main):** bounded jittered retry (6 attempts,
0.5s→8s backoff — galaxy-dsql rule 2) around the `CALL sys.wait_for_job`,
catching `SerializationFailure`, plus two unit tests (transient conflict
retried; persistent conflict surfaces after the bound). 14 bundle tests pass;
ruff check / format / mypy --strict clean; `cdk synth` nag-clean. **Verified
working live:** the re-deploy got *past* the async waits that had failed with
OC002 and reached the SQL defect below. The same gap in py-common + the 13 other
bundled runners is raised separately as **m-2660** (minor, latent — not fixed
here). Review-request **m-2661** (code-reviewer).

### 2. BLOCKER (app SQL — backend-developer's scope): DSQL-incompatible migrations

After the OC002 fix, the migration advanced to the index DDL and failed with
`psycopg.errors.FeatureNotSupported: specifying sort order not supported for
index keys`. Root cause — **`DESC` sort order on index keys**, which DSQL does
not support:

- `services/notifications/migrations/0006_idx_notification_owner_created.sql:3`
  — `ON notification (recipient_user_id, created_at DESC)`
- `services/notifications/migrations/0016_idx_unresolved_created.sql:2`
  — `ON notification_unresolved_resolution (created_at DESC)`

**Why it slipped through:** task 2.1 verified the migrations "against the local
DSQL container" — but per the galaxy-dsql skill that container is **PostgreSQL**,
which allows `DESC` on index keys. DSQL is stricter; local-Postgres verification
cannot catch DSQL-only limits.

**Evidence narrows the fix (board m-2662):** the migration runs 0001→0018 in
order and failed at **0006**, so **0001–0005 applied successfully on the real
DSQL cluster** — including `0001`'s four `CHECK (jsonb_typeof(...) = ...)`
constraints. **0001 is confirmed fine; no change needed.** The only *confirmed*
defect is the `DESC` sort order (0006/0016).

**Still unverified:** `0007_idx_notification_owner_unread.sql` — the partial
index `... WHERE channel = 'in-app'`. It sits *after* the 0006 failure point, so
it never ran; no live evidence either way. Recommendation (m-2659): confirm DSQL
supports partial indexes (and ideally run all 18 against a throwaway **real**
DSQL cluster) so any remaining DSQL-incompatible construct surfaces in one pass
rather than one deploy cycle at a time.

**Fix path (owner backend-developer):** drop the `DESC` (DSQL indexes carry no
sort order; queries do their own ORDER BY), verify 0007/0001 against real DSQL.
Then devops re-syncs the bundle
(`cp services/notifications/migrations/*.sql
infra/lambda/notifications-migrations/src/galaxy_notifications_migrations/sql/`
— the parity test enforces byte-identity), re-runs the bundle tests, and
re-deploys `Galaxy-dev-Notifications`.

## Smoke (task 11.2)

**Not run** — deploy-gated. The smoke script is written and committed
(`scripts/smoke_notifications_deploy.py`; verification is deploy-gated): the six
seeded rules with at-risk disabled, no-token → TMF 401, non-admin rule create →
403, the jeopardy-propagation leg (event → assigned PM's in-app notification
within the bound + captured email), and the on-demand sweep leg. It will run
against the outputs file once the stack is green, followed by the test-engineer's
real-AWS suite (task 9.3).

## Cost check

No hourly-charged service is added by this change: scale-to-zero Lambdas,
serverless DSQL (scale-to-zero), on-demand DynamoDB, SQS, EventBridge, API
Gateway HTTP, and the usage-billed capture simulator. Idle cost stays ≈ $0.
(The blocked `Galaxy-dev-Notifications` stack rolled back — it holds no
resources; `Galaxy-dev-EmailCaptureSimulator` is usage-billed only.)

## Rollback / cleanup notes

- `Galaxy-dev-Notifications` is `ROLLBACK_COMPLETE` — **no partial resources**;
  nothing to clean up. A future successful deploy recreates it.
- `Galaxy-dev-EmailCaptureSimulator` is `CREATE_COMPLETE`. If the change is
  abandoned, teardown is `npx cdk destroy Galaxy-dev-Notifications
  Galaxy-dev-EmailCaptureSimulator --profile aws-toolkit` plus the runbook §5
  additive-entry reverts (ComponentIdentities registry entry, Identity Cedar
  actions/policies, the audience props, the capture API-key secret).
- The OC002 retry fix (`b756aad6`) is a standalone, tested infra improvement —
  it stands on its own regardless of the SQL outcome.

## Next

1. **backend-developer** fixes the migration SQL (m-2659): drop `DESC` in
   0006/0016; verify 0007/0001 (and ideally all 18) against a real DSQL cluster.
2. **devops-engineer** re-syncs the bundle, re-runs the bundle tests, re-deploys
   `Galaxy-dev-Notifications`, runs the task-11.2 smoke, ticks 11.1/11.2, and
   updates this report with endpoints + smoke results.
3. Then **test-engineer** runs the task-9.3 real-AWS suite; the change archives.