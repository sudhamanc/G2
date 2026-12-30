# Deploy report — scope-order-reads-to-assigned-customers (dev)

- Stage: deploy · Agent: devops-engineer · Date: 2026-12-30 (UTC)
- Run: `6e1b15d2-392b-4e67-82bf-357b0f0aa97d` (attempt 1)
- Assigned: tasks 10.1, 10.2
- Checkout: branch `change/scope-order-reads-to-assigned-customers` at
  `43163dd8eb545cfcb60b7734ef284fd1d245769e` (`43163dd8`: implementation
  `741de530`, tests `dc014bde`, reviews PASS at digest `9f1b9edd`; test run
  `1b454850:1`; validation `46aad894-1`)
- Environment: dev, account 203407759531, Region us-east-2, profile
  `aws-toolkit`
- **Status: BLOCKED — the pre-approved release command stopped at the source
  safety check (exit 3). No stack was updated, no change set was created, dev
  is unchanged. Tasks 10.1 and 10.2 are not complete; live smoke and
  performance measurement were not run.**

## 1. Blocked release — printed reason

```text
STOPPED
This branch is behind origin/main. Merge main first, or the release undoes merged work.
```

The release script's `checkSource()` fetches `origin main` and requires the
checkout to contain every commit on it, so a release cannot undo merged work.
This checkout lacks one commit on `origin/main`:

| Ref | Commit | Subject |
|---|---|---|
| `HEAD` (change branch) | `43163dd8` | review(scope-order-reads-to-assigned-customers): code and security reviews PASS at digest 9f1b9edd |
| `origin/main` (`git ls-remote origin refs/heads/main`) | `6303d816` | docs(agents): run commands from the checkout root without cd .. |
| `git log HEAD..origin/main` | `6303d816` only | (the missing commit is docs/agents guidance only) |

The last dev release recorded in the shared release state
(`.git/galaxy-dev-release.json`) is `c2204823` from `main`
(2026-12-29T23:53:49Z, 29 stacks), which this branch does **not** need to
reconcile separately — it is contained via the earlier main merge (`f2c3262e`,
including `03db2286`). Only `6303d816` is missing.

### Commands run and results

| Step | Command | Exit | Result |
|---|---|---|---|
| Preflight | `aws sts get-caller-identity --profile aws-toolkit` | 0 | account `203407759531`, role `AccountFullAccessRole` (session valid) |
| Preflight | `aws freetier get-account-plan-state --profile aws-toolkit --region us-east-2` | 0 | `FREE` / `ACTIVE`, remaining credits 170.42 USD, expiration 2027-03-18 |
| Preflight | `aws cloudformation describe-stacks --stack-name CDKToolkit --profile aws-toolkit --region us-east-2` | 0 | `CREATE_COMPLETE` (bootstrap present) |
| Preflight (self-check) | `.venv/bin/python scripts/smoke_scope_order_reads.py --self-check` | 0 | `smoke self-check PASS` — all 34 smoke legs and 7 self-check controls PASS against the in-process fake API (no network/AWS); static checks (no deploy/destroy call, documented live flags, URL guard, refusal integrity, TM-04 unsupported-routing control, perf comparison) PASS |
| Preview | `node scripts/release.mjs preview --target=dev` | 3 | Built `@galaxy/studio` and `@galaxy/project-portal`; synthesized all 30 stacks; printed 30 candidate stacks; no `Would delete` or `Standing charge` problem lines were reported; stopped with the same `STOPPED` message (source check) |
| Release | `node scripts/release.mjs apply --target=dev` | 3 | `STOPPED` — `This branch is behind origin/main. Merge main first, or the release undoes merged work.` No change set, no stack update, no built-in smoke |

`apply` was run **exactly once** after the self-check preflight. No wrapper,
alternate arguments or direct `cdk deploy` was used, and the stop was not
worked around. The release lock was released and no temp outputs remain.
Working tree: no product-file edits — the only status entries are the
`.opencode/agents` sync state and board records (filtered by the release's
`RECORDS` paths) plus this `factory/deploy-report.md`; the sole source-check
finding was the behind-`origin/main` rule.

### Dev unchanged — evidence

CloudFormation stack status and last-updated timestamps captured before and
after the blocked `apply` are identical:

| Stack | Status | Last updated (UTC) |
|---|---|---|
| `Galaxy-dev-Identity` | `UPDATE_COMPLETE` | 2026-12-29T23:54:55.330Z |
| `Galaxy-dev-ProductOrdering` | `UPDATE_COMPLETE` | 2026-12-30T00:03:15.174Z |
| `Galaxy-dev-ServiceOrdering` | `UPDATE_COMPLETE` | 2026-12-30T00:04:01.623Z |

The shared release state file is unchanged (`c2204823`, branch `main`) and no
`.git/galaxy-dev-release.lock` remains.

## 2. Release plan (delivered order, not executed)

