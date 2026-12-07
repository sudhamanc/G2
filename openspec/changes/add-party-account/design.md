# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is intentionally a
> placeholder listing the questions it must answer.

## Context

See `proposal.md` for motivation. What shapes the approach:

- **Delivered foundation (consume as-is, no rework):** `packages/py-common`
  (`galaxy_common`: `tmf_handler` with required-by-default auth, TMF resource/
  error models, DSQL `transaction` with bounded OCC retry, `OutboxWriter` +
  `HubPublisher` + the CloudEvents/TMF688 envelope, idempotency, fail-closed
  `authorize` policy helper that reads `identity_customer_assignment` at
  decision time and passes `assignedCustomers` in the Cedar context),
  `services/identity-access` (Cognito pool, Verified Permissions store, the
  delivered PM-to-customer assignment mechanism and its row-filtering pattern),
  and `services/event-hub` (TMF688 hub, the hub-boundary publish endpoint —
  ADR-0001 — per-registration delivery, the scheduled outbox sweeper and the
  `GALAXY_OUTBOX_TABLES` registry).
- **Decided architecture:** AGENTS.md §2 (component map — `party-account` owns
  TMF629/632/666 as *references to sources of truth*; "Galaxy updates them and
  does not own them"), §5 (Python 3.13, API Gateway HTTP API + Lambda, Aurora
  DSQL, EventBridge custom bus, Cognito + Verified Permissions) and §7
  (us-east-2 only, no VPC/NAT, Free-plan services, idle cost ≈ $0).
- **Position in the initiative:** change 2 of 24 in the full-platform roadmap.
  billing-bridge (change 4), project-management (change 6) and the UIs that
  follow resolve customers, parties and billing accounts **against this
  component**; it builds the registry and the party simulator, none of those
  consumers.
- **Board resolution m-0301 (product-analyst, confirmed by this design):**
  party-account is a **read-only reference/projection** component — sync is the
  only write path; assignment ownership stays with `identity-access`;
  acceptance enforcement stays with `product-ordering`; only TMF632 party-role
  events are emitted; the party simulator is the customer source of truth.
- **Outbox convention (m-0027 resolution, confirmed in add-product-catalog
  D7/D9 and add-product-ordering D11):** each publisher owns a
  component-prefixed outbox table in the shared DSQL cluster; the single hub
  sweeper iterates the CDK-maintained `GALAXY_OUTBOX_TABLES` registry. This
  change adds `party_account_outbox` to that registry.
- **Simulator pattern (ADR-0008, delivered with add-cpq-simulator):**
  simulators are standalone deployable units with their own API endpoint,
  ephemeral run state in a simulator-owned DynamoDB single table, and an
  admin-protected `/_sim/*` control API. The party simulator repeats this
  shape.
- **Component identities (ADR-0003/0004):** publishing components get a
  dedicated M2M client provisioned by the `Galaxy-dev-ComponentIdentities`
  registry stack (deployed after Identity, before EventHub); the hub audience
  and the sweeper registry are additive EventHub config.
- **Known event-hub caveat (board m-0082):** listeners registered with an
  `eventType` query have silently missed events once; the `component=` (source
  prefix) filter is the reliable registration path. The demo registers with
  `component=party-account`.

## Goals / Non-Goals

**Goals (design-level):**

- A read-only, TMF630-conformant reference registry — `Customer` (TMF629),
  `PartyRole` (TMF632), `Account` (TMF666) — projected from a registered
  system of truth, every reference identifying its system of record, served by
  one Python service on the delivered `galaxy_common` patterns.
- A sync mechanism with **detectable staleness** (last-synced timestamps),
  **failure isolation** (last-known-good references survive a failed sync; the
  failed run is recorded; the next schedule retries) and **two triggers**
  (scheduled sweep + on-demand refresh), both entries sharing one idempotent
  sync routine.
- Order party-context resolution as a pure, atomic read operation over sync
  REST and an async channel sharing one idempotent handler — resolved
  references plus an explicit unresolvable list with reasons.
- Interaction recording with `Idempotency-Key` idempotency and role gating
  (admin, order-operations), retrievable per party and per order.
- PM visibility scoping on the component's own collections, reusing the
  delivered assignment mechanism and the delivered Cedar-context pattern — no
  new assignment storage.
- A party simulator (ADR-0008 shape) that is the customer source of truth
  stand-in: seeded, mutable, scenario-configurable, admin-protected control
  API, published description — swappable for a live system by configuration.

**Non-Goals:**

- No authoring of party data: Galaxy never creates, updates or deletes
  customers, parties or accounts in the source of truth — sync only (proposal
  scope; ADR-0010).
- No acceptance enforcement (rejecting an order with an unresolvable billing
  account) — `product-ordering`'s obligation when it integrates resolution
  (board m-0301).
- No assignment management or audit — delivered `identity-access`.
- No sites/addresses (TMF673/674), no UI, no ADK agent, no MCP tool exposure
  (proposal scope; roadmap changes 6, 12, 15+).
- No integration-hub registration for the party system — the source-of-truth
  endpoint is environment configuration until the hub delivers the registry
  (proposal assumption); this change builds no connector machinery.
- No durable executions, no plan coordination — party-account is plain
  event-driven Lambdas plus one scheduled sync.

## Decisions

- **D1 — One service, one HTTP API, one router Lambda; three TMF base paths.**
  `services/party-account` exposes one HTTP API (`galaxy-dev-party-account`)
  serving the three TMF base paths — `/tmf-api/customerManagement/v5`
  (TMF629 `customer`), `/tmf-api/partyManagement/v5` (TMF632 `partyRole`),
  `/tmf-api/accountManagement/v5` (TMF666 `account`) — plus clearly-marked
  Galaxy extensions (resolution, interactions, sync-run resources) under a
  fourth base path. Auth is handler-side (`tmf_handler(auth=AuthConfig(...))`)
  so 401s keep the TMF `Error` body, the delivered pattern. *Alternative
  rejected:* one API per TMF spec — three APIs, three audiences and three
  deploy units for one component group; the baseline convention is one
  component group = one API (identity-access precedent).
