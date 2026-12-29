# Design: add-vertical-slice-ui — thin vertical-slice UI (Studio order-operations + Project Portal status)

## Context

See `proposal.md` for motivation and `specs/studio/spec.md`, `specs/project-portal/spec.md` for the observable requirements. The constraints that shape the approach:

- **Everything the screens read is already delivered and contract-published.** Orchestration exposes TMF701 `processFlow` and `job` plus the Galaxy extensions `falloutTask`, `orderStatus` and `actOnFalloutTask` (`contracts/openapi/orchestration.yaml`, base `/tmf-api/processFlowManagement/v4`); project-management exposes the custom `customerProject`, `projectSite` (with its `services[]` order-item roll-up) and `milestone` resources (`contracts/openapi/project-management.yaml`, base `/tmf-api/projectManagement/v5`). The generated TypeScript client factories exist in `@galaxy/api-clients` (`createOrchestrationClient`, `createProjectManagementClient`). Reads are served from event-fed projections only — the screens must never query durable executions (OM-ORC-05).
- **Both apps have a minimal shell only.** `apps/studio` has a reference-data screen and no live-events wiring (the app "has no live events today"); `apps/project-portal` has the shell, the delivered live-events provider/transport (`apps/project-portal/src/lib/events/{transport.ts,LiveEventsProvider.tsx,invalidation.ts}`) and the `FALLBACK_POLL_MS = 30_000` fallback poll.
- **Live delivery is config-optional and not provisioned.** AppSync Events is absent from `infra/` (`infra/lib/notifications-stack.ts:75-78` — `GALAXY_APPSYNC_EVENTS_ENDPOINT`/`_API_KEY_SECRET` are optional; the notifications publisher is a fail-open no-op). The Portal reads its WebSocket endpoint from the build-time env `VITE_APPSYNC_EVENTS_URL` and, when set, passes the caller's Cognito JWT to the AppSync Events **Lambda authorizer** — never a shared API key (threat-model TM-6, m-1628/m-1630). Its delivered frame codec is GraphQL-style (no WebSocket subprotocol; a `connection_init` payload token; a GraphQL `subscription` query; `payload.data.events.events` frames), which does **not** match the current AppSync Events Event API wire protocol (verified against the AWS docs, 2026-12-26); this change corrects the codec in the shared module (D3). The pinned authorizer contract covers only `/users/{userId}/*` (token `sub` == path `userId`) and `/projects/{projectId}` (assigned-customer coverage; PGM union; admins pass) — `transport.ts:8-11`.
- **No AppSync Events Event API, no event→channel bridge and no authorizer Lambda code exist in the repo**, and this change's declared build scope is frontend-only (`apps/*`, `packages/ui-kit`, `packages/api-clients`, `tests/e2e`). The proposal declares "no new AWS resources" and lists event fan-out, a bridge backend and live-channel infrastructure as out of scope; its Assumptions say that where no live endpoint is configured the views fall back to the 30 s projection refresh with the stale banner.
- **IA-1 (validator):** project-management's `refresh_rollup` (`services/project-management/src/project_management/projection.py:508-572`) updates the site/service roll-up when a `ProductOrderStateChangeEvent` is consumed, but emits an outbox event only when the milestone transitions to `achieved`. A Portal live update of a service moving to `inProgress` therefore cannot rely on a project-management event; it needs the `ProductOrderStateChangeEvent` routed to `/projects/{projectId}`.
- **Milestone jeopardy is display-only in this slice** (human decision m-2893): the orchestration→project-management jeopardy seam is unwired (the PM consumer subscribes only to `component=product-ordering` and `component=integration-hub`), the Portal shows what the project-management milestone projection holds, and the demo leg seeds the forward-seam signal as documented in `docs/demo/add-project-management-core.md` step 4. Reconciliation is scheduled in `wire-walking-skeleton-demo` (row 9).
- **Constraints:** AGENTS.md §2 (decided architecture), §5 (tech stack: React 19 + Vite + TanStack Router/Query, shadcn/ui in `packages/ui-kit`, generated openapi-fetch clients, strict TypeScript), §7 (us-east-2 only, no VPC/NAT, Free-plan services, no cross-Region, idle cost near zero, cdk-nag clean, no IAM users), §8 (authn/authz on every API, Cedar fail closed, tokens in memory only, accessibility WCAG 2.2 AA, status never by colour alone, no polling faster than 30 s).
- **Board m-2843 (major, product-analyst, addressed here)** asks how the new Studio channels receive events in dev, or whether the 30 s projection-refresh path is accepted as the demo leg, and requires a per-subscriber authorization decision for the two new Studio channels (`/orders/{orderId}`, `/ops/fallout`) that the delivered authorizer does not cover. This HLD resolves it (D2, D4; ADR-0047) and records the IA-1 fan-out pin.

## Goals / Non-Goals

**Goals:**

- Render the Studio order-operations screen (order selection from the plan projection list or by order identifier; rolled-up order status; plan graph with item states, dependencies, PONR markers, jeopardy and plan generation) and the global fallout queue (confirmed retry/skip/compensate) **only** from the existing event-fed projection reads, through the generated clients.
- Render the Portal project status view (sites with rolled-up status and `services[]`; milestones with due date, state, jeopardy reason and achieved date) **only** from the project-management scoped projections.
- Wire both apps to the config-optional live channel (config-optional transport + shared live module + cache invalidation + redelivery dedupe + live indicator/stale banner + a ≤ 30 s fallback re-read), while explicitly accepting the **no-live-endpoint path as this change's dev/demo leg** and pinning the live-channel interface (channels, fan-out, per-subscriber authorization) for the owning provisioning change.
- Keep every state explicit and accessible: access refused, not found, empty, error (correlation id + retry), loading skeleton; status labels with icons; keyboard-operable confirmation.
- Stay within the existing contracts, roles, data model, UI kit and frontend-only write scope.

**Non-Goals:**

- No backend service, no new read API, no new event, no contract or data-model change, no simulator change, no agent/MCP change.
- No AppSync Events provisioning, no event bridge/fan-out Lambda, no authorizer Lambda in this change; no `infra/**` or `services/**` edit (ownership pinned, ADR-0047).
- No reconciliation of the orchestration jeopardy producer to the project-management consumer; milestone jeopardy stays display-only over the seeded signal (m-2893).
- No full cockpit (`#19`: DLQ viewer/redrive, audit-trail viewer, amendments, cancel/hold) and no full portal build-out (`#20–#23`: portfolio, Gantt, full site matrix, RAID, tasks/appointments, reports, agent chat); no notification bell/list.
- No client-side computation or fabrication of status; no query of durable executions; no polling faster than 30 s; no AppSync API key or secret in the frontend; no `localStorage`/`sessionStorage` tokens.
- No new graph/diagram library: the minimal plan graph is a lightweight dependency list/board, not the React Flow pattern designer or the full ops graph.

## Decisions

- **D1 — The projections are the only data source; the existing TMF operations are read through the generated clients.** Studio queries orchestration: `listProcessFlow` (order list, filterable by `orderId`/`state`), `retrieveProcessFlow` (plan with embedded `job[]`), `listJob` (plan items by plan/order/state), `retrieveOrderStatus` (the `orderStatus` roll-up), `listFalloutTask?state=open` and `actOnFalloutTask`; Portal queries project-management: `getCustomerProject`, `listProjectSite?customerProjectId=`, `listMilestone?customerProjectId=`. Every request carries `Authorization: Bearer <Cognito JWT>` and `X-Correlation-Id`; the fallout command carries `Idempotency-Key` (reusing the delivered auth+correlation fetch wrapper). No hand-written TMF models, no new endpoint, no execution-history call. *Alternatives rejected:* a new combined "order-operations" read endpoint (a contract + backend change outside scope; the reads exist — if a read gap is later found, it is a new change); reading execution state directly (violates OM-ORC-05).
- **D2 — Client-side live wiring now; AppSync Events API, bridge fan-out and authorizer extension are owned by the next change (ADR-0047).** Both apps consume the config-optional transport (`VITE_APPSYNC_EVENTS_URL`), sending the caller's JWT to the AppSync Events Lambda authorizer (never the publish-side API key). With no endpoint configured the app behaves as the spec's no-live-connection case: stale banner from first load, last status kept, projection re-read at most every 30 s (`FALLBACK_POLL_MS` — never faster). **This path is accepted as the dev/demo leg of this change**; the live contract (channels `/orders/{orderId}`, `/ops/fallout`, `/projects/{projectId}`; the event→channel fan-out map; per-subscriber authorization — D4; payload shape; bridge as a plain hub consumer) is pinned here and in ADR-0047 as the normative interface for `wire-walking-skeleton-demo` (row 9) or a dedicated live-channel infrastructure change; the wire codec is corrected to the current AppSync Events Event API protocol in this change (D3), so enabling live later is configuration + provisioning only, with no further frontend code change. *Alternatives rejected:* provisioning AppSync + bridge + authorizer here (contradicts the proposal's declared frontend-only scope and "no new AWS resources"; would need a product-analyst scope correction and a backend/infra build); shipping without any live wiring (the conditional live requirements would never be exercisable and enabling live later would need code); polling faster than 30 s (banned by galaxy-ui).
- **D3 — One shared live-events client module in `packages/ui-kit`, consumed by both apps, with the wire codec corrected to the current AppSync Events Event API.** Extract the Portal's delivered transport/provider/cache-map (plus the `LiveIndicator`/`StaleBanner` affordances) into a shared module in `packages/ui-kit`, keeping the security-critical TM-1 invariant (no AppSync key in frontend; caller JWT to the authorizer) in one tested place; Portal re-exports/consumes it and Studio's new wiring uses the same module. **The delivered `apps/project-portal/src/lib/events/transport.ts` codec is GraphQL-style** (WebSocket with no subprotocol; `connection_init` with `payload.token`; a GraphQL `subscription` query; `payload.data.events.events` frames) **and does not match the current AppSync Events Event API wire protocol** (verified against the AWS docs, 2026-12-26): the Event API uses the WebSocket subprotocols `aws-appsync-event-ws` + `header-<base64url(JSON.stringify({host, Authorization: <token>}))>`, optional `connection_init` (no payload) → `connection_ack{connectionTimeoutMs}` with `ka` keep-alives, `subscribe{type,id,channel,authorization}` → `subscribe_success`/`subscribe_error`, `unsubscribe`, and `data{type,id,event:[jsonString,...]}`; there is no GraphQL query subscription on the Event API, and the authorizer receives the token from the subprotocol / `subscribe` authorization object (as `authorizationToken`), not from a `connection_init` payload. **The codec correction ships in this change** — implemented once in `packages/ui-kit/src/live/transport.ts`, re-exported by the Portal so existing imports resolve, with the one old handshake test rewritten to protocol-conformance assertions (the JWT-to-authorizer and no-API-key assertions kept). `apps/project-portal` and `packages/ui-kit` are inside this change's declared frontend write scope; no contract, spec or infra change is involved. The transport remains injectable (`transportFactory`/`WebSocketCtor`) for unit tests. *Alternatives rejected:* keeping the delivered codec and claiming provisioning-only enablement (the rebuilt SPA would not connect or receive events when AppSync is provisioned); assigning the codec alignment to the provisioning change (ships a known-broken subscription path in this change's artifact and pushes a frontend change into an infra change; the frontend scope already covers it); duplicating the transport in Studio (drift risk on a security-sensitive path); a new package outside the change's declared package scope and AGENTS.md §6 layout.
- **D4 — Per-subscriber authorization contract for the new Studio channels (pinned; implemented by the provisioning change).** The AppSync Events Lambda authorizer verifies the Cognito access token on connect and subscribe (RS256 via JWKS, issuer, audience, expiry, `token_use=access`) and authorizes each channel path, fail closed:
  - `/users/{userId}/*` — token `sub` == path `{userId}` (unchanged delivered rule);
  - `/projects/{projectId}` — assigned-customer coverage (PGM union; admins pass) (unchanged delivered rule);
  - **`/orders/{orderId}` and `/ops/fallout`** — the caller's Cedar **`viewOrchestrationData`** decision, the same authorization the orchestration read APIs enforce (granted to `orderOperations` and `integrationEngineer`; `admin` traverses `adminFullAccess`); a `customerProjectManager` is refused; unknown paths, wildcard subscriptions and malformed segments are denied. The channel is role-gated rather than customer-scoped because orchestration projections carry no customer row key. A policy-service error/outage denies (fail closed). The shared AppSync events API key is publish-side only (bridge Lambda, Secrets Manager, e.g. `galaxy/dev/appsync/events-api-key`), never in a frontend. *Alternatives rejected:* `cognito:groups`-only checks in the authorizer (drifts from the REST Cedar decision and does not fail closed); wildcard namespace grants (cross-order leakage); mirroring only the screen's narrower `orderOperations`/`admin` gate on the channel (would deny an `integrationEngineer` who is already authorized to read the same data via the API — channel access must equal, never exceed, the REST data authorization).
