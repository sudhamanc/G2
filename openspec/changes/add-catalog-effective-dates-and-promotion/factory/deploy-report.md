# Deploy report — add-catalog-effective-dates-and-promotion (tasks 12.1 + 12.2)

**Verdict: CHANGES_REQUESTED (deploy-2)** — the re-deploy after the m-2529 DEFAULT fix
got one migration further but hit a NEW app defect: DSQL rejects the `NOT VALID`
**position** in `ADD CONSTRAINT ... NOT VALID CHECK (...)`. `Galaxy-dev-ProductCatalog`
rolled back cleanly again (UPDATE_ROLLBACK_COMPLETE) at migration `0013`;
`Galaxy-dev-ServiceCatalog` was never touched. Root cause is app-scope (migration SQL),
owned by backend-developer — board thread **m-2538** carries the full evidence and the
exact fix. The m-2529 DEFAULT fix is **verified working** (0011 + 0012 are now in the
`schema_migrations` ledger).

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

## 2. Bundle re-sync + synth + diff gate

- Re-synced `infra/lambda/{product,service}-catalog-migrations` SQL from `services/**`
  (0011/0025/0037 now carry the fixed ADD COLUMN-no-DEFAULT). Bundle parity tests green
  (13 + 13 passed). The seed/API functions bundle directly from `services/**`, so the
  fixed `seed.py` rides along automatically — no separate seed-bundle edit needed.
- `npx cdk synth`: clean, **cdk-nag clean** (only the pre-existing Orchestration
  durability annotation, unrelated).
- `npx cdk diff` (read-only change sets): Foundation / Identity / ComponentIdentities
  **no differences**. EventHub differences belong to OTHER changes (out of scope, not
  deployed). ProductCatalog / ServiceCatalog **additive only** — 3 Cedar policies each,
  expiry-sweep Lambda + role + log group + Scheduler schedule + scheduler role, and the
  migration/seed/API bundle code updates (contentHash triggers re-run the idempotent CRs).
  **No live-resource replacements or deletions.**
- Idle-cost assessment: none — all on-demand Lambdas + Scheduler rate schedules
  (free tier). No hourly resources.

## 3. Deploy result — FAILED, rolled back (deploy-2)

`Galaxy-dev-ProductCatalog` failed at `Custom::GalaxyProductCatalogMigrations`,
migration `0013_product_spec_environment_check`:

```
psycopg.errors.SyntaxError: syntax error at or near "NOT"
LINE 4:   ADD CONSTRAINT ck_product_spec_environment NOT VALID
                                                     ^
```

**Root cause (verified against the live dev DSQL cluster, scratch table since dropped):**
DSQL's `ALTER TABLE` grammar lists the action as `ADD table_constraint NOT VALID` where
`table_constraint` is `[ CONSTRAINT name ] { CHECK ( expression ) | ... }` — `NOT VALID`
is a **suffix of the whole constraint**, not a prefix of `CHECK`. The migrations place it
between the constraint name and `CHECK`, which is a syntax error (standard PostgreSQL is
the same; the form was never valid). Live probe: current form → the exact SyntaxError;
`NOT VALID` after the CHECK expression → OK, and the follow-up
`ALTER TABLE ASYNC ... VALIDATE CONSTRAINT` job → OK.

### m-2529 DEFAULT fix VERIFIED WORKING

The ledger (`schema_migrations`, version-keyed) now records
`0011_product_spec_environment_column` and `0012_product_spec_environment_backfill` —
they were **not** recorded before this run. The DEFAULT-on-ADD-COLUMN blocker is gone;
the failure moved one migration further.

### Defect scope (m-2538) — 5 migration SQL files

`ADD CONSTRAINT <name> NOT VALID` on the line **before** `CHECK (...)`:

1. `services/product-catalog/migrations/0013_product_spec_environment_check.sql`
2. `services/product-catalog/migrations/0017_product_spec_valid_window_check.sql`
3. `services/service-catalog/migrations/0027_sc_spec_environment_check.sql`
4. `services/service-catalog/migrations/0031_sc_spec_valid_window_check.sql`
5. `services/service-catalog/migrations/0039_sc_rule_environment_check.sql`

Fix (one-token move per file): `NOT VALID` **after** the CHECK expression. The async
VALIDATE jobs (0014/0018/0028/0032/0040) and the runner's `sys.wait_for_job` (626a55c4)
are already correct. The migration tests pin the wrong string and must be updated in the
same change; `design.md:808`/`:817` pin the same wrong form (technical-designer sync).

### Stack state after failure (verified)

| Stack | Status |
|---|---|
| Galaxy-dev-ProductCatalog | UPDATE_ROLLBACK_COMPLETE (live = previous template) |
| Galaxy-dev-ServiceCatalog | UPDATE_COMPLETE (deploy stopped at ProductCatalog; untouched) |

No partial DDL: the failed statement was one DDL statement in one transaction; `0013`
was not recorded. Rollback deleted the newly created sweep resources and the 3 new Cedar
policies. **No live data or resources were destroyed or replaced.** The `0011`/`0012`
columns + backfill from this run persist (they are additive and inert).

## 4. Smoke (task 12.2)

**Not run** — blocked by the deploy failure above. The 12.2 matrix (design › Migration
Plan step 3) is ready to run verbatim once the stacks deploy; `docs/demo/add-catalog-
effective-dates-and-promotion.md` scripts the same steps.

## 5. Rollback notes

CFN rolled back automatically; nothing to reverse. `infra/cdk-outputs.dev.json` untouched
(24 stacks; no `--outputs-file` used). The `0011`/`0012` environment column + backfill
persist but are inert if the code is reverted.

## 6. Cleanup command (if ever needed)

`npx cdk destroy Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog --profile aws-toolkit`
(not applicable — stacks are in their previous healthy state).

## 7. Next

Backend-developer fixes the 5 migration SQL files + the pinned test assertions (m-2538);
technical-designer syncs `design.md:808`/`:817`. Then devops re-syncs the bundles,
re-runs synth + diff, redeploys, and runs the 12.2 smoke.