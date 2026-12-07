# Deploy report — add-service-ordering (Galaxy-dev-ServiceOrdering, dev / us-east-2)

Deployed by the devops-engineer (deploy stage, tasks 10.1–10.2). Profile `aws-toolkit`,
region `us-east-2`. The human pre-approved all `cdk deploy` calls for this run.

> **Status: CHANGES_REQUESTED.** The deploy itself is **complete and healthy** — every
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
