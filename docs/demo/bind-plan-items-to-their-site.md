# Demo: bind-plan-items-to-their-site — every plan item records the site its work is for

**Change `bind-plan-items-to-their-site`** (roadmap row 10, initiative
`order-walking-skeleton`). The first live walks of the walking-skeleton demo
stopped on the first per-site work: plan items of a single-site service order
item were stored with `site_id` NULL, so the call-step payload handed to the
integration hub carried no `siteId`, the delivered `cosmos`/`oso` request
mappings rendered no `siteRef`, and both simulators refused the work with 400.
Now **every plan item records the site its work is for at creation** — its
per-site fan-out branch site when it is a member of one, otherwise the single
site its service order item names, otherwise none — the work requests Cosmos
and OSO receive carry their `siteRef`, and the demo's Act 3 plan check no
longer expects the optional `processFlowSpecification` attribute the service
does not return.

~5 minutes of beats against **dev** after the operator release gate. Every
step names the exact command and its expected observable result. Design
[`openspec/changes/bind-plan-items-to-their-site/design.md`](../../openspec/changes/bind-plan-items-to-their-site/design.md),
spec delta
[`specs/orchestration/spec.md`](../../openspec/changes/bind-plan-items-to-their-site/specs/orchestration/spec.md),
ADR
[`0053-plan-item-site-binding-at-creation.md`](../adr/0053-plan-item-site-binding-at-creation.md),
runbook
[`docs/runbooks/walking-skeleton-demo.md`](../runbooks/walking-skeleton-demo.md),
base demo guide
[`docs/demo/wire-walking-skeleton-demo.md`](wire-walking-skeleton-demo.md).

> **Status note (docs stage).** The binding rule, the amendment call site, the
> demo plan check and the description-only contract edits are delivered and
> offline-verified at the build stage (orchestration unit suites; the script's
> `--dry-run` and its corrected Act 3 plan check). The contract, integration and
> security suites, the **live dev run** and the release run at the test and
> deploy stages and are recorded in the change's `factory/` reports; no live
> pass is claimed here.

## Prerequisites and setup (before the demo)

- **Release applied (deploy-stage operator gate, task 5.1):** the single
  pre-approved `node scripts/release.mjs apply --target=dev`, then
  `node scripts/smoke-test.mjs`. The release redeploys `orchestration` and
  releases the simulator settings fix (`6c858055`) and the demo registration
  fix already on main. Nothing new is provisioned: no CDK diff, no new AWS
  resource, no DDL or migration, no new index, no new secret, region
  `us-east-2`, idle cost 0.
- **AWS session:** `aws login --profile aws-toolkit`.
- **Stack outputs current:** `infra/cdk-outputs.dev.json` present and refreshed
  (`node scripts/merge-cdk-outputs.mjs` after the deploy).
- **No extra seed or onboarding.** The demo registers its own run-suffixed
  catalog, pattern and rule artifacts and builds a fresh three-site order on
  each run. Plans stored before this change keep NULL sites — there is no
  back-fill — and the demo reads none of them.
- **Optional offline check (zero network calls, needs an outputs file):**

  ```bash
  # from the repository root
  AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py --dry-run --run-id demo1
  ```

  **Expected:** exit `0`; stdout is one JSON document of the planned request
  bodies, stderr prints the summary line; the plan assertion, the site
  assertions, the work requests and the `siteRef` mappings are the same bodies
  the live run sends.

## The one command

```bash
# from the repository root
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py
# where boto3 is not installed in the interpreter:
AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/demo-walking-skeleton.py
```

**Expected:** exit `0`; every assertion prints `PASS`. Wall-clock target ≤ 5
min typical, hard cap 8 min (`--timeout` default 480 s). The script prints run
ids, states, reasons and links only — it reads
`galaxy/dev/identity/admin-user-password` and
`galaxy/dev/identity/pm-user-password` at run time, in memory, and never
prints a secret value. `run artifacts:` lists the plan id used in Beat 1's
optional read.

## Beat 1 — the plan: 12 items carrying `site-a`, `site-b` and `site-c` (0:60)

The Act 3 plan check reads the plan read's embedded `job[]`
(`GET /processFlow/{id}`) and adds no API call:

```text
PASS  orchestration plan built  — planId=<plan> state=active orderId=<main-order>
PASS  orchestration plan active  — planId=<plan> state=active jobs=12
PASS  plan item count 12  — jobs=12 expected=12
PASS  plan decomposition per site  — sites=site-a,site-b,site-c pairs=12 expected=12
PASS  plan jobs carry patternId and patternVersion 1  — patternId=<pattern> patternVersion=1 mismatches=0
PASS  plan job states in the item-state vocabulary  — jobs=12 states=completed,pending,waiting invalid=0
```

