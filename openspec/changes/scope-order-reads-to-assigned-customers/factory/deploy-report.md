# Deploy report — scope-order-reads-to-assigned-customers (dev)

- Stage: deploy · Agent: devops-engineer · Date: 2026-12-30 (UTC)
- Run: `5ee241d6-950a-4a2d-aba2-f392d903cafd` (attempt 1)
- Assigned: tasks 10.1, 10.2
- Checkout: branch `change/scope-order-reads-to-assigned-customers` at
  `0c3e6ab9e6e3a01dd1ab36a076e543ec2148b0a4` (`0c3e6ab9`, test refresh after
  merge `85ad2d31` of `origin/main` `6303d816`; implementation `741de530`,
  tests `dc014bde`, reviews `43163dd8`; digest `bb2a7a63`; test run
  `eab28ec9:1`; validation `46aad894-1`)
- Environment: dev, account 203407759531, Region us-east-2, profile
  `aws-toolkit`
- **Status: release applied (exit 0) — dev updated in order Identity →
  ProductOrdering → ServiceOrdering. Live smoke ran once and exited 1: 14 PASS
  / 20 FAIL legs, all failures from dev seed/fixture drift, a smoke-script
  Lambda-name lookup bug and measurement-baseline p50 misses. Real Verified
  Permissions `containsAny` passed all five TM-04 cases. Verdict
  CHANGES_REQUESTED with issues D1–D4 (below). Task 10.1 release criteria
  hold; task 10.2 is not green.**

## Stage 11 re-verification attempt (run `0fcf2c75-6126-4313-a600-7c2d63172c76`)

- Date: 2026-12-30 (UTC) · Assigned: tasks 10.1, 10.2 · Agent:
  devops-engineer.
- Checkout: branch `change/scope-order-reads-to-assigned-customers` at
  `e7b14213` (HEAD contains `origin/main` `6303d816`; commits since the
  earlier release `0c3e6ab9` are `82eb8c3e`, `cbe3cf81`, `e7c0b220`,
  `919672b1`, `e7b14213` and touch only `scripts/smoke_scope_order_reads.py`,
  tests, docs/design/runbook and factory/board records — no deployable infra,
  service, contract or package code).
- Preflight self-check:
  `.venv/bin/python scripts/smoke_scope_order_reads.py --self-check` →
  **exit 0**, **56 PASS / 0 FAIL**, `smoke self-check PASS` (includes the
  D1–D4 and CR-6/CR-10 controls).
- Preflight AWS identity: `aws sts get-caller-identity --profile aws-toolkit`
  → **exit 255**, `aws: [ERROR]: Your session has expired. Please
  reauthenticate using 'aws login'.` (the AWS MCP OAuth token was also
  expired).
- **Status: BLOCKED — AWS session expired at preflight.** The release command
  was **not run** and the live smoke was **not run**; dev is untouched (stacks
  remain at `0c3e6ab9`). No safety check was triggered.
- **Human action required:** run `aws login --profile aws-toolkit` in a
  terminal (interactive; agents cannot run it), then re-dispatch the Stage 11
  deploy stage so `node scripts/release.mjs apply --target=dev` and
  `AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_scope_order_reads.py`
  can each run once against the refreshed session.
- D1–D4 fixes are committed and locally verified (digest `2f8e25fc`, test run
  `e7c0b220`, reviews cycle-3 PASS) but not yet verified against live dev.

Release history for this change:

| Attempt | Commit | Result |
|---|---|---|
| 1 (`6e1b15d2`) | `43163dd8` | `preview` and the single `apply` exited 3 — `STOPPED`: `This branch is behind origin/main. Merge main first, or the release undoes merged work.` `origin/main` `6303d816` (docs/agents only) was not contained. Dev untouched (`c2204823`). Resolved by director merge `85ad2d31` and test refresh `0c3e6ab9`. |
| 2 (`5ee241d6`, this report) | `0c3e6ab9` | `apply` exit 0 — 29 stacks applied, built-in smoke passed, `Released 0c3e6ab9 to dev. Smoke test passed.` Live smoke exit 1 — findings D1–D4. |
| 3 (`0fcf2c75`) | `e7b14213` | **BLOCKED at preflight** — `aws-toolkit` session expired (`aws sts get-caller-identity --profile aws-toolkit` exit 255); release command and live smoke not run; dev untouched. Self-check exit 0 (56 PASS / 0 FAIL). Awaiting `aws login --profile aws-toolkit`. |

