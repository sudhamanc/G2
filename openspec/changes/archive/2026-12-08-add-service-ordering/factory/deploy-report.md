# Deploy report — add-service-ordering (Galaxy-dev-ServiceOrdering, dev / us-east-2)

Deployed by the devops-engineer (deploy stage, tasks 10.1–10.2). Profile `aws-toolkit`,
region `us-east-2`. The human pre-approved all `cdk deploy` calls for this run.

> **Status: PASS (re-deploy 2026-12-07).** The m-0437 defect is fixed (d657c52) and
> re-deployed; demo legs 2 (CPQ happy per-site) and 7 (PONR) now **pass**. See
> "Re-deploy after m-0437" below. The original run's findings are retained for the record.
>
> **Original status: CHANGES_REQUESTED.** The deploy itself is **complete and healthy** — every
> stack is `CREATE_COMPLETE`/`UPDATE_COMPLETE`, `cdk diff` re-run is a no-op, the
> migration + hub-registration custom resources completed, `npm run smoke` is green, and
> the service-ordering API works end to end (auth, 401, decomposition, status report,
> hold/unhold, cancellation, dual-entry guard, event pipeline). **However**, the demo's
> central happy leg — per-site decomposition of the CPQ simulator's three-site order —
> is **blocked by a cross-component defect** (board **m-0437**): the decomposition reads
> `place[].id`, but product orders conforming to the product-ordering contract (and every
> CPQ-simulator order) carry `place[].code`, so all sites are dropped and the order
> under-decomposes to its single per-item RFS item instead of 3 per-site CFS + 1 RFS.
> This is recorded, not papered over; it needs a fix + arbitration before the change can
> be considered demo-complete. See "Demo dry-run" and "Defect" below.

## 1. Preflight

- **Credentials valid** — `aws sts get-caller-identity --profile aws-toolkit` → account
  `203407759531`, `AccountFullAccessRole`. No `aws login` needed.
- **Account plan** — `aws freetier get-account-plan-state` → `accountPlanType: FREE`,
  `accountPlanStatus: ACTIVE`, remaining credits ≈ $159.63. All services used (Lambda,
  API Gateway HTTP API, EventBridge bus + Scheduler, SQS, DynamoDB on-demand, Aurora DSQL,
  Secrets Manager, Verified Permissions, Cognito) are available on the Free plan.
- **Bootstrap present** — `CDKToolkit` in us-east-2 is `CREATE_COMPLETE`. No re-bootstrap.
- **`npm run infra:check` green** — all workspaces lint/typecheck/test pass; `cdk synth`
  cdk-nag clean (0 findings). (A corrupted `.venv` pydantic install — missing `py.typed` —
  was repaired with a clean `uv sync --all-packages` before the gate; not a code issue.)
- **§7 deviation check — none.** The synthesized templates contain only serverless /
  pay-per-use resources: 0 `us-east-1` references, no VPC/NAT, no hourly-charge service.

## 2. Branch integration (merge of fix-event-hub-followups)

The deployed `Galaxy-dev-EventHub` runs the **fix-event-hub-followups** code (m-0082
activation verification, m-0346 rule-delete path, m-0353 canary re-publish, probe queue),
but that change's branch was **not merged** into `change/add-service-ordering` — this
branch's EventHub code predated it. Deploying EventHub from this branch as-is would have
**reverted those deployed fixes**. I merged `change/fix-event-hub-followups` into the
branch (commit `4ba09fd`) so the runbook §3j guarantee holds: the EventHub redeploy
carries the m-0082 fixes **plus** the `service_ordering_outbox` sweeper registry entry.
Board-message id collisions (the m-0211 class) were resolved by renumbering the 63
follow-ups messages into m-0374..m-0436 with thread refs remapped; this change's messages
keep their original ids. `npm run infra:check` re-ran green on the merged tree.

## 3. Deploy (task 10.1)

`npx cdk deploy Galaxy-dev-Identity Galaxy-dev-ComponentIdentities Galaxy-dev-EventHub
Galaxy-dev-ProductOrdering Galaxy-dev-ServiceCatalog Galaxy-dev-ServiceOrdering
--profile aws-toolkit --require-approval never` → all six **succeeded** (total ≈ 626 s;
ServiceOrdering ≈ 209 s incl. migrations + hub registration).