**Expected:** the three-site order's plan has 12 items — `pilot-check`,
`cosmos-activate`, `oso-activate` and `service-live` for each of `site-a`,
`site-b` and `site-c` (four items per site), each job reporting its `siteId`,
its `patternId` and `patternVersion` 1, and a state from the item-state
vocabulary (`pending`, `running`, `waiting`, `completed`, `failed`, `fallout`,
`skipped`, `compensating`, `compensated`, `cancelled`, `rolled_over`). The
check asserts **nothing** about `processFlowSpecification`: the plan read
reports `id`, `href`, `@type`, `state`, `serviceOrderId`, `productOrderId`,
`generation`, `jeopardy` and the embedded items, and omits the
contract-optional attribute; `fields=processFlowSpecification` returns 200 with
the identity attributes and no value.

Optional direct read — the same site on the plan's job collection and the
`siteId` filter (take `PLAN_ID` from `run artifacts: plan=<plan>`; sign in as
`galaxy-admin` at run time and use the access token in a shell variable —
never print it):

```bash
ORCH_BASE=<Galaxy-dev-Orchestration ApiEndpoint output>/tmf-api/processFlowManagement/v4
curl -s -D - -o /dev/null "$ORCH_BASE/processFlow/$PLAN_ID/job?siteId=site-a&limit=20" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | grep -i "^HTTP\|^x-total-count\|^x-result-count"
curl -s "$ORCH_BASE/processFlow/$PLAN_ID/job?siteId=site-a&limit=20" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.[] | "\(.stepId) \(.siteId)"'
```

**Expected:** `HTTP/2 200`, `x-total-count: 4`, `x-result-count: 4`; the jq
output lists exactly `pilot-check site-a`, `cosmos-activate site-a`,
`oso-activate site-a`, `service-live site-a`. The `siteId` filter is the
existing bound predicate on the stored column; a stored-without-site plan
matches 0.

## Beat 2 — Cosmos and OSO accept the work with their `siteRef` (0:45)

The call-step payload handed to integration-hub keeps the key `siteId`
(`{"serviceOrderItemId", "siteId", "serviceCharacteristic"}` — `null` when the
item has no site); the delivered `cosmos` and `oso` JSONata request mappings
render `payload.siteId` into the work request's `siteRef` with **no mapping
change** (`listWork` uses `queryParams {"siteRef": "siteId"}`).

```text
PASS  all 12 plan items completed  — ...
PASS  cosmos work-record count 4  — ...
PASS  oso work-record count 3  — ...
```

**Expected:** every Cosmos and OSO work request carries the item's site as
`siteRef` (`site-a`, `site-b` or `site-c`) and the simulators accept it
(201 with the work reference echoing `siteRef`); 4 Cosmos work records are the
three first attempts plus the retry's new work in Beat 3, and 3 OSO work
records are the three original works. A request without a usable `siteRef`
would be refused 400 `siteRef is required` — the no-site path below.

## Beat 3 — the scripted failure is recovered from the fallout queue (0:45)

Cosmos is set to `partial-failure` with callbacks suppressed for the leg:
site-c's `cosmos-activate` fails in flight (the wait times out at
`jeopardyAfter` `PT18S` → raise-jeopardy → poll `PT5S` → vendor `failed`).

```text
PASS  exactly one open fallout task  — ...
PASS  fallout from the polling fallback  — failureReason=polling reported failure
PASS  fallout task at attempt 1  — attempts=1
PASS  site-c cosmos-activate item in fallout  — ...
PASS  fallout retry accepted  — HTTP 200 taskId=<fallout-task> state=resolved lastAction=retry
PASS  site-c item completed on attempt 2  — itemId=<site-c-item> attempt=2
PASS  all 12 plan items completed  — ...
PASS  orchestration plan completed  — ...
PASS  order status itemsCompleted 12  — ...
PASS  product order completed  — ...
```