## 1. Preflight

| Step | Command | Result |
|---|---|---|
| Self-check | `.venv/bin/python scripts/smoke_scope_order_reads.py --self-check` | **exit 0** — `smoke self-check PASS`; all 34 legs + 7 controls PASS against the in-process fake API (no network/AWS) |
| AWS identity | `aws sts get-caller-identity --profile aws-toolkit` | account `203407759531`, role `AccountFullAccessRole` |
| Free plan | `aws freetier get-account-plan-state --profile aws-toolkit --region us-east-2` | `FREE` / `ACTIVE`, credits 170.42 USD |
| CDK bootstrap | `aws cloudformation describe-stacks --stack-name CDKToolkit --profile aws-toolkit --region us-east-2` | `CREATE_COMPLETE` |
| Source containment | `git merge-base --is-ancestor origin/main HEAD` | exit 0 — HEAD contains `origin/main` (`6303d816`) through merge `85ad2d31` |

## 2. Release command and result

`node scripts/release.mjs apply --target=dev` — **exit 0**, final line:

```text
Released 0c3e6ab9 to dev. Smoke test passed.
```

- Built `@galaxy/studio` and `@galaxy/project-portal`, synthesized all 30
  stacks, selected 29 candidate stacks (`Galaxy-dev-Foundation` unchanged and
  not selected), passed the change-set safety checks and applied **29 stacks**
  (0 reported `nothing to change`). No stack was deleted or replaced.
- Refreshed `infra/cdk-outputs.dev.json` (30 stacks).
- Shared built-in `scripts/smoke-test.mjs` **passed**: health HTTP 200
  (`status "ok"`, opaque version `6ffcb473ca96d10b`); three unauthenticated
  TMF 401 probes (event-hub, product-catalog, service-ordering); all
  `add-intake-routing-and-agreement` checks passed (simulator `targetUrl`
  pointed at ProductOrdering and restored to OrderIntakeStub; agreement-path
  submission created order `c5016517-2005-4b52-8612-2dbdb19d81be`); Studio and
  Portal hosting checks passed.
- Shared release state now: commit `0c3e6ab9`, branch
  `change/scope-order-reads-to-assigned-customers`, at
  `2026-12-30T04:01:44.435Z`.

### Stacks applied and release order

Deploy order (verified by CloudFormation timestamps and the apply order):
**`Galaxy-dev-Identity` (04:03:02Z, 22 changes) → `Galaxy-dev-ProductOrdering`
(04:13:00Z, 16 changes) → `Galaxy-dev-ServiceOrdering` (04:14:34Z, 12
changes)**, all `UPDATE_COMPLETE`.

| Order | Stack | Changes applied |
|---|---|---|
| 1 | `Galaxy-dev-Baseline` | 3 |
| 2 | `Galaxy-dev-Identity` | 22 |
| 3 | `Galaxy-dev-ComponentIdentities` | 16 |
| 4 | `Galaxy-dev-IdentityAccess` | 27 |
| 5 | `Galaxy-dev-EventHub` | 23 |
| 6 | `Galaxy-dev-IntegrationHub` | 21 |
| 7 | `Galaxy-dev-ProductCatalog` | 18 |
| 8 | `Galaxy-dev-ServiceCatalog` | 18 |
| 9 | `Galaxy-dev-CpqSimulator` | 8 |
| 10 | `Galaxy-dev-OrderIntakeStub` | 4 |
| 11 | `Galaxy-dev-InventorySync` | 12 |
| 12 | `Galaxy-dev-ProductOrdering` | 16 |
| 13 | `Galaxy-dev-ServiceOrdering` | 12 |
| 14 | `Galaxy-dev-PartySimulator` | 7 |
| 15 | `Galaxy-dev-PartyAccount` | 11 |
| 16 | `Galaxy-dev-ProjectManagement` | 23 |
| 17 | `Galaxy-dev-PortalEvents` | 12 |
| 18 | `Galaxy-dev-ModelRegistry` | 7 |
| 19 | `Galaxy-dev-HubSeed` | 4 |
| 20 | `Galaxy-dev-BillingBridge` | 15 |
| 21 | `Galaxy-dev-IntegrationHubStub` | 5 |
| 22 | `Galaxy-dev-InventorySimulator` | 3 |
| 23 | `Galaxy-dev-NrmSimulator` | 3 |
| 24 | `Galaxy-dev-Orchestration` | 28 |
| 25 | `Galaxy-dev-EmailCaptureSimulator` | 3 |
| 26 | `Galaxy-dev-Notifications` | 23 |
| 27 | `Galaxy-dev-CosmosSimulator` | 10 |
| 28 | `Galaxy-dev-OsoSimulator` | 10 |
| 29 | `Galaxy-dev-WebHosting` | 6 |