The intended Stage 11 release order is **Identity → ProductOrdering →
ServiceOrdering** (enforced by the release gate and dependency order):

1. **`Galaxy-dev-Identity`** — Cedar schema actions/types and the five
   additive permits (`name/orderReadUnrestricted`,
   `name/orderReadScopedCollections`, `name/orderReadScopedProductOrderRecord`,
   `name/orderReadScopedServiceOrderRecord`, `name/orderReadClient`). No
   endpoint behavior change while handlers are older.
2. **`Galaxy-dev-ProductOrdering`** — handler code plus migrations 0037–0040
   through the existing migrations custom resource; the bundled SQL changes so
   `contentHash` re-invokes the idempotent runner (bundle 42 files = 40
   migrations + 2 outbox, 25 DDL, 18 async-index waits, `applied: 42`); the
   backfill fills existing orders and inherited revision rows.
3. **`Galaxy-dev-ServiceOrdering`** — handler code only; reads join
   `product_order_customer`, which exists because ProductOrdering deploys
   first.

Preview compared all 30 stacks in the checkout and printed them as candidates
(the shared `py-common` bundle and the identity Cedar change are carried in
the built assets). It reported no deletion and no standing-charge problems;
per-change-set replacement checks (`unsafeChanges`) run during `apply`, which
was not reached. No stack was deployed.

## 3. Post-release live verification (task 10.2) — Not run (blocked)

Task 10.2 depends on a successful release (exit 0). It was **not run**, because
dev still serves commit `c2204823` (pre-change) and running the live smoke
against unreleased code would test the wrong deployment.

Required after the director merges `origin/main` (`6303d816`) into the branch,
re-dispatches Stage 11 and `apply` exits 0:

- `AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_scope_order_reads.py`
  — one live suite at a time, never during a release (dev Lambda concurrency
  is 10); never run `tests/integration/test_project_management_dev.py` against
  dev. Expected exit 0 with:
  - `galaxy-pm` product list `X-Total-Count` 60 / `X-Result-Count` 50 (every
    item `customer-a`), offset 50 → 10 orders; `po-a` 200; `po-b` and `po-n`
    403 TMF `Error` only, no order data or count headers; service list 30/30;
  - admin and `orderOperations` product 384, `orderOperations` and admin
    service 100; service-ordering M2M Client 384/100; `auditRecord` PM 403 /
    `orderOperations` 200; Portal umbrella/child 200 for `galaxy-pm`;
    `GALAXY_POLICY_FORCE_FAIL` absent on both ordering API functions;
  - **TM-04 real Verified Permissions `containsAny`**: assigned multi-customer
    target set ALLOW, disjoint target set DENY, empty target set DENY,
    mixed-role (`customerProjectManager` + `orderOperations`) ALLOW, Client
    ALLOW. If the engine rejects `containsAny`, record it and route the
    `_CONTAINS_ANY = False` no-sentinel fallback to `backend-developer` (do
    not work around it);
  - **projection and backfill**: `product_order_customer` 121 own-customer
    rows plus inherited revision rows through the shared Foundation DSQL
    cluster; four new migrations in `schema_migrations` (0037–0040); the
    idempotent backfill is a no-op on re-run (`ON CONFLICT … DO NOTHING` /
    `WHERE NOT EXISTS`; verified locally by the migration tests and the
    ledger once-only recording);
  - **performance** (n ≥ 30, one warm-up per shape, against NFR targets):
    product collection `limit=50` p50 ≤ 200 ms / p95 ≤ 600 ms, product
    collection `limit=1000` p50 ≤ 200 ms / p95 ≤ 1000 ms, product single order
    p50 ≤ 150 ms / p95 ≤ 500 ms, product item relationships p50 ≤ 150 ms /
    p95 ≤ 500 ms, service collection `limit=50` p50 ≤ 200 ms / p95 ≤ 600 ms,
    service single order p50 ≤ 150 ms / p95 ≤ 500 ms.
- The smoke discovers `po-a`/`po-b`/`po-n` from the existing admin seed and
  submits no order, so no CPQ simulator `targetUrl` repoint is needed (if an
  order submit is ever added, it must point CPQ `targetUrl` at ProductOrdering
  and restore it afterwards, as `scripts/smoke_pm_assignment_and_checklists.py`
  does).

No live smoke leg, TM-04 result, projection count, backfill re-run or p50/p95
measurement can be recorded from this run.

## 4. Cost assessment

- **No always-on cost and no hourly-charged resource added.** The change adds
  five Cedar policies to the existing Verified Permissions policy store, one
  DSQL table (`product_order_customer`) with its async index and a few hundred
  projection rows, and handler code in existing Lambdas. No new Lambda, queue,
  DLQ, scheduler, secret, log group, alarm, IAM role, bucket, VPC endpoint or
  policy store.
