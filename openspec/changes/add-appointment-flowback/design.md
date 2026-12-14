# Design

## Context

See proposal.md — Why. Two delivered pieces this change extends:

- **`2026-12-11-add-project-reporting-and-appointments`** delivered the
  `appointment` resource (TMF646 v4 shape, `/tmf-api/projectManagement/v5`),
  its lifecycle (reschedule only while `initialized`; forward-only states;
  terminal states refuse patches), the two platform events
  `AppointmentCreateEvent` / `AppointmentStateChangeEvent`
  (`type = galaxy.project-management.<EventType>`,
  `source = urn:galaxy:project-management`, via the `project_outbox`), and
  assigned-customer scoping through the delivered Cedar actions
  `readProjectData` / `manageProjectData` (row-filtered collections,
  per-item decisions, fail closed).
- **`2026-12-08-add-integration-hub`** delivered the system registry
  (versioned, audited), the four outbound transports, JSONata mappings
  (versioned `proposed → active → retired`), and the callback receiver at
  `POST /callbacks/{systemId}` (per-entry HMAC with a 5-minute replay window
  or OAuth bearer; correlation-store lookup; 202 audit for unknown refs).
  That design explicitly decided the hub **emits no bus events** (its D13)
  and holds no outbox table — this change reverses both facts, scoped to
  inbound appointment notifications (ADR-0030).

Constraints that shape the approach (AGENTS.md §2, §5, §8): the envelope
contract **enforces** `source = urn:galaxy:<component>` at the publish
boundary (`services/event-hub/src/event_hub/publish.py`, `SOURCE_RE`) and
`type = galaxy.<component>.<EventType>`; bus rules match on source prefix
(`urn:galaxy:<component>`), so a consumer subscribes with a listener query
(`component`, `source`, `eventType`, `subject`, `orderid` — one value per
key). The event-hub outbox sweeper is table-driven (`GALAXY_OUTBOX_TABLES`,
per-table fault containment) and the outbox row schema is fixed. Publish is
authorized by a Cedar `publishEvent` decision bound to the claimed
`sourceComponent` — a component can only publish as its own source. The
registry enum extension precedent is the delivered migrations
`0013–0015` (drop/recreate the kind CHECK to add `agreement`). DSQL:
`text` + CHECK enums, `CREATE UNIQUE INDEX ASYNC` for natural keys, typed
columns for anything filtered, no `CREATE TYPE`. Everything stays
`us-east-2`, no VPC, no hourly-charged services. Parallel wave: changes
#15/#16/#18 touch `project-management` concurrently — this design is
additive everywhere (new columns, new table, new consumer entry, new queue;
no delivered requirement, route or handler is modified).

## Goals / Non-Goals

**Goals:**

- A hub-side **inbound notification ingress**: a per-system endpoint that
  authenticates deliveries with the delivered callback rules, maps the
  vendor payload to the internal appointment shape through the system's
  **active** notification mapping (no redeploy), and publishes exactly one
  TMF646 event per accepted notification under the hub source — making the
  hub an event producer for the first time, with the platform's outbox +
  sweeper guarantee (ADR-0030).
- **Idempotent PM-side ingestion** into the single appointment view: one
  record per (system id, external reference), source attribution, forward-only
  lifecycle flowback, rejection-and-audit paths, unchanged scoping, and the
  PM's own announcement events for downstream live views (ADR-0031).
- The demo mechanism: the flowback path is exercisable through a registered
  external-fulfillment entry with no platform deploy; simulators are a
  demonstration aid, not a requirement (proposal Assumptions).

**Non-Goals:**

- Outbound booking (Galaxy → external tool), two-way calendar sync, polling
  reconciliation, jeopardy/fallout treatment of appointments, calendar
  invites or appointment notifications (email/SMS) — all out of scope per the
  proposal.
- Any change to delivered appointment, hub, callback or event behavior for
  **natively booked** appointments or delivered hub operations
  (parallel-wave additive-only constraint).
- New UI screens, new MCP tools or agent work (proposal scope).
- A simulator build — the fulfillment simulators are roadmap skeleton #8;
  this change specifies platform behavior only and records the demo
  dependency (Risks).

## Decisions

- **D1 — Inbound appointment notifications are a new hub ingress path,
  distinct from the correlated callback receiver: `POST
  /notifications/{systemId}`, authenticated with the entry's existing
  callback verification config (HMAC, timestamped, 5-minute replay window, or
  OAuth bearer per entry), with no correlation lookup.** A callback resolves
  *waiting work* via `systemId#externalRef`; an appointment notification is
  unsolicited — nothing waits on it — so it must not enter the correlation
  store (where an unmatched ref would take the delivered 202-audit path and
  never publish). Same auth helpers, same rejection semantics (unregistered
  system → 404; unsigned/stale → error; both logged with the correlation id),
  different processing. → **ADR-0030**. *Alternative rejected:* reusing
  `POST /callbacks/{systemId}` with a discriminator — rejected because it
  overloads one route with two lifecycles (complete-a-wait vs announce-a-fact)
  and would make the delivered callback scenarios harder to reason about.

- **D2 — The registry gains a small additive inbound-notification declaration,
  and mappings gain a third direction `notification`.** The proposal's
  assumption "no registry model change is needed" does not hold: the delivered
  operation vocabulary (`method`, `path`, completion mode
  `callback|sync|poll`, mapping refs, external-ref path) describes calls the
  hub *makes*, and the mapping `direction` CHECK is `request|response`. The
  registry entry gains an optional inbound-notification declaration (one
  notification channel per system in v1, naming its mapping); the mapping
  lifecycle (`proposed → active → retired`, activation without redeploy) is
  reused unchanged, so the spec's "mapping update takes effect without
  redeploy" scenario holds. Extending the `direction` CHECK follows the
  delivered enum-extension precedent (hub migrations 0013–0015 dropped and
  recreated the kind CHECK to add `agreement`). Existing entries remain valid
  (the declaration is optional) — no delivered requirement changes. Raised on
  the board against m-1484 assumption 1. *Alternative rejected:* expressing
  the channel as an operation with completion mode `callback` — rejected in D1
  (wrong route semantics).

