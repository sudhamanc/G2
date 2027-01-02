# Demo: wire-walking-skeleton-demo — one command, one order, Acts 1–4

**The wired walking skeleton (roadmap row 9, `order-walking-skeleton`).** One
command, `scripts/demo-walking-skeleton.py`, configures the delivered dev
stack through the delivered management APIs and drives one Acme three-site
order through the whole chain: catalog (Act 1), CPQ intake (Act 2),
decomposition, plan, durable items through the integration hub and the
Cosmos/OSO simulators with signed callbacks (Act 3), project/site/milestone
projections (Act 4), a compensation probe, and a dead-letter list → inspect →
redrive leg. Every step asserts its result, prints `PASS`/`FAIL`, and prints
the deep links to the hosted Studio order, the hosted Project Portal status
view and the locally run Studio dead-letter view. Exit code `0` means every
assertion held.

> **Status note (docs stage).**
>
> - **Delivered and offline-verified:** `scripts/demo-walking-skeleton.py`
>   (build tasks 2.1–2.5) and the Studio dead-letter view
>   (`/operations/dead-letter`, route, nav, `eventOperator`/`admin` gate,
>   event-hub client and the dev-only Vite proxy; build tasks 1.1–1.5). Every
>   command, flag, exit code, env var, `PASS` line, link and `data-testid` in
>   this guide was read from the delivered code and checked by running
>   `--help` and `--dry-run` (the dry-run read a stack outputs file supplied
>   with `--outputs`; without an outputs file, default
>   `infra/cdk-outputs.dev.json` or `--outputs PATH`, it exits `2` — see the
>   dry-run preview below).
> - **Pending and not claimed here:** the **live dev run**
>   (`AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py`) and
>   **leg 5 + `perf`** of `scripts/smoke_capability_routing.py` are
>   operator-gated; they are recorded in the change's factory records at the
>   deploy stage and summarised in `docs/runbooks/walking-skeleton-demo.md`.
>   The test stage (contract, integration, security and the gated Playwright
>   spec) and the deploy report run after this docs stage; no live pass is
>   claimed in this guide.
> - **Hosted Studio shows the not-configured notice**, not data, until
>   `assign-projects-through-user-groups` (consolidate row 33) forwards
>   `/tmf-api/event/*` and sets its event-hub address to the same origin. The
>   dead-letter walkthrough below therefore uses a **locally run Studio**
>   through the Vite dev proxy; no hosted proof is claimed.

## The Act 3 two-leg reconciliation (read this first)