- Verified Permissions is request-priced (one extra `IsAuthorized` call per
  single read, plus the collection gate call for collections — design › NFRs);
  Aurora DSQL is usage-based (storage for projection rows is negligible). Idle
  cost stays near zero. No cost ADR is needed.
- Dev resources are unchanged and kept as deployed from `c2204823` (the
  release did not touch any stack). Cleanup, when the human decides:
  `node scripts/release.mjs teardown --target=dev` — run by a person in a
  terminal (TTY + typed confirmation; deletes every `Galaxy-dev-*` stack and
  its data). Agents cannot run teardown.

## 5. Rollback guidance

- The change is **additive**: migrations 0037–0040, the backfill and the five
  Cedar policies. Migrations/backfill are idempotent and safe to re-run.
- **Never re-enable auth-only reads as a "rollback"** — reverting the handler
  code restores the OM-SEC-02 gap (any project manager reads any customer's
  orders) and is a security regression, not a rollback option.
- Roll back individual component stacks only for a non-security defect. A
  ProductOrdering/ServiceOrdering stack rollback may leave the new table/rows
  (additive-safe for data).
- Keep the deploy order **Identity → ProductOrdering → ServiceOrdering** on
  every release. If Identity is rolled back while handlers call
  `readProductOrderData` / `readServiceOrderData`, decisions fail closed
  (expect 403/503 on every order read until Identity is redeployed).
- No downtime: read paths change behavior on deploy; writes and events are
  unchanged.

## 6. Residuals, advisories and accepted limitations

- **Code-review advisories (non-blocking, `factory/review-code.md`):**
  - CR-1 (minor, advisory, backend-developer) — dead exported
    `repository.list_item_relationships` and SQL helpers no longer called by
    production.
  - CR-2 (minor, advisory, backend-developer) — read-gate constants/wrapper
    duplicated across handler modules.
  - CR-3 (minor, advisory, test-engineer) — test report omits pre-existing
    Powertools/HS256 warning noise.
  - CR-4 (nit, advisory, test-engineer) — Stage 9 log says "67 spec scenarios"
    where the three spec deltas have 76 (traceability matrix itself is 76/76).
  - CR-5 (nit, advisory, technical-designer) — design test-hook paths/counts
    (`test_scope_order_reads_dev.py`, 12-file service-ordering migrations)
    differ from delivered (`test_scope_order_reads_to_assigned_customers.py`,
    14 SQL files unchanged).
- **Pre-existing dependency advisory (`factory/review-security.md`):**
  `pillow 13.0.0` CVE-2026-137940 (no fix listed) is a transitive dependency
  of the agent/ADK stack, not introduced by this change; lockfiles are
  unchanged and `npm audit --omit=dev` reports 0 vulnerabilities.
- **Accepted limitations (runbook §12):** (1) `PATCH relatedParty` on a
  project-linked order does not reconcile the project; Portal `HierarchyPanel`
  keeps its customer precondition; (2) no customer search filter/search
  attributes/Studio Orders pages (roadmap rows 30–31); (3) no event/staleness
  window (scope applied transactionally); (4) backfill bounds — 3,000-row DSQL
  transaction limit needs id-range chunking on larger clusters, static backfill
  covers 4 hops while runtime PATCH recopies the full revision graph; (5)
  service-ordering deploy order dependency; (6) policy placement in
  `identity-stack.ts` with `validationSettings.mode` `OFF`; (7) no MCP/agent
  integration; (8) `containsAny` build verification is TM-04 and must run
  against real Verified Permissions at Stage 11 (pending — blocked here); (9)
  spec-driven broad reads (no-scoped-role users and M2M clients keep full
  access; out-of-scope known id 403 vs unknown 404 existence disclosure;
  `productOrderId` filter uniform 403).
- **Stage 11 evidence pending:** cloud-gated dev integration suite
  (`tests/integration/test_scope_order_reads_to_assigned_customers.py`, 12
  tests), live smoke, TM-04 real-VP `containsAny`, dev projection/backfill
  counts and live p50/p95 were not run because the release was stopped.

## 7. Required next action (director)

1. Merge `origin/main` (`6303d816`, docs/agents only) into
   `change/scope-order-reads-to-assigned-customers` and commit, so the branch
   contains everything on `origin/main` and everything dev runs; re-run any
   gates the director requires after the merge (the merge changes no product
   code).
2. Re-dispatch Stage 11 deploy (tasks 10.1, 10.2). On re-dispatch, the
   preflight self-check passes; `node scripts/release.mjs apply --target=dev`
   then selects the changed stacks, runs the change-set safety checks and
   deploys in order Identity → ProductOrdering → ServiceOrdering; on exit 0
   run the live smoke once and complete this report with the legs, TM-04
   results, projection counts, backfill idempotence and p50/p95.
3. Only the director updates task checkboxes; tasks 10.1 and 10.2 remain
   unchecked.

No secret, token, password or raw log is included in this report.
