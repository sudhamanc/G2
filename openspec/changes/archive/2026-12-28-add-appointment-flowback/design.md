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

*(Technical designer — add-appointment-flowback. Answers the eight questions
under "For detailed design" below. Additive everywhere; migration range for
`services/project-management/migrations/` is **0115–0139** (hld-3 allocation;
build writes the files, this design specifies their content). Hub migrations
continue the delivered `services/integration-hub/migrations/` numbering from
0016 — no concurrent change in this wave touches the hub's migration set;
recorded on the board for the factory's merge check.)

*Review dispositions recorded (minimal, additive reconciliation; no behavior
change beyond the dispositions themselves): code-review RC-1/m-2207 — the hub
ingress model is closed to the same participant/place shape the PM consumer
enforces (Contracts › 2, Workflows › Entry 1 step 6, Handlers › 3);
code-review RC-2/m-2204 — `inbound.notification.mapping` MUST use the prefixed
`<systemId>/<mappingId>` form (Contracts › 1); security-review contract-prose
nit — the `receiveNotification` processing-order step 3 now names `reason:
PayloadTooLarge` (Contracts › 1, Workflows › Entry 1 step 4); and the ADDED
D8 requirement landed, resolving threat-model item tm-1 (Handlers › 4).*

### Contracts

**1. `contracts/openapi/integration-hub.yaml` — v1.1.0 → v1.2.0 (additive
minor bump; every delivered operation and schema is unchanged).**

- **New path `/notifications/{systemId}`** (operationId `receiveNotification`,
  tag `notificationReceiver`) at the API root, beside `/callbacks/{systemId}`
  — the ingress route of ADR-0030. Auth: the **reused** delivered schemes
  `callbackSignature` + `callbackTimestamp` (HMAC leg) or `callbackOAuth`
  (bearer leg) — one helper, two routes; never user tokens. Request: the
  vendor-shaped JSON body (`type: object, additionalProperties: true` —
  mapping-first, no closed pre-model: the vendor shape is per-system and the
  active `notification` mapping is the contract; a closed pre-model would
  defeat the no-redeploy mapping scenario). Three examples (booking,
  reschedule, completion). Responses:
  - `200` — `NotificationResponse { result: accepted | duplicate }` +
    `X-Correlation-Id` (accepted = audit + outbox committed, event published
    or outbox-backed; duplicate = identical re-delivery, no second event);
  - `400` — TMF `Error`, `reason: InvalidNotificationPayload` (payload fails
    the active mapping) or `reason: PayloadTooLarge` (body over the 256 KB
    route bound); mapping failures are audited, nothing publishes;
  - `401` — TMF `Error`, `reason: InvalidSignature` / `Unauthorized`
    (delivered callback-receiver semantics, verbatim);
  - `404` — TMF `Error`, `reason: NotFound` — unregistered/deleted `systemId`
    **or** a live entry with no `inbound.notification` declaration;
  - `503` — TMF `Error`, `reason: ServiceUnavailable` — the notification was
    **accepted** (rows committed) but the immediate publish attempt failed;
    retryable by design (a retry lands on the dedupe branch and converges on
    exactly one event);
  - `500` — the delivered `InternalError` response.
- **New schema `InboundNotificationConfig`**: `required: [notification]`,
  `additionalProperties: false`; `notification` is an object with
  `required: [mapping]` — `mapping` MUST use the prefixed
  `<systemId>/<mappingId>` form of this system (a bare mapping id is a
  save-time `400 InvalidInput` — RC-2/m-2204 disposition), `direction:
  notification`, resolved to the **active** version at delivery time. One
  channel per system in v1 (the object shape; a future change may widen it to
  a list).
- **`inbound` (optional) added to `IntegrationSystem`,
  `IntegrationSystemCreate` and `IntegrationSystemPatch`** (patchable like
  every other object field — replaced wholesale; a subsequent delivery reads
  the new registry version with no deploy). Entries without it are exactly as
  before — the declaration is strictly additive and optional. Save-time
  validation (documented on the schema): `notification.mapping` MUST be the
  prefixed `<systemId>/<mappingId>` form of this system (a bare id is
  `400 InvalidInput`), and **when the referenced mapping exists** it must be a
  mapping of this system whose `direction` is `notification`, else
  `400 InvalidInput`. A not-yet-existing mapping with the valid prefix is
  accepted as a forward-looking declaration (a mapping can only be created
  after its system exists, and the contract's own example declares one);
  delivery-time resolution (`resolve_active_mapping`) is unchanged — a
  missing or non-active mapping answers `400 InvalidNotificationPayload` +
  audit. A second create example (`ext-sched`) shows the declaration in use.
- **`direction` enum widened to `[request, response, notification]`** on
  `Mapping`, `MappingCreate` and `MappingDirectionFilter` (the DSQL CHECK
  extension follows the delivered 0013–0015 precedent — Data model §2; the
  mapping lifecycle `proposed → active → retired` is reused unchanged, so the
  spec's "mapping update takes effect without redeploy" scenario holds).
- **New schema `NotificationResponse`** (mirrors the delivered
  `CallbackResponse` shape).
- `info` description: four path families; the **Events** paragraph now records
  the scoped hub-as-producer exception (ADR-0030) instead of "no AsyncAPI
  contract for this component"; `servers` description lists the new root path.
- **Versioning:** additive minor bump (1.2.0); no operation, request field or
  response of the delivered 1.1.0 surface changes — Schemathesis contract
  tests against 1.1.0 examples stay green.

**2. `contracts/asyncapi/integration-hub.yaml` — NEW file** (the hub has no
AsyncAPI contract today; the proposal's Impact section requires creating it).
AsyncAPI 3.0.0, same skeleton as the delivered component contracts
(`project-management.yaml` pattern): `servers.galaxyEventBus` (the
EventBridge custom bus), two **produced** channels —
`appointmentNotificationCreate` and `appointmentNotificationStateChange` —
each with one message whose payload is the full envelope with the hub consts:
`source` const `urn:galaxy:integration-hub`, `type` const
`galaxy.integration-hub.AppointmentCreateEvent` /
`galaxy.integration-hub.AppointmentStateChangeEvent`, `subject` = the external
appointment reference (1–512 chars), extensions **`systemid`, `externalid`,
`correlationid` all required and non-empty** (the delivered envelope requires
`correlationid`; the two hub extensions are new and pinned here), **no
`orderid`** (the event names contain no `Order` — the delivered deterministic
rule, publish.py rule 4); `data` is `allOf` the referenced
`event-hub.yaml#/components/schemas/TmfEventPayload` (referenced, never
redefined) + `event: HubAppointmentNotificationBody`. Send operations
(`action: send`, M2M `cognitoBearer`) for both; the channel descriptions name
the consumer (project-management's flowback consumer via its deploy-time
listener registration, query `component=integration-hub`).

`HubAppointmentNotificationBody` (the `data.event` body, one definition for
both event kinds):

- required: `appointment`, `projectRef`, `notificationId`;
- `appointment` — required `externalRef`; optional `category`, `description`,
  `validFor { start, end }` (date-time), `relatedParty[] { id, role, name }`
  (closed item: `additionalProperties: false`, required `id` + `role` both
  `minLength: 1`, optional `name`), `relatedPlace { id, name }` (closed:
  `additionalProperties: false`, optional `id` and `name`), `status` (the
  TMF646 enum — present only when the notification signals a state);
- optional `siteRef` (the consumer resolves scoping without a second lookup);
- per-event-kind requirements are **not** expressed as JSON-Schema conditionals
  but enforced by the hub's closed Pydantic model before publish (create:
  `validFor` required; update: at least one of `status` / `validFor` /
  `relatedPlace` / `relatedParty`), including the closed participant/place
  shape the PM consumer enforces (RC-1/m-2207 disposition — a malformed
  participant or place is caught at ingress) — a violation is the 400
  `InvalidNotificationPayload` branch, never a published event. Both event
  kinds carry an example on their channel.

**3. `contracts/openapi/project-management.yaml` — additive (shared file —
edit re-read immediately before and after; #15/#16/#18 run concurrently and
bumped `info.version` to 1.3.0 while this LLD was written — my additions land
on top as **1.4.0**; the merge keeps the highest bump).**

- `Appointment` schema gains three **additive readOnly** fields (no `required`
  entry change — existing responses stay valid): `source` (enum
  `[native, external]`, `readOnly: true`, default `native` semantics
  documented), `sourceSystemId` (`[string, "null"]`, readOnly),
  `sourceExternalRef` (`[string, "null"]`, readOnly). They flow automatically
  into every `fields=` selection and into the create/get/list responses.
- `patchAppointment` operation description: documents the D8 refusal —
  `PATCH` of an externally sourced appointment answers `409 StateConflict`
  (the external system is authoritative), commits nothing, publishes no
  event; the delivered native-path rules are documented as unchanged. No new
  response code is introduced (409 already exists); no request schema changes.
- No path, operation or filter is added or changed — list/get serve both
  sources through the delivered query; the scoping descriptions are untouched.

**4. `contracts/asyncapi/project-management.yaml` — NO change.**
`AppointmentCreateEventBody` `$ref`s the OpenAPI `Appointment` schema, so the
additive source fields propagate into the create-event payload automatically;
`AppointmentStateChangeEventBody` (id + status) is unchanged; no new PM event
name exists or is needed (proposal Impact). The two hub-sourced channels live
in the new hub contract above — PM **consumes** them through its new listener;
the consumption is described in design › Handlers / Integration and in the hub
contract's channel descriptions, not as a new PM channel (the delivered PM
contract's consumed channels reference the *producer's* contract files).

**Lint:** `npx --yes @redocly/cli lint` clean on all three touched files +
the new one (run at the end of the stage and after every edit round — the two
shared files are edited concurrently).

### Data model

All DSQL. Rules per `galaxy-dsql` / AGENTS.md §8.4: UUID keys, typed columns
for anything filtered or sorted, `jsonb` only for opaque payloads,
`CREATE INDEX ASYNC`, no `CREATE TYPE` (`text` + CHECK), one DDL statement
per migration file, parameterized SQL only. Every new row write runs through
`galaxy_common.db.transaction()` (OCC retry on `40001`/`OC000`, jittered
backoff, ≤ 5 attempts).

#### 1. Hub tables — `services/integration-hub/migrations/` 0016–0023

**0016 — `hub_system.inbound` column (the optional declaration):**

```sql
ALTER TABLE hub_system ADD COLUMN inbound jsonb;
```

Nullable; `jsonb` is correct here — the declaration is never filtered,
joined or sorted on (the delivered `auth`/`callback`/`queue` config blobs
follow the same treatment, 0001). Live reads filter `deleted_at IS NULL` as
delivered.

**0017 — `hub_notification` (audit + dedupe, append-only):**

```sql
CREATE TABLE hub_notification (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  system_id       text NOT NULL,
  external_ref    text,
  notification_id text,
  outcome         text NOT NULL
    CHECK (outcome IN ('accepted', 'rejected_mapping')),
  event_type      text
    CHECK (event_type IN ('AppointmentCreateEvent', 'AppointmentStateChangeEvent')),
  event_id        uuid,
  payload_hash    text NOT NULL,
  correlation_id  text NOT NULL,
  received_at     timestamptz NOT NULL DEFAULT now()
);
```

- `system_id` + `external_ref` + `notification_id` = the **dedupe triple**
  (D4). `external_ref` / `notification_id` are nullable **only** for
  `outcome=rejected_mapping` rows (a mapping failure may occur before either
  is extracted; `payload_hash` still identifies the delivery); accepted rows
  always carry all three non-null (the closed Pydantic model guarantees it).
- `event_id` = the `hub_outbox` row id (== envelope `eventId`, returned by
  `OutboxWriter.write`) — the audit→event link the dedupe-hit branch follows.
- `payload_hash` = SHA-256 hex of the raw body (never the body — the delivered
  hub logging pattern; the audit proves *which* payload was accepted/rejected
  without storing customer data).
- Append-only: no UPDATE/DELETE path exists in code.

**0018 — the dedupe unique key:**

```sql
CREATE UNIQUE INDEX ASYNC hub_notification_dedupe_uq
  ON hub_notification (system_id, external_ref, notification_id);
```

The migration runner **waits for async index jobs** (delivered
`galaxy_common.db.migrate`), so the key is enforced before the route serves
traffic. Rejected rows carry NULLs (Postgres/DSQL unique semantics treat NULLs
as distinct — every rejected delivery appends its own audit row; re-delivery
of a mapping-failed payload is visible, which is the audit-correct behavior).

**0019/0020 — `hub_outbox` (the delivered outbox schema, component-prefixed —
the `project_outbox` precedent, m-0027/D9):**

```sql
CREATE TABLE IF NOT EXISTS hub_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
-- 0020:
CREATE INDEX ASYNC hub_outbox_published_at_idx ON hub_outbox (published_at);
```

Statement-for-statement derived from `galaxy_common.events.OUTBOX_DDL` (the
`project_outbox` parity-test pattern — the hub gets the same unit test), so
the event-hub sweeper's eligibility query
(`published_at IS NULL AND created_at < now() - delay AND NOT EXISTS …`,
LIMIT 100, quarantine after 5 attempts) covers it with **zero code change** —
only the `GALAXY_OUTBOX_TABLES` config addition (Configuration §).
`aggregate_id` = the event `subject` = the external reference.

**0021–0023 — the `hub_mapping.direction` CHECK extension** (the delivered
0013–0015 precedent, exactly):

```sql
-- 0021: drop the auto-named inline CHECK before widening it
ALTER TABLE hub_mapping DROP CONSTRAINT hub_mapping_direction_check;
-- 0022: re-add with the third value, NOT VALID (applies to new writes now)
ALTER TABLE hub_mapping
  ADD CONSTRAINT ck_hub_mapping_direction
  CHECK (direction IN ('request','response','notification')) NOT VALID;
-- 0023: async validation of existing rows (all are in the original subset —
-- the async validation always succeeds)
ALTER TABLE ASYNC hub_mapping VALIDATE CONSTRAINT ck_hub_mapping_direction;
```

One DDL statement per file; no existing row is disturbed (every current
direction is in the widened enum).

#### 2. PM tables — `services/project-management/migrations/` **0115–0139** (my allocated range; the parallel cluster's concurrent changes have consumed the numbers below it — build verifies the next free number at merge, and any drift is a board item, never a silent renumber)

**0115 — additive source columns on `project_appointment` (one ALTER, three
columns — a single DDL statement):**

```sql
ALTER TABLE project_appointment
  ADD COLUMN source text NOT NULL DEFAULT 'native',
  ADD COLUMN source_system_id text,
  ADD COLUMN source_external_ref text;
```

Typed columns for every field the ingestion path filters or matches on
(DSQL rule 5). `created_by` stays `text NOT NULL` — the ingestion path writes
the system identity there is **not** applicable; instead the flowback writer
sets `created_by = 'system:' || source_system_id` (a typed, non-user actor
marker — the delivered column is `text`, and the value never claims to be a
verified JWT sub; the consumer path is system-initiated, D11). Existing rows
backfill to `native` via the DEFAULT — no data migration.

**0116/0117 — the `source` CHECK (the 0013–0015 precedent):**

```sql
-- 0116
ALTER TABLE project_appointment
  ADD CONSTRAINT ck_project_appointment_source
  CHECK (source IN ('native','external')) NOT VALID;
-- 0117
ALTER TABLE ASYNC project_appointment VALIDATE CONSTRAINT ck_project_appointment_source;
```

**0118 — the unique backstop index (D6):**

```sql
CREATE UNIQUE INDEX ASYNC project_appointment_source_ref_uq
  ON project_appointment (source_system_id, source_external_ref);
```

Native rows carry `(NULL, NULL)` — distinct under unique semantics, so the
index constrains **external rows only** without a partial-index feature.
**Async-build-lag handling (the question's core):** the index is a *backstop*,
not the mechanism — the primary duplication guard is the **in-transaction
match** (find by `(source_system_id, source_external_ref)` → create-or-update,
Handlers › Flowback consumer below). Two concurrent creates for the same pair
could both miss the match before either commits only inside the async-build
window; the migration runner waits for the index job, and OCC serialization
(`40001`/`OC000`) plus the unique key make the residual race effect-free: the
losing transaction retries, re-matches the now-committed row and takes the
update branch. No appointment is ever double-created after the index exists.

**0119 — `project_flowback_rejection` (D10 — not #18's `audit_record`, which
is undelivered):**

```sql
CREATE TABLE project_flowback_rejection (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_system_id    text NOT NULL,
  source_external_ref text,
  customer_project_id uuid,
  event_id            uuid NOT NULL,
  reason_code         text NOT NULL,
  reason_message      text NOT NULL,
  correlation_id      text NOT NULL,
  error_code          text NOT NULL DEFAULT '400',
  created_at          timestamptz NOT NULL DEFAULT now()
);
```

- `reason_code` / `reason_message` — the non-empty TMF-`Error`-shaped outcome
  (D10's recorded reading of the delta's "4xx" wording: no HTTP responder on
  an event path; `code` + `reason` land here and in the structured log);
  the closed code set is pinned in Handlers › Flowback policy (question 4).
- `customer_project_id` nullable — an unresolvable project has none (the
  rejection still records the references that *were* resolvable).
- `event_id` unique index (**0120**, `CREATE UNIQUE INDEX ASYNC
  project_flowback_rejection_event_uq ON project_flowback_rejection (event_id)`)
  — the second dedupe layer: the consumer's claimed-event guard makes a
  reprocessed event effect-free; if a redrive ever slips past the claim TTL
  (7 days), the unique key refuses a second rejection row for the same event
  (the insert's unique violation is caught and treated as the duplicate ack).
- **0121** — `CREATE INDEX ASYNC project_flowback_rejection_created_idx ON
  project_flowback_rejection (created_at);` (the operations browse path).

Range usage: 0115–0121 of 0115–0139 — eighteen files of headroom kept free for
the parallel cluster's merge-time renumbering (if #15/#16/#18 shift the next
free number, my seven files renumber as a block; content is unaffected).

**No delivered table is altered destructively; no backfill; no `TRUNCATE`,
temp tables or `CREATE TYPE` anywhere.**

### Workflows

**No durable executions in this change** — no Lambda Durable Functions
workflow is added or modified (the HLD's scope note; the durable local runner
is not needed). The two new processing paths are plain event-driven entries
with the platform's layered retry ownership (AGENTS.md §2.4): the hub ingress
is a synchronous HTTP handler (retries owned by the external system), the PM
flowback consumer is an SQS event-source handler (retries owned by SQS + DLQ,
5 attempts, then redrive as the operator path). Neither path sleeps, waits for
a callback or runs compensation sagas — the nearest delivered patterns are
the hub callback receiver and the PM projection consumer.

#### Entry 1 — hub notifications route (sync HTTP; the delivered router pattern)

A new dispatch arm in `services/integration-hub/src/integration_hub/router.py`
(`POST /notifications/{systemId}` → `notifications.receive_notification`,
wrapped in the delivered `tmf_handler` with the callback-receiver auth
config — **not** the management-API JWT/Cedar path). Ordered steps, each
inside the single route handler:

1. **Correlation id** — the delivered `tmf_handler` correlation step (accept
   or generate `X-Correlation-Id`, echo in the response header).
2. **System lookup** — point-read `hub_system` by id (`deleted_at IS NULL`);
   unknown/deleted **or no `inbound.notification` declaration** → `404`
   (the two 404 examples in the contract), logged with the correlation id,
   nothing else runs. No cache (question 3): the delivered invoke path reads
   the registry per call (D6, no invoke-path cache) and the point-read is a
   single-row PK read (~1–5 ms on the shared cluster); caching would break
   both the "no redeploy" mapping scenario and the registry-edit scenario.
3. **Authentication** — the delivered receiver's per-entry helper
   (`receiver._verify_hmac` / `_verify_oauth_bearer`, extracted to a shared
   helper both routes call — one implementation, two routes): HMAC
   canonical string `"<X-Galaxy-Timestamp>.<raw body>"`, constant-time
   compare, 5-minute replay window; or bearer verification pinned to the
   registered host through the SSRF guard. Failure → `401`, logged, nothing
   mapped, nothing published.
4. **Size bound** — raw body > 256 KB (the publish boundary's rule-0 bound) →
   `400` / `reason: PayloadTooLarge`. Checked before any
   evaluation (the JSONata evaluation is time-limited, but the bound keeps
   the audit hash cheap and the response honest).
5. **Mapping** — resolve the declared mapping's **active** version
   (`mappings.resolve_active_mapping`, no cache — a newly activated version
   governs the very next delivery) and evaluate it against the raw body
   (delivered `evaluate_expression`, compile-validated, data-only,
   time-limited). Evaluate failure or expression error → audit row
   (`outcome=rejected_mapping`, `payload_hash`, correlation id) → `400
   InvalidNotificationPayload`.
6. **Closed-model validation** — the mapped output is validated against the
   closed Pydantic `NotificationMapped` model (question 3's contract):
   `eventKind ∈ {create, update}`, non-empty `externalRef`, non-empty
   `notificationId`, non-empty `projectRef`; create requires a valid time
   window (`validForStart < validForEnd`); update requires at least one of
   `state` / window / place / participants; `state` (when present) is in the
   TMF646 enum; `relatedParty` items and `relatedPlace` are validated against
   the closed participant/place shape the PM consumer enforces (participant
   requires non-empty `id` + `role`, optional `name`; place allows optional
   `id` / `name` only; extra keys rejected — RC-1/m-2207 ingress tightening).
   Failure → the same audit + `400` branch. **This is where the
   notification-id stability contract lives:** a vendor that sends no explicit
   id must have its mapping *derive* a deterministic one — the recommended
   derivation (documented for the mapping author) is a digest of the
   notification's identifying fields
   (`externalRef|eventKind|state|validForStart|validForEnd`); the platform
   requires only that the id is a non-empty string **stable across
   re-deliveries of the same notification** — the ADR-0030 risk note. An
   unstable id defeats hub-side dedupe but never double-creates on the PM
   side (the `(system, external ref)` match is the backstop).
7. **Accept transaction** — one DSQL transaction (OCC-retried):
   `INSERT hub_notification (… outcome='accepted', event_id=<outbox row id>)`
   — with `event_id` pre-generated as the envelope `eventId` the
   `OutboxWriter` will use — **plus** the `hub_outbox` row via
   `OutboxWriter(table="hub_outbox").write(conn, spec, correlation_id=…)`
   (the delivered writer: `assert_no_secrets` over the full envelope before
   the row — the raw vendor payload never enters the envelope; only the
   mapped, validated, closed-shape appointment + refs do). Commit.
   - **Dedupe hit** (unique violation on the triple — the race and the
     re-delivery cases converge here): rollback, then the **dedupe-hit
     branch** (question 3's convergence pin): point-read the winning row's
     `event_id` → `hub_outbox` row; if `published_at IS NULL`, attempt **one**
     immediate republish through the same post-commit publish path (the
     sweeper's conditional `UPDATE … WHERE published_at IS NULL` and the
     publisher's own conditional mark make a double-publish effect-free —
     consumer `eventId` dedupe is the final layer); then respond `200
     {result: duplicate}` **unconditionally** — the notification is durably
     accepted, so a 5xx here would push the external system into a retry loop
     against a committed fact. Exactly one event is ever published for the
     triple (the outbox row is written once, inside the one winning
     transaction).
8. **Post-commit publish** — after the commit: build the envelope
   (`build_envelope`, component `integration-hub`, event type per `eventKind`,
   subject = `externalRef`, extensions `systemid` / `externalid` /
   `correlationid` = the delivery's correlation id; **no `orderid`**),
   `HubPublisher.publish`, then the conditional
   `UPDATE hub_outbox SET published_at = now() WHERE id = %s AND published_at
   IS NULL` (the delivered OCC-safe mark).
   - **Publish failure → `503 ServiceUnavailable`** (retryable): the rows are
     committed, so acceptance stands; the external system's retry lands on
     the dedupe branch (step 7) and the sweeper republishes the unpublished
     row within ~60–120 s regardless. The `400/401/404` branches never reach
     a transaction; the `500` branch is the delivered `map_exception`
     mapping for unhandled faults.
9. **Response** — `200 {result: accepted}` (+ `X-Correlation-Id`).

**Retry policy and non-retryables:** the route performs no internal retries
beyond the OCC transaction retry — every failure answer is final for that
delivery (4xx = the external system must not retry unchanged; 503 = may
retry, converges on the dedupe branch). There are no compensation steps (an
accepted notification's event publication is guaranteed by the outbox, not by
rollback) and no jeopardy timers (appointments deliberately never feed the
order jeopardy roll-up — proposal Out of scope). The 1-year rollover guard is
not applicable (no durable executions).

#### Entry 2 — PM flowback consumer (async SQS event source; the delivered projection-consumer pattern)

A new Lambda entry `project_management.flowback_consumer.handler`
(mirroring the delivered `consumer.py` structure: `ReportBatchItemFailures`,
batch size 10, structured outcome log + `FlowbackOutcomes` metric per
message):

1. **Envelope parse** — `MessageBody` = the EventBridge event JSON whose
   `detail` is the CloudEvents envelope (delivered unchanged). Malformed →
   permanent ack (logged). Read `detail.type`, `detail.data.eventId`,
   `detail.correlationid`, and the hub extensions `systemid` / `externalid`.
2. **Dedupe claim** — conditional `PutItem` on the platform dedupe table
   (`galaxy-event-dedupe`, env `EVENT_DEDUPE_TABLE_NAME` — fail-fast at
   module load like the delivered consumer), claim key
   `project-management-flowback#<eventId>`, TTL 7 days, **all five verbs**
   (`GetItem` / `PutItem` / `ConditionCheckItem` / `UpdateItem` /
   `DeleteItem` — the m-0928 five-verb grant lesson). Claim exists → `ack
   (outcome=duplicate)`. Claim **released** on a transient failure before
   raising (the delivered pattern — a post-fix redrive reprocesses).
3. **Branch on `detail.type`** — the two hub event types drive ingestion; any
   other `galaxy.integration-hub.*` type → dedupe + log, no behavior (the
   delivered consumer's pattern; the `component=integration-hub` listener
   query future-proofs the channel).
4. **Ingestion transaction** (one DSQL transaction, OCC-retried; Handlers
   below for the policy detail): resolve `projectRef` →
   `project_customer_project` (parameterized; `siteRef` resolved **and
   verified to belong to the project** — the delivered
   `validate_site_for_project` rule); unresolvable → insert
   `project_flowback_rejection` (`reason_code=project-unresolvable`) and ack
   (permanent — never retried into a double effect). Resolvable → match
   `project_appointment` by `(source_system_id, source_external_ref)` →
   create / state-change / reschedule / no-op / reject per the flowback
   policy (question 4's table), with the `project_outbox` announcement row
   written **inside the same transaction** when the branch publishes.
5. **Post-commit publish** — the delivered `events.publish_rows` path
   (project-management M2M token; `HubPublishError` → log + move on; the
   sweeper republishes — at-least-once, consumer dedupe on the far side).
6. **Ack** — permanent outcomes (rejections, duplicates, malformed) ack;
   transient outcomes (DSQL/OCC exhaustion, publish-secret unavailability)
   release the claim + report the batch-item failure → SQS redelivery → DLQ
   after 5 attempts. A **stale notification's rejection is permanent**
   (question 4's OCC interaction): the policy re-validates against the
   committed state inside the transaction; a rejection there is recorded and
   acked — never retried.

### Handlers

Each Lambda's trigger, input/output, domain service, idempotency and events.

#### 1. Hub router (`integration_hub.router.handler`) — extended, not new

- **Trigger:** API Gateway HTTP API route `POST /notifications/{systemId}`
  (proxy) — the delivered router gains one dispatch arm.
- **Input:** the raw vendor body + the per-entry auth headers; **output:**
  `NotificationResponse` or TMF `Error` (the contract's response table).
- **Domain service:** the new `integration_hub.notifications` module —
  `receive_notification(request)` composed of the delivered pieces
  (`receiver` auth helpers extracted to a shared `verify_inbound(entry,
  headers, raw_body)`, `mappings.resolve_active_mapping` +
  `evaluate_expression`, `repository` point-reads, the new
  `notifications.ingest()` transaction function) + a new
  `integration_hub.m2m` module (a verbatim-shaped copy of the delivered
  `project_management.m2m` pattern: dedicated client-credentials grant,
  55-min token cache, secret never logged) and a `HubPublisher` bound to
  `GALAXY_HUB_PUBLISH_URL`.
- **Idempotency:** the dedupe triple is the natural key (§8.2) — no Powertools
  idempotency table needed on this route (the unique key **is** the stronger,
  transactional mechanism; an `Idempotency-Key` header is not part of the
  delivered receiver contract and is not added — the route is not a management
  command).
- **Events emitted:** the two hub-sourced types via `hub_outbox` (Entry 1
  above).

#### 2. PM flowback consumer (`project_management.flowback_consumer.handler`) — new

- **Trigger:** SQS event source on the pre-provisioned
  `galaxy-eventhub-project-management-flowback` queue + DLQ
  (`maxReceiveCount` 5) — the queue naming is the hub's derived
  `galaxy-eventhub-<consumerId>` for the registration callback
  `sqs:project-management-flowback` (the delivered `sqs:project-management`
  precedent; the queue carries **no** `owner=event-hub` tag, so the hub never
  deletes it on unregister).
- **Input:** the bus-delivered envelope; **output:** none (ack/nack).
- **Domain service:** the new pure `project_management.flowback` module —
  `apply_notification(record_state, notification) -> outcome` (no I/O, no DB,
  unit-testable against every spec scenario and both transition policies) +
  the ingestion transaction function in `flowback_consumer` (resolution,
  match, policy call, outbox write) reusing the delivered
  `events.write_appointment_create_event` / `write_appointment_state_change_event`
  writers (the **same** spec builders the native path uses — one envelope
  definition, no drift) with the **inbound event's `correlationid` carried
  into the announcement** (D9; the writers already take `correlation_id`).
- **Idempotency:** `eventId` dedupe claim (above) + the in-transaction
  `(source_system_id, source_external_ref)` match + the unique-index backstop.
- **Events emitted:** `galaxy.project-management.AppointmentCreateEvent`
  (first ingestion only) / `AppointmentStateChangeEvent` (each applied state
  change) via the delivered `project_outbox` — source
  `urn:galaxy:project-management`, appointment id as subject, **no `orderid`**
  (the delivered D8 rule: neither event name contains `Order`). Applied
  reschedules and rejected flowbacks publish nothing (D9/D10).

#### 3. Flowback policy module (question 4 — the pure transition table)

The notification kinds the active mapping yields (`eventKind` + optional
`state` + reschedule fields) map onto outcomes; the table is **states ×
notification → apply | reject-with-reason** (the closed `reason_code` set):

| Record state | Create notification | State signal | Reschedule fields (window/place/participants) |
|---|---|---|---|
| *(no record)* | **apply** — insert (`source=external`, initial state per the rule below) + `AppointmentCreateEvent` | n/a (a state signal for an unknown record is a create-with-state: `initialized` accepted, `confirmed` accepted when signalled, **any other initial state rejected** `initial-state-not-allowed`) | n/a |
| `initialized` | no-op duplicate (see below) | forward-only transitions of the TMF646 machine (`confirmed`, `cancelled`, `completed`, `failed`) → **apply** + `AppointmentStateChangeEvent`; backward/terminal-target → **reject** `state-transition-not-allowed`; same-state → **no-op** | **apply** (window end > start re-validated); publishes nothing (D9) |
| `confirmed` | no-op duplicate | `completed` / `failed` / `cancelled` → **apply** + event; `initialized` → **reject** `state-transition-not-allowed` (backward); `confirmed` → **no-op** | **apply** — the D7 bound: reschedules apply while `initialized` **or** `confirmed` (the spec's confirmed-reschedule scenario); the native ADR-0018 rule stays untouched for native records |
| `completed` / `failed` / `cancelled` (terminal) | no-op duplicate | any state signal → **reject** `state-transition-not-allowed` (no resurrection; the delivered terminal-state behavior) | **reject** `terminal-reschedule-not-allowed` (D7's bounded reading — the spec scenarios do not cover terminal reschedules; refusing matches native terminal behavior) |

Pinned details:

- **Create-notification initial state (question 4):** the default is
  `initialized`; a create notification signalling `confirmed` is accepted
  (the external tool legitimately books confirmed visits); **any other
  initial state is rejected** `initial-state-not-allowed` (a create reporting
  `completed`/`failed`/`cancelled` with no prior record is a data error — the
  appointment is never created in a terminal state).
- **No-op case:** a notification whose state equals the record's current
  state and whose reschedule fields are absent or equal to the committed
  values changes nothing, writes no transition entry, publishes nothing and
  is **not** a rejection (it is an idempotent re-application — the spec's
  "re-delivered notification does not duplicate" scenario and its "state and
  time window unchanged" THEN clause). A re-delivered create for an existing
  record takes this branch (match-first, create-else-update — D6).
- **Applied state changes** append the delivered `transitions` entry
  (`transition_entry`, `by = 'system:<source_system_id>'`) and set the typed
  timestamp column (`confirmed_at` / `completed_at` / `failed_at` /
  `cancelled_at`) exactly as the native path does — the spec's "completion
  timestamp / cancellation timestamp in subsequent reads" scenarios.
- **OCC-retry interaction (question 4):** the policy runs **inside** the
  ingestion transaction against the row as re-read at retry time
  (`db.transaction` re-executes the whole function on `40001`/`OC000`), so a
  concurrent application of the same fact converges (second run takes the
  no-op branch) and a stale notification's rejection is re-derived from the
  committed state — permanent, acked, never retried.
- **Rejection reasons (closed set, all non-empty `code` + `reason` in the
  audit row):** `project-unresolvable`, `site-unresolvable` (siteRef present
  but not belonging to the project), `initial-state-not-allowed`,
  `state-transition-not-allowed`, `terminal-reschedule-not-allowed`,
  `payload-invalid` (the closed Pydantic model fails on the PM side — the
  hub ingress now enforces the same closed participant/place shape the
  consumer model validates (RC-1/m-2207), so a hub-published event that still
  fails the consumer's model is defense in depth and should never occur).
  Every rejection: record UNCHANGED, audit row
  appended **in the same transaction as the (non-)change** (the ADR-0021
  pattern), structured log with `correlation_id`, **no event published**
  (the outbox row exists only inside successful transactions).

#### 4. Native-mutation guard (question 6 — D8, in the delivered handlers)

- **Placement:** `appointments.patch_appointment` (PATCH is the **only**
  mutation path — there is no separate cancel endpoint; cancellation is a
  status patch). The guard sits **after the Cedar decision
  (`_authorize_manage`) and before the `work()` transaction**, reading the
  probe-loaded row: `if row["source"] == "external": raise
  domain.state_conflict(...)` — the probe read is the committed state and
  `source` is **immutable for the row's lifetime** (created native or
  external, never flipped), so the probe-time check is sound without a second
  read inside `work()`. `create_appointment`, list and get are untouched.
- **The refusal:** `409 StateConflict` — `code: "409"`,
  `reason: "StateConflict"`, `message`: `"appointment is externally sourced
  (system 'ext-sched', external reference 'ext-appt-1'); the external system
  is authoritative"` — the naming follows the delivered 409 message style.
  Commits nothing, publishes no event (the guard runs before any transaction
  opens), logged with the correlation id at WARNING.
- **Native-path behavior is bit-for-bit unchanged** — the guard is one
  `source` check on a row that, for every delivered scenario, is `native`
  (no external records existed when the delivered scenarios were written).
- **Traceability (D8's open thread):** **resolved** — the ADDED requirement
  **"Native mutations of externally sourced appointments are refused"** now
  exists in `specs/project-management/spec.md` (the requirement plus 3
  scenarios: native PATCH refused, native cancellation refused, and the same
  native mutation on a natively sourced appointment succeeding), closing
  threat-model item **tm-1**; its behavior is exactly this guard (409
  `StateConflict`, record unchanged, no event, native rules unchanged).

#### 5. PM router (`project_management.router.handler`) — additive fields only

List/get handlers serialize the new columns through the delivered
`appointment_to_resource` (three added keys — `source`, `sourceSystemId`,
`sourceExternalRef`); `fields=` selection works unchanged (the delivered
`apply_fields` reads the resource dict). No handler logic changes.

### Integration

| System | Direction | Transport | Auth | What this change adds |
|---|---|---|---|---|
| External fulfillment tool (simulator / stub target / live — all via one registry entry) | **inbound** | `POST /notifications/{systemId}` (HTTPS webhook on the hub API) | the entry's callback verification config: HMAC (timestamped, 5-min replay window, constant-time) or OAuth bearer (pinned host, SSRF-guarded) — delivered rules, one shared helper | the only new inbound surface. **No outbound call is made on this path** — the SSRF guard has no surface here and no caller-supplied URL is ever fetched. Body bounded at 256 KB; payloads never logged in full (redacted summary + `payload_hash`, delivered hub pattern) |
| event-hub publish boundary | outbound (hub **first time** + PM) | `POST {GALAXY_HUB_PUBLISH_URL}/publish` (M2M bearer) | hub: the new dedicated publisher client bound to `sourceComponent == "integration-hub"` (additive Cedar permit); PM: its delivered publisher identity, reused | the hub's publisher secret is a component M2M secret (Secrets Manager only — `galaxy/dev/integration-hub/m2m-client-secret`) |
| EventBridge bus → PM flowback queue | internal | bus rule (source prefix `urn:galaxy:integration-hub`) → SQS + DLQ (ESM) | IAM (rule + queue) | the delivered per-consumer queue pattern; the new listener is registered at deploy (below) |
| Secrets Manager | outbound (hub) | `GetSecretValue` | IAM | additive scope: the hub's publisher secret; the per-entry notification verification secret lives in the **delivered** registry namespace (`galaxy/dev/integration-hub/registry/<systemId>/callback-hmac`) — no new secret class |

**Connector type:** none — this is not a connector transport. The delivered
four transports (rest-sync / rest-callback / rest-poll / queue) describe calls
the hub **makes**; the notification ingress is a new ingress *route* (ADR-0030
D1), deliberately outside the connector vocabulary (the registry-model
deviation, D2 — the optional `inbound` declaration + the `notification`
mapping direction are the only registry-model additions, and they follow the
0013–0015 CHECK-extension precedent).

**Deploy-time listener registration (question 5 — the delivered #6 pattern):**
the `Galaxy-dev-ProjectManagement` stack gains a **second** registration
custom resource beside the delivered one: the same
`HubRegistrationFunction`-shaped small Lambda (or the same function with a
second CR instance) calling `POST {hubApiUrl}/tmf-api/event/v4/hub` with
`{ "callback": "sqs:project-management-flowback", "query": "component=integration-hub" }`
using the component's **own M2M client** — the delivered
`projectManagementRegisterHub` Cedar grant already covers the `registerHub`
action for this client, so **no new Cedar policy is needed for registration**.
Ensure-idempotent (201 → done; 409 AlreadyRegistered → done; any other error
→ fail the deploy); the hub provisions the rule from the query
(`derive_rule_pattern`: `component=integration-hub` → source-prefix match) and
verifies the pre-provisioned queue's dead-letter policy (maxReceiveCount 5);
the queue carries no `owner=event-hub` tag (the delivered convention). The
delivered registration (`component=product-ordering`), its queue and its rule
are **untouched** (D5 — parallel-wave safety + failure isolation).

**JSONata mapping templates needed for tests and demos** (question's integration
part): one `notification` mapping per demo system — the `ext-sched` entry's
`appointment-notification` mapping (vendor `{eventId, appointmentId,
projectCode, siteCode, category, windowStart, windowEnd, crew[], changeType,
status}` → the internal shape) is the canonical test fixture; its v2
(drop/keep `siteRef`) is the no-redeploy scenario fixture. The fulfillment
simulator (skeleton #8) will own the vendor-side booking API + signed
notification delivery with configurable latency/failure/scenarios — the same
control-API treatment as its callbacks (D12; not a requirement of this change).

**Simulator scenarios for tests and demos:** none required (no new
simulator). Test harness drives `POST /notifications/{systemId}` directly with
correctly signed requests (a test helper computes the HMAC over the canonical
string with a fixture secret) — exercising the identical platform path the
simulator would (D12, m-1524's sequencing note recorded on the board).

### MCP and agents

**None in this change** (proposal scope). Seams recorded for downstream: the
hub's notification operation and the PM's appointment list/get stay on the
delivered TMF630-shaped contracts, so they double as future AgentCore Gateway
tool surfaces without rework; the project-status agent (roadmap #13) can
surface external appointments through the existing appointment tools once
delivered; the integration-onboarding agent can propose `notification`
mappings from an uploaded OpenAPI through the delivered mapping-proposal
endpoint (stored `proposed`, human-activated). No model profiles, no eval
cases, no AgentCore changes here.

### UI

**No UI change** (proposal Impact). The Project Portal already lists
appointments for a project — external rows appear through the same API, same
scoping, same headers; the additive readOnly source fields are optional
rendering input (a source badge/filter is UI polish owned by roadmap #22–23 —
the HLD's Open Question). Live updates need no new AppSync Events channel:
the Portal's delivered appointment views refresh off the delivered PM events,
which the flowback announcements now also feed. Studio needs no new screen;
the registry/onboarding UIs gain the optional `inbound` declaration as a form
field when their owners extend them (not this change).

### Security and IAM

Threat-model inputs for the security reviewer (the HLD › Security section is
the narrative; this pins the grants):

**Per-function permissions (least privilege, additive only):**

- **Hub router function** (delivered role, extended):
  - `secretsmanager:GetSecretValue` on `galaxy/dev/integration-hub/m2m-client-secret*`
    (**new** — the publisher secret; the wildcard is confined to this path,
    the delivered billing-bridge-scoping pattern);
  - its delivered DSQL connect grant covers the two new hub tables (same
    cluster, same schema — no per-table grant exists in DSQL);
  - its delivered registry-callback-secret read scope is unchanged (the
    notification route reuses the entry's `callback.secretArn` through the
    same helper);
  - **no** new DynamoDB (the correlation store is untouched — the route never
    writes it), **no** SQS, **no** VP grants (the route makes no Cedar call —
    it is the external system's ingress, authenticated by signature/bearer).
- **PM flowback consumer function** (new role):
  - DSQL connect on the shared cluster (the delivered PM-function grant
    pattern);
  - `dynamodb:GetItem / PutItem / ConditionCheckItem / UpdateItem /
    DeleteItem` on the shared `galaxy-event-dedupe` table — **all five verbs**
    (the m-0928 lesson; the delivered consumer's exact grant);
  - `sqs:ReceiveMessage / DeleteMessage / GetQueueAttributes /
    ChangeMessageVisibility` on the flowback queue + DLQ only;
  - `secretsmanager:GetSecretValue` on `galaxy/dev/project-management/m2m-client-secret*`
    (the delivered PM publisher secret — the announcements reuse the delivered
    publisher identity);
  - **no** Cedar/VP grant — ingestion is system-initiated and makes no
    user-level decision (D11); **no** S3, **no** X-Ray writes beyond the
    delivered tracing setup.
- **PM hub-registration function:** unchanged (the second CR instance reuses
  the delivered function + its secret scope; the `registerHub` Cedar grant is
  already in place).

**Additive identity entries (question 7):**

1. `PUBLISHER_REGISTRY` in `Galaxy-dev-ComponentIdentities` gains one entry:
   `{ component: 'integration-hub', clientName: 'galaxy-dev-integration-hub-m2m',
   secretName: 'galaxy/dev/integration-hub/m2m-client-secret' }` (the
   ADR-0003/0004 pattern). Its client id joins the event-hub's
   `GALAXY_AUTH_AUDIENCE` automatically (`componentM2mClientIdList` derives
   from the whole registry — the delivered derivation, so the hub's publish
   tokens pass the audience check with no event-hub prop change; the m-1252
   lesson is already handled by that derivation).
2. Cedar policy `name/integrationHubPublishBinding` in the shared policy
   store — the delivered billing-bridge precedent verbatim in shape:
   `permit(principal == Client::"<hubPublisherClientId>", action ==
   GalaxyIdentity::Action::"publishEvent", resource) when {
   context.sourceComponent == "integration-hub" };` — the hub can publish
   **only** as its own source (the publish boundary's caller↔component
   binding, TM-01). Placed in the `Galaxy-dev-IntegrationHub` stack (it
   already depends on ComponentIdentities — no cycle; the m-1333 lesson).
3. `Galaxy-dev-IntegrationHub` gains props `integrationHubPublisherClientId`
   + `hubPublishUrl` (wired in `bin/galaxy.ts` from ComponentIdentities /
   EventHub outputs) and the router env additions below.

**Callback authentication:** the delivered per-entry rules apply verbatim to
the new route (one shared helper — no second auth implementation); the route
accepts **only** signature/bearer, never user tokens (the delivered TM-IH-03
rule extends to it).

**Injection / validation:** JSONata expressions remain the delivered
compile-validated, data-only, time-limited artifacts; the mapped payload is
validated against the closed Pydantic model **before** the outbox row and
before any PM-side write; project/site references resolve with parameterized
SQL inside the transaction; `assert_no_secrets` guards every outbox row and
every audit row before write (delivered); raw vendor bodies are size-bounded
and never logged in full.

**Fail-closed defaults (unchanged from the HLD):** absent/invalid signature →
rejected before mapping; unregistered system or missing declaration → 404 with
nothing mapped; mapping failure → audited, nothing published; unresolvable
project → nothing created, rejection audited; rejected flowback → no event;
Cedar fails closed on the publish boundary (a malformed/foreign source 403s
before validation).

### Configuration

**Environment variables (additive):**

| Function | Variable | Value |
|---|---|---|
| hub router | `GALAXY_HUB_PUBLISH_URL` | the event-hub publish endpoint (`{hubApiUrl}/tmf-api/event/v4/publish`) — the delivered `HubPublisher` default env name |
| hub router | `GALAXY_M2M_CLIENT_ID` | the new `integration-hub` publisher client id |
| hub router | `GALAXY_AUTH_TOKEN_ENDPOINT` | the Cognito token endpoint (delivered stack output) |
| hub router | `GALAXY_M2M_SECRET_NAME` | `galaxy/dev/integration-hub/m2m-client-secret` |
| PM flowback consumer | `EVENT_DEDUPE_TABLE_NAME` | the shared dedupe table (the delivered consumer's fail-fast env) |
| PM flowback consumer | `GALAXY_M2M_CLIENT_ID` / `GALAXY_AUTH_TOKEN_ENDPOINT` / `GALAXY_M2M_SECRET_NAME` / `GALAXY_HUB_PUBLISH_URL` | the delivered PM publisher identity (reused) |
| PM flowback consumer | the delivered DSQL connection env (cluster endpoint/secret/region) | the shared PM cluster |

**SSM parameters:** none new — the platform keeps config in stack env + the
delivered SSM conventions; no SSM path is added by this change.

**Event-hub config (the only cross-stack edit):**
`GALAXY_OUTBOX_TABLES` += `hub_outbox` (comma-separated list on the sweeper
function — the delivered per-table containment tolerates the table pre-deploy,
so the deploy order below is safe in either direction; **no event-hub code
change**).

**Stack changes (no new stack — question 7):**

- `Galaxy-dev-IntegrationHub`: the new route (API Gateway already fronts the
  router — one more method+path on the existing HTTP API, payload limit
  default), the four migration additions (0016–0023 above), the router env
  additions, the publisher-secret scope, the new stack props.
- `Galaxy-dev-ProjectManagement`: the flowback queue + DLQ (pre-provisioned,
  the delivered queue pattern, `maxReceiveCount` 5, no `owner=event-hub` tag),
  the ESM + the new consumer function, the second deploy-time registration
  CR, the seven migration files (0115–0121 above).
- `Galaxy-dev-ComponentIdentities`: one `PUBLISHER_REGISTRY` entry.
- `Galaxy-dev-EventHub`: the `GALAXY_OUTBOX_TABLES` value only.
- Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
  IntegrationHub → ProjectManagement (additive edits only; the HLD's order).
- **Feature flags:** none — the path is inert until a registry entry declares
  an `inbound.notification` channel, which is itself the switch (per-system,
  per-deploy: no code deploy, no flag service).

### Error model

**Hub notifications route** (TMF `Error` schema throughout; statuses per the
contract's response table):

| Situation | Status | `reason` | Notes |
|---|---|---|---|
| Unregistered / deleted `systemId`; live entry without `inbound.notification` | 404 | `NotFound` | logged with correlation id; nothing mapped/published |
| Missing/malformed/mismatched/stale signature; invalid bearer | 401 | `InvalidSignature` / `Unauthorized` | delivered receiver semantics verbatim |
| Body over 256 KB | 400 | `PayloadTooLarge` (`InvalidInput` kind) | before any evaluation |
| Mapping evaluation failure; closed-model validation failure (missing window, unknown eventKind, no externalRef, no stable notificationId, bad state enum) | 400 | `InvalidNotificationPayload` | audit row `outcome=rejected_mapping` + `payload_hash`; nothing published |
| Accepted but immediate publish failed | 503 | `ServiceUnavailable` | retryable; converges on the dedupe branch; sweeper backstop |
| Unhandled fault | 500 | delivered `map_exception` mapping | logged; rows (if any) follow the outbox guarantee |

**Downstream-error mapping into TMF errors (the question's mapping rule):**
external-system *transport* faults never surface on this route (no outbound
call is made); the publish boundary's own failures map as above (boundary
`400 InvalidEnvelope` for a malformed envelope — unreachable here because the
closed model + `build_envelope` guarantee shape — and `503` for boundary
unavailability); DSQL OCC exhaustion after 5 retries → 500 (delivered
mapping); the PM consumer has no HTTP surface — its equivalents are the
permanent-ack rejections (`project_flowback_rejection` rows with the closed
`reason_code` set, D10's recorded reading of the delta's "4xx" wording) and
the transient-failure batch-item failures (SQS redelivery → DLQ).

**PM-side native-mutation refusal (D8):** `409 StateConflict` with the
message naming the external system + reference (Handlers › 4) — the delivered
`domain.state_conflict` kind, no new error code introduced.

**Correlation:** every error response carries `X-Correlation-Id` (the
delivered correlation step generates one when the delivery supplies none);
every error log line carries `correlation_id` + `system_id` (and the
`external_ref`/`notification_id` when extracted) — never the raw payload.

### Test design hooks

Traceability plan — every spec scenario (5 PM + 3 hub… precisely: 5
project-management requirements / 14 scenarios — including the ADDED D8
refusal requirement and its 3 scenarios — and 3 integration-hub requirements
/ 8 scenarios) to an automated test:

**Hub (`tests/integration` + `tests/unit`, durable runner NOT needed):**

- *Signed notification accepted* + *booking published as one event*: register
  `ext-sched` (fixture secret) + an active `notification` mapping → signed
  POST → assert 200 `accepted`, exactly one bus envelope (captured via a
  fake publisher transport) with the contract's consts/extensions.
- *Reschedule published as state-change event*: the update-kind fixture →
  `AppointmentStateChangeEvent` + the new window + `externalid`.
- *Mapping update takes effect without redeploy*: activate mapping v2 (keeps
  `siteRef`) → next delivery's payload carries it — proves the no-cache
  active-version read.
- *Re-delivered notification not published twice*: deliver the identical
  notification twice → first `accepted`, second `duplicate`, exactly one
  envelope, one `hub_notification` row.
- *Unregistered system 404*: unknown id and a registered-without-declaration
  id → 404 + TMF Error + zero envelopes + correlation-id log.
- *Unsigned notification rejected*: no signature → 401, no mapping evaluated,
  no publish.
- *Mapping failure rejected and audited*: payload without a time window → 400
  `InvalidNotificationPayload` + `hub_notification` row
  (`outcome=rejected_mapping`, `payload_hash`, correlation id) + zero
  envelopes.
- Unit: the closed Pydantic model's per-eventKind rules; the notification-id
  derivation fixture; the dedupe-hit branch (unpublished-row republish +
  duplicate ack); the 256 KB bound; the HMAC canonical-string helper shared
  with the callback route (one test proves both routes verify identically).

**PM (`tests/unit` for the pure policy + `tests/integration` for the
consumer/transaction):**

- *External appointment appears in the list*: seed the create event →
  consumer → `GET /appointment?customerProjectId=…` returns the row with the
  notification's window/participants/place/category + source attribution
  (`ext-sched` / `ext-appt-1`) + `X-Total-Count` / `X-Result-Count` counting
  it with a native row.
- *Redelivered notification does not duplicate*: same notification twice →
  one record, state/window unchanged (eventId dedupe + match-first both
  covered — the second delivery also arrives with a **fresh** eventId to
  prove the match-backstop).
- *Unassigned PM 403*: the delivered Cedar fixture — 403 + no data (zero new
  policy; D11).
- *Unknown project rejected and audited*: `proj-unknown` → no appointment +
  `project_flowback_rejection` row (non-empty code/reason + correlation id) +
  ack + **no announcement event**.
- *External reschedule visible without re-entry*: confirmed record +
  reschedule → new window on the next list (D7's confirmed-reschedule rule).
- *External completion flows back*: confirmed → completed → state +
  `completed_at`.
- *External cancellation removes from upcoming*: confirmed → cancelled →
  state + `cancelled_at` + the upcoming-query exclusion.
- *Backward transition refused and recorded*: completed record + confirmed
  notification → record unchanged + rejection row (`state-transition-not-
  allowed`) + ack.
- *External completion publishes a state-change event*: exactly one
  `AppointmentStateChangeEvent`, appointment id as subject, payload reports
  `completed`, inbound `correlationid` carried.
- *First ingestion publishes a create event once*: exactly one
  `AppointmentCreateEvent`; re-applying publishes none.
- *Rejected flowback publishes nothing*: zero outbox rows on every rejection
  branch (parameterized over the closed reason set).
- *D8 guard*: native PATCH on an external record → 409 + record unchanged +
  zero events + log; the same PATCH on a native record → the delivered rules
  bit-for-bit (the delivered appointment suite stays green unmodified —
  parallel-wave proof).

**Test hooks the build needs:** a test-only signing helper (HMAC over the
canonical string with a fixture secret — the simulator's callback-signing
pattern); a fake `HttpTransport` for `HubPublisher` (the delivered
injectable-transport seam); a seeded `ext-sched` registry entry + active
notification mapping fixture (v1 and v2 for the no-redeploy scenario); the
dedupe-table fake (moto). Coverage target ≥ 80% on the changed packages
(AGENTS.md §8.7); Schemathesis runs against the two bumped OpenAPI contracts
(additive fields must not break the delivered examples).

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