- **D2 — Read-only projection; sync is the only write path (ADR-0010).**
  Projected references live in `party_customer`, `party_role` and
  `party_account` tables; each row carries `external_id` (the system-of-record
  identifier, UNIQUE per system of record), `system_of_record`, and
  `last_synced_at`. Sync **upserts only** — a reference absent from a later
  source listing is never deleted or dropped (last-known-good survives);
  staleness is observable through `last_synced_at`. There are no create/patch/
  delete operations on the three TMF resources — the contract exposes list/get
  only. *Alternative rejected:* full TMF629/632/666 CRUD — contradicts
  "Galaxy does not own sources of truth" (AGENTS.md §1.1) and board m-0301.
- **D3 — Sync: scheduled sweep + on-demand refresh, one routine, failure
  isolation via sync-run records (ADR-0010).** The scheduled sweep is an
  EventBridge Scheduler rule (interval = deployment configuration) invoking a
  sync entry that pulls the full source listing (customers, party roles,
  accounts), upserts the projection, and diffs party roles to decide events.
  On-demand refresh (sync REST `POST` trigger + async queue entry, one
  idempotent handler, admin-gated) runs the same routine scoped to one
  customer (or all) **synchronously within the request** — at showcase scale a
  single-customer refresh is fast, and the spec scenario "subsequent lookups
  return the new name" must hold when the trigger returns. Every run writes a
  `party_sync_run` record (trigger, scope, status, reason, counts). A failed
  run leaves all references untouched and records the failure; the next
  scheduled run retries. *Alternative rejected:* a durable execution per sync
  run — the sync is seconds-long, single-shot work; a plain Lambda with a
  run-record ledger is simpler and adds no durable-execution surface.
- **D4 — Events: TMF632 party-role events only, diff-based, via the
  transactional outbox (ADR-0010).** A sync that introduces a new party role
  writes `PartyRoleCreateEvent`; a sync that changes an existing party role's
  attributes writes `PartyRoleAttributeValueChangeEvent` — each outbox row
  committed in the **same DSQL transaction** as the projection upsert
  (`OutboxWriter`, table `party_account_outbox` per the m-0027/D9 convention),
  published right after commit via `HubPublisher`; the hub sweeper recovers
  unpublished rows. Customer and account changes publish **no** hub event
  (spec requirement — TMF629/TMF666 publish no standard event names in the
  versions used); they are observable through `last_synced_at` and the
  sync-run record. Envelope: `subject` = party role id, `correlationid` = the
  sync run's correlation id, **no `orderid`** (not order-scoped).
- **D5 — Order party-context resolution is a pure atomic read.** The
  resolution operation accepts the order's `relatedParty` entries and
  `billingAccount` reference (sync REST + async queue, one idempotent
  handler, `Idempotency-Key` required) and returns the resolved references
  plus an explicit unresolvable list with a reason per entry. It writes
  nothing, so "leaves no partial context behind" is structural. Enforcement at
  acceptance is `product-ordering`'s (board m-0301); this change proves the
  operation against the party simulator. *Alternative rejected:* resolving and
  caching a per-order context row — no consumer needs persistence yet;
  product-ordering's refinement can cache if it ever does.
- **D6 — Interaction recording: one command, two entries, role-gated.**
  `POST` interaction (sync REST + async queue, one idempotent handler,
  `Idempotency-Key` required) records type, timestamp, content against a party
  and optionally links an order reference; retrievable per party and per
  order. Recording is gated by a fail-closed Cedar decision to **admin and
  order-operations** callers. The `orderOperations` role is seeded additively
  in this change (the delivered `catalogManager`/`eventOperator` pattern:
  `identity_role` row `is_system=true` + Cognito group) so the gate is
  testable without a manual admin step — the proposal assumption allows this
  ("created through the delivered TMF672 role management" — seeding *is* that
  management, applied at deploy). *Alternative rejected:* waiting for a manual
  role creation — an untestable gate in CI.
- **D7 — PM scoping reuses the delivered assignment mechanism, keyed on the
  system-of-record external id (ADR-0011).** party-account holds no
  assignments. Reads go through the delivered `galaxy_common.policy.authorize`
  helper: for user principals it reads the caller's
  `identity_customer_assignment` rows at decision time and passes them as
  `assignedCustomers` in the Cedar context (the delivered convention —
  components never hand-assemble Cedar requests). Collection queries are
  decided once ("may read the party collections") and then **row-filtered** by
  the caller's assigned customer keys; direct item requests are decided per
  item with the item's customer key in context; deny → TMF 403 with no item
  data. The scoping key is the projected customer's `external_id`
  (system-of-record id): the demo seed aligns the party simulator's seeded
  customer external ids with the identity-access demo customer keys
  (`customer-a`, `customer-b`), so the delivered PM→customer-A assignment
  scopes party-account's data with **no code change to identity-access**.
  Party roles and accounts carry their customer's external id as a typed
  column for the filter. *Alternative rejected:* mapping assignments through
  identity-access's `demo_customer` registry — that registry is demo-scope
  sample data; keying on the system-of-record external id is the convention
  that survives the live-system swap (ADR-0011).
