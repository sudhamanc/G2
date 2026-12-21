# Deploy report: add-project-documents-and-notes (task 10.1)

**Status: BLOCKED on an app defect outside this change — deploy rolled back cleanly, nothing half-applied.**
Stage: deploy · agent: devops-engineer · date: 2026-12-21 · region: us-east-2 · profile: aws-toolkit

## 1. What was attempted

Deploy the project-documents additive deltas to dev by deploying `Galaxy-dev-ProjectManagement`
(`--exclusively`, so the drifted dependency stacks were not touched). Human pre-approved `cdk deploy`.

### Preflight — all green
- `aws sts get-caller-identity` — account 203407759531, `AccountFullAccessRole`, credentials valid.
- `aws freetier get-account-plan-state` — `accountPlanType: FREE`, `ACTIVE`.
- `CDKToolkit` bootstrap present in us-east-2 (`CREATE_COMPLETE`).

### Synth + cdk-nag — clean
- `npx cdk synth` — synthesized, **nag-clean** (no `AwsSolutionsChecks` errors/warnings). The only
  annotation is the pre-existing `Orchestration/PlanItemFunction` durability INFO (not this stack).
- `infra/test/project-management-stack.test.ts` — **56/56 pass** (jest).
- Migration-bundle parity test `test_bundled_sql_is_byte_identical_to_service_migrations` — **was RED,
  now green (11/11)** after the re-sync in §3.

### Diff review — additive-only, no live-resource replacement
`cdk diff Galaxy-dev-ProjectManagement` (changeset-accurate). For the target stack:
- **Additive `[+]`:** `DocumentPolicySeed` CR + its function/role/provider/log-group (RC-PD-1 seed-once),
  `HubRegistrationFlowback` CR + `ProjectFlowbackQueue`/`Dlq`/`QueuePolicy` + `ProjectFlowbackConsumerFunction`
  + ESM + log-group/role (these ride from the already-merged `add-pm-assignment-and-checklists` infra, 65d3aa70 —
  additive, no live data), `FlowbackQueueUrl` output.
- **Modified `[~]` (no replacement):** `DocumentsBucket` += 1-day staging lifecycle rule; router execution role
  += prefix-scoped `project-documents/*` + `project-documents-staging/*` grants + exact-ARN `ssm:GetParameter`;
  `ProjectManagementApiFunction` code zip + `GALAXY_AUTH_AUDIENCE` **extended** (notifications M2M client added,
  none removed); `MigrationFunction`/`HubRegistrationFunction`/consumer code zips; `Migrations` CR contentHash.
- **No `[-]` deletions, no live-resource replacements.** The `Migrations` CR "may be replaced" is the established
  idempotent re-run pattern (ledger-guarded), not a data-loss replacement.
- Dependency stacks (EventHub, CpqSimulator, PartySimulator, ProductOrdering) show pre-existing drift from other
  changes — **not deployed** (`--exclusively`).

## 2. The failure

`cdk deploy Galaxy-dev-ProjectManagement --exclusively` failed at the **Migrations custom resource** and
CloudFormation **rolled the stack back automatically** (`UPDATE_ROLLBACK_COMPLETE`).

MigrationFunction log (`Galaxy-dev-ProjectManagement-MigrationFunctionLogGroup…`):

```
psycopg.errors.FeatureNotSupported: ALTER TABLE ADD COLUMN with constraint not supported
LINE 10:   ADD COLUMN execution_readiness text NOT NULL DEFAULT 'pend...
```

**Root cause:** `services/project-management/migrations/0029_project_owner_and_readiness.sql` (from
`add-pm-assignment-and-checklists`) uses `ADD COLUMN … NOT NULL DEFAULT`, which **Aurora DSQL rejects**.
`0115_project_appointment_source_columns.sql` (from `add-appointment-flowback`) uses the identical construct and
would fail identically. This is an **app defect in `services/**` (owner: backend-developer)** — not infra.

### Rollback verified clean — no leaked resources
- SSM `/galaxy/dev/project-management/document-policy` → `ParameterNotFound` (seed CR rolled back; nothing seeded).
- `ProjectFlowback*` SQS queues → none (deleted by rollback).
- Stack events: every new resource `DELETE_COMPLETE`; stack back to its pre-deploy state.
- `schema_migrations` ledger records a version **only after a committed migration**, so 0029 left **no** ledger
  entry — a post-fix retry applies cleanly. Nothing is half-applied.

## 3. Why it surfaced now (and the infra fix I made)