`Galaxy-dev-Foundation` unchanged (no changes in its template/bundle).
`Galaxy-dev-Identity` carries the Cedar schema additions and five additive
permits; `Galaxy-dev-ProductOrdering` carries the handler code and migrations
0037–0040 (migration bundle 42 files / 25 DDL / 18 async waits, `contentHash`
re-invoked the runner); `Galaxy-dev-ServiceOrdering` carries handler code
only.

### Deployed endpoints (from `infra/cdk-outputs.dev.json`)

| Output | Value |
|---|---|
| `Galaxy-dev-ProductOrdering.ApiEndpoint` | https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-ServiceOrdering.ApiEndpoint` | https://byzjsihj56.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-ProjectManagement.ApiEndpoint` | https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-Identity.PolicyStoreId` | `BjbiNEaHgmrgYgNCMyegvf` |
| `Galaxy-dev-WebHosting.PortalUrl` / `StudioUrl` | https://d1c89ifg7dyng9.cloudfront.net / https://d3ilccxboutahx.cloudfront.net |

No secret value, token or password is included in this report.

## 3. Live dev smoke — exit 1

Command (run once, after the release, no other live suite running):

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_scope_order_reads.py
```

**Exit 1** — 14 PASS, 20 FAIL (34 legs). The script discovered existing seed
`po-a` = `75474847-c173-4122-b850-dafa7eaf6888`,
`po-b` = `031c3737-e601-48c9-917f-8e413ca0df69`,
`po-n` = `d498d13e-2d8b-4f39-b248-e97f100ecfd5`; no order was submitted (no
CPQ `targetUrl` repoint needed).

### Passing legs (14)

- Static checks (3): no deploy/destroy or shell call; docstring documents
  live flags/discovery/CPQ rule/dev rules; argparse exposes documented flags.
- Existing-seed discovery: `po-a`, `po-b`, `po-n` distinct with expected
  customer sets.
- `galaxy-pm` `GET /productOrder/{po-a}` → 200.
- `galaxy-pm` `GET /productOrder/{po-b}` → 403 TMF `Error`, keys subset of
  TMF Error, no order data, no count headers.
- `galaxy-pm` `GET /productOrder/{po-n}` → 403 TMF `Error`, keys subset of
  TMF Error, no count headers.
- `auditRecord`: `galaxy-pm` → 403 TMF `Error`, no count headers.
- `auditRecord`: `orderOperations` → 200.
- TM-04 real Verified Permissions `containsAny` (5/5):
  - assigned multi-customer target set (`customer-a` assigned, target
    `customer-a`+`customer-b`) → **ALLOW**;
  - disjoint target set (`customer-b`) → **DENY**;
  - empty target set (set `[]`, no `""` sentinel) → **DENY**;
  - mixed-role (`customerProjectManager` + `orderOperations`) on disjoint
    target set → **ALLOW**;
  - `Client` principal on disjoint target set → **ALLOW**.
  `containsAny` is supported by the deployed Verified Permissions engine; the
  `_CONTAINS_ANY = False` fallback was **not** invoked and no fallback routing
  is needed.

### Failing legs (20) and measured dev state

