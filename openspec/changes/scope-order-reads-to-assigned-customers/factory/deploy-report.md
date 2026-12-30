# Deploy report — scope-order-reads-to-assigned-customers (dev)

- Stage: deploy · Agent: devops-engineer · Date: 2026-12-30 (UTC)
- Final run: `ec5a3c60-ff03-4370-a3ac-96fa34ac797f` (Stage 11 re-verification,
  tasks 10.1 and 10.2)
- Checkout: branch `change/scope-order-reads-to-assigned-customers` at
  `66910cf5f1823c8d16ef9a6f0c3c4f6b39cc1d0e` (`66910cf5`; HEAD contains
  `origin/main` `6303d816`; implementation digest `2f8e25fc`; test run
  `e7c0b220`; reviews cycle-3 PASS; validation `46aad894-1`)
- Environment: dev, account 203407759531, Region us-east-2, profile
  `aws-toolkit`
- **Status: PASS — release applied (exit 0) and live smoke passed (exit 0, 37
  PASS / 0 FAIL). D1–D4 and CR-6/CR-10 are resolved and verified live; real
  Verified Permissions `containsAny` passed 5/5; projection 133 own / 0
  inherited with an idempotent backfill re-run; all six performance shapes are
  within their baseline-adjusted p50/p95 budgets. Tasks 10.1 and 10.2 evidence
  complete; only the director updates the task checkboxes.**

Release history for this change:

| Run | Commit | Result |
|---|---|---|
| 1 (`6e1b15d2`) | `43163dd8` | `preview` and the single `apply` exited 3 — `STOPPED`: `This branch is behind origin/main. Merge main first, or the release undoes merged work.` `origin/main` `6303d816` (docs/agents only) was not contained. Dev untouched (`c2204823`). Resolved by director merge `85ad2d31` and test refresh `0c3e6ab9`. |
| 2 (`5ee241d6`) | `0c3e6ab9` | `apply` exit 0 — 29 stacks applied, built-in smoke passed, `Released 0c3e6ab9 to dev. Smoke test passed.` Live smoke exit 1 — 14 PASS / 20 FAIL, findings D1–D4 (resolved below). |
| 3 (`0fcf2c75`) | `e7b14213` | **BLOCKED at preflight** — `aws-toolkit` session expired (`aws sts get-caller-identity --profile aws-toolkit` exit 255); release command and live smoke not run; dev untouched. Self-check exit 0 (56 PASS / 0 FAIL). Awaiting `aws login --profile aws-toolkit`. |
| 4 (`ec5a3c60`, this report) | `66910cf5` | `apply` exit 0 — 4 stacks updated, built-in smoke passed, `Released 66910cf5 to dev. Smoke test passed.` Live smoke exit 0 — **37 PASS / 0 FAIL**. |

## 1. Preflight (run `ec5a3c60`)

| Step | Command | Result |
|---|---|---|
| Self-check | `.venv/bin/python scripts/smoke_scope_order_reads.py --self-check` | **exit 0** — `smoke self-check PASS`; **56 PASS / 0 FAIL** (37 legs + 19 controls, including the D1–D4, D3-name, CR-6 and CR-10 controls) against the in-process fake API (no network/AWS) |
| AWS identity | `aws sts get-caller-identity --profile aws-toolkit` | exit 0 — account `203407759531`, role `AccountFullAccessRole` |
| Free plan | `aws freetier get-account-plan-state --profile aws-toolkit --region us-east-2` | `FREE` / `ACTIVE`, remaining credits 169.53 USD |
| Source containment | `git merge-base --is-ancestor origin/main HEAD` | exit 0 — HEAD contains `origin/main` `6303d816` |
| No deployable delta | `git diff --stat 0c3e6ab9..HEAD -- infra services contracts packages apps` | empty — only `scripts/smoke_scope_order_reads.py`, tests, docs/design/runbook and factory/board records changed since the earlier release (`82eb8c3e`, `cbe3cf81`, `e7c0b220`, `919672b1`, `e7b14213`, `66910cf5`) |

## 2. Release command and result

`node scripts/release.mjs apply --target=dev` — run once, **exit 0**, final
line:

```text
Released 66910cf5 to dev. Smoke test passed.
```

- Built `@galaxy/studio` and `@galaxy/project-portal`, synthesized all 30
  stacks, selected 16 candidate stacks for release, passed the change-set
  safety checks (no resource deleted or replaced; no standing-charge resource)
  and applied **4 stacks**; the other 12 candidates reported nothing to change.
  `Galaxy-dev-Identity` was not a release candidate (no template change);
  `Galaxy-dev-Foundation` unchanged.
