# Demo: add-vertical-slice-ui — one order, visible in both apps

**The visible vertical slice (roadmap #8b, `order-walking-skeleton`).** A viewer
follows one CPQ order into the two apps that now show it: **Galaxy Studio**'s
order-operations screens — the order's rolled-up status and its **plan graph**
(items, states, dependencies, point-of-no-return markers, jeopardy, generation)
next to the **fallout queue** where an operator confirms a retry, skip or
compensate — and the **Project Portal**'s project **status view** — sites with
their rolled-up status and services, and milestones with due date, state,
jeopardy reason and achieved date. Every value is read from the platform's
event-fed **status projections**, never from workflow execution history, and
the screens call only the orchestration and project-management operations —
status-projection reads, plus the one fallout command.

The walkthrough is two browser legs plus the curl that seeds the data (~5
minutes). Each step lists the action and the **expected observable result**,
including the `data-testid` hooks the gated Playwright specs assert.

> **Status note (docs stage).** The screens, hooks, live-events module and
> component tests are delivered and green (`npm run test -w apps/studio`,
> `npm run test -w apps/project-portal`, `npm run test -w @galaxy/ui-kit`).
> **Three pieces are pending and are not claimed here:**
>
> 1. **Live delivery is not provisioned in this change** (ADR-0047, board
>    m-2843). AppSync Events, the event→channel bridge and the channel
>    authorizer are owned by `wire-walking-skeleton-demo` (roadmap row 9) or a
>    dedicated live-channel change. The dev/demo leg is therefore the
>    spec-defined **no-live path**: no socket, stale banner from first load,
>    projection re-read at most every 30 s. The client side is delivered and
>    speaks the AppSync Events Event API wire protocol; enabling live later is
>    provisioning + setting `VITE_APPSYNC_EVENTS_URL` + rebuilding, with no
>    frontend code change.
> 2. **The single-command end-to-end wiring** (one command from CPQ submission
>    through catalog validation, decomposition, plan, simulated Cosmos/OSO
>    fulfilment and live status in both apps, including the registry mappings
>    and pattern step bindings) is `wire-walking-skeleton-demo` (row 9). This
>    script seeds the data through the delivered pieces listed under Setup.
> 3. **The two gated Playwright specs for these flows**
>    (`tests/e2e/studio-order-operations.spec.ts`,
>    `tests/e2e/portal-project-status.spec.ts`) are test-stage tasks 4.2 / 4.3
>    of this change; the command block below shows the gating env they use, and
>    the delivered gated specs (`reference-data.spec.ts`,
>    `project-portal-documents-notes.spec.ts`) show the same pattern today.

## Setup (before the demo)

### Build and run configuration

Build-time Vite variables (set in the shell or the build pipeline — never a
secret; no `VITE_*KEY*` variable exists in either app):

| App | Variable | Value for this demo |
|---|---|---|
| Studio | `VITE_ORCHESTRATION_API_BASE_URL` | the orchestration API host (the client appends `/tmf-api/processFlowManagement/v4`); empty string would mean same-origin |
| Studio | `VITE_APPSYNC_EVENTS_URL` | **left unset** — the accepted no-live dev/demo leg (ADR-0047) |
| Studio | `VITE_COGNITO_DOMAIN`, `VITE_COGNITO_CLIENT_ID`, `VITE_COGNITO_REDIRECT_URI` (defaults to `${origin}/`), `VITE_COGNITO_SCOPES` (defaults to `openid email profile`), `VITE_PRODUCT_CATALOG_API_BASE_URL`, `VITE_SERVICE_CATALOG_API_BASE_URL` | existing values (unchanged by this change) |
| Portal | `VITE_API_BASE_URL` | the project-management API host (paths carry `/tmf-api/projectManagement/v5`) |
| Portal | `VITE_APPSYNC_EVENTS_URL` | **left unset** (same no-live leg) |
| Portal | `VITE_COGNITO_DOMAIN`, `VITE_COGNITO_CLIENT_ID`, `VITE_COGNITO_REDIRECT_URI`, `VITE_COGNITO_SCOPES` | existing values (unchanged) |

Local run (from the repository root, `npm ci` once; ports come from the app
Vite configs — Studio `5174`, Portal `5173`):

```bash
# Studio — order-operations screens (no VITE_APPSYNC_EVENTS_URL on purpose)
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<public PKCE app client id> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ \
VITE_PRODUCT_CATALOG_API_BASE_URL=https://<product-catalog-api-host> \
VITE_SERVICE_CATALOG_API_BASE_URL=https://<service-catalog-api-host> \
VITE_ORCHESTRATION_API_BASE_URL=https://<orchestration-api-host> \
npm run dev -w apps/studio
```

**Expected:** Vite prints `Local: http://localhost:5174/`; `npm run build -w apps/studio` with the same variables produces `apps/studio/dist/` (`tsc --noEmit && vite build`).

```bash
# Project Portal — project status view (no VITE_APPSYNC_EVENTS_URL on purpose)
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<public PKCE app client id> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5173/ \
VITE_API_BASE_URL=https://<project-management-api-host> \
npm run dev -w apps/project-portal
```

**Expected:** Vite prints `Local: http://localhost:5173/`; `npm run build -w apps/project-portal` produces `apps/project-portal/dist/`.

> Both apps redirect to the Cognito hosted UI (PKCE) when the Cognito variables
> are set; tokens stay in memory for the session. The redirect URI registered
> on the PKCE client must match `VITE_COGNITO_REDIRECT_URI` (or the default
> `${origin}/`).

### Data — created by the delivered chain, never hard-coded in a component

The screens contain **no** order, project or seed data: every value comes from
the projections through the generated clients (Studio: `processFlow`,
`processFlow/{id}`, `orderStatus/{orderId}`, `falloutTask`, `job`; Portal:
`customerProject/{id}`, `projectSite?customerProjectId=…`,
`milestone?customerProjectId=…`). To have something to show, let the delivered
pieces produce it:

- **Catalog, pattern and service-order seed** — the seeded active product
  specification, the published fulfillment pattern and the decomposed service
  order of `docs/demo/add-orchestration.md` (Setup) and
  `docs/demo/add-service-catalog.md` / `docs/demo/add-product-ordering.md`.
- **The order** — submitted through the CPQ simulator's control API
  (`_sim/cpq`) as in `docs/demo/add-project-management-core.md` › Setup and
  step 2. The happy template (`tpl-ott-dia-3site`, three sites) is the seed the
  project-management demo uses:

  Shell shorthand used below (tokens are copied from your own Cognito sign-in
  at run time — never stored in the repo; endpoints come from
  `infra/cdk-outputs.dev.json`):

  ```bash
  ADMIN_TOKEN=<galaxy-admin access token from the Cognito hosted UI>
  SIM_URL=<CpqSimulator ApiEndpoint output>
  SIM_BASE="$SIM_URL/_sim/cpq"
  PO_URL=<ProductOrdering ApiEndpoint output>
  PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
  ```

  ```bash
  curl -s -X PUT "$SIM_BASE/scenario" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d '{"scenario": "happy"}' > /dev/null
  ORDER_ID=$(curl -s -X POST "$SIM_BASE/submissions" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-ui-order-$(uuidgen)" \
    -d '{"channel": "sync"}' \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["orderId"])')
  echo "$ORDER_ID"
  ```

  **Expected:** `201` with the submission record; `orderId` is the product
  order's server-assigned id (the same id `product-ordering` serves and the
  plan projection lists as `productOrderId`). Product-ordering accepts it,
  service-ordering decomposes it, orchestration builds the plan (the
  `ServiceOrderCreateEvent` triggers plan building asynchronously — see
  `docs/demo/add-orchestration.md` step 2), and project-management finds or
  creates the customer-a project with its sites and milestone from the order
  event (`docs/demo/add-project-management-core.md` step 2). Wait for the
  projections to settle (seconds on the async path).