- **D8 — Party simulator: ADR-0008 shape, open data endpoints, admin-only
  control API.** Standalone stack `Galaxy-dev-PartySimulator` with its own
  HTTP API and router Lambda; run state (seeded customers/party roles/accounts,
  config, scenario) in a simulator-owned DynamoDB single table, on-demand with
  TTL; reset = delete-and-reseed. The **data endpoints** (lookup by id and
  external id, create, update/rename) are vendor-style and unauthenticated —
  they stand in for a real source-of-truth API reachable over the public
  internet, and the spec scopes admin protection to the control endpoints
  only; flagged for the security reviewer. The **control API**
  (`/_sim/party/*`: scenario selection, configuration, seeding, reset) is
  handler-side Cognito JWT + the delivered `admin` role (the CPQ-simulator D7
  pattern — no new role, no new Cedar policy). Scenarios `happy`, `stale-data`
  and `down` deterministically control responses for the duration of the run;
  invalid configuration → TMF-shaped 400 with the previous config retained.
  **No M2M client** — the simulator makes no outbound calls (party-account
  pulls from it), so unlike the CPQ simulator it needs no ComponentIdentities
  entry. *Alternative rejected:* admin-protecting the data endpoints too —
  party-account's sync would then need a machine credential against a
  "vendor" API, and the spec's lookup scenarios name no token.
- **D9 — Dedicated M2M publisher identity via ComponentIdentities (ADR-0003/
  0004 pattern).** `galaxy-dev-party-account-m2m` is provisioned by the
  delivered `Galaxy-dev-ComponentIdentities` registry stack (additive entry);
  its secret goes straight to Secrets Manager; a Cedar policy pins it to
  `context.sourceComponent == "party-account"` (the publish-binding pattern).
  Additive EventHub changes: the client id joins `GALAXY_AUTH_AUDIENCE`, and
  `party_account_outbox` joins `GALAXY_OUTBOX_TABLES`.
- **D10 — Source-of-truth endpoint is environment configuration.** The sync
  client calls a fixed base URL from stack configuration
  (`PARTY_SYSTEM_BASE_URL`), never a caller-supplied URL — no SSRF surface in
  this change. Swapping the party simulator for a live system is a
  configuration change (the platform's live-onboarding goal, proposal
  assumption). When integration-hub delivers the system registry, the registry
  entry (auth type, timeouts, retry, SSRF guard) replaces this config — the
  sync routine's call site is the seam. *Alternative rejected:* building a
  minimal registry now — integration-hub is not delivered; a parallel registry
  would be throwaway.
- **D11 — One async command queue for the three async entries.** A single SQS
  queue + DLQ (`maxReceiveCount` 5) carries the async entries for resolution,
  interaction recording and refresh triggering, discriminated by a message
  attribute; a consumer Lambda runs the **same idempotent handlers** as the
  REST entries (the product-ordering intake pattern). The queue is IAM-only —
  `SendMessage` is granted per-stack to the roles that legitimately send
  (deploy/test roles today; product-ordering and order-operations backends
  when they land). *Alternative rejected:* one queue per entry — three queues,
  three DLQs and three consumer Lambdas for showcase-scale traffic; the
  discriminator keeps the one-handler-per-command invariant.
- **D12 — No new platform machinery.** Everything platform-side (bus, publish
  boundary, sweeper, idempotency table, DSQL cluster, policy store, Cognito,
  ComponentIdentities registry) is consumed as-is; the only touches to
  existing stacks are **additive** (Cedar policies, the `orderOperations` role
  seed, the sweeper-registry entry, the M2M client, the hub-audience entry).

## Risks / Trade-offs

- **[Sync pull does not scale to a real enterprise source of truth]** →
  Accepted at showcase scale (≤ a few hundred customers). The sweep is a
  paginated full listing; a live system with change-tracking would need an
  incremental pull — a connector concern for the integration-hub era, not a
  spec concern. The sync-run record makes the pull mode visible.
- **[Scheduled and on-demand syncs can overlap]** → Upserts are idempotent
  (keyed on `external_id` + system of record); bounded OCC retry absorbs
  conflicts; duplicate events are effect-free (consumers dedupe on `eventId`).
  The sync-run record shows both runs; no correctness dependency on ordering.
- **[Party simulator data endpoints are unauthenticated and mutable]** →
  Demo infrastructure standing in for a vendor API; the spec explicitly scopes
  admin protection to control endpoints. Flagged for the security reviewer;
  when a live system is swapped in, the registry's auth configuration governs
  (D10). The simulator holds only seeded demo records.