| Leg group | Expected (documented seed) | Observed | Cause |
|---|---|---|---|
| admin product list | 384, distribution 60/27/17/17/263 | **395**, distribution `customer-a` 64, `cust-1` 34, `customer-b` 17, `party-acme` 17, `<none>` 263 | 11 new `cpq-tpl-*` product orders added after 2026-12-29T20:00Z (4 `customer-a`, 7 `cust-1`) from release built-in smokes (this run added `c5016517-…` at 04:31:57Z) |
| `product_order_customer` rows | 121 own (+ inherited revisions) | **132 own, 0 inherited, 132 total** | 132 customer-bearing orders = 121 + 11 new orders; all 28 `product_order_revision` orders are revisions of no-customer orders (their ancestors have zero `relatedParty` and zero projection rows), so 0 inherited rows is correct |
| service-order distribution | 100 orders, 30/20/10/40 | **185 orders**: `<none>` 163, `customer-a` 10, `party-acme` 12 (`cust-1` 0, `customer-b` 0) | dev service data has accumulated outside the documented snapshot (69 created 2026-12-29; snapshot does not match current cluster) |
| `galaxy-pm` product list | total 60, result 50 | status 200, **total 64**, result 50, n 50, all `customer-a` | scope behavior correct; total follows the 64 `customer-a` orders |
| `galaxy-pm` offset 50 → 10 | total 60, result 10 | status 200, **total 64**, result 14, n 14, all `customer-a` | same data drift |
| `galaxy-pm` service list | 30/30 | **10/10** | only 10 service orders currently link to a `customer-a` product order |
| `orderOperations`/`admin` product list | 384/384 | **395/395** | data drift |
| `orderOperations`/`admin` service list | 100/100 | **185/185** | data drift |
| machine Client product / service | 384 / 100 | **395 / 185** | data drift |
| Portal umbrella/child | customer-a umbrella + child read 200 for `galaxy-pm` | **FAIL** — 26 portal milestone ids, 14 returned 403 (no-customer orders), `umbrella=missing child=missing` | dev has **0** customer-a umbrella/child orders (all 26 `umbrella` orders belong to `cust-1`; no `child` classification exists); customer-a project `5a7fbdca-…` has 26 milestones whose linked orders include 14 no-customer orders (0 projection rows), which correctly return 403 per spec |
| policy outage path | `GALAXY_POLICY_FORCE_FAIL` absent on both ordering API functions | **FAIL** — `ordering API functions not found in this account/region` | smoke-script lookup bug: CDK truncates Lambda names to 64 chars (`Galaxy-dev-ProductOrderin-ProductOrderingApiFuncti-KhIZa6f2Jety`, `Galaxy-dev-ServiceOrderin-ServiceOrderingApiFuncti-OVXO7IE73C0R`); `startswith("Galaxy-dev-ProductOrdering-")` + `"ProductOrderingApiFunction"` cannot match. Direct `aws lambda get-function-configuration` shows **no `GALAXY_POLICY_FORCE_FAIL`** in either environment |
| performance (6 shapes) | p50/p95 NFRs (below) | **p50 over target for all 6 shapes; p95 within target for all 6** | see performance table and baseline analysis |

### Projection and backfill idempotence evidence

- `schema_migrations` carries all four new versions applied once:
  `0037_product_order_customer` (04:13:24Z),
  `0038_idx_product_order_customer_customer_idx` (04:13:28Z),
  `0039_backfill_product_order_customer` (04:13:28Z),
  `0040_backfill_product_order_customer_revisions` (04:13:28Z).
- Current projection: own 132, inherited 0, total 132; 132 product orders have
  at least one projection row (matches the 132 customer-bearing orders).
- Read-only re-run equivalent of the backfill (the `SELECT` side of 0039 and
  the CTE/nearest-ancestor `SELECT` of 0040) returns **0 rows that would be
  inserted** for both statements — the idempotent `ON CONFLICT … DO NOTHING`
  / `WHERE NOT EXISTS` semantics hold on live dev data.
- All 28 `product_order_revision` orders have zero projection rows because
  each revision and its ancestor carry no `relatedParty` (none inherit a
  customer). So the documented "121 own + inherited revision rows" has become
  132 own + 0 inherited; the backfill itself is correct.

### Performance measurement (n = 30 measured + 1 warm-up per shape)

Measured by the smoke script around the HTTP round trip from the operator
machine, `time.perf_counter_ns()`:

| Shape | n | p50 | p95 | Target (p50 / p95) | Result |
|---|---|---|---|---|---|
| product collection `limit=50` | 30 | 245.2 ms | 268.6 ms | ≤ 200 / ≤ 600 ms | p50 FAIL, p95 PASS |
| product collection `limit=1000` | 30 | 245.1 ms | 266.8 ms | ≤ 200 / ≤ 1000 ms | p50 FAIL, p95 PASS |
| product single order | 30 | 184.6 ms | 197.8 ms | ≤ 150 / ≤ 500 ms | p50 FAIL, p95 PASS |
| product item relationships | 30 | 182.7 ms | 203.5 ms | ≤ 150 / ≤ 500 ms | p50 FAIL, p95 PASS |
| service collection `limit=50` | 30 | 233.9 ms | 246.8 ms | ≤ 200 / ≤ 600 ms | p50 FAIL, p95 PASS |
| service single order | 30 | 181.1 ms | 218.5 ms | ≤ 150 / ≤ 500 ms | p50 FAIL, p95 PASS |