- **A fallout task** — a plan item whose call fails exhausts its retries and
  lands in the fallout projection (the orchestration durable local runner and
  the deploy dry-run prove this leg; `docs/demo/add-orchestration.md` › "The
  durable execution under stress"). The Cosmos/OSO simulator scenario controls
  (`docs/demo/add-fulfillment-simulators.md`) drive failure and timeout legs
  once the step bindings of change 9 are in place.
- **Milestone jeopardy** — seeded directly against the deployed
  project-management consumer (step 10 below), because the orchestration →
  project-management jeopardy producer/consumer reconciliation is scheduled in
  `wire-walking-skeleton-demo` (row 9).
- **A completed order** — `docs/demo/add-project-management-core.md` step 7
  (`POST /productOrder/{id}/fulfillmentStatusReport` with
  `{"signal": "workComplete"}`) rolls the order to completed and the milestone
  to `achieved` (step 11 below).

**Seed ids used in the spec scenarios and the component tests.** The scenarios
these screens are proven against use `po-1` (plan `plan-po-1`, generation 2;
items `pi-1` completed, `pi-2` waiting with PONR raised and jeopardy, `pi-3`
pending depending on `pi-2`) and `po-2` (plan active, jeopardy raised);
fallout `ft-2` (po-1 / pi-2 / "Activate security" / `adapter-timeout` /
3 attempts, open), `ft-4` (po-2 / pi-4 / "Design connectivity" /
`callback-timeout` / 1 attempt, open) and resolved `ft-1`; project `proj-1`
with `site-a` (OTT Security completed, DIA inProgress), `site-b` (OTT Security
pending) and milestones `ms-2` (due `2027-03-31`, pending, in jeopardy, reason
"Order item oi-9 is in jeopardy") and `ms-1` (achieved
`2027-02-20T10:00:00Z`). A live dev chain assigns its own ids (a product order
UUID, a project UUID) — use the values the screens show; the routes, hooks and
test hooks are identical.

### Users and access

- **Studio leg** — sign in as an `orderOperations` or `admin` caller. In dev
  the seeded `galaxy-admin` user holds `admin` (Cedar `adminFullAccess` covers
  `viewOrchestrationData` and `orchestrationCommand`). The spec's scenario user
  is `ops-1`; any caller in those groups works. The role gate is a UI
  convenience only — the API's Cedar decision is the enforcement.
- **Access-refused leg (optional)** — sign in as `galaxy-pm`
  (`customerProjectManager`): the Studio order-operations routes render
  `access-refused` and issue **no** reads; the nav hides "Orders" and
  "Fallout".
- **Portal leg** — sign in as `galaxy-pm`, assigned to `customer-a` by the
  delivered identity-access machinery. The portal adds no role gate and no
  client-side customer filter; the API's `readProjectData` assigned-customer
  row scoping is the enforcement.

## The Studio leg — order operations (≈3 minutes)

### 1. Sign in — the shell shows the live state from the first load (0:30)

Open `http://localhost:5174/`; the app redirects to the Cognito hosted UI (or
shows the **Sign in** button, `sign-in`). Sign in as the `orderOperations` /
`admin` user.

**Expected:**

- The root is `studio-shell`; the header shows `current-user` and `sign-out`.
- **Nav:** `Reference data`, plus `Orders` (`/operations/orders`) and `Fallout`
  (`/operations/fallout`) only for `orderOperations` / `admin`. A
  `customerProjectManager` or other role sees no "Orders"/"Fallout" links.
- **Live chrome (no-live leg):** `live-indicator` with
  `data-state="disconnected"` reading "Offline — polling every 30 s", and
  `live-stale-banner` (role `status`) with `data-reason="not-configured"`
  reading **"Live updates are not configured — data refreshes at most every 30
  seconds."** Both are present from the first render — no transition is
  waited for. Nothing opens a WebSocket when `VITE_APPSYNC_EVENTS_URL` is
  unset.

Talking point: the banner is a promise kept in the UI — with no live endpoint
configured the view never claims to be live; the 30-second projection re-read
is the guaranteed convergence path (`FALLBACK_POLL_MS = 30_000`, never
configurable faster).

### 2. Open the orders screen and the plan list (0:45)

Click **Orders** or open `/operations/orders`.

**Expected:**

- Root `order-operations-screen`; the open-by-identifier form `order-open-form`
  with `order-open-input` and `order-open-submit`.
- The plan-projection list `order-plans-list`: one row
  `order-plan-row-{planId}` per plan, with cells `order-plan-order-{planId}`
  (the product order id), `order-plan-state-{planId}` (a `status-badge` with
  icon + label + `data-tone`), `order-plan-jeopardy-{planId}` ("In jeopardy"
  badge when the plan's `jeopardy` is true, otherwise `—`),
  `order-plan-generation-{planId}`, and the open link
  `order-plan-open-{productOrderId}` ("Open", `aria-label="Open order
  {productOrderId}"`).
- With the scenario seed: `po-1` (plan state `active`, no jeopardy) and `po-2`
  (plan state `active`, in jeopardy) — both rows, states as label + icon.
- When `X-Total-Count` exceeds the returned rows (the list is
  `limit: 100`): a footer note "Showing the first 100 of {total} orders."
- Loading shows `table-loading`; an empty projection shows `order-plans-empty`
  ("No order plans yet" with the next-action description); a failure shows
  `error-state` with `error-correlation-id` and `error-retry` (Retry re-reads
  the projection); a 403 renders `access-refused` with
  `access-refused-reason` and `access-refused-correlation-id` and **no rows**.
- **No live subscription on this screen** — the list converges on the 30 s
  poll.

### 3. Open an order — reject a bad identifier, then open `po-1` (0:45)

In the open-by-identifier form type `..` (or `po-1?x=1`, `po-1#frag`, a space,
an empty value, or more than 128 characters) and click **Open order**.

**Expected:** the inline alert `order-open-error` (role `alert`) reads
**"Enter an order identifier of 1–128 letters, digits, hyphens or underscores
only."**; the URL does not change and no request is issued.

Now clear the input, type the order id — the scenario's `po-1`, or the
`productOrderId` the list row shows (a UUID-style id also passes) — and click
**Open order** (or click the row's `order-plan-open-{productOrderId}` link).

**Expected:** the browser navigates to `/operations/orders/{orderId}`; the
identifier reaches the API only as the generated client's
`params.path.orderId` / `params.query.orderId` and the router param (no URL
strings built in the browser). The URL contains no error banner.

### 4. Read the order — status roll-up and plan graph (1:00)

On `/operations/orders/po-1` (the screen `order-detail-screen`).

**Expected observable values with the scenario seed:**

- `order-detail-order-id` shows `po-1`; `order-detail-back` ("Back to
  orders") returns to the list.
- **Status panel `order-status-panel`** — the rolled-up order status exactly as
  the projection returns it: `order-status-state` (status badge `active`),
  `order-status-jeopardy` ("In jeopardy" badge, or `—` when false),
  `order-status-total` = **3**, `order-status-completed` = **1**,
  `order-status-failed` = **0**, `order-status-running` / `order-status-pending`
  as returned (`—` when the projection omits a count). No value is computed or
  fabricated in the browser.
- **Plan graph `plan-graph`** (the shared `PlanGraph`, items in dependency
  order): header `plan-generation` = **2**, `plan-state` (badge `active`),
  `plan-jeopardy` ("In jeopardy" when the plan is in jeopardy),
  `plan-specification`; then one card `plan-item-{jobId}` per plan item, in
  `dependencyOrder` (topological — a dependant follows its dependency):
  - `plan-item-step-{jobId}` — the step name (else step id, else the job id),
  - `plan-item-state-{jobId}` — status badge: label + icon + `data-tone`:
    `pi-1` **completed**, `pi-2` **waiting**, `pi-3` **pending**,
  - `plan-item-jeopardy-{jobId}` — "In jeopardy" badge on `pi-2`,
  - `plan-item-ponr-{jobId}` — the **PONR** chip on `pi-2`
    (`aria-label="Point of no return"`),
  - `plan-item-past-ponr-{jobId}` — "Past PONR" chip only when `pastPONR` is
    true (not on `pi-2`),
  - `plan-item-depends-{jobId}` — dependency chips: `pi-3` names `pi-2`
    (its dependency's step name when that item is in the list, else its id);
    an item with no dependencies reads "No dependencies",
  - `plan-item-pattern-{jobId}` (`patternId v{patternVersion}` when both are
    present), `plan-item-attempt-{jobId}` (when present).
- **States:** while the lookup/status are pending, `order-loading` (role
  `status`); while the resolved plan is pending, `plan-graph-loading`; an order
  with no plan and no status projection renders `order-not-found` ("Order
  {orderId} was not found") with no graph; a plan that exists with no
  order-status projection renders the graph plus `order-status-unavailable`
  (nothing fabricated); a 403 renders `access-refused` with
  `access-refused-reason` and `access-refused-correlation-id` and no order,
  plan or fallout data; any other failure renders `error-state` with
  `error-correlation-id` and `error-retry` (Retry refetches every failed
  query). Precedence: any 403 wins, then not-found, then the first error.
- `order-plan-selector` renders **only** when the order has more than one plan.
- When `orderPlan` resolves with an empty `job[]`, the graph renders
  `plan-graph-empty` ("No plan items in this plan.").
- **Order-scoped fallout panel `order-fallout-panel`** renders below the
  graph, fed by `GET /falloutTask?state=open&orderId={orderId}&limit=100` plus
  the plan's `job[]` (see step 6 for its rows and actions). With no open
  fallout for this order it shows the table's `table-empty` state.

Talking point: every request this screen makes is a status-projection read
(`processFlow`, `orderStatus/{orderId}`, `processFlow/{planId}`, `falloutTask`,
and `job` on the global queue) — **never** a durable-execution query, and the
displayed states equal the responses.

### 5. The global fallout queue (0:45)

Click **Fallout** or open `/operations/fallout`.

**Expected:**

- Root `fallout-queue-screen`, section `fallout-queue`, caption "Open fallout
  tasks".
- Rows `fallout-row-{taskId}` with cells `fallout-order-{taskId}`,
  `fallout-item-{taskId}`, `fallout-step-{taskId}` (step name from the
  plan-item projection, `job.stepName ?? job.stepId`, `—` when settled and
  unknown, "Loading step…" while the job projection is pending),
  `fallout-reason-{taskId}` (failure reason, with `(failureCode)` when present),
  `fallout-attempts-{taskId}`, and the action triggers.
- With the scenario seed: `ft-2` (order `po-1`, item `pi-2`, step "Activate
  security", reason `adapter-timeout`, 3 attempts) and `ft-4` (order `po-2`,
  item `pi-4`, step "Design connectivity", reason `callback-timeout`, 1
  attempt) across both orders; resolved `ft-1` is **not** listed.
- **Actions offered per row:** `fallout-action-retry-{taskId}` ("Retry") and
  `fallout-action-skip-{taskId}` ("Skip") always;
  `fallout-action-compensate-{taskId}` ("Compensate") **only** when the
  plan-item projection says `pastPONR === false` — absent when the job is
  missing or `pastPONR !== false` (fail closed). No Cancel action exists in
  this slice.
- Empty queue: `fallout-empty` ("No open fallout tasks" with the next-action
  description); loading `table-loading`; failure `error-state` +
  `error-retry`; 403 `access-refused` with reason + correlation id and no
  rows; footer note "Showing the first 100 of {total} open fallout tasks." when
  `X-Total-Count` exceeds the rows.

### 6. Confirm a fallout action — idempotency, PONR, refusals (1:00)

On the row for `ft-2`, click **Retry** (`fallout-action-retry-ft-2`).

**Expected (dialog):** a keyboard-operable confirmation (`ConfirmAction`)
opens at `fallout-action-dialog-retry-ft-2` with title **`Retry fallout for
"Activate security"?`**, description "Re-runs the failed step on a new attempt.
The action is audited with you as the operator.", confirm
`fallout-action-confirm-retry-ft-2` ("Retry item") and dismiss
`fallout-action-dialog-retry-ft-2-cancel`. (Skip: title `Skip "{step}"?`,
confirm "Skip item"; Compensate: title `Compensate "{step}"?`, confirm
"Compensate item" — both destructive.)

Click **dismiss** first if you want to show the negative: **no `POST` is
sent** and the row stays listed. Open the dialog again and click **Retry
item**.

**Expected (request):** exactly one `POST` to
`{VITE_ORCHESTRATION_API_BASE_URL}/tmf-api/processFlowManagement/v4/falloutTask/ft-2/actions`
with body `{"action": "retry"}` and headers `Authorization: Bearer <in-memory
token>`, `X-Correlation-Id` and `Idempotency-Key: <one UUID per confirmation
dialog>`. One key is generated when the dialog instance is created and sent on
every submit attempt of that dialog; the next confirmation gets a new key.

**Expected (200):** the dialog closes; `fallout-action-status` (role `status`)
reads **"Action applied — the projection is refreshing."**; the mutation's
settle invalidates the fallout queues and the known order status / plan /
plan-jobs keys, so the projections re-read immediately; when the task has been
resolved the row leaves the queue and the plan graph shows the item's new
state (a retry puts `pi-2` back to `running`).

**Expected (refusal — 409/403/404/400/5xx):** the dialog closes and the alert
`fallout-action-error` (role `alert`) renders with
`fallout-action-error-reason` (the TMF `reason`, e.g. `Conflict` for a task
already resolved elsewhere or a post-PONR compensate the server refuses, or
`Forbidden` for a forbidden caller), `fallout-action-error-message` and
`fallout-action-error-correlation-id`; the queue/order/plan re-read — a
resolved task leaves the queue, a forbidden action leaves the item listed with
no state change. A network failure renders the same banner without a
correlation id.

Talking point: the UI's PONR rule is an **affordance only**; the server's
`actOnFalloutTask` enforces PONR and task state with 409. The action is
audited with the operator taken from the verified token, and a resubmission
with the same `Idempotency-Key` returns the original 200 — one action, one
audit entry.

### 7. The access-refused leg (optional, 0:30)

Sign out (`sign-out`) and sign in as `galaxy-pm` (customer project manager).
Open `/operations/orders` directly.

**Expected:** the shared `access-refused` (role `alert`) titled "Access
refused" with `access-refused-message` "This screen requires one of these
roles: orderOperations, admin." — **zero** reads (no plan rows, no graph, no
fallout data) and no "Orders"/"Fallout" nav links. The API would refuse the
same caller with a TMF 403 anyway: the screen gate is a convenience, the Cedar
decision is the enforcement.

```mermaid
sequenceDiagram
    participant V as Viewer (browser)
    participant S as Galaxy Studio SPA
    participant O as Orchestration API (projections)
    V->>S: open /operations/orders/po-1
    S->>O: GET processFlow?orderId=po-1, orderStatus/po-1, processFlow/{planId}, falloutTask?state=open&orderId=po-1
    O-->>S: projections (plan graph, order status, open fallout)
    Note over S: renders graph + status verbatim; 30 s poll re-reads
    V->>S: confirm Retry on ft-2
    S->>O: POST /falloutTask/ft-2/actions {action: retry} + Idempotency-Key
    O-->>S: 200 FalloutTask (or 409/403 + TMF Error + correlation id)
    Note over S: dialog closes; queues + order/plan keys invalidated and re-read
```

## The Portal leg — the customer project manager's view (≈1.5 minutes)

### 8. Open the project and follow the status link (0:30)

Sign in at `http://localhost:5173/` as `galaxy-pm`. Open the customer-a
project (its URL is `/projects/{projectId}`; the id is the
`customerProject` id the project-management projection holds).

**Expected:** the project detail view (`ProjectDetailView`) shows the project
header and, next to the existing **Documents →** link, the new link
`project-status-link` reading **"Project status →"**. Click it.

**Expected:** the browser navigates to `/projects/{projectId}/status` and the
root `project-status-view` renders.

### 9. Read sites, services and milestones (0:45)

On `/projects/proj-1/status` (the scenario's project id; use yours).

**Expected observable values with the scenario seed:**

- **Header:** `project-status-name` (project name), `project-status-customer`
  ("Customer: {customerExternalId}"), `project-status-state` (status badge),
  `project-status-back` ("Back to project" → `/projects/{projectId}`).
- **Sites section `project-sites-section`**, rows `project-site-row-{siteId}`:
  - `project-site-name-{siteId}` (site name and site code),
  - `project-site-status-{siteId}` — the rolled-up status as a status badge
    (label + icon + `data-tone`), verbatim from the projection,
  - `project-site-services-{siteId}` — a list of the site's services: each
    `project-site-service-{siteId}-{orderItemId}` carries
    `project-site-service-name-…`, `project-site-service-status-…` (the
    fulfilment status badge) and `project-site-service-order-…` (the order
    reference),
  - `project-site-updated-{siteId}` (last-updated timestamp, `—` when absent).
  - Seed: `site-a` with "OTT Security" **completed** and "DIA" **inProgress**;
    `site-b` with "OTT Security" **pending**.
  - A project with no sites renders `project-sites-empty` ("No sites are
    registered for this project") and fabricates nothing.
  - A site read failure renders inside its table with `error-correlation-id`
    and `error-retry` while the rest of the view stays.
- **Milestones section `project-milestones-section`**, rows
  `project-milestone-row-{milestoneId}`:
  - `project-milestone-name-{id}`, `project-milestone-due-{id}` (the UTC
    calendar date `YYYY-MM-DD` of `dueDate`), `project-milestone-state-{id}`
    (status badge; `achieved` is a success tone, `pending` a pending tone),
  - `project-milestone-jeopardy-{id}` — "In jeopardy" badge (label + icon) when
    the projection's `jeopardy` is true, otherwise `—`; when a reason is
    present, `project-milestone-jeopardy-reason-{id}` names it,
  - `project-milestone-achieved-{id}` — the achieved timestamp when present,
    otherwise `—`.
  - Seed: `ms-2` due **2027-03-31**, pending, in jeopardy with reason **"Order
    item oi-9 is in jeopardy"**; `ms-1` **achieved** `2027-02-20T10:00:00Z`.
  - A project with no milestones renders `project-milestones-empty`.
- **States:** `project-status-loading` (role `status`, skeletons) while the
  project read is pending; `project-not-found` ("Project {projectId} was not
  found") on a 404 — the site/milestone reads stay disabled, so an unknown
  project issues **no** downstream reads; `access-refused` (with
  `access-refused-reason` and `access-refused-correlation-id`) when the
  caller is not assigned to the project's customer, with **no** project, site,
  service or milestone data and no site/milestone reads; `error-state` +
  `error-correlation-id` + `error-retry` for other project-read failures.
  Precedence: any 403 wins, then not-found, then the first error.
- **Reads:** only `customerProject/{id}`, `projectSite?customerProjectId=…`
  and `milestone?customerProjectId=…` (each `limit: 100`); no orchestration
  path is called, and the portal needs no order-operations access.

Talking point: the portal adds **no** client-side customer filter and no extra
role gate — the API's `readProjectData` row scoping is the enforcement, and
the site/milestone queries are enabled only after the project read succeeds.

### 10. Seed the milestone jeopardy — the display-only forward seam (0:45)

The Portal shows the milestone's jeopardy **from the project-management
milestone projection** and reacts to its `MilestoneStateChangeEvent`. The
orchestration `PlanJeopardyRaisedEvent` / `PlanJeopardyClearedEvent` producer is
not yet wired to the project-management consumer (that reconciliation is
scheduled in `wire-walking-skeleton-demo`, roadmap row 9), so the demo seeds
the forward-seam signal directly against the deployed consumer — **the same
seeding `docs/demo/add-project-management-core.md` step 4 uses**:

1. Build the synthetic CloudEvents envelope with the pinned payload
   `{orderId, orderItemId, jeopardy, reason, at}` (with the demo order's
   `$ORDER_ID`, `"jeopardy": true`, a reason) and invoke the deployed
   project-management consumer function — copy the `python3` + `aws lambda
   invoke` block from `docs/demo/add-project-management-core.md` step 4.
2. Wait for the projection to settle (seconds).

**Expected:** the milestone is `jeopardy: true` with a reason naming the order
item (the consumer recomputes jeopardy from the projection rows — it never
trusts the raw signal), a `MilestoneStateChangeEvent` is published, and the
open Project Portal status view — once its projections re-read — shows the
in-jeopardy badge and the reason in `project-milestone-jeopardy-{id}` and
`project-milestone-jeopardy-reason-{id}`. Re-run the same block with
`"jeopardy": false` and `"reason": null` to clear it: the badge and reason
disappear. In the no-live leg the change appears at the next 30 s poll at the
latest (or on Retry when a read failed); with a configured live channel it
arrives as the `MilestoneStateChangeEvent` invalidates the milestone keys.

Talking point: **display-only in this slice.** The Portal reads and renders
the project projection; it does not consume orchestration events, and this
frontend-only change does not touch the producer/consumer reconciliation.

### 11. Completion — the milestone is achieved (0:30)

Complete the order per `docs/demo/add-project-management-core.md` step 7:

```bash
curl -s -X POST "$PO_BASE/productOrder/$ORDER_ID/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-ui-complete-$(uuidgen)" \
  -d '{"signal": "workComplete"}' > /dev/null
```

Wait for the projection to settle and refresh the status view (at most 30 s on
the no-live leg, or Retry if you want it immediately).

**Expected:** the services show **completed**, the milestone's state badge
reads **achieved** (success tone) and `project-milestone-achieved-{id}` shows
the achieved timestamp. The roll-up re-evaluated from the order's state change
projected into the project-management tables — nothing was computed in the
browser.

## Live vs no-live — what the viewer should expect

The same two apps behave as follows for `VITE_APPSYNC_EVENTS_URL`:

| | No-live leg (this demo, endpoint unset) | Live leg (endpoint configured and provisioned) |
|---|---|---|
| Socket | **None opened**; no transport is created | `wss://…/event/realtime` only; the caller's in-memory Cognito JWT is presented to the AppSync Events Lambda authorizer (subprotocol header on connect, `authorization` object on subscribe). **Never an API key** — the shared key is publish-side (bridge Lambda) only |
| Indicator `live-indicator` | `data-state="disconnected"`, "Offline — polling every 30 s" | "Connecting…" then "Live" (`data-state="connected"`) |
| Stale banner `live-stale-banner` | From first load: `data-reason="not-configured"`, "Live updates are not configured — data refreshes at most every 30 seconds." | Hidden while connected; on a connection-level loss `data-reason="disconnected"`, "Live updates are interrupted — data may be up to 30 seconds stale. Reconnecting…" |
| Channels subscribed | None | Studio: `/orders/{orderId}` on the order detail, `/ops/fallout` on the fallout queue (the orders list has no subscription). Portal: `/projects/{projectId}` on a project view, plus the session's `/users/{userId}/followups`. An invalid channel segment (not `[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?`) sends **no** subscribe frame |
| Update path | Projection re-read at most every 30 s (`FALLBACK_POLL_MS = 30_000`); mutations invalidate immediately | An event on the channel invalidates only the keys mapped to **that** order/project (`src/lib/events/invalidation.ts`); the projection re-read is authoritative — no cached field is patched from an event payload. A redelivered event (same id) is deduped (bounded set of 500 per session) and changes nothing; another order's/project's event maps to no key of the open view |
| Reconnect | n/a | Connection-level loss: backoff `min(1000 * 2^n, 30_000)` ms with ±20 % jitter, reset on each connect; active subscriptions are re-registered. A `subscribe_error` is subscription-scoped: the socket stays open, the session stays connected, other channels keep delivering; the refused channel is retried once on the next connection after a genuine loss |

## Gated Playwright commands

The e2e specs that drive these two flows are test-stage tasks 4.2 and 4.3 of
this change (`tests/e2e/studio-order-operations.spec.ts`,
`tests/e2e/portal-project-status.spec.ts`). They follow the delivered gating
pattern (`tests/e2e/reference-data.spec.ts`,
`tests/e2e/project-portal-documents-notes.spec.ts`): **skip cleanly unless the
env is set** — never fail unconfigured. `npx playwright install` once before
the first run.

Studio flow (needs `GALAXY_STUDIO_BASE_URL`, `GALAXY_E2E_USERNAME`,
`GALAXY_E2E_PASSWORD`, `GALAXY_E2E_ORDER_ID`):

```bash
GALAXY_STUDIO_BASE_URL=http://localhost:5174 \
  GALAXY_E2E_USERNAME=galaxy-admin \
  GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
    --secret-id galaxy/dev/identity/admin-user-password \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)" \
  GALAXY_E2E_ORDER_ID=<order id from the plan list> \
  npx playwright test tests/e2e/studio-order-operations.spec.ts
```

Portal flow (needs `GALAXY_PORTAL_BASE_URL`, `GALAXY_E2E_USERNAME`,
`GALAXY_E2E_PASSWORD`, `GALAXY_E2E_PROJECT_ID`):

```bash
GALAXY_PORTAL_BASE_URL=http://localhost:5173 \
  GALAXY_E2E_USERNAME=galaxy-pm \
  GALAXY_E2E_PASSWORD="$(aws secretsmanager get-secret-value \
    --secret-id galaxy/dev/identity/pm-user-password \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)" \
  GALAXY_E2E_PROJECT_ID=<customer-a project id> \
  npx playwright test tests/e2e/portal-project-status.spec.ts
```

**Expected:** pass with the env set; a clean skip (exit code 0) when it is not.
The live leg of either spec **skips unless `VITE_APPSYNC_EVENTS_URL` is
configured** (the dev/demo build leaves it unset — the no-live leg asserts
`live-stale-banner` with `data-reason="not-configured"` and the projection
values instead). Passwords are read at run time from Secrets Manager by secret
name; no credential value is stored in the repository or in this script. An
`orderOperations` demo user, if provisioned in your environment, is signed in
the same way (its password secret is `galaxy/dev/identity/order-ops-user-password`).

## `data-testid` reference

The hooks these screens render, as delivered (the design's `States and
data-testid conventions` tables match the code). `{…}` is a projection id.

### Shared (ui-kit — both apps)

| Hook | Notes |
|---|---|
| `live-indicator` | `data-state="connecting \| connected \| disconnected"`, `aria-live="polite"`; text "Live" / "Connecting…" / "Offline — polling every 30 s" |
| `live-stale-banner` | `role="status"`, `data-reason="not-configured \| disconnected"` |
| `status-badge` (and any `testId` passed to `StatusBadge`) | `data-tone`; always label + icon (`toneForStatus` maps the status vocabulary; unknown status keeps its raw label with the `pending` tone) |
| `access-refused`, `access-refused-message`, `access-refused-reason`, `access-refused-correlation-id` | `role="alert"`; reason and correlation id render only when present |
| `error-state`, `error-correlation-id`, `error-retry` | `role="alert"` |
| `table-loading`, `table-empty` | loading skeleton / default empty wrapper |
| `empty-state`, `skeleton` | shared primitives |
| `confirm-dialog` etc. | `ConfirmAction` renders the caller's `triggerTestId`, `dialogTestId`, `${dialogTestId}-error`, `${dialogTestId}-cancel`, `confirmTestId` |
| `plan-graph`, `plan-graph-empty`, `plan-generation`, `plan-state`, `plan-jeopardy`, `plan-specification` | `PlanGraph` header (empty items render `plan-graph-empty`) |
| `plan-item-{jobId}`, `plan-item-step-{jobId}`, `plan-item-state-{jobId}`, `plan-item-jeopardy-{jobId}`, `plan-item-ponr-{jobId}`, `plan-item-past-ponr-{jobId}`, `plan-item-depends-{jobId}`, `plan-item-pattern-{jobId}`, `plan-item-attempt-{jobId}` | one card per plan item, in dependency order; PONR chip `aria-label="Point of no return"` |

### Studio — orders list (`/operations/orders`)

| Hook | Notes |
|---|---|
| `order-operations-screen` | root |
| `order-open-form`, `order-open-input`, `order-open-submit`, `order-open-error` | open-by-identifier form; `order-open-error` is `role="alert"` |
| `order-plans-list`, `order-plan-row-{planId}` | list wrapper and rows |
| `order-plan-order-{planId}`, `order-plan-state-{planId}`, `order-plan-jeopardy-{planId}`, `order-plan-generation-{planId}` | cells |
| `order-plan-open-{productOrderId}` | link to `/operations/orders/$orderId` |
| `order-plans-empty`, `table-loading`, `access-refused`, `error-state` + `error-correlation-id` + `error-retry` | states; no live subscription on this screen |

### Studio — order detail (`/operations/orders/$orderId`)

| Hook | Notes |
|---|---|
| `order-detail-screen`, `order-detail-order-id`, `order-detail-back` | root, the order id, back link |
| `order-loading`, `plan-graph-loading`, `order-not-found`, `order-status-unavailable` | states |
| `order-status-panel`, `order-status-state`, `order-status-jeopardy`, `order-status-total`, `order-status-completed`, `order-status-failed`, `order-status-running`, `order-status-pending` | rolled-up status, verbatim from `orderStatus/{orderId}` |
| `order-plan-selector` | `<select>`, rendered only when the order has more than one plan |
| `plan-graph` and the `plan-*` hooks above | the plan graph from `processFlow/{planId}`'s `job[]` |
| `order-fallout-panel`, `table-loading` | the order-scoped fallout panel (`FalloutQueue`; `table-empty` when the order has no open tasks) |
| `access-refused` + `access-refused-reason` + `access-refused-correlation-id`, `error-state` + `error-correlation-id` + `error-retry` | refusals and failures |

### Studio — fallout queue (`/operations/fallout`) and actions

| Hook | Notes |
|---|---|
| `fallout-queue-screen`, `fallout-queue` | root and section |
| `fallout-row-{taskId}`, `fallout-order-{taskId}`, `fallout-item-{taskId}`, `fallout-step-{taskId}`, `fallout-reason-{taskId}`, `fallout-attempts-{taskId}` | rows and cells (`FalloutQueue`, also used inside `order-fallout-panel`) |
| `fallout-action-retry-{taskId}`, `fallout-action-skip-{taskId}`, `fallout-action-compensate-{taskId}` | triggers; compensate absent unless the plan-item projection says `pastPONR === false` |
| `fallout-action-dialog-{action}-{taskId}`, `fallout-action-confirm-{action}-{taskId}`, `fallout-action-dialog-{action}-{taskId}-cancel`, `fallout-action-dialog-{action}-{taskId}-error` | confirmation dialog (`action` = `retry` \| `skip` \| `compensate`) |
| `fallout-action-error`, `fallout-action-error-reason`, `fallout-action-error-message`, `fallout-action-error-correlation-id` | `role="alert"` refusal banner |
| `fallout-action-status` | `role="status"`, "Action applied — the projection is refreshing." |
| `fallout-empty`, `table-loading`, `access-refused`, `error-state` + `error-retry` | states |

### Portal — project status view (`/projects/$projectId/status`)

| Hook | Notes |
|---|---|
| `project-status-view` | root |
| `project-status-name`, `project-status-customer`, `project-status-state`, `project-status-back` | header |
| `project-status-link` | **"Project status →"** link on the project detail view (`/projects/$projectId`) |
| `project-status-loading`, `project-not-found`, `access-refused` + `access-refused-reason` + `access-refused-correlation-id`, `error-state` + `error-correlation-id` + `error-retry` | states (precedence: 403, then not-found, then error; sites/milestones failures render inside their own table) |
| `project-sites-section`, `project-site-row-{siteId}`, `project-site-name-{siteId}`, `project-site-status-{siteId}`, `project-site-services-{siteId}`, `project-site-service-{siteId}-{orderItemId}`, `project-site-service-name-{siteId}-{orderItemId}`, `project-site-service-status-{siteId}-{orderItemId}`, `project-site-service-order-{siteId}-{orderItemId}`, `project-site-updated-{siteId}`, `project-sites-empty` | sites table with rolled-up status and services |
| `project-milestones-section`, `project-milestone-row-{milestoneId}`, `project-milestone-name-{milestoneId}`, `project-milestone-due-{milestoneId}`, `project-milestone-state-{milestoneId}`, `project-milestone-jeopardy-{milestoneId}`, `project-milestone-jeopardy-reason-{milestoneId}`, `project-milestone-achieved-{milestoneId}`, `project-milestones-empty` | milestones table |

Shell hooks used by the sign-in and access-refused legs: Studio
`studio-shell`, `current-user`, `sign-out`, `sign-in`; Portal `portal-shell`
(or `readonly-mode` for an internal-read-only caller), `current-user`,
`sign-out`, `sign-in`.

## Talking points

- **TMF standards:** the reads are the published TMF701 (`processFlow`, `job`)
  and Galaxy-extension (`orderStatus`, `falloutTask`) resources under
  `/tmf-api/processFlowManagement/v4`, and the project-management
  `customerProject` / `projectSite` / `milestone` resources under
  `/tmf-api/projectManagement/v5`. TMF630 conventions throughout: `id`/`href`/
  `@type`, `offset`/`limit` with `X-Total-Count`/`X-Result-Count`, TMF `Error`
  bodies (401/403/404/409/503), `Idempotency-Key` on the one command
  (`actOnFalloutTask`). Contracts consumed unchanged:
  `contracts/openapi/orchestration.yaml`,
  `contracts/openapi/project-management.yaml`.
- **Projections only (OM-ORC-05):** status for UIs comes from event-fed
  projections, never from querying durable executions — the screens read only
  `processFlow`, `job`, `orderStatus`, `falloutTask`, `customerProject`,
  `projectSite` and `milestone`, and render every value verbatim (nothing
  computed or fabricated in the browser).
- **Catalog-driven orchestration:** the plan graph is the expansion of the
  published fulfillment pattern over decomposition output — a new product or
  pattern needs catalog data, not code; the UI is the first consumer of the
  plan projection built by `add-orchestration`.
- **Sync + async on every edge:** REST reads plus the optional live channel;
  a verified action is one idempotent `POST` (one `Idempotency-Key` per
  confirmation), the projection re-read is authoritative, and redelivered
  events are deduped by CloudEvents id.
- **Fail-closed security:** Studio's order-operations routes are gated to
  `orderOperations` / `admin` (the legacy `order-operations` group name is
  normalised), but the gate is convenience — Cedar `viewOrchestrationData` /
  `orchestrationCommand` at the API is the enforcement, and a 403 renders
  `AccessRefused` with the TMF reason and correlation id and no data. The
  Portal needs no orchestration access: `readProjectData` row-scopes every
  read to the PM's assigned customers, and an unassigned customer gets a 403
  with no data and no downstream reads. Tokens live in browser memory only;
  no AppSync API key is ever in a frontend.
- **AI agents:** none in this slice — the screens are the human-authenticated,
  Cedar-authorized REST read model; the catalog and contract stay the
  future agents' tool surface without rework.
- **Forward seams land without rework:** the live channel is config-optional
  (`VITE_APPSYNC_EVENTS_URL`); enabling it later is provisioning (AppSync
  Events, bridge, authorizer — `wire-walking-skeleton-demo`, row 9) plus
  setting the endpoint and rebuilding. The milestone-jeopardy reconciliation
  between orchestration and project-management is the same row-9 change; the
  Portal's display of the project projection is already the final shape.

## Cleanup (after the demo)

- Nothing installed or deployed by this change — no AWS resources, no stacks,
  no cleanup beyond the data the chain created (reset the CPQ / Cosmos / OSO
  simulators per `docs/demo/add-fulfillment-simulators.md` › Cleanup if you
  used their scenario controls).
- Optional: remove the seeded demo order/project rows with the setup purge of
  the owning demo's test suite (see `docs/demo/add-project-management-core.md`
  › Cleanup); the milestone-jeopardy seed is a projection update, not state
  the demo must undo.
- Stop the two dev servers (Ctrl-C) or run the built SPAs from
  `apps/studio/dist` and `apps/project-portal/dist`.

## Status of the evidence

| Claim | Evidence at the docs stage |
|---|---|
| Screens, hooks, live-events module and shared components behave as stepped above | component/unit tests green: `npm run test -w apps/studio` (12 files, 256 tests), `npm run test -w apps/project-portal` (15 files, 167 tests), `npm run test -w @galaxy/ui-kit` (13 files, 122 tests); lint, typecheck and both app builds exit 0 |
| Routes, env vars and `data-testid`s in this script | read from the delivered source (`apps/studio/src/router.tsx`, `apps/studio/src/lib/auth/config.ts`, `apps/studio/src/features/order-operations/*`, `apps/project-portal/src/router.tsx`, `apps/project-portal/src/routes/ProjectStatusView.tsx`, `apps/project-portal/src/lib/auth/config.ts`, `packages/ui-kit/src/*`) |
| Gated Playwright specs skip cleanly unconfigured | delivered gated specs run with `10 skipped`, exit 0; the two specs for these flows are test-stage tasks 4.2 / 4.3 |
| Live delivery, full one-command chain, milestone-jeopardy reconciliation | **not delivered in this change** — pinned in ADR-0047 and `wire-walking-skeleton-demo` (roadmap row 9); this change's dev/demo leg is the no-live path |