- Applied stacks and observed CloudFormation update windows (events inspected
  with `aws cloudformation describe-stack-events`):
  - `Galaxy-dev-Baseline` — 3 changes, `UPDATE_COMPLETE` 17:19:02Z
    (`HealthFunction` updated);
  - `Galaxy-dev-ProductOrdering` — 8 changes, `UPDATE_COMPLETE` 17:20:24Z
    (`ProductOrderingApiFunction`, `ProductOrderingConsumerFunction`,
    `ContentSeedFunction` updated; no migration/resource replacement);
  - `Galaxy-dev-ServiceOrdering` — 4 changes, `UPDATE_COMPLETE` 17:21:18Z
    (`ServiceOrderingApiFunction`, `ServiceOrderingConsumerFunction` updated);
  - `Galaxy-dev-PortalEvents` — 2 changes, `UPDATE_COMPLETE` 17:21:57Z
    (`PortalEventsApiPortalBridgePublishKeyApiKey` updated).
- Release order: ProductOrdering updated before ServiceOrdering (17:20:05Z <
  17:21:02Z). The change's required deploy order Identity → ProductOrdering →
  ServiceOrdering was enforced in run 2 (Identity 04:03:02Z → ProductOrdering
  04:13:00Z → ServiceOrdering 04:14:34Z); Identity is unchanged since.
- Migrations 0037–0040 remain applied once from run 2
  (`schema_migrations` 04:13:24Z–04:13:28Z); this release did not re-invoke
  the migration custom resource (later commits touched no `sql/` or infra).
- Refreshed `infra/cdk-outputs.dev.json` (30 stacks).
- Shared built-in `scripts/smoke-test.mjs` **passed**: health HTTP 200
  (`status "ok"`, opaque version `976c5437924d28df`); three unauthenticated TMF
  401 probes (event-hub, product-catalog, service-catalog); all
  `add-intake-routing-and-agreement` checks passed (CPQ simulator `targetUrl`
  pointed at ProductOrdering and restored to OrderIntakeStub; agreement-path
  submission created order `0f58bb72-2a00-43e4-b865-7b7d38a98fea`); Studio and
  Portal hosting checks passed.

### Deployed endpoints (from `infra/cdk-outputs.dev.json`)

| Output | Value |
|---|---|
| `Galaxy-dev-ProductOrdering.ApiEndpoint` | https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-ServiceOrdering.ApiEndpoint` | https://byzjsihj56.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-ProjectManagement.ApiEndpoint` | https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-Identity.PolicyStoreId` | `BjbiNEaHgmrgYgNCMyegvf` |
| `Galaxy-dev-WebHosting.PortalUrl` / `StudioUrl` | https://d1c89ifg7dyng9.cloudfront.net / https://d3ilccxboutahx.cloudfront.net |

No secret value, token or password is included in this report.

## 3. Live dev smoke — exit 0 (37 PASS / 0 FAIL)

Command (run once, after the release, no other live suite running):

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_scope_order_reads.py
```

**Exit 0** — 37 PASS, 0 FAIL, final line `smoke checks PASS`. The script
discovered existing seed `po-a` = `75474847-c173-4122-b850-dafa7eaf6888`,
`po-b` = `031c3737-e601-48c9-917f-8e413ca0df69`,
`po-n` = `d498d13e-2d8b-4f39-b248-e97f100ecfd5`; no order was submitted by the
smoke (no CPQ `targetUrl` repoint needed).

### All 37 successful legs

Static (3): no deploy/destroy or shell call; docstring documents live flags,
existing-seed discovery choice, CPQ restore rule and dev rules; argparse
exposes the documented live flags.

Seed and discovery (4):

| Leg | Result |
|---|---|
| admin product list paged and distribution measured (info) | `pages_ok=True total=396 n=396 distribution={<none>: 263, cust-1: 35, customer-a: 64, customer-b: 17, party-acme: 17}` |
| existing-seed discovery | `po-a=75474847-c173-4122-b850-dafa7eaf6888`, `po-b=031c3737-e601-48c9-917f-8e413ca0df69`, `po-n=d498d13e-2d8b-4f39-b248-e97f100ecfd5` |
| projection matches admin-derived expectation (D1) | `own actual=133 derived=133; inherited actual=0 derived=0; customer-bearing orders=133 revision orders=28` |
| service-order distribution matches admin-derived effective customer references (D1) | `pages_ok=True total=185 n=185 derived=db={<none>: 163, customer-a: 10, party-acme: 12}` |

