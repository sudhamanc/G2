# ADR-0034: Live-update channel interface, per-subscriber authorization and provisioning ownership for the vertical-slice UI

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory HLD stage: `add-vertical-slice-ui`; resolves board red-flag m-2843 and validator advisory IA-1)
- **Change:** `add-vertical-slice-ui` (roadmap #8b)

## Context

The `studio` and `project-portal` spec deltas of this change require in-place
live updates when events are delivered on the live channel, with a live
indicator while connected and a stale banner otherwise — including from first
load when no live connection is configured — plus a guaranteed fallback that
re-reads the event-fed projections **at most every 30 s** (`FALLBACK_POLL_MS`).

Delivered state:

- The orchestration and project-management projections and their read APIs
  exist and are contract-published; the React shells (`apps/studio`,
  `apps/project-portal`) exist; the Portal already has a **config-optional**
  AppSync Events transport (`VITE_APPSYNC_EVENTS_URL`, `transport.ts`),
  subscribing with the caller's Cognito JWT to the AppSync Events Lambda
  authorizer and never with a shared API key (threat-model TM-6, board
  m-1628/m-1630).
- **AppSync Events is config-optional and not provisioned** (`infra/lib/
  notifications-stack.ts:75-78`): there is no AppSync Events Event API, no
  event→channel bridge and no authorizer Lambda in the repo. The **pinned
  authorizer contract covers only `/users/{userId}/*` and
  `/projects/{projectId}`** (`apps/project-portal/src/lib/events/transport.ts:8-11`).
  The notifications component's AppSync publisher is config-optional and
  publish-side only (shared API key in Secrets Manager, never client-side).
- This change's declared build scope is **frontend-only** (`apps/*`,
  `packages/ui-kit`, `packages/api-clients`, `tests/e2e`) and the proposal
  lists event fan-out, a bridge backend and live-channel infrastructure as
  **out of scope** — "no new AWS resources". Its Assumptions state that where
  no live endpoint is configured the views fall back to the 30-second
  projection refresh with the stale banner.
- **IA-1 (validator):** project-management's `refresh_rollup`
  (`services/project-management/src/project_management/projection.py:508-572`)
  writes a ProductOrderStateChangeEvent-driven site/service roll-up into the
  projection but emits an outbox event **only when the milestone transitions
  to `achieved`**. The Portal spec's "a service moving to in progress updates
  live" therefore depends on routing `ProductOrderStateChangeEvent` itself to
  `/projects/{projectId}`.
- The orchestration→project-management milestone-jeopardy seam is unwired
  (orchestration `PlanJeopardy*` carry a `planItem` body; the PM consumer
  expects `{orderId, orderItemId, jeopardy, reason, at}` and subscribes only
  to `component=product-ordering` and `component=integration-hub`); the human
  decision m-2893 keeps milestone jeopardy display-only with the seeded
  forward-seam signal and schedules the reconciliation in
  `wire-walking-skeleton-demo` (row 9).

## Decision

1. **Client wiring now, infrastructure later.** This change wires the client
   side of the live channel in both apps (config-optional, shared module) and
   **accepts the spec-defined no-live-connection path — stale banner from
   first load + projection re-read at most every 30 s — as its dev/demo leg**.
   No AppSync Events API, bridge or authorizer is provisioned here.
