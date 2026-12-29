# `apps/project-portal` — Galaxy Project Portal (customer PM SPA)

The React 19 SPA for **customer project managers** (and program managers,
platform admins and internal read-only users). It shows customer projects,
supervision assignments, checklists, tasks, documents, notes, follow-ups and —
delivered by change `add-vertical-slice-ui` (roadmap #8b) — a **project status
view** (`/projects/$projectId/status`) with each site's rolled-up fulfilment
status and its services, and the project's milestones with due date, state,
jeopardy reason and achieved date.

The status view reads only the project's scoped project-management
**projections** (`customerProject`, `projectSite`, `milestone`) through the
generated client — never workflow execution history, never orchestration
resources, and no client-side customer filter.

Contracts consumed unchanged: [`contracts/openapi/project-management.yaml`](../../contracts/openapi/project-management.yaml)
(base `/tmf-api/projectManagement/v5`), [`contracts/asyncapi/project-management.yaml`](../../contracts/asyncapi/project-management.yaml),
and (for the order events routed to the project channel)
[`contracts/asyncapi/product-ordering.yaml`](../../contracts/asyncapi/product-ordering.yaml).
Specs: [`openspec/specs/project-portal/spec.md`](../../openspec/specs/project-portal/spec.md)
and the delta of [`openspec/changes/archive/2026-12-29-add-vertical-slice-ui/specs/project-portal/spec.md`](../../openspec/changes/archive/2026-12-29-add-vertical-slice-ui/specs/project-portal/spec.md).
Design: [`openspec/changes/archive/2026-12-29-add-vertical-slice-ui/design.md`](../../openspec/changes/archive/2026-12-29-add-vertical-slice-ui/design.md).
ADR for the live channel: [`docs/adr/0047-live-channel-interface-and-authorization.md`](../../docs/adr/0047-live-channel-interface-and-authorization.md).
System brief: [`docs/architecture/architecture-brief.md`](../../docs/architecture/architecture-brief.md).
Demo: [`docs/demo/add-vertical-slice-ui.md`](../../docs/demo/add-vertical-slice-ui.md).

## Component map (this app's wiring)

```mermaid
graph TD
    SPA["apps/project-portal (React 19, Vite, TanStack Router/Query)"] --> Auth["AuthProvider — Cognito PKCE, tokens in memory"]
    SPA --> Router["router.tsx — queue, follow-ups, oversight, overdue, projects, status, documents"]
    Router --> PSV["ProjectStatusView (/projects/$projectId/status)"]
    Router --> PDV["ProjectDetailView (/projects/$projectId)"]
    PDV -->|project-status-link| PSV
    PSV --> Q["hooks/queries.ts — useProject, useProjectSites, useProjectMilestones"]
    Q --> PMC["generated project-management client (openapi-fetch)"]
    PMC --> PMAPI["project-management API — /tmf-api/projectManagement/v5 (row-scoped projections)"]
    SPA --> LE["LiveEventsProvider — wrapper over @galaxy/ui-kit live module"]
    LE -.->|optional VITE_APPSYNC_EVENTS_URL| CH["AppSync Events — /projects/{projectId}, /users/{userId}/followups, deferred provisioning"]
    LE --> INV["invalidation.ts — event to query keys, projection re-read"]
```

## Routes

| Route | View | Notes |
|---|---|---|
| `/` | redirect to `/follow-ups` | signed in |
| `/queue` | `QueueView` — unassigned queue | nav link for PM / program manager / admin |
| `/follow-ups` | `FollowUpsView` — the caller's follow-ups | nav link for any signed-in user |
| `/oversight` | `OversightView` — supervised PMs' projects | nav link for program manager / admin |
| `/overdue` | `OverdueView` — overdue tasks | nav link for PM / program manager / admin / read-only |
| `/projects/$projectId` | `ProjectDetailView` — project header, checklist panels, tasks, notes, agent panel; links to documents and status | signed in; API scopes reads |
| `/projects/$projectId/status` | `ProjectStatusView` — sites with services, milestones (new in this slice) | signed in; API scopes reads |
| `/projects/$projectId/documents` | `DocumentsView` | signed in; API scopes reads |
| `/projects/$projectId/documents/$documentId` | `DocumentDetailView` | signed in; API scopes reads |

`ProjectDetailView` renders the link `project-status-link` ("Project status
→") next to the existing `project-documents-link`.

## The project status view

- **Header:** `project-status-name`, `project-status-customer` (the customer
  external id), `project-status-state` (status badge), `project-status-back`
  (back to `/projects/$projectId`).
- **Sites:** `project-sites-section` — one row per `projectSite` with the site
  name and code, the rolled-up status as a status badge, the site's services
  (each a `services[]` entry: name, fulfilment status badge, order reference)
  and the last-updated timestamp. Empty project: `project-sites-empty` ("No
  sites are registered for this project") — nothing fabricated.
- **Milestones:** `project-milestones-section` — one row per `milestone` with
  name, due date (the UTC calendar date `YYYY-MM-DD`), state badge, jeopardy
  badge (label + icon) and reason when present, and the achieved timestamp
  when present (`—` otherwise). Empty: `project-milestones-empty`.
- **States and precedence:** any query 403 → `AccessRefused` with the TMF
  `reason` and correlation id and **no** header/tables; a project read 404 →
  `project-not-found` naming the project id; any other project read failure →
  `ErrorState` with `error-correlation-id` and `error-retry`; a
  sites/milestones failure renders inside its own table with correlation id
  and Retry while the rest stays. While the project read is pending the view
  shows `project-status-loading`.
- **Live:** subscribes `/projects/{projectId}` while open
  (`subscribeProject(projectId)`); the viewer's session also subscribes
  `/users/{userId}/followups`.
- **Milestone jeopardy is display-only over the project-management
  milestone projection:** the portal does not consume orchestration events.
  The orchestration → project-management jeopardy producer/consumer
  reconciliation is scheduled in `wire-walking-skeleton-demo` (roadmap row 9).

## Scoped reads (no client-side customer filter)

The hooks live in `src/hooks/queries.ts`; every request goes through the
generated client under `VITE_API_BASE_URL` + `/tmf-api/projectManagement/v5`,
with `Authorization: Bearer <in-memory token>` and a generated
`X-Correlation-Id`:

| Hook | Operation | Query key | Notes |
|---|---|---|---|
| `useProject(projectId)` | `GET /customerProject/{id}` | `['project',projectId]` | rethrows the `ApiError` unchanged, including 404 (no `data: null` mapping) |
| `useProjectSites(projectId, enabled)` | `GET /projectSite?customerProjectId={id}&limit=100` | `['projectSites',projectId]` | enabled only while the project read has succeeded |
| `useProjectMilestones(projectId, enabled)` | `GET /milestone?customerProjectId={id}&limit=100` | `['projectMilestones',projectId]` | enabled only while the project read has succeeded |

- Every query polls at `FALLBACK_POLL_MS = 30_000` (a shared ui-kit constant,
  never faster); list hooks keep the API order and surface `X-Total-Count`
  for the "Showing the first 100 …" footer note.
- Because the site and milestone queries are enabled only when
  `useProject` succeeded, an unknown project (404) or an unassigned caller
  (403) triggers **no** downstream reads — and no project, site, service or
  milestone data is rendered.
- **No role gate beyond sign-in and no client-side customer filter is added:**
  the API's Cedar `readProjectData` assigned-customer row scoping is the
  enforcement for every read. The portal needs no orchestration-operation
  access: project managers are refused orchestration reads by policy, and the
  project-management projections are what the portal shows.

## Live updates

- `src/lib/events/LiveEventsProvider.tsx` is a thin wrapper over the shared
  ui-kit provider (`packages/ui-kit/src/live`); `src/lib/events/transport.ts`
  and `src/components/LiveStatus.tsx` are re-export shims so existing imports
  resolve with no local codec. The socket, reconnect/backoff, event-id dedupe
  (bounded set of 500) and subscription registry live in the shared module.
- **Channels** (Portal): `/users/{userId}/followups` for the signed-in session
  and `/projects/{projectId}` while a project view is open. Channel segments
  are validated before a path is built; an invalid segment registers no
  subscription and sends no subscribe frame.
- **Payload and effect:** the channel payload is the CloudEvents envelope
  mapped to `LiveEvent { id, type, subject, data, correlationId, orderId }`.
  `src/lib/events/invalidation.ts` maps the events to query keys:
  - project events (`CustomerProjectCreateEvent`, `CustomerProjectStateChangeEvent`)
    invalidate the project plus its sites and milestones;
  - `ProductOrderStateChangeEvent` / `CancelProductOrderStateChangeEvent`
    (routed to the project channel) invalidate that project's `projectSites`,
    `projectMilestones` and `project` keys — this is how a service moving to
    in progress updates the status view without a reload;
  - `MilestoneStateChangeEvent` invalidates that project's `projectMilestones`;
  - the new order and milestone events are **invalidation triggers only** —
    no cached field is patched from an event; the projection re-read is
    authoritative. When an event arrives on the user follow-ups channel (no
    project id in context) these types map to no key.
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
  lost later shows `data-reason="disconnected"` and a reconnecting indicator.
- **Provisioning is not part of this change** (ADR-0047): the AppSync Events
  API, the event→channel bridge and the authorizer are owned by
  `wire-walking-skeleton-demo` (roadmap row 9) or a dedicated live-channel
  change. Enabling live delivery later is provisioning + setting
  `VITE_APPSYNC_EVENTS_URL` + rebuilding, with no frontend code change.

## Configuration (build-time Vite environment)

| Variable | Required | Effect |
|---|---|---|
| `VITE_COGNITO_DOMAIN` | yes (with the client id) to enable Cognito sign-in | Cognito hosted-UI domain |
| `VITE_COGNITO_CLIENT_ID` | yes (with the domain) | public PKCE app client id |
| `VITE_COGNITO_REDIRECT_URI` | optional | defaults to `${window.location.origin}/` |
| `VITE_COGNITO_SCOPES` | optional | defaults to `openid email profile` |
| `VITE_API_BASE_URL` | yes | the project-management API host; the generated client paths carry `/tmf-api/projectManagement/v5`; empty ⇒ same-origin |
| `VITE_APPSYNC_EVENTS_URL` | optional | AppSync Events real-time endpoint (`wss://…/event/realtime`). Unset/empty ⇒ no socket, stale banner from first load, 30 s projection poll |

No SSM parameters or feature flags, no secret in any `VITE_*` variable.
`FALLBACK_POLL_MS` is a code constant (30 000 ms).

Local example (values are placeholders; export your own):

```bash
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<public PKCE app client id> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5173/ \
VITE_API_BASE_URL=https://<project-management-api-host> \
npm run dev -w apps/project-portal
```

Leave `VITE_APPSYNC_EVENTS_URL` unset for the no-live leg.

## Run, test and build

Run from the repository root (`npm ci` once; Node ≥ 22.20.0):

| Command | What it does |
|---|---|
| `npm run dev -w apps/project-portal` | Vite dev server on `http://localhost:5173/` |
| `npm run build -w apps/project-portal` | `tsc --noEmit && vite build` → `apps/project-portal/dist/` |
| `npm run preview -w apps/project-portal` | serve the built bundle |
| `npm run lint -w apps/project-portal` | ESLint |
| `npm run typecheck -w apps/project-portal` | `tsc --noEmit` (strict, no `any`) |
| `npm run test -w apps/project-portal` | Vitest + Testing Library + axe (`vitest run`) |

Tests live in `apps/project-portal/src/test/*.test.tsx` — including
`projectStatus.test.tsx` (the status view's values, empty, not-found, 403 and
503 states), `projectStatusLive.test.tsx` (live invalidation through a
`fakeTransport`), `portalQueries.test.tsx`, `liveEvents.test.tsx` (protocol
conformance and the JWT-to-authorizer / no-API-key assertions),
`liveInvalidation.test.tsx`, `liveDocuments.test.tsx`, and the existing
queue/follow-ups/oversight/overdue/detail/documents/notes/read-only suites.
Run one file with
`npm run test -w apps/project-portal -- src/test/projectStatus.test.tsx`.

Gated browser e2e lives in `tests/e2e/` (Playwright):
`tests/e2e/project-portal-documents-notes.spec.ts` and, for the status view,
`tests/e2e/portal-project-status.spec.ts` (test-stage task 4.3 of
`add-vertical-slice-ui`). They skip cleanly unless `GALAXY_PORTAL_BASE_URL`,
`GALAXY_E2E_USERNAME`, `GALAXY_E2E_PASSWORD` and `GALAXY_E2E_PROJECT_ID` are
set; the live leg skips unless `VITE_APPSYNC_EVENTS_URL` is configured. See
the demo script for the commands and the `data-testid` reference.

## Source map

| Path | Contents |
|---|---|
| `src/router.tsx`, `src/routes/RootLayout.tsx`, `src/SessionGate.tsx` | route tree, shell (nav, live indicator, stale banner, read-only badge), sign-in gate |
| `src/routes/ProjectStatusView.tsx`, `src/routes/ProjectDetailView.tsx` | the status view and the project detail view with the status link |
| `src/hooks/queries.ts`, `src/hooks/documents.ts`, `src/hooks/useCapabilities.ts` | TanStack Query hooks and capability checks |
| `src/lib/auth/` | `config.ts` (env), Cognito PKCE, `AuthProvider.tsx` |
| `src/lib/api/` | `clients.tsx` (generated project-management and identity-access clients + auth/correlation wrapper, `ApiError`), `errors.ts` |
| `src/lib/events/` | Portal live wrapper, invalidation map, transport re-export shim |
| `src/components/` | `LiveStatus` shim, `RoleGate`, documents and notes components |
| `src/test/` | Vitest setup, fakes, fixtures, component tests |

## Not in this slice

The portfolio health view, Gantt/timeline, the full site-by-service matrix and
per-site live timeline, RAID, appointments, status-report generation and
export, and the project-status agent chat remain with their roadmap changes
(#20–23). The milestone-jeopardy reconciliation between orchestration and
project-management is scheduled in `wire-walking-skeleton-demo` (row 9).