**Expected:** one open fallout task whose `failureReason` is
`polling reported failure` and `attempts` 1; the operator retry
(`POST /falloutTask/{id}/actions {"action": "retry", ...}` with an
`Idempotency-Key`, driven from Studio's fallout queue) re-runs the step on
attempt 2 against cosmos `happy-path`; the item completes by signed callback;
plan `completed`, order `completed` (12/12, `jeopardy: false`), product order
`completed`. This scripted failure is the **polling fallback on a site-c item
that does carry `site-c`** — it is not the no-site refusal below.

## Beat 4 — the rule, write-once, and the no-site path (0:45)

One pure rule, applied after expansion at both insert paths in
`services/orchestration/src/orchestration/plan_builder.py` (`bound_site` /
`bind_item_site`): plan build in `build_plan_for_service_order` and the
amendment's added items in `commands.apply_amendment`.

```mermaid
flowchart TD
  A["Expanded item for service order item soi"] --> B{"member of a per-site fan-out branch (branch site b)?"}
  B -- "yes" --> C["record b (branch wins)"]
  B -- "no" --> D{"sites_of(soi) has exactly one site?"}
  D -- "yes" --> E["record that one site"]
  D -- "no: several sites or none" --> F["record no site — nothing inferred"]
```

- The site comes only from the order: the fan-out branch or the
  de-duplicated, order-preserving `sites_of(soi)` over
  `serviceOrderItem.service.place` (taking `id` or `code`). No site is
  inferred, defaulted or chosen from several. A service order item naming the
  same site twice (`{"id": "site-a"}`, `{"code": "site-a"}`) counts as one
  site and records `site-a`; three distinct sites or an empty `place` record
  none.
- The expander's `validate_sample` runs on every sample
  (`^[A-Za-z0-9._-]{1,64}$`, at most 100 distinct sites, at most 500 expanded
  items): an invalid or missing sample for a fan-out pattern is refused 400
  `InvalidSample` before any plan, item or outbox row is written.
- **Write-once:** the site is written only at item creation. An amendment-added
  item binds by the same rule; an item that already exists keeps the site
  recorded at its creation — an in-place amend refreshes only
  `input_fingerprint` and `input_values` and never writes `site_id`. Duplicate
  build triggers and duplicate revision notifications return the original
  result and write nothing (`UNIQUE (service_order_id)`, revision
  compare-and-set, `Idempotency-Key`). A revision that changes the `place` of
  an item amended in place shows the change only in the `revisionAmended`
  audit old/new `siteId`, not on the item row.
- **No back-fill:** plans stored before this change keep NULL sites on reads,
  duplicate triggers and amendments; there is no migration, sweep or write path
  that recomputes a stored site.

**The no-site path** — an item whose service order item names several sites or
none is stored without a site and executed like any other item; nothing is
refused at build or amendment, and no site is invented.

```mermaid
sequenceDiagram
  autonumber
  participant EX as Plan-item durable execution
  participant IH as Integration hub
  participant SIM as Cosmos or OSO simulator
  participant DB as Aurora DSQL
  participant OP as Operator in Studio
  EX->>IH: POST /invoke payload with siteId null
  IH->>SIM: mapped work request with no usable siteRef
  SIM-->>IH: 400 siteRef is required
  IH-->>EX: failed with error code target-4xx, retryable false
  EX->>DB: one transaction: item fallout, one open fallout task, PlanItemFalloutEvent outbox row
  Note over EX: PlanItemFalloutEvent carries no siteId
  EX->>EX: waits on the operator control callback
  OP->>EX: retry (attempt+1, new Idempotency-Key)
  EX-->>OP: refused again at the vendor, back to fallout
  OP->>EX: compensate (pre-PONR) or cancel
```

One transaction writes item state `fallout`, exactly one open fallout task
(`failureReason` = redacted message ≤ 500 chars, `failureCode` null as
delivered, `attempts` = attempt, `payload = {"stepId", "reason"}`), one
`PlanItemFalloutEvent` outbox row **without `siteId`** and one audit
`stateChange`. There is no automatic retry loop: the operator's `retry` repeats
the attempt once and returns to fallout; `skip`, `compensate` (pre-PONR) and
`cancel` remain in Studio. This path is proven by the tests — the Act 3
scripted leg above is the polling failure, not a missing-site refusal.

## Beat 5 — where the site is reported, and what did not change (0:45)

| Surface | With a recorded site | Without one |
|---|---|---|
| Job read `GET /job/{id}` and embedded `job[]` of `GET /processFlow/{id}` | `siteId` present | attribute absent |
| `siteId` filter on `GET /job?siteId=` and `GET /processFlow/{id}/job?siteId=` | existing bound predicate, `X-Total-Count`/`X-Result-Count` reflect matches (4/4 for `site-a` of the 12-item plan) | 0 matches |
| Events `PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`, `PlanItemAtRiskRaisedEvent`, `PlanItemAtRiskClearedEvent` | `siteId` at `data.event.planItem.siteId`, `subject` the item id, extensions `orderid` and `correlationid`; envelope `type` `galaxy.orchestration.<EventType>`, `source` `urn:galaxy:orchestration` | attribute omitted |
| Manual task read `GET /manualTask/{id}` | `siteId` copied from the item at task creation | absent |
| Outbound call payload → integration-hub `POST /invoke` → work request | `siteId` set → `siteRef` set in the Cosmos/OSO work request, accepted 201 | `siteId: null` (key present) → `siteRef` null → 400 → fallout |

`PlanItemFalloutEvent`, `PlanJeopardyRaisedEvent`, `PlanJeopardyClearedEvent`,
`PlanMilestoneReachedEvent`, `OrchestrationPlanCreateEvent` and
`OrchestrationPlanStateChangeEvent` never carry `siteId`. Authorization is
unchanged: `viewOrchestrationData` for job/plan reads and the `siteId` filter,
`orchestrationCommand` for the plan-building trigger, amendment and fallout
actions — a caller holding only `customerProjectManager` gets 403 with a TMF
`Error` and no site, item or plan data. No new endpoint, field, Cedar action or
IAM permission.

**Unchanged — the dry-run preview.** A pattern dry run
(`POST /fulfillmentPattern/{id}/dryRun`) still previews `siteId` null on every
item outside a per-site fan-out group even when the sample names one site, and
still previews one item per site with its own site for a fan-out step.
`expand()` and `_expand_item` are untouched; the binding is an order fact on
the plan item, applied after expansion.

**Contracts — description only.** Five description edits widen "the site for
per-site fan-out items" to the site the item's work is for:
`Job.siteId` and `ManualTask.siteId` in `contracts/openapi/orchestration.yaml`,
and `PlanItemStateChangeEventBody.planItem.siteId`,
`PlanItemDateChangeEventBody.planItem.siteId` and
`PlanItemAtRiskEventBody.planItem.siteId` in
`contracts/asyncapi/orchestration.yaml`. No type, `required`, enum,
`maxLength`, example, operation (18), channel (14), message (10), security
scheme or version change (`openapi` 1.2.0, `asyncapi` 1.1.0); the schema is
identical. **Recorded follow-up (proposal A7):**
`packages/api-clients/src/generated/orchestration.ts` repeats these
descriptions as comments; it is outside row 10's writes, was not regenerated,
and no behaviour depends on it — comment parity is a director decision.

## Talking points

- **TMF standards:** TMF701 `Job.siteId`/`ManualTask.siteId`, TMF641
  `serviceOrderItem.service.place`, TMF688 CloudEvents wrapped in the platform
  envelope (`type = galaxy.orchestration.<EventType>`, `source =
  urn:galaxy:orchestration`, `subject` the item id, extensions `orderid` and
  `correlationid`), TMF630 `fields=`, `offset`/`limit` with
  `X-Total-Count`/`X-Result-Count`, and the TMF `Error` schema. Contract
  versions do not move: the edit is description-only.
- **Catalog-driven orchestration:** one pure rule binds the site from the
  order, at creation, for plan build and amendment-added items alike — no
  pattern, rule or code change per product, no mapping change, and the shared
  expander and dry-run preview are untouched. The stored column is the single
  fact every consumer already reads.
- **Sync and async on every edge:** the sync plan-building trigger and the
  event-driven build from `ServiceOrderCreateEvent` share one handler and
  record the same sites; duplicate triggers and duplicate revision
  notifications write nothing; the outbound call to integration-hub is sync
  with a hub idempotency key, while callbacks complete the durable wait (or the
  poll fallback reports the scripted failure).
- **Write-once and durable:** an order's site is fixed at item creation so
  it survives amendments, duplicate triggers and the 1-year rollover
  (a fresh generation re-reads `item.site_id` in `load-context`); no site is
  invented — several sites or none leave the item without a site and the
  refusal surfaces visibly as fallout for the operator.
- **No new infrastructure:** no new AWS resource, no DDL, no migration or
  index, no new secret or IAM permission, region `us-east-2` only, idle cost 0;
  the deploy releases the orchestration service and the already-on-main
  simulator settings fix.
- **AI agents and live onboarding:** unchanged. No MCP tool, AgentCore Gateway
  route, ADK agent, model profile or eval changes — the orchestration agent
  reads the same `GET /job` and `GET /processFlow/{id}` responses, which now
  carry `siteId`. No connector, mapping, registry or simulator change; the
  hub's host-pinned SSRF guard and registry allow-list are untouched, and the
  site is an identifier, never a credential.
