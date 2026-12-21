# Deploy report — add-catalog-effective-dates-and-promotion (tasks 12.1 + 12.2)

**Verdict: CHANGES_REQUESTED** — deploy of `Galaxy-dev-ProductCatalog` failed at the
migration custom resource; CloudFormation rolled back cleanly. Root cause is an app
defect (migration SQL DSQL-incompatible), owned by backend-developer. Board thread
**m-2529** carries the full evidence and fix plan.

- Date: 2026-12-21 (UTC)
- Account/region: 203407759531 / us-east-2, profile `aws-toolkit` (FREE plan, ACTIVE)
- Deploy command: `npx cdk deploy Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog
  --exclusively --profile aws-toolkit --require-approval never` (no `--outputs-file`,
  per m-2515 merge pattern)

## 1. Preflight

| Check | Result |
|---|---|
| `aws sts get-caller-identity` | OK (AccountFullAccessRole, 203407759531) |
| `aws freetier get-account-plan-state` | FREE / ACTIVE, credits remaining |
| CDKToolkit bootstrap (us-east-2) | CREATE_COMPLETE |
| Prerequisite stacks (Foundation, Identity, ComponentIdentities, EventHub) | all healthy |

## 2. Synth + diff gate

- `npx cdk synth`: clean, **cdk-nag clean** (no findings; the only annotation is the
  pre-existing Orchestration durability note, unrelated).
- `npx cdk diff` (read-only change sets):
  - Foundation / Identity / ComponentIdentities: **no differences**.
  - EventHub: differences exist but belong to OTHER changes (hub_outbox registry,
    audience additions) — out of scope here; not deployed. The deployed sweeper
    already registers `product_catalog_outbox` / `service_catalog_outbox`.
  - ProductCatalog / ServiceCatalog: **additive only** — 3 Cedar policies each
    (ManageReferenceData, DevOnlyAuthoringForbid, RollbackPromotion), expiry-sweep
    Lambda + execution role + log group + Scheduler schedule + scheduler role,
    migration-bundle code update (VALIDATE-job wait fix 626a55c4 + migrations
    0011–0029 / 0025–0054), API/seed bundle updates. **No live-resource
    replacements or deletions**; the Migrations/Seed CRs re-run via the
    contentHash trigger (m-2078 pattern) — the migration CR's Delete is a no-op.
- Idle-cost assessment: none — all on-demand Lambdas + Scheduler rate schedules
  (free tier). No hourly resources.

## 3. Deploy result — FAILED, rolled back

`Galaxy-dev-ProductCatalog` failed at `Custom::GalaxyProductCatalogMigrations`:

```
psycopg.errors.FeatureNotSupported: ALTER TABLE ADD COLUMN with constraint not supported
LINE 6: ALTER TABLE product_specification ADD COLUMN environment tex...
```

Migration `0011_product_spec_environment_column.sql` uses
`ADD COLUMN environment text DEFAULT 'dev'` — **DSQL does not support DEFAULT on
ALTER TABLE ADD COLUMN** (its ALTER TABLE page requires constraints via
`ADD CONSTRAINT ... NOT VALID`). The local-Postgres migration tests accept the
statement; this is exactly the gap task 10.5 (dev-DSQL cloud check, unticked) was
meant to catch.

Evidence: CloudWatch log group
`Galaxy-dev-ProductCatalog-MigrationFunctionLogGroup1F6A7B4E-NlttGaLuTo3H`,
stream `2026/12/21/...24adb663de304cd39244ffe5b02cdef8`, RequestId
`dc70ce3d-9ce2-46f9-8f66-3b5cb321a904`.

### Stack state after failure (verified)

| Stack | Status |
|---|---|
| Galaxy-dev-ProductCatalog | UPDATE_ROLLBACK_COMPLETE (live = previous template) |
| Galaxy-dev-ServiceCatalog | UPDATE_COMPLETE (deploy stopped at ProductCatalog; untouched) |

No partial DDL: the failed statement was one DDL statement in one transaction; the
`schema_migrations` ledger is unchanged (0011 was not recorded). Rollback deleted the
newly created sweep resources (Lambda, roles, log group, schedule, scheduler role) and
the 3 new Cedar policies. **No live data or resources were destroyed or replaced.**

## 4. Defect scope and fix (board m-2529)

Same defect in three statements, plus two seed INSERTs that rely on the column DEFAULT:

1. `services/product-catalog/migrations/0011_product_spec_environment_column.sql`
2. `services/service-catalog/migrations/0025_sc_spec_environment_column.sql`
3. `services/service-catalog/migrations/0037_sc_rule_environment_column.sql`
4. `services/product-catalog/src/product_catalog/seed.py` `_INSERT_SPEC` (no
   environment column; used for the agreement-demo + lifecycle-demo seeds)
5. `services/service-catalog/src/service_catalog/seed.py` `_INSERT_SPEC` (same)

Fix (owner backend-developer): drop `DEFAULT 'dev'` from the three ALTER statements
(the idempotent backfills 0012/0026/0038 already exist), pass `'dev'` explicitly in
the two seed INSERTs, update the migration-test assertions pinning the DEFAULT string
(e.g. `test_product_catalog_migrations.py:255`). Design sync: `design.md:802` (and
:213) pin the same unsupported statement — factory routing to technical-designer.

After the fix: re-sync the `infra/lambda/{product,service}-catalog-migrations`
bundles, re-run synth + diff gate, redeploy both stacks, then run the 12.2 smoke.

## 5. Smoke (task 12.2)

**Not run** — blocked by the deploy failure above.

## 6. Rollback notes

CFN rolled back automatically; nothing to reverse. The new tables/columns were never
created in dev. `infra/cdk-outputs.dev.json` untouched (24 stacks; no
`--outputs-file` used).

## 7. Cleanup command (if ever needed)

`npx cdk destroy Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog --profile aws-toolkit`
(not applicable — stacks are in their previous healthy state).