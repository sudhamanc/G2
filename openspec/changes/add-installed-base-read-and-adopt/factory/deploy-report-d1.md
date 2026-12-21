# Deploy report — D1 fix: product-ordering migration bundle re-sync (add-installed-base-read-and-adopt)

- **Stage:** deploy (blocker D1, board m-2473) · **Agent:** devops-engineer · **Date:** 2026-12-21
- **Commit:** `3c9243ce` — fix(infra): re-sync product-ordering migration bundle with 0024/0025 audit_record

## 1. What was wrong

The product-ordering DSQL migration deploy bundle
(`infra/lambda/product-ordering-migrations/src/galaxy_product_ordering_migrations/sql/`)
stopped at 0023. Migrations 0024 (`audit_record` table) and 0025
(`audit_record_entity_idx`, CREATE INDEX ASYNC) — added by
`add-entity-audit-trail` (3f605e11) — never reached the bundle, so the
`audit_record` table was absent from dev DSQL and every product-order
create/reject 500ed (`psycopg.errors.UndefinedTable` on the audit insert,
same-transaction with the state change). Same defect class as the
catalog bundle-parity fix (m-2279).

## 2. Stacks and status

| Stack | Action | Status |
|---|---|---|
| Galaxy-dev-ProductOrdering | `cdk deploy --exclusively` (migration bundle only) | ✅ UPDATE_COMPLETE |

Deployed with `--exclusively` on purpose: the dependency stacks
(EventHub, ProductCatalog, CpqSimulator, InventorySync) carry pending
changes from other queued work (the catalog deploy is queued behind this
one in the devops slot); pulling them in would have preempted the factory's
sequencing. The ProductOrdering stack's own diff was exactly the migration
bundle: `MigrationFunction` code S3Key + `Custom::GalaxyProductOrderingMigrations`
contentHash (`2a859db7a02cf57b` → `9bc2bffc5fd7b782`).

The migration custom resource ran as an **Update** (idempotent handler):
`schema_migrations` ledger applied 0024/0025 and waited on the 0025 async
index job (run duration ~26 s). CFN: stack + `Migrations` resource
UPDATE_COMPLETE.

## 3. Changes made (commit 3c9243ce)

1. Copied `services/product-ordering/migrations/0024_audit_record.sql` +
   `0025_idx_audit_record_entity.sql` into the bundle `sql/` dir — the bundle
   is now byte-identical with `services/product-ordering/migrations/` +
   `outbox/` (verified with `cmp` on every file; the delivered parity-test
   contract).
2. Updated the runner-behaviour test counts in
   `infra/lambda/product-ordering-migrations/tests/test_migrations.py`
   (25→27 files, 18→20 DDL statements, 11→12 async waits, handler
   `applied: 27`) — the counts were pinned to the pre-0024 bundle.

## 4. Verification (exit criteria)

1. **Bundle-parity test GREEN:** `uv run pytest tests/test_migrations.py -q`
   in `infra/lambda/product-ordering-migrations` → **12 passed**, including
   `test_bundled_sql_is_byte_identical_to_service_migrations` (was RED).
2. **Redeploy:** Galaxy-dev-ProductOrdering UPDATE_COMPLETE; migration CR
   applied 0024/0025 (logs + CFN events).
3. **Order writes succeed — 500s gone:**
   - `GALAXY_RUN_CLOUD_TESTS=1 … pytest tests/integration/test_installed_base_dev.py -k lifecycle_intake`
     → 3/4 pass (`active_entry_accepted_reference_recorded`,
     `unknown_entry_is_400`, `terminated_entry_is_400_naming_state` — all
     were D1+D3 failures, now green). Order creates return **201**; the
     create path writes its `audit_record` entry in the same DSQL
     transaction, so the 201s prove the table exists.
   - CloudWatch `Galaxy-dev-ProductOrdering-ProductOrderingApiFunction…`:
     **zero** `UndefinedTable` errors in the post-deploy window (the last
     ones are 01:05–01:09 UTC, pre-deploy).
   - Full installed-base suite re-run: **10/16 pass** (was 7/16).

## 5. Remaining failures (NOT D1 — other owners)

| Leg | Failure | Classification |
|---|---|---|
| 4 adoption legs (`valid_batch…`, `invalid_entry…`, `cancel_dispatched…`, `reject_scenario…`) | adoption dispatch fails | **D2** (backend + TD ruling — single `applyInventoryUpdate` operation vs simulator URL routing) |
| `…intake__timeout_is_503_retry_creates_one_order` | order create returns 201, expected 503 `InstalledBaseUnavailable` under the simulator `timeout` scenario | app-behaviour (intake's installed-base read not failing under the scenario; direct read-surface timeout leg passes) — backend-developer/test-engineer to rule |
| `…om_inv_04__new_lifecycle_order_accepted_original_unchanged` | 400: referenced product-spec version is `retired` in the dev catalog | **D3** family (catalog spec seeding/ruling; catalog deploy queued behind this one) |

## 6. Endpoints (unchanged, from outputs)

- ProductOrdering API: `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com`
- Intake queue: `galaxy-dev-product-ordering-intake` (us-east-2)

## 7. Idle-cost assessment

No new resources; no hourly/idle-cost resources introduced. The migration
function is on-demand (invoked only by the custom resource).

## 8. Rollback notes

The bundle re-sync is additive (two new migration files + test counts).
Rolling back the commit would re-stale the bundle but the already-applied
0024/0025 DDL stays in DSQL (the ledger is forward-only); a later re-sync
re-applies nothing. No stack replacement occurred.

## 9. Cleanup command (full change teardown, human decision)

```
cd infra && npx cdk destroy Galaxy-dev-ProductOrdering --profile aws-toolkit
```