- **D5 — Cache update pattern: the projection re-read is authoritative; events are triggers; redelivery is deduped.** On a live event the client maps the CloudEvents `type` to the affected TanStack Query keys (plan list, plan graph/jobs, order status, open fallout list; portal project/site/milestone keys), dedupes on the event id (bounded seen-id set per open view) and invalidates (optionally patching fields the payload fully covers) so the displayed state comes from the projection. A redelivered event re-reads the same projection and changes nothing; an event of another order/project maps to no open-view key and changes nothing. *Alternatives rejected:* an event-sourced client state (a second read model to drift); mutating cache from event payloads alone (would regress on redelivery/out-of-order).
- **D6 — Fallout actions go through `actOnFalloutTask` behind `ConfirmAction`, with an idempotency key and server-enforced PONR.** The queue shows the open global fallout tasks (order, plan item, step name read from the plan-item projection because `FalloutTask` has no step field, failure reason, attempt count). Retry, skip and compensate are offered after a keyboard-operable confirmation; compensate is offered only for items before the point of no return (derived from the plan item's `ponr`/`pastPONR` in the projection — the server also rejects post-PONR compensate with 409). Each confirmation generates one `Idempotency-Key`; cancel is not offered. A 409 (already resolved/post-PONR) or 403 shows the reason and correlation id and refreshes the queue; the server is the enforcement. *Alternatives rejected:* optimistic local state mutation (projection is the truth); offering compensate from client-side guesswork only (server must and does enforce PONR).
- **D7 — Role gating mirrors the platform: the UI gates, the API enforces.** Studio's order-operations screen and fallout queue render only for callers whose `cognito:groups` include `orderOperations` or `admin` (the legacy `order-operations` spelling normalised as in `apps/studio/src/lib/roles.ts`); any other caller sees access refused with no order/plan/fallout data and no reads issued. A server 403 renders as access refused with the reason and correlation id. The Portal view needs no order-operations access: the caller's assigned-customer scoping and `readProjectData` decision are enforced by the Project Management API (row-filtered); a 403 renders access refused with no project/site/service/milestone data. *Alternatives rejected:* trusting UI role checks alone; adding a client-side customer filter (the API scopes the rows; the UI only displays them).
- **D8 — Minimal presentation from the shared kit; no graph library.** Reuse `StatusBadge` (tone + icon + label, never colour alone), `DataTable`, `ConfirmAction`, `EmptyState`, `ErrorState`, `Skeleton`; add only what the slice needs (a minimal plan-graph presentation — an ordered dependency view with state/jeopardy/PONR badges and generation — and small layout components). The full ops plan graph (React Flow) and the full site × service matrix remain roadmap `#19`/`#21`. *Alternatives rejected:* adding React Flow / AG Grid graph wiring in this slice (over-scoped; a new dependency for a thin slice).
- **D9 — Config and routes (initial; detailed design finalises exact layout).** Studio: new `StudioEnv` fields `VITE_ORCHESTRATION_API_BASE_URL` (orchestration API base; the TMF path `/tmf-api/processFlowManagement/v4` appended by the client factory) and the optional `VITE_APPSYNC_EVENTS_URL`; new routes under `/operations`, e.g. `/operations/orders` (order list + open-by-id), `/operations/orders/$orderId` (plan graph + order status), `/operations/fallout` (global queue). Portal: a status view reachable from the project detail page, e.g. `/projects/$projectId/status`. Route names and component layout are design decisions, not fixed by the specs; the proposal requires the Portal view to be reachable from the project detail page. *Alternatives rejected:* putting the new screens behind a new app (no); embedding into existing reference-data screens (mixes areas).

## Risks / Trade-offs

- **[Dev/demo live delivery is the ≤ 30 s projection refresh until AppSync + bridge + authorizer are provisioned (m-2843)]** → Mitigation: the specs are conditional on event delivery and define this exact no-live-connection behavior; the full live contract (channels, fan-out, authorization) is pinned in this HLD and ADR-0047 (owned by row 9 or a dedicated live-channel change) so enabling live is configuration only; the client wiring and its tests ship in this change; the demo story states the seeded/refresh leg honestly.
- **[Portal site/service live update cannot rely on project-management (IA-1)]** → Mitigation: the pinned fan-out routes `galaxy.product-ordering.ProductOrderStateChangeEvent` (and `CancelProductOrderStateChangeEvent`) to `/projects/{projectId}` with order → project resolved through the project-management read surface pinned in the Events section (a read-only `orderId` filter on `listMilestone`, added by the provisioning change — the published contract has no order filter today and the bridge must not read the `project_order` table); recorded in Decisions, the Events section and ADR-0047. In the no-live leg the ≤ 30 s re-read of `projectSite` converges to the same state.
- **[Delivered live transport codec does not match the AppSync Events Event API (m-3046)]** → Mitigation: the codec is corrected in this change inside the shared module (`packages/ui-kit/src/live/transport.ts`; Portal re-export; the old handshake test rewritten to protocol-conformance assertions). Without it the "enable live later with no frontend code change" claim would fail — a rebuilt SPA would neither connect nor receive events. Nothing else in D2/D4/ADR-0047 changes.
- **[Milestone jeopardy does not arise from a real order walk (SV-1, human option a, m-2893)]** → Mitigation: display-only over the milestone projection; the demo leg seeds the forward-seam signal as the delivered project-management demo does; reconciliation is scheduled in `wire-walking-skeleton-demo` (row 9) and is not part of this change.
- **[Re-delivered or out-of-order events making the display duplicate or regress]** → Mitigation: projection as source of truth (invalidate + re-read), dedupe on event id, events of other orders/projects map to no open-view key; covered by the spec scenarios and tests.
- **[The two apps drift on the live client or the TM-1 invariant]** → Mitigation: one shared module in `packages/ui-kit` with the transport tests moved/extended there; no AppSync key anywhere in frontend source (a test asserts it, as the Portal already does).
- **[The new Studio channels would inherit the wrong authorization model when provisioned]** → Mitigation: D4 pins per-subscriber authorization (Cedar `viewOrchestrationData`, fail closed; unknown/wildcard denied; publish-side key only) — the provisioning change implements it against this contract; the REST read remains the enforcement.
- **[Screen role gate vs API read grant differ (`orderOperations`/`admin` on the screen, `viewOrchestrationData` also covers `integrationEngineer`)]** → Accepted: the UI gate follows the studio spec; the API and channel decisions follow the data authorization. No caller gains data they could not already read; an `integrationEngineer` sees the screen's access-refused state (spec requirement) while the API would allow the read.
- **[Accessibility / colour-only status]** → Mitigation: `StatusBadge` always renders icon + label; keyboard-operable confirmation; axe tests on the new views; WCAG 2.2 AA.
- **[Fallback polling load]** → One re-read per open query per 30 s per view; bounded at showcase scale; never faster than 30 s.
- **[Events carry identifiers, states and redacted failure reasons]** → No secrets/PII in the payloads (contracts: `lastError` redacted, `FalloutTask.payload` redacted); the bridge forwards the envelope; the UI renders text as React text nodes (no `dangerouslySetInnerHTML`).

## Migration Plan

- **No data migration, no DSQL DDL, no contract change, no stack change.** The change is two React apps + the shared UI/client packages + tests.
- **Rollout:** build and deploy the two apps through the existing app deliverable path (static build); the Portal's existing live-events module is refactored into the shared module and its wire codec corrected to the current AppSync Events Event API protocol (one handshake test rewritten to protocol conformance) — no server-side change. Enabling live delivery later requires only provisioning (AppSync Events API, bridge, authorizer) and setting `VITE_APPSYNC_EVENTS_URL` in both apps' build environment to the provisioned AppSync Events WebSocket endpoint, then rebuilding; with it unset the ≤ 30 s fallback applies (the default in dev).
- **Rollback:** revert the app build; nothing server-side, in data or in the event path changed, so rollback has no residual effect.
- **Operational note:** the demo leg is the spec-defined no-live-connection path (stale banner from first load + 30 s projection re-read); the live moment of the roadmap walk-through depends on the provisioning change (row 9 or a dedicated live-channel change) per ADR-0047.

## Open Questions

- Which change owns the live-channel provisioning — `wire-walking-skeleton-demo` (row 9) or a dedicated live-channel infrastructure change — is a roadmap/director scheduling decision. It does not change this change's approach, interface or task breakdown: the pinned contract in Decisions D2/D4 and ADR-0047 is the same either way.

## High-level design

### Component view

Solid = existing; green = new in this change; amber dashed = new but **deferred** (interface pinned here, owned by the provisioning change, ADR-0047).

```mermaid
flowchart LR
    subgraph people [People]
        OPS["Order operations user"]
        PM["Customer project manager"]
    end

    subgraph newui [NEW in this change]
        STUDIO_OPS["Galaxy Studio order-operations screen + fallout queue"]
        PORTAL_STATUS["Project Portal project status view"]
        LIVE_CLIENT["Shared live-events client module ui-kit: transport, provider, cache map"]
    end

    subgraph shells [EXISTING shells and clients]
        STUDIO["Galaxy Studio SPA shell"]
        PORTAL["Project Portal SPA shell"]
        CLIENTS["Generated API clients packages/api-clients"]
    end

    subgraph deferred [NEW deferred - interface pinned, owned by row 9 or live-channel change]
        APP["AppSync Events channels: /orders/{orderId} /ops/fallout /projects/{projectId}"]
        LAUTH["AppSync Events Lambda authorizer: per-subscriber channel authorization"]
        BRIDGE["Live bridge consumer: hub event to channel fan-out"]
    end

    subgraph platform [EXISTING platform components - consumed]
        ORCHAPI["orchestration API: TMF701 processFlow and job, falloutTask, orderStatus"]
        PMAPI["project-management API: customerProject, projectSite, milestone"]
        VP["Verified Permissions: Cedar, fail closed"]
        COG["Cognito: PKCE and JWT"]
        HUB["event hub: EventBridge bus + per-consumer SQS + DLQ"]
        ORCH["orchestration: plan coordinator + plan-item durable executions, producer"]
        PMCOMP["project-management projection consumer, producer"]
        PO["product-ordering, producer"]
        DSQL[("Aurora DSQL: event-fed projections")]
    end

    subgraph ext [EXISTING external systems - simulated, untouched]
        CPQ["CPQ simulator"]
        COSMOS["Cosmos simulator"]
        OSO["OSO simulator"]
    end

    OPS --> STUDIO_OPS
    PM --> PORTAL_STATUS
    STUDIO --> STUDIO_OPS
    PORTAL --> PORTAL_STATUS
    STUDIO_OPS --> CLIENTS
    PORTAL_STATUS --> CLIENTS
    STUDIO_OPS --> LIVE_CLIENT
    PORTAL_STATUS --> LIVE_CLIENT
    LIVE_CLIENT -.->|WebSocket + JWT, when configured| APP
    APP -.->|verify subscription| LAUTH
    CLIENTS -->|HTTPS REST + JWT| ORCHAPI
    CLIENTS -->|HTTPS REST + JWT| PMAPI
    ORCHAPI -->|Cedar decision| VP
    PMAPI -->|Cedar decision| VP
    STUDIO_OPS -->|PKCE sign-in| COG
    PORTAL_STATUS -->|PKCE sign-in| COG
    ORCHAPI --> DSQL
    PMAPI --> DSQL
    ORCH -->|outbox to hub| HUB
    PMCOMP --> HUB
    PO --> HUB
    HUB -.->|delivery queue, when provisioned| BRIDGE
    BRIDGE -.->|publish via API key from Secrets Manager| APP
    CPQ -.-> PO
    COSMOS -.-> ORCH
    OSO -.-> ORCH

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef deferred fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class STUDIO_OPS,PORTAL_STATUS,LIVE_CLIENT new
    class STUDIO,PORTAL,CLIENTS,ORCHAPI,PMAPI,VP,COG,HUB,ORCH,PMCOMP,PO,DSQL,CPQ,COSMOS,OSO existing
    class APP,LAUTH,BRIDGE deferred
```

**Reading the diagram.** The screens never touch Cosmos, OSO, NRM, the plan coordinator or the plan-item durable executions; those produce the projections and events the screens observe. The AppSync channels, the bridge and the authorizer are shown for the pinned live contract only — they are not built in this change.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | Interface / TMF API and resource | Capability |
|---|---|---|---|
| `apps/studio` — order-operations screen + fallout queue (**new screens**) | Order list from the plan projection, open an order by identifier, plan graph (items, dependencies, PONR, states, generation, jeopardy), rolled-up order status, global open fallout queue, confirmed retry/skip/compensate, states (access refused, not found, empty, error, loading), live indicator/stale banner, Studio live wiring | TMF701 `processFlow` (`listProcessFlow`, `retrieveProcessFlow`) and `job` (`listJob`, `retrieveJob`) — `/tmf-api/processFlowManagement/v4`; Galaxy extensions `orderStatus` (`retrieveOrderStatus`), `falloutTask` (`listFalloutTask`, `retrieveFalloutTask`, `actOnFalloutTask`) | `studio` |
| `apps/project-portal` — project status view (**new view**) | Sites with rolled-up status and services (order items) with their status and order reference; milestones with due date, state, jeopardy reason and achieved date; empty/error/access-refused states; live handling on `/projects/{projectId}` | Custom `customerProject` (`getCustomerProject`), `projectSite` (`listProjectSite`, `getProjectSite`, embedded `services[]`), `milestone` (`listMilestone`, `getMilestone`) — `/tmf-api/projectManagement/v5` | `project-portal` |
| `packages/ui-kit` — shared module + components | Shared live-events client (transport, provider, channel/cache map, live indicator, stale banner); reused `StatusBadge`, `DataTable`, `ConfirmAction`, `EmptyState`, `ErrorState`, `Skeleton`; minimal plan-graph presentation | React module consumed by both apps; TMF-agnostic presentation | `studio`, `project-portal` |
| `orchestration` (**existing, consumed**) | Serves all orchestration projections from events only; applies fallout actions idempotently; publishes the `galaxy.orchestration.*` events | TMF701 `processFlow`/`job` + Galaxy `orderStatus`, `falloutTask`, `actOnFalloutTask`; events (AsyncAPI) | `orchestration` |
| `project-management` (**existing, consumed**) | Serves the scoped project/site/milestone projections; emits `galaxy.project-management.*` events (project, milestone) | `customerProject`, `projectSite`, `milestone`; events (AsyncAPI) | `project-management` |
| `product-ordering` (**existing, consumed indirectly**) | Publishes `ProductOrderStateChangeEvent` / `CancelProductOrderStateChangeEvent` (source of the Portal live site/service update via the pinned fan-out) | TMF622 order resources, `galaxy.product-ordering.*` events | `product-ordering` |
| `event-hub` (**existing, consumed**) | Delivers events with the CloudEvents envelope (`correlationid`, `orderid`) to consumers, including (when provisioned) the bridge | TMF688 hub, EventBridge bus, per-consumer SQS + DLQ | `event-hub` |
| `identity-access` + Cognito + Verified Permissions (**existing, consumed**) | PKCE sign-in, JWT verification, Cedar decisions (`viewOrchestrationData`, `orchestrationCommand`, `readProjectData`) | Cognito hosted UI; Verified Permissions policy store; TMF672-shaped roles | `identity-access` |
| AppSync Events + live bridge + Lambda authorizer (**new, deferred — pinned**) | Live channel, event→channel fan-out, per-subscriber channel authorization | AppSync Events channels `/orders/{orderId}`, `/ops/fallout`, `/projects/{projectId}`; hub consumer (SQS + DLQ) | `studio`, `project-portal` |
| Simulated external systems (CPQ, Cosmos, OSO, NRM) | Not touched; existing simulators feed the order and plan events the screens observe | Unchanged contracts | `simulators` |
| Agents / MCP | None in this slice | — | `ai-agents` (no change) |

### Key flows

The plan coordinator and the plan-item durable executions are unchanged; the screens only observe their effects through the projections and the events they publish. The sequence diagrams show both the delivered path and the pinned (deferred) live path.

#### 1. Sync path — Studio opens an order from the projections

```mermaid
sequenceDiagram
    actor OPS as Order-operations user
    participant UI as Galaxy Studio SPA order-operations screen (NEW)
    participant COG as Cognito PKCE
    participant ORCH as orchestration API
    participant VP as Verified Permissions
    participant DB as Orchestration projections DSQL

    OPS->>UI: open /operations/orders
    UI->>UI: gate - orderOperations or admin else access refused with no reads
    UI->>COG: sign in already held in memory, silent renew
    UI->>ORCH: GET /tmf-api/processFlowManagement/v4/processFlow?limit=100
    Note over UI,ORCH: Authorization Bearer JWT, X-Correlation-Id
    ORCH->>VP: IsAuthorized viewOrchestrationData, fail closed
    alt Cedar allow
        VP-->>ORCH: allow
        ORCH->>DB: read plan and order-status projections
        DB-->>ORCH: rows
        ORCH-->>UI: 200 ProcessFlow collection, X-Total-Count, X-Correlation-Id
        UI->>UI: render plan list with state and jeopardy badges
        OPS->>UI: select order po-1
        UI->>ORCH: GET processFlow planId, job by planId, orderStatus by orderId, falloutTask open
        ORCH->>VP: IsAuthorized viewOrchestrationData
        VP-->>ORCH: allow
        ORCH->>DB: read projections only, never execution history
        DB-->>ORCH: plan graph, roll-up, open fallout
        ORCH-->>UI: 200 with dependencies, states, PONR, generation, jeopardy
        UI->>UI: render plan graph and order status, no reload
    else Cedar deny or insufficient role
        VP-->>ORCH: deny
        ORCH-->>UI: 403 TMF Error, reason and correlation id
        UI->>UI: access-refused state, no order, plan or fallout data
    else projection read fails
        ORCH-->>UI: 503 TMF Error, correlation id corr-9
        UI->>UI: error state showing corr-9 and Retry
    end
```

#### 2. Sync path — Portal opens the project status view

```mermaid
sequenceDiagram
    actor PM as Customer project manager
    participant UI as Project Portal SPA status view (NEW)
    participant COG as Cognito PKCE
    participant PMAPI as project-management API
    participant VP as Verified Permissions
    participant DB as Project projections DSQL

    PM->>UI: open /projects/{projectId}/status
    UI->>COG: sign in already held in memory
    UI->>PMAPI: GET /tmf-api/projectManagement/v5/customerProject/{id}
    PMAPI->>VP: IsAuthorized readProjectData, customer-scoped, fail closed
    alt caller assigned to the project customer
        VP-->>PMAPI: allow
        PMAPI->>DB: read project, projectSite, milestone projections
        DB-->>PMAPI: rows
        PMAPI-->>UI: 200 customerProject
        UI->>PMAPI: GET projectSite by customerProjectId and milestone by customerProjectId
        PMAPI-->>UI: 200 sites with services, milestones with dueDate state jeopardy reason
        UI->>UI: render site cards and milestones as label plus icon
    else not assigned or platform refusal
        VP-->>PMAPI: deny
        PMAPI-->>UI: 403 TMF Error, reason and correlation id
        UI->>UI: access-refused message, no project, site, service or milestone data
    else projection read fails
        PMAPI-->>UI: 503 TMF Error, correlation id corr-7
        UI->>UI: error state showing corr-7 and Retry
    end
```

#### 3. Sync command path — fallout retry/skip/compensate with confirmation and idempotency

```mermaid
sequenceDiagram
    actor OPS as Order-operations user
    participant UI as Galaxy Studio SPA fallout queue (NEW)
    participant ORCH as orchestration API
    participant VP as Verified Permissions
    participant DB as Orchestration projection and plan
    participant HUB as event hub outbox to EventBridge

    OPS->>UI: choose retry on fallout task ft-2
    UI->>UI: ConfirmAction dialog, keyboard operable, compensate only before PONR
    OPS->>UI: confirm
    UI->>ORCH: POST /falloutTask/ft-2/actions with action retry
    Note over UI,ORCH: Idempotency-Key key-1, X-Correlation-Id
    ORCH->>VP: IsAuthorized orchestrationCommand, fail closed
    alt allow and task is still open
        VP-->>ORCH: allow
        ORCH->>DB: apply action and write audit record in the same transaction
        DB-->>ORCH: updated task and item
        ORCH->>HUB: outbox plan and item events
        ORCH-->>UI: 200 FalloutTask
        UI->>UI: invalidate fallout queue and plan graph queries, re-read projections
    else same Idempotency-Key resubmitted
        ORCH-->>UI: 200 original result, action applied once
    else task already resolved or post-PONR compensate
        VP-->>ORCH: allow
        ORCH-->>UI: 409 Conflict, reason and correlation id corr-4
        UI->>UI: show reason and corr-4, refresh the queue
    else caller lacks orchestrationCommand
        VP-->>ORCH: deny
        ORCH-->>UI: 403 Forbidden, reason and correlation id corr-5
        UI->>UI: show refusal, item remains in the open queue
    end
```

#### 4. Async path — live fan-out to the Studio channels (pinned; provisioned by the owning change)

```mermaid
sequenceDiagram
    participant UI as Studio SPA this change
    participant AUTH as Lambda authorizer deferred
    participant APP as AppSync Events deferred
    participant ORCH as orchestration producer
    participant HUB as event hub EventBridge and SQS
    participant BRIDGE as live bridge consumer deferred

    UI->>AUTH: connect and subscribe /orders/po-1, /ops/fallout with JWT
    AUTH-->>UI: allow via viewOrchestrationData else subscription refused
    ORCH->>HUB: PlanItemStateChangeEvent for po-1 via outbox
    HUB->>BRIDGE: hub delivery, SQS with DLQ after 5
    BRIDGE->>APP: publish /orders/po-1 and /ops/fallout envelope id type subject data orderid
    APP-->>UI: data frame
    UI->>UI: dedupe on event id, map event to query keys, invalidate
    UI->>ORCH: re-read the projection processFlow job orderStatus
    ORCH-->>UI: updated projection
    UI->>UI: update in place, no page reload

    Note over UI: Dev leg with no endpoint configured - no transport, stale banner from first load, re-read at most every 30 s
```

#### 5. Async path — live fan-out to the Portal project channel (pinned; provisioned by the owning change)

```mermaid
sequenceDiagram
    participant UI as Project Portal SPA this change
    participant AUTH as Lambda authorizer deferred
    participant APP as AppSync Events deferred
    participant PO as product-ordering producer
    participant PM as project-management producer
    participant HUB as event hub
    participant BRIDGE as live bridge deferred

    UI->>AUTH: connect and subscribe /projects/proj-1 with JWT
    AUTH-->>UI: allow via assigned-customer coverage else refused
    PO->>HUB: ProductOrderStateChangeEvent for po-1 inProgress
    HUB->>BRIDGE: hub delivery
    BRIDGE->>BRIDGE: resolve order po-1 to customerProjectId proj-1
    BRIDGE->>APP: publish /projects/proj-1
    APP-->>UI: data frame
    UI->>PM: re-read projectSite and milestone projections
    PM-->>UI: site service now inProgress from the order event
    Note over PM: refresh_rollup emits no event for a site status change unless the milestone is achieved
    PM->>HUB: MilestoneStateChangeEvent jeopardy raised then cleared
    HUB->>BRIDGE: hub delivery, resolve milestone to proj-1
    BRIDGE->>APP: publish /projects/proj-1
    APP-->>UI: data frame
    UI->>UI: milestone jeopardy label and icon appears and clears, no reload

    Note over UI: Dev leg with no endpoint configured - stale banner from first load, re-read at most every 30 s
```

#### 6. Failure path — live connection loss / fallback, projection failure, refusal

```mermaid
sequenceDiagram
    participant USER as Viewer
    participant UI as Studio or Portal SPA
    participant APP as AppSync Events if provisioned
    participant API as projection API

    Note over UI: Case A - live connection lost or never configured
    UI->>APP: reconnect attempt
    APP--xUI: close or error
    UI->>USER: stale banner, last status kept visible
    loop every 30 s, never faster
        UI->>API: re-read the projections
        API-->>UI: latest projection state
        UI->>USER: in-place update, no manual reload
    end
    APP-->>UI: reconnect succeeds
    UI->>USER: live indicator shows again, updates resume

    Note over UI: Case B - projection read fails with 503
    UI->>API: read projection
    API-->>UI: 503 TMF Error, X-Correlation-Id corr-9
    UI->>USER: error state with corr-9 and Retry, no fabricated state
    USER->>UI: Retry
    UI->>API: re-read the projection
    API-->>UI: 200 projection

    Note over UI: Case C - refusal 403 or missing plan 404
    UI->>API: read projection
    API-->>UI: 403 reason corr-3 or 404
    UI->>USER: access refused or not found, no data rendered
```

### Events

**Produced by this change: none** (the UI produces no events; fallout actions are the delivered `actOnFalloutTask` command, whose effects orchestration publishes itself).

**Consumed** (delivered producers; delivery to the screens' channels is the pinned fan-out in §4, provisioned by the owning change; in this change's dev leg the screens converge through the ≤ 30 s projection re-read):

| CloudEvents `type` | Producer | Subject (extensions) | Consumers / channel | Purpose |
|---|---|---|---|---|
| `galaxy.orchestration.OrchestrationPlanCreateEvent` | orchestration | plan id (`orderid`, `correlationid`) | Studio `/orders/{orderId}` | a plan appears for the order; reflect order status |
| `galaxy.orchestration.OrchestrationPlanStateChangeEvent` | orchestration | plan id (`orderid`) | Studio `/orders/{orderId}` | plan state / generation changes |
| `galaxy.orchestration.PlanItemStateChangeEvent` | orchestration | item id (`orderid`) | Studio `/orders/{orderId}` and `/ops/fallout` | item moves pending → running → waiting → completed, skipped, compensating, compensated, cancelled; a fallout task closes |
| `galaxy.orchestration.PlanItemFalloutEvent` | orchestration | item id (`orderid`) | Studio `/orders/{orderId}` and `/ops/fallout` | item fell out; new fallout queue entry with reason and attempts |
| `galaxy.orchestration.PlanJeopardyRaisedEvent` | orchestration | item id (`orderid`) | Studio `/orders/{orderId}` | in-jeopardy label on the item and the order |
| `galaxy.orchestration.PlanJeopardyClearedEvent` | orchestration | item id (`orderid`) | Studio `/orders/{orderId}` | clear the jeopardy label |
| `galaxy.orchestration.PlanMilestoneReachedEvent` | orchestration | item id (`orderid`) | Studio `/orders/{orderId}` | named step milestone reached; refresh the step display |
| `galaxy.product-ordering.ProductOrderStateChangeEvent` | product-ordering | order id (`orderid`) | Portal `/projects/{projectId}` (order resolved to project) | site and service fulfilment status changes live — the IA-1 path; project-management emits no site/service event |
| `galaxy.product-ordering.CancelProductOrderStateChangeEvent` | product-ordering | order id (`orderid`) | Portal `/projects/{projectId}` | cancellation updates the site/service display |
| `galaxy.project-management.MilestoneStateChangeEvent` | project-management | milestone id (`orderid`) | Portal `/projects/{projectId}` | milestone achieved, jeopardy flag or reason changes |
| `galaxy.project-management.CustomerProjectCreateEvent` | project-management | project id | Portal `/projects/{projectId}` | project created; refresh the view |
| `galaxy.project-management.CustomerProjectStateChangeEvent` | project-management | project id | Portal `/projects/{projectId}` | project state change; refresh the view |

Pinned fan-out map (normative for the provisioning change; also in ADR-0047):

| Event type(s) | Channel(s) | Routing key |
|---|---|---|
| all `galaxy.orchestration.*` | `/orders/{orderId}` | CloudEvents `orderid` extension (present on all seven orchestration events) |
| `PlanItemFalloutEvent`, `PlanItemStateChangeEvent` | `/ops/fallout` | global channel; every such event across orders |
| `ProductOrderStateChangeEvent`, `CancelProductOrderStateChangeEvent` | `/projects/{projectId}` | resolve order → customer project through the pinned project-management read surface (below) |
| `CustomerProjectCreateEvent`, `CustomerProjectStateChangeEvent` | `/projects/{projectId}` | envelope `subject` is the project id |
| `MilestoneStateChangeEvent` | `/projects/{projectId}` | resolve the milestone's `customerProjectId` via `getMilestone/{id}` (its `orderid` extension carries the order) |

**Resolution surfaces (pinned; added and owned by the provisioning change, not by this change).** Milestone → project: the milestone id (envelope `subject`) → `getMilestone/{id}` returns `customerProjectId`. **Order → project:** the published project-management contract has no order filter today (`listMilestone` filters `customerProjectId`/`state`/`jeopardy`; `listProjectSite` filters `customerProjectId`; `listCustomerProject` filters `customerExternalId`/`state`), and the link lives in project-management's `project_order` table, which the bridge must not read directly (DSQL rule — never read another component's tables). **Pinned: the provisioning change adds a read-only `orderId` filter to `listMilestone`** (one milestone per order; returns `customerProjectId`) — an additive TMF630 filter on the project-management contract and read path owned by that change, or an equivalent project-management order → project read. The bridge calls it with its service principal; an unresolved event is dropped with a log line and no publish, and the ≤ 30 s projection re-read converges the no-live path. No frontend wiring depends on it.