| Stack | Status | Notes |
|---|---|---|
| Galaxy-dev-Identity | UPDATE_COMPLETE | Cedar schema += `manageServiceOrder` + `ServiceOrder` entity |
| Galaxy-dev-ComponentIdentities | UPDATE_COMPLETE | += service-ordering M2M client + secret; `PublisherClientIds`/audience lists updated |
| Galaxy-dev-EventHub | UPDATE_COMPLETE | `GALAXY_OUTBOX_TABLES` += `service_ordering_outbox`; audience += service-ordering client; carries the follow-ups fixes |
| Galaxy-dev-ProductOrdering | UPDATE_COMPLETE | `GALAXY_AUTH_AUDIENCE` += service-ordering client id |
| Galaxy-dev-ServiceCatalog | UPDATE_COMPLETE | `GALAXY_AUTH_AUDIENCE` += service-ordering client id |
| Galaxy-dev-ServiceOrdering | **CREATE_COMPLETE** | new stack |

All five additive entries (design › Migration Plan steps 1–5) shipped. The
`Custom::GalaxyServiceOrderingMigrations` resource ran the `service_order*` DSQL
migrations (five tables + outbox + async indexes) and `Custom::GalaxyServiceOrderingHubRegistration`
registered the deploy-time listener — both `CREATE_COMPLETE`. **Re-deploy is a no-op**
(`cdk diff Galaxy-dev-ServiceOrdering` → "There were no differences").

### Endpoints (from `infra/cdk-outputs.dev.json`)

| Resource | Value |
|---|---|
| **ServiceOrdering API** | `https://byzjsihj56.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/serviceOrderingManagement/v5`) |
| ServiceOrdering delivery queue | `galaxy-eventhub-service-ordering` (`https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-eventhub-service-ordering`) |
| EventHub API | `https://aewequ8r24.execute-api.us-east-2.amazonaws.com` |
| ProductOrdering API | `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com` |
| ServiceCatalog API | `https://qfvmpxvsgj.execute-api.us-east-2.amazonaws.com` |
| ProductCatalog API | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` |
| CPQ simulator API | `https://tqwg6ahlk2.execute-api.us-east-2.amazonaws.com` |

## 4. Smoke (task 10.2)

`npm run smoke` → **exit 0 (green)**:
- Baseline health: HTTP 200, `status: ok`, opaque version `3e858c15daca1272`.
- event-hub unauthenticated 401 probe → TMF 401 (`code=401 reason=MissingToken`) ✓ — this
  also confirms the EventHub Lambda bundle is **not** truncated (the `jwt` import canary).
- product-catalog 401 probe → TMF 401 ✓.
- service-catalog 401 probe → TMF 401 ✓.

**Note (runbook inaccuracy):** runbook §3j states "`npm run smoke` includes the
unauthenticated service-ordering probe." `scripts/smoke-test.mjs` has **no**
service-ordering probe (only event-hub, product-catalog, service-catalog), and no task
ever added one. The service-ordering 401 was therefore verified manually below (demo
step 1). Recommend a follow-up to either add the probe or correct the runbook sentence.

## 5. Demo dry-run (docs/demo/add-service-ordering.md, task 10.2)

Run against dev with a `galaxy-admin` token (programmatic `USER_PASSWORD_AUTH` sign-in;
password read from Secrets Manager at run time). Setup completed: seeded an active product
spec, two fulfillable service specs (CFS + RFS, each with the proven 4-step IT pattern),
an active decomposition rule, re-pointed the CPQ happy template at the seeded spec
(DynamoDB data update, board m-0281), set the simulator to `happy`/sync pointed at
product-ordering, and registered a `component=service-ordering` hub listener.