`galaxy-pm` scoped reads (7):

| Leg | Result |
|---|---|
| product list page 1 | status 200, `total=64 expected=64`, `result=50 expected_result=50`, `n=50`, all items `customer-a` |
| product list `offset=50&limit=50` | status 200, `total=64 expected=64`, `result=14 expected_result=14`, `n=14`, all items `customer-a` |
| product list `state=inProgress` (CR-10) | status 200, `total=3 expected=3`, `result=3`, `items=3` |
| `GET /productOrder/{po-a}` | 200 |
| `GET /productOrder/{po-b}` | 403 TMF `Error`, keys subset of TMF Error, no order data or count headers |
| `GET /productOrder/{po-n}` | 403 TMF `Error`, keys subset of TMF Error, no order data or count headers |
| service list | status 200, `total=10 expected=10`, `result=10`, `n=10`, `so-a=641f6974-4c44-4799-b907-a122406b7371` |

Unrestricted readers and audit (8):

| Leg | Result |
|---|---|
| admin product list | status 200, total 396 = admin-derived 396, result 396 |
| `orderOperations` product list | status 200, total 396 = admin-derived 396, result 396 |
| `orderOperations` service list | status 200, total 185 = admin-derived 185, result 185 |
| admin service list | status 200, total 185 = admin-derived 185, result 185 |
| machine Client (service-ordering M2M) product list | status 200, total 396 = admin-derived 396, result 396 |
| machine Client (service-ordering M2M) service list | status 200, total 185 = admin-derived 185, result 185 |
| `auditRecord`: `galaxy-pm` | 403 TMF `Error`, no count headers |
| `auditRecord`: `orderOperations` | 200, `n=1` |

Portal and policy-outage (2):

| Leg | Result |
|---|---|
| Portal-linked order reads for `galaxy-pm` (D2/CR-6) | project `5a7fbdca-69e5-42e4-9886-c93c107a30f6`, `linked=26 in_scope=12 in_scope_200=12 out_scope=0 out_scope_403_ok=0 unknown=14 unknown_404=14 customer-a umbrella=0 child=0` |
| policy outage path not enabled in dev (D3) | both API Lambdas discovered via CloudFormation stack resources: `Galaxy-dev-ProductOrderin-ProductOrderingApiFuncti-KhIZa6f2Jety`, `Galaxy-dev-ServiceOrderin-ServiceOrderingApiFuncti-OVXO7IE73C0R`; `GALAXY_POLICY_FORCE_FAIL` and `GALAXY_CEDAR_TARGET_ANY_MODE` absent on both |

TM-04 real Verified Permissions `containsAny` (5/5 PASS):

| Case | Expected | Observed |
|---|---|---|
| scoped PM on assigned multi-customer target set | ALLOW | ALLOW |
| scoped PM on disjoint target set | DENY | DENY |
| scoped PM on empty target set (`{"set": []}`) | DENY | DENY |
| mixed-role (`customerProjectManager` + `orderOperations`) on disjoint set | ALLOW | ALLOW |
| `Client` principal on disjoint set | ALLOW | ALLOW |

`containsAny` is supported by the deployed Verified Permissions engine; the
`_CONTAINS_ANY = False` fallback was not invoked and no fallback routing is
needed.

### Performance — baseline-adjusted (D4), n=30 measured + 1 warm-up per shape

Same-run unauthenticated 401 baseline per ordering API host (1 warm-up + 30
samples): product-ordering host p50 **139.8 ms**, p95 156.7 ms; service-ordering
host p50 **142.9 ms**, p95 157.2 ms. Each sample is adjusted by
`max(0, sample − baseline p50)` and compared with the adjusted budgets.

