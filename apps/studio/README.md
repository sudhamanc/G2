# `apps/studio` — Galaxy Studio (internal workspace SPA)

The internal React 19 SPA for Galaxy Studio. Today it carries two surfaces:

- the **operational reference-data registry** (`/operations/reference-data`) —
  vendors, access providers, reason codes, milestone and jeopardy codes, added
  and retired without a code release;
- the **thin order-operations slice** (change `add-vertical-slice-ui`, roadmap
  #8b) — `/operations/orders`, `/operations/orders/$orderId` and
  `/operations/fallout`: an order's rolled-up status and **plan graph** read
  from the orchestration status projections, and a **fallout queue** where an
  `orderOperations` or `admin` user confirms retry, skip or compensate.

Every value a screen shows is read from an event-fed **status projection**
through the generated orchestration client — never from workflow execution
history, and never computed or hard-coded in the browser.

Contracts consumed unchanged: [`contracts/openapi/orchestration.yaml`](../../contracts/openapi/orchestration.yaml)
(TMF701 `processFlow` / `job` plus the Galaxy extensions `orderStatus`,
`falloutTask`, `actOnFalloutTask`),
[`contracts/openapi/product-catalog.yaml`](../../contracts/openapi/product-catalog.yaml),
[`contracts/openapi/service-catalog.yaml`](../../contracts/openapi/service-catalog.yaml),
[`contracts/asyncapi/orchestration.yaml`](../../contracts/asyncapi/orchestration.yaml).
Specs: [`openspec/specs/studio/spec.md`](../../openspec/specs/studio/spec.md) and
the delta of [`openspec/changes/archive/2026-12-29-add-vertical-slice-ui/specs/studio/spec.md`](../../openspec/changes/archive/2026-12-29-add-vertical-slice-ui/specs/studio/spec.md).
Design: [`openspec/changes/archive/2026-12-29-add-vertical-slice-ui/design.md`](../../openspec/changes/archive/2026-12-29-add-vertical-slice-ui/design.md).
ADR for the live channel: [`docs/adr/0047-live-channel-interface-and-authorization.md`](../../docs/adr/0047-live-channel-interface-and-authorization.md).
System brief: [`docs/architecture/architecture-brief.md`](../../docs/architecture/architecture-brief.md).
Demo: [`docs/demo/add-vertical-slice-ui.md`](../../docs/demo/add-vertical-slice-ui.md).

## Component map (this app's wiring)

```mermaid
graph TD
    SPA["apps/studio (React 19, Vite, TanStack Router/Query)"] --> Auth["AuthProvider — Cognito PKCE, tokens in memory"]
    SPA --> Router["router.tsx — / /operations/reference-data /operations/orders /operations/orders/$orderId /operations/fallout /operations/umbrella-orders"]
    Router --> RD["ReferenceDataScreen"]
    Router --> OS["OrdersScreen + OrderDetailScreen + FalloutQueueScreen"]
    OS --> Gate["RoleGate — orderOperations or admin"]
    OS --> Q["TanStack Query hooks — features/order-operations/queries.ts"]
    Q --> OC["generated orchestration client (openapi-fetch)"]
    OC --> ORCH["orchestration API — /tmf-api/processFlowManagement/v4 (projections)"]
    SPA --> LE["LiveEventsProvider — ui-kit shared live module"]
    LE -.->|optional VITE_APPSYNC_EVENTS_URL| CH["AppSync Events — /orders/{orderId}, /ops/fallout, deferred provisioning"]
    LE --> INV["invalidation.ts — event to query keys, projection re-read"]
```

## Routes

| Route | Screen | Access |
|---|---|---|
| `/` | redirect to `/operations/reference-data` | signed in |
| `/operations/reference-data` | `ReferenceDataScreen` — one screen, two component scopes (product-catalog: `vendor`, `accessProvider`, `reasonCode`; service-catalog: `milestoneCode`, `jeopardyCode`) | signed in; mutations gated to `orderOperations` / `admin` |
| `/operations/orders` | `OrdersScreen` — plan-projection list plus open-by-identifier form | `orderOperations` or `admin` (UI gate; API enforces) |
| `/operations/orders/$orderId` | `OrderDetailScreen` — rolled-up order status, plan graph, order-scoped open-fallout panel | same |
| `/operations/fallout` | `FalloutQueueScreen` — global open fallout queue | same |
| `/operations/umbrella-orders` | `UmbrellaCockpitScreen` — an umbrella order with its child orders, rolled-up state and roll-up trail | same |
| any other path | `NotFoundRoute` | signed in |

## Access and role gate

- `ORDER_OPERATIONS_VIEW_ROLES = [orderOperations, admin]`
  (`src/lib/roles.ts`). The legacy group spelling `order-operations` is
  normalised to `orderOperations` by `rolesOfGroups`, so a pre-rename group
  still gates correctly.
- `src/components/RoleGate.tsx` wraps the three operations routes: a caller
  without the role sees the shared `AccessRefused` naming the required roles
  and **zero reads** are issued; the "Orders" and "Fallout" nav links are
  hidden for other roles.
- The UI gate is a convenience only. The API's Cedar decisions
  (`viewOrchestrationData` for reads, `orchestrationCommand` for
  `actOnFalloutTask`) are the enforcement and fail closed: a 403 renders
  `AccessRefused` with the TMF `reason` and correlation id and no order, plan
  or fallout data. A server 503 renders `ErrorState` with the correlation id
  and a Retry action.
- A caller authorized by Cedar but not in the Studio gate (for example
  `integrationEngineer`) sees access refused — an accepted risk in the design.

## Projection reads (never execution history)

All reads go through the generated orchestration client over
`VITE_ORCHESTRATION_API_BASE_URL` + `/tmf-api/processFlowManagement/v4`, with
`params` only (no URL strings built in the browser), `Authorization: Bearer
<in-memory token>` and a generated `X-Correlation-Id` per request. The hooks
live in `src/features/order-operations/queries.ts`:

| Hook | Operation | Query key | Notes |
|---|---|---|---|
| `useOrderPlans` | `GET /processFlow` (`limit: 100`) | `['orderPlans']` | the orders list |
| `useOrderPlanLookup(orderId)` | `GET /processFlow` (`orderId`, `limit: 10`) | `['orderPlans','order',orderId]` | resolves the order's plan |
| `useOrderStatus(orderId)` | `GET /orderStatus/{orderId}` | `['orderStatus',orderId]` | 404 ⇒ `data: null` (an absent projection, not an error) |
| `useOrderPlan(planId)` | `GET /processFlow/{id}` | `['orderPlan',planId]` | the plan with its embedded `job[]` graph; 404 ⇒ `data: null` |
| `useOpenFalloutTasks(orderId?)` | `GET /falloutTask` (`state: 'open'`, `limit: 100`, optional `orderId`) | `['falloutTasks','open',orderId]` or `['falloutTasks','open']` | global queue and order-scoped panel |
| `useJobsByPlan(planIds)` | `GET /job` (`planId`, `limit: 100`) per distinct plan | `['planJobs',planId]` | step names and PONR for the global queue (the order page uses the plan's `job[]`) |
| `useActOnFalloutTask()` | `POST /falloutTask/{id}/actions` | mutation key `['actOnFalloutTask']` | see below |

- Every query polls at `FALLBACK_POLL_MS = 30_000` (a shared ui-kit constant,
  never configurable faster); background-tab polling is off by TanStack
  default.
- List hooks keep the projection's API order and surface `X-Total-Count`; when
  the header exceeds the returned rows the table footer reads "Showing the
  first 100 …".
- Error contract: only `retrieveOrderStatus` and `retrieveProcessFlow` treat a
  404 as an absent projection (`data: null`). Every other failure rethrows the
  `ApiError` unchanged (TMF `status`, `reason`, `message`, response
  `X-Correlation-Id`) so the views render the server's message verbatim.
  Precedence on a view: any 403 → `AccessRefused` with no data; else
  not-found; else the first non-404 `ApiError` → `ErrorState` with the
  correlation id and Retry refetching every failed query.

## Fallout actions

- Triggered from the shared `FalloutQueue` (used by `/operations/fallout` and
  the order detail's `order-fallout-panel`). Columns: Order, Plan item, Step
  (from the plan-item projection), Reason (`failureReason`, plus
  `failureCode` when present), Attempts, Actions.
- Actions are `retry`, `skip` and `compensate` — **no cancel** in this slice.
  Each opens a keyboard-operable `ConfirmAction` dialog. `Compensate` is
  offered only when the plan-item projection says `pastPONR === false`; it is
  hidden when the job is unknown or `pastPONR !== false` (fail closed, and the
  job projection is shown "Loading step…" until it resolves).
- The command is `POST /falloutTask/{id}/actions` with body `{ action }` and
  header `Idempotency-Key`: one key is generated per confirmation dialog
  instance and sent on every submit attempt of that dialog; a new confirmation
  generates a new key. A dismissed confirmation sends no POST.
- The server enforces PONR and task state (409) — the UI's PONR rule is an
  affordance only. A 200 closes the dialog, shows the `role="status"`
  `fallout-action-status` message and invalidates `['falloutTasks']` plus the
  known order-status / plan / plan-jobs keys so the projections re-read. A
  409/403/404/400/5xx closes the dialog and renders the `role="alert"`
  `fallout-action-error` banner with the TMF `reason`, `message` and
  correlation id; a resolved task leaves the queue after the re-read, a
  forbidden action leaves the item listed unchanged.

## Live updates

- `src/lib/events/LiveEventsProvider.tsx` wraps the shared ui-kit provider
  (`packages/ui-kit/src/live`): the socket, reconnect/backoff, bounded event-id
  dedupe set (500) and subscription registry live there.
- **Channels** (Studio): `/orders/{orderId}` while an order detail is open
  (`subscribeOrder`), `/ops/fallout` while the fallout queue is open
  (`subscribeFallout`). The orders list has **no** subscription — it converges
  on the 30 s poll. Channel segments are validated before a path is built; an
  invalid segment registers no subscription and sends no subscribe frame.
- **Payload and effect:** the AppSync Events channel payload is the CloudEvents
  envelope mapped to `LiveEvent { id, type, subject, data, correlationId,
  orderId }`. Events are **invalidation triggers only** — the projection
  re-read is authoritative and no cached field is patched from an event.
  `src/lib/events/invalidation.ts` maps each of the seven
  `galaxy.orchestration.*` events to the query keys of **that** order/plan;
  an event without an `orderId`, of an unmapped type, or of another order
  maps to no key of the open view.
- **Authentication:** when configured and signed in, the browser connects to
  `wss://…/event/realtime` (only `wss://` is accepted; no socket opens without
  a token) and presents the caller's in-memory Cognito JWT to the AppSync
  Events Lambda authorizer — in the WebSocket subprotocol header on connect and
  the `authorization` object on subscribe. **No AppSync API key is ever in the
  frontend:** the shared key is publish-side only (the bridge Lambda of the
  live-channel provisioning change reads it from Secrets Manager); there is no
  `VITE_*KEY*` variable in this app and no key in the bundle.
- **No-live leg (the dev/demo default):** with `VITE_APPSYNC_EVENTS_URL`
  unset, no transport is created. `live-stale-banner` renders from the first
  load with `data-reason="not-configured"` ("Live updates are not configured —
  data refreshes at most every 30 seconds."), `live-indicator` shows
  `data-state="disconnected"` ("Offline — polling every 30 s"), the last data
  stays visible, and projections are re-read at most every 30 s. A connection
  lost later shows `data-reason="disconnected"` ("Live updates are interrupted
  — data may be up to 30 seconds stale. Reconnecting…"); the indicator shows
  "Connecting…"/"Live" and reconnect retries with backoff capped at 30 s.
- **Provisioning is not part of this change** (ADR-0047): the AppSync Events
  API, the event→channel bridge and the authorizer extension are owned by
  `wire-walking-skeleton-demo` (roadmap row 9) or a dedicated live-channel
  change. Enabling live delivery later is provisioning + setting
  `VITE_APPSYNC_EVENTS_URL` to the provisioned real-time endpoint + rebuilding,
  with no frontend code change.

## Configuration (build-time Vite environment)

| Variable | Required | Effect |
|---|---|---|
| `VITE_COGNITO_DOMAIN` | yes (with the client id) to enable Cognito sign-in | Cognito hosted-UI domain (`…auth.<region>.amazoncognito.com`) |
| `VITE_COGNITO_CLIENT_ID` | yes (with the domain) | public PKCE app client id |
| `VITE_COGNITO_REDIRECT_URI` | optional | defaults to `${window.location.origin}/` |
| `VITE_COGNITO_SCOPES` | optional | defaults to `openid email profile` |
| `VITE_PRODUCT_CATALOG_API_BASE_URL` | for the reference-data screen | product-catalog API host; the client factory appends `/tmf-api/productCatalogManagement/v5`; empty ⇒ same-origin |
| `VITE_SERVICE_CATALOG_API_BASE_URL` | for the reference-data screen | service-catalog API host; the client appends `/tmf-api/serviceCatalogManagement/v5` |
| `VITE_ORCHESTRATION_API_BASE_URL` | yes for the order-operations screens | orchestration API host; the client appends `/tmf-api/processFlowManagement/v4`; empty string ⇒ same-origin |
| `VITE_APPSYNC_EVENTS_URL` | optional | AppSync Events real-time endpoint (`wss://…/event/realtime`). Unset/empty ⇒ no socket, stale banner from first load, 30 s projection poll |

There are no SSM parameters or feature flags for this app, no secret in any
`VITE_*` variable, and `FALLBACK_POLL_MS` is a code constant (30 000 ms), never
an environment setting.

Local example (values are placeholders; export your own):

```bash
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<public PKCE app client id> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ \
VITE_PRODUCT_CATALOG_API_BASE_URL=https://<product-catalog-api-host> \
VITE_SERVICE_CATALOG_API_BASE_URL=https://<service-catalog-api-host> \
VITE_ORCHESTRATION_API_BASE_URL=https://<orchestration-api-host> \
npm run dev -w apps/studio
```

Leave `VITE_APPSYNC_EVENTS_URL` unset for the no-live leg.

## Run, test and build

Run from the repository root (`npm ci` once; Node ≥ 22.20.0):

| Command | What it does |
|---|---|
| `npm run dev -w apps/studio` | Vite dev server on `http://localhost:5174/` |
| `npm run build -w apps/studio` | `tsc --noEmit && vite build` → `apps/studio/dist/` |
| `npm run preview -w apps/studio` | serve the built bundle |
| `npm run lint -w apps/studio` | ESLint |
| `npm run typecheck -w apps/studio` | `tsc --noEmit` (strict, no `any`) |
| `npm run test -w apps/studio` | Vitest + Testing Library + axe (`vitest run`) |

Tests live in `apps/studio/src/test/*.test.tsx` (one file per feature area —
`ordersScreen`, `orderDetail`, `falloutQueue`, `falloutQueueScreen`,
`orderOperationsQueries`, `orderOperationsLive`, `orderOperationsSecurity`,
`studioShell`, `studioLiveInvalidation`, `studioFoundation`, `auth`,
`referenceData`). They render the real route tree over a `fakeOrchestrationClient`
(which records method, path, path params, query, body and headers and throws
`ApiError` from `{ error }` results) and a `fakeTransport` for live tests; no
timers are used for the live assertions. Run one file with
`npm run test -w apps/studio -- src/test/orderDetail.test.tsx`.

Gated browser e2e for the Studio flows lives in `tests/e2e/` (Playwright):
`tests/e2e/reference-data.spec.ts` and, for this slice,
`tests/e2e/studio-order-operations.spec.ts` (test-stage task 4.2 of
`add-vertical-slice-ui`). Both skip cleanly unless `GALAXY_STUDIO_BASE_URL`,
`GALAXY_E2E_USERNAME` and `GALAXY_E2E_PASSWORD` (plus `GALAXY_E2E_ORDER_ID`
for the order-operations spec) are set; the live leg skips unless
`VITE_APPSYNC_EVENTS_URL` is configured. See the demo script for the commands
and the `data-testid` reference.

## Source map

| Path | Contents |
|---|---|
| `src/router.tsx`, `src/routes/RootLayout.tsx`, `src/routes/NotFoundRoute.tsx` | route tree, shell (nav, live indicator, stale banner), 404 |
| `src/features/order-operations/` | `OrdersScreen`, `OrderDetailScreen`, `FalloutQueueScreen`, `FalloutQueue`, `queries.ts` |
| `src/features/reference-data/` | reference-data screen, form dialog, hook, component scopes |
| `src/lib/auth/` | `config.ts` (env), Cognito PKCE (`cognito.ts`), `AuthProvider.tsx` |
| `src/lib/api/` | `clients.tsx` (generated clients + auth/correlation fetch wrapper, `ApiError`), `errors.ts` |
| `src/lib/events/` | Studio live wrapper and invalidation map |
| `src/lib/roles.ts`, `src/components/RoleGate.tsx` | role vocabulary and route guard |
| `src/test/` | Vitest setup, fakes, fixtures, component tests |

## Not in this slice

The full order-operations cockpit (dead-letter viewer and redrive, audit-trail
viewer, amendment/cancellation/hold controls, order search), the catalog,
workflow and integration designers, admin screens and the galaxy-copilot chat
remain with their roadmap changes; the fallout cancel action and any new AWS
resource are out of scope of this slice (roadmap #15–19, `wire-walking-skeleton-demo`).