| Step | Result |
|---|---|
| 1. No token → 401 | PASS — `HTTP/2 401`, TMF body `{code:401, reason:MissingToken}` |
| 2. Happy three-site decomposition (CPQ order) | **BLOCKED** — see Defect. CPQ order decomposed to **1 item (RFS)** instead of 4 (3 per-site CFS + 1 RFS) |
| 3. ServiceOrderCreateEvent on the listener | PASS — `galaxy.service-ordering.ServiceOrderCreateEvent` (`source: urn:galaxy:service-ordering`) delivered to the listener queue; event pipeline (outbox → hub → queue) works |
| 4. Re-trigger / dual-entry guard | PASS — exactly one service order per product order (count = 1) |
| 5. Missing rule → whole-order failure | PASS — `400` naming the item, durable failure report retrievable via `GET /decomposition/{po}` (`status: failed`), **0** service orders (all-or-nothing) |
| 6. Status report + hold freeze | PASS — `firstActivity`→`inProgress`, `hold`→`held`, report while held→**`409`**, `unhold`→`inProgress` |
| 7. PONR-aware cancellation | **BLOCKED** — needs the site-a CFS item from the happy order, which does not exist (same Defect) |
| 8. Immediate cancellation (+ per-site with correct shape) | PASS — an order built with `place[].id` decomposed to **4 items (3 per-site CFS + 1 RFS)**, sites `site-a/b/c`, `bandwidthMbps:500` mapped; immediate cancel of the `acknowledged` order → `cancelled` |

**Step 8 is the controlled experiment that isolates the defect:** the per-site
decomposition logic is **correct** — it produces 3 per-site CFS + 1 per-item RFS when the
order carries `place[].id`. It fails **only** when the order carries `place[].code` (the
CPQ/contract shape). The defect is the field mismatch, not the fan-out logic.

## 6. Defect (board m-0437 — needs fix + arbitration)

**service-ordering per-site decomposition drops CPQ-shaped orders.**
`_bounded_sites` (`services/service-ordering/src/service_ordering/decomposition.py:166-174`)
reads `entry.get("id")` and **drops** any `place` entry without a non-empty string `id`
(logging only a warning). But product orders conforming to the **product-ordering
contract** (`contracts/openapi/product-ordering.yaml:285-288, 381-384`) — and therefore
every CPQ-simulator order — carry `place` entries as `{@type: GeographicSite, code, name,
status}`: **`code`, not `id`**. Result: all sites are dropped and the order under-decomposes
to its per-item RFS only.

- **Evidence:** stored product order `17b32880-…` (created via the CPQ happy scenario)
  carries `place[].code`; its service order has 1 item. The same flow with `place[].id`
  (demo step 8) yields 4 items.
- **Impact:** any order conforming to the product-ordering contract silently
  under-decomposes (no per-site CFS work, only a warning log). This is the demo's central
  story. The real-AWS integration suite (task 8.3) passes **only** because its
  `_order_payload` (`tests/integration/test_service_ordering_dev.py:1145-1151`) builds
  orders with `place[].id`, bypassing the contract's `code` shape.
- **Needs arbitration (factory):** should service-ordering read `place[].code` (or
  id-or-code), or should the product-ordering contract / CPQ simulator emit `id`? I did
  **not** paper over it with a template data-fix (that would hide the defect for real
  orders). Owner: backend-developer (service-ordering decomposition), with a regression
  test that exercises the CPQ/contract `place[].code` shape.

## 7. Idle-cost assessment

**No hourly-charged service is added.** The ServiceOrdering stack is entirely
serverless / pay-per-use: 4 Lambdas (API, consumer, migration, hub-registration — all
scale-to-zero), 1 SQS standard queue + DLQ (pay-per-request), API Gateway HTTP API route
(per-request), DSQL tables (migrations, one-time), 3 Cedar policies (free), and **one**
Secrets Manager secret (`galaxy/dev/service-ordering/m2m-client-secret`, ≈ $0.40/month).
The EventHub/ProductOrdering/ServiceCatalog/ComponentIdentities changes are additive
config/env only — no new always-on resources. 0 `us-east-1` references, no VPC/NAT.

## 8. Rollback notes