Baseline from the same operator machine to the same Region (1 warm-up + 30
measured): health endpoint (no auth) p50 **139.3 ms**, p95 162.0 ms;
`productOrder` unauthenticated 401 p50 **136.5 ms**, p95 181.7 ms;
`serviceOrder` unauthenticated 401 p50 **143.3 ms**, p95 178.9 ms. The
~137 ms API Gateway/network baseline accounts for the p50 misses; the
handler-added latency is about 46 ms for single reads and 108 ms for
collection reads (p95 is inside every target). This is a measurement-path
finding, not evidence of a handler regression.

## 4. Findings / issues (routed by the director)

| Id | Severity | Owner | Finding |
|---|---|---|---|
| D1 | major | test-engineer | Dev seed/fixture drifted from the documented snapshot: 395 product orders (64 `customer-a`, 34 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 none) vs 384 (60/27/17/17/263); 185 service orders (`<none>` 163, `customer-a` 10, `party-acme` 12) vs 100 (30/20/10/40); projection 132 own rows vs 121; inherited 0 because all 28 revisions are of no-customer orders. Causes 14 failed live smoke legs (seed, PM/ops/admin/machine counts). Re-baseline smoke expectations (`scripts/smoke_scope_order_reads.py`, devops-engineer artifact), dev cloud suite (`tests/integration/test_scope_order_reads_to_assigned_customers.py`, test-engineer), test report/runbook, or reseed dev with human approval. |
| D2 | major | test-engineer | Portal umbrella/child leg fails: dev has no customer-a umbrella/child orders (all 26 `umbrella` orders are `cust-1`; no `child` classification); customer-a project `5a7fbdca-69e5-42e4-9886-c93c107a30f6` has 26 milestone order ids, 14 of which are no-customer orders (no projection rows, 403 for `galaxy-pm` by spec). Fix the dev project/milestone fixtures or narrow the check to project-linked orders that carry the project's customer. |
| D3 | major | devops-engineer | `scripts/smoke_scope_order_reads.py::policy_outage_disabled` cannot find the ordering API Lambdas because CDK truncates names to 64 chars (`Galaxy-dev-ProductOrderin-ProductOrderingApiFuncti-…`, `Galaxy-dev-ServiceOrderin-ServiceOrderingApiFuncti-…`); the leg reports `ordering API functions not found` although both exist and `GALAXY_POLICY_FORCE_FAIL` is absent (verified directly via `get-function-configuration`). Fix the match (truncated stack/construct names or CloudFormation stack resources) and verify in self-check. |
| D4 | major | devops-engineer | Performance p50 targets missed on all six shapes (245.2/245.1 ms collection `limit=50`/`1000` vs ≤200 ms; 184.6 ms product single vs ≤150 ms; 182.7 ms item relationships vs ≤150 ms; 233.9 ms service collection vs ≤200 ms; 181.1 ms service single vs ≤150 ms); p95 passes all six. Baseline round trip to the Region is ~137 ms from this operator machine, so the harness must record/subtract baseline or run from a Region-local client; handler-added latency is ~46 ms single / ~108 ms collection. |

No defect was found in the scoped read behavior itself: assigned reads 200,
out-of-scope/no-customer reads 403 TMF `Error` with no data/count headers,
`auditRecord` 403/200 unchanged, and real-VP `containsAny` allowed/denied as
designed.

## 5. Cost assessment

- **No always-on cost and no new hourly-charged resource.** This change adds
  five Cedar policies in the existing Verified Permissions policy store, one
  DSQL table (`product_order_customer`) plus its async index and 132 rows,
  and handler code in existing Lambdas. No new Lambda, queue, DLQ, scheduler,
  secret, log group, alarm, IAM role, bucket, VPC endpoint or policy store.
- Verified Permissions is request-priced (one extra `IsAuthorized` per single
  read, plus the collection gate); Aurora DSQL is usage-based for the small
  projection. Idle cost stays near zero; no cost ADR is needed.