The infra migration bundle (`infra/lambda/project-management-migrations/.../sql/`) was **stale** — last synced at
65d3aa70 (appointment-flowback, 12-16). Migrations merged afterwards were never bundled and had never hit dev DSQL:
- `0029–0050` (add-pm-assignment-and-checklists), `0060–0073` (this change), `0090–0091` (entity-audit-trail).

I **re-synced the bundle** byte-identically from `services/project-management/migrations/` + `outbox/`
(commit **c6bc31db**); the parity test is green. The bundle is the correct mirror of `services/` regardless of the
defect. **Process gap (raised to factory, board m-2589):** the parity test is not part of any build gate, so three
changes shipped PM migrations without re-syncing and nothing caught it.

I also fixed the m-2580 review nit (commit **4f503799**): the `DocumentPolicySeed` contentHash comment now states
the actual seed-once behavior (Update is a no-op).

## 4. Defect routed (board m-2589, owner backend-developer)

Fix per the **b6fba9f2 / m-2535** precedent (same class, product/service-catalog): drop `NOT NULL`/`DEFAULT` from
the `ADD COLUMN` (column stays nullable) and land the default via a **separate idempotent backfill** migration
(`UPDATE … SET col = '<default>' WHERE col IS NULL`) — DSQL rule 9 (one DDL per transaction, never mix DDL+DML).
- `0029` `execution_readiness` → feeds 0050's CHECK + `readyForExecution`; confirm NULL-vs-'pending' domain semantics.
- `0115` `source` → feeds 0116's CHECK + 0117's ASYNC VALIDATE; backfill to `'native'` so async validation succeeds.
- Verify `0031`'s `ALTER COLUMN owner DROP NOT NULL` against dev DSQL (unverified construct; no catalog precedent).

**Already safe (do not change):** `0031/0050/0116` `ADD CONSTRAINT … CHECK … NOT VALID` + `0117` `ALTER TABLE ASYNC
… VALIDATE CONSTRAINT` match the product-catalog 0013/0014 precedent that deployed green — DSQL supports them.
`0090`'s "CREATE TYPE" grep hit is a comment. The pd migrations `0060–0073` are clean.

## 5. Endpoints / outputs / smoke

- **Endpoints:** unchanged from the prior deploy (the stack rolled back to its pre-deploy state; `infra/cdk-outputs.dev.json`
  was **not** touched — deploy ran without `--outputs-file`, per m-2515; the merge script will refresh it on success).
- **Smoke (task 10.1 sequence):** **not run** — blocked on the deploy. The sequence (reject 30 MB → accept PDF →
  version 2 → note create/delete → `GET /documentRequirementStatus` incl. fail-closed 503 → SSM policy edit within TTL)
  will run after a successful redeploy.
- **Demo dry-run (`docs/demo/add-project-documents-and-notes.md`):** **not run** — blocked on the deploy.

## 6. Idle-cost assessment

**No new resources are running.** The stack rolled back to its pre-deploy state; the SSM parameter, flowback
queue/consumer and seed function were all deleted by the rollback. There is **no hourly/idle cost** introduced by
this attempt. (The additive resources that will land on a successful deploy — SQS queue + DLQ, Lambda functions,
SSM parameter, lifecycle rule — are all scale-to-zero / Free-plan; no hourly-charged service.)

## 7. Rollback notes & cleanup

- **Rollback:** already done automatically by CloudFormation; verified clean (§2). No action needed.
- **Cleanup command:** none — nothing to clean up (stack is in its pre-deploy state). When the deploy succeeds, the
  cleanup command for this change's resources is `npx cdk destroy Galaxy-dev-ProjectManagement --profile aws-toolkit`
  (removes the stack; the seed CR deletes the SSM parameter with it; documents/notes data is disposable demo data).

## 8. Retry plan (after backend-developer fixes 0029/0115)

1. Re-sync the bundle (`cp services/project-management/migrations/*.sql services/project-management/outbox/*.sql
   infra/lambda/project-management-migrations/src/galaxy_project_management_migrations/sql/`); parity test green.
2. `npx cdk synth` (nag-clean) → `cdk diff` (additive-only) → `cdk deploy Galaxy-dev-ProjectManagement --exclusively`.
3. Confirm `0060–0073` applied via the `schema_migrations` ledger + the SSM document-policy parameter seeded.
4. Refresh `infra/cdk-outputs.dev.json` via `node scripts/merge-cdk-outputs.mjs Galaxy-dev-ProjectManagement`
   (**merge, never clobber** — m-2515).
5. Run the task-10.1 smoke + the demo dry-run; tick task 10.1.