The delivered platform cannot compensate and retry the same plan item and
still complete the order: `compensate` is terminal and a plan with a
`cancelled` item rolls up `partial`; `retry` resumes a failed item with
`attempt + 1` and never runs compensations. Two further delivered facts shape
the leg: a **signed failure callback is stored as data only and never fails a
plan item** (only the hub's `/poll` can report a terminal failure), and
**every pattern step expands into an executable plan item** (the published
pattern therefore declares only `callSystem` steps; per-site fan-out comes
from the decomposition's `multiplicity: perSite`).

Act 3 is therefore **two legs** (design D9, confirmed by the product analyst):

| Leg | Order | Simulators | What happens | Asserted end state |
|---|---|---|---|---|
| **Retry leg** (main order, three sites) | CPQ submission `externalId` for `tpl-ott-dia-3site` | cosmos `partial-failure` with seed `demo-seed-1`, `callbackUrl: null`, `callbackDelayMs` 500; OSO `late-callback`, `callbackDelayMs` 25000 | site-a and site-b complete; **site-c**'s `cosmos-activate` work fails in flight (≈ 9 s); the wait times out at `jeopardyAfter` `PT18S` → raise-jeopardy → poll `PT5S` → vendor `failed` → **one open fallout task** (`failureReason` `polling reported failure`, `attempts` 1). The operator retry (`POST /falloutTask/{id}/actions {"action": "retry"}`) re-runs the step on attempt 2 against cosmos `happy-path` → the new work completes by signed callback | all 12 plan items `completed`, plan `completed`, `orderStatus` `completed` (12/12, `jeopardy: false`), product order `completed`, cosmos work records 4, OSO work records 3 |
| **Compensation probe** (separate single-site order) | API-direct TMF622 `POST /productOrder` (one item, `bandwidthMbps` 500, place `site-probe`, related party `customer-a`, `requestedCompletionDate` `2027-01-20T00:00:00Z`) | cosmos `rejection-after-accept`, `callbackUrl: null`; OSO `happy-path` | the probe plan has 4 items on `site-probe`; `oso-activate` and the named `service-live` step complete; the failed `cosmos-activate` is a **leaf** (no dependents) and reaches fallout the same poll-driven way. `POST /falloutTask/{id}/actions {"action": "compensate"}` runs the saga with an **empty compensation list** (no compensation step is declared) → `compensate-finalize` sets the item **`cancelled`** | job `cosmos-activate@site-probe` `cancelled`, probe plan all-terminal (3 completed, 1 cancelled) → **`partial`**; the probe product order stays **`inProgress`** and is left as a documented open probe order; **no `cancelWork` is invoked** |

The main order completes; the probe is a deliberate open probe order (its
`partial` plan and `inProgress` order are printed and expected). The late OSO
callback on the main order arrives at an already-completed correlation row
and is a duplicate 200 no-op — the work is confirmed by the `PT5S` poll at
≈ 23 s, clearing jeopardy.

## Setup (before the demo)

### Preconditions

1. **Dev stacks deployed** in the order of `docs/runbooks/deploy-dev.md`,
   including §3r (Cosmos and OSO simulator stacks) and the delivered
   IntegrationHub, EventHub, ProductCatalog, ServiceCatalog, ProductOrdering,
   ServiceOrdering, Orchestration, ProjectManagement and WebHosting stacks.
2. **AWS session:** `aws login --profile aws-toolkit` (profile `aws-toolkit`,
   region `us-east-2`).
3. **Stack outputs refreshed:** `infra/cdk-outputs.dev.json` present and
   current (`node scripts/merge-cdk-outputs.mjs` after a deploy). The script
   reads its endpoints from this file; missing or unguarded values exit `2`.
4. **boto3 for the live run:** `boto3` and `tests/integration/cognito_auth.py`
   are imported lazily, so `--help` and `--dry-run` work with the standard
   library only. `--dry-run` still reads the stack outputs file (default
   `infra/cdk-outputs.dev.json`, or `--outputs PATH`); a missing or unreadable
   file exits `2` (`BLOCKED  — outputs file not found: …`). Run the live
   command with `uv run --with boto3 python …` on a machine where boto3 is not
   installed in the interpreter you use (the script's own error message names
   this form).
5. **Seeded identities** (already deployed; no extra step): `galaxy-admin`
   (`adminFullAccess`), `galaxy-pm` assigned to `customer-a`, and the
   `eventOperator` Cognito group/role. Secrets are read at run time, in memory
   only: `galaxy/dev/identity/admin-user-password`,
   `galaxy/dev/identity/pm-user-password` (names only).

### The one command

```bash
# from the repository root
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py
```

On a Python without boto3 installed:

```bash
AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/demo-walking-skeleton.py
```

Optional flags (all optional; the defaults are the demo):

| Flag | Default | Effect |
|---|---|---|
| `--outputs PATH` | `infra/cdk-outputs.dev.json` | stack outputs JSON the endpoints come from |
| `--timeout SECONDS` | `480` | overall wall-clock budget; exceeded exits `2` (target ≤ 5 min, hard cap 8 min) |
| `--run-id RUN_ID` | random 8 hex chars | alphanumeric run suffix for the run-suffixed catalog artifacts (fixed id makes the run easy to find and re-run) |
| `--hold-dead-letter` | off | after seeding and inspecting the DLQ message, wait for the operator to confirm the redrive in the local Studio instead of redriving via the API |
| `--hold-timeout SECONDS` | `120` | bounded wait for `--hold-dead-letter` |
| `--dry-run` | off | print the planned request bodies as one JSON document (summary on stderr) and exit `0` with **zero network calls**; it still reads the stack outputs file (default `infra/cdk-outputs.dev.json`, or `--outputs PATH`) — missing, unreadable or URL-guard-refused → exit `2` |
| `--allow-url` | off | **local self-check only**: accept loopback hosts (`localhost`, `127.0.0.1`, `[::1]`) over `https` without userinfo in place of the execute-api host guard; `http`, userinfo and non-loopback hosts are still refused |

Exit codes: `0` every assertion held; `1` an assertion or a restore failed
(`RESTORE FAILED` names the failing call and its runbook command); `2`
configuration, prerequisite or overall `--timeout` error (`BLOCKED`).

### Dry-run preview (no network)

`--dry-run` still loads the stack outputs file before it prints anything: it
reads `infra/cdk-outputs.dev.json` by default, or the file passed with
`--outputs`. If that file is missing or unreadable, the command exits `2` with
`BLOCKED  — outputs file not found: <path> (deploy the dev stacks or pass --outputs)`;
a refused guarded API URL also exits `2` with `BLOCKED  — URL guard: …`.
With the dev outputs present at the default path, or a copy passed with
`--outputs`, no network call is made:

```bash
# with the dev stack outputs at the default path (infra/cdk-outputs.dev.json)
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py --dry-run --run-id demo1

# or with an explicit outputs file
AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py \
  --outputs <path/to/outputs.json> --dry-run --run-id demo1
```

**Expected:** exit `0` (outputs file present and guarded). stdout is one JSON
document (`runId`, `timeoutSeconds`, `holdDeadLetter`, `holdTimeoutSeconds`,
`dryRun` and the planned bodies); stderr prints the summary:

```text
dry run — run id demo1, timeout 480s, hold-dead-letter off (hold-timeout 120s)
planned bodies: cpqScenario, cpqSubmissions, cpqTemplateAlignment, decompositionRule, fulfillmentPattern, integrationSystems, mappings, patternDryRun, probeProductOrder, productSpecification, productSpecificationDraft, seededEvent, serviceSpecification
```

The document carries exactly 2 `integrationSystems` (`cosmos`, `oso`), 12
`mappings` (6 per system), the 4-step `callSystem`-only `fulfillmentPattern`,
the `decompositionRule` with `multiplicity: perSite`, and the
`probeProductOrder` and `seededEvent` bodies. No AWS, Cognito or HTTP call is
made.

### Local Studio for the dead-letter view

The dead-letter view is read by a **locally run Studio** that calls the dev
event hub same-origin through the Vite dev proxy. Set the existing Studio
variables plus the two new ones (values are placeholders — take them from
`infra/cdk-outputs.dev.json`; no secret is in any `VITE_` variable):

```bash
GALAXY_EVENT_HUB_PROXY_TARGET=https://<Galaxy-dev-EventHub EventHubApiUrl output> \
VITE_EVENT_HUB_API_BASE_URL=/ \
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<public PKCE app client id> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ \
VITE_PRODUCT_CATALOG_API_BASE_URL=https://<product-catalog-api-host> \
VITE_SERVICE_CATALOG_API_BASE_URL=https://<service-catalog-api-host> \
VITE_ORCHESTRATION_API_BASE_URL=https://<orchestration-api-host> \
npm run dev -w apps/studio
```

- `VITE_EVENT_HUB_API_BASE_URL=/` means **same-origin**: the app calls
  `/tmf-api/event/v4/deadLetter…` and the dev server proxies `/tmf-api/event`
  to `GALAXY_EVENT_HUB_PROXY_TARGET`.
- `GALAXY_EVENT_HUB_PROXY_TARGET` is a non-`VITE_` variable read by the Vite
  config only (never in the bundle). It must be
  `https://<api>.execute-api.us-east-2.amazonaws.com` with no credentials,
  path, query or hash; anything else stops the dev server at startup. Unset or
  blank means no proxy.
- Leave `VITE_APPSYNC_EVENTS_URL` unset — the no-live leg.
- **Expected:** Vite prints `Local: http://localhost:5174/` (loopback
  `127.0.0.1`, port 5174, strict).

**Hosted Studio:** the hosted Studio has no event-hub address in its runtime
config and no `/tmf-api/event/*` forwarding yet, so the route renders the
not-configured notice (below) and issues **no request**. No hosted proof is
claimed for the dead-letter view; forwarding and the hosted address belong to
`assign-projects-through-user-groups` (row 33).

## The run, act by act

Stages run in this fixed order (script `STAGES`): preflight → registration →
hub listener → Act 1 → CPQ template alignment → Act 2 → Act 3 → Act 4 →
compensation probe → dead-letter leg; the `finally` block always runs
`restore_all`.

```mermaid
flowchart LR
  A[preflight<br/>sign in admin + PM] --> B[registration<br/>cosmos / oso + 12 mappings]
  B --> C[hub listener<br/>sqs:walking-skeleton-demo]
  C --> D[Act 1 catalog<br/>spec, CFS, pattern, rule]
  D --> E[CPQ template alignment]
  E --> F[Act 2 intake<br/>order, duplicate, draft refusal]
  F --> G[Act 3 main order<br/>jeopardy, fallout, retry]
  G --> H[Act 4 projections<br/>project, sites, milestone]
  H --> I[compensation probe<br/>compensate to cancelled/partial]
  I --> J[dead-letter leg<br/>seed, list, inspect, redrive]
  J --> K[finally restore<br/>simulators, callback URLs, template]
```

`PASS` lines print as `PASS  <name>  — <detail>` (detail carries ids, states
and reasons only — never a token, password or secret value). Bounded waits
print nothing on success; a wait that expires prints
`FAIL  <wait label>  — timed out after <N>s; last observed <projection>` and
stops the run.

### 0. Preflight

Signs in `galaxy-admin` and `galaxy-pm` from the two identity secrets (in
memory only) and sets the run suffix and overall timer.

```text
PASS  preflight sign-in  — galaxy-admin and galaxy-pm signed in; run id <run>
```

### 1. Registration (configuration, not code)

Per system `cosmos` then `oso`:

- `registry api-key secret` — first run mirrors
  `galaxy/dev/<sys>-simulator/api-key` into
  `galaxy/dev/integration-hub/registry/<sys>/api-key` (value never printed);
  re-run prints `cosmos: present`.
- `registry callback-hmac secret` — `cosmos: adopted (described only)`; the
  delivered secret is only described, never read with `get_secret_value`.
- `registry entry cosmos created` (first run) or `registry entry` —
  `cosmos: present and matches (version N)`; drift patches only the changed
  fields (`registry entry cosmos updated`).
- `cosmos mappings listed`, then per mapping `mapping <id> created` (first
  run) or `mapping` — `<id>: active and matches (version N)`. The 12 mappings
  are `cosmos-activate-req`, `cosmos-activate-resp`, `cosmos-activate-status`,
  `cosmos-getwork-resp`, `cosmos-cancel-req`, `cosmos-listwork-req` and the
  six `oso-*` equivalents. Drift creates a new version and activates it
  (`mapping <id> version created`, `mapping <id> activated`).
- `cosmos callbackUrl set` / `cosmos callbackUrl read-back` (and `oso`) — the
  simulator `callbackUrl` is set to `${IntegrationHub.ApiUrl}/callbacks/<sys>`
  and read back.
- `cosmos simulator reset`, `oso simulator reset`, `cpq simulator reset` —
  run state cleared; seeded defaults restored (`callbackUrl` is preserved).
- `cpq simulator config readable`, `cpq simulator targetUrl set` (only when
  the target differs from the product-ordering API), `cpq simulator scenario
  happy`.

```text
PASS  registry api-key secret  — cosmos: mirrored galaxy/dev/cosmos-simulator/api-key -> galaxy/dev/integration-hub/registry/cosmos/api-key
PASS  registry callback-hmac secret  — cosmos: adopted (described only)
PASS  registry entry cosmos created  — HTTP 201 id=cosmos
PASS  cosmos mappings listed  — HTTP 200 — ...
PASS  mapping cosmos-activate-req created  — HTTP 201 status=active
...  (12 mappings: 6 cosmos, 6 oso)
PASS  cosmos callbackUrl read-back  — PUT HTTP 200 read-back HTTP 200 callbackUrl matches=True
PASS  cpq simulator scenario happy
PASS  registration complete  — cosmos and oso entries with 4 operations and 6 mappings each; callback URLs set
```

### 2. Hub listener

`POST /tmf-api/event/v4/hub` with `Idempotency-Key` and body
`{"callback": "sqs:walking-skeleton-demo", "query": "component=orchestration"}`.
The hub provisions `galaxy-eventhub-walking-skeleton-demo` (4-day retention)
and its DLQ `galaxy-eventhub-walking-skeleton-demo-dlq` (14-day retention); the
listener has no consumer.

```text
PASS  hub listener registered  — HTTP 201 id=<listener-id>
# re-run (409 AlreadyRegistered reuses the active registration):
PASS  hub listeners listed  — HTTP 200 — ...
PASS  hub listener reused  — id=<listener-id> consumerId=walking-skeleton-demo query=component=orchestration
```

### 3. Act 1 — catalog

Run-suffixed artifacts, created fresh every run:

- product specification `Walking Skeleton OTT Security <run>` (archetype
  `pure-service` with modifiers; characteristics `bandwidthMbps` integer
  required min 10 / max 1000, `vendor`, `country`), moved `draft → test →
  active`;
- CFS specification `Walking Skeleton CFS <run>`, `draft → test → active`;
- fulfillment pattern `walking-skeleton <run>`, `draft → test` → **dry run**
  (`PATCH {"lifecycleStatus": "test"}` then `POST /fulfillmentPattern/{id}/dryRun`)
  → `published`, then attached to the CFS (`fulfillable: true`). The dry run is
  the publication gate: `4` items, steps in topological order `pilot-check`,
  `cosmos-activate`, `oso-activate`, `service-live`, `siteId: null` on every
  item (no fan-out step), `ponr: true` only on `service-live`, every step
  `callSystem`. The published pattern declares step ids `pilot-check`,
  `cosmos-activate`, `oso-activate`, `service-live` (name `Service live`),
  `jeopardyAfter: PT18S`, `pollInterval: PT5S`, `timeout: PT30M`, retry
  `maxAttempts 1 / PT1S / 1.0 / PT1S` on the sync steps and
  `maxAttempts 2 / PT5S / 2.0 / PT10S` on the activate steps,
  `dependsOn: ["pilot-check"]` on both activate steps and
  `dependsOn: ["oso-activate"]` on `service-live` (making `cosmos-activate` a
  leaf). **No `fanOut`, `waitForEvent`, `manualTask`, `approval`, `timer` or
  `compensation` step is declared**;
- decomposition rule `multiplicity: perSite`, condition
  `bandwidthMbps between 100 and 1000`, mappings
  `bandwidthMbps`/`vendor`/`country`, created then `active`;
- throwaway draft specification `Walking Skeleton OTT Security Draft <run>`,
  left in `draft` for the Act 2 refusal leg.

```text
PASS  product specification created  — HTTP 201 id=<spec> lifecycleStatus=draft name=Walking Skeleton OTT Security <run>
PASS  product specification test  — HTTP 200 lifecycleStatus=test
PASS  product specification active  — HTTP 200 lifecycleStatus=active
PASS  CFS specification created  — HTTP 201 id=<cfs> lifecycleStatus=draft name=Walking Skeleton CFS <run>
PASS  CFS specification test  — HTTP 200 lifecycleStatus=test
PASS  CFS specification active  — HTTP 200 lifecycleStatus=active
PASS  fulfillment pattern created  — HTTP 201 id=<pattern> lifecycleStatus=draft name=walking-skeleton <run>
PASS  fulfillment pattern test  — HTTP 200 lifecycleStatus=test
PASS  fulfillment pattern dry run accepted  — HTTP 200 — ...
PASS  fulfillment pattern dry run  — ...
PASS  fulfillment pattern dry run item count  — ...
PASS  fulfillment pattern dry run order  — ...
PASS  fulfillment pattern dry run siteId null  — ...
PASS  fulfillment pattern dry run dependsOn  — ...
PASS  fulfillment pattern dry run ponr  — ...
PASS  fulfillment pattern dry run callSystem-only  — ...
PASS  fulfillment pattern dry run completion modes  — ...
PASS  fulfillment pattern published  — HTTP 200 lifecycleStatus=published dryRunValidated=True
PASS  CFS specification fulfillable  — HTTP 200 fulfillable=True pattern=<pattern>
PASS  decomposition rule created  — HTTP 201 id=<rule> lifecycleStatus=draft ...
PASS  decomposition rule active  — HTTP 200 lifecycleStatus=active
PASS  draft product specification created  — HTTP 201 id=<draft-spec> lifecycleStatus=draft name=Walking Skeleton OTT Security Draft <run>
PASS  act 1 complete  — spec=<spec> draft=<draft-spec> cfs=<cfs> pattern=<pattern> rule=<rule>
```

### 4. CPQ template alignment (the one data write)

Reads the current `tpl-ott-dia-3site` template through the read-only control
API and records its origin values, then re-points the template row
(`pk TEMPLATE#tpl-ott-dia-3site` / `sk TEMPLATE`) to the created active spec
and customer `customer-a` with an operator DynamoDB update of exactly two
paths. The origin is restored after the refusal leg and again in `finally`.

```text
PASS  cpq template read  — tpl-ott-dia-3site: HTTP 200 — ...
PASS  cpq template aligned  — specification=<spec> customer=customer-a
```

### 5. Act 2 — CPQ intake

CPQ scenario `happy`; one sync submission of the three-site template → main
order accepted; the same submission again returns the **original** order; the
template is re-pointed to the draft spec, submitted, and product-ordering
refuses it `400 InvalidInput` naming the draft state with no order created;
the template is restored.

```text
PASS  cpq scenario happy
PASS  cpq submission main accepted  — HTTP 201 — ...
PASS  cpq submission main completed  — status=completed ...
PASS  main order accepted  — orderId=<main-order> externalId=wsk-<run>-main
PASS  main product order readable  — HTTP 200 id=<main-order> state=<state>
PASS  cpq duplicate submission accepted  — HTTP 201 — ...
PASS  duplicate submission returns the original order  — status=completed orderId=<main-order> expected=<main-order>
PASS  cpq template pointed at draft spec  — specification=<draft-spec>
PASS  draft-reference submission recorded  — HTTP 201 — ...
PASS  draft-reference submission rejected  — status=rejected ...
PASS  draft-reference refused HTTP 400  — ...
PASS  draft-reference refused InvalidInput  — code=400 reason=InvalidInput
PASS  draft-reference message names the draft state  — ...
PASS  draft-reference created no order  — ...
PASS  cpq template restored after refusal leg  — specification=<origin spec> customer=<origin customer>
PASS  act 2 complete  — mainOrder=<main-order> duplicateOrder=<main-order> refusalStatus=400 reason=InvalidInput
```

### 6. Act 3 — main order (jeopardy, fallout, retry)

Simulators configured for the leg (cosmos `partial-failure`, seed
`demo-seed-1`, `callbackUrl: null`, `callbackDelayMs` 500; OSO `late-callback`,
`callbackDelayMs` 25000), then bounded waits (3 s poll, every loop checks the
overall `--timeout`): plan built ≤ 60 s, one `jeopardyRaised` audit entry per
activate job ≤ 60 s (the `PT18S` timer; a job waiting for a callback stays
`running`, and its jeopardy can clear within a second, so the script reads
`GET /auditRecord` rather than the job view),
fallout task readable ≤ 60 s, jeopardy cleared, retry completes the item ≤
90 s after the action, order completed. The one open fallout task is the
site-c `cosmos-activate` item with `failureReason` `polling reported failure`
and `attempts` 1; retry posts
`POST /falloutTask/{id}/actions {"action": "retry", "comment": "Target recovered; retrying."}`
with an `Idempotency-Key` after cosmos is set back to `happy-path`,
`callbackDelayMs` 500 and `callbackUrl` at the hub receiver. The plan's 12
items carry `site-a`, `site-b` or `site-c` (four steps per site), and the work
requests Cosmos and OSO receive carry their `siteRef`; the plan check reads
the plan read's embedded `job[]` and asserts only the attributes the plan
carries (state, 12 items and their sites, pattern id and version, job states).

```text
PASS  cosmos simulator configured (partial-failure, callbacks suppressed)
PASS  cosmos simulator config readable
PASS  cosmos simulator config applied  — mismatches=none scenario=partial-failure seed=demo-seed-1 callbackDelayMs=500 callbackUrl=None
PASS  oso simulator configured (late-callback)
PASS  oso simulator config readable
PASS  oso simulator config applied  — mismatches=none scenario=late-callback seed=demo-seed-1 callbackDelayMs=25000 callbackUrl=...
PASS  orchestration plan built  — planId=<plan> state=active orderId=<main-order>
PASS  orchestration plan active  — planId=<plan> state=active jobs=12
PASS  plan item count 12  — jobs=12 expected=12
PASS  plan decomposition per site  — sites=site-a,site-b,site-c pairs=12 expected=12
PASS  plan jobs carry patternId and patternVersion 1  — patternId=<pattern> patternVersion=1 mismatches=0
PASS  plan job states in the item-state vocabulary  — jobs=12 states=pending,running invalid=0
PASS  site-c cosmos-activate job present  — site=site-c step=cosmos-activate jobId=<site-c-item>
PASS  jeopardy raised  — activateJobs=6 raised=6 waitSeconds=['18.0'] expected=18
PASS  exactly one open fallout task  — ...
PASS  fallout task id present  — ...
PASS  fallout task is the site-c cosmos-activate item  — ...
PASS  fallout task names the main plan  — ...
PASS  fallout task names the main order  — ...
PASS  fallout from the polling fallback  — failureReason=polling reported failure
PASS  fallout task at attempt 1  — attempts=1
PASS  site-c cosmos-activate item in fallout  — ...
PASS  site-c item passed through jeopardy  — ...
PASS  milestone jeopardy names the order item  — jeopardyReason=order item 1 in jeopardy
PASS  cosmos simulator configured for the retry
PASS  cosmos simulator config readable
PASS  cosmos simulator config applied  — mismatches=none scenario=happy-path ... callbackUrl=https://<hub>/callbacks/cosmos
PASS  fallout retry accepted  — HTTP 200 taskId=<fallout-task> state=resolved lastAction=retry
PASS  site-c item completed on attempt 2  — itemId=<site-c-item> attempt=2
PASS  all 12 plan items completed  — ...
PASS  orchestration plan completed  — ...
PASS  jeopardy cleared on activate jobs  — ...
PASS  order status jeopardy cleared  — ...
PASS  order status itemsCompleted 12  — ...
PASS  product order completed  — ...
PASS  cosmos work-record count 4  — ...
PASS  oso work-record count 3  — ...
PASS  act 3 complete  — planId=<plan> falloutTask=<fallout-task> siteCItem=<site-c-item> cosmosWorkRecords=4 osoWorkRecords=3 orderId=<main-order>
```

The count of 4 cosmos work records is 3 first attempts (`site-a`, `site-b`,
`site-c`) plus the retry's new work; the 3 OSO work records are the three
original works (the late callback is a duplicate no-op, no second work).

### 7. Act 4 — project, sites and milestone

Read with the **`galaxy-pm`** token (assigned to `customer-a`, never
`galaxy-admin`): `customerProject?customerExternalId=customer-a`,
`milestone?customerProjectId=<id>`, `projectSite?customerProjectId=<id>`.
The order's milestone was raised to jeopardy by the delivered orchestration
jeopardy producer and is now `achieved` with `achievedDate` set and jeopardy
cleared.

```text
PASS  customer project found  — ...
PASS  order milestone readable  — ...
PASS  milestone achieved  — ...
PASS  milestone achievedDate set  — ...
PASS  milestone jeopardy cleared  — ...
PASS  project sites readable  — ...
PASS  project sites include site-a, site-b, site-c
PASS  site-a service for the order completed  — site=site-a orderId=<main-order> ... fulfillmentStatus=completed
link  studio order   — <StudioUrl>/operations/orders/<main-order>
link  portal project — <PortalUrl>/projects/<project-id>/status
PASS  project deep links  — studio=<StudioUrl>/operations/orders/<main-order> portal=<PortalUrl>/projects/<project-id>/status
PASS  act 4 complete  — projectId=<project-id> milestoneId=<milestone> state=achieved jeopardy=False
```

### 8. Compensation probe (single-site TMF622 order)

Cosmos is set to `rejection-after-accept` with `callbackUrl: null` and OSO to
`happy-path`; the probe order is created through the delivered
`POST /tmf-api/productOrderingManagement/v5/productOrder` with an
`Idempotency-Key` and `X-Correlation-Id`. The probe plan is 4 items on
`site-probe`; `oso-activate` and `service-live` complete; the failed leaf
`cosmos-activate` reaches fallout (one open task for the probe order); the
`compensate` action runs the empty saga and sets it `cancelled`.

```text
PASS  cosmos simulator configured (rejection-after-accept, callbacks suppressed)
PASS  cosmos simulator config readable
PASS  cosmos simulator config applied  — mismatches=none scenario=rejection-after-accept ... callbackUrl=None
PASS  oso simulator configured (happy-path)
PASS  oso simulator config readable
PASS  oso simulator config applied  — mismatches=none scenario=happy-path ... callbackDelayMs=500
PASS  probe product order accepted  — HTTP 201 orderId=<probe-order> state=<state>
PASS  probe plan built  — planId=<probe-plan> items=4 site=site-probe steps=cosmos-activate,oso-activate,pilot-check,service-live
PASS  probe cosmos-activate job present  — site=site-probe step=cosmos-activate jobId=<probe-item>
PASS  probe oso-activate and service-live completed  — steps=oso-activate,service-live state=completed
PASS  exactly one open probe fallout task  — ...
PASS  probe fallout task id present  — ...
PASS  probe fallout task is the cosmos-activate item  — ...
PASS  probe fallout task names the probe plan  — ...
PASS  probe fallout task names the probe order  — ...
PASS  probe fallout from the polling fallback  — failureReason=polling reported failure
PASS  probe cosmos-activate item in fallout  — ...
PASS  probe fallout compensate accepted  — HTTP 200 ... lastAction=compensate
PASS  probe cosmos-activate item cancelled  — itemId=<probe-item> state=cancelled
PASS  probe plan partial  — planId=<probe-plan> state=partial items=4 completed=3 cancelled=1
PASS  probe product order inProgress  — orderId=<probe-order> state=inProgress expected=inProgress
PASS  no cancelWork invocation  — cosmosCancelRecords=0 osoCancelRecords=0
PASS  compensation probe complete  — probeOrder=<probe-order> probePlan=<probe-plan> state=partial completed=3 cancelled=1 orderState=inProgress cancelWork=0
```

**Expected and by design:** the probe plan stays `partial` and the probe
product order stays `inProgress` (an open probe order). The probe runs after
the Act 4 assertions because its `site-probe` joins the same `customer-a`
project.

### 9. Dead-letter leg

The listener is ensured again, then **one** well-formed EventBridge/CloudEvents
message (`detail.type` `galaxy.orchestration.PlanItemFalloutEvent`, ids and
states only, `detail.orderid` = the main order id) is placed into
`galaxy-eventhub-walking-skeleton-demo-dlq` with operator `sqs:SendMessage`.
The script lists `GET /deadLetter?limit=100`, inspects
`GET /deadLetter/{id}`, then (default) redrives `POST /deadLetter/{id}/redrive`
with an `Idempotency-Key` and **no body**, asserts the `RedriveResult` and
that the message left the list, and re-submits with the same key to assert the
original 200 is replayed.

```text
PASS  hub listener active for the dead-letter leg  — id=<listener-id> consumerId=walking-skeleton-demo query=component=orchestration
PASS  dead-letter message seeded  — queue=galaxy-eventhub-walking-skeleton-demo-dlq messageId=<seeded-id> eventId=<event-id> orderId=<main-order>
PASS  dead-letter message listed for the demo consumer  — messageId=<seeded-id> consumerId=walking-skeleton-demo receiveCount=... listed=...
PASS  dead-letter message readable  — HTTP 200 ...
PASS  dead-letter detail names the seeded message and consumer  — ...
PASS  dead-letter detail event type  — type=galaxy.orchestration.PlanItemFalloutEvent
PASS  dead-letter detail names the main order  — body.detail.orderid=<main-order> expected=<main-order>
PASS  dead-letter detail event id matches the seeded envelope  — ...
link  local Studio dead letter — http://127.0.0.1:5174/operations/dead-letter
PASS  dead-letter redrive accepted  — HTTP 200 ...
PASS  dead-letter redrive result names the message and event  — ...
PASS  dead-letter message left the list  — ...
PASS  dead-letter redrive repeated with the same key replays the original 200  — ...
PASS  dead-letter message still absent after the repeated key  — ...
PASS  dead-letter leg complete  — mode=api messageId=<seeded-id> orderId=<main-order> redrivenAt=<rfc3339>
```

With `--hold-dead-letter` the API redrive is replaced by the operator's
confirmation in the local Studio (see the next section): the script prints
`hold  local Studio dead letter — http://127.0.0.1:5174/operations/dead-letter?messageId=<seeded-id>`,
waits (bounded by `--hold-timeout`, default 120 s) polling the list every 3 s
without redriving, and asserts absence:

```text
PASS  dead-letter message left the list (Studio redrive)  — messageId=<seeded-id> confirmed absent within 120s
PASS  dead-letter leg complete  — mode=studio messageId=<seeded-id> orderId=<main-order>
```

If the operator does not confirm in time the run fails with the last observed
list (exit `1`), never a false exit `0`.

### 10. Restore and summary

`finally` always runs, even after a failure: `POST /_sim/<sys>/reset` for
`cpq`, `cosmos`, `oso` (seeded defaults restored, run state cleared), re-set
`callbackUrl` on `cosmos` and `oso` to
`${IntegrationHub.ApiUrl}/callbacks/<sys>` with a read-back assert, and
restore the CPQ template row from the recorded origin.

```text
PASS  restore cpq simulator reset  — HTTP 200 — ...
PASS  restore cosmos simulator reset  — HTTP 200 — ...
PASS  restore oso simulator reset  — HTTP 200 — ...
PASS  restore cosmos callbackUrl  — PUT HTTP 200 read-back HTTP 200 callbackUrl matches=True
PASS  restore oso callbackUrl  — PUT HTTP 200 read-back HTTP 200 callbackUrl matches=True
PASS  restore cpq template row  — specification=<origin spec> customer=<origin customer>
summary: run id <run> — checks passed <N>, failed 0
run artifacts: spec=<spec>, draftSpec=<draft-spec>, cfs=<cfs>, pattern=<pattern>, rule=<rule>, listener=<listener-id>, mainOrder=<main-order>, plan=<plan>, falloutTask=<fallout-task>, probeOrder=<probe-order>, probePlan=<probe-plan>, probeFalloutTask=<probe-task>, seededMessageId=<seeded-id>, project=<project-id>
links: studio=<StudioUrl>/operations/orders/<main-order>, portal=<PortalUrl>/projects/<project-id>/status, deadLetter=http://127.0.0.1:5174/operations/dead-letter
```

### When a step fails

| Outcome | What prints | Exit code |
|---|---|---|
| An assertion fails (HTTP status, projection value, timing) | `FAIL  <name>  — <detail>`, then `FAILED  — <name>  — <detail>  (<ref>)`; no later stage runs; the `finally` restore still runs | `1` |
| A bounded wait expires | `FAIL  <wait label>  — timed out after <N>s; last observed <projection>`, then `FAILED  — ...` | `1` |
| A restore call in `finally` fails | `RESTORE FAILED  —  <n> restore call(s) failed: <call> (runbook: <command>); see docs/runbooks/walking-skeleton-demo.md` — even if every act assertion held | `1` |
| Missing/unreadable outputs, URL-guard refusal, sign-in failure, missing secret, overall `--timeout` | `BLOCKED  — <cause>` | `2` |

Recovery commands are in `docs/runbooks/walking-skeleton-demo.md` §7.

## The local Studio dead-letter moment (≈1 minute)

Start the local Studio as shown in Setup (the script also prints the link).

1. Open `http://localhost:5174/` and sign in through Cognito as
   `galaxy-admin` or an `eventOperator` user (Cedar grants
   `listDeadLetter`/`retrieveDeadLetter`/`redriveDeadLetter` to `eventOperator`
   and, via `adminFullAccess`, to `admin`; `orderOperations` is not granted
   them).
2. The nav shows **Dead letter** (only for `eventOperator` or `admin`). Click
   it, or open `http://localhost:5174/operations/dead-letter` directly.
   **Expected:** the dead-letter queue list (`data-testid="dead-letter-screen"`,
   heading `Dead-letter queue`) with a row `dead-letter-row-<seeded-id>`
   for consumer `walking-skeleton-demo`; the Event type column reads
   `galaxy.orchestration.PlanItemFalloutEvent` (from `body.detail.type`).
   A body that is not a parseable envelope shows `Unknown event type` and the
   row still lists.
3. Click **Inspect** (`dead-letter-open-<seeded-id>`). **Expected:** the
   detail section (`dead-letter-detail`) shows consumer, message id, receive
   count, event type, and the body as plain text in
   `dead-letter-detail-body` (2-space JSON, rendered as a text node — no
   markup is interpreted). Close clears the `?messageId=` search param
   (`dead-letter-detail-close`).
4. Click **Redrive** (`dead-letter-redrive-<seeded-id>`). **Expected:** a
   keyboard-operable confirmation dialog (`dead-letter-redrive-dialog-<seeded-id>`,
   title `Redrive dead-lettered message "<id>"?`, confirm `Redrive message`,
   cancel `dead-letter-redrive-dialog-<id>-cancel`). Cancel sends **no
   request**; the message stays listed.
5. Confirm. **Expected:** exactly one
   `POST /tmf-api/event/v4/deadLetter/<id>/redrive` with an `Idempotency-Key`
   header and no body, through the Vite proxy; the status banner
   (`dead-letter-redrive-status`) reads
   `Redriven message <id> to walking-skeleton-demo (event <eventId>) at <redrivenAt>.`;
   the list refreshes and the message leaves it. A refusal (403, 404
   `NotFound` for a message already redriven elsewhere, 5xx) renders the
   refusal banner `dead-letter-redrive-error` with reason, message and
   correlation id — not the detail not-found state — and still refreshes;
   a network failure reads `Could not reach the API.` with no correlation id.
6. **`--hold-dead-letter` variant:** run the script with
   `--hold-dead-letter` (bounded by `--hold-timeout`, default 120 s). The
   script seeds the message, prints
   `hold  local Studio dead letter — http://127.0.0.1:5174/operations/dead-letter?messageId=<seeded-id>`,
   and waits while polling the list every 3 s without redriving. Open the
   printed link, inspect the message, confirm the redrive; when the message
   leaves the list the script asserts absence and continues.

**Not configured (the hosted Studio today, or a local Studio started without
`VITE_EVENT_HUB_API_BASE_URL`):** opening `/operations/dead-letter` renders
only the notice `dead-letter-not-configured` (`role="status"`):
`The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.`
No list, no empty state and **no request** — never a fabricated empty queue.
A user without `eventOperator`/`admin` sees `access-refused` naming
`eventOperator, admin` and issues no dead-letter read. An empty queue shows
`dead-letter-empty` (`No dead-lettered messages`); an unknown id shows
`dead-letter-not-found` naming the id; a 403 shows `access-refused` with
reason and correlation id; a 503/network failure shows `error-state` with
`error-retry` re-reading the list.

## The no-live leg in the Portal (≈30 seconds)

Open the portal link the script printed
(`<PortalUrl>/projects/<project-id>/status`) signed in as **`galaxy-pm`**
(assigned to `customer-a`). **Expected:** the project's sites (`site-a`,
`site-b`, `site-c`), the site services and the order's milestone now
`achieved`, with jeopardy cleared — all read from the delivered
project-management projections. No AppSync Events API is provisioned for the
Studio channels or this demo, so the views run the delivered **no-live leg**:
the stale banner (`live-stale-banner[data-reason="not-configured"]`) renders
from the first load, and projections are re-read **at most every 30 seconds**
(`FALLBACK_POLL_MS = 30_000`, never configurable faster).

## Hosted Studio, live channels and carry-forwards

- **Hosted Studio now:** the dead-letter route renders the **not-configured
  notice** (`dead-letter-not-configured`), with **no list, no redrive and no
  request**, because the hosted runtime config sets no event-hub address and
  CloudFront does not forward `/tmf-api/event/*` yet. That stays true until
  `assign-projects-through-user-groups` (consolidate row 33) adds the
  forwarding and sets its event-hub address to the **same origin** (`'/'`;
  the hosted CSP `connect-src 'self' <cognito>` blocks a cross-origin base).
  This is why the demo uses a locally run Studio through the Vite dev proxy.
  No hosted proof is claimed.
- **Carried to full-platform row 19 `add-studio-ops-cockpit`:** Studio live
  channels (`/orders/{orderId}`, `/ops/fallout`), their fan-out bridge, the
  Cedar-gated authorizer extension and CSP `connect-src`, and the ADV-2 bridge
  channel validation / authorizer role mapping.
- **Carried to row 33 `assign-projects-through-user-groups`:** the hosted
  Studio forwarding and address, the Portal live connection and the read-only
  `orderId` filter on `listMilestone`.
- **Carried to full-platform row 24 `refresh-architecture-brief`:** the
  architecture-brief refresh (release notes are supplied in this change's
  handoff for that owner). `docs/architecture/**` and `CHANGELOG.md` are not
  edited by this change; `CHANGELOG.md` is held by another running change.

## Talking points

- **TMF conformance end to end:** TMF620 product specifications, TMF633 CFS
  specs with a `fulfillmentPattern` and `decompositionRule`, TMF622 intake,
  TMF641 service orders, TMF701 `processFlow`/`job`/`orderStatus`/`falloutTask`,
  TMF688 hub and `deadLetter` — consumed unchanged, with TMF `Error`, TMF630
  collection headers/`merge-patch+json`, `X-Correlation-Id` on every request
  and `Idempotency-Key` on every command.
- **Configuration-only wiring:** Cosmos and OSO are registered through the
  delivered integration-hub management API (operations, 12 JSONata mappings,
  the api-key mirrored into the registry namespace, the callback-hmac adopted,
  callback URLs via the simulator control API). No deploy, no service or
  contract change; only the CPQ simulator template row is a data write, and it
  is restored.
- **Signed callbacks and HMAC:** simulator callbacks return to
  `${IntegrationHub}/callbacks/<systemId>` signed with HMAC-SHA256 using the
  adopted registry secret; a callback result is stored as data only — the
  platform's own `/poll` decides terminal failure, which is why the failure
  leg is poll-driven.
- **Projections, never executions:** every value the script and both apps read
  comes from event-fed status projections (`processFlow`, `job`, `orderStatus`,
  `falloutTask`, `customerProject`, `milestone`, `projectSite`) — never from
  workflow execution history.
- **Fail-closed Cedar:** `eventOperator` (with `admin` via `adminFullAccess`)
  holds `listDeadLetter`/`retrieveDeadLetter`/`redriveDeadLetter`;
  `orderOperations` does not. The Studio `RoleGate` is a convenience that
  fails closed with zero reads; the API decision is the enforcement.
- **Idempotency and audit:** the duplicate CPQ submission returns the original
  order; the redrive carries an `Idempotency-Key` and no body, is audited and
  replays the original 200 on the same key; the fallout retry is a keyed
  command.
- **Two Act 3 legs by platform design:** a retry on the main order (which
  completes) and a separate compensation probe (the empty saga yields
  `cancelled` and a `partial` probe plan, with no `cancelWork`).

## Cleanup (after the demo)

The script restores simulators, callback URLs and the CPQ template in
`finally`. The run-suffixed catalog artifacts, the main order, the probe
order/plan and the demo listener remain (no delete routes for patterns/rules).
Cleanup, unregistering the listener and the recovery commands are in
`docs/runbooks/walking-skeleton-demo.md` §6 and §7; full dev teardown is
`docs/runbooks/deploy-dev.md` §5.
