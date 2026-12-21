# Deploy report — add-catalog-effective-dates-and-promotion (tasks 12.1 + 12.2)

**Verdict: CHANGES_REQUESTED (deploy-3)** — the re-deploy **succeeded**: both catalog
stacks are UPDATE_COMPLETE and migrations `0011`–`0029` (product) / `0025`–`0054`
(service) are in the `schema_migrations` ledger, including the VALIDATE CONSTRAINT jobs
and the rule-head copy-swap; cdk-nag clean; no live-resource replacement at any point.
**Task 12.1 is met.** The 12.2 dev smoke ran verbatim and passed **31/34** — the three
failures are **two app defects in `services/**` (backend-developer scope)**: the expiry
sweep's keyset cursor compares a uuid column to `""` (both catalogs; the scheduled sweep
fails every run), and the service-catalog promotion apply binds `environment` into a
timestamptz parameter. Neither is infra, migration SQL, or the smoke harness. Task 12.2
is **not** met until those are fixed and the smoke re-run green (§5.2).

Two NEW infra defects were found and fixed in scope during this run (deploy-2 migration-CR
timeout 5→15 min; deploy-3 migration-runner async-DDL resume trap); neither involved a
DSQL rejection of the fixed migration SQL.

- Date: 2026-12-21 (UTC)
- Account/region: 203407759531 / us-east-2, profile `aws-toolkit` (FREE plan, ACTIVE)
- Deploy command: `npx cdk deploy Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog
  --exclusively --profile aws-toolkit --require-approval never` (no `--outputs-file`,
  per m-2515 merge pattern — `infra/cdk-outputs.dev.json` untouched, 24 stacks)

## 1. Preflight

| Check | Result |
|---|---|
| `aws sts get-caller-identity` | OK (AccountFullAccessRole, 203407759531) |
| `aws freetier get-account-plan-state` | FREE / ACTIVE, credits remaining |
| CDKToolkit bootstrap (us-east-2) | CREATE_COMPLETE |
| Prerequisite stacks (Foundation, Identity, ComponentIdentities, EventHub) | all healthy |

## 2. Bundle re-sync + synth + diff gate

- Re-synced `infra/lambda/{product,service}-catalog-migrations` SQL from `services/**`
  (commit 53770eb3: the FIXED `NOT VALID`-suffix form in 0013/0017/0027/0031/0039).
  Byte parity verified (`cmp` on every `services/**` migration file); bundle parity
  tests green (13 + 13 passed at re-sync time).
- `npx cdk synth`: clean, **cdk-nag clean** (only the pre-existing Orchestration
  durability annotation, unrelated).
- `npx cdk diff` (read-only change sets): Foundation / Identity / ComponentIdentities
  **no differences**. EventHub differences belong to OTHER changes (out of scope,
  excluded by `--exclusively`). Catalog stacks **additive only** — 3 Cedar policies
  each, expiry-sweep Lambda + role + log group + Scheduler schedule + scheduler role,
  and the migration/seed/API bundle code updates. **No live-resource replacements or
  deletions** (diff gate: zero `[-]` entries on every attempt).
- Idle-cost assessment: none — all on-demand Lambdas + Scheduler rate schedules
  (free tier). No hourly resources.

## 3. Deploy attempts (three; the first two failed on infra defects, both fixed)

### deploy-2 (first attempt this run) — ProductCatalog OK, ServiceCatalog rolled back

- `Galaxy-dev-ProductCatalog`: **UPDATE_COMPLETE** — migrations `0011`–`0029` in the
  ledger (incl. VALIDATE jobs 0014/0018), with the fixed `NOT VALID` suffix SQL.
- `Galaxy-dev-ServiceCatalog`: **UPDATE_ROLLBACK_COMPLETE** — the migration-CR Lambda
  (**5-minute timeout**) timed out mid-batch: `0025`–`0040` committed, `0041`–`0054`
  pending. The ledger is version-keyed and idempotent → no partial DDL, no live-resource
  replacement; the retry resumes where it stopped.
- **Fix (infra scope):** both catalog migration functions raised `Duration.minutes(5)`
  → `Duration.minutes(15)` (in-place update; the 10.5 gate measured ~19 min for 83
  migrations — async index/validate jobs are 30–60 s each on the free-plan cluster).
  Jest 61 passed; the service batch (30 migrations) needs the headroom.