Channel payload: the CloudEvents envelope `id`, `type`, `subject`, the event body (`data.event`) and the `correlationid`/`orderid` extensions; the frontend's `LiveEvent` gains the envelope id additively. Consumers are idempotent on the event id (AGENTS.md §2.4): the client dedupes on it and re-reads the projection. Existing Portal channel handling for project-management's other events (assignment, task, checklist, document, note) is unchanged.

### Data ownership

| Component | Owns | Read by this change | Notes |
|---|---|---|---|
| `orchestration` | `orchestration_plan`, `plan_item` (job), `orchestration_order_status`, `fallout_task` — event-fed projections; the plan itself | Studio (read via TMF701 + extensions); mutated only by `actOnFalloutTask` | The screens never query durable execution history; projections are the read model (OM-ORC-05) |
| `project-management` | `customer_project`, `project_site` (rolled-up status + `services[]`), `milestone` — event-fed projections | Portal (read via the scoped project-management API) | Read-only from the UI; row-scoped to assigned customers by the API |
| `product-ordering` | `product_order` (TMF622) — upstream of the PM projection | Indirectly, via the project-management projection and the pinned `ProductOrderStateChangeEvent` fan-out | Not called by the UI |
| `event-hub` | bus, delivery queues, DLQs (transient) | Not read by the UI | Carries the events the bridge forwards |
| AppSync Events + bridge (**deferred**) | transient channel messages only — no store | — | Pinned `type`/`subject`/`data` payload; no persistence |
| `identity-access` | Cognito users/groups, Cedar policies, PM→customer assignments | Not read by the UI (token claims only) | Enforces `viewOrchestrationData`, `orchestrationCommand`, `readProjectData` |
| Browsers (Studio, Portal) | **nothing persistent** — derived TanStack Query cache in memory | — | Discarded on reload; refreshed from the projections; tokens in memory only |

No new table, no new data owner, no data migration.

### Integration

| System | Direction / transport | Authentication / authorization | Notes, simulators, test doubles |
|---|---|---|---|
| orchestration API (`/tmf-api/processFlowManagement/v4`) | UI → API, sync HTTPS REST (`openapi-fetch` generated client) | Cognito JWT bearer; Cedar `viewOrchestrationData` (reads) and `orchestrationCommand` (`actOnFalloutTask`), fail closed | Handler-side auth (delivered pattern); `X-Correlation-Id` on every call; `Idempotency-Key` on the fallout action only; the async command queue is not reachable from a browser |
| project-management API (`/tmf-api/projectManagement/v5`) | UI → API, sync HTTPS REST (generated client) | Cognito JWT bearer; Cedar `readProjectData`, customer-scoped | Row-filtered at the API; the UI needs no orchestration access |
| Cognito hosted UI | browser → Cognito, OAuth2 authorization code + PKCE | existing | Tokens kept in memory only, silent renew; `cognito:groups` gates the Studio screen |
| Verified Permissions | API handlers → VP (not the browser) | IAM service role | Fail closed: outage → 503 at the API, deny at the authorizer |
| AppSync Events (**deferred**, **current Event API protocol — codec corrected in this change, D3**) | browser ↔ AppSync Events over WebSocket: subprotocols `aws-appsync-event-ws` + `header-<base64url(JSON.stringify({host, Authorization: <JWT>}))>`; optional `connection_init` → `connection_ack` (5-min timeout) with `ka` keep-alives; `subscribe{id, channel, authorization}` → `subscribe_success`/`subscribe_error`; `unsubscribe`; `data{id, event:[jsonString,...]}`; bridge → AppSync HTTPS publish (`POST /event`) | Lambda authorizer on connect/subscribe receives the token as `authorizationToken` (from the subprotocol / `subscribe` authorization object) and applies the per-channel rules (D4), fail closed; bridge publishes with the AppSync events API key from Secrets Manager | Endpoint from `VITE_APPSYNC_EVENTS_URL` (config-optional); no API key in the frontend; codec implemented once in `packages/ui-kit/src/live/transport.ts` (Portal re-exports it); the shared transport is injectable (`transportFactory` / `WebSocketCtor`) |
| event hub (EventBridge + SQS) | hub delivery to the bridge consumer (**deferred**) | queue policy (EventBridge, in-account, TLS); bridge M2M/secret only for AppSync publish | Plain hub consumer, SQS + DLQ per bridged component; no new hub events |
| Simulators (CPQ, Cosmos, OSO) | unchanged | unchanged | No simulator change or new behavior needed; they already drive the delivered events the screens observe. Demo data comes from seeds/simulators, never hard-coded in components |
| Test doubles | unit tests: injected fake `EventsTransport` (`transportFactory`), fake WebSocket for the handshake; Playwright: seeded projections and (when testing the live path) an injected transport | — | Existing Portal tests keep running against the shared module; an assertion that no AppSync API key appears in frontend source is retained/extended |

### Agents and MCP

**None in this slice.** No operation becomes an MCP tool, no agent is added or changed, and there is no chat panel. The orchestration reads and `actOnFalloutTask` stay behind the human-authenticated, Cedar-authorized REST endpoints (an MCP tool surface for orchestration belongs to the agent-runtime change, roadmap #8/#10; the Portal chat to #23). Nothing here adds an agent, a model-profile dependency or an eval set.

### Security

**Trust boundaries**

| Boundary | Path | Authentication | Authorization | Fail-closed / notes |
|---|---|---|---|---|
| TB1 — Studio browser ↔ orchestration API (public internet) | `GET processFlow`, `job`, `orderStatus`, `falloutTask`; `POST falloutTask/{id}/actions` | Cognito JWT (RS256 JWKS, iss, aud, exp, `token_use=access`), handler-side | Cedar `viewOrchestrationData` (reads) / `orchestrationCommand` (actions) | VP outage → 503; deny → 403 TMF Error; the UI renders the reason and correlation id. `Idempotency-Key` required on actions |
| TB2 — Portal browser ↔ project-management API (public internet) | project, site, milestone reads | Cognito JWT, handler-side | Cedar `readProjectData`, assigned-customer scoped, row-filtered | VP outage → 503; unassigned → 403; no project/site/service/milestone data on refusal |
| TB3 — Browser ↔ AppSync Events WebSocket (**deferred**) | connect + subscribe to `/orders/{orderId}`, `/ops/fallout`, `/projects/{projectId}`, `/users/{userId}/*` | Cognito JWT as the WebSocket subprotocol `Authorization` token on connect and in the `subscribe` authorization object (the authorizer receives it as `authorizationToken`) and verifies it (RS256/JWKS, iss, aud, exp, `token_use=access`) | Per-channel rules (D4): sub == userId; assigned-customer coverage; `/orders/{orderId}` and `/ops/fallout` → Cedar `viewOrchestrationData`; unknown/wildcard paths denied | Missing/invalid/expired token → subscription refused; policy outage → deny; the AppSync events API key is publish-side only (bridge Lambda, Secrets Manager) and never in the frontend |
| TB4 — Hub delivery queues ↔ bridge consumer (**deferred**) | SQS → bridge Lambda | queue policy (EventBridge, in-account, TLS) | bridge role: consume its queues, read the AppSync events key secret, publish to AppSync | no `events:PutEvents`, no `sqs:SendMessage`, no wildcard secret grant |
| TB5 — Build configuration (Vite env) | API base URLs and the optional AppSync WebSocket endpoint | — | — | No secrets or keys in env or source; tokens in memory only (never `localStorage`/`sessionStorage`) |

**AuthN/AuthZ.** Every REST call carries the caller's Cognito access token; every side-effecting action is a Cedar-authorized command (`orchestrationCommand`, fail closed); every read is Cedar-authorized (`viewOrchestrationData`, `readProjectData`). The Studio screen renders only for `orderOperations` or `admin` (the API remains the enforcement); the Portal view is scoped to assigned customers by the API and needs no orchestration access. Channel subscriptions are authorized per subscriber by the authorizer contract in D4. The UI is never the only enforcement.

**Secrets.** None are introduced or read by the frontend. The AppSync Events API key (when the channel is provisioned) lives in Secrets Manager and is read only by the bridge Lambda; the frontend only ever presents the caller's JWT. No secret in source, build env, logs or events.

**Data classification.** Order, plan, fallout and project/site/milestone status metadata (ids, states, step names, dates, jeopardy reasons, redacted failure reasons) — Internal/Confidential customer project data. Event payloads carry no secrets or PII (`lastError` and `FalloutTask.payload` are redacted per contract). Render all server/event text as React text nodes (no `dangerouslySetInnerHTML`). Correlation ids appear in error states only, as the delivered pattern.

**Input validation.** The open-by-order-identifier input is trimmed and validated as a single identifier/UUID path segment against the API; no client-side trust; all other data is rendered from validated projections. No SQL or command construction in the browser.

**Audit.** Fallout actions are audited by orchestration (acting operator from the token, correlation id) in the same transaction; the UI writes no audit record. No security-relevant operation is introduced by the UI.

### NFRs

| Requirement | Target | How met / note |
|---|---|---|
| Order status query latency (OM-NFR-11) | p95 ≤ 500 ms | Delivered orchestration read; no added hop |
| PM list / dashboard view latency (OM-NFR-12) | p95 ≤ 3 s (up to 25,000 sites) | Paged TMF630 reads (`limit`, `X-Total-Count`); this slice is one project's sites; showcase scale well below the ceiling |
| Drill-down navigation (OM-NFR-13) | p95 ≤ 2 s | Plan graph from the plan projection; project status from the scoped projections |
| Event propagation (OM-NFR-14, proposed) | p95 ≤ 30 s to the read model; "within a few seconds" on the live channel is the unvalidated target | The guaranteed convergence bound on every screen is the ≤ 30 s projection re-read; the live overlay (pinned) delivers in seconds when provisioned |
| Availability / degradation | Follows the delivered APIs (99.9% target OM-NFR-21) | Graceful degradation: stale banner, last status kept, ≤ 30 s re-read; no UI-caused outage; reconnect restores the live indicator |
| Expected showcase volumes | 1–3 concurrent orders, ~10–50 plan items per plan, a handful of sites/milestones per project, 1–2 concurrent viewers | Plan list `limit` 100; fallout queue `limit` 100; no virtualization needed at this scale |
| Polling load | One re-read per open query per 30 s per view | `FALLBACK_POLL_MS` reused — never faster than 30 s (galaxy-ui) |
| Accessibility | WCAG 2.2 AA (OM-NFR-61 / galaxy-ui) | Status as label + icon (never colour alone), keyboard-operable confirmation and navigation, focus management, axe tests on the new views |
| **Idle cost** | **Near zero** | **This change adds no AWS resource → idle cost $0.** The deferred live-channel provisioning (AppSync Events Event API, a bridge Lambda + SQS queues + a Lambda authorizer) is usage-billed and scale-to-zero (AppSync Events: connection minutes + messages while connected; Lambda/SQS: per request) — **no service with an hourly charge** is introduced; no VPC-bound service. The provisioning change owns its CDK/cost note and cdk-nag |

### AWS fit (AGENTS.md §7)

- **Region:** every resource this change touches is in `us-east-2` (orchestration API, project-management API, Cognito, Verified Permissions; the deferred AppSync Events API would be `us-east-2`). No `us-east-1` resource is needed (no CloudFront/ACM/WAF in this change). No cross-Region feature.
- **No VPC / NAT:** the UIs are browser clients. The deferred bridge Lambda and authorizer need no VPC (Lambda + SQS + Secrets Manager + AppSync over public AWS endpoints). No VPC-bound service (no ElastiCache).
- **Free-plan services:** no banned service is used (no MSK, Kinesis, Amazon MQ, Neptune, MemoryDB). AppSync Events is usage-billed and Free-plan-available (recorded by `add-notification-service`). No VPN/Direct Connect/Transit Gateway/IAM Identity Center.
- **Banned features:** no Lambda@Edge, no StackSets, no cross-Region replication/multi-Region keys/Route 53 latency-geo-failover/cross-Region Bedrock inference, no IAM users (service/execution roles only).
- **Cost:** scale-to-zero; this change adds no resource (idle $0); the deferred AppSync Events API + bridge + authorizer are usage-billed with no hourly charge — no ADR for an hourly charge is needed (ADR-0047 records the ownership/interface decision).
- **Tagging:** no new resources here, so existing tags are unchanged; the provisioning change must tag `project=galaxy`, `env=<env>`, `component=<component>` on its resources and keep `cdk-nag` clean.
- **Stack fit:** React 19 + Vite + TanStack Router/Query + shadcn/Radix/Tailwind (`packages/ui-kit`), generated `openapi-fetch` clients, TypeScript strict, no `any` (AGENTS.md §5); the deferred bridge/authorizer are Python 3.13 Lambdas with Powertools per the delivered pattern.

### For detailed design

The technical designer must answer:

1. **Routes, screens and states.** Final route paths and layout for the Studio order-operations screen (order list, open-by-id, `/orders/$orderId` plan graph + status) and fallout queue, and the Portal status view (link from `/projects/$projectId`); `data-testid` conventions for the new surfaces and every state (loading, empty, not-found, error, access refused, live indicator, stale banner); the minimal plan-graph presentation (item list/board, `dependsOn` chips, PONR marker, state/jeopardy badges, generation, pattern version).
2. **Shared live-events module.** The extraction into `packages/ui-kit` (file layout, `@tanstack/react-query` dependency/peer, transport, provider, `LiveIndicator`/`StaleBanner`), the additive `LiveEvent` extension (envelope id, `correlationid`/`orderid`), the channel-path construction for `/orders/{orderId}`, `/ops/fallout`, `/projects/{projectId}`, and the channel → TanStack Query key invalidation/patch map for the new event types; the redelivery dedupe (bounded seen-id set); reconnect/backoff and connection-state transitions; keep the Portal tests green and extend the no-API-key assertion to Studio.
3. **Studio configuration and clients.** `StudioEnv` additions (`VITE_ORCHESTRATION_API_BASE_URL`, optional `VITE_APPSYNC_EVENTS_URL`), the orchestration client in `createGalaxyStudioClients` with the `/tmf-api/processFlowManagement/v4` base path, the `clients.tsx` wiring, and the Studio `AppProviders`/`SessionGate` changes (LiveEventsProvider, live indicator, stale banner).
4. **Queries, cache keys and fallback.** The hooks for `listProcessFlow`, `retrieveProcessFlow`/`listJob`, `retrieveOrderStatus`, `listFalloutTask?state=open`, and for the Portal `listProjectSite`/`listMilestone`; query keys; `refetchInterval: FALLBACK_POLL_MS`; the invalidation map; pagination (`limit`) and the empty/not-found logic; how "within a few seconds" is exercised in unit tests with the fake transport.
5. **Fallout actions.** The PONR source for offering compensate (`Job.pastPONR`/`ponr` from the plan-item projection), the confirmation copy and `data-testid`s, `Idempotency-Key` generation per confirmation, the step-name lookup from the plan-item projection, and the handling of 409/403/404 with queue refresh.
6. **Portal status view.** Hooks over the scoped projections, the site-with-services presentation and milestone list (label + icon, jeopardy reason, achieved date), the empty/error/refused states, and the accessibility checks (axe) for both new views.
7. **Pinned live-channel contract detail (for the owning provisioning change).** The bridge's hub registrations (per bridged producer component, SQS + DLQ), its event→channel routing algorithm and resolution calls (order → project via the pinned read-only `orderId` filter on `listMilestone`; milestone → project via `getMilestone/{id}`), the AppSync Events channel namespaces and the publish-side API key secret path (`galaxy/dev/appsync/events-api-key`), and the Lambda authorizer extension for `/orders/{orderId}` and `/ops/fallout` (JWT verification reused from the platform on the Event API's `authorizationToken`, the Cedar `viewOrchestrationData` call, cache TTL, fail-closed behavior, IAM/env of its stack). The frontend wiring matches this contract — the wire codec correction (D3) already ships in this change.
8. **Error and correlation model.** How `ApiError`/`ErrorState` surfaces the TMF `reason` and `X-Correlation-Id` for 403, 404, 409, 503 across the new reads and actions; the 403-as-access-refused rule on the Studio screen.
9. **Test coverage and traceability.** The unit/component/axe/Playwright tests per spec scenario (including redelivery, other-order/project isolation, no-endpoint stale banner, lost connection, accumulated counts, PONR offer, idempotent resubmission), the fake transport/seed fixtures, and the scenario → test mapping for `factory/test-report.md`.