| Shape | n | Raw p50 | Raw p95 | Baseline p50 | Baseline p95 | Adjusted p50 | Adjusted p95 | Budget (adj p50 / adj p95) | Result |
|---|---|---|---|---|---|---|---|---|---|---|
| product collection `limit=50` | 30 | 252.9 ms | 281.7 ms | 139.8 ms | 156.7 ms | 113.1 ms | 141.9 ms | ≤ 200 / ≤ 600 ms | PASS |
| product collection `limit=1000` | 30 | 255.2 ms | 277.5 ms | 139.8 ms | 156.7 ms | 115.4 ms | 137.7 ms | ≤ 200 / ≤ 1000 ms | PASS |
| product single order | 30 | 190.0 ms | 203.3 ms | 139.8 ms | 156.7 ms | 50.2 ms | 63.5 ms | ≤ 150 / ≤ 500 ms | PASS |
| product item relationships | 30 | 193.5 ms | 208.2 ms | 139.8 ms | 156.7 ms | 53.7 ms | 68.4 ms | ≤ 150 / ≤ 500 ms | PASS |
| service collection `limit=50` | 30 | 258.6 ms | 286.2 ms | 142.9 ms | 157.2 ms | 115.7 ms | 143.3 ms | ≤ 200 / ≤ 600 ms | PASS |
| service single order | 30 | 197.0 ms | 232.0 ms | 142.9 ms | 157.2 ms | 54.1 ms | 89.1 ms | ≤ 150 / ≤ 500 ms | PASS |

### Projection and backfill idempotence

- `schema_migrations` carries the four new versions applied once:
  `0037_product_order_customer` (04:13:24Z),
  `0038_idx_product_order_customer_customer_idx` (04:13:28Z),
  `0039_backfill_product_order_customer` (04:13:28Z),
  `0040_backfill_product_order_customer_revisions` (04:13:28Z).
- Current projection (read-only DSQL queries): own **133**, inherited **0**,
  total **133**; `product_order` **396**. Own rows equal the admin-derived
  customer-bearing order count (133); inherited rows equal the revision-chain
  derivation (0: all 28 revisions are revisions of no-customer orders).
- Read-only re-run equivalent of the backfill (the `SELECT` side of 0039 and
  the CTE/nearest-ancestor `SELECT` of 0040, counting rows that would be
  inserted) returns **0 rows** for 0039 and **0 rows** for 0040 — the
  `ON CONFLICT … DO NOTHING` / `WHERE NOT EXISTS` idempotence holds on live dev
  data.