### deploy-3 — the runner resume trap (root cause of the permanent failure)

- The retry failed with `psycopg.errors.DuplicateTable: relation
  "idx_sc_promotion_family_state" already exists` at migration `0051` — **every retry
  failed identically** (the CR could never succeed).
- **Root cause (verified against the live dev cluster):** the migration runner's
  async-DDL sequence is **non-atomic**: (1) `CREATE INDEX ASYNC` commits (the job
  creates the index), (2) the runner waits 30–60 s for the job, (3) only THEN records
  the version in `schema_migrations`. deploy-2's timeout landed inside the step-2 wait
  window: the index **existed** but `0051` was **unrecorded**. Every retry re-executed
  the statement → DuplicateTable → permanent failure. Evidence: `pg_indexes` had
  `idx_sc_promotion_family_state` while the ledger stopped at `0050`.
- **Fix (infra scope — `infra/lambda/{product,service}-catalog-migrations`):** the
  runner now catches duplicate-object errors (SQLSTATE 42P07/42710/42701) on
  `CREATE [UNIQUE] INDEX` / `ADD CONSTRAINT` statements, **proves the object exists**
  via `pg_indexes` / `pg_constraint`, records the version and continues. A duplicate
  error with NO existing object still re-raises. 3 new resume tests per bundle
  (16 + 16 passed). **Verified against the live dev cluster before redeploying:** the
  fixed runner self-healed the stuck state — `0051` recorded via the resume path,
  `0052`–`0054` applied fresh.
- Board: m-2553 (timeout finding, @technical-designer), m-2554 (red-flag to
  backend-developer — **py-common `galaxy_common.db.migrate` and the other components'
  migration bundles carry the identical non-atomic sequence**; the catalog bundles'
  `migrate.py` is the reference fix).

### deploy-3 result — SUCCESS

| Stack | Status |
|---|---|
| Galaxy-dev-ProductCatalog | **UPDATE_COMPLETE** |
| Galaxy-dev-ServiceCatalog | **UPDATE_COMPLETE** |

Deployment time 68.9 s (ServiceCatalog); total 150.9 s.

## 4. Migration ledger verification (task 12.1 exit criteria)

Queried the shared `schema_migrations` ledger on the live dev DSQL cluster
(25ui3v6nlfd2mtvpbwljdyjvfa) after the deploy:

- **product-catalog `0011`–`0029`: 19/19 present** — environment column + backfill,
  the `NOT VALID` suffix checks (0013/0017), the **VALIDATE jobs** (0014/0018),
  valid_from/valid_to columns, the widened unique key (0019/0020), the async indexes
  (0021/0022/0026/0027/0028/0029), `product_promotion_request` + family guard (0023/0024),
  `product_catalog_audit_record` (0025).
- **service-catalog `0025`–`0054`: 30/30 present** — the same shape for service specs
  and rules, the **VALIDATE jobs** (0028/0032/0040), the rule-head re-key (0037–0043),
  the **rule-head copy-swap** (0044–0047: `service_catalog_rule_head_v2` created,
  backfilled, old table dropped, renamed — verified live: `service_catalog_rule_head`
  carries `environment` with 63 rows carried over), `service_catalog_promotion_request`
  + family guard (0048/0049), `service_catalog_audit_record` (0050), the async indexes
  (0051–0054 — 0051 recorded via the new resume path).
- cdk-nag clean (synth gate above).

## 5. Smoke (task 12.2)

`scripts/smoke-catalog-promotion.py` — the design › Migration Plan step 3 matrix run
verbatim per catalog (product + service): validFrom-future activation 409 naming the
date; prod authoring 403; promotion create 201 pendingApproval; self-approve 409;
non-admin approve 403; approve 200 promoted + target active + predecessor retired;
hub listener receives the PromotionStateChangeEvent (subject = request id,
correlationid present, no orderid); rollback → predecessor active; audit
filter/paginate; PATCH/DELETE audit → 405; sweep invocation retires an expired active
version with exactly one state-change event. Tokens via Cognito USER_PASSWORD_AUTH
(seeded users + a generated second admin, secrets from Secrets Manager at run time;
TM-06). Listener leg uses the proven source-prefix query + rule-activation probe.