- CloudFormation rolled back nothing (all stacks succeeded). To revert the change:
  `cdk destroy Galaxy-dev-ServiceOrdering` removes the new stack; the five additive
  entries (ComponentIdentities registry, Identity schema action, EventHub outbox registry,
  ProductOrdering/ServiceCatalog audience) are config-only and revert by re-deploying those
  stacks from a branch without the entries. The dedicated M2M client + secret are removed
  explicitly per runbook §5 (the provisioner delete is a no-op by design, ADR-0004/T-24).
- The `fix-event-hub-followups` merge (commit `4ba09fd`) is additive to the branch; it does
  not alter deployed EventHub behavior beyond what is already live.

## 9. Cleanup command

```bash
cd infra && npx cdk destroy Galaxy-dev-ServiceOrdering --profile aws-toolkit
```

(Plus the additive-entry reverts above if a full teardown is wanted. Human approval gate.)

---

*Handoff: **CHANGES_REQUESTED** — deploy complete and healthy, smoke green, demo 6/8 legs
pass; the per-site happy leg (step 2) and the PONR leg (step 7) are blocked by defect
m-0437 (place `code`-vs-`id` mismatch), which needs a fix + arbitration before the change
is demo-complete. The real-AWS integration suite (task 8.3, test-engineer) should, when it
runs, add a leg exercising the CPQ/contract `place[].code` shape so this is caught in CI.*

---

# Re-deploy after m-0437 (2026-12-07) — devops-engineer

> **Status: PASS.** The m-0437 fix is deployed and demo legs 2 + 7 pass. The EventHub
> stack was **not** regressed — the re-deploy actually *restored* two live fixes that
> shared-dev drift had removed (see "Drift found and corrected").

## R1. The m-0437 fix