- **D3 — The hub becomes an event producer, scoped to flowback notifications,
  through the platform's publish path: a `hub_outbox` table (delivered outbox
  schema) registered in `GALAXY_OUTBOX_TABLES`, the event-hub publish
  boundary (`POST /publish`, M2M), and a publisher binding for
  `integration-hub` (M2M client + Cedar `publishEvent` permit with
  `sourceComponent=integration-hub`).** The envelope is the platform
  convention: `type = galaxy.integration-hub.AppointmentCreateEvent |
  AppointmentStateChangeEvent`, **`source = urn:galaxy:integration-hub`** —
  the boundary regex `^urn:galaxy:[a-z0-9-]+$` *rejects* the proposal's
  literal `galaxy.integration-hub`, so the board decision's source is adopted
  in its enforced form (same intent: hub-as-source disambiguates from
  project-management's own events; the `type` keeps the
  `galaxy.integration-hub.<EventType>` shape). `subject` = the external
  appointment reference (the only stable id at publish time; the Galaxy
  appointment id is assigned downstream), extensions `systemid`,
  `externalid`, `correlationid` (the delivery's correlation id); no `orderid`
  (the event names contain no `Order` — the delivered deterministic rule).
  → **ADR-0030**.

- **D4 — Exactly-once publication: dedupe on the notification identity
  triple (system id, external reference, notification id) with a unique key
  on the hub's notification audit table, committed in the same DSQL
  transaction as the `hub_outbox` row.** A re-delivered identical notification
  hits the unique key inside the transaction and is acknowledged without a
  second event; the outbox + sweeper guarantee that an accepted notification's
  event is published even if the immediate publish fails. The notification id
  is extracted by the active mapping (a system that sends no explicit id has
  its mapping derive a stable identity — LLD). Response ordering: commit →
  publish → accept-status response; a publish failure answers retryable 5xx
  and the retry converges on the same single event (the dedupe row already
  exists, the outbox row is unpublished and either republished by the retry
  path or by the sweeper — the LLD pins the exact branch).

- **D5 — PM-side ingestion runs on a new dedicated delivery path: a
  deploy-time hub listener registration (query `component=integration-hub`)
  delivering to a new pre-provisioned `project-management-flowback` queue
  (+ DLQ, `maxReceiveCount` 5), consumed by a new flowback consumer entry —
  the delivered product-ordering consumer, its queue and its bus rule are
  untouched.** The listener pattern is the delivered one (registered
  idempotently at deploy). The consumer dedupes on `data.eventId` via the
  platform dedupe table with its own consumer id, resolves the project and
  site references inside the DSQL transaction, and dispatches to a pure
  flowback policy module. A listener query carries one value per key, and
  `component=integration-hub` future-proofs the channel: unknown future
  integration-hub event types are deduped + logged with no behavior (the
  delivered consumer's existing pattern). *Alternative rejected:* extending
  the existing queue's rule + consumer — rejected for parallel-wave
  safety (#15/#16/#18 touch this component) and failure isolation (a poison
  flowback message cannot stall order-event consumption).

- **D6 — One record per external appointment, matched by (system id, external
  reference): `project_appointment` gains additive source-attribution columns
  (`source` native|external, `source_system_id`, `source_external_ref`, all
  nullable/typed, with a `CREATE UNIQUE INDEX ASYNC` on
  `(source_system_id, source_external_ref)` as backstop) and additive
  readOnly response fields; the list/get endpoints serve both sources
  unchanged.** Matching happens inside the ingestion transaction (find by
  triple-prefix → create or update), so a redelivered or re-sent create with
  a *new* notification id still updates the same record instead of
  duplicating it. The unique index is a backstop, not the primary mechanism
  (async index build lag). → **ADR-0031**.

- **D7 — Externally sourced records follow a flowback transition policy, not
  the native one: forward-only TMF646 state machine, and reschedules
  (time window, place, participants) applied while `initialized` or
  `confirmed`.** The spec requires it — the reschedule scenario applies a new
  time window to a `confirmed` record, which the native rule (reschedule only
  while `initialized`, ADR-0018) would refuse with 409. The external system
  owns its own calendar, so it may reschedule a confirmed appointment; the
  native rule stays exactly as delivered for native records (proposal:
  "lifecycle patch rules for natively booked appointments are unchanged").
  A reschedule notification for a **terminal** record (completed/failed/
  cancelled) is refused as a rejected flowback with a reason — the bounded
  reading of "across the TMF646 states" (the spec scenarios do not cover
  terminal reschedules; refusing matches the native terminal-state behavior
  and prevents resurrecting finished visits). Backward state transitions
  (e.g. `completed → confirmed`) are refused and recorded as rejected
  flowbacks, per the spec. → **ADR-0031**.

- **D8 — Native-side mutation of externally sourced appointments is refused:
  `PATCH`/cancel of an external record answers 409 (`StateConflict`, reason
  naming the external ownership), commits nothing, publishes no event, and is
  logged.** The external system is authoritative for its own appointments
  (proposal Out of scope wording); accepting native edits would create two
  writers on one record with divergent truth. No delivered scenario is
  violated — none involves an external record (they did not exist) — and the
  delivered rules for native records are bit-for-bit unchanged. Recorded as a
  traceability gap for the analyst on the board: the behavior deserves an
  ADDED requirement (or an explicit design-only disposition) so the test
  traceability matrix can cover it; non-blocking. → **ADR-0031**.

- **D9 — Announcements: PM publishes `AppointmentCreateEvent` exactly once
  (first successful ingestion of an external appointment, not yet announced)
  and one `AppointmentStateChangeEvent` per applied state change, through the
  delivered `project_outbox` (`type = galaxy.project-management.<EventType>`,
  `source = urn:galaxy:project-management`, appointment id as subject) — the
  delivered event machinery, unchanged.** An applied **reschedule** publishes
  nothing (it is neither a first ingestion nor a state change; this matches
  the delivered native reschedule semantics — "a reschedule is not a state
  change" — and the requirement's own enumeration); rejected flowbacks publish
  nothing (the outbox row is written only inside the successful transaction).
  The inbound event's `correlationid` is carried into the PM events, so one
  notification traces end to end (§8.5).

- **D10 — Rejected flowbacks are audited in a new PM-owned table
  `project_flowback_rejection` (typed columns, async indexes), not in
  `audit_record`.** Change #18 (`add-entity-audit-trail`) is building the
  per-component `audit_record` trail concurrently but is **not delivered**;
  this design cannot depend on an undelivered table (parallel-wave
  constraint). The new table records: source system id, external reference,
  appointment id (nullable — an unresolvable project has none), the triggering
  event id, a non-empty reason code + message, and the correlation id. When
  #18 lands, mirroring rejections into `audit_record` is a trivial additive
  follow-up (recorded in Risks). The async-path reading of the spec's
  "reject with a 4xx TMF-shaped error" is recorded: there is no HTTP
  responder on an event-consumer path (the hub already acknowledged the
  delivery), so the rejection is expressed as a TMF-`Error`-shaped outcome
  (non-empty `code` + `reason`) stored in the audit row and structured logs;
  the event is acked (a permanent rejection is never retried into a double
  effect — the delivered error-classification pattern). Flagged to the
  analyst on the board (wording only, non-blocking).

- **D11 — Scoping is unchanged: external records inherit the delivered
  `readProjectData` / `manageProjectData` row-filter and per-item decisions
  (they are rows in `project_appointment` like any other), and the ingestion
  path makes no Cedar call** — it is system-initiated, resolves that the
  referenced project/site exist, and creates no user-facing access. The spec's
  unassigned-PM 403 scenario passes through the delivered mechanism with zero
  new policy. A PM filtering by an unassigned customer still gets 403; the
  fail-closed policy behavior is untouched.

- **D12 — Demonstration mechanism: no new simulator and no simulator
  requirement (proposal Assumptions); the flowback path is exercised by any
  registered system delivering signed notifications.** The proposal names
  "the existing Cosmos simulator", which does not exist yet — the fulfillment
  simulators are roadmap skeleton #8 (`add-fulfillment-simulators`, planned).
  Until then the demo registers a minimal external-scheduling entry (or
  reuses the hub's registered stub target) and drives correctly signed
  `POST /notifications/{systemId}` deliveries; when the fulfillment sim
  lands, its appointment-booking API wires into the same registry entry with
  notification delivery configured on its side — still no deploy. The sim's
  configurable behavior (latency, failure rate, scenarios) applies to the
  entry like any system. Recorded as a minor red-flag on the board for
  delivery-planner/tech-writer sequencing.

## Risks / Trade-offs

- **[Two mutation policies on one table]** Native and external records share
  `project_appointment` but follow different transition rules (D7/D8), a
  classic split-brain setup. → Mitigation: the flowback policy is a pure
  function branching on the `source` column, unit-tested against both
  policies and every spec scenario; the native handler refuses external
  records up front (D8), so only the ingestion path ever mutates an external
  record; ADR-0031 records the boundary.

- **[Event loss or duplication at the hub]** Commit-then-publish spans two
  systems. → Mitigation: the transactional outbox + sweeper (delivered
  platform machinery) make acceptance durable; the dedupe triple makes
  re-delivery effect-free; consumers dedupe on `eventId` (delivered). The
  residual window (publish failure → retryable 5xx → external system retries)
  converges on exactly one event (D4).

- **[Proposal wording vs enforced envelope]** The proposal/board say
  `source = galaxy.integration-hub`; the boundary regex enforces
  `urn:galaxy:<component>`. Adopting the literal would 400 every publish. →
  Mitigation: D3 adopts the enforced form (same intent, hub-as-source);
  recorded in the board reply to m-1484 so the proposal wording can be
  reconciled. The spec deltas say "the hub as source" — no literal — so no
  spec change is needed.

- **[Registry model deviation]** The proposal assumed no registry model
  change; D2 adds an optional inbound declaration + a `notification` mapping
  direction. → Mitigation: strictly additive (optional field; CHECK extension
  follows the delivered 0013–0015 precedent); existing entries and the
  mapping lifecycle are untouched; raised in-thread on m-1484 for the
  analyst's record.

- **[Parallel-wave collisions in `project-management`]** #15/#16/#18 run
  concurrently. → Mitigation: additive-only surface (new columns, new table,
  new queue/consumer entry, new listener; no delivered handler or requirement
  modified); the one conceptual overlap — #18's `audit_record` trail — is
  handled by D10's standalone rejection table, with mirroring deferred to a
  follow-up once #18 is delivered (noted on the board).

- **[Demo readiness: no Cosmos simulator exists]** The proposal's demo story
  names "the existing Cosmos simulator"; the fulfillment simulators are
  roadmap skeleton #8 and are **not built** (`simulators/` holds cpq,
  inventory, nrm, party only). → Mitigation: D12 — the path is demoable
  today with a registered entry + signed deliveries (or the hub's stub
  target); the platform behavior is spec-complete without any simulator;
  minor red-flag posted for delivery-planner/tech-writer sequencing.

- **[Audit growth]** `hub_notification` and `project_flowback_rejection` are
  append-only. → Mitigation: showcase volumes (tens of notifications/day);
  retention/archival is a deferred operational concern, same disposition as
  the #18 audit trail.

- **[Async "4xx" wording]** The PM delta's "reject with a 4xx TMF-shaped
  error" has no HTTP responder on an event path. → Mitigation: D10's recorded
  reading (TMF-`Error`-shaped outcome in audit + logs, event acked); flagged
  to the analyst (wording only, non-blocking).

- **[Subject id spaces differ]** Hub events carry the external reference as
  `subject`; PM events carry the Galaxy appointment id. → Mitigation: the
  `externalid` + `systemid` extensions and the carried `correlationid` tie
  the two spaces; the PM create event's payload carries the external
  reference for the round trip.

## Migration Plan

Purely additive on top of the delivered IntegrationHub and
ProjectManagement stacks:

1. **Contracts** — `contracts/openapi/integration-hub.yaml`: add the
   `POST /notifications/{systemId}` operation (TMF `Error` responses,
   `X-Correlation-Id`), the optional registry inbound declaration and the
   `notification` mapping direction (additive `info.version` bump); **create**
   `contracts/asyncapi/integration-hub.yaml` (the hub has none today) with
   the two hub-sourced channels (envelope referenced from
   `event-hub.yaml`, not redefined). `contracts/openapi/project-management.yaml`:
   add the additive readOnly source-attribution fields to the `Appointment`
   schema. `contracts/asyncapi/project-management.yaml`: **no change** — the
   two PM event names already exist.
2. **Data** — hub migrations: `hub_notification` (audit + dedupe, unique
   `(system_id, external_ref, notification_id)`), `hub_outbox` (delivered
   outbox schema), the `hub_mapping.direction` CHECK extension via the
   0013–0015 drop/recreate precedent, async indexes. PM migrations: additive
   `project_appointment` source columns + unique index ASYNC,
   `project_flowback_rejection` + indexes. No existing table is altered
   destructively; no data backfill.
3. **Identity / event-hub** — additive: an M2M publisher identity for
   `integration-hub` (ComponentIdentities/Identity pattern, ADR-0003/0004) +
   the Cedar `publishEvent` permit for `sourceComponent=integration-hub`;
   `GALAXY_OUTBOX_TABLES` += `hub_outbox` (event-hub config only, no code
   change — per-table containment tolerates the table pre-deploy); the PM
   stack gains the flowback queue + DLQ + ESM and the deploy-time listener
   registration (`component=integration-hub`).
4. **Deploy order** — Foundation → Identity → ComponentIdentities →
   EventHub → IntegrationHub → ProjectManagement (additive edits only).
5. **Smoke** — register the external-scheduling entry (simulator or stub
   target) with an active notification mapping → signed booking notification
   → the appointment appears in the PM's list tagged `ext-sched`/`ext-appt-1`
   → reschedule (while confirmed) and completion flow back live → a duplicate
   delivery is acked without a second event → a notification for an unknown
   project is rejected and audited → a backward transition is refused and
   recorded → an unassigned PM gets 403 on the list → a native PATCH on the
   external record gets 409.

**Rollback:** undeploy the additive listener/queue/ESM, drop the four new
tables and the source columns (or leave them — they are inert without the
ingestion path), revoke the publisher permit, revert the contract additions.
No delivered component's data or behavior changes.

## Open Questions

- Whether the Portal wants a source badge/filter for external appointments
  (UI polish; roadmap #22–23 owns the screens) — display only, no spec or
  API impact.
- The exact vendor payload shape of the external fulfillment tool — absorbed
  per system by the JSONata notification mapping (that is the hub's purpose);
  the demo settles it when the fulfillment simulator's contract lands.
- Whether rejected flowbacks should also surface in the Studio fallout/audit
  cockpit as a first-class view — a later operational change; the data is
  already audited (D10).
- Whether the native-mutation refusal (D8) should be recorded as an ADDED
  requirement by the analyst — traceability bookkeeping, flagged on the
  board; the behavior itself is decided either way.

## High-level design

### Component view

New elements are marked **[new]**; delivered platform is consumed as-is; the
external fulfillment tool appears only through a registry entry.

```mermaid
flowchart TD
    subgraph Ext ["External systems (via registry entries)"]
        XSYS["🎭 External fulfillment tool<br/>(fulfillment simulator — skeleton #8 — or stub target / live)"]
    end

    subgraph Hub ["☁️ Galaxy-dev-IntegrationHub — extended"]
        HAPI["🌐 hub API Gateway HTTP API"]
        HFN["🧩 router Lambda<br/>[extended: POST /notifications/{systemId}<br/>verify → map → dedupe+outbox → publish]"]
        HDB[("🗄️ DSQL hub_system · hub_mapping<br/>(direction +notification [new])<br/>hub_notification [new] · hub_outbox [new]")]
        HCB[("⚡ callback-correlation + rate-limit<br/>(delivered — untouched)")]
    end

    subgraph Plat ["Delivered event platform — consumed as-is"]
        PUB["📮 event-hub publish boundary<br/>[additive: publisher permit for integration-hub]"]
        BUS[["📨 EventBridge bus galaxy-events"]]
        SWP["🧹 outbox sweeper<br/>[config: GALAXY_OUTBOX_TABLES += hub_outbox]"]
    end

    subgraph PM ["☁️ Galaxy-dev-ProjectManagement — extended"]
        FQL[["📥 SQS project-management-flowback<br/>+ DLQ (maxReceiveCount 5) [new]"]]
        FNC["📥 flowback consumer Lambda [new]<br/>(dedupe on eventId → ingest service)"]
        PDB[("🗄️ DSQL project_appointment<br/>[extended: source columns]<br/>project_flowback_rejection [new]<br/>project_outbox (delivered, unchanged)")]
        PAPI["🌐 PM API Gateway<br/>/tmf-api/projectManagement/v5"]
        PFN["🧩 PM router Lambda<br/>[extended: additive source fields;<br/>PATCH/cancel refuse external records]"]
    end

    PMUSER["👤 Customer PM (Cognito JWT, scoped)"]

    XSYS -->|"POST /notifications/{systemId}<br/>HMAC/OAuth per entry (5-min window)"| HAPI
    HAPI -->|proxy| HFN
    HFN -->|"SQL: audit + dedupe + outbox<br/>one transaction"| HDB
    HFN -->|"POST /publish (M2M) after commit"| PUB
    SWP -->|"republish unpublished rows"| PUB
    PUB -->|"PutEvents (envelope validated,<br/>Cedar publishEvent bound)"| BUS
    BUS -->|"rule: source prefix urn:galaxy:integration-hub<br/>(listener registered at deploy) [new]"| FQL
    FQL -->|ESM| FNC
    FNC -->|"SQL: resolve project/site, match,<br/>apply policy + outbox — one txn"| PDB
    FNC -->|"POST /publish (M2M) after commit"| PUB
    PMUSER -->|"HTTPS + Bearer JWT"| PAPI
    PAPI -->|proxy| PFN
    PFN -->|"SQL via IAM auth token"| PDB
    PFN -->|"list/get: external + native rows,<br/>same scoping"| PDB
```

**Deployment view.** No new stack: the delivered `Galaxy-dev-IntegrationHub`
and `Galaxy-dev-ProjectManagement` stacks gain additive resources (one route
on the hub router, one queue + DLQ + ESM + listener registration on the PM
side), plus additive identity entries (the hub's publisher M2M client + Cedar
permit) and one event-hub config addition (`GALAXY_OUTBOX_TABLES`).
Everything stays `us-east-2`, profile `aws-toolkit`, tagged `project=galaxy`,
`env=dev`, `component=<component>`, `cdk-nag` clean, no VPC anywhere.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `integration-hub` **[extended]** | Inbound notification ingress: per-system endpoint `POST /notifications/{systemId}` with the delivered callback verification rules; registry inbound declaration + `notification` mapping direction; JSONata mapping of the vendor payload to the internal appointment shape (active version, no redeploy); dedupe + audit + transactional outbox; **first-time event production** — publishes `AppointmentCreateEvent` / `AppointmentStateChangeEvent` as `urn:galaxy:integration-hub` with `systemid` / `externalid` / `correlationid` extensions | Galaxy-internal ingress route under the hub API (TMF630 conventions govern the response/error shape); **TMF646 v4** (`appointment` shapes carried in event payloads); **TMF688**-style event production via the platform boundary | `integration-hub` |
| `project-management` **[extended]** | Idempotent ingestion of hub-sourced appointment events into the single appointment view: match by (system id, external reference), source attribution, flowback transition policy (forward-only states; reschedule while non-terminal), rejection-and-audit paths (unresolvable project, backward transition, terminal reschedule); additive readOnly source fields on the delivered list/get; native PATCH/cancel refuse external records; announces first ingestion and applied state changes via the delivered `project_outbox` | **TMF646 v4** (`appointment` — unchanged resource, additive fields), TMF630 conventions (list/get unchanged), **TMF688** hub/listener (new listener registration) + the delivered `AppointmentCreateEvent` / `AppointmentStateChangeEvent` | `project-management` |
| `event-hub` (delivered) | Publish boundary (envelope validation, Cedar-bound publish), bus delivery, outbox sweeper — **code unchanged**; additive: one publisher permit for `integration-hub`, `hub_outbox` in the sweep registry, one new bus rule via the PM's deploy-time listener registration | TMF688 v4 | `event-hub` |
| `identity-access` (delivered) | The hub's publisher M2M client + the Cedar `publishEvent` permit (`sourceComponent=integration-hub`) — additive identity entries; PM scoping untouched | TMF672-shaped | `identity-access` |
| Fulfillment simulator / stub target (skeleton #8 / delivered test target) | **Demonstration mechanism only** (D12): delivers signed appointment notifications to the registered entry; configurable like any simulator; not a spec requirement | vendor-like API (its own contract) | `simulators` |
| Project Portal / project-status agent (planned) | **Unchanged consumers**: external appointments appear through the delivered list API and the announced events | — | `project-portal`, `ai-agents` |

No orchestration involvement: appointments deliberately do not feed the
order jeopardy roll-up or any plan-item durable execution (proposal Out of
scope) — there is no plan coordinator or durable-execution flow in this
change to diagram.

### Key flows

**Flow 1 — Sync path: the hub ingress (external system → hub, one HTTP
exchange).**

```mermaid
sequenceDiagram
    participant X as 🎭 External fulfillment tool
    participant R as 🧩 hub router Lambda<br/>(notifications route)
    participant DB as 🗄️ DSQL (hub_notification + hub_outbox)
    participant HUB as 📮 event-hub publish → bus

    X->>R: POST /notifications/{systemId}<br/>X-Galaxy-Signature + X-Galaxy-Timestamp (or OAuth bearer)<br/>X-Correlation-Id, vendor payload
    R->>R: verify per-entry callback config<br/>(HMAC constant-time, 5-min replay window / bearer)
    alt unregistered systemId or no inbound declaration
        R-->>X: 404 TMF Error; logged with correlation id; no mapping, no publish
    else bad signature / stale timestamp
        R-->>X: error status; logged; no mapping applied, no publish
    end
    R->>DB: read registry entry + ACTIVE notification mapping<br/>(no cache — mapping edits take effect without redeploy)
    R->>R: JSONata map vendor payload → internal shape<br/>{eventKind: create|update, externalRef, notificationId,<br/>projectRef, siteRef?, category?, validFor, participants, place, state?}
    alt mapping fails (missing time window, unknown eventKind, …)
        R->>DB: audit row (outcome=rejected_mapping, payload hash, correlation id)
        R-->>X: 4xx TMF Error (code + reason); NO event published
    end
    R->>DB: txn: INSERT hub_notification (unique<br/>(system_id, external_ref, notification_id))<br/>+ hub_outbox row
    alt duplicate triple (re-delivery)
        R-->>X: accepted status; NO second event (outbox row<br/>guarantees the first one publishes)
    end
    R->>HUB: POST /publish (M2M) after commit:<br/>type galaxy.integration-hub.Appointment{Create,StateChange}Event,<br/>source urn:galaxy:integration-hub, subject externalRef,<br/>extensions systemid/externalid/correlationid
    alt publish fails
        R-->>X: retryable 5xx; external system retries →<br/>converges on exactly one event (dedupe + outbox + sweeper)
    end
    R-->>X: accepted status (200)
```

**Flow 2 — Async path: PM ingestion into the single view (bus → consumer →
read).**

```mermaid
sequenceDiagram
    participant BUS as 📨 bus galaxy-events
    participant Q as 📥 SQS project-management-flowback + DLQ
    participant C as 📥 flowback consumer Lambda
    participant DB as 🗄️ DSQL (project_appointment +<br/>project_flowback_rejection + project_outbox)
    participant HUB as 📮 event-hub publish → bus
    participant PM as 👤 CPM (delivered list API)

    BUS->>Q: rule match source prefix urn:galaxy:integration-hub
    Q->>C: ESM delivery (envelope intact, correlationid preserved)
    C->>C: dedupe claim on data.eventId<br/>(platform dedupe table, flowback consumer id)
    alt duplicate event
        C-->>Q: ack; no effect
    end
    C->>DB: txn: resolve projectRef → project_customer_project<br/>(+ siteRef belongs to project)
    alt project unresolvable
        C->>DB: INSERT project_flowback_rejection<br/>(TMF-Error-shaped code+reason, correlation id)
        C-->>Q: ack (permanent rejection — never retried into a double effect)
    end
    C->>DB: match appointment by<br/>(source_system_id, source_external_ref)
    alt no record + create notification
        C->>DB: INSERT appointment (source=external, state per D7)<br/>+ outbox(AppointmentCreateEvent, source<br/>urn:galaxy:project-management, correlationid carried)
    else record exists + state change
        C->>DB: txn: forward-only TMF646 transition validated<br/>against the record → apply + timestamp column<br/>+ outbox(AppointmentStateChangeEvent)
    else record exists + reschedule (non-terminal)
        C->>DB: apply validFor/place/participants (no event — D9)
    end
    C->>HUB: POST /publish after commit (PM announcement)
    C-->>Q: ack
    PM->>DB: GET /appointment?customerProjectId=… (delivered API,<br/>delivered readProjectData row-filter — unchanged)
    DB-->>PM: 200 — external + native rows together, source attribution<br/>("ext-sched" / "ext-appt-1"), X-Total-Count / X-Result-Count
```

**Flow 3 — Main failure paths (refusals, rejections and the native-edit
guard).**

```mermaid
sequenceDiagram
    participant X as 🎭 External system
    participant R as 🧩 hub router
    participant C as 📥 flowback consumer
    participant PF as 🧩 PM router (delivered PATCH/cancel)
    participant DB as 🗄️ DSQL

    Note over X,R: A — hub-side rejections (Flow 1 branches)
    X->>R: unsigned / stale-signature / unregistered delivery
    R-->>X: error status; logged with correlation id; nothing published

    Note over C,DB: B — PM-side rejected flowbacks (audited, no event)
    C->>DB: notification reports completed → confirmed on a<br/>completed record (backward transition)
    C->>DB: record UNCHANGED; INSERT project_flowback_rejection<br/>(reason: backward transition, event id, correlation id); ack
    C->>DB: reschedule notification for a terminal record
    C->>DB: record UNCHANGED; rejection audited; ack

    Note over PF,DB: C — native edit of an external record (D8)
    PF->>DB: PATCH /appointment/{id} (external record, any state)
    PF-->>PF: 409 StateConflict — externally sourced,<br/>external system authoritative; ROLLBACK; no event
    PF->>DB: PATCH on a NATIVE record — delivered rules,<br/>bit-for-bit unchanged (ADR-0018 lifecycle intact)
```

### Events

Produced (all four contracted; the two hub channels live in the **new**
`contracts/asyncapi/integration-hub.yaml`, the envelope stays referenced from
`event-hub.yaml`; the PM names already exist in
`contracts/asyncapi/project-management.yaml` — no new PM event name):

| CloudEvents `type` | `source` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| `galaxy.integration-hub.AppointmentCreateEvent` **[new]** | `urn:galaxy:integration-hub` | `integration-hub` (notifications route, via `hub_outbox` + sweeper) | `project-management` (flowback consumer) | an external appointment was booked — appears in the PM view without re-entry |
| `galaxy.integration-hub.AppointmentStateChangeEvent` **[new]** | `urn:galaxy:integration-hub` | same | same | external reschedule / confirm / complete / fail / cancel flows back |
| `galaxy.project-management.AppointmentCreateEvent` (delivered name) | `urn:galaxy:project-management` | `project-management` (flowback consumer, via `project_outbox`) | future: Portal projections, project-status agent | first ingestion of an external appointment is announced once |
| `galaxy.project-management.AppointmentStateChangeEvent` (delivered name) | `urn:galaxy:project-management` | same | same | each applied external state change is announced |

Envelope details: hub events — `subject` = the external appointment
reference; extensions `systemid` (registry system id), `externalid` (external
reference), `correlationid` (the delivery's); no `orderid` (the event names
contain no `Order` — the delivered deterministic rule). `data` follows the
platform `TmfEventPayload` (`eventId`, `eventTime`, `eventType`,
`correlationId`, `event: {appointment: {...mapped appointment...}}`), with
the mapping additionally surfacing `projectRef` / `siteRef` so the consumer
resolves scoping without a second lookup. PM events — delivered shape
unchanged (appointment id as subject, populated `correlationid` — carrying
the **inbound** event's correlation id so one notification traces end to
end), committed in the same DSQL transaction as the record update; rejected
flowbacks and applied reschedules publish nothing (D9/D10).

Consumed: `project-management` consumes the two hub-sourced types via its new
deploy-time listener registration (query `component=integration-hub`);
unknown future integration-hub types are deduped + logged with no behavior.
The hub consumes nothing. No component's existing subscriptions change.

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| Registry entries, mappings (incl. the new `notification` direction), notification audit + dedupe (`hub_notification`), `hub_outbox` | `integration-hub` | `hub_notification` is append-only (audit: every received notification with its outcome — accepted, rejected-mapping, duplicate-ack); the unique `(system_id, external_ref, notification_id)` key is the dedupe mechanism (D4). `hub_outbox` uses the delivered outbox schema so the event-hub sweeper covers it with no code change. Full DDL is the technical designer's. |
| Appointment records, flowback rejection audit (`project_flowback_rejection`), `project_outbox` | `project-management` | `project_appointment` gains **additive** typed columns `source` (CHECK native\|external, default native), `source_system_id`, `source_external_ref` + a unique index ASYNC on the pair (backstop, D6); nothing existing changes. Rejections are appended in the same transaction as the (non-)change, per ADR-0021's pattern — in a component-owned table because #18's `audit_record` is not delivered (D10). |
| Customer projects, sites | `project-management` (own projection) | Referenced by the ingestion resolution step; untouched. |
| External systems' own appointment data | the external system | Galaxy stores only the mapped projection; the external system stays authoritative (D8). |

**Read models / projections:** the delivered appointment list/get is the
single PM view — it now serves both sources through the same query, same
scoping, same headers (no new projection, no new read model). The hub's
notification audit is hub-internal operations data, not a cross-component
projection. UI status still comes from projections/events, never from
executions (AGENTS.md §2.2 rule 7) — trivially satisfied: there are no
executions in this change.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| External fulfillment tool (simulator / stub / live — all via one registry entry) | **inbound** | `POST /notifications/{systemId}` (HTTPS webhook to the hub API) | per-entry callback verification config: HMAC (timestamped, 5-min replay window, constant-time) or OAuth bearer — the delivered receiver rules, unchanged | The only new inbound surface. No outbound call is made to the system on this path, so the SSRF guard has no surface here; body size bounded at the route; payloads never logged in full (redacted summary + hash, delivered hub pattern) |
| event-hub publish boundary | outbound (hub + PM) | `POST /publish` (M2M bearer) | component M2M client; Cedar `publishEvent` bound to the claimed source component | Hub's first publish path (additive publisher permit, D3); PM reuses its delivered publisher identity |
| EventBridge bus → PM flowback queue | internal | bus rule (source prefix) → SQS + DLQ (ESM) | IAM (rule + queue) | Delivered per-consumer queue pattern; new listener registered at deploy (D5) |
| Secrets Manager | outbound (hub) | `GetSecretValue` | IAM | Additive: the hub's publisher secret; the per-entry notification verification secret lives in the delivered registry namespace (`galaxy/dev/integration-hub/registry/<systemId>/…`) — no new secret class |

**Simulator behavior needed for the demo (not a requirement, D12):** the
fulfillment simulator (skeleton #8) must be able to (a) book/reschedule/
complete an appointment against a project reference and (b) deliver signed
notifications to a registered hub URL with configurable latency and failure
rate — the same control-API treatment as its callbacks. Until it lands, the
demo drives the endpoint directly with correctly signed requests (the hub's
stub target or a small registered entry), which exercises the identical
platform path.

### Agents and MCP

None in this change (proposal scope). The seams: the hub's notification
operation and the PM's appointment list stay on the delivered TMF630-shaped
contracts, so they double as the future AgentCore Gateway tool surface
without rework; the project-status agent (roadmap #13) can surface external
appointments through the existing appointment tools once delivered — no new
agent work here. The integration-onboarding agent can later propose
`notification` mappings from an uploaded OpenAPI through the delivered
mapping-proposal endpoint (stored `proposed`, human-activated).

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) external system → hub notifications route
  (per-entry HMAC/OAuth — never user tokens, never anonymous); (2) hub →
  event-hub publish boundary (M2M, Cedar-bound to the claimed source — a
  component cannot publish as another's source); (3) bus → PM flowback queue
  (IAM); (4) CPM → PM API (delivered Cognito JWT + Cedar scoping, unchanged);
  (5) the notification path makes **no outbound calls** — no SSRF surface is
  introduced, and no caller-supplied URL is ever fetched.
- **AuthN:** the delivered callback verification rules apply verbatim to the
  new route (HMAC canonical string + timestamp, 5-minute replay window,
  constant-time compare; or the entry's OAuth bearer config) — one helper,
  two routes, no second auth implementation.
- **AuthZ:** the ingestion path makes no user-level decision (system-initiated;
  it resolves project existence, D11). Reads of external records inherit the
  delivered `readProjectData` row-filter + per-item decisions — an unassigned
  PM gets 403 with no data; the policy service fails closed (delivered).
  Native mutation of external records is refused (D8) so the Cedar
  `manageProjectData` surface can never be used to desync an external record.
- **Replay / duplication:** three independent layers — the 5-minute signature
  window, the hub's dedupe triple (unique key, D4), and consumer-side
  `eventId` dedupe (platform dedupe table). A forced replay of any stage has
  no double effect.
- **Injection / validation:** JSONata expressions are the delivered
  compile-validated, data-only, time-limited artifacts; the mapped payload is
  validated against a closed Pydantic model (appointment shape incl. the
  time-window and eventKind checks) **before** the publish and **before** any
  PM-side write; project/site references are resolved with parameterized SQL
  inside the transaction; the raw vendor body is size-bounded at the route.
- **Secrets:** verification secrets stay ARN-referenced in the registry
  (delivered namespace); the hub's publisher secret is a component M2M secret
  (Secrets Manager only). `assert_no_secrets` guards every outbox row and
  every audit row before write (delivered pattern); full notification
  payloads are never logged (redacted summary + hash).
- **Data classification:** notifications carry project/site references and
  participant references (id, role, display name) — business-confidential
  internal data, the same classification as delivered appointments; no
  credentials, no PII beyond display names; nothing secret enters step
  results, event payloads or audit rows (fail-closed guard).
- **Fail-closed defaults:** an absent/invalid signature is rejected before
  mapping; an unregistered system gets 404 with no mapping applied; a mapping
  failure publishes nothing and is audited; an unresolvable project creates
  nothing and is audited; a rejected flowback publishes no event.

### NFRs

- **Latency:** hub notifications route p95 ≤ 500 ms (verify + registry/mapping
  read + one DSQL transaction + post-commit publish — the delivered callback
  receiver's budget, same shape); flowback end-to-end (notification accepted
  → visible in the PM list) p95 ≤ 5 s, typically sub-second (bus + queue +
  consumer); the PM list/get budgets are the delivered ones, unchanged.
- **Showcase volumes:** tens of appointments and notifications per project,
  hundreds of projects — every store is orders of magnitude below its limits;
  no batching, partitioning or caching beyond the delivered small caches.
- **Availability:** no singletons, no always-on compute; Lambda/DSQL/SQS/
  EventBridge are multi-AZ; a consumer fault parks messages in the flowback
  DLQ after 5 attempts (redrive is the delivered operator path) and cannot
  stall order-event consumption (separate queue, D5); a publish-boundary
  outage delays announcement, never acceptance (outbox + sweeper).
- **Idempotency:** acceptance is idempotent on the dedupe triple; ingestion
  is idempotent on `eventId` and on the (system, external ref) match;
  announcements are once-per-change (outbox rows exist only inside successful
  transactions).
- **Correlation:** `X-Correlation-Id` / `traceparent` propagate
  external system → hub (extension `correlationid`) → bus → flowback queue →
  consumer logs → PM announcement events (the inbound correlation id is
  carried, §8.5).
- **Idle cost ≈ $0:** every touched service scales to zero or bills per
  request (Lambda, API Gateway HTTP, SQS + DLQ, EventBridge rules/bus, DSQL
  ACU-seconds on the shared cluster, DynamoDB on-demand, S3 unchanged).
  Additive monthly charges: one Secrets Manager secret (the hub publisher
  secret, ~$0.40/month — the accepted ADR-0003 category) and the four small
  new tables on the shared DSQL cluster. **No hourly-charged service is
  added; no ADR is needed for the infrastructure choice itself.**

### AWS fit

- **Region:** every resource in `us-east-2`; nothing cross-Region; no
  us-east-1 resources in this change.
- **No VPC/NAT:** DSQL via IAM auth tokens from Lambda; the only inbound
  surface is public HTTPS through API Gateway; no VPC-bound service.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** additive resources in the delivered
  `Galaxy-dev-IntegrationHub` / `Galaxy-dev-ProjectManagement` stacks +
  additive identity entries; shared `GalaxyPythonFunction` / `GalaxyHttpApi`
  constructs; `cdk-nag` clean; tagged `project=galaxy`, `env=dev`,
  `component=<component>`; deploy order Foundation → Identity →
  ComponentIdentities → EventHub → IntegrationHub → ProjectManagement.
- **IAM:** service/execution roles only, least privilege per function (hub
  router gains the publish-boundary call + its publisher secret scope; the
  flowback consumer gets DSQL connect on the shared cluster, the dedupe table,
  the flowback queue + DLQ, and the M2M publish secret — **no** Cedar grant,
  since ingestion makes no user-level decision); no IAM users, no roles
  assigned to team members.
- This satisfies AGENTS.md §7 without deviation. The two pattern decisions
  (hub-as-producer; external-authoritative appointment semantics) are
  recorded as ADR-0030 and ADR-0031.

## Detailed design

*(Owned by the technical-designer — left empty for them. The questions it must
answer are listed under "For detailed design" below.)*

## For detailed design

*(Questions the **technical-designer** must answer in `## Detailed design`.)*

1. **Contracts:** the exact `POST /notifications/{systemId}` operation
   (request headers incl. the reused `X-Galaxy-Signature` canonical string,
   raw-body schema policy — mapping-first vs closed pre-model, response codes:
   pick the accepted-status code and the full TMF `Error` mapping for 401/404/
   4xx/5xx); the registry inbound declaration's field name and JSON Schema
   (optional, one channel per system in v1); the `notification` mapping
   direction in the mapping API schemas; the **new**
   `contracts/asyncapi/integration-hub.yaml` (channels for the two
   hub-sourced types, envelope referenced from `event-hub.yaml`, payload
   schema including `projectRef`/`siteRef`/`externalRef`/`notificationId`);
   the additive `Appointment` response fields in
   `contracts/openapi/project-management.yaml` (names, readOnly) and the
   `info.version` bumps.
2. **Data model:** DDL for `hub_notification` (columns, the unique dedupe
   key, retention columns), `hub_outbox` (exact conformance to the delivered
   outbox schema the sweeper queries), `project_flowback_rejection` (typed
   columns + async indexes); the additive `project_appointment` columns and
   the `CREATE UNIQUE INDEX ASYNC` (async-build-lag handling: in-transaction
   match is primary, index is backstop); the `hub_mapping.direction` CHECK
   extension migration set following 0013–0015.
3. **Hub ingress mechanics:** the notification-id extraction contract (what
   the mapping must yield when the vendor sends no explicit id — stable
   derivation rule); the transaction ordering (audit row + outbox row +
   publish attempt) and the exact response on each failure branch, including
   the dedupe-hit-with-unpublished-outbox-row convergence (D4); body size
   bound; the registry-read decision (no cache, matching the delivered
   invoke-path D6) and its point-read cost.
4. **Flowback policy module:** the pure transition table (states × notification
   kinds → apply | reject-with-reason), the create-notification initial-state
   rule (default `initialized`; `confirmed` accepted when signalled; any
   other initial state rejected), the terminal-reschedule refusal (D7 bound),
   the no-op case (same state, no field change), and the OCC-retry
   interaction (re-validate against committed state; a stale notification's
   rejection is a permanent outcome, acked).
5. **PM consumer wiring:** the deploy-time listener registration mechanics
   (reusing the delivered #6 pattern — queue pre-provisioning, idempotent
   registration, activation verification), the consumer id + dedupe TTL,
   envelope parse, and the project/site resolution queries (parameterized,
   site-belongs-to-project check).
6. **Native-mutation guard (D8):** where the refusal sits in the delivered
   PATCH/cancel handlers (authorization ordering: after the Cedar decision,
   before the transaction), the 409 `code`/`reason` strings, and the audit/log
   record — without touching the delivered native-path behavior (bit-for-bit).
7. **IAM/stack:** per-function grants (hub router: publish-boundary URL,
   publisher secret scope, the two new tables; flowback consumer: DSQL,
   dedupe table, queue + DLQ, publish secret); the additive identity entries
   (M2M client, Cedar `publishEvent` permit); `GALAXY_OUTBOX_TABLES` config
   change; no new stack.
8. **Tests:** the traceability plan from every spec scenario (4 PM + 3 hub)
   to an automated test — including the no-redeploy mapping scenario, the
   duplicate-delivery convergence, the 403 scoping scenario, the backward-
   transition refusal, the rejected-flowback-publishes-nothing scenario, and
   D8's 409 guard (a scenario the analyst may add — design for it either
   way); durable-runner is **not** needed (no durable executions in this
   change).