2. **Provisioning ownership.** The AppSync Events Event API, the
   event→channel bridge and the authorizer extension are owned by the next
   change — `wire-walking-skeleton-demo` (roadmap row 9) or a dedicated
   live-channel infrastructure change. The following contract is **normative**
   for that change; the frontend is built against it — with the wire codec
   already speaking the current AppSync Events Event API protocol, corrected in
   this change (see Amendment) — so when the provisioning lands the only
   frontend-side action is setting `VITE_APPSYNC_EVENTS_URL` and rebuilding the
   SPA:
   - **Channels:** `/orders/{orderId}` (Studio, one product order;
     `{orderId}` = product order id), `/ops/fallout` (Studio, the global
     open-fallout signal across orders), `/projects/{projectId}` (Portal,
     existing), `/users/{userId}/*` (existing, unchanged).
   - **Fan-out map** (bridge consumes hub events and publishes to channels):
     - every `galaxy.orchestration.*` event → `/orders/{orderid}` (the
       CloudEvents `orderid` extension is present on all seven events);
     - `PlanItemFalloutEvent` and `PlanItemStateChangeEvent` additionally →
       `/ops/fallout` (a fallout entry appears; an item leaving fallout
       invalidates the queue);
     - `galaxy.product-ordering.ProductOrderStateChangeEvent` and
       `CancelProductOrderStateChangeEvent` → `/projects/{projectId}`, with
       order → project resolved through the project-management read surface
       pinned in the Amendment (a read-only `orderId` filter on `listMilestone`,
       added by the provisioning change — the bridge must not read the
       `project_order` table directly; the live site/service update does **not**
       depend on project-management emitting a site roll-up event — IA-1);
     - `galaxy.project-management.CustomerProjectCreateEvent`,
       `CustomerProjectStateChangeEvent` and `MilestoneStateChangeEvent` →
       `/projects/{projectId}` (project events: envelope `subject` is the
       project id; milestone events: resolve milestone → project via
       `getMilestone/{id}` → `customerProjectId`).
   - **Channel payload:** the CloudEvents envelope `id`, `type`, `subject`,
     the event body (`data.event`) and the `correlationid`/`orderid`
     extensions; the frontend `LiveEvent` gains the envelope id additively.
   - **Per-subscriber authorization** (AppSync Events Lambda authorizer,
     invoked on connect and on subscribe, receiving the token as
     `authorizationToken` from the WebSocket subprotocol `Authorization` field
     on connect and from the `subscribe` authorization object): verify the
     Cognito access token (RS256/JWKS, issuer, audience, expiry,
     `token_use=access`); deny a missing/invalid/expired token;
     `/users/{userId}/*` → token `sub` ==
     `{userId}`; `/projects/{projectId}` → assigned-customer coverage
     (program-manager union; admins pass) — both unchanged; **`/orders/{orderId}`
     and `/ops/fallout` → the caller's Cedar `viewOrchestrationData` decision,
     evaluated fail closed** (granted to `orderOperations` and
     `integrationEngineer`; `admin` traverses `adminFullAccess`) — the same
     authorization the orchestration read APIs enforce; `customerProjectManager`
     is refused; unknown paths, wildcards and malformed segments are denied.
     The shared AppSync events API key is **publish-side only** (bridge Lambda
     reads it from Secrets Manager, e.g. `galaxy/dev/appsync/events-api-key`)
     and never enters a frontend (m-1628/TM-6).
   - The bridge is a plain hub consumer (one SQS queue + DLQ per bridged
     producer component — the delivered per-consumer pattern), no durable
     execution, no new hub events (it publishes to AppSync only); its order →
     project resolution reads the project-management read API with its service
     principal.
3. **Authorization on a channel is never broader than the REST data
   authorization.** The orchestration projections carry no customer row key,
   so the Studio channels are role-gated by the same Cedar action that gates
   the REST reads, not customer-scoped; the REST read remains the enforcement.
4. **Data-flow discipline unchanged:** the projection is the source of truth.
   A channel event is a trigger to invalidate/re-read the projection; the
   client dedupes on the CloudEvent id, so a redelivered event cannot
   duplicate or regress the display.

## Consequences

- **Positive:** this change stays frontend-only, inside its declared write
  scope and deployable on its own; after this change's wire-codec correction
  (Amendment), enabling live delivery later is a configuration change
  (`VITE_APPSYNC_EVENTS_URL` + provisioned AppSync/bridge) with no further
  frontend code change; the new Studio channels get one pinned authorization
  contract that mirrors the REST decision and fails closed; the IA-1 fan-out
  requirement is fixed before the provisioner starts; no data-model, contract or
  event change in this change (the order → project read filter is owned by the
  provisioning change — Amendment).
- **Negative / risk:** until the owning change lands, dev/demo shows the stale
  banner from first load and converges at ≤ 30 s rather than "within a few
  seconds"; the row-8b "appear live" showcase moment depends on row 9 or the
  dedicated live-channel change. Mitigation: the client side, its channel map,
  the authorization rules and tests are delivered here, so the remaining work
  is provisioning only.