Defect m-0437 (per-site decomposition read `place[].id` instead of the contract's
`place[].code`) was fixed by backend-developer in **d657c52** ("decomposition reads
place[].code"), with a regression test exercising the CPQ/contract `code` shape.

## R2. Merge of fix-event-hub-followups (regression guard)

This branch last merged `change/fix-event-hub-followups` at **4ba09fd** — *before* the
event-hub fixes **d21cee7** (deferred queue teardown) and **4be7462** (sweeper ListRules +
SQS reclaim grants), which were live in dev. Deploying EventHub from this branch without
them would have regressed those fixes.

Merged `change/fix-event-hub-followups` (through **1e746d4**) into `change/add-service-ordering`
as merge commit **9d98f2b**. Conflicts resolved keeping both sides' intent:
- `infra/lib/event-hub-stack.ts` + test: comment-only conflict; `GALAXY_OUTBOX_TABLES`
  keeps `service_ordering_outbox` **and** the event-hub IAM fixes.
- Board message id collision (m-0364..m-0374 used by both branches): ours kept, theirs
  renumbered to **m-0443..m-0453** with thread/body refs remapped.
- `infra` tests re-run green on the merged tree (event-hub + service-ordering stacks, 55 tests).

## R3. Drift found and corrected

`cdk diff` before the re-deploy showed the shared dev environment had **drifted** from this
branch (other changes re-deployed stacks from branches lacking the service-ordering entries):
- **Galaxy-dev-Identity** was missing `manageServiceOrder` + `ServiceOrder` in the Cedar
  schema (live schema had `manageProductOrder` but not `manageServiceOrder`) — service-ordering
  authorization would have failed.
- **Galaxy-dev-EventHub** sweeper role was missing the `events:ListRules` grant on
  `rule/galaxy-events/*` (DEF-6.2-3) and the `sqs:GetQueueUrl`/`sqs:DeleteQueue` reclaim
  grants (m-0372).

The re-deploy of these stacks **restored** both. Post-deploy verification:
- Live Identity schema now has `manageServiceOrder` (action) + `ServiceOrder` (entityType). ✓
- Live EventHub sweeper role now has `events:ListRules` on `rule/galaxy-events/*` and the
  SQS reclaim grants. ✓
- Live EventHub `GALAXY_OUTBOX_TABLES` includes `service_ordering_outbox`; the EventHub API
  audience includes the service-ordering M2M client (`1prd7dumpke55abt59kosgcgal`). ✓

## R4. Deploy (re-deploy)

`npx cdk deploy Galaxy-dev-Identity Galaxy-dev-EventHub Galaxy-dev-ServiceOrdering
--profile aws-toolkit --require-approval never` → all three **UPDATE_COMPLETE** (total ≈ 179 s;
ServiceOrdering ≈ 23 s, a Lambda code update carrying the m-0437 fix — no migration changes).

| Stack | Status | Notes |
|---|---|---|
| Galaxy-dev-Identity | UPDATE_COMPLETE | Cedar schema restored `manageServiceOrder` + `ServiceOrder` |
| Galaxy-dev-EventHub | UPDATE_COMPLETE | sweeper IAM fixes restored (ListRules `rule/galaxy-events/*`, SQS reclaim) |
| Galaxy-dev-ServiceOrdering | UPDATE_COMPLETE | m-0437 fix (decomposition reads `place[].code`) |

Endpoints unchanged (API ids stable): ServiceOrdering `https://byzjsihj56.execute-api.us-east-2.amazonaws.com`.
`infra/cdk-outputs.dev.json` merged (11 stacks; the temporary pre-redeploy backup was removed after the merge was verified).

## R5. Smoke

`npm run smoke` → **exit 0 (green)**: baseline health 200 `status: ok`; event-hub /
product-catalog / service-catalog unauthenticated 401 probes all TMF 401. ✓

## R6. Demo legs 2 + 7 (the previously-blocked legs)

Run against dev with a `galaxy-admin` token, reusing the existing seeded catalog (active
product spec `839ba791…`, active decomposition rule `1920ee76…`, CPQ happy template pointing
at it with three `place[].code` sites). Transcripts:
`factory/demo-transcripts/leg2-cpq-happy-persite.txt`, `factory/demo-transcripts/leg7-ponr-cancellation.txt`.

- **Leg 2 — CPQ happy per-site fan-out: PASS.** The CPQ simulator's three-site order
  (product order `e153147b…`, `place[].code` = site-a/b/c) decomposed to a service order
  (`e1d2cfaa…`) with **4 items**: three per-site CFS (site-a/b/c, `bandwidthMbps:1000`
  mapped) + one per-item RFS; all `pastPONR:false`, `productOrderItemId:"1"`, rule v1.
  `X-Total-Count: 1` (exactly one service order per product order). The m-0437 fix is
  confirmed: the contract `code` shape now fans out per site.
- **Leg 7 — PONR-aware cancellation: PASS.** Reported `firstActivity` + `pastPONR:true` on
  the site-a CFS item → state `inProgress` (PONR fact stored). `cancelServiceOrder` →
  **201** with a cancellation record whose `pastPonrReport` names the site-a item
  ("Installation crew dispatched; materials consumed."); the service order was **NOT
  cancelled** (state stays `inProgress`). A second cancel with a fresh key returns **409**
  (a cancellation record already exists for the order) — expected.

## R7. Verdict

**PASS.** The m-0437 fix is deployed; demo legs 2 + 7 pass; smoke green; EventHub not
regressed (its live fixes were restored). The change is demo-complete for the decomposition
edge.

## R8. Cleanup command (unchanged)

```bash
cd infra && npx cdk destroy Galaxy-dev-ServiceOrdering --profile aws-toolkit
```
(Plus the additive-entry reverts if a full teardown is wanted. Human approval gate.)

## R9. Surgical redeploy — CPQ simulator async-channel fix (73fd545), verification

**Context.** The async-channel ClientError (`InvalidParameterValue` — SQS rejects empty
String attribute values) was root-caused and fixed in commit 73fd545: the simulator's async
path read the raw `X-Correlation-Id` header (empty when absent) instead of the active
correlation context (`get_correlation()`). The deployed CPQ simulator function still ran
the pre-fix code. This worktree is behind the cumulative deployed state, so the fix was
applied as a **surgical `update-function-code`** — no stack/template change, no full
`cdk deploy`.

### Bundle rebuild

- Fresh bundle rebuilt from the current tree (commit 73fd545), replicating `UvLocalBundling`
  (`infra/lib/constructs/galaxy-python-function.ts`): `uv export --frozen --no-emit-project
  --no-hashes --no-dev` → manylinux `aarch64-unknown-linux-gnu` wheels (`--python-version
  3.13 --only-binary :all:`) → service `src/` + both uv workspace library sources
  (`packages/py-common/src`, `packages/fulfillment-dsl/src`), `__pycache__` excluded.
- **32,232,844 bytes / 3,425 files**; `unzip -t` integrity OK; the fixed
  `cpq_simulator/router.py` verified inside the bundle (`get_correlation` present, no
  raw-header fallback); `galaxy_common`, `jwt`, `galaxy_fulfillment_dsl` present.
- The stale `.deployed-cpq/` directory (pre-fix `cpq.zip` / `cpq_diag.zip` — the deployed
  function's prior CodeSize 32,589,124 matched `cpq_diag.zip`, confirming the old code was
  live) was removed after the update.

### update-function-code

`aws lambda update-function-code --function-name
Galaxy-dev-CpqSimulator-CpqSimulatorApiFunction88D-kQBuDeHEcGx4 --zip-file fileb://…`
(approval-gated; pre-approved for this run):

| Field | Before | After |
|---|---|---|
| LastUpdateStatus | Successful | **Successful** |
| CodeSize | 32,589,124 | **32,232,844** |
| CodeSha256 | `hrsOwH4oBMMHRKf4Cowbbdyr6DV+aJSRFKNBJ5Fftnc=` | **`VOffU1whanqSwFTBlGRqIUTg00JuO7079+qezDRaTeE=`** |

The deployed CodeSha256 matches the uploaded zip exactly.

### Async leg — the assigned fix is verified working; the leg still fails on a test-side expectation

`test_so_dev__async_channel__service_orders_created_create_event`:

- **The ClientError is gone.** The async submission now completes: `status: completed`,
  `responseStatus: 200`, `responseBody: {accepted: true, channel: sqs, messageId: …}` —
  SQS accepted the message with a non-empty correlation id (the pre-fix code failed here
  with `InvalidParameterValue`). The 73fd545 fix is confirmed deployed and effective.
- **The leg still fails** at `async submission carried no orderId` — a **test-side
  expectation defect**, not an infra or simulator defect: the test requires `rec["orderId"]`
  on the async submission record, but the simulator's async channel is fire-and-forget by
  design (design §5.3 — "one delivery, acceptance recorded"; `_run_async` returns
  `orderId: None`; the spec scenario records the submission "with the asynchronous channel
  marker and the acceptance result" — no order id). The CPQ simulator's own suite
  (`tests/integration/test_cpq_simulator_dev.py`) asserts the AsyncAcceptance shape without
  an orderId. The product order id is only known after the order-intake stub consumes the
  message; the test must obtain it another way (e.g. poll product-ordering by
  `externalId it-async-<run_id>`, or wait for the ProductOrderCreateEvent and read the id
  from it). Raised on the board for test-engineer (red-flag).

### Full suite — 20/22

`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_service_ordering_dev.py -q`
→ **2 failed, 20 passed** (474.89 s):

1. `test_so_dev__async_channel__…` — the test-side orderId expectation above (fix verified
   working; the leg is blocked on the test fix).
2. `test_so_dev__sync_trigger__traceable_per_site_service_order_create_event` — **flaky**:
   failed in the full run at the final event-count assertion ("expected exactly one create
   event, got 0", 150 s poll) but **passed on isolated re-run** (43.87 s). Not a regression
   from this update — the update touches only the CPQ simulator's correlation-id handling,
   and the sync path plus all 20 other legs (including every happy_order-dependent leg)
   passed.

### Drift note

The deployed function's code now intentionally differs from the CDK template's asset hash
(this worktree is behind the cumulative state). The next full `cdk deploy` of
`Galaxy-dev-CpqSimulator` from a worktree containing 73fd545 will re-point the template at
the fixed asset and converge — no action needed.

### Idle cost / rollback

No new resources; no hourly/idle cost introduced. Rollback = re-upload the previous bundle
(pre-fix CodeSha256 `hrsOwH4oBMMHRKf4Cowbbdyr6DV+aJSRFKNBJ5Fftnc=`) or a full stack
redeploy. Cleanup command unchanged (R8).