- Dev resources are kept as deployed (all 30 stacks remain; `Foundation`
  unchanged). Cleanup, when the human decides:
  `node scripts/release.mjs teardown --target=dev` — a person runs it in a
  terminal (TTY + typed confirmation; deletes every `Galaxy-dev-*` stack and
  its data). Agents cannot run teardown.

## 6. Rollback guidance

- The change is **additive**: migrations 0037–0040, the backfill and the five
  Cedar policies; migrations/backfill are idempotent and safe to re-run.
- **Never re-enable auth-only reads as a "rollback"** — reverting the handler
  restores the OM-SEC-02 gap (any project manager reads any customer's orders)
  and is a security regression, not a rollback option.
- Roll back individual component stacks only for a non-security defect; a
  ProductOrdering/ServiceOrdering rollback may leave the new table/rows
  (additive-safe for data).
- Keep the deploy order **Identity → ProductOrdering → ServiceOrdering** on
  every release. Rolling back Identity while handlers call
  `readProductOrderData`/`readServiceOrderData` fails closed (403/503 on every
  order read until Identity is redeployed).
- No downtime: read paths change behavior on deploy; writes and events are
  unchanged.

## 7. Residuals, advisories and accepted limitations

- **Code-review advisories (non-blocking, `factory/review-code.md`):**
  CR-1 (minor, backend-developer) dead exported `list_item_relationships`
  helpers; CR-2 (minor, backend-developer) duplicated read-gate constants;
  CR-3 (minor, test-engineer) test report omits pre-existing Powertools/HS256
  warning noise; CR-4 (nit, test-engineer) Stage 9 log says "67 spec
  scenarios" where specs have 76 (matrix itself is 76/76); CR-5 (nit,
  technical-designer) design test-hook paths/counts differ from delivered.
- **Pre-existing dependency advisory (`factory/review-security.md`):**
  `pillow 13.0.0` CVE-2026-137940 (no fix listed) is a transitive
  agent/ADK dependency, not introduced by this change; lockfiles unchanged;
  `npm audit --omit=dev` 0 vulnerabilities.
- **Accepted limitations (runbook §12):** (1) `PATCH relatedParty` on a
  project-linked order does not reconcile the project, Portal
  `HierarchyPanel` keeps its customer precondition; (2) no customer search
  filter/search attributes/Studio Orders pages (roadmap rows 30–31); (3) no
  event/staleness window (scope applied transactionally); (4) backfill bounds
  — 3,000-row DSQL transaction limit needs id-range chunking on larger
  clusters; static backfill covers 4 hops while runtime PATCH recopies the
  full revision graph; (5) service-ordering deploy order dependency; (6)
  policy placement in `identity-stack.ts` with `validationSettings.mode`
  `OFF`; (7) no MCP/agent integration; (8) `containsAny` verification — now
  verified live (TM-04 passed 5/5; fallback not invoked); (9) spec-driven
  broad reads (no-scoped-role users and M2M clients keep full access;
  out-of-scope known id 403 vs unknown 404 existence disclosure;
  `productOrderId` filter uniform 403).
- **Stage 11 evidence status:** release applied and dev updated; TM-04
  real-VP `containsAny` passed; projection counts and backfill idempotence
  verified; live smoke exit 1 with findings D1–D4; cloud-gated integration
  suite `tests/integration/test_scope_order_reads_to_assigned_customers.py`
  was not run (its assertions use the same outdated seed snapshot and it must
  be run one live suite at a time after fixes).

## 8. Next steps (director)

1. Route D1/D2 to test-engineer (dev seed/fixture baseline across the dev
   cloud suite, test report and smoke expectations; coordinate the runbook
   text with tech-writer) and D3/D4 to devops-engineer (smoke Lambda-name
   match and performance measurement baseline). Decide whether to re-baseline
   expectations or reseed dev (reseed needs human approval).
2. After fixes and a fresh receipt, re-dispatch Stage 11 deploy verification
   (or a targeted smoke re-run if no release change is needed) so the live
   smoke exits 0 and all acceptance legs, TM-04, projection/backfill and
   p50/p95 are recorded green.
3. Only the director updates task checkboxes; tasks 10.1 and 10.2 remain
   unchecked.

No secret, token, password or raw log is included in this report.