- The release built-in smoke added one `cust-1` order (`0f58bb72-…`), so
  admin-derived counts moved from 395→**396** product (64 `customer-a`, 35
  `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 none) and 132→**133** own
  projection rows since the earlier run; service distribution is unchanged
  (185: 163 none, 10 `customer-a`, 12 `party-acme`). All expectations are
  derived at run time.

### D1–D4 and CR-6/CR-10 resolution

| Id | Owner | Status | Live evidence (run `ec5a3c60`) |
|---|---|---|---|
| D1 | test-engineer | **resolved** | Smoke derives every expected count at run time from admin paging + projection: product 396 (64/35/17/17/263), service 185 (163/10/0/12), projection 133 own / 0 inherited, PM product 64 total / page 50 / offset page 14, PM service 10/10, admin/`orderOperations`/machine Client 396 product and 185 service — all dynamic legs PASS. |
| D2 | test-engineer | **resolved** | Portal-linked reads: 26 linked = 12 in-scope 200 + 14 unknown 404 + 0 out-of-scope/no-customer; customer-a umbrella/child fixture counts 0/0 recorded as info (absence never fails). Leg PASS. |
| D3 | devops-engineer | **resolved** | CloudFormation stack-resource discovery (truncated-name fallback) selects both ordering API Lambdas; `GALAXY_POLICY_FORCE_FAIL` and `GALAXY_CEDAR_TARGET_ANY_MODE` absent on both. Leg PASS. |
| D4 | devops-engineer | **resolved** | All six shapes within baseline-adjusted p50/p95 budgets; raw and baseline p50/p95 recorded in the table above. All six legs PASS. |
| CR-6 | devops-engineer | **resolved** | 14 unknown milestone-linked ids classified via admin 404 and asserted clean 404 TMF `Error` for `galaxy-pm` (`unknown_404=14`); leg PASS. |
| CR-10 | devops-engineer | **resolved** | Scoped `state=inProgress` product list total 3 = admin-derived 3, every item inProgress `customer-a`; leg PASS. |

No defect was found in the scoped read behavior itself: assigned reads 200,
out-of-scope/no-customer reads 403 TMF `Error` with no data/count headers,
`auditRecord` 403/200 unchanged, and real-VP `containsAny` allowed/denied as
designed.

## 4. Earlier run history (run 5ee241d6, commit `0c3e6ab9`)

Run 2 applied 29 stacks in release order **`Galaxy-dev-Identity` (22 changes)
→ `Galaxy-dev-ProductOrdering` (16 changes, handler code + migrations
0037–0040 through the `contentHash` migration custom resource; bundle 42 files
/ 25 DDL / 18 async waits, `applied: 42`) → `Galaxy-dev-ServiceOrdering` (12
changes, handler code only)**, all `UPDATE_COMPLETE` (04:03:02Z → 04:13:00Z →
04:14:34Z), `Galaxy-dev-Foundation` unchanged. Built-in smoke passed. The first
live smoke run exited 1 (14 PASS / 20 FAIL) with findings D1–D4 (dev seed/fixture
drift, Portal fixture, truncated Lambda-name lookup, raw-round-trip p50 misses)
and real-VP `containsAny` 5/5 PASS; all four were fixed by commits
`82eb8c3e`/`cbe3cf81`/`e7c0b220` (smoke, tests, design/runbook) and verified in
run 4 above. No production, contract or infra change was needed for the fixes.

## 5. Cost assessment

- **No always-on cost and no new hourly-charged resource.** This change adds
  five Cedar policies in the existing Verified Permissions policy store, one
  DSQL table (`product_order_customer`) plus its async index and 133 rows, and
  handler code in existing Lambdas. No new Lambda, queue, DLQ, scheduler,
  secret, log group, alarm, IAM role, bucket, VPC endpoint or policy store.
- Run 4 only updated existing resources (three ProductOrdering Lambdas, two
  ServiceOrdering Lambdas, the Baseline health Lambda, the PortalEvents AppSync
  API key) — no new resource.
- Verified Permissions is request-priced (one extra `IsAuthorized` per single
  read, plus the collection gate); Aurora DSQL is usage-based for the small
  projection. Idle cost stays near zero; no cost ADR is needed. Free plan
  `FREE` / `ACTIVE`, remaining credits 169.53 USD.
- Dev resources are kept as deployed (all 30 stacks remain; `Foundation`
  unchanged). Cleanup, when the human decides:
  `node scripts/release.mjs teardown --target=dev` — a person runs it in a
  terminal (TTY + typed confirmation; deletes every `Galaxy-dev-*` stack and
  its data, including the projection table and dev seed). Agents cannot run
  teardown.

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

- **Code-review advisories (non-blocking, `factory/review-code.md` cycle 3):**
  CR-11 (minor, tech-writer) runbook section 10 still says the self-check
  prints 51 `PASS` lines (now 56) and does not name the CR-6/CR-10 live leg
  details; CR-1 (minor, backend-developer) dead exported
  `list_item_relationships` helpers; CR-2 (minor, backend-developer) duplicated
  read-gate constants; CR-7 (minor, test-engineer) cloud-suite cleanup leaves
  asynchronously created service orders for throwaway product orders; CR-8
  (minor, test-engineer) dev integration suites derive effective keys from each
  order's own `relatedParty` only (0 inherited rows on current dev); CR-4 (nit,
  test-engineer) Stage 9 log scenario count wording. All advisory, non-blocking.
- **Security review (cycle 3, PASS):** SV-3 minor advisory (runbook self-check
  line count, wording only); no blocker/major; SV-1/SV-2 verified fixed.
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
  `OFF`; (7) no MCP/agent integration; (8) `containsAny` verification —
  verified live (TM-04 passed 5/5; fallback not invoked); (9) spec-driven
  broad reads (no-scoped-role users and M2M clients keep full access;
  out-of-scope known id 403 vs unknown 404 existence disclosure;
  `productOrderId` filter uniform 403); (10) dev Portal fixture — 26 linked
  ids on `customer-a` project `5a7fbdca-…` are 12 in-scope 200 + 14 unknown 404
  and no customer-a umbrella/child orders exist (recorded as info; umbrella/
  child rule covered by unit/contract/security fixtures).
- **Stage 11 evidence status:** all tasks 10.1 and 10.2 acceptance evidence is
  recorded above (release exit 0; live smoke exit 0 with 37/37 legs; TM-04
  real-VP 5/5; projection 133 own / 0 inherited; backfill re-run 0 rows;
  baseline-adjusted p50/p95 within budgets for all six shapes). The
  cloud-gated dev suite `tests/integration/test_scope_order_reads_to_assigned_customers.py`
  was not re-run in this stage (its 12/12 PASS at `e7c0b220` is the test
  engineer's recorded receipt; dev Lambda concurrency is 10 and one live suite
  runs at a time).

## 8. Next steps (director)

1. Mark tasks 10.1 and 10.2 checked (only the director updates checkboxes).
2. Proceed to archive per the factory flow; no residual blockers.

No secret, token, password or raw log is included in this report.