**Results: 31/34 checks passed** (run `ac74c57a`, 2026-12-21). The three failures
are **two app defects in `services/**` (backend-developer scope)** — not infra, not
migration SQL, not the smoke harness. The deploy and the migration ledger are fully
green; the defects are in the application code paths the smoke exercises. **RESOLVED —
fixed in `424530e4`, stacks redeployed and the full matrix re-run 56/56 green; see §5.3.**

### 5.1 Smoke results

**product-catalog — 24/26 checks passed.** All governance checks green:

| # | Check | Result |
|---|---|---|
| 1 | validFrom-future activation → 409 naming the date | ✅ `409 … validFrom 2026-12-28T04:51:05+00:00 has not passed yet NotYetEffective` |
| 2 | create naming `prod` → 403 | ✅ `403 Forbidden` |
| 3 | promotion create → 201 `pendingApproval` | ✅ |
| 4 | self-approval → 409 | ✅ `SelfApprovalDisallowed` |
| 5 | non-admin approval → 403 | ✅ `403 Forbidden` |
| 6a/b/c | approval → 200 `promoted`; target `active`; predecessor `retired` | ✅ |
| 7 | listener receives `PromotionStateChangeEvent` (subject = request id, correlationid, no orderid) | ✅ |
| 8a/b | rollback → 200 `rolledBack`; predecessor `active` again | ✅ |
| 9a/b | audit filter by entityId + paginate (X-Total-Count/X-Result-Count) | ✅ actions `promotionCreated/promotionApproved/promotionRolledBack` |
| 10a/b | PATCH / DELETE audit → 405 | ✅ |
| 11a/b | expired version created + `active` before sweep | ✅ |
| 11c/d/e | **sweep retires the expired version with one event** | ❌ **app defect D-1** (below) |

**service-catalog — baseline create + lifecycle green; promotion apply blocked by app
defect D-2.** The baseline spec create (CFS), draft → test → active all passed. The
baseline **promotion approve 500s** (defect D-2), which cascaded — the remaining
service-catalog checks (6–11) did not run.

### 5.2 App defects found by the smoke (owner: backend-developer)

**D-1 — expiry sweep keyset cursor compares a uuid column to `""` (BOTH catalogs).**
`query_expired_batch` runs `… AND id > %s …` with `cursor=""` for the first batch;
`''` is not a valid uuid → `psycopg.errors.InvalidTextRepresentation: invalid input
syntax for type uuid: ""`. The **scheduled** sweep (rate 15 min) fails identically on
every run since deploy-3 (CloudWatch
`Galaxy-dev-ProductCatalog-ProductCatalogExpirySweepFunctionLogGroup…`, three ERROR
entries in a 30-min window: one manual + two scheduled). The sweep has never retired
anything on real DSQL.
- `services/product-catalog/src/product_catalog/repository.py:241` (`_SELECT_EXPIRED_BATCH`), invoked with `cursor=""` at `sweep.py:113`.
- `services/service-catalog/src/service_catalog/repository.py:1644` (`_SELECT_EXPIRED_BATCH`), `query_expired_batch:1658` — same shape.
- Fix direction: the first batch must not compare `id > ''` — pass `cursor=None` and branch the SQL (`(%s::uuid IS NULL OR id > %s::uuid)`), or use a sentinel minimum-uuid, or a dedicated first-page query.

**D-2 — service-catalog promotion apply binds `environment` into a timestamptz
parameter.** `copy_specification` (`_INSERT_SPEC_COPY`,
`services/service-catalog/src/service_catalog/repository.py:1379`, executed at `:1459`)
passes a mis-aligned parameter tuple: `environment` (`"dev"`) lands in the `valid_from`
slot → `psycopg.errors.InvalidDatetimeFormat: invalid input syntax for type timestamp
with time zone: "dev"` (parameter `$10`). The product-catalog equivalent is correct
(its promotion apply passed 6a/b/c), so this is a service-catalog-only binding bug.
- Evidence: service-catalog API Lambda log, correlation_id `d2bd9289-4188-4a80-9d16-3f9aea6cfb28`, `promotions.py:1024 _apply_spec_promotion → repository.py:1459 copy_specification`.
- Fix direction: align the `_INSERT_SPEC_COPY` parameter tuple with the column list
  (`… service_role, 'active', fulfillment_pattern_id, environment, valid_from, valid_to`).