- **Neutral:** no AWS resource is created by this change (idle cost $0). The
  deferred AppSync Events Event API + bridge Lambda + SQS queues + Lambda
  authorizer are usage-billed and scale to zero (AppSync Events: connection
  minutes + messages; Lambda/SQS: per request) — **no hourly-charge service**
  and no VPC-bound service; `cdk-nag`, tagging and least-privilege roles are
  the provisioning change's responsibility.

## Alternatives

- **Provision the AppSync Events API, bridge and authorizer in this change** —
  rejected: contradicts the proposal's "no new AWS resources" and
  "live-channel infrastructure out of scope" statements and the declared
  frontend-only build scope; would require a product-analyst scope correction
  plus a backend/infra build (and its own review) inside an otherwise UI
  change.
- **Ship without any live-update wiring (fallback only, no transport)** —
  rejected: the specs' conditional live-update requirements would never be
  exercisable, and switching live on later would need another frontend change.
- **Poll faster than 30 s** — rejected: the galaxy-ui standard forbids it and
  it does not scale.
- **Embed the shared AppSync events API key in the frontend to subscribe** —
  rejected: any client could then subscribe to any channel (cross-order and
  cross-customer leak), the exact TM-6 / m-1628 vector.
- **Authorize the new channels by `cognito:groups` membership only** —
  rejected: drifts from the API's fail-closed Cedar decision (and ignores a
  policy-service outage); mirroring `viewOrchestrationData` keeps one decision.
- **Depend on project-management to emit a site/service event for the Portal
  live update** — rejected: `refresh_rollup` emits only milestone-achieved
  events (IA-1); routing `ProductOrderStateChangeEvent` to
  `/projects/{projectId}` is the pinned path.

## Amendment (2026-12-26 — LLD review; board m-3046, m-3049)

- **Wire protocol corrected in this change (m-3046).** The delivered Portal
  transport (`apps/project-portal/src/lib/events/transport.ts`) used a
  GraphQL-style codec — no WebSocket subprotocol, `connection_init` with
  `payload.token`, a GraphQL `subscription` query, and
  `payload.data.events.events` frames — which does **not** match the current
  AppSync Events Event API wire protocol (verified against the AWS docs,
  2026-12-26): WebSocket subprotocols `aws-appsync-event-ws` +
  `header-<base64url(JSON.stringify({host, Authorization: <token>}))>` (AWS_LAMBDA
  mode; `host` is the HTTP API host derived from the realtime host), optional
  `connection_init` (no payload) → `connection_ack{connectionTimeoutMs}` with
  `ka` keep-alives, `subscribe{type,id,channel,authorization}` →
  `subscribe_success`/`subscribe_error`, `unsubscribe`, and
  `data{type,id,event:[jsonString,...]}`; there is no GraphQL query subscription
  on the Event API. **The codec is corrected in this change** in the shared
  module (`packages/ui-kit/src/live/transport.ts`, re-exported by the Portal so
  existing imports resolve), and the old handshake test is rewritten to
  protocol-conformance assertions (the JWT-to-authorizer and no-API-key intent
  kept). `apps/project-portal` and `packages/ui-kit` are inside this change's
  declared frontend write scope; no contract, spec or infra change is involved.
  The provisioning change therefore only provisions (AppSync Events API, bridge,
  authorizer) and sets `VITE_APPSYNC_EVENTS_URL`. Everything else above —
  channels, fan-out, per-subscriber authorization, JWT to the authorizer, no
  API key in the frontend, config-optional transport, the ≤ 30 s fallback leg —
  stands.
- **Order → project resolution surface pinned (m-3049).** The published
  project-management contract has no order filter (`listMilestone` filters
  `customerProjectId`/`state`/`jeopardy`; `listProjectSite` filters
  `customerProjectId`; `listCustomerProject` filters
  `customerExternalId`/`state`), and the link lives in project-management's
  `project_order` table, which the bridge must not read directly (DSQL rule —
  never read another component's tables). **Pinned: the provisioning change adds
  a read-only `orderId` filter to `listMilestone`** (one milestone per order;
  returns `customerProjectId`) — an additive TMF630 filter on the
  project-management contract and read path, owned by that change — or an
  equivalent project-management order → project read. Milestone → project
  resolves via `getMilestone/{id}` → `customerProjectId`. The bridge calls the
  surface with its service principal; an unresolved event is dropped with a log
  line and no publish, and the ≤ 30 s projection re-read converges the no-live
  path. No frontend wiring depends on this.
