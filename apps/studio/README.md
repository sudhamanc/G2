# `apps/studio` — Galaxy Studio (internal workspace SPA)

The internal React 19 + Vite SPA (TanStack Router + TanStack Query) for Galaxy
Studio. It carries the delivered surfaces:

- the **operational reference-data registry** (`/operations/reference-data`) —
  vendors, access providers, reason codes, milestone and jeopardy codes, added
  and retired without a code release;
- the **thin order-operations slice** (change `add-vertical-slice-ui`, roadmap
  #8b) — `/operations/orders`, `/operations/orders/$orderId`,
  `/operations/fallout`, `/operations/umbrella-orders` and
  `/operations/dead-letter`: an order's rolled-up status and **plan graph** read
  from the orchestration status projections, a **fallout queue** where an
  `orderOperations` or `admin` user confirms retry, skip or compensate, the
  umbrella-order cockpit and the dead-letter view;
- the **Users and groups screen** (`/admin/users-and-groups`, change
  `add-user-groups`) — users, roles, direct customer assignments and user
  groups, gated by its delivered server-side authority probe;
- the **admin screens** (change `harden-studio-shell-and-admin`, roadmap row
  15) — Role definitions (`/admin/roles`), Model registry
  (`/admin/model-registry`) and Audit trail (`/admin/audit`), reached from the
  **Admin area** of the grouped primary navigation and gated on the session's
  `admin` role.

Every value a screen shows is read from the delivered component APIs through
the generated clients — never computed or hard-coded in the browser. The order
screens read event-fed **status projections**; the admin screens read the
delivered `identity-access` and `model-registry` operations directly.

Contracts consumed unchanged: [`contracts/openapi/orchestration.yaml`](../../contracts/openapi/orchestration.yaml)
(TMF701 `processFlow` / `job` plus the Galaxy extensions `orderStatus`,
`falloutTask`, `actOnFalloutTask`),
[`contracts/openapi/product-catalog.yaml`](../../contracts/openapi/product-catalog.yaml),
[`contracts/openapi/service-catalog.yaml`](../../contracts/openapi/service-catalog.yaml),
[`contracts/openapi/identity-access.yaml`](../../contracts/openapi/identity-access.yaml)
(TMF672 `role`, `auditEntry`),
[`contracts/openapi/model-registry.yaml`](../../contracts/openapi/model-registry.yaml)
(`modelProfile`, `agentModelBinding`, connectivity test, `registryAuditEntry`),
[`contracts/asyncapi/orchestration.yaml`](../../contracts/asyncapi/orchestration.yaml).
Specs: [`openspec/specs/studio/spec.md`](../../openspec/specs/studio/spec.md),
the delta of [`openspec/changes/archive/2026-12-29-add-vertical-slice-ui/specs/studio/spec.md`](../../openspec/changes/archive/2026-12-29-add-vertical-slice-ui/specs/studio/spec.md)
and the delta of [`openspec/changes/harden-studio-shell-and-admin/specs/studio/spec.md`](../../openspec/changes/harden-studio-shell-and-admin/specs/studio/spec.md).
Design: [`openspec/changes/archive/2026-12-29-add-vertical-slice-ui/design.md`](../../openspec/changes/archive/2026-12-29-add-vertical-slice-ui/design.md)
and [`openspec/changes/harden-studio-shell-and-admin/design.md`](../../openspec/changes/harden-studio-shell-and-admin/design.md).
ADR for the live channel: [`docs/adr/0047-live-channel-interface-and-authorization.md`](../../docs/adr/0047-live-channel-interface-and-authorization.md).
ADR for same-origin hosting: [`docs/adr/0048-web-hosting-same-origin-cloudfront.md`](../../docs/adr/0048-web-hosting-same-origin-cloudfront.md).
System brief: [`docs/architecture/architecture-brief.md`](../../docs/architecture/architecture-brief.md).
Demo: [`docs/demo/add-vertical-slice-ui.md`](../../docs/demo/add-vertical-slice-ui.md) and
[`docs/demo/harden-studio-shell-and-admin.md`](../../docs/demo/harden-studio-shell-and-admin.md).
Runbook: [`docs/runbooks/studio-shell-and-admin.md`](../../docs/runbooks/studio-shell-and-admin.md).

## Component map (this app's wiring)

```mermaid
graph TD
    SPA["apps/studio (React 19, Vite, TanStack Router/Query)"] --> Auth["AuthProvider — Cognito PKCE, tokens in memory"]
    SPA --> Reset["SessionCacheReset — queryClient.clear() on signedOut"]
    SPA --> Nav["lib/navigation.ts — NAV_AREAS + canSeeEntry (one source of truth)"]
    SPA --> Router["router.tsx — / /operations/reference-data /operations/orders /operations/orders/$orderId /operations/fallout /operations/dead-letter /operations/umbrella-orders /admin/users-and-groups /admin/roles /admin/model-registry /admin/audit"]
    Nav --> Shell["RootLayout — Operations area + Admin area, filtered by useRoles()"]
    Router --> RD["ReferenceDataScreen"]
    Router --> OS["OrdersScreen + OrderDetailScreen + FalloutQueueScreen + UmbrellaCockpitScreen + DeadLetterScreen"]
    Router --> UG["UsersAndGroupsScreen (server authority probe)"]
    Router --> RA["RoleDefinitionsScreen + ModelRegistryScreen + AuditTrailScreen (lazy chunks, RouteLoading pending)"]
    OS --> Gate["RoleGate — orderOperations / eventOperator or admin"]
    RA --> AdminGate["RoleGate [ADMIN_ROLES] — gate miss: AccessRefused, zero requests"]
    OS --> Q["TanStack Query hooks — features/order-operations/queries.ts"]
    Q --> OC["generated orchestration client (openapi-fetch)"]
    OC --> ORCH["orchestration API — /tmf-api/processFlowManagement/v4 (projections)"]
    RA --> AQ["features/admin-common + per-screen query hooks (admin query-key prefix)"]
    AQ --> IC["generated identity-access client — /tmf-api/identityAccessManagement/v1"]
    AQ --> MC["generated model-registry client — /tmf-api/modelRegistryManagement/v1"]
    SPA --> LE["LiveEventsProvider — ui-kit shared live module (order screens only; no admin subscription)"]
    LE -.->|optional VITE_APPSYNC_EVENTS_URL| CH["AppSync Events — /orders/{orderId}, /ops/fallout, deferred provisioning"]
    LE --> INV["invalidation.ts — event to query keys, projection re-read"]
```

## Routes

| Route | Screen | Area | Access |
|---|---|---|---|
| `/` | redirect to `/operations/reference-data` | — | signed in |
| `/operations/reference-data` | `ReferenceDataScreen` — one screen, two component scopes (product-catalog: `vendor`, `accessProvider`, `reasonCode`; service-catalog: `milestoneCode`, `jeopardyCode`) | Operations | signed in; mutations gated to `orderOperations` / `admin` |
| `/operations/orders` | `OrdersScreen` — plan-projection list plus open-by-identifier form | Operations | `orderOperations` or `admin` (UI gate; API enforces) |
| `/operations/orders/$orderId` | `OrderDetailScreen` — rolled-up order status, plan graph, order-scoped open-fallout panel | Operations | same |
| `/operations/fallout` | `FalloutQueueScreen` — global open fallout queue | Operations | same |
| `/operations/umbrella-orders` | `UmbrellaCockpitScreen` — an umbrella order with its child orders, rolled-up state and roll-up trail | Operations | same |
| `/operations/dead-letter` | `DeadLetterScreen` — dead-letter list and redrive (`?messageId=<id>`) | Operations | `eventOperator` or `admin` (UI gate; API enforces) |
| `/admin/users-and-groups` | `UsersAndGroupsScreen` — users, roles, direct customer assignments and user groups (`?group=<id>`) | Admin | every signed-in caller; the delivered server-side authority probe inside gates the data |
| `/admin/roles` | `RoleDefinitionsScreen` — role list, create role, edit role (system role name read-only) | Admin | `admin` only (`ADMIN_ROLES`); zero requests on a gate miss |
| `/admin/model-registry` | `ModelRegistryScreen` — model profiles and agent-to-profile bindings, profile create/edit, confirmed activate/deactivate, connectivity test, bind/rebind | Admin | `admin` only (`ADMIN_ROLES`); zero requests on a gate miss |
| `/admin/audit` | `AuditTrailScreen` — platform audit entries (filtered, newest first, inspect one entry) and model-registry audit entries | Admin | `admin` only (`ADMIN_ROLES`); zero requests on a gate miss |
| any other path | `NotFoundRoute` | — | signed in |

The three admin routes are route-level lazy chunks (`lazyRouteComponent` in
`src/router.tsx`) whose pending state is `RouteLoading` (`route-loading`,
`role="status"`, `aria-label="Loading screen"`).

## Access and role gate

- Role sets live in `src/lib/roles.ts`: `ADMIN_ROLES =
  [admin]`, `ORDER_OPERATIONS_VIEW_ROLES = [orderOperations, admin]`,
  `EVENT_OPERATOR_ROLES = [eventOperator, admin]`,
  `REFERENCE_DATA_MANAGE_ROLES = [orderOperations, admin]`. The legacy group
  spelling `order-operations` is normalised to `orderOperations` by
  `rolesOfGroups`, so a pre-rename group still gates correctly.
- **Grouped navigation (one source of truth):** `src/lib/navigation.ts` defines
  `NAV_AREAS` — the **Operations** area (Reference data, Orders, Umbrella
  orders, Fallout, Dead letter) and the **Admin** area (Users and groups, Role
  definitions, Model registry, Audit trail) — each entry carrying its address,
  its area, the role set that may see it (`null` = every signed-in caller) and
  its `data-testid` (`nav-link-*`). `RootLayout` renders both areas from
  `NAV_AREAS` filtered by `useRoles()` and `canSeeEntry`; the area groups and
  labels carry `nav-operations`/`nav-admin` and
  `nav-area-operations`/`nav-area-admin`. The three admin entries are shown
  only to a caller holding the `admin` role; Reference data and Users and
  groups are shown to every signed-in caller.
- **Route guards read the same role sets:** `src/components/RoleGate.tsx`
  wraps the operations routes and each of the three admin screens
  (`<RoleGate roles={ADMIN_ROLES}>`). A gate miss renders the shared
  `AccessRefused` naming the required role (`access-refused`, message
  `This screen requires one of these roles: admin.`) and **zero requests** are
  issued — the gated child never mounts, so no role, profile, binding or audit
  read is sent.
- The UI gate is a convenience only. The API's Cedar decisions
  (`viewOrchestrationData` for reads, `orchestrationCommand` for
  `actOnFalloutTask`, `adminFullAccess` / `manageIdentity` /
  `manageModelProfile` / `manageAgentModelBinding` for admin operations) are
  the enforcement and fail closed: a 403 renders `AccessRefused` with the TMF
  `reason` and correlation id and no data, and adds `removeQueries` on the
  `admin` query-key prefix so cached admin rows are cleared. A server 503
  renders `ErrorState` with the correlation id and a Retry action.
- **Access changes take effect with a new access token:** the `admin` claim
  lives in the access token's `cognito:groups`, so granting or removing the
  `admin` role takes effect only after the caller **signs in again** (sign in
  again and reload); in the interim the API still decides each request and fails
  closed.
- The Users and groups screen keeps its delivered server-side authority probe
  (`roles: null`; the probe decides what the screen shows) — admin is token
  claim data, group-admin authority is data.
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

## Admin screens

Three admin screens read and write the delivered `identity-access` and
`model-registry` operations through the generated clients. `contracts/**`,
`packages/ui-kit` and `packages/api-clients` are consumed unchanged. Every
request goes through the delivered `authFetch` wrapper (`Authorization: Bearer
…`, `X-Correlation-Id` when absent), and every read and write is authorized
server-side by Cedar (fail closed).

### Role definitions (`/admin/roles`)

- `GET /role?limit=200` list (`DataTable` caption Roles, `role-row-${id}`, cells
  `role-name`, `role-description`, `role-system` rendering `System role` /
  `Not a system role`, actions `role-edit-${id}`). "New role"
  (`role-definitions-new-role`) is in the section header or the empty state
  (`role-definitions-empty`).
- `POST /role` create and `PATCH /role/{id}` merge-patch edit (`role-form-dialog`)
  send a minimal diff — an empty edit diff closes the dialog with no request, and
  `isSystem`, `id` and `href` are never in a body.
- A **system role's name is read-only**: the edit dialog shows
  `role-form-name-readonly` under the label `Role name (system role — not
  editable)` with **no input control**. The only client-side rule is a trimmed
  non-empty name (`Role name is required.` on `role-form-name-error`,
  `aria-invalid` / `aria-describedby` on the input, focus moved to the input, no
  request sent); every other refusal is the server's 400/409 rendered verbatim.
- The `admin` role record is a **seeded system role** (the additive dev-seed
  task) and is **never created** from this screen: `POST /role` cannot set
  `is_system`, so a screen-created row would be non-system and renamable. The
  same caution applies to platform/Cedar role names (`programManager`,
  `internalReadOnly`, `integrationEngineer`). Assigning roles to users stays in
  Users and groups.

### Model registry (`/admin/model-registry`)

- Two sections, each with its own `DataTable` and read state:
  `model-registry-profiles` (`GET /modelProfile?limit=200`) and
  `model-registry-bindings` (`GET /agentModelBinding?limit=200`).
- Profile columns: Name, Provider, Base URL (plain text, not a link), Model
  identifier, Auth type, Secret reference (the reference text only), Timeout (s),
  Max tokens, Fallback, State (`StatusBadge` icon + label) and Actions (`Edit`,
  `Test`, `Deactivate` or `Activate`). Bindings columns: Agent, Profile, Actions
  (`Rebind`); "Bind agent" (`model-registry-bind-agent`).
- Commands: `POST /modelProfile` and `PATCH /modelProfile/{id}` (minimal diff over
  the eight mutable fields, `fallbackProfileName: null` when cleared; name and
  state are never in the form or the body); `POST /modelProfile/{id}/activate`
  and `/deactivate` after a keyboard-operable confirmation (`ConfirmDialog` built
  on the delivered `Modal`; dismissing sends nothing); `POST /agentModelBinding`
  (bind a new agent) and `PATCH /agentModelBinding/{id}` (`{ profileName }`
  rebind). The profile choice lists only **active** profiles, and the fallback
  choice lists the existing profiles plus `No fallback`.
- **Secret references only:** the form's `Secret reference` field is a plain text
  input for a Secrets Manager ARN or a name under the `galaxy-model-` prefix and
  offers **no field for a credential value** (no `type="password"`, no
  credential/api-key/token input); no credential value is displayed, stored or
  logged, and Studio never reads Secrets Manager.
- **Connectivity test:** `POST /modelProfile/{id}/test` is the read-only probe and
  sends **no `Idempotency-Key`** and no body. The result region
  (`model-registry-connectivity`, `aria-live="polite"`) names the tested profile,
  shows `healthy` or `unhealthy` (with the platform's reason) and the test time;
  the stored configuration is unchanged.

### Audit trail (`/admin/audit`)

- Two independent lists: `audit-trail-platform` (`GET /auditEntry?limit=200`,
  newest first) and `audit-trail-registry` (`GET /registryAuditEntry?limit=200`).
- Platform filters (`audit-filters-form`: Actor, Action, Outcome, Created from,
  Created to, Apply, Clear) are draft vs applied: typing alone issues no read;
  Apply sends the trimmed `actor`/`action`, the chosen `outcome` and the
  `datetime-local` window converted to UTC ISO 8601, omitting empty or
  unparsable values; Clear resets both to empty.
- Inspecting one entry opens `audit-detail-dialog` and issues
  `GET /auditEntry/{id}` (`404` renders `audit-detail-not-found`, no error state).
- Registry audit rows render each changed field as `${field}: ${old} → ${new}`
  (`registry-audit-change-${rowId}-${index}`); no credential value exists in the
  record.
- A non-403 failure in one list shows that section's `ErrorState` with its
  correlation id and a Retry refetching that list alone while the other keeps its
  rows; any 403 is screen-level.

### Shared admin behaviour

- **States:** loading (`table-loading` / `route-loading`), error (`ErrorState`
  `error-state` with `error-correlation-id` and `error-retry`), empty (never in
  place of a failed read) and data. A non-JSON 200 — the hosted SPA fallback
  `index.html` served by an un-forwarded path — is rejected by the
  `expectList`/`expectRecord` guards (`features/admin-common/adminResponse.ts`)
  and renders a retryable error state with no correlation id, never as data.
- **Reads:** query keys live under the `admin` prefix
  (`features/admin-common/adminQueryKeys.ts`); lists use `staleTime: 0`,
  `refetchOnMount: 'always'`, `limit=200` and inherit `retry: false`. **No polling
  and no live subscription** on admin screens — a change made by another admin
  appears on the next open or reload.
- **Command idempotency:** one `Idempotency-Key` per submission (minted with
  `crypto.randomUUID()`), kept with the form/confirmation state and re-sent on a
  retry of the same submission; an edited submission clears the pending key and
  the next save mints a new one; success and 400/409 clear the key while 503 and
  network keep it. The three `PATCH` operations send
  `Content-Type: application/merge-patch+json`. Keys are never persisted or
  logged.
- **Outcomes:** 2xx closes the dialog and the `onSettled` invalidation re-reads
  the affected list; 400/409 renders the `RefusalBanner` (`role="alert"`) with the
  server `reason`, `message` and `correlationId` verbatim and refreshes the list;
  403 calls the screen refusal (`<screen>-access-refused` `AccessRefused` with
  reason and correlation id) and clears the `admin` cache prefix; 503/network
  renders `ErrorState` with the correlation id (`null` for network) and a Retry
  that re-sends the same body with the same key.
- **Accessibility (WCAG 2.2 AA):** keyboard-operable dialogs and confirmations;
  Escape/Cancel closes and `useDialogFocusReturn`
  (`lib/a11y/useDialogFocusReturn.ts`) returns focus to the trigger captured in
  the screen's open handler (with an `isConnected` guard for a trigger the action
  replaced); refusal banners, error states and `AccessRefused` are
  `role="alert"`; status is never conveyed by colour alone; axe runs on every
  screen state and open dialog in the component tests. The delivered `ui-kit`
  `Modal`/`ConfirmAction` register no Radix `Dialog.Trigger`, so focus return is
  restored locally in `apps/studio` and the ui-kit follow-up is recorded for
  later Studio rows (16+).
- **Sign-out:** `SessionCacheReset` (`lib/auth/SessionCacheReset.tsx`) calls
  `queryClient.clear()` when `useAuth().status === 'signedOut'`, so no admin row
  stays in the in-memory query cache for the next caller on the same tab.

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
| `VITE_IDENTITY_ACCESS_API_BASE_URL` | for Users and groups and the Role definitions and Audit trail screens | identity-access API host; the client appends `/tmf-api/identityAccessManagement/v1`; empty string ⇒ same-origin; the hosted Studio runtime config sets `/` |
| `VITE_MODEL_REGISTRY_API_BASE_URL` | for the Model registry screen (and the Audit trail's registry list) | model-registry API host; the client appends `/tmf-api/modelRegistryManagement/v1`; empty/unset ⇒ same-origin; `'/'` ⇒ same-origin (local dev proxy); the hosted Studio runtime config sets `/` after the deferred hosting release |
| `VITE_EVENT_HUB_API_BASE_URL` | optional (dead-letter view) | event-hub API host; the client appends `/tmf-api/event/v4`; unset/empty ⇒ the dead-letter view shows its not-configured notice and issues no request; `'/'` ⇒ same-origin (local dev proxy) |
| `VITE_APPSYNC_EVENTS_URL` | optional | AppSync Events real-time endpoint (`wss://…/event/realtime`). Unset/empty ⇒ no socket, stale banner from first load, 30 s projection poll |

`window.__GALAXY_CONFIG__` (written by the hosting stack's `/runtime-config.js`)
overrides any `VITE_*` build value, so the hosted Studio's API addresses are set
by the deployment without a rebuild. There are no SSM parameters or feature
flags for this app, no secret in any `VITE_*` variable, and `FALLBACK_POLL_MS` is
a code constant (30 000 ms), never an environment setting.

### Dev-server proxies (`GALAXY_*_PROXY_TARGET`, non-`VITE_`)

`apps/studio/vite.config.ts` reads two **non-`VITE_`** variables through
`process.env` only — they never reach `import.meta.env`, the bundle or `build`:

| Variable | Proxy path | Effect |
|---|---|---|
| `GALAXY_EVENT_HUB_PROXY_TARGET` | `/tmf-api/event` | dead-letter view's dev proxy target (delivered) |
| `GALAXY_MODEL_REGISTRY_PROXY_TARGET` | `/tmf-api/modelRegistryManagement` | model-registry screen's dev proxy target |

- The guard (`apps/studio/vite.proxy.ts`) accepts only an `https://` origin whose
  host is `execute-api.us-east-2.amazonaws.com` or a subdomain of it
  (`https://<api-id>.execute-api.us-east-2.amazonaws.com`), with no userinfo,
  path, query or hash. Use the dev API endpoint shown in
  `infra/cdk-outputs.dev.json` (`Galaxy-dev-ModelRegistry` → `ApiEndpoint`).
- Unset or blank ⇒ no proxy for that path (same-origin reads then fall into their
  retryable error state). An invalid value makes the dev server **refuse to
  start** (the error message never echoes the raw value).
- The proxy entries forward request headers unchanged (`changeOrigin: true`,
  `secure: true`, no `rewrite`/`configure` hook, no header logging), so the
  browser's `Authorization`, `X-Correlation-Id` and a command's `Idempotency-Key`
  reach the dev API. Port `5174`, host `127.0.0.1` and `strictPort` are unchanged.

Local example (values are placeholders; export your own):

```bash
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<public PKCE app client id> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ \
VITE_PRODUCT_CATALOG_API_BASE_URL=https://<product-catalog-api-host> \
VITE_SERVICE_CATALOG_API_BASE_URL=https://<service-catalog-api-host> \
VITE_ORCHESTRATION_API_BASE_URL=https://<orchestration-api-host> \
VITE_IDENTITY_ACCESS_API_BASE_URL=https://<identity-access-api-host> \
VITE_MODEL_REGISTRY_API_BASE_URL=/ \
GALAXY_MODEL_REGISTRY_PROXY_TARGET=https://<model-registry-api-host> \
npm run dev -w apps/studio
```

The dev server binds loopback at `127.0.0.1:5174`; open
`http://localhost:5174/`. With `VITE_MODEL_REGISTRY_API_BASE_URL=/` and
`GALAXY_MODEL_REGISTRY_PROXY_TARGET` set, the browser's same-origin
`/tmf-api/modelRegistryManagement/*` calls are proxied by the guarded dev proxy
to the dev model-registry API with no CORS change. Leave
`VITE_APPSYNC_EVENTS_URL` unset for the no-live leg.

### Hosted Studio, the interim local path and preconditions

- **Interim hosted note.** The Studio distribution forwards the API prefixes it
  calls on the same origin (ADR-0048). The `/tmf-api/modelRegistryManagement/*`
  forwarding path, Studio's API pick and the
  `VITE_MODEL_REGISTRY_API_BASE_URL: '/'` runtime-config value are carried by the
  deferred hosting change (a few additive lines in
  `infra/lib/web-hosting-stack.ts`, `infra/lib/model-registry-stack.ts` and
  `infra/bin/galaxy.ts`); **until the release that deploys them**, the hosted
  Studio cannot reach model-registry data. On an un-forwarded distribution a
  same-origin read returns the SPA `index.html` with status `200`, which the
  screen rejects as a non-JSON response and renders as a retryable error state
  (`error-state`, `error-retry`, no correlation id) — never data and never an
  empty list. Show the Model registry screen from a **locally run Studio through
  the dev proxy** (`VITE_MODEL_REGISTRY_API_BASE_URL=/`,
  `GALAXY_MODEL_REGISTRY_PROXY_TARGET=https://<model-registry-api-host>`,
  `npm run dev -w apps/studio`, `127.0.0.1:5174`) until then. The hosted Studio
  serves the Role definitions screen and the platform audit list as delivered
  through the forwarded identity-access path.
- **Preconditions for the admin screens:** the `admin` `identity_role` row is a
  **seeded system role** (`is_system = true`, description
  `Platform administrator — sees all customers and all admin APIs.`) written by
  the dev seed (run it on dev before showing the screens, or verify
  `GET /role` shows `admin` with `isSystem: true`) and is **never created from
  the Role definitions screen**; model profiles (for example `reasoning` and
  `fast`) and agent bindings (for example `order-intake`) are created before the
  bind/rebind swap; an access change (grant or removal of the `admin` role) takes
  effect only after the caller signs in again.
- **Deployment.** Hosting and seeding changes are released only through the
  deploy-stage operator gate (`node scripts/release.mjs apply --target=dev`, run
  by `devops-engineer`). See
  [`docs/runbooks/studio-shell-and-admin.md`](../../docs/runbooks/studio-shell-and-admin.md).

## Run, test and build

Run from the repository root (`npm ci` once; Node ≥ 22.20.0):

| Command | What it does |
|---|---|
| `npm run dev -w apps/studio` | Vite dev server bound to loopback `127.0.0.1:5174` (`strictPort`); open `http://localhost:5174/` |
| `npm run build -w apps/studio` | `tsc --noEmit && vite build` → `apps/studio/dist/` |
| `npm run preview -w apps/studio` | serve the built bundle |
| `npm run lint -w apps/studio` | ESLint |
| `npm run typecheck -w apps/studio` | `tsc --noEmit` (strict, no `any`) |
| `npm run test -w apps/studio` | Vitest + Testing Library + axe (`vitest run`) |

Tests live in `apps/studio/src/test/*.test.tsx` and `src/lib/*.test.ts` (one
file per feature area — `ordersScreen`, `orderDetail`, `falloutQueue`,
`falloutQueueScreen`, `orderOperationsQueries`, `orderOperationsLive`,
`orderOperationsSecurity`, `deadLetterScreen`, `deadLetterQueries`,
`deadLetterProxy`, `referenceData`, `usersAndGroupsScreen`,
`usersAndGroupsEditors`, `usersAndGroupsQueries`, `studioShell`,
`studioLiveInvalidation`, `studioFoundation`, `auth`, `runtimeConfig`, and for
the admin screens: `adminNavigation`, `adminComponents`, `adminCommon`,
`adminCommands`, `adminAccessibility`, `roleDefinitionsScreen`,
`modelRegistryScreen`, `modelRegistryDialogs`, `modelRegistryProxy`,
`modelRegistryRuntimeConfig`, `auditTrailScreen`, `sessionCache`, plus
`src/lib/navigation.test.ts`). They render the real route tree over a
`fakeOrchestrationClient` / `fakeStudioClients` (which record method, path, path
params, query, body and headers and throw `ApiError` from `{ error }` results)
and a `fakeTransport` for live tests; no timers are used for the live
assertions. Run one file with
`npm run test -w apps/studio -- src/test/orderDetail.test.tsx` or
`npm run test -w apps/studio -- src/test/modelRegistryProxy.test.ts`.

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
| `src/router.tsx`, `src/routes/RootLayout.tsx`, `src/routes/RouteLoading.tsx`, `src/routes/NotFoundRoute.tsx` | route tree (including the three lazy admin routes), shell (grouped nav, live indicator, stale banner), route-level loading skeleton, 404 |
| `src/lib/navigation.ts` | navigation entries, areas (`NAV_AREAS`) and `canSeeEntry` — the one source of truth for the nav and the route guards |
| `src/features/order-operations/` | `OrdersScreen`, `OrderDetailScreen`, `FalloutQueueScreen`, `FalloutQueue`, `DeadLetterScreen`, `queries.ts`, dead-letter queries/format |
| `src/features/umbrella-cockpit/` | `UmbrellaCockpitScreen` |
| `src/features/reference-data/` | reference-data screen, form dialog, hook, component scopes |
| `src/features/users-and-groups/` | Users and groups screen, editors, dialogs, query hooks |
| `src/features/admin-common/` | `adminQueryKeys.ts`, `adminState.ts`, `adminResponse.ts` (`expectList`/`expectRecord`), `adminCommand.ts` |
| `src/features/role-definitions/` | `RoleDefinitionsScreen`, `RoleFormDialog`, `roleDefinitionsQueries.ts` |
| `src/features/model-registry/` | `ModelRegistryScreen`, `ModelProfileFormDialog`, `AgentBindingDialog`, `modelRegistryQueries.ts`, `modelRegistryFormat.ts` |
| `src/features/audit-trail/` | `AuditTrailScreen`, `AuditFilters`, `AuditEntryDetailDialog`, `auditTrailQueries.ts`, `auditTrailFormat.ts` |
| `src/components/AdminScreenFrame.tsx`, `src/components/RefusalBanner.tsx`, `src/components/ConfirmDialog.tsx` | admin screen frame, 400/409 refusal banner, local confirmation dialog on the delivered `Modal` (A11Y-1) |
| `src/lib/a11y/` | `useDialogFocusReturn.ts` — returns focus to the captured trigger on dialog close (A11Y-1) |
| `src/lib/auth/` | `config.ts` (env), Cognito PKCE (`cognito.ts`), `AuthProvider.tsx`, `SessionCacheReset.tsx` (clears the query cache on sign-out) |
| `src/lib/api/` | `clients.tsx` (generated clients + auth/correlation fetch wrapper, `ApiError`), `errors.ts` |
| `src/lib/events/` | Studio live wrapper and invalidation map |
| `src/lib/roles.ts`, `src/components/RoleGate.tsx` | role vocabulary (`ADMIN_ROLES`, `ORDER_OPERATIONS_VIEW_ROLES`, `EVENT_OPERATOR_ROLES`, `REFERENCE_DATA_MANAGE_ROLES`) and route guard |
| `vite.proxy.ts`, `vite.config.ts` | dev-only proxy target guards and proxy entries |
| `src/test/` | Vitest setup, fakes, fixtures, component and accessibility tests |

## Not in this app yet

Deleting model profiles and removing agent-to-profile bindings, creating or
deactivating user accounts, assigning roles to users on the Role definitions
screen (that stays in Users and groups), live updates for the admin screens, the
catalog, decomposition and workflow designers, the integration onboarding
wizard, the order-operations cockpit, the order audit trail and the
galaxy-copilot chat remain with their roadmap changes (rows 16–19). The `ui-kit`
follow-up for the delivered `Modal`/`ConfirmAction` focus-return gap (rows 16+)
is recorded outside this change.