## Detailed design

**Scope.** Frontend-only, as the HLD fixes it: new screens and a shared UI/live module in `apps/studio`, `apps/project-portal` and `packages/ui-kit`, plus unit/component/axe tests there and gated Playwright specs in `tests/e2e/`. No `contracts/**`, `services/**`, `infra/**`, `packages/api-clients/**`, simulator or agent file changes. Every read comes from the existing event-fed projections through the generated clients; the only mutation is the existing `actOnFalloutTask` command. The dev/demo leg stays the spec-defined no-live-connection path (stale banner from first load + projection re-read at most every 30 s).

**Key LLD choices** (the HLD's D1–D9 stand; these pin the details the build needs):

- **LLD-D1 — the shared transport speaks the current AppSync Events Event API WebSocket protocol.** The delivered `apps/project-portal/src/lib/events/transport.ts` frames are a GraphQL-style `connection_init` payload + `subscribe` query + `payload.data.events.events` envelope, which does not match the current AWS AppSync Events Event API wire protocol (verified against the AWS docs on 2026-12-26; details in Integration). The shared transport in `packages/ui-kit/src/live/` implements the real protocol (WebSocket subprotocol auth header, `connection_init` → `connection_ack`, `subscribe{id, channel, authorization}` → `subscribe_success`, `data{event:[json]}`); the Portal re-exports the module and its one old handshake test is rewritten to protocol-conformance tests. All other HLD invariants (JWT to the Lambda authorizer, never an API key in the frontend, config-optional, fallback leg) stand. HLD D2/D3, the HLD Integration row and ADR-0047 are amended to match (2026-12-26, m-3046).
- **LLD-D2 — one generic live provider in `packages/ui-kit`, two thin app wrappers.** The generic provider owns connect/reconnect/backoff, keep-alive watchdog, the per-session bounded seen-id set and subscription re-registration; it calls an app-supplied `onEvent(event, {paths})`. The Portal wrapper keeps its delivered external API (`LiveEventsProvider`, `useLiveEvents`, `subscribeProject`) and test imports green; Studio gets a sibling wrapper (`subscribeOrder`, `subscribeFallout`). Per-app cache maps stay in the apps.
- **LLD-D3 — the projection re-read is authoritative; events only invalidate.** Event mapping resolves keys from the event's own identifiers (`orderId` extension, `planItem.planId`, `subject`), never from a wildcard prefix across orders/projects, so an event of another order/project invalidates no key of the open view. Dedupe on `event.id` happens in the provider (bounded FIFO, 500 ids, per session) before mapping. Every new query carries `refetchInterval: FALLBACK_POLL_MS` (30 000 ms, never faster). The Studio plan list carries no live subscription (the pinned channel set has no unscoped plan-list channel) and converges on the 30 s poll.
- **LLD-D4 — an order detail view resolves its plan from the projections and includes its own open-fallout panel.** `listProcessFlow?orderId=` + `retrieveOrderStatus/{orderId}` resolve the plan (`orderStatus.planId`, else the first plan; a selector appears only when the order has more than one plan). `retrieveProcessFlow/{planId}` supplies the graph (`job[]`). The order page renders an order-scoped fallout panel over `listFalloutTask?state=open&orderId=`, so the spec's "fallout queue open and po-1's plan graph open" live scenario is exercised on one screen; `/operations/fallout` renders the same component globally.
- **LLD-D5 — fallout actions are confirmed, keyed and refreshed.** One `Idempotency-Key` per confirmation dialog instance, sent with `POST /falloutTask/{id}/actions`; compensate is offered only when the plan-item projection says `pastPONR === false` (fail closed: hidden when the job is missing or `pastPONR` is not explicitly false); a 409/403/404/5xx renders a reason + correlation-id banner, closes the dialog, and invalidates the queue/order/plan keys so the projection re-read is shown.
- **LLD-D6 — the Portal status view is a new route hung off project detail.** `/projects/$projectId/status`, linked from `/projects/$projectId`; no extra role gate beyond sign-in (the API's `readProjectData` row scoping is the enforcement); sites/milestones are read only after the project read succeeds so an unassigned caller triggers no downstream reads and sees only the access-refused state.
- **LLD-D7 — test hooks are pinned per screen and state** (tables below) so unit tests and Playwright agree; every spec scenario maps to a named test in Test design hooks.
- **LLD-D8 — `subscribe_error` is subscription-scoped, never a connection failure (resolves m-3250).** A `subscribe_error` refuses only the affected subscription: the transport removes that subscription id (its `data` frames are ignored), keeps the socket open, leaves `connectionState` `connected` and does not call `onStateChange`; other channels keep receiving; no reconnect is scheduled and no backoff attempt is reset. The refused channel is not retried while the socket stays open (the view keeps its last status and converges on the ≤ 30 s fallback poll); it is retried once on the next connection established after a genuine connection loss (the provider re-registers active subscriptions) or in a new session. The indicator and stale banner keep reflecting connection state and do not flap; a refused subscription is not a connection loss and shows no stale banner (if access is denied, the REST read returns 403 and the access-refused state already covers the screen). Only connection-level failures (`close`, `error`, keep-alive/acknowledgement timeout, `broadcast_error`, `connection_error`) trigger `disconnected` + reconnect. With a refusal no longer producing a connect/disconnect cycle, resetting the backoff attempt counter on each successful connect cannot produce a tight loop: a connect-level refusal never reaches `connected` and keeps escalating to the 30 s cap. *Alternatives rejected:* keeping `subscribe_error` as a disconnect (a permanently refused channel loops ~1 s and resets backoff every cycle, dropping healthy channels and calling the authorizer each time); resetting backoff only after a stability window (addresses the symptom, not the cause: a refused single channel should not drop the whole session).

#### HLD "For detailed design" question → answer

| HLD question | Answered in |
|---|---|
| 1. Routes, screens and states; `data-testid`s; minimal plan graph | UI › Routes and screens; UI › Minimal plan-graph presentation; UI › States and `data-testid` conventions |
| 2. Shared live-events module | UI › Shared live-events module; Integration › AppSync Events live channel |
| 3. Studio configuration and clients | Configuration; UI › Studio client wiring |
| 4. Queries, cache keys and fallback | UI › Queries, cache keys and fallback |
| 5. Fallout actions | UI › Fallout actions |
| 6. Portal status view | UI › Project Portal status view; UI › Accessibility |
| 7. Pinned live-channel contract detail | Integration › AppSync Events live channel (pinned contract); Security and IAM |
| 8. Error and correlation model | Error model |
| 9. Test coverage and traceability | Test design hooks |

### Contracts

**No contract changes.** `contracts/**` is untouched; no OpenAPI/AsyncAPI version is bumped, no operation, field, status code or header is added or changed, and no codegen is run. The proposal's "Contracts: no changes" holds. Existence and conformance checks:

- `npx --yes @redocly/cli lint contracts/openapi/orchestration.yaml contracts/openapi/project-management.yaml` → both valid, 0 errors, 2 pre-existing warnings in `project-management.yaml` (`operation-2xx-response` on `projectAcceptance` delete/patch — unrelated to this change, not touched).
- `npx openspec validate add-vertical-slice-ui --strict` → valid.

Consumed unchanged (every operation and field below exists in the published contract and matches the design):

| Contract (version) | Operations used | Fields relied on |
|---|---|---|
| `contracts/openapi/orchestration.yaml` (OpenAPI 3.1, **1.1.0**), base `/tmf-api/processFlowManagement/v4` | `listProcessFlow` (`GET /processFlow?orderId=&state=&limit=`), `retrieveProcessFlow` (`GET /processFlow/{id}`), `listJob` (`GET /job?planId=&orderId=&state=&limit=`), `listFalloutTask` (`GET /falloutTask?state=&orderId=&limit=`), `actOnFalloutTask` (`POST /falloutTask/{id}/actions`), `retrieveOrderStatus` (`GET /orderStatus/{orderId}`) | `ProcessFlow{id, productOrderId, serviceOrderId, state, generation, jeopardy, processFlowSpecification, job[]}`; `Job{id, processFlowId, stepId, stepName, state, dependsOn[], ponr, pastPONR, jeopardy, patternId, patternVersion, attempt}`; `FalloutTask{id, state, planId, itemId, productOrderId, failureReason, failureCode, attempts, lastAction}`; `OrderStatus{productOrderId, planId, state, jeopardy, itemsTotal, itemsCompleted, itemsRunning, itemsPending, itemsFailed, lastSignal}`; `FalloutAction{action}: action in {retry, skip, compensate}`, `comment` optional; `Error{code, reason, message, status}`, `X-Correlation-Id`, `Idempotency-Key` |
| `contracts/openapi/project-management.yaml` (OpenAPI 3.1, **1.4.0**), base `/tmf-api/projectManagement/v5` | `getCustomerProject` (`GET customerProject/{id}`), `listProjectSite` (`GET projectSite?customerProjectId=&limit=`), `listMilestone` (`GET milestone?customerProjectId=&limit=`) | `CustomerProject{id, name, customerExternalId, state, lastUpdated}`; `ProjectSite{id, customerProjectId, siteCode, siteName, rolledUpStatus, services[]{orderItemId, orderId, name, fulfillmentStatus}, lastUpdated}`; `Milestone{id, customerProjectId, orderId, name, dueDate, state, jeopardy, jeopardyReason, achievedDate}` |
| `contracts/openapi/identity-access.yaml` (**1.1.0**) | none called by the new screens | roles arrive in the Cognito token's `cognito:groups` |
| `contracts/asyncapi/orchestration.yaml` (3.0.0, **1.0.0**) | seven consumed event types | CloudEvents envelope `id`, `type`, `subject`, `correlationid`, `orderid`, `data.eventId`; bodies for plan create/state change, item state change, fallout, jeopardy raised/cleared, milestone reached |
| `contracts/asyncapi/project-management.yaml` (3.0.0, **1.2.0**) | `MilestoneStateChangeEvent`, `CustomerProjectCreateEvent`, `CustomerProjectStateChangeEvent` | envelope + `data.event.milestone{id, state, jeopardy, jeopardyReason, achievedDate}` / `data.event.customerProject{id, ...}` |
| `contracts/asyncapi/product-ordering.yaml` (3.0.0, **1.0.0**) | `ProductOrderStateChangeEvent`, `CancelProductOrderStateChangeEvent` (consumed by the deferred bridge, not by the Portal directly) | envelope `orderid`/`subject`, `data.event.productOrder{id, state}` |
| `contracts/asyncapi/event-hub.yaml` | platform CloudEvents 1.0 envelope (referenced, not redefined) | envelope + hub transport invariants |

Versioning notes: none. All consumed paths, parameters, schemas and headers already exist in the generated clients in `packages/api-clients/src/generated/{orchestration,project-management}.ts`; `packages/api-clients` is not regenerated.

### Data model

**No DDL, no migration, no new table, key, index or projection.** No `services/**/migrations/**` file is added, no DSQL DDL is written, no DynamoDB table is added or changed, no S3 object or event archive is touched, and no outbox change is needed. The screens read only the existing event-fed projections:

| Existing projection (unchanged) | Served by | Read by | Written by |
|---|---|---|---|
| `orchestration_plan`, `plan_item`, `orchestration_order_status`, `fallout_task` | `orchestration` API (`processFlow`, `job`, `orderStatus`, `falloutTask`) | Studio screens (read-only) | only the existing `actOnFalloutTask` handler (unchanged) |
| `customer_project`, `project_site`, `milestone` | `project-management` API (`customerProject`, `projectSite`, `milestone`) | Portal status view (read-only) | no UI path |
| `project_order`, `project_order_site`, `project_order_item` | `project-management` (internal) | not read by the UI | unchanged; the deferred bridge resolution depends on the `project_order(order_id)` unique key (see Integration) |

- **Keys and indexes:** unchanged; nothing new is filtered or sorted by the UI that the APIs do not already serve. Lists are requested with the contract `limit` (orchestration max 100; project-management max 1000; the design uses 100 for both) and the projection order is preserved.
- **Concurrency and consistency:** the UI opens no transaction, so there is **no OCC hot spot, no serialization-conflict retry and no consistency strategy to add**. Consistency is the projection's: each rendered value is the last projection response; on a live event the query is invalidated and re-read (never patched from event payloads except where the map chooses not to patch at all — this change patches no new cache fields). The browser's TanStack Query cache is derived, in-memory only, discarded on reload, and never persisted to `localStorage`/`sessionStorage`.
- **No execution reads:** no screen reads durable execution history, execution state or the plan tables directly (OM-ORC-05); every value comes from the six projection read operations above.
- **Status vocabulary rendered (verbatim from projections; never computed):** plan `active | hold | completed | partial | failed | cancelling | cancelled`; job `pending | running | waiting | completed | failed | fallout | skipped | compensating | compensated | cancelled | rolled_over`; milestone `pending | achieved`; order-status roll-up `state`, `jeopardy` and `itemsTotal/itemsCompleted/itemsRunning/itemsPending/itemsFailed` exactly as returned; site `rolledUpStatus` and `services[].fulfillmentStatus` exactly as returned. Unknown/omitted status strings render with the raw label and the `pending` tone (never fabricated).
- **Idempotency storage:** existing platform idempotency record (Foundation DynamoDB table) keyed on principal + `Idempotency-Key`, owned by `orchestration`, unchanged. The UI supplies a fresh key per confirmation (see UI › Fallout actions).
- **DynamoDB / callback correlation / outbox:** not touched by this change; no new TTL row.

### Workflows and jobs

**None.** No durable function, named step, callback, wait, wait-for-condition, timer, compensation, PONR rule, rollover guard, coordinator transition, EventBridge Scheduler rule or saga is added or changed; no `services/**` or `infra/**` code is in scope. The delivered plan-item durable execution and the plan coordinator keep running unchanged, and the 1-year rollover guard and jeopardy timers remain server-side.

For reference, the unchanged platform path the screens observe:

- **Fallout action (sync command):** `POST /falloutTask/{id}/actions` with `Idempotency-Key` → orchestration's existing handler applies the action, writes the audit record and the outbox rows in one transaction; the coordinator/execution publishes plan-item events through the outbox; the UI re-reads the projections on the response and again when the event arrives. A resubmission with the same key returns the original 200 and restarts nothing.
- **Plan-item states:** `pending → running → waiting → completed`, side branches `fallout` (→ `running` on retry, `skipped`, `compensating → compensated`, `cancelled`) and `rolled_over`; the graph renders the projected state and does not simulate transitions.
- **Client-side connection lifecycle (not a durable workflow; detailed in UI › Shared live-events module):** `disconnected → connecting → connected → (lost) disconnected → connecting (backoff) → connected`; the ≤ 30 s projection poll runs in parallel whenever the view is mounted.

### Handlers

**No Lambda handler is added, modified or removed** (no `services/**` or `infra/**` change). The API handlers the screens call are the delivered ones; their triggers, inputs, outputs, authorization, idempotency and emitted events are unchanged. The browser-side entry points this change adds and the operations they issue:

| Entry point (new) | Trigger | Inputs | Operation(s) issued | API authorization | Idempotency / correlation | Events |
|---|---|---|---|---|---|---|
| `/operations/orders` — `OrdersScreen` | route mount after role gate passes | none | `listProcessFlow{limit:100}` | Cedar `viewOrchestrationData`, fail closed | `X-Correlation-Id` (generated per request) | none emitted; no live subscription (30 s poll) |
| `/operations/orders/$orderId` — `OrderDetailScreen` | route mount with order id | path `orderId` (product order id; validated) | `listProcessFlow{orderId, limit:10}`, `retrieveOrderStatus/{orderId}`, `retrieveProcessFlow/{planId}`, `listFalloutTask{state:open, orderId, limit:100}` | Cedar `viewOrchestrationData`, fail closed | `X-Correlation-Id` per request | none emitted; subscribes `/orders/{orderId}` |
| `/operations/fallout` — `FalloutQueueScreen` | route mount after role gate passes | none | `listFalloutTask{state:open, limit:100}`; `listJob{planId, limit:100}` per distinct plan of the open tasks (step name + PONR lookup) | Cedar `viewOrchestrationData`, fail closed | `X-Correlation-Id` per request | none emitted; subscribes `/ops/fallout` |
| Fallout action confirmation (global queue or order-scoped panel) | operator confirms in `ConfirmAction` | `taskId`, `action in {retry, skip, compensate}`, `Idempotency-Key` created when the dialog opens | `POST /falloutTask/{taskId}/actions` body `{action}` | Cedar `orchestrationCommand`, fail closed | `Idempotency-Key` required (one per confirmation); `X-Correlation-Id` | orchestration's existing plan/item events (unchanged) |
| `/projects/$projectId/status` — `ProjectStatusView` | route mount with project id (linked from project detail) | path `projectId` | `getCustomerProject/{id}`; only after it succeeds: `listProjectSite{customerProjectId, limit:100}`, `listMilestone{customerProjectId, limit:100}` | Cedar `readProjectData`, assigned-customer row scoping (API-side); no orchestration role needed | `X-Correlation-Id` per request | none emitted; subscribes `/projects/{projectId}` |

Rules applied by every new hook: the existing openapi-fetch auth wrapper adds `Authorization: Bearer <in-memory access token>` and a generated `X-Correlation-Id` on every request and throws `ApiError` (TMF `Error` + response `X-Correlation-Id`) for any non-2xx; new hooks rethrow `ApiError` unchanged so the views can read `status`, `reason` and `correlationId`. Only the Studio hooks `useOrderStatus` (`retrieveOrderStatus`) and `useOrderPlan` (`retrieveProcessFlow`) treat `404` as an absent projection value (`data: null`) rather than an error (the Studio not-found logic in UI › Queries reads those nulls). The Portal `useProject` (`getCustomerProject`) **rethrows the `ApiError` unchanged, including `404`** — it does not map `404` to `null` — so `project.isSuccess` stays `false` for an unknown project (site/milestone queries remain disabled: no downstream reads on an unknown project) and the view renders `project-not-found` from `project.error instanceof ApiError && project.error.status === 404`. No Lambda handler, Powertools middleware, route table or handler-side validation changes.

### Integration

**No new connector, adapter, mapping, system registration or simulator.** The screens use the delivered generated `openapi-fetch` clients from `@galaxy/api-clients`: `createOrchestrationClient` (Studio joins its base URL with `/tmf-api/processFlowManagement/v4` through the existing `joinUrl`) and `createProjectManagementClient` (Portal keeps its existing base URL and `/tmf-api/projectManagement/v5` path prefix). No JSONata mapping is involved — the projections are TMF-shaped and rendered directly. No simulator changes; demo/test data comes from the delivered CPQ/Cosmos/OSO simulators and seed APIs, never hard-coded in components.

| Edge | Direction | Transport | Auth | Limits / notes |
|---|---|---|---|---|
| Studio ↔ orchestration API | browser → HTTPS REST | generated client + existing `authFetch` | Cognito access token (Bearer); Cedar `viewOrchestrationData` / `orchestrationCommand` | `limit` ≤ 100 (contract max); `X-Correlation-Id` every request; `Idempotency-Key` on the action only |
| Portal ↔ project-management API | browser → HTTPS REST | generated client + existing `authFetch` | Cognito access token; Cedar `readProjectData`, row-scoped | `limit` 100; site/milestone reads are enabled only after the project read succeeds |
| Browser ↔ AppSync Events (**deferred provisioning**) | WebSocket subscribe + bridge HTTPS publish | shared transport in `packages/ui-kit/src/live/` | caller JWT to the AppSync Events Lambda authorizer on connect/subscribe; publish-side key in the bridge only | config-optional `VITE_APPSYNC_EVENTS_URL`; no endpoint ⇒ no socket, stale banner from first load, ≤ 30 s poll |
| Browser ↔ Cognito hosted UI | OAuth2 authorization code + PKCE | existing | existing | tokens in memory only, silent renew |
| Event hub → bridge (**deferred**) | per-consumer SQS + DLQ | hub registration (existing pattern) | queue policy (EventBridge, in-account, TLS) | no durable execution; no new hub events |
| Simulators (CPQ, Cosmos, OSO) | unchanged | unchanged | unchanged | no simulator change or new scenario |

#### AppSync Events live channel (pinned; owned by `wire-walking-skeleton-demo` row 9 or a dedicated live-channel change)

The HLD/ADR-0047 contract stands for channels, fan-out and per-subscriber authorization. This LLD adds the wire-level and resolution detail the provisioning change needs, and the one correction the frontend build applies (LLD-D1).

**Wire protocol (LLD-D1 — correction to HLD D3 / ADR-0047; current AWS AppSync Events docs verified 2026-12-26).** The delivered `transport.ts` sends `connection_init` with `payload.token`, a GraphQL `subscribe` query and expects `payload.data.events.events`. The AppSync Events Event API WebSocket protocol is:

- Endpoint: the real-time URL `wss://<api>.appsync-realtime-api.<region>.amazonaws.com/event/realtime` (custom domain: `wss://<domain>/event/realtime`). The `host` used for authorization is the **HTTP** host (`<api>.appsync-api.<region>.amazonaws.com`, or the custom domain), derived from the real-time URL by replacing `appsync-realtime-api` with `appsync-api`; only `wss://` URLs are accepted.
- Connect: `new WebSocket(url, ['aws-appsync-event-ws', 'header-' + base64url(JSON.stringify({ host, Authorization: <access token> }))])` (AWS_LAMBDA mode). No socket is opened without a token; **no API key is ever sent from a browser**.
- On `open`, send optional `{ "type": "connection_init" }`; wait for `{ "type": "connection_ack", "connectionTimeoutMs": 300000 }`; treat `ka` frames as keep-alive (close the socket if no `ka` arrives within `connectionTimeoutMs`; the server sends one every 60 s).
- Subscribe (one frame per channel): `{ "type": "subscribe", "id": <unique 1..128 chars of [a-zA-Z0-9-_+]>, "channel": "/orders/po-1", "authorization": { "host": <http host>, "Authorization": <access token> } }`; wait for `subscribe_success`. A `subscribe_error {id, errors}` is **subscription-scoped, not a connection failure (LLD-D8):** the transport removes only that subscription id (no `data` frame for it is delivered), treats the channel as having no events, and leaves the socket open — `connectionState` stays `connected`, `onStateChange` is not called, other channels keep receiving, and no reconnect/backoff is triggered. The refused channel is not retried while the socket stays open; the view keeps its last status and converges on the ≤ 30 s fallback poll. A channel is retried once on the next connection established after a genuine connection loss (the provider re-registers active subscriptions) or in a new session. A `subscribe_error` for an unknown/missing id is ignored without touching the connection.
- `data` frames: `{ "type": "data", "id": <subscription id>, "event": [ "<json string>", ... ] }`; each item parses to the CloudEvents envelope `{id, type, subject, correlationid, orderid, data:{eventId, eventTime, eventType, correlationId, event:{...}}}` and is mapped to `LiveEvent{id, type, subject, data: envelope.data.event, correlationId: envelope.correlationid, orderId: envelope.orderid}`.
- `unsubscribe {type, id}` on unsubscribe; `disconnect()` unsubscribes then closes. Only connection-level failures — `close`, `error`, keep-alive timeout, `connection_ack` timeout, `broadcast_error`, `connection_error` — mark the connection lost (`disconnected` + `onStateChange('disconnected')`); `subscribe_error` never does (LLD-D8).

The codec lives in one file (`packages/ui-kit/src/live/transport.ts`) and is the only place that formats frames; the Portal re-exports it from `apps/project-portal/src/lib/events/transport.ts` so existing imports still resolve. The existing Portal transport handshake test (`liveEvents.test.tsx`, `connection_init` payload token) is rewritten to assert the subprotocol header, subscribe `channel` + `authorization`, and `data.event` parsing; the test's security intent (JWT to the authorizer, no API key) is kept. This is recorded in HLD D2/D3, the HLD Integration row and an Amendment to ADR-0047 (2026-12-26, m-3046): the codec correction ships in this change and provisioning then only provisions and sets `VITE_APPSYNC_EVENTS_URL`.

**Channels and payload.** `/orders/{orderId}` (Studio, one product order), `/ops/fallout` (Studio, global), `/projects/{projectId}` (Portal) and `/users/{userId}/*` (Portal, unchanged). Channel segments must match the AWS AppSync Events channel segment pattern `^[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?$` (1–50 characters; alphanumeric first and last character; dashes only in the middle — rejects a lone `-` and leading/trailing `-`); `packages/ui-kit/src/live/channels.ts` builds `orderChannel(orderId)`, `projectChannel(projectId)`, `userChannel(userId, suffix?)`, `OPS_FALLOUT_CHANNEL` and returns `null` for an invalid segment (the view then skips the subscription and relies on the ≤ 30 s poll; no subscribe frame is sent). `userChannel(userId, suffix?)` defaults `suffix` to `followups`, so `userChannel('pm-1')` is `/users/pm-1/followups` — the Portal follow-ups channel (the `/users/{userId}/*` channel, unchanged; used by the Portal wrapper and task 3.2); an explicit suffix is validated as its own segment, and an omitted/empty/invalid `userId` or `suffix` returns `null` (fail closed, no subscribe frame). Channel paths are built from the validated segment only (`/orders/<segment>`), never from raw user text. Channel payload is the CloudEvents envelope as pinned in ADR-0047; the mapping above produces the additive `LiveEvent` fields.

**Fan-out map (bridge; normative for the provisioning change).**

| Producer | Hub delivery (per-consumer SQS + DLQ, `maxReceiveCount` 5, delivered pattern) | Event types | Channel(s) | Routing / resolution |
|---|---|---|---|---|
| `orchestration` | query `component=orchestration` | all seven `galaxy.orchestration.*` | `/orders/{orderid}` | envelope `orderid` extension (present on all seven); `PlanItemFalloutEvent` and `PlanItemStateChangeEvent` additionally to `/ops/fallout` (all orders) |
| `product-ordering` | query `component=product-ordering` | `ProductOrderStateChangeEvent`, `CancelProductOrderStateChangeEvent` | `/projects/{projectId}` | order → project resolution (below) |
| `project-management` | query `component=project-management` | `CustomerProjectCreateEvent`, `CustomerProjectStateChangeEvent`, `MilestoneStateChangeEvent` | `/projects/{projectId}` | project events: envelope `subject` is the project id; milestone events: resolve milestone → project (below) |

- **Resolution (pinned by the HLD/ADR-0047 Amendment 2026-12-26, m-3049; surfaces added and owned by the provisioning change):** milestone id (envelope `subject`) → `GET /tmf-api/projectManagement/v5/milestone/{id}` with the bridge's service principal → `customerProjectId`. Order id (envelope `orderid`) → the published project-management contract has no order filter today (`listMilestone` filters `customerProjectId`/`state`/`jeopardy`; `listProjectSite` filters `customerProjectId`; `listCustomerProject` filters `customerExternalId`/`state`), and the link lives in `project_order`, which the bridge must not read directly (DSQL rule: never read another component's tables). **Pinned: the provisioning change adds a read-only `orderId` filter to `listMilestone`** (one milestone per order; returns `customerProjectId`) — an additive TMF630 filter on the project-management contract and read path owned by that change — or an equivalent project-management order → project read. The bridge calls it with its service principal; an unresolved event is dropped with a log line and no publish; the ≤ 30 s re-read converges the no-live path. No frontend wiring depends on it.
- **Bridge mechanics:** plain Python 3.13 Lambda hub consumer, one SQS queue + DLQ per bridged component, no durable execution, no new hub events; dedupe on `data.eventId`; publishes over HTTPS `POST https://<api>.appsync-api.<region>.amazonaws.com/event` with header `x-api-key` read from Secrets Manager `galaxy/dev/appsync/events-api-key` (publish-side only), body `{"channel": "/…", "events": [JSON.stringify(envelope)]}` (one channel per request, ≤ 5 events per publish). The key never appears in frontend source, env or bundle.
- **Lambda authorizer (pinned):** invoked on `EVENT_CONNECT` and `EVENT_SUBSCRIBE` with the AWS event `{authorizationToken, requestContext:{apiId, accountId, requestId, operation, channelNamespaceName, channel}, requestHeaders}`. It verifies the Cognito access token from `authorizationToken` — the value supplied by the WebSocket subprotocol (`Authorization`) on connect and by the `subscribe` `authorization` object on subscribe — (RS256 via JWKS, issuer, audience, `token_use=access`, expiry) and authorizes per HLD D4: `/users/{userId}/*` → `sub == userId`; `/projects/{projectId}` → assigned-customer coverage (PGM union, admins pass); `/orders/{orderId}` and `/ops/fallout` → Cedar `viewOrchestrationData` decision, fail closed (`customerProjectManager` denied); missing/invalid/expired token, unknown path, wildcard subscription or malformed segment denied. Returns `{isAuthorized}`; VP outage or verification failure returns `{isAuthorized: false}`. Caching: `ttlOverride` ≤ 60 s (0 if policy changes must take effect immediately); AWS caches per API id + operation + channel + token. IAM: `verifiedpermissions:IsAuthorized` on the policy-store ARN, CloudWatch Logs, resource-policy invoke for `appsync.amazonaws.com`; no secrets; no VPC. The Event API's connect/subscribe authorization mode is `AWS_LAMBDA`; publish is `API_KEY` (bridge only).
- **Bridge IAM/env (provisioning change):** consume its three queues (`sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes`), `secretsmanager:GetSecretValue` on `galaxy/dev/appsync/events-api-key`, project-management read API with its service principal, CloudWatch Logs; no `events:PutEvents`, no `sqs:SendMessage`, no wildcard secret grant, no VPC; env `GALAXY_APPSYNC_EVENTS_ENDPOINT` (the HTTPS `/event` endpoint), `GALAXY_APPSYNC_EVENTS_API_KEY_SECRET=galaxy/dev/appsync/events-api-key`, `GALAXY_PROJECT_MANAGEMENT_API_URL`.
- **Test doubles for live:** `transportFactory` / `WebSocketCtor` injection in both apps; a `fakeTransport` with `emit`, `emitState`, `failNextConnect`; a `FakeWebSocket` class driving the AppSync Events frames for protocol tests. Playwright does not need a provisioned endpoint (the no-live leg asserts the stale banner and projection values); a live e2e leg is skipped unless `VITE_APPSYNC_EVENTS_URL` is set.

### MCP and agents

**None.** No MCP tool is exposed or changed, no agent is added or modified (no `galaxy-copilot`, no orchestration/fallout agent, no Portal chat), and there is no model-profile dependency, prompt, guardrail or eval set in this change. The orchestration reads and `actOnFalloutTask` stay on the human-authenticated, Cedar-authorized REST endpoints; agents/MCP for orchestration remain roadmap #8/#10 and the Portal chat #23.

### UI

#### Routes and screens

| App | Route | Screen (new file) | Role gate | Reads | Live channel |
|---|---|---|---|---|---|
| Studio | `/operations/orders` | `OrdersScreen` — plan-projection order list + open-by-identifier form | `orderOperations` or `admin` (UI); API enforces | `listProcessFlow{limit:100}` | none (30 s poll; see LLD-D3) |
| Studio | `/operations/orders/$orderId` | `OrderDetailScreen` — rolled-up order status, plan graph, order-scoped open-fallout panel | same | `listProcessFlow?orderId`, `retrieveOrderStatus/{orderId}`, `retrieveProcessFlow/{planId}`, `listFalloutTask?state=open&orderId` | `/orders/{orderId}` |
| Studio | `/operations/fallout` | `FalloutQueueScreen` — global open fallout queue | same | `listFalloutTask?state=open`, `listJob?planId` per distinct plan | `/ops/fallout` |
| Portal | `/projects/$projectId/status` | `ProjectStatusView` — sites with services, milestones | sign-in only; API row-scopes by assigned customer | `getCustomerProject`, then `listProjectSite`, `listMilestone` | `/projects/{projectId}` |

Existing routes and shells are otherwise unchanged: Studio `router.tsx` keeps `/` → `/operations/reference-data`, `/operations/reference-data` and the `$` 404 route; Portal `router.tsx` adds only the status route. Studio `RootLayout` adds "Orders" → `/operations/orders` and "Fallout" → `/operations/fallout` nav links rendered only when the caller holds `orderOperations` or `admin`, plus `<LiveIndicator />` in the header and `<StaleBanner />` under the header (mirroring the Portal `RootLayout`). Portal `ProjectDetailView` adds a `project-status-link` "Project status →" link next to the existing documents link. Direct navigation to a Studio operations route without the role renders the shared `AccessRefused` component and issues no reads.

#### Studio client wiring

- `apps/studio/src/lib/auth/config.ts`: `StudioEnv` gains `orchestrationApiBaseUrl: string` (`VITE_ORCHESTRATION_API_BASE_URL ?? ''`, existing empty-string-equals-same-origin convention) and `appsyncEventsUrl: string | null` (`VITE_APPSYNC_EVENTS_URL || null`). `readStudioEnv` fills both; existing fields unchanged.
- `apps/studio/src/lib/api/clients.tsx`: add `ORCHESTRATION_TMF_BASE = '/tmf-api/processFlowManagement/v4'`; `GalaxyStudioClients` gains `orchestration: Client<OrchestrationPaths>`; `ClientFactoryOptions` gains `orchestrationApiBaseUrl: string`; `createGalaxyStudioClients` builds it with the existing shared `authFetch` (Bearer token + `X-Correlation-Id` + `ApiError` on non-2xx).
- `apps/studio/src/App.tsx`: `AppInner` passes `orchestrationApiBaseUrl` and wraps `{children}` in the new Studio `LiveEventsProvider` (`userId={user?.sub ?? null}`, `endpoint={env.appsyncEventsUrl}`, `getAccessToken`), above the router, so `SessionGate` itself needs no change; the indicator/banner are rendered by `RootLayout`.
- `apps/studio/src/lib/roles.ts`: add `ORDER_OPERATIONS_VIEW_ROLES: Role[] = [ROLES.orderOperations, ROLES.admin]` (legacy `order-operations` alias still normalised by `rolesOfGroups`). Add `apps/studio/src/components/RoleGate.tsx` (same shape as the Portal's) rendering `AccessRefused` on a miss.
- Existing Studio tests' `GalaxyStudioClients` literals (`test/auth.test.tsx` `fakeClients()`, `test/helpers.tsx` `fakeStudioClients`) gain the `orchestration` member; the default fake answers `{data: []}`.

#### Shared live-events module (`packages/ui-kit`)

Dependency: `@tanstack/react-query` (`^5.108.9`) is added to `@galaxy/ui-kit` as a **peerDependency** (and devDependency for ui-kit tests) so the cache helper can type `QueryClient`; both apps already depend on that version. The provider itself imports no React Query API — apps pass `onEvent`.

New files under `packages/ui-kit/src/live/` (exported from `packages/ui-kit/src/index.ts`):

| File | Contents |
|---|---|
| `types.ts` | `ConnectionState` is `'connecting'`, `'connected'` or `'disconnected'`; `LiveEvent { id?: string; type: string; subject?: string; data?: Record<string, unknown>; correlationId?: string; orderId?: string }` (additive fields; existing fields unchanged); `Unsubscribe`; `EventsTransport { connect(): Promise<void>; subscribe(paths: string[], onEvent: (event: LiveEvent) => void): Unsubscribe; disconnect(): void; state(): ConnectionState; onStateChange?(listener: (state: ConnectionState) => void): Unsubscribe }`; `WebSocketLike`; `WebSocketTransportOptions { endpoint: string; getAccessToken: () => string or null; WebSocketCtor?: new (url: string, protocols?: string or string[]) => WebSocketLike }` |
| `channels.ts` | `OPS_FALLOUT_CHANNEL = '/ops/fallout'`, `orderChannel(orderId)`, `projectChannel(projectId)`, `userChannel(userId, suffix?)` — each returns `string` or `null`; `userChannel`'s omitted `suffix` defaults to `followups` (so `userChannel(userId)` is `/users/{userId}/followups`), with both `userId` and `suffix` validated as segments (any invalid value ⇒ `null`); segment rule `^[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?$` (AWS AppSync Events channel pattern: 1–50 chars, alphanumeric start/end, dash only in the middle; invalid ⇒ `null`, no subscription) |
| `transport.ts` | `createWebSocketTransport` implementing the AppSync Events Event API protocol above (subprotocol auth header, `connection_init`/`connection_ack`, `subscribe`/`subscribe_success`/`subscribe_error`, `data.event[]` parsing to the additive `LiveEvent`, `ka` watchdog, `unsubscribe`, `onStateChange` on close/error/lost keep-alive) |
| `cache.ts` | `FALLBACK_POLL_MS = 30_000`; `SeenEventIds` (bounded FIFO set, default max 500, `has/add`); `invalidateMappedKeys(queryClient, keys)` (`invalidateQueries` per key); `applyLiveEvent(event, queryClient, { seen, mapKeys })` returns `'applied'`, `'duplicate'` or `'ignored'` (dedupe on `event.id` first) |
| `LiveEvents.tsx` | generic `LiveEventsProvider` (props `endpoint: string or null`, `getAccessToken`, `enabled: boolean`, `transportFactory?`, `onEvent?: (event: LiveEvent, meta: { paths: string[] }) => void`, `reconnectDelaysMs?: number[]`, `seenLimit?: number`, `children`), `useLiveEvents()`, `LiveIndicator`, `StaleBanner`, and `LiveEventsContext` (not exported) |

Provider behaviour:

- **No endpoint / not enabled:** no transport is created; `connectionState` is `disconnected` from the first render; `configured = Boolean(endpoint)`; `StaleBanner` renders immediately with `data-reason="not-configured"` (spec: stale banner from first load when no live connection is configured).
- **Subscription registry:** `subscribe(paths, handler)` records the subscription even before the socket is connected and returns an `Unsubscribe`; on every successful connect (including reconnects) the provider re-registers every active subscription with the transport; unsubscribe removes it and calls the transport's unsubscribe. Events delivered through a wrapped handler are deduped on `event.id` with the provider's `SeenEventIds` (no id ⇒ not deduped; the poll reconciles); accepted events update `lastEventAt`, call `onEvent(event, {paths})`, then the subscription's own `handler(event)`.
- **Connection transitions and backoff:** `disconnected → connecting → connected` on `connect()` resolving after `connection_ack`; only a connection-level failure (`close`, `error`, keep-alive or acknowledgement timeout, `broadcast_error`, `connection_error`) marks `disconnected` and schedules a reconnect after `min(1000 * 2^n, 30_000)` ms reset on each successful connect, with ±20 % jitter (`reconnectDelaysMs` injectable for tests; tests pass `[0]` or fake timers). A `subscribe_error` never enters this path (LLD-D8): the transport removes only the refused subscription, the session stays `connected` (the indicator stays "Live", no stale banner is shown for the refusal), other channels keep delivering, and no reconnect/backoff reset occurs; the refused channel is not retried while the socket stays open and is retried once on the next connection after a genuine loss or in a new session. Because a refusal no longer produces a connect/disconnect cycle, the attempt counter reset on a successful connect cannot be driven in a tight loop by a refused channel; a connect-level failure never reaches `connected` and keeps escalating the backoff to the 30 s cap. Retries continue while `enabled && endpoint`; the transport is disconnected on unmount. Subscriptions and the seen-id set persist across reconnects.
- **Banner/indicator copy:** `LiveIndicator` keeps `data-testid="live-indicator"` and `data-state`; text "Live" (connected), "Connecting…" (connecting), "Offline — polling every 30 s" (disconnected). `StaleBanner` keeps `data-testid="live-stale-banner"`, adds `data-reason="not-configured" | "disconnected"`; text "Live updates are not configured — data refreshes at most every 30 seconds." when `!configured`, otherwise the existing "interrupted — data may be up to 30 seconds stale. Reconnecting…".
- **Portal wrapper (`apps/project-portal/src/lib/events/LiveEventsProvider.tsx`):** renders the ui-kit provider (`enabled={Boolean(userId)}`, `endpoint`, `getAccessToken`, `transportFactory`, `onEvent={(event, meta) => applyEventToCache(event, queryClient, { userId, projectId: projectIdFromPaths(meta.paths) })}`), subscribes `/users/{userId}/followups` through the registry via `userChannel(userId)` (default suffix `followups`), and keeps its exported API (`LiveEventsProvider` props, `useLiveEvents()` returning `{connectionState, lastEventAt, subscribeProject, transport}`). `subscribeProject(projectId)` registers `/projects/{projectId}`. `apps/project-portal/src/lib/events/transport.ts` and `components/LiveStatus.tsx` become re-export shims from `@galaxy/ui-kit` so existing imports/tests resolve. Existing Portal tests (`liveEvents.test.tsx` except the rewritten handshake test, `liveDocuments.test.tsx`, `readOnly.test.tsx`) stay green.
- **Studio wrapper (`apps/studio/src/lib/events/LiveEventsProvider.tsx`):** mirrors the Portal wrapper with `subscribeOrder(orderId)` (`orderChannel(orderId)`) and `subscribeFallout()` (`OPS_FALLOUT_CHANNEL`) and `onEvent={(event) => applyStudioEventToCache(event, queryClient)}`; context `{connectionState, lastEventAt, subscribeOrder, subscribeFallout, transport}`.
- **Dedupe semantics:** the provider-level set (one per signed-in session, max 500 ids) means an event delivered on two channels (`/orders/{orderId}` and `/ops/fallout`) is applied once; because the Studio map is channel-independent (type + identifiers), applying it once invalidates every affected key. A redelivered event with the same `id` reaches no map and changes nothing.

**Studio invalidation map** (pure function in `apps/studio/src/lib/events/invalidation.ts`, unit-tested per event type): derives `orderId` from `event.orderId` (ignore an event without one) and `planId` from `event.data?.event?.planItem?.planId` (string) else from the cached `['orderStatus', orderId]` entry's `planId`. Never invalidates a bare `['orderPlan']` or `['orderStatus']` prefix, so another order's event touches no key of the open order.

| Event type | Keys invalidated |
|---|---|
| `galaxy.orchestration.OrchestrationPlanCreateEvent` | `['orderPlans']`, `['orderPlans','order',orderId]`, `['orderStatus',orderId]` |
| `galaxy.orchestration.OrchestrationPlanStateChangeEvent` | the above + `['orderPlan', subject]` (subject = plan id, when a valid plan id) |
| `galaxy.orchestration.PlanItemStateChangeEvent`, `PlanItemFalloutEvent` | `['orderPlan', planId]` (when resolved), `['planJobs', planId]`, `['orderStatus', orderId]`, `['falloutTasks']` (prefix: global queue + every order-scoped queue), `['orderPlans','order',orderId]` |
| `galaxy.orchestration.PlanJeopardyRaisedEvent`, `PlanJeopardyClearedEvent` | `['orderPlan', planId]`, `['orderStatus', orderId]`, `['orderPlans']`, `['orderPlans','order',orderId]` |
| `galaxy.orchestration.PlanMilestoneReachedEvent` | `['orderPlan', planId]`, `['orderStatus', orderId]` |
| any other/unknown type | none (the 30 s poll remains the backstop) |

**Portal invalidation map** (`apps/project-portal/src/lib/events/invalidation.ts`): `EVENT_TYPES` gains `productOrderStateChange`, `cancelProductOrderStateChange`, `milestoneStateChange`; `InvalidationContext` gains optional `projectId`; existing mappings unchanged (project create/state change additionally invalidate `['projectSites', projectId]` and `['projectMilestones', projectId]` when `projectId` is known). New mappings, only when `ctx.projectId` is set (the project channel subscription passed it): product-order state change / cancellation → `['projectSites', projectId]`, `['projectMilestones', projectId]`, `['project', projectId]`; milestone state change → `['projectMilestones', projectId]`. When `ctx.projectId` is absent (user follow-ups channel), the new types map to no keys. No `patchEventCache` additions for the new events (projection re-read only). `FALLBACK_POLL_MS` is imported and re-exported from the ui-kit module so `@/lib/events/invalidation` keeps exporting it.

#### Queries, cache keys and fallback

Studio hooks live in `apps/studio/src/features/order-operations/queries.ts` (TanStack Query, generated orchestration client, `throwIfError` rethrow pattern as in reference data):

| Hook | Operation | Query key | Poll | Enabled / notes |
|---|---|---|---|---|
| `useOrderPlans()` | `GET /processFlow` `{limit:100}` | `['orderPlans']` | `FALLBACK_POLL_MS` | always on the orders screen |
| `useOrderPlanLookup(orderId)` | `GET /processFlow` `{orderId, limit:10}` | `['orderPlans','order',orderId]` | `FALLBACK_POLL_MS` | `Boolean(orderId)` |
| `useOrderStatus(orderId)` | `GET /orderStatus/{orderId}` | `['orderStatus',orderId]` | `FALLBACK_POLL_MS` | `Boolean(orderId)`; 404 ⇒ `data: null` (not an error) |
| `useOrderPlan(planId)` | `GET /processFlow/{id}` | `['orderPlan',planId]` | `FALLBACK_POLL_MS` | `Boolean(planId)`; 404 ⇒ `data: null` |
| `useOpenFalloutTasks(orderId?)` | `GET /falloutTask` `{state:'open', limit:100, orderId?}` | `orderId ? ['falloutTasks','open',orderId] : ['falloutTasks','open']` | `FALLBACK_POLL_MS` | global route and order-scoped panel |
| `useJobsByPlan(planIds)` | `GET /job` `{planId, limit:100}` per distinct plan | `['planJobs',planId]` each | `FALLBACK_POLL_MS` | `useQueries` + `combine` into `Map<jobId, Job>`; only the global queue needs it (the order page reuses `plan.job[]`) |
| `useActOnFalloutTask()` | `POST /falloutTask/{id}/actions` | mutation key `['actOnFalloutTask']` | — | variables `{taskId, action, key, orderId?, planId?}`; `onSettled` invalidates `['falloutTasks']` (prefix), and for the known order/plan `['orderStatus',orderId]`, `['orderPlan',planId]`, `['planJobs',planId]` |

Resolution logic on the order detail: plan list = `lookup.data ?? []`; `selectedPlanId` state defaults to `orderStatus.data?.planId ?? list[0]?.id ?? null`; a `<select data-testid="order-plan-selector">` renders only when `list.length > 1`; `useOrderPlan(selectedPlanId)` is enabled once resolved. Not-found when both `lookup` and `orderStatus` have settled with `list.length === 0` and `orderStatus.data === null`; if a plan exists but `useOrderPlan` resolves `null`, the not-found state also renders. If the plan exists and `orderStatus` is `null`, the graph renders and `order-status-unavailable` states that the order-status projection is not available yet (nothing fabricated).

Portal hooks (`apps/project-portal/src/hooks/queries.ts`, alongside existing `useProject`):

| Hook | Operation | Query key | Poll | Enabled / notes |
|---|---|---|---|---|
| `useProject(projectId)` (existing) | `GET customerProject/{id}` | `['project',projectId]` | `FALLBACK_POLL_MS` | `Boolean(projectId)`; rethrows `ApiError` unchanged including `404` (no `data: null` mapping); `isSuccess` stays `false` on any error |
| `useProjectSites(projectId, enabled)` | `GET projectSite` `{customerProjectId, limit:100}` | `['projectSites',projectId]` | `FALLBACK_POLL_MS` | `enabled = Boolean(projectId) && project.isSuccess`; returns `ProjectionListResult<ProjectSite>` (rows in API order + `totalCount` from `X-Total-Count`, `null` when absent/malformed; `ApiError` rethrown) |
| `useProjectMilestones(projectId, enabled)` | `GET milestone` `{customerProjectId, limit:100}` | `['projectMilestones',projectId]` | `FALLBACK_POLL_MS` | same; returns `ProjectionListResult<Milestone>` |

Fallback and paging: every new query sets `refetchInterval: FALLBACK_POLL_MS` (30 000 ms; `FALLBACK_POLL_MS >= 30_000` asserted in tests; never faster; background-tab polling off by TanStack default). No offset/limit paging controls in this slice; `limit` 100 with projection order preserved. The list hooks return `ProjectionListResult<T>` (the same shape Studio's list hooks use): `data` is the rows in API order (undefined while pending, `[]` once settled empty), `totalCount` is the `X-Total-Count` response header as a number (`null` when absent or malformed), and `error` is the rethrown `ApiError` or `null`. A table footer note appears when `totalCount` exceeds the returned row count ("Showing the first 100 …"). Empty states are driven by a successful query returning `[]` (never by an error). "Within a few seconds" in unit/component tests is exercised without timers: the fake transport emits the event; the invalidation marks the active queries stale; TanStack Query refetches immediately; the fake API client returns the updated projection; `waitFor` asserts the new text appears in the same rendered tree (no remount/reload). The fallback bound is asserted separately (constant check; optional fake-timer test: advancing 29 s causes no poll, advancing to 30 s causes one refetch).

#### Minimal plan-graph presentation

New shared component `packages/ui-kit/src/PlanGraph.tsx` (exported from the ui-kit index), plus a pure `dependencyOrder(items)` helper (stable Kahn topological sort; cycles append remaining items in input order). No graph/diagram library (no React Flow, no AG Grid); the full ops graph remains roadmap #19.

```ts
export interface PlanGraphItem {
  id: string;
  stepId?: string | null;
  stepName?: string | null;
  state: string;
  dependsOn?: string[];
  ponr?: boolean;
  pastPONR?: boolean;
  jeopardy?: boolean;
  patternId?: string | null;
  patternVersion?: number | null;
  attempt?: number | null;
}
```

`PlanGraphProps { items, generation?, planState?, planJeopardy?, specification?, testIdPrefix? = 'plan' }`. Rendering: an `<ol>` of item cards in `dependencyOrder(items)` order; header row shows plan generation (`plan-generation`), plan state (`StatusBadge`, `plan-state`), plan jeopardy when true (`StatusBadge` "In jeopardy", `plan-jeopardy`), and `processFlowSpecification` (`plan-specification`). Each card: step label (`plan-item-step-{jobId}` = `stepName ?? stepId ?? jobId`), state `StatusBadge` (`plan-item-state-{jobId}`), jeopardy badge when `jeopardy === true` (`plan-item-jeopardy-{jobId}`), a neutral PONR chip when `ponr === true` (`plan-item-ponr-{jobId}`, label "PONR", `aria-label="Point of no return"`), a "Past PONR" chip when `pastPONR === true` (`plan-item-past-ponr-{jobId}`), dependency chips (`plan-item-depends-{jobId}`, each chip naming the dependency's step name if that item is in the list, else its id; empty list renders "No dependencies"), pattern (`plan-item-pattern-{jobId}` = `patternId v{patternVersion}` when both present), attempt (`plan-item-attempt-{jobId}` when present). All labels are React text nodes (no `dangerouslySetInnerHTML`); status is always icon + label via `StatusBadge`. Empty `items` renders the caller's empty state or a built-in `<p data-testid="plan-graph-empty">No plan items in this plan.</p>`.

`toneForStatus` in `packages/ui-kit/src/StatusBadge.tsx` is extended additively (existing mappings unchanged): `achieved` → `success`; `running`, `compensating`, `rolled_over` → `info`; `waiting`, `hold` → `pending`; `partial` → `danger`; `skipped`, `compensated`, `cancelling`, `closed` → `cancelled`. Existing `completed`/`active`/`inProgress`/`pending`/`fallout`/`failed`/`cancelled`/`jeopardy` mappings stay. New shared component `packages/ui-kit/src/AccessRefused.tsx` (props `message?`, `reason?`, `correlationId?`, `testId = 'access-refused'`; renders "Access refused", the message, `access-refused-reason` when a reason is present, `access-refused-correlation-id` when a correlation id is present, `role="alert"`).

#### Fallout actions

- **Queue columns (`FalloutQueue` in `apps/studio/src/features/order-operations/FalloutQueue.tsx`, reused globally and order-scoped):** Order (`productOrderId ?? '—'`), Plan item (`itemId`), Step (`job?.stepName ?? job?.stepId ?? '—'`), Reason (`failureReason`, plus `failureCode` when present), Attempts (`attempts`), Actions. Step name and PONR come from the plan-item projection: on the order page from `plan.job[]`; on the global queue from `useJobsByPlan(distinct planIds of the open tasks)`; a task whose job is not yet in the map shows "Loading step…" while jobs are pending and "—" after they settle, and **compensate is not offered** until the job is known.
- **Actions offered:** "Retry", "Skip", and "Compensate" only when `job?.pastPONR === false` (fail closed: hidden when the job is missing or `pastPONR !== false`); no "Cancel" (out of scope). Each is a `ConfirmAction` (keyboard-operable Radix dialog with focus trap, Escape, `aria-label`; no mandatory reason). Copy: Retry title `Retry fallout for "{step}"?` description "Re-runs the failed step on a new attempt. The action is audited with you as the operator." confirm `Retry item`; Skip title `Skip "{step}"?` description "Marks the item skipped and releases its dependants. The projection reflects the result." confirm `Skip item` (`destructive`); Compensate title `Compensate "{step}"?` description "Runs the pattern's compensation steps in reverse order. Offered only before the point of no return; the server enforces it." confirm `Compensate item` (`destructive`).
- **Idempotency key:** `key = idempotencyKey()` (`crypto.randomUUID()`) is generated when the dialog's pending action is created (one per confirmation instance) and sent as the `Idempotency-Key` header on every submit attempt of that dialog; a new confirmation creates a new key. `ConfirmAction`'s own busy guard prevents double submission; a resubmission with the same key returns the original 200 from the API and restarts nothing.
- **On confirm:** call `useActOnFalloutTask` with `{taskId, action, key, orderId, planId}`; on 200: dialog closes, action banner clears, optional `role="status"` message `fallout-action-status` ("Action applied — the projection is refreshing."), invalidation per the hook reloads the queue/order/plan.
- **On refusal (409/403/404/400/5xx):** catch the `ApiError`, set `actionError = {status, reason, correlationId, message}`; `onConfirm` resolves (so the dialog closes) and the page renders `<div role="alert" data-testid="fallout-action-error">` with `fallout-action-error-reason` (TMF `reason`, e.g. `Conflict` / `Forbidden` / `NotFound`), `fallout-action-error-message` (TMF message) and `fallout-action-error-correlation-id`; `onSettled` invalidates `['falloutTasks']` (prefix) and the order/plan keys, so a task resolved elsewhere leaves the queue and a forbidden action leaves the item listed with no state change. A network error renders the same banner without a correlation id. The next confirmation generates a new key.
- **Server enforcement:** PONR and task state remain enforced by `actOnFalloutTask` (409); the UI's PONR rule is an affordance only.
- **Test hooks:** row `fallout-row-{taskId}`; cells `fallout-order-{taskId}`, `fallout-item-{taskId}`, `fallout-step-{taskId}`, `fallout-reason-{taskId}`, `fallout-attempts-{taskId}`; triggers `fallout-action-retry-{taskId}`, `fallout-action-skip-{taskId}`, `fallout-action-compensate-{taskId}` (absent when not offered); dialogs `fallout-action-dialog-{action}-{taskId}`, confirm `fallout-action-confirm-{action}-{taskId}`, dismiss `fallout-action-dialog-{action}-{taskId}-cancel` (ConfirmAction's `${dialogTestId}-cancel`), dialog error `fallout-action-dialog-{action}-{taskId}-error`.

#### Project Portal status view

- **Route and link:** `/projects/$projectId/status` renders `ProjectStatusView` (`apps/project-portal/src/routes/ProjectStatusView.tsx`); `ProjectDetailView` renders `<Link to="/projects/$projectId/status" data-testid="project-status-link">Project status →</Link>` next to the documents link. No Portal role gate is added (customer PM, program manager, admin and internal read-only all read; the API enforces customer scoping and returns 403 for an unassigned customer).
- **Queries:** `useProject(projectId)` (existing key), `useProjectSites(projectId, project.isSuccess)`, `useProjectMilestones(projectId, project.isSuccess)` — all `refetchInterval: FALLBACK_POLL_MS`. Live: `useEffect(() => subscribeProject(projectId), [projectId, subscribeProject])` (same as `ProjectDetailView`/`DocumentsView`).
- **Header:** project name (`project-status-name`), customer external id (`project-status-customer`), project state `StatusBadge` (`project-status-state`), back link to `/projects/$projectId` (`project-status-back`).
- **Sites (`project-sites-section`, `DataTable<ProjectSite>`):** columns Site (`siteName` + `siteCode`, `project-site-name-{siteId}`), Rolled-up status (`StatusBadge status={rolledUpStatus}`, `project-site-status-{siteId}`), Services (`<ul data-testid="project-site-services-{siteId}">`; each `<li data-testid="project-site-service-{siteId}-{orderItemId}">` with name `project-site-service-name-…`, `StatusBadge status={fulfillmentStatus}` `project-site-service-status-…`, order reference `project-site-service-order-…` = `orderId`), Last updated (`formatTimestamp(lastUpdated)`, `project-site-updated-{siteId}`). Row key site id; `rowTestId="project-site-row"`. Empty: `<EmptyState testId="project-sites-empty" title="No sites are registered for this project" description="Sites appear once orders for this project are accepted." />`. Error: `DataTable` renders `ErrorState` with `correlationId` from the `ApiError` and `onRetry={refetch}`.
- **Milestones (`project-milestones-section`, `DataTable<Milestone>`):** columns Milestone (`name`, `project-milestone-name-{id}`), Due (`YYYY-MM-DD` = the UTC calendar date of `dueDate`, `project-milestone-due-{id}`), State (`StatusBadge status={state}` with `achieved` tone `success` and `pending` tone `pending`, `project-milestone-state-{id}`), Jeopardy (`StatusBadge status="jeopardy" label="In jeopardy" tone="jeopardy"` when `jeopardy === true`, `project-milestone-jeopardy-{id}`; otherwise `—`; the reason in `project-milestone-jeopardy-reason-{id}` when present), Achieved (`formatTimestamp(achievedDate)` when present else `—`, `project-milestone-achieved-{id}`). Row key milestone id; `rowTestId="project-milestone-row"`. Empty: `EmptyState` `project-milestones-empty` "No milestones for this project". Error as above.
- **States:** while the project is pending → `project-status-loading` (role=status, `Skeleton`s); project 404 — detected from the rethrown `ApiError` as `project.error instanceof ApiError && project.error.status === 404` (not from `data: null`) → `EmptyState` `project-not-found` ("Project {projectId} was not found"), with `project.isSuccess` false so the site/milestone queries stay disabled and no site/milestone reads are issued; any query 403 (`isAccessRefused`) → `AccessRefused` (testId `access-refused`, with `access-refused-reason`/`access-refused-correlation-id` from the `ApiError` when present) and **no** header/tables rendered; project read error (non-404, non-403) → `ErrorState` with correlation id and Retry (refetch all failed queries); sites/milestones errors render inside their own `DataTable` (correlation id + Retry) while the rest of the view stays; a project with no sites shows `project-sites-empty` and fabricates nothing; a project with sites but no milestones shows `project-milestones-empty`. Milestone jeopardy is display-only over the projection (never derived from order/plan data).
- **Live:** `ProductOrderStateChangeEvent`/`CancelProductOrderStateChangeEvent`/`MilestoneStateChangeEvent` delivered on `/projects/{projectId}` invalidate the mapped keys and re-read `projectSite`/`milestone`; the view updates in place (rows keyed by ids, no layout shift). "Within a few seconds" is exercised in unit tests with the fake transport; the guaranteed bound remains the 30 s poll.

#### States and `data-testid` conventions

Shared (ui-kit / live module; reused by both apps): `access-refused`, `access-refused-message`, `access-refused-reason`, `access-refused-correlation-id`, `empty-state`, `error-state`, `error-correlation-id`, `error-retry`, `table-loading`, `table-empty`, `status-badge` (+ `data-tone`), `skeleton`, `confirm-dialog`/`confirm-action-confirm`/`confirm-dialog-cancel`, `live-indicator` (`data-state`), `live-stale-banner` (`data-reason`).

| Screen | States and hooks |
|---|---|
| Studio orders list (`/operations/orders`) | root `order-operations-screen`; form `order-open-form`, input `order-open-input`, submit `order-open-submit`, inline validation `order-open-error`; list wrapper `order-plans-list`; rows `order-plan-row-{planId}`, cells `order-plan-order-{planId}`, `order-plan-state-{planId}`, `order-plan-jeopardy-{planId}`, `order-plan-generation-{planId}`, open link `order-plan-open-{productOrderId}`; loading `table-loading`; empty `order-plans-empty`; error `error-state` + `error-correlation-id` + `error-retry`; refusal `access-refused`; no live subscription |
| Studio order detail (`/operations/orders/$orderId`) | root `order-detail-screen`, `order-detail-order-id`, `order-detail-back`; loading `order-loading`; not found `order-not-found`; refusal `access-refused`; error `error-state` + Retry; status panel `order-status-panel` with `order-status-state`, `order-status-jeopardy`, `order-status-total`, `order-status-completed`, `order-status-failed`, `order-status-running`, `order-status-pending`, or `order-status-unavailable`; plan selector `order-plan-selector` (only when >1 plan); graph `plan-graph` with `plan-generation`, `plan-state`, `plan-jeopardy`, `plan-specification`, items `plan-item-{jobId}`, `plan-item-step-{jobId}`, `plan-item-state-{jobId}`, `plan-item-jeopardy-{jobId}`, `plan-item-ponr-{jobId}`, `plan-item-past-ponr-{jobId}`, `plan-item-depends-{jobId}`, `plan-item-pattern-{jobId}`, `plan-item-attempt-{jobId}`; loading `plan-graph-loading`; empty `plan-graph-empty`; order fallout panel `order-fallout-panel` (contains `FalloutQueue` with the fallout hooks below) |
| Studio fallout queue (`/operations/fallout`) | root `fallout-queue-screen`; section `fallout-queue`; rows and cells/actions as in UI › Fallout actions; loading `table-loading`; empty `fallout-empty`; refusal `access-refused`; error `error-state` + Retry; action banner `fallout-action-error` (+ `-reason`, `-message`, `-correlation-id`), status `fallout-action-status` |
| Portal status view (`/projects/$projectId/status`) | root `project-status-view`; header `project-status-name`, `project-status-customer`, `project-status-state`, `project-status-back`; project-detail link `project-status-link`; loading `project-status-loading`; not found `project-not-found`; refusal `access-refused`; error `error-state` + `error-correlation-id` + `error-retry`; sites `project-sites-section` (rows/cells/empty `project-sites-empty` as above); milestones `project-milestones-section` (rows/cells/empty `project-milestones-empty` as above) |

#### Accessibility

WCAG 2.2 AA: every status is a `StatusBadge` (icon + label, never colour alone; tests assert label text and `data-tone`); all navigation is links/buttons; the fallout confirmation uses `ConfirmAction` (Radix dialog focus trap, Escape, labelled title/description, disabled busy state) and its dismiss/confirm are keyboard reachable; form validation error is `role="alert"`; `ErrorState`/`AccessRefused` use `role="alert"`; `LiveIndicator` uses `aria-live="polite"`; `StaleBanner` uses `role="status"`; sections use `aria-labelledby` headings as in the delivered views; no `dangerouslySetInnerHTML`; no focus loss on live row updates (rows keyed by projection ids); axe (WCAG 2.2 AA tags) runs on `PlanGraph`, `AccessRefused`, `FalloutQueue` with a dialog open, the Studio screens and the Portal status view (see Test design hooks).

#### Authorization rules (UI)

- **Studio:** the three operations routes wrap in `RoleGate` with `ORDER_OPERATIONS_VIEW_ROLES = [orderOperations, admin]`; a miss renders `AccessRefused` and issues **zero** reads (asserted by counting fake-client calls); nav links are hidden for other roles; a server 403 on any read or action renders `AccessRefused` with the TMF `reason` and correlation id and no data. An `integrationEngineer` (authorized by Cedar `viewOrchestrationData` at the API, not in the Studio screen gate) sees access refused — accepted HLD D7 risk.
- **Portal:** no client-side customer filter and no added role gate; the API's `readProjectData` assigned-customer row scoping is the enforcement; a 403 on the project read renders `AccessRefused` and disables the site/milestone queries (no downstream reads); a 403 on site/milestone reads renders `AccessRefused` for the view.
- **Channel subscriptions:** follow HLD D4 (Cedar `viewOrchestrationData` for `/orders/{orderId}` and `/ops/fallout`; assigned-customer coverage for `/projects/{projectId}`; `sub == userId` for `/users/{userId}/*`), enforced by the deferred authorizer; the client cannot widen its own access (no API key, JWT only). Tokens stay in memory only.

### Security and IAM

- **Least-privilege permissions (no new IAM in this change; delivered principals unchanged):**

| Principal | Status | Permissions relevant here | Notes |
|---|---|---|---|
| Studio browser (Cognito user, `orderOperations`/`admin`) | existing | none (no AWS credentials in the browser); presents JWT to the orchestration API | UI gate mirrors; API enforces Cedar `viewOrchestrationData` / `orchestrationCommand`, fail closed |
| Portal browser (Cognito user) | existing | none; presents JWT to the project-management API | API enforces `readProjectData` row-scoped to assigned customers |
| `orchestration` API handler role | existing, unchanged | `verifiedpermissions:IsAuthorized` on the policy store; DSQL projections; outbox | no edit |
| `project-management` API handler role | existing, unchanged | same | no edit |
| AppSync Events Lambda authorizer (new, **deferred**) | provisioning change | `verifiedpermissions:IsAuthorized` on the policy-store ARN; CloudWatch Logs; Lambda resource policy for `appsync.amazonaws.com` | fail closed on VP outage/verification error; no secrets; no VPC; TTL ≤ 60 s |
| Live bridge Lambda (new, **deferred**) | provisioning change | `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes` on its three queues; `secretsmanager:GetSecretValue` on `galaxy/dev/appsync/events-api-key`; project-management read API via its service principal; CloudWatch Logs | no `events:PutEvents`, no `sqs:SendMessage`, no wildcard secret grant, no VPC, no durable execution |
| AppSync Events Event API (new, **deferred**) | provisioning change | connect/subscribe `AWS_LAMBDA`; publish `API_KEY` (bridge only) | API key generated and stored by the provisioning change; never in frontend source/env/bundle |
| IAM users | none | forbidden (AGENTS.md §7) | — |

- **Secrets:** none are added, read or referenced by frontend code in this change. The only secret named by the pinned deferred contract is `galaxy/dev/appsync/events-api-key` (Secrets Manager, publish-side, read only by the bridge Lambda). No secret value or name is placed in build env, source, logs, events, step results or the database. No `VITE_*KEY*` variable exists; the no-API-key source/test assertion is extended to `packages/ui-kit/src` and `apps/studio/src` (and retained for `apps/project-portal/src`).
- **Callback authentication:** unchanged — integration-hub inbound callbacks keep their HMAC/OAuth verification; this change adds no callback endpoint. The AppSync Events Lambda authorizer (connect + subscribe) is the subscriber-side authorization contract pinned in HLD D4/ADR-0047 and detailed in Integration.
- **Input validation:** the open-by-order-identifier input is trimmed and accepted only when it matches `^[A-Za-z0-9_-]{1,128}$` (letters, digits, underscore, hyphen only — dots are not admitted, so `.`, `..` and leading/trailing dots are rejected by construction, as are whitespace, `/`, `?` and `#`; a valid UUID-style or `po-1`-style id passes; otherwise an inline `order-open-error` message is shown and no navigation or request is issued). Rejected by the tightened regex, not by a separate dot check. **URL encoding at the boundary:** the validated identifier is passed only as the TanStack Router route param (`/operations/orders/$orderId`), and to the API only through the generated openapi-fetch client's `params.path.orderId` / `params.query.orderId` — both encode the segment at the boundary; since the accepted alphabet is unreserved (`[A-Za-z0-9_-]`) no percent-encoding or dot-segment normalization can change it, the API base URL is fixed build-time config and no URL is assembled by string concatenation or interpolation. The build/code-review check confirms every call site uses the generated client `params` and the router `params` (no hand-built URL strings), and the test hook asserts the path/query value the client receives. Channel ids are validated against the AWS AppSync Events channel segment pattern `^[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?$` (1–50 characters, alphanumeric start and end, dash only in the middle; a lone `-` and leading/trailing `-` are rejected) before building a subscription path; an invalid segment returns `null` and no subscribe frame is sent (the view falls back to the ≤ 30 s poll). No SQL/command construction exists in the browser. All projection/event text (step names, failure reasons, jeopardy reasons, service names, TMF error messages) is rendered as React text nodes; no `dangerouslySetInnerHTML`; no URL or HTML is built from event/projection data. Event payload fields are used only as invalidation keys and display text.
- **Data handled:** order, plan, fallout and project/site/milestone status metadata (ids, states, step names, dates, jeopardy reasons, redacted failure reasons) — internal/confidential customer project data. Event payloads carry no secrets or PII (contracts: `lastError` redacted, `FalloutTask.payload` redacted). Correlation ids appear in error/refusal states only, as delivered. Tokens remain in memory (AuthProvider) and are never written to storage or logs; `fetch` sends them only to the configured API base URL and the AppSync Events WebSocket subprotocol header.
- **CORS/exposure:** existing API Gateway CORS and authorization are unchanged; no new endpoint, bucket or origin is introduced. No server-side code, dependency or infrastructure is touched; `npm audit`/`pip-audit` run on the workspace per AGENTS.md §8.6 (no new runtime dependency beyond the ui-kit peer declaration of an already-installed package).

### Configuration

| App | Variable (build-time, Vite) | Required | Example / default | Effect |
|---|---|---|---|---|
| Studio | `VITE_ORCHESTRATION_API_BASE_URL` | yes for the new screen (empty string ⇒ same-origin, matching the catalog convention) | `https://<orchestration-api>.execute-api.us-east-2.amazonaws.com` (the client appends `/tmf-api/processFlowManagement/v4`) | base URL of `createOrchestrationClient` |
| Studio | `VITE_APPSYNC_EVENTS_URL` | optional | `wss://<api>.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime` | when set and signed in: connect + subscribe; unset/empty ⇒ no socket, stale banner from first load, ≤ 30 s poll |
| Studio | existing `VITE_COGNITO_DOMAIN`, `VITE_COGNITO_CLIENT_ID`, `VITE_COGNITO_REDIRECT_URI`, `VITE_COGNITO_SCOPES`, `VITE_PRODUCT_CATALOG_API_BASE_URL`, `VITE_SERVICE_CATALOG_API_BASE_URL` | unchanged | — | — |
| Portal | `VITE_APPSYNC_EVENTS_URL` | optional | same real-time endpoint form | unchanged name; now interpreted per the protocol correction (real-time endpoint; HTTP host derived from it) |
| Portal | existing `VITE_API_BASE_URL`, `VITE_COGNITO_*` | unchanged | — | — |
| — | SSM parameters | none added | — | — |
| — | Feature flags | none | — | live delivery is switched solely by `VITE_APPSYNC_EVENTS_URL`; `FALLBACK_POLL_MS` is a constant (30 000 ms), never configurable faster |

Build/deploy note: no `infra/**` change; the Studio build must receive `VITE_ORCHESTRATION_API_BASE_URL` (same mechanism the existing catalog base URLs use). `VITE_APPSYNC_EVENTS_URL` stays unset in dev because no AppSync Events API is provisioned — the accepted dev/demo leg. Enabling the live path later is setting the endpoint to the provisioned real-time URL and rebuilding, once the provisioning change (and LLD-D1's codec, shipped here) is in place.

### Error model

Every failure is rendered from the server's TMF `Error` (or a generic message when no TMF body exists); the UI never fabricates state or maps a downstream error into a different HTTP semantic. `ApiError.parsed` carries `status`, `code`, `reason`, `message`, `correlationId` (response `X-Correlation-Id`). Every request sends its own `X-Correlation-Id` (UUID) through the existing wrapper.

| Situation | Source / status | UI rendering | Hooks |
|---|---|---|---|
| Studio role gate miss | UI (no request) | `AccessRefused` naming the required roles | `access-refused` |
| Cedar deny on read or action | API 403 | `AccessRefused` with TMF `reason` + correlation id; no order/plan/fallout/project data rendered | `access-refused-reason`, `access-refused-correlation-id` |
| Unknown order (no plan and no order status) | API 404 on `listProcessFlow`/`retrieveOrderStatus`/`retrieveProcessFlow` | `order-not-found` EmptyState naming the order id; no fabricated graph/status | `order-not-found` |
| Unknown project | API 404 on `getCustomerProject` (rethrown `ApiError`; `project.isSuccess` false, sites/milestones disabled) | `project-not-found` EmptyState naming the project id | `project-not-found` |
| Plan exists, order-status projection missing | API 404 on `retrieveOrderStatus` | graph renders; note that order status is unavailable | `order-status-unavailable` |
| Action on resolved task, post-PONR compensate, state conflict | API 409 (`reason` e.g. `Conflict`) | action banner with `reason`, message and correlation id; dialog closes; queue/order/plan invalidation refreshes the projection (resolved task leaves) | `fallout-action-error`, `fallout-action-error-reason`, `fallout-action-error-correlation-id` |
| Action on an unknown task | API 404 | same banner (reason + correlation id); queue refresh | same |
| Action forbidden | API 403 | same banner showing refusal reason + correlation id; item remains in the open queue (projection unchanged) | same |
| Projection read failure / VP outage at the API | API 503 or 500 (VP outage ⇒ 503; no data disclosed) | `ErrorState` with TMF message, correlation id, Retry (refetch failed queries) | `error-state`, `error-correlation-id`, `error-retry` |
| Validation failure / missing `Idempotency-Key` | API 400 | `ErrorState`/banner with TMF message and correlation id (the UI validates and always sends a key, so this is defensive) | `error-state` / action banner |
| Unauthenticated / expired token | API 401 | error state with TMF reason + correlation id; `AuthProvider` silent renew continues, a failed refresh signs out (existing) | `error-state` |
| Non-TMF gateway error (502/504/HTML) | API Gateway / proxy | `parseTmfError` yields `code: Unknown`, `reason: unknownError`, message `Request failed (<status>)`, correlation id from header when present; `ErrorState` with Retry | `error-state` |
| Network failure (fetch rejects) | browser | `ErrorState` "Could not reach the API." with Retry, no correlation id | `error-state` |
| Action accepted (200, incl. idempotent resubmission) | API 200 `FalloutTask` | dialog closes; banner clears; status message; queue/order/plan invalidation | `fallout-action-status` |

Precedence when several queries of one view fail: a 403 (`isAccessRefused`) on any query wins → `AccessRefused` and no data sections; else the view's not-found condition (order: lookup empty and status null; portal: `useProject` `ApiError` with status 404) wins over errors; else the first non-404 `ApiError` renders the error state with its correlation id and Retry refetches every failed query. `reason` is always shown on 403/409 refusals; `message` when present; the correlation id is always shown when the response carried one. The `X-Correlation-Id` request header/response echo and idempotency behaviour are the delivered platform contracts and are not re-mapped by the UI.

### Test design hooks

**Test levels and locations:** UI components/hooks in `apps/studio/src/test/*.test.tsx` and `apps/project-portal/src/test/*.test.tsx` (Vitest + Testing Library + axe); shared module/components in `packages/ui-kit/src/__tests__/*.test.tsx`; Playwright e2e in `tests/e2e/` (gated skip pattern as the existing suites). Command: `npm run test -w apps/studio`, `npm run test -w apps/project-portal`, `npm run test -w @galaxy/ui-kit`, `npx playwright test`. Coverage ≥ 80 % lines on the three changed packages, error paths included. Test naming per `galaxy-testing`: `test`/`it` described by capability, requirement and scenario slug (table below).

**Seed data and fixtures (test helpers):**
- Studio `apps/studio/src/test/helpers.tsx` (extended): `fakeOrchestrationClient` (GET/POST dispatch by path, records `{method, path, query, body, headers}`, throws `ApiError` from `{error}` results, mirrors the auth-fetch wrapper), `fakeStudioClients`/`fakeClients` gain the `orchestration` member; `renderStudioProviders(ui, {user, clients, transport, endpoint})` and `renderStudioRoute(path, opts)` (memory-history router over the real `routeTree`, like the Portal helper).
- Portal `apps/project-portal/src/test/helpers.tsx` (extended): `fakeTransport` gains `emitState(state)`, optional `onStateChange` support and `failNextConnect`; `siteFixture`, `milestoneFixture`; `renderRoute` already renders the real route tree.
- Shared fixtures (in the app helpers or a test-only module): `processFlowFixture`, `jobFixture`, `orderStatusFixture`, `falloutTaskFixture`, `siteFixture`, `milestoneFixture`, `projectFixture`; `liveEventFixture({id, type, subject, orderId, correlationId, data})` producing the pinned channel payload mapped to `LiveEvent`. Seed values mirror the spec GIVENs: Studio order `po-1` plan `plan-po-1` generation 2, jobs `pi-1` completed, `pi-2` waiting (`ponr: true`, `pastPONR: false`, `jeopardy: true`), `pi-3` pending `dependsOn: [pi-2]`; order status `po-1` active, jeopardy true, total 3, completed 1, failed 0; `po-2` plan active with jeopardy; fallout `ft-2` (po-1 / pi-2 / "Activate security" / `adapter-timeout` / 3 attempts, open), `ft-4` (po-2 / pi-4 / "Design connectivity" / `callback-timeout` / 1 attempt, open), `ft-1` resolved, `pi-6` `pastPONR: true`, `pi-4` with pending dependant `pi-5`, `pi-7` without a task (fallout-live event). Portal: `proj-1` sites `site-a` (OTT Security completed, DIA inProgress) and `site-b` (OTT Security pending), milestones `ms-2` (due `2027-03-31T00:00:00Z`, pending, jeopardy, reason "Order item oi-9 is in jeopardy") and `ms-1` (achieved `2027-02-20T10:00:00Z`), `proj-2` no sites, `proj-9` another customer (403).
- Event fixtures: the seven orchestration CloudEvents envelopes, the two product-ordering envelopes and the three project-management envelopes with `id` (dedupe key), `subject`, `correlationid`, `orderid` and `data.event` bodies as published.
- Fake WebSocket (`FakeWebSocket implements WebSocketLike`) for protocol tests: captures URL + protocol list, `send` frames, emits `open`, `message` frames (`connection_ack`, `ka`, `subscribe_success`, `subscribe_error`, `data`, `connection_error`), `close`, `error`; no timers except injected/fake timers for the keep-alive watchdog and reconnect backoff (`reconnectDelaysMs: [0]` or `vi.useFakeTimers()`).
- Simulator controls: none new; e2e uses the delivered CPQ/Cosmos/OSO simulators and seed APIs (or route interception for the no-live leg); `GALAXY_STUDIO_BASE_URL`/`GALAXY_PORTAL_BASE_URL` + `GALAXY_E2E_USERNAME`/`GALAXY_E2E_PASSWORD` (+ `GALAXY_E2E_ORDER_ID`/`GALAXY_E2E_PROJECT_ID`) gate the new specs; the live-channel e2e leg skips unless `VITE_APPSYNC_EVENTS_URL` is configured.

**Key behavioural assertions:**
- *Live within the test (no timers):* render the open view with `fakeTransport`; `emit(event)`; assert the query was invalidated and the fake client re-read; `waitFor` the new projected value in the same tree (no remount/reload).
- *Redelivery:* emit the same event object with the same `id` twice; assert one invalidation/refetch and unchanged display. *Other order/project:* emit an event for `po-2`/another project while `po-1`/`proj-1` is open; assert no new API calls for `po-1`/`proj-1` keys and unchanged display.
- *No endpoint:* render with `endpoint: null`; assert `live-stale-banner` visible from first load with `data-reason="not-configured"`, every new query configured with `refetchInterval === FALLBACK_POLL_MS`, and `FALLBACK_POLL_MS >= 30_000`. *Lost connection:* `emitState('disconnected')` → banner appears (`data-reason="disconnected"`), last rows remain; `emitState('connected')` (or reconnect via `connect`) → indicator `data-state="connected"`, updates resume; assert reconnect backoff schedule with injected delays.
- *Portal 404 and list results:* `useProject` surfaces a 404 as a rethrown `ApiError` (status 404, reason/correlation id preserved; not `data: null`), `project.isSuccess` is false so `useProjectSites`/`useProjectMilestones` stay disabled (zero site/milestone calls on an unknown project), and the view renders `project-not-found` from the `ApiError` status; `useProjectSites`/`useProjectMilestones` return `ProjectionListResult<T>` with rows in API order and `totalCount` from `X-Total-Count` (`null` when absent/malformed), and the footer note appears only when `totalCount` exceeds the returned rows.
- *Fallout:* assert the `POST` body `{action}` and header `Idempotency-Key` presence; the same confirmation submitted twice carries the same key; a dismiss sends no POST; compensate trigger exists only for `pastPONR === false`; 409/403/404 error results render `fallout-action-error` with the reason and correlation id and trigger a queue refetch; the job map resolves step names from the plan-item projection and shows "—" (and hides compensate) while missing.
- *Protocol conformance (ui-kit):* constructor URL + `['aws-appsync-event-ws', 'header-<base64url({host, Authorization: jwt})>']`; no API key anywhere; `connection_init` frame has no token; `subscribe` frames use `channel` + `authorization`; `data.event` JSON strings map to `LiveEvent` (`id`, `type`, `subject`, `data`, `correlationId`, `orderId`); `ka` watchdog closes; `close`/`error` invoke `onStateChange('disconnected')`; re-subscription after reconnect; and `subscribe_error` is subscription-scoped (LLD-D8) — the socket stays open, `state()` stays `connected`, `onStateChange('disconnected')` is not called, `data` frames for the refused id are ignored, other channels keep receiving, the provider stays `connected` with no new socket or reconnect scheduled, and the refused channel is re-subscribed once only on the next socket after a genuine close (the tests that previously asserted `subscribe_error` ⇒ `disconnected` are rewritten to this behaviour).
- *Accessibility:* axe (`wcag2a`, `wcag2aa`, `wcag21a`, `wcag21aa`, `wcag22aa`) on `PlanGraph`, `AccessRefused`, the Studio screens (including an open fallout dialog), and the Portal status view; status assertions check label text and `data-tone` (not colour).
- *Security assertions:* extend the existing source-walk no-API-key test to `packages/ui-kit/src` and `apps/studio/src`; assert no `dangerouslySetInnerHTML` in the new views; assert order-id validation rejects empty, whitespace, `/`, `?`, `#`, `.`, `..` and leading/trailing dots without issuing a request, and accepts UUID-style and `po-1`-style ids; assert the identifier reaches the generated client's encoded path/query param (no hand-built URL string); assert `orderChannel`/`projectChannel`/`userChannel` return `null` (no subscribe frame) for `-`-leading, `-`-trailing, lone `-`, 51-character and slash-containing segments and return the channel path for a valid UUID/`po-1` segment; assert `userChannel('pm-1') === '/users/pm-1/followups'` (omitted suffix defaults to `followups`), an explicit valid suffix is honoured, and an invalid/empty `userId` or `suffix` returns `null`; assert no tokens are written to storage.
- *Traceability for `factory/test-report.md`:* the test-engineer maps the scenarios below to the passing test names; the component/unit tests cover every scenario without a deployed backend, the Playwright specs add the two critical flows (Studio order/fallout, Portal status) and the dev no-live leg.

**Scenario → test mapping (37 scenarios).**

| Capability | Requirement | Scenario | Planned test(s) (level) |
|---|---|---|---|
| studio | Order-operations screen shows an order's plan graph from status projections | Selecting an order from the plan list opens its plan graph | `studio__order_ops_plan_graph__select_order_from_list` (component: OrdersScreen list shows po-1 state/jeopardy, open link → order detail renders graph) |
| studio | same | Plan graph shows items, dependencies, states, point of no return and generation | `studio__order_ops_plan_graph__shows_items_dependencies_ponr_generation` (component: plan graph + status panel assertions on counts/PONR/dep/generation badges) |
| studio | same | Status is read from status projections only | `studio__order_ops_plan_graph__reads_projections_only` (component: fake-client call allowlist — only `processFlow`, `orderStatus`, `falloutTask`, `job` reads; no execution path exists; displayed states equal responses) |
| studio | Order-operations screen gates access and reports load failures | User without the order-operations role is refused with no data | `studio__order_ops_gate__role_refused_no_reads` (component: groups `catalogManager` → `access-refused`, zero fake-client calls, no rows/graph) |
| studio | same | A platform refusal renders as access refused | `studio__order_ops_gate__server_403_access_refused` (component: 403 `Forbidden`/`corr-3` → `access-refused-reason`/`-correlation-id`, no data) |
| studio | same | A projection failure renders a retryable error with its correlation id | `studio__order_ops_gate__projection_503_error_retry` (component: 503 `corr-9` → `error-correlation-id` `corr-9`, Retry triggers a second read) |
| studio | same | An order with no plan renders a not-found state | `studio__order_ops_gate__order_not_found` (component: empty lookup + 404 status → `order-not-found` naming the order, no graph) |
| studio | Plan graph, order status and fallout queue update live from events | A plan-item completion updates the graph live | `studio__order_ops_live__plan_item_completed_live` (component: emit `PlanItemStateChangeEvent` completed → `pi-2` completed, no reload) |
| studio | same | A dependent item starting updates the graph live | `studio__order_ops_live__dependent_item_running_live` (component: emit `PlanItemStateChangeEvent` running for `pi-3` → `running`) |
| studio | same | Jeopardy is raised and cleared live | `studio__order_ops_live__jeopardy_raised_cleared_live` (component: `PlanJeopardyRaisedEvent` → item+order jeopardy label/icon; `PlanJeopardyClearedEvent` → cleared) |
| studio | same | A fallout event adds the item to the fallout queue live | `studio__order_ops_live__fallout_event_adds_queue_live` (component: order page + order-scoped queue, emit `PlanItemFalloutEvent` for `pi-7` → queue row with step name from `job[]` + `adapter-timeout`, graph `fallout`) |
| studio | same | A redelivered event leaves the display unchanged | `studio__order_ops_live__redelivered_event_unchanged` (component: same `id` twice → single refetch, `pi-2` once as completed) |
| studio | same | An event of another order changes nothing | `studio__order_ops_live__other_order_event_no_change` (component: po-1 open, emit po-2 event → no po-1 key refetched, display unchanged) |
| studio | same | A screen with no live connection shows the stale banner from first load | `studio__order_ops_live__no_endpoint_stale_banner_first_load` (component: `endpoint: null` → banner with `data-reason="not-configured"` on first load; poll interval 30 000 asserted) |
| studio | same | A lost live connection shows a stale banner and slow refresh | `studio__order_ops_live__lost_connection_stale_banner_and_reconnect` (component: `emitState('disconnected')` → banner + last status kept + 30 s poll; reconnect → `live-indicator` connected, updates resume) |
| studio | Fallout queue applies confirmed retry, skip and compensate actions | Fallout queue lists open tasks across orders only | `studio__order_ops_fallout__global_open_queue_only` (component: global queue lists `ft-2` and `ft-4` from both orders with step/reason/attempts, `ft-1` absent) |
| studio | same | Retry is applied once after confirmation | `studio__order_ops_fallout__retry_confirmed_once` (component: confirm → one POST with `Idempotency-Key` + `{action:'retry'}`, queue refresh, event `pi-2` running; audit-once is the existing orchestration handler test) |
| studio | same | Dismissing the confirmation sends no action | `studio__order_ops_fallout__dismiss_sends_nothing` (component: skip → dismiss → no POST; `ft-2` still listed) |
| studio | same | Skip releases dependent items | `studio__order_ops_fallout__skip_releases_dependents_live` (component: confirm skip for `ft-4` → POST skip; emit `pi-4` skipped + `pi-5` running → graph updated, `ft-4` leaves queue) |
| studio | same | Compensate is offered only before the point of no return | `studio__order_ops_fallout__compensate_offered_pre_ponr_only` (component: trigger present for `ft-2` (`pastPONR:false`), absent for `ft-6` (`pastPONR:true`); confirm compensate → POST; emit compensating/compensated → graph, queue clears) |
| studio | same | A refused action shows the error and refreshes the queue | `studio__order_ops_fallout__conflict_shown_queue_refreshed` (component: 409 `Conflict`/`corr-4` → banner with reason+corr, queue refetched, `ft-2` gone) |
| studio | same | A forbidden action leaves the item in fallout | `studio__order_ops_fallout__forbidden_shown_item_stays` (component: 403 `Forbidden`/`corr-5` → banner; queue refetch still lists `ft-2`) |
| studio | same | Duplicate confirmation does not act twice | `studio__order_ops_fallout__same_key_resubmitted_once` (component: same pending confirmation submitted twice carries the same `Idempotency-Key`; server-side idempotent replay is the existing orchestration contract test) |
| project-portal | Project status view shows sites, services and milestones from projections | Project shows per-site service status | `portal__project_status_view__sites_and_services` (component: `site-a` rolled-up + two services with status labels/icons, `site-b` pending) |
| project-portal | same | Milestone due date, state and jeopardy reason are shown | `portal__project_status_view__milestone_due_state_jeopardy_reason` (component: `2027-03-31`, in-jeopardy badge/icon, reason naming `oi-9`) |
| project-portal | same | An achieved milestone and completed services are shown | `portal__project_status_view__achieved_milestone_completed_services` (component: services completed, `ms-1` achieved + achieved date) |
| project-portal | same | Status is read from the project projections only | `portal__project_status_view__reads_projections_only` (component: fake-client call allowlist — `customerProject`, `projectSite`, `milestone` only; no orchestration path; displayed states equal responses) |
| project-portal | Project status view reports empty, failed and refused loads explicitly | A project with no sites shows an empty state | `portal__project_status_states__no_sites_empty` (component: `project-sites-empty`, no fabricated services/statuses) |
| project-portal | same | A projection failure shows a retryable error with its correlation id | `portal__project_status_states__sites_503_error_retry` (component: site read 503/`corr-7` → `error-correlation-id` `corr-7`, Retry re-reads) |
| project-portal | same | An unassigned customer's project is access refused | `portal__project_status_states__unassigned_customer_refused` (component: project read 403 → `access-refused`, no project/site/service/milestone data, no site/milestone calls) |
| project-portal | Project order and site status updates live without a reload | A service moving to in progress updates live | `portal__project_status_live__service_in_progress_live` (component: emit `ProductOrderStateChangeEvent` → `site-b` + service in progress, no reload) |
| project-portal | same | A milestone entering jeopardy appears live | `portal__project_status_live__milestone_jeopardy_live` (component: emit `MilestoneStateChangeEvent` jeopardy true → badge/icon/reason; cleared → removed) |
| project-portal | same | Completion appears live | `portal__project_status_live__completion_live` (component: emit `ProductOrderStateChangeEvent` completed + `MilestoneStateChangeEvent` achieved → service completed, milestone achieved + date) |
| project-portal | same | A redelivered event leaves the display unchanged | `portal__project_status_live__redelivered_event_unchanged` (component: same `id` twice → one refetch, unchanged display) |
| project-portal | same | An event of another project changes nothing | `portal__project_status_live__other_project_event_no_change` (component: proj-1 open, other project's event → no proj-1 key refetch, no other-customer data) |
| project-portal | same | A view with no live connection shows the stale banner from first load | `portal__project_status_live__no_endpoint_stale_banner_first_load` (component: `endpoint: null` → banner first load; poll interval 30 000) |
| project-portal | same | A lost live connection shows a stale banner and slow refresh | `portal__project_status_live__lost_connection_stale_banner_and_reconnect` (component: disconnect → banner, last status kept, 30 s poll; reconnect → live indicator + updates resume) |

**Playwright e2e (gated):** `tests/e2e/studio-order-operations.spec.ts` (open `/operations/orders`, select an order, verify plan graph and order status from projections; if `VITE_APPSYNC_EVENTS_URL` is configured, live item completion and a confirmed fallout retry; otherwise no-live stale banner asserted; skip without `GALAXY_STUDIO_BASE_URL`/credentials/order id) and `tests/e2e/portal-project-status.spec.ts` (link from project detail, sites/services/milestones rendered, stale banner on the no-live leg; skip without `GALAXY_PORTAL_BASE_URL`/credentials/project id). Test hooks follow the `data-testid` tables above.