- **[PM scoping depends on assignment `customer_key` matching the projected
  customer's `external_id`]** → The demo seed aligns them (D7/ADR-0011). If a
  live system's external ids differ from the assignment keys, scoping silently
  returns nothing — documented as the convention's contract; the future fix is
  assignment validation against the party-account registry (a later change),
  not a schema change here.
- **[Stale-data scenario semantics]** → The spec requires deterministic
  control "for the duration of the run"; the exact freeze mechanics (snapshot
  at scenario selection vs. serve-seed-records) are an LLD choice — either
  satisfies the scenario.
- **[Event listeners may miss `eventType`-registered deliveries (board
  m-0082)]** → The demo and smoke register listeners with `component=
  party-account` (the reliable source-prefix filter) and assert the delivered
  envelope's type/payload.
- **[Hub publish is a synchronous hop after commit]** → Accepted (ADR-0001):
  the outbox row is committed first, so a hub outage delays, never loses, an
  event; the sweeper recovers. Sync runs and API responses never block on the
  bus.
- **[One more Secrets Manager secret per component]** → ~$0.40/month (the
  accepted ADR-0003 category). No hourly-charged service is introduced.

## Migration Plan

All changes are **additive**; no existing table, policy, queue or stack
behavior changes.

0. **(Additive platform entries, deploy before the new stacks)**
   - `Galaxy-dev-ComponentIdentities`: add the `party-account` publisher
     registry entry (client + secret via the delivered `m2m-provisioner`).
   - `Galaxy-dev-EventHub`: `GALAXY_AUTH_AUDIENCE` gains the party-account
     client id; `GALAXY_OUTBOX_TABLES` gains `party_account_outbox`.
   - `Galaxy-dev-Identity`: the new Cedar-schema action registrations
     (`readPartyData`, `recordPartyInteraction`, `triggerReferenceSync`) and
     the `orderOperations` role seed.
1. Deploy `Galaxy-dev-PartySimulator` (independent of the platform stacks
   beyond Identity for the control-API auth; deployable any time). Seed the
   demo records through the control API (idempotent get-or-create seed):
   customers whose external ids match the identity-access demo customer keys
   (`customer-a`, `customer-b`), party roles, billing accounts.
2. Deploy `Galaxy-dev-PartyAccount`: HTTP API, router + consumer Lambdas, SQS
   queue + DLQ, EventBridge Scheduler sweep rule, DSQL-migration custom
   resource, Cedar policies, the `orderOperations` role seed, and the
   `GetSecretValue` grant scoped to the party-account secret path.
3. Smoke: unauthenticated lookup → TMF 401; admin lookup by external id →
   200 with system of record; unknown external id → TMF 404 naming the id;
   PM collection query → only assigned customers' items; PM direct request for
   an unassigned customer → TMF 403 with no item data; resolution with one
   resolvable + one unresolvable reference → explicit unresolvable list;
   duplicate `Idempotency-Key` on resolution/recording/refresh → original
   result, one side effect; rename in the simulator + on-demand refresh → new
   name with refreshed timestamp and exactly one
   `PartyRoleAttributeValueChangeEvent` on the bus (listener registered with
   `component=party-account`); simulator `down` scenario → sync run records
   the failure, last-known-good references intact, next scheduled run
   recovers; non-admin refresh trigger → 403; PM interaction recording → 403.
4. **Rollback:** `cdk destroy` the party-account and party-simulator stacks
   and revert the additive ComponentIdentities/EventHub/Identity entries. No
   data migration exists to reverse — the `party_*` tables are new and nothing
   else reads them yet. The dedicated M2M client + secret are retained after
   destroy (the provisioner's Delete is a no-op) — remove them explicitly per
   the teardown runbook.

## Open Questions

- Exact TMF629/632/666 v5 resource shapes (field names, `partyRole`
  `roleType`/`relatedParty` structure, `account` billing-account shape,
  `fields=` allow-lists) — contract stage; does not change the specs.
- Whether the scheduled sweep pulls customers, party roles and accounts in one
  run or per-entity runs — deployment/LLD detail; the sync-run record covers
  either.
- The `stale-data` freeze mechanics (snapshot-at-selection vs serve-seed) —
  LLD; both satisfy the spec scenario.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. Planned
consumers are dashed. External systems (simulated) appear where a seam exists:
the party simulator is the live source of truth; no other external system is
touched.

```mermaid
graph TD
    subgraph Callers ["Callers"]
        OPS["🛠️ Admin / order operations<br/>(Cognito JWT)"]
        PM["👤 Customer PM<br/>(Cognito JWT, scoped)"]
        PO["📦 product-ordering<br/>planned caller of resolution<br/>(acceptance enforcement)"]
        TH["🧪 Test harness / demo script"]
        LIS["👂 Hub-registered listener<br/>(component=party-account)"]
    end

    subgraph NewSvc ["☁️ Galaxy-dev-PartyAccount — [new]"]
        PAPI["🌐 galaxy-dev-party-account<br/>API Gateway HTTP API<br/>(TMF629/632/666 + extensions)"]
        PFN["🧩 router Lambda<br/>Python 3.13, galaxy_common"]
        CFN["📥 consumer Lambda<br/>(SQS ESM, same handlers)"]
        PQ[["📥 SQS party-account commands<br/>+ DLQ (maxReceiveCount 5)"]]
        SCH["⏰ EventBridge Scheduler<br/>(sweep rule, interval = config)"]
        PDB[("🗄️ party_customer<br/>party_role<br/>party_account<br/>party_interaction<br/>party_sync_run<br/>party_account_outbox — DSQL")]
    end

    subgraph NewSim ["☁️ Galaxy-dev-PartySimulator — [new, ADR-0008]"]
        SAPI["🌐 galaxy-dev-party-simulator<br/>API Gateway HTTP API"]
        SFN["🧩 simulator Lambda<br/>(vendor-style data API + /_sim/party control)"]
        SDB[("⚡ party-simulator-state<br/>DynamoDB single table<br/>(seeded data, config, scenario)")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito pool<br/>galaxy-dev-users"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster<br/>Foundation<br/>(+ identity_customer_assignment read)")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB")]
        SEC["🔒 Secrets Manager<br/>M2M client secret"]
        HUB["🔌 event-hub<br/>publish boundary + sweeper"]
        BUS[["📨 EventBridge bus<br/>galaxy-events"]]
        CI["🪪 ComponentIdentities<br/>M2M registry<br/>(additive entry)"]
    end

    OPS -->|HTTPS + Bearer JWT| PAPI
    PM -->|HTTPS + Bearer JWT| PAPI
    PO -.->|planned: resolve party context| PAPI
    TH -->|HTTPS + Bearer JWT| PAPI
    TH -->|SendMessage| PQ
    PAPI -->|proxy| PFN
    PQ -->|ESM| CFN
    SCH -->|scheduled sweep| PFN
    PFN -->|one idempotent handler| CFN
    PFN -->|JWT verify JWKS RS256| COG
    PFN -->|IsAuthorized fail closed<br/>assignedCustomers context| VP
    PFN -->|SQL via IAM auth token| FDB
    PDB --- FDB
    PFN -->|idempotency Get/Put| IDEM
    PFN -->|pull listings + lookups<br/>fixed base URL from stack config| SAPI
    SAPI --> SFN
    SFN --> SDB
    PFN -->|token exchange, secret read| SEC
    PFN -->|POST /publish after commit, M2M token| HUB
    HUB -->|PutEvents validated| BUS
    BUS -.->|rule match, per-listener queue| LIS
    HUB -.->|sweeper republishes unpublished rows<br/>GALAXY_OUTBOX_TABLES += party_account_outbox| PDB
    CI -.->|deploys: party-account publisher client + secret| SEC
    CI -.->|deploys: client id → GALAXY_AUTH_AUDIENCE| HUB
    CI -.->|deploys: client id → GALAXY_M2M_CLIENT_ID| PFN

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class PAPI,PFN,CFN,PQ,SCH,PDB,SAPI,SFN,SDB new
    class COG,VP,FDB,IDEM,SEC,HUB,BUS,CI existing
    class PO planned
```

**Deployment view.** Two new stacks plus three additive platform entries, in
this deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → PartyAccount
PartySimulator (independent; after Identity)
```

- **`Galaxy-dev-ComponentIdentities`** (additive) — one new publisher registry
  entry (D9); the client id folds into the hub audience automatically.
- **`Galaxy-dev-Identity`** (additive) — the three Cedar-schema action
  registrations and the `orderOperations` role seed (D6).
- **`Galaxy-dev-EventHub`** (additive) — `GALAXY_AUTH_AUDIENCE` gains the
  party-account client id; `GALAXY_OUTBOX_TABLES` gains
  `party_account_outbox` (D4/D9).
- **`Galaxy-dev-PartySimulator`** (new, ADR-0008 shape) — HTTP API, simulator
  Lambda, run-state DynamoDB table, seed custom resource. No M2M client (D8).
- **`Galaxy-dev-PartyAccount`** (new) — HTTP API, router Lambda, consumer
  Lambda, SQS queue + DLQ, EventBridge Scheduler sweep rule, DSQL-migration
  custom resource, the Cedar policies (read scoping, interaction recording,
  sync trigger, publish binding), the `orderOperations` role seed. It consumes
  `hubPublishUrl` from EventHub, its client id from ComponentIdentities, and
  the simulator's API URL from stack configuration (D10).

Everything is deployed to `us-east-2` with profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere —
DSQL is reached with an IAM auth token from the Lambda.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `party-account` **[new]** | Read-only reference registry: `Customer`/`PartyRole`/`Account` list+get with TMF630 conventions; order party-context resolution (sync+async, idempotent); interaction recording (sync+async, idempotent, role-gated); scheduled + on-demand projection sync with sync-run records; PM customer-scoping on its collections; outbox party-role events | TMF629 v5 CustomerManagement — `customer`; TMF632 v5 PartyManagement — `partyRole`; TMF666 v5 AccountManagement — `account` (base paths `/tmf-api/customerManagement/v5`, `/tmf-api/partyManagement/v5`, `/tmf-api/accountManagement/v5`); Galaxy extensions (marked): party-context resolution, `partyInteraction`, sync-run trigger/records | `party-account` |
| `simulators/party` **[new]** | Customer source of truth stand-in: seeded mutable customers/party roles/billing accounts, lookup by id + external id, create/rename, scenarios `happy`/`stale-data`/`down`, admin-protected control API, published description | Vendor-style API (`contracts/openapi/simulators/party.yaml`); control API `/_sim/party/*` | `simulators` |
| `event-hub` (delivered) | Publish boundary (ADR-0001), envelope validation, bus delivery, outbox sweeper recovery | TMF688 v4 (`POST /publish`, hub/listener) | `event-hub` |
| `identity-access` (delivered) | JWT authentication; Cedar authorization decisions; **the assignment table `identity_customer_assignment` is the scoping source of truth** (read at decision time via the delivered policy helper); role directory (additive `orderOperations` seed) | TMF672-shaped (role/group seeding) | `identity-access` |
| `product-ordering` (in-flight / planned) | **Future caller** of the resolution operation; acceptance enforcement (rejecting unresolvable billing accounts) is its refinement, not this change | TMF622 (its own API) | `product-ordering` |
| `billing-bridge` (change 4, planned) | **Future consumer:** resolves billing accounts against this registry | TMF666/TMF678 shapes (its own API) | `billing-bridge` |
| `project-management` (change 6, planned) | **Future consumer:** attributes projects to customers from this registry | TMF701/TMF697/TMF646 + custom | `project-management` |

### Key flows

**Flow 1 — Sync path: resolve an order's party context (idempotent).**

```mermaid
sequenceDiagram
    participant PO as 📦 Caller (product-ordering later; harness today)
    participant API as 🌐 galaxy-dev-party-account
    participant FN as 🧩 router Lambda
    participant VP as 🛡️ Verified Permissions
    participant DB as 🗄️ DSQL (shared cluster)
    participant IDEM as ⚡ galaxy-idempotency

    PO->>API: POST party-context resolution + Bearer JWT + Idempotency-Key<br/>{relatedParty: [...], billingAccount: "ba-77"}
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: resolve correlation id; verify JWT (RS256, cached JWKS)
    alt token missing/invalid/expired
        FN-->>PO: 401 TMF Error
    end
    FN->>VP: IsAuthorized resolvePartyContext (fail closed)
    alt Cedar denies
        FN-->>PO: 403 TMF Error + denied audit entry
    end
    FN->>IDEM: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>PO: original result (no second resolution)
    end
    FN->>FN: validate references (malformed → 400 naming the offending ref)
    FN->>DB: SELECT party_role / party_account WHERE external_id = ANY(refs)<br/>(one read transaction; no writes)
    DB-->>FN: projection rows (or none)
    FN-->>PO: 200 {resolved: [...with system of record + lastSyncedAt],<br/>unresolvable: [{ref, reason}]} — atomic, nothing stored
```

The resolution is a pure read: "leaves no partial context behind" is
structural (D5). Unknown external ids are reported in `unresolvable` with a
reason; nothing is invented.

**Flow 2 — Async path: interaction recording over the queue, and the
scheduled sync with event publication.**

```mermaid
sequenceDiagram
    participant OPS as 🛠️ Order operations
    participant Q as 📥 SQS party-account commands (+ DLQ)
    participant FN as 📥 consumer Lambda
    participant DB as 🗄️ DSQL
    participant SIM as 🌐 party simulator
    participant SCH as ⏰ EventBridge Scheduler (sweep rule)
    participant HUB as 🔌 event-hub publish boundary
    participant BUS as 📨 galaxy-events bus
    participant SWP as 🧹 hub outbox sweeper (rate 1 min)
    participant LIS as 👂 registered listener (component=party-account)

    Note over OPS,BUS: A — async interaction recording (same handler as REST)
    OPS->>Q: SendMessage: {type: interaction, body, attributes: Idempotency-Key, X-Correlation-Id}
    Q->>FN: ESM batch (same idempotent handler as the REST entry)
    FN->>FN: auth: queue is IAM-only (the queue itself is the authorization<br/>boundary; see Security); Cedar recordPartyInteraction (admin/order-operations)
    FN->>DB: transaction: INSERT party_interaction (Idempotency-Key guard)
    alt duplicate key
        FN-->>Q: original result; ack; exactly one interaction
    end
    FN-->>Q: ack (permanent 400/403 → logged + acked; transient → raise → redelivery → DLQ after 5)

    Note over OPS,BUS: B — scheduled sweep picks up a new party role
    SCH->>FN: sweep rule fires (interval = deployment config)
    FN->>SIM: pull full listings: customers, party roles, accounts
    SIM-->>FN: listings (or vendor-style error → failed sync-run record, refs untouched)
    FN->>DB: transaction per batch: UPSERT party_role (new) +<br/>OutboxWriter(PartyRoleCreateEvent) — same transaction
    DB-->>FN: committed
    FN->>HUB: HubPublisher.publish after commit (failure absorbed)
    HUB->>BUS: PutEvents (validated envelope)
    BUS->>LIS: rule match → delivery queue
    FN->>DB: mark sync-run record complete (counts, timestamp)
    Note over SWP: async recovery (only if the publish failed) — row unpublished > 60 s
    SWP->>DB: select eligible rows (LIMIT 100)
    SWP->>HUB: republish through the same boundary
    HUB->>BUS: PutEvents (consumers dedupe on eventId)
```

Envelope: `type = galaxy.party-account.PartyRoleCreateEvent` (or
`…PartyRoleAttributeValueChangeEvent`), `source = urn:galaxy:party-account`,
`subject` = the party role id, `correlationid` = the sync run's correlation
id, **no `orderid`** (not order-scoped). Customer/account changes publish no
event (spec requirement; observable via `last_synced_at` + sync-run record).

**Flow 3 — Main failure paths (guard rails).**

```mermaid
sequenceDiagram
    participant OPS as 🛠️ Caller
    participant FN as 🧩 party-account Lambda
    participant SIM as 🌐 party simulator
    participant VP as 🛡️ Verified Permissions
    participant DB as 🗄️ DSQL

    Note over OPS,DB: A — source-of-truth down: last-known-good survives
    OPS->>SIM: (control API) select scenario "down"
    FN->>SIM: sweep: pull listings
    SIM--xFN: vendor-style error / timeout
    FN->>DB: record party_sync_run {status: failed, reason};<br/>NO projection row touched
    FN-->>OPS: (scheduled run) failure recorded; next schedule retries
    OPS->>FN: GET customer c-1 meanwhile
    FN-->>OPS: 200 last-known-good reference + last-synced timestamp (staleness visible)

    Note over OPS,DB: B — PM scoping (fail closed)
    OPS->>FN: PM requests customer B (unassigned) by id
    FN->>VP: IsAuthorized readPartyData (context.assignedCustomers from<br/>identity_customer_assignment, read at decision time)
    VP-->>FN: deny
    FN-->>OPS: 403 TMF Error (code + reason); NO item data
    OPS->>FN: PM queries the customer collection
    FN->>VP: IsAuthorized (collection decision)
    FN->>DB: row-filtered query WHERE customer external id = ANY(assigned)
    FN-->>OPS: 200 only assigned customers' references

    Note over OPS,DB: C — unresolvable references are reported, not guessed
    OPS->>FN: resolve order context {billingAccount: "ba-999"} (unknown)
    FN->>DB: SELECT party_account WHERE external_id = 'ba-999' → none
    FN-->>OPS: 200 {resolved: [], unresolvable: [{ref: "ba-999", reason: "not found in any registered system of record"}]}

    Note over OPS,DB: D — duplicate triggers are idempotent
    OPS->>FN: refresh trigger (key-5) ∥ async refresh trigger (key-5)
    FN->>DB: idempotency guard + sync-run record
    FN-->>OPS: both entries receive the original result; exactly one sync run
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.party-account.PartyRoleCreateEvent` | `party-account` (outbox → hub boundary) | Any hub-registered listener (none required by this change; future: project-management attribution, Studio ops views) | Announce a sync-introduced new party role; exactly one per new role per sync |
| Produced | `galaxy.party-account.PartyRoleAttributeValueChangeEvent` | `party-account` | Any hub-registered listener | Announce changed attributes of an existing party role (sync diff); carries the changed attributes |
| Produced | — (customer/account changes publish **no** event — spec requirement) | — | — | Observable through `last_synced_at` + the sync-run record instead |
| Consumed | — | — | — | This change consumes no events (the sync is a scheduled pull, not an event feed) |

Envelope invariants (enforced at the hub boundary, ADR-0001): `subject` =
party role id; `correlationid` extension required and preserved end to end;
`orderid` omitted (non-order event — the event names contain no `Order`, so
the hub's order-scoped rule accepts its absence); `data.eventId` == envelope
`id` (consumers dedupe on it). Contract: a new `contracts/asyncapi/
party-account.yaml` referencing the platform envelope in
`contracts/asyncapi/event-hub.yaml` (LLD).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `party_customer` (external_id UNIQUE per system of record, system_of_record, name, last_synced_at) | `party-account` | projection; sync upserts only, never deletes (last-known-good); `external_id` is the PM-scoping key (ADR-0011) |
| `party_role` (external_id UNIQUE, system_of_record, name, customer external id, attributes jsonb, last_synced_at) | `party-account` | customer attribution as a typed column (the PM filter); attributes jsonb never filtered on |
| `party_account` (external_id UNIQUE, system_of_record, name, customer external id, last_synced_at) | `party-account` | billing-account references; same projection rules |
| `party_interaction` (party role ref, order ref, type, timestamp, content, recorded_by) | `party-account` | retrievable per party and per order; typed columns for both lookups |
| `party_sync_run` (trigger, scope, status, reason, counts jsonb, started_at, finished_at) | `party-account` | the failure-isolation ledger; `status` text + CHECK (DSQL has no CREATE TYPE) |
| `party_account_outbox` | `party-account` | py-common `OUTBOX_DDL` shape, renamed per the m-0027/D9 convention; the hub sweeper reads it via the registry |
| `identity_customer_assignment` | `identity-access` | **read-only** cross-component read for PM scoping, via the delivered policy helper (decision-time read → Cedar context); never written by party-account |
| party-simulator run state (seeded data, config, scenario) | `simulators/party` | simulator-owned DynamoDB single table (ADR-0008); not platform domain data |
| `galaxy-idempotency` (DynamoDB) | platform (Foundation) | shared; principal-scoped keys via the delivered `IdempotencyGateway` |
| Cognito, Cedar store | `identity-access` | consumed as-is; additive rows/policies only |

**Read models / projections:** the `party_*` tables **are** the projection —
read models of the sources of truth (the platform's first pull-synced
projection; ADR-0010). Status projections for UIs remain an orchestration/UI
concern (AGENTS.md §2.2 rule 7); this component serves its own resources
directly from DSQL.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| Party simulator (source of truth) | outbound | sync REST pull (listings + lookups), fixed base URL from stack config (D10) | none on data endpoints (vendor-style, D8); control API admin-protected | The sweep and on-demand refresh pull from it; unreachable/5xx → failed sync-run record, last-known-good intact, next schedule retries |
| Event hub publish boundary | outbound | sync HTTP `POST /tmf-api/event/v4/publish` after commit | M2M client credentials (dedicated client, ADR-0003/0004) | Publishes the two party-role event types; failure absorbed by the outbox sweeper (retry ownership is layered, AGENTS.md §2.4) |
| Hub outbox sweeper | inbound (recovery) | scheduled Lambda reading `party_account_outbox` | n/a (IAM) | Republishes rows unpublished past 60 s; registry entry added additively |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | Delivered authN/authZ patterns, fail closed; `assignedCustomers` context from `identity_customer_assignment` |
| identity-access assignment table | outbound (read) | DSQL SELECT in the shared cluster | IAM auth token | Read-only scoping source (D7); never written |
| product-ordering (planned) | inbound (planned) | sync REST + async queue calls of the resolution operation | M2M or user JWT (its choice) | Seam only — acceptance enforcement is its refinement (board m-0301) |
| External systems (CPQ, Cosmos, OSO, NRM, inventories) | — | — | — | **None.** No external-system integration beyond the party simulator |

### Agents and MCP

None in this change (proposal scope; the party/account agent is roadmap change
12). The seam: the component's OpenAPI contract
(`contracts/openapi/party-account.yaml`) is the future MCP tool surface via
AgentCore Gateway, and the party/account agent will consume those tools —
both deferred. The contract is therefore kept strictly TMF629/632/666/630-
conformant (Galaxy extensions clearly marked) so it doubles as the tool schema
without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API (no gateway
  authorizer — auth is handler-side so 401s keep the TMF `Error` body, the
  delivered pattern); (2) SQS queue → consumer Lambda (IAM-only channel —
  `SendMessage` granted per-stack; messages carry no caller token, so the
  queue itself is the authorization boundary for the async entries — flagged
  for the threat model, the product-ordering intake pattern); (3) Lambda →
  party simulator (public HTTPS, fixed base URL from stack config — **no
  caller-supplied URL is ever fetched**, no SSRF surface in this change; when
  integration-hub delivers the registry, its SSRF guard governs); (4) Lambda →
  DSQL (IAM auth token, no VPC); (5) Lambda → hub publish boundary (M2M
  token); (6) Lambda → Cognito JWKS / Verified Permissions (AWS-internal).
- **AuthN:** Cognito JWT, RS256 against cached JWKS, `token_use=access`,
  audience = PKCE web client (+ future consumer clients as they land).
- **AuthZ:** fail-closed Cedar decisions per operation class:
  - **reads** (`readPartyData`): authenticated callers; PM scoping via
    `context.assignedCustomers` (the delivered helper reads
    `identity_customer_assignment` at decision time); collections decided once
    + row-filtered, direct items decided per item; deny → 403 with no item
    data; admin sees all (`adminFullAccess`).
  - **interaction recording** (`recordPartyInteraction`): admin and
    order-operations roles only; deny → 403 + audit.
  - **sync trigger** (`triggerReferenceSync`): admin only; deny → 403 + audit.
  - **publish binding:** the M2M client is pinned to
    `context.sourceComponent == "party-account"` (the delivered pattern);
    command policies require `principal is User` — never a blanket `Client`
    grant.
- **Secrets:** the M2M client secret lives **only** in Secrets Manager
  (provisioned by the ComponentIdentities registry, never in CloudFormation
  state); `OutboxWriter` runs `assert_no_secrets` before any row is written;
  the redaction filter masks secret-shaped values in logs.
- **Data classification:** party data is **internal/confidential** — customer
  names, party contact details and interaction content can be PII-adjacent.
  Interaction content is stored as provided (showcase scope) but never logged
  in full; sync-run records carry counts and reasons, never payloads. No
  secrets or PII enter event payloads beyond the party-role attributes the
  spec requires.
- **Input validation:** every payload validated at the boundary (Pydantic v2);
  invalid → TMF 400 naming the offending field/reference; SQL is
  parameterized only; simulator configuration values are validated (invalid →
  TMF-shaped 400, previous config retained).
- **Idempotency:** commands require `Idempotency-Key` (principal-scoped,
  shared `galaxy-idempotency` table); failed commands do not consume their
  key; the async entries share the same handlers and keys.

### NFRs

- **Latency (sync APIs):** p95 ≤ 500 ms for reads and resolution (DSQL
  single-digit-ms queries, one Cedar call ~10–50 ms typical with a 3 s
  fail-closed ceiling). On-demand refresh runs synchronously but is bounded:
  a single-customer refresh is a handful of source calls + one upsert
  transaction — target ≤ 2 s at showcase scale; the scheduled sweep has no
  latency target (background).
- **Showcase volumes:** ≤ 100 customers, ≤ 1,000 party roles, ≤ 200 billing
  accounts, ≤ 1,000 interactions/day, sync sweeps every N minutes (interval =
  deployment config) — trivial for every service used; no batching, caching
  or partitioning needed.
- **Availability:** no singletons and no always-on compute; Lambda and DSQL
  are multi-AZ. A source-of-truth outage degrades gracefully: references stay
  resolvable at last-known-good (staleness visible), sync runs record the
  failure, the next schedule retries. A hub outage delays events (sweeper
  recovery) but never blocks the APIs. A Cedar outage fails gated operations
  closed (503) while plain reads keep working — an accepted, documented
  posture.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: Lambda, API Gateway HTTP API (two APIs), DSQL
  ACU-seconds (shared cluster), DynamoDB on-demand (shared idempotency table +
  two simulator-owned tables), EventBridge Scheduler (per-invocation; the
  sweep rule fires only when scheduled), EventBridge (publish volume
  negligible), Cognito, Verified Permissions, SQS (per-request). One
  additional Secrets Manager secret (~$0.40/month, ADR-0003) — the same
  accepted category as the delivered identity secrets. `cdk destroy` removes
  everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources (no CloudFront in this change).
- **No VPC/NAT:** DSQL via IAM auth token from Lambda; no VPC-bound service.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** one stack per component group plus the party
  simulator's standalone stack (ADR-0008), shared `GalaxyPythonFunction` /
  `GalaxyHttpApi` constructs, `cdk-nag` clean, tagged `project=galaxy`,
  `env=dev`, `component=<stack>`; deploy order Foundation → Identity →
  ComponentIdentities → EventHub → PartyAccount, PartySimulator independent.
- **IAM:** service/execution roles only, least privilege per function (DSQL
  connect, VP `IsAuthorized`, Cognito JWKS fetch, Secrets Manager
  `GetSecretValue` scoped to the party-account secret path, SQS consumer
  grants, scheduler invoke grant, hub publish URL egress); no IAM users, no
  roles assigned to team members.

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the question groups
below, resolves the HLD's open questions, and is the buildable source for
`tasks.md`. Contracts: `contracts/openapi/party-account.yaml`,
`contracts/openapi/simulators/party.yaml` and
`contracts/asyncapi/party-account.yaml` — all lint clean with the Redocly
CLI.)*

### For detailed design

1. **Contracts:** exact TMF629/632/666 v5 resource shapes (field names,
   `partyRole` `roleType`/`relatedParty`, `account` billing-account shape,
   `fields=` allow-lists); the Galaxy-extension shapes (resolution
   request/response with the unresolvable-reason enum, `partyInteraction`,
   sync-run trigger/records); the simulator's vendor-style data API and
   `/_sim/party/*` control API; the AsyncAPI channels for the two party-role
   events referencing the platform envelope.
2. **Data model:** DDL for the six `party_*` tables (DSQL limits: uuid PKs,
   `text`+`CHECK` enums, typed columns for every filter/sort field,
   `CREATE INDEX ASYNC`, one DDL statement per migration file), the
   `party_account_outbox` derivation-parity test, and the simulator's
   DynamoDB single-table schema (seeded data, config, scenario items; reset =
   delete-and-reseed).
3. **Sync routine:** source-listing pagination, upsert batching and
   transaction boundaries, the party-role diff that decides create vs
   attribute-change events, sync-run record lifecycle, overlap handling
   (scheduled vs on-demand), and the on-demand refresh's synchronous
   execution bound.
4. **Resolution and interactions:** the resolution request/response schema
   (malformed-reference 400 shape), the interaction type enum, per-party and
   per-order query shapes, and the idempotency wiring for both entries.
5. **Async channel:** the SQS message contract (body + attributes, the
   command discriminator), the consumer's auth posture (IAM-only queue), and
   the ack/redelivery/DLQ rules.
6. **PM scoping:** the Cedar policy set (`readPartyData` with
   `assignedCustomers` context, `recordPartyInteraction`,
   `triggerReferenceSync`), the collection row-filtering query, and the
   per-item decision for direct requests — reusing the delivered
   `galaxy_common.policy` helper without hand-assembling Cedar requests.
7. **Simulator mechanics:** the `stale-data` freeze semantics (deterministic
   for the run), scenario switching mid-run, config validation (invalid →
   400, previous config retained), and the idempotent seed (external ids
   aligned with the identity-access demo customer keys).
8. **CDK and deployment:** stack wiring per the deployment view, the additive
   ComponentIdentities/EventHub/Identity entries, IAM grants per function,
   the scheduler rule, and the smoke-test script.