**Risk note:** the service-catalog checks 6–11 did not run (D-2 cascade). After D-2 is
fixed and the stacks redeployed, the full service-catalog matrix must be re-run — and
D-1 means the service-catalog sweep (check 11) will also fail until fixed.

### 5.3 Re-deploy + re-smoke after the D-1/D-2 fix (deploy-4, 2026-12-21) — GREEN

Fixes landed in commit `424530e4` (backend-developer, board m-2556/m-2560): D-1
first-batch sweep query without the `id >` predicate (cursor=None, later pages
keyset-paginated) in both catalogs; D-2 `copy_specification` effective-date row
indices corrected (row[10]/row[11]). Services/** only — the API/ExpirySweep/
ContentSeed functions bundle directly from `services/**`, so the redeploy carries
the fix; the `infra/lambda/*-migrations`/`*-seed` bundles are untouched by the commit.

- **Preflight:** `sts get-caller-identity` OK (AccountFullAccessRole, 203407759531);
  plan FREE/ACTIVE; both stacks `UPDATE_COMPLETE` before the redeploy.
- **Synth:** nag-clean. **Diff gate:** additive-only — Lambda code zips for
  ProductCatalogApiFunction, ProductCatalogExpirySweepFunction,
  ServiceCatalogApiFunction, ServiceCatalogExpirySweepFunction + both ContentSeed
  functions, and the idempotent ContentSeed CR contentHash. **Zero resource
  replacements or deletions.** (The diff also shows pre-existing EventHub drift from
  other changes — integrationhub/notifications audiences, `hub_outbox` — left
  untouched via `--exclusively`.)
- **Deploy:** `npx cdk deploy Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog
  --exclusively --profile aws-toolkit --require-approval never` (human pre-approved).
  Both stacks `UPDATE_COMPLETE` (ProductCatalog ~75 s, ServiceCatalog ~27 s). Outputs
  file refreshed via `scripts/merge-cdk-outputs.mjs` (24 stacks preserved, per m-2515).
- **Re-smoke (full 12.2 matrix verbatim, `uv run python scripts/smoke-catalog-promotion.py`):**
  **56/56 checks passed, exit 0** — every check for both catalogs, including the
  previously-failing legs:
  - product-catalog 11c/d/e: sweep invoked → `{"retired": 1, "skipped": 0}`, expired
    version `retired`, exactly one state-change event;
  - service-catalog checks 6–11 (never run before): approval → 200 `promoted`, target
    `active`, predecessor `retired`; listener received `PromotionStateChangeEvent`;
    rollback → predecessor `active`; audit filter/paginate; PATCH/DELETE → 405; sweep
    `{"retired": 1, "skipped": 1}` with exactly one state-change event.
  - Note (by design, per m-2560): a promoted copy whose `validTo` has passed is retired
    by the next sweep — the service-catalog sweep's `skipped: 1` reflects a prior
    expired row, expected behaviour.

**Task 12.2 exit criteria met: every smoke check passes for both catalogs.**

## 6. Rollback notes

CFN rolled back automatically on the two failed attempts; nothing to reverse. No live
data or resources were destroyed or replaced at any point (diff gate zero replacements
on every attempt; the ledger is version-keyed and idempotent). The new tables/columns
are inert if the code is reverted (the widened constraints accept the old dev-only
traffic unchanged — task 10.5 D2 equivalence). `infra/cdk-outputs.dev.json` untouched
(24 stacks; no `--outputs-file` used, per m-2515).

## 7. Cleanup command (if ever needed)

`npx cdk destroy Galaxy-dev-ProductCatalog Galaxy-dev-ServiceCatalog --profile aws-toolkit`

## 8. Next

- ~~backend-developer: fix the two app defects (§5.2)~~ **DONE** — commit `424530e4`;
  redeployed + full re-smoke **56/56 green** (§5.3). Catalog deploy gate (12.1 + 12.2)
  closed.
- **backend-developer** (m-2554): port the migration-runner resume-safety fix to py-common
  `galaxy_common.db.migrate` + the other components' migration bundles (the catalog
  bundles' `migrate.py` is the reference implementation).
- **test-engineer**: a mid-async-job-death regression case for the 10.5 suite (the gate
  did not simulate a timeout inside the async-job wait window).
- The smoke harness `scripts/smoke-catalog-promotion.py` is committed as the deploy-stage
  verifier; test-engineer may formalize it as a `cloud`-marked integration suite.