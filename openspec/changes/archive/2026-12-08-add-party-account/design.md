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
   name with refreshed timestamp and **no** party-account event (customer/
   account changes publish none); change a party role's email characteristic
   + refresh → exactly one `PartyRoleAttributeValueChangeEvent` on the bus
   (listener registered with `component=party-account`); simulator `down`
   scenario → sync run records the failure, last-known-good references intact,
   next scheduled run recovers; non-admin refresh trigger → 403; PM
   interaction recording → 403.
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
    participant DB as 🗄️ DSQL (shared cluster)
    participant IDEM as ⚡ galaxy-idempotency

    PO->>API: POST party-context resolution + Bearer JWT + Idempotency-Key<br/>{relatedParty: [...], billingAccount: "ba-77"}
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: resolve correlation id; verify JWT (RS256, cached JWKS)
    alt token missing/invalid/expired
        FN-->>PO: 401 TMF Error
    end
    Note over FN: resolvePartyContext is authentication-only —<br/>no Cedar decision on this operation (§6/§7)
    FN->>IDEM: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>PO: original result (no second resolution)
    end
    FN->>FN: validate references (malformed → 400 naming the offending ref)
    FN->>DB: SELECT party_role / party_account WHERE external_id = ANY(refs)<br/>(one read transaction; no writes; a User principal's query is<br/>row-filtered to the assigned customer keys — TM-PA-02)
    DB-->>FN: projection rows (or none)
    FN-->>PO: 200 {resolved: [...with system of record + lastSyncedAt],<br/>unresolvable: [{ref, reason}]} — atomic, nothing stored;<br/>unassigned-customer refs reported unresolvable (notFound),<br/>indistinguishable from unknown — no name/existence leak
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

*(Owned by the **technical-designer**, LLD stage. Answers the eight question
groups the HLD listed, resolves the HLD's open questions, and is the buildable
source for `tasks.md`. Contracts: `contracts/openapi/party-account.yaml` and
`contracts/openapi/simulators/party.yaml` lint clean with the Redocly CLI
(0 errors, 0 warnings each); `contracts/asyncapi/party-account.yaml` validates
clean with `@asyncapi/cli` (0 errors, 0 warnings; the single `info` is the
3.1.0 upgrade suggestion — the platform convention is AsyncAPI 3.0.0 per
AGENTS.md §5 and every existing event contract).)*

### 1. Contracts

**Files (new):**

| File | Kind | Contents |
|---|---|---|
| `contracts/openapi/party-account.yaml` | OpenAPI 3.1 | TMF629 v5 `customer`, TMF632 v5 `partyRole`, TMF666 v5 `account` (list/get only) under the three TMF base paths, plus the clearly-marked Galaxy extensions (resolution, single-reference lookup, `partyInteraction`, sync-run trigger/records) under `/galaxy/party-account/v1` |
| `contracts/openapi/simulators/party.yaml` | OpenAPI 3.1 | The party simulator's vendor-style data API (`/customers`, `/partyRoles`, `/billingAccounts`) and the admin-protected control API (`/_sim/party/*`) |
| `contracts/asyncapi/party-account.yaml` | AsyncAPI 3.0 | Channels for the two party-role events; envelope referenced from `contracts/asyncapi/event-hub.yaml` (not redefined); concrete `data.event` bodies defined locally |

**Operations (13):**

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listCustomer` | `GET /tmf-api/customerManagement/v5/customer` (`offset`/`limit`, `fields=`, filters `externalId`/`name`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readPartyData` (collection) + PM row-filter |
| `getCustomer` | `GET /tmf-api/customerManagement/v5/customer/{id}` | n/a (read) | `readPartyData` (per item) |
| `listPartyRole` | `GET /tmf-api/partyManagement/v5/partyRole` (filters `externalId`/`name`/`customerExternalId`) | n/a (read) | `readPartyData` (collection) + PM row-filter |
| `getPartyRole` | `GET /tmf-api/partyManagement/v5/partyRole/{id}` | n/a (read) | `readPartyData` (per item) |
| `listAccount` | `GET /tmf-api/accountManagement/v5/account` (filters `externalId`/`name`/`customerExternalId`) | n/a (read) | `readPartyData` (collection) + PM row-filter |
| `getAccount` | `GET /tmf-api/accountManagement/v5/account/{id}` | n/a (read) | `readPartyData` (per item) |
| `resolveReferenceByExternalId` | `GET /galaxy/party-account/v1/reference/{resourceType}/{externalId}` (**Galaxy extension**) | n/a (read) | `readPartyData` (per item) for User principals; named-Client M2M + admin pass (§6) |
| `resolvePartyContext` | `POST /galaxy/party-account/v1/resolvePartyContext` (**Galaxy extension**; sync + async) | **required** | auth-only; PM row-filter on the sync REST path (§4/§6) |
| `listPartyInteraction` | `GET /galaxy/party-account/v1/partyInteraction` (filters `partyExternalId`/`orderId`) | n/a (read) | auth-only |
| `createPartyInteraction` | `POST /galaxy/party-account/v1/partyInteraction` (**Galaxy extension**; sync + async) | **required** | `recordPartyInteraction` |
| `listSyncRun` | `GET /galaxy/party-account/v1/syncRun` (filters `trigger`/`status`) | n/a (read) | auth-only |
| `triggerSyncRun` | `POST /galaxy/party-account/v1/syncRun` (**Galaxy extension**; sync + async) | **required** | `triggerReferenceSync` |
| `getSyncRun` | `GET /galaxy/party-account/v1/syncRun/{id}` | n/a (read) | auth-only |

**Resource-shape decisions (resolves HLD Open Question 1 — verified against
the published TMF629 v5.0.1 / TMF632 v5.0.0 / TMF666 v5.0.0 OAS in
`tmforum-apis`):**

- **`customer` (TMF629 v5).** The published v5 `Customer` schema is
  `allOf: PartyRole` (a customer **is** a party role in v5). Galaxy projects a
  focused read-only subset: the TMF630 identity fields (`id`, `href`, `@type`,
  `@baseType`, `@schemaLocation`), `externalId[]` (the system-of-record
  identifier — see below), `name`, `description`, `status`, and the Galaxy
  extension `lastSyncedAt`. `@type` is `const: Customer` (it makes the three
  resource schemas mutually exclusive for the resolution `oneOf` and is the
  only value this projection produces).
- **`partyRole` (TMF632 v5).** The published v5 API exposes `individual` and
  `organization` as concrete subtypes of the `PartyRole` base; it publishes no
  generic `/partyRole` collection. Galaxy projects the **generic `partyRole`
  base** because the spec and the events name `partyRole` (and the source of
  truth models party roles generically). Shape = the published v5 `PartyRole`
  fields narrowed to the projection: identity fields, `externalId[]`, `name`,
  `description`, `role` (the v5 field — v5 renamed the older `roleType`),
  `customerExternalId` (**Galaxy extension**, the PM-scoping key),
  `characteristic[]` (the projected attributes), `status`, `lastSyncedAt`
  (**Galaxy extension**). `@type` is `const: PartyRole`.
- **`account` (TMF666 v5).** The published v5 API exposes `billingAccount`,
  `partyAccount`, `settlementAccount` and `financialAccount` as specializations
  of the `Account` base; it publishes no generic `/account` collection. Galaxy
  projects the **generic `account` base** for billing-account references (the
  spec/HLD name `account`; the billing-account semantics are a characteristic
  of the source system, carried by `accountType`). Shape = the published v5
  `Account` fields narrowed to the projection: identity fields, `externalId[]`,
  `name`, `description`, `accountType`, `state`, `customerExternalId`
  (**Galaxy extension**), `lastSyncedAt` (**Galaxy extension**). `@type` is
  `const: Account`.
- **System-of-record identification.** Every reference carries `externalId[]`
  (TMF630 `ExternalIdentifier`): the entry owned by the system of record has
  `owner` = the system-of-record identifier (e.g. `party-simulator`) and `id` =
  the reference's external id in that system. This is how "every reference
  identifies its system of record" is satisfied in a TMF-conformant way — no
  bespoke field. `lastSyncedAt` is the single Galaxy-extension field on each
  resource (staleness detection).
- **`fields=` allow-lists:** every attribute of each resource schema
  (including the `externalId` and `characteristic` members); an unknown
  attribute → 400.
- **Galaxy-extension shapes.** Resolution request
  (`PartyContextResolutionRequest`: `relatedParty[]` + `billingAccount`, each a
  `PartyContextReference {role?, externalId, name?}`, closed) and result
  (`PartyContextResolutionResult`: `resolved[]` of `ResolvedReference`
  `{@type, id, externalId, systemOfRecord, name, lastSyncedAt}` +
  `unresolvable[]` of `{reference, reason}` with `reason` enum
  `notFound | ambiguous`). `partyInteraction` (type enum `query |
  appointmentRequest | note | call | email | meeting | other`). Sync-run
  trigger (`SyncRunTrigger {scope?}`) and record (`SyncRun` with `trigger`,
  `scope`, `status`, `reason`, `counts`, timestamps).
- **Header constraints (the m-0139 lesson):** no `maxLength` is declared on
  `X-Correlation-Id` or `Idempotency-Key` — the delivered
  `resolve_correlation_id` **substitutes** (never rejects) a malformed
  correlation id, and the idempotency gateway hashes the key. The descriptions
  state the substitution/tolerance behaviour, so Schemathesis ST201 does not
  fire.
- **Versioning note:** `info.version: 1.0.0` (Galaxy contract version); the TMF
  API version is carried by the base path (`/v5`), per the delivered contract
  convention. Breaking changes require a new OpenSpec change and a base-path
  version bump.

**Event contract:** two party-role event types (§3, §7). Both carry the
`correlationid` extension (the sync run's correlation id) and **omit
`orderid`** (non-order events — the TMF event names contain no `Order`, so the
hub's order-scoped rule accepts their absence); `subject` = the party role id;
`data.eventId` == envelope `id`. `PartyRoleCreateEvent` carries the new
`partyRole` reference (the full projected resource);
`PartyRoleAttributeValueChangeEvent` carries `{id, characteristic}` (the
changed attributes).
### 2. Data model

Six new tables in the shared DSQL cluster (Foundation stack), all owned by
`party-account`, all prefixed `party_`. Migrations live in
`services/party-account/migrations/NNNN_<name>.sql` (one DDL statement per
file, DSQL rule 9) plus the outbox DDL in `services/party-account/outbox/`,
applied by the stack's migration custom resource (§9) with
`galaxy_common.db.migrate` semantics (`schema_migrations` ledger, async-index
job wait).

**`party_customer`** — one row per projected customer. `external_id` +
`system_of_record` carry the **cross-source natural key** (UNIQUE per system of
record, so the same external id may exist in two systems of record); the
resolution and the PM scoping both key on it:

```sql
CREATE TABLE party_customer (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id       text NOT NULL,
  system_of_record  text NOT NULL,
  name              text NOT NULL,
  description       text,
  status            text,
  last_synced_at    timestamptz NOT NULL DEFAULT now(),
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_party_customer_external UNIQUE (system_of_record, external_id)
);
```

**`party_role`** — one row per projected party role. `customer_external_id` is
the **typed PM-scoping column** (the customer the role belongs to — the filter
key); `attributes` is opaque `jsonb` (the TMF `characteristic[]`, never
filtered on — DSQL rule 5):

```sql
CREATE TABLE party_role (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id          text NOT NULL,
  system_of_record     text NOT NULL,
  name                 text NOT NULL,
  role                 text,
  customer_external_id text NOT NULL,
  attributes           jsonb NOT NULL DEFAULT '{}'::jsonb,
  status               text,
  last_synced_at       timestamptz NOT NULL DEFAULT now(),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_party_role_external UNIQUE (system_of_record, external_id)
);
```

**`party_account`** — one row per projected billing account; same projection
rules as `party_role`:

```sql
CREATE TABLE party_account (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id          text NOT NULL,
  system_of_record     text NOT NULL,
  name                 text NOT NULL,
  account_type         text,
  state                text,
  customer_external_id text NOT NULL,
  last_synced_at       timestamptz NOT NULL DEFAULT now(),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_party_account_external UNIQUE (system_of_record, external_id)
);
```

**`party_interaction`** — one row per recorded interaction. `type` is a
`text` + CHECK enum (DSQL has no `CREATE TYPE`); `party_external_id` and
`order_id` are typed columns for the two retrieval paths:

```sql
CREATE TABLE party_interaction (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  party_external_id text NOT NULL,
  order_id          text,
  type              text NOT NULL,
  timestamp         timestamptz NOT NULL,
  content           text NOT NULL,
  recorded_by       text NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_party_interaction_type CHECK (type IN (
    'query', 'appointmentRequest', 'note', 'call', 'email', 'meeting', 'other'))
);
```

**`party_sync_run`** — the failure-isolation ledger. `sync_trigger` (the column
name avoids the SQL `trigger` keyword; the API field is `trigger`) and `status`
are `text` + CHECK enums; `counts` is opaque `jsonb` (never filtered on):

```sql
CREATE TABLE party_sync_run (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  sync_trigger   text NOT NULL,
  scope          text NOT NULL,
  status         text NOT NULL DEFAULT 'running',
  reason         text,
  counts         jsonb,
  correlation_id text,
  started_at     timestamptz NOT NULL DEFAULT now(),
  finished_at    timestamptz,
  CONSTRAINT ck_party_sync_run_sync_trigger CHECK (sync_trigger IN ('scheduled', 'onDemand')),
  CONSTRAINT ck_party_sync_run_status CHECK (status IN ('running', 'completed', 'failed'))
);
```

**`party_account_outbox`** — py-common `OUTBOX_DDL` with the table renamed (the
m-0027/D9 resolution; a parity unit test proves the statement-for-statement
derivation, exactly as `product_catalog_outbox` and `product_ordering_outbox`
do):

```sql
CREATE TABLE IF NOT EXISTS party_account_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE INDEX ASYNC party_account_outbox_published_at_idx
  ON party_account_outbox (published_at);
```

**Async indexes** (one file each, `CREATE INDEX ASYNC` per DSQL rule 6):
`party_customer(external_id)` (the resolution / single-reference lookup — the
`uq_…` index leads with `system_of_record`, so it does not serve an
external-id-only query); `party_role(external_id)` and
`party_role(customer_external_id)`; `party_account(external_id)` and
`party_account(customer_external_id)`; `party_interaction(party_external_id)`
and `party_interaction(order_id)`; `party_sync_run(started_at)` (newest-first
stable paging).

**DynamoDB:** no new platform tables. Idempotency uses the shared
`galaxy-idempotency` table (Foundation), principal-scoped keys via the
delivered `IdempotencyGateway`. The **party simulator** owns one single-table
DynamoDB table (`party-simulator-state`, on-demand, ADR-0008 shape) — its schema
is in §8. No callback-correlation table exists — this component has no inbound
callbacks.

**OCC hot spots and retry strategy:**

| Hot spot | Conflict source | Strategy |
|---|---|---|
| `party_customer` / `party_role` / `party_account` rows (sync upsert) | scheduled sweep vs on-demand refresh upserting the same reference | two bounded retry layers. **Serialization conflicts (40001/OC000):** whole-transaction retry inside `galaxy_common.db.transaction` (5 attempts, jittered backoff); exhaustion → `OccExhaustedError` — within the sync this is recorded as a failed sync run (`reason='OccExhausted'`, committed batches intact, §3); the general TMF mapping stays 503 (§12). **Lost race (23505 `UniqueViolation`):** real DSQL/Postgres **aborts** the transaction on a unique violation, so the violation is *not* converted inside the aborted transaction (a follow-up statement would raise `InFailedSqlTransaction`) — it propagates to the transaction boundary, where `sync._batch_transaction` rolls the batch back and retries it (bounded: 3 attempts); the retry's SELECT-first upsert finds the committed winner and takes the UPDATE path, re-applying the same value (upserts are keyed on `(system_of_record, external_id)` and are idempotent). The party-role outbox rows are **returned by the work function** and published only after commit, so an aborted attempt's rows roll back with the transaction and are never published twice |
| `party_account_outbox` | publisher vs sweeper marking `published_at` | conditional `UPDATE … WHERE id = %s AND published_at IS NULL` — no OCC conflict by construction; double-publish is effect-free (consumers dedupe on `eventId`) |
| `party_interaction` (duplicate recording) | concurrent duplicate `Idempotency-Key` | the delivered idempotency gateway (Powertools conditional writes + bounded wait; `CommandInProgress` → 503); exactly one interaction per key |
| `party_sync_run` (duplicate trigger) | concurrent duplicate refresh trigger | the idempotency gateway returns the original sync-run record; the sync routine runs once per key |
### 3. Sync routine

`sync.py` — the one routine shared by the scheduled sweep and the on-demand
refresh (HLD D3). Pure module structure: `run_sync(provider, source_client,
scope, trigger, correlation_id) -> SyncRunResult`.

**Source listing.** The routine pulls the **full listings** from the source of
truth: `GET {PARTY_SYSTEM_BASE_URL}/customers`, `/partyRoles`,
`/billingAccounts` (the simulator returns the full listing; `offset`/`limit`
are optional and the sync pulls without them at showcase scale). It pulls all
three listings **before any upsert**, so a source outage fails the run before
the projection is touched (last-known-good survives — failure isolation
below). The base URL is the fixed `PARTY_SYSTEM_BASE_URL` stack config (D10) —
no caller-supplied URL is ever fetched (no SSRF surface).

**Upsert batching and transaction boundaries.** The routine upserts each entity
type in batches of up to 100 references, **one `db.transaction` per batch**.
The party-role batch transaction also writes the party-role outbox rows — the
outbox row is committed in the **same transaction** as the projection upsert
(D4). Customers and accounts write no outbox rows. After each batch commits,
`HubPublisher.publish` runs for that batch's rows (failure absorbed — the
sweeper recovers).

**Party-role diff (create vs attribute-change).** For each source party role,
the routine compares it with the projected row (keyed on
`(system_of_record, external_id)`):

- **not projected** → INSERT + `OutboxWriter(PartyRoleCreateEvent)` (the full
  projected resource);
- **projected, `attributes` (characteristics) differ** → UPDATE +
  `OutboxWriter(PartyRoleAttributeValueChangeEvent)` carrying the changed
  characteristics;
- **projected, attributes unchanged** → UPDATE (`last_synced_at`, `updated_at`)
  only, **no event**.

The diff is on the `attributes` jsonb (the TMF `characteristic[]`) — the field
the event is named for. A name/role/status change is reflected in the
projection (`last_synced_at`) but publishes no event (the spec names
attribute-change events only). Customer and account upserts publish **no**
events (spec requirement — observable via `last_synced_at` + the sync-run
record).

**Sync-run record lifecycle.** Each run INSERTs a `party_sync_run`
(`sync_trigger`, `scope`, `status='running'`, `correlation_id`, `started_at`)
**before** the pulls, then UPDATEs it to `completed` (with `counts`) or
`failed` (with `reason`) + `finished_at` at the end. A run that fails at the
pull stage leaves `status='failed'` and touches **no** projection row.

**Failure isolation.** A source outage (connection error, timeout, 5xx, or the
simulator's `down` scenario) → the run records `status='failed'`,
`reason='SourceOfTruthUnavailable'`, and **no projection row is touched** —
last-known-good references survive; the next scheduled run retries. A partial
batch failure (OCC exhaustion) leaves the committed batches intact (idempotent
upserts, no corruption) and records the failure.

**Overlap handling (scheduled vs on-demand).** Upserts are idempotent (keyed on
`(system_of_record, external_id)`); bounded OCC retry absorbs conflicts;
duplicate events are effect-free (consumers dedupe on `eventId`). The sync-run
record shows both runs; no correctness dependency on ordering.

**On-demand refresh synchronous bound.** The on-demand refresh runs the routine
**synchronously within the request** (so "subsequent lookups return the new
name" holds when the trigger returns). A single-customer refresh is a handful
of source calls + one upsert transaction — target ≤ 2 s at showcase scale (HLD
NFR). The routine is bounded by the source client's read timeout (§11).

### 4. Resolution and interactions

**Resolution (`resolvePartyContext`).** A **pure read** (D5) — it writes
nothing, so "leaves no partial context behind" is structural. The handler:

1. **Boundary validation** (Pydantic v2, closed `PartyContextResolutionRequest`):
   a malformed reference (missing `externalId`, unknown key) → TMF 400 naming
   the offending reference; no result produced.
2. **One read transaction:** `SELECT … FROM party_role WHERE external_id =
   ANY(<relatedParty external ids>)` and `SELECT … FROM party_account WHERE
   external_id = ANY(<billingAccount external id>)` (parameterized). For a
   **User principal** on the sync REST path the query is additionally
   **row-filtered** to the caller's assigned customer keys —
   `AND customer_external_id = ANY(<assigned>)` (the delivered ICA-09 pattern,
   the same mechanism as the collection row-filter; the assigned keys come from
   `identity_customer_assignment`, ADR-0011) — so a PM resolves only references
   of assigned customers (TM-PA-02). Admins and the async/M2M path are not
   row-filtered. For each reference: exactly one match → `resolved` (with
   `systemOfRecord` + `lastSyncedAt`); no match (including a match outside a PM's
   assigned scope) → `unresolvable` with `reason='notFound'`; more than one
   match (across systems of record) → `unresolvable` with `reason='ambiguous'`.
   **Nothing is invented.**
3. **Response:** 200 `{resolved, unresolvable}`.

The sync REST entry wraps steps 1–3 in the delivered `IdempotencyGateway`
(principal-scoped key; hit → replay the original result). The async entry
shares the same handler (§5).

**Interactions (`createPartyInteraction` / `listPartyInteraction`).** Recording
INSERTs one `party_interaction` row in a `db.transaction` (the `Idempotency-Key`
guard is the gateway; a duplicate key returns the original result and records
exactly one interaction). The type enum is the contract's
`query | appointmentRequest | note | call | email | meeting | other` (an
unknown type → 400). Retrieval: `listPartyInteraction` filters by
`partyExternalId` and/or `orderId` (both typed columns, both indexed), with
`offset`/`limit` + `fields=` + totals headers.
### 5. Async channel

One SQS queue + DLQ (`galaxy-dev-party-account-commands`, `maxReceiveCount` 5,
D11) carries the async entries for the three commands — resolution, interaction
recording, refresh triggering — discriminated by a message attribute.

**Message contract.** `MessageBody` = the command's JSON (the same schema as
the sync REST request body: `PartyContextResolutionRequest`,
`PartyInteractionCreate`, or `SyncRunTrigger`). `MessageAttributes` =
`command` (**required** — the discriminator: `resolvePartyContext` |
`recordInteraction` | `triggerSync`), `Idempotency-Key` (**required**),
`X-Correlation-Id` (optional; seeds the request correlation id via
`resolve_correlation_id`). A message missing the `command` attribute or the
`Idempotency-Key`, or with a malformed body, is a **permanent** 400-class
rejection (logged + acked — retrying cannot help).

**Consumer auth posture.** The queue is **IAM-only** — `SendMessage` is granted
per-stack to the roles that legitimately send (deploy/test roles today;
product-ordering and order-operations backends when they land). Messages carry
no caller token, so the consumer runs **no JWT/Cedar step** — the queue itself
is the authorization boundary (the product-ordering intake pattern; flagged for
the threat model). The consumer runs the **same idempotent handlers** as the
sync REST entries.

> **`SendMessage` implies the commands (TM-PA-02 note).** Because the consumer
> runs no per-message Cedar step, a principal holding `sqs:SendMessage` on this
> queue can submit **all three** async commands — `resolvePartyContext`,
> `recordInteraction` (bypassing `recordPartyInteraction`) and `triggerSync`
> (bypassing `triggerReferenceSync`). The `SendMessage` grants must therefore be
> scoped to roles that should hold those capabilities (the queue policy is the
> control); they are never wildcarded. This is the recorded, accepted async
> trust boundary (§10).

**Queue-path idempotency (TM-PA-03).** The consumer runs the same
`IdempotencyGateway`-wrapped handlers, so it **retains `IDEMPOTENCY_TABLE_NAME`
and the five idempotency verbs** on the shared table (§9) — without them the
gateway cannot dedupe and a replayed/DLQ-redriven message could duplicate a
side effect. On the queue path there is no verified caller, so the delivered
`resolve_principal` falls back to `"anonymous"`: queue-path records are scoped
to the queue's single IAM trust domain, and cross-sender key collisions are
bounded by the scoped `SendMessage` grants above. Sync-REST records are
principal-scoped by the real caller, so a sync key and a queue key never collide
— the spec's async scenarios ("Async recording shares the idempotent handler",
"Async resolution with the same key returns the original result") hold on the
queue path.

**Ack/redelivery/DLQ rules.** The consumer uses `ReportBatchItemFailures`
(batch size 10). After each message it classifies: **permanent** (400/401/403/
404/409-class `TmfApiError`) → log + ack (not a batch failure); **transient**
(503 source/policy/OCC, unexpected 500) → reported as a batch item failure →
SQS redelivery → DLQ after 5 attempts, where the change-9 Studio redrive picks
them up. The classification predicate is the delivered `is_permanent`-style
check on the TMF error's status.

### 6. PM scoping and authorization

Reads go through the delivered `galaxy_common.policy.authorize` helper
**unchanged** (no hand-assembled Cedar requests): the helper reads the caller's
`identity_customer_assignment` rows at decision time and passes them as
`assignedCustomers` in the Cedar context (ADR-0011). party-account holds no
assignments.

**Cedar policy set** (additive `CfnPolicy` resources in the **existing**
`GalaxyIdentity` store; `name/`-prefixed VP names; the three actions registered
additively in the Identity stack's `buildCedarSchema()`):

```cedar
// readPartyData applies to resourceTypes [PartyCollection, PartyRecord].
// PM may read the party collections — the handler row-filters to the assigned
// customers (the delivered collection-decision-once + row-filter pattern).
permit(principal, action == GalaxyIdentity::Action::"readPartyData",
        GalaxyIdentity::PartyCollection)
when { principal is User && principal.roles.contains("customerProjectManager") };

// PM may read a specific party record only when its customer is assigned
// (the delivered per-item decision with targetCustomer).
permit(principal, action == GalaxyIdentity::Action::"readPartyData",
        GalaxyIdentity::PartyRecord)
when { principal is User && principal.roles.contains("customerProjectManager")
       && context.assignedCustomers.contains(context.targetCustomer) };

// Interaction recording: order-operations (admin traverses the delivered
// adminFullAccess blanket permit).
permit(principal, action == GalaxyIdentity::Action::"recordPartyInteraction",
        resource)
when { principal is User && principal.roles.contains("orderOperations") };

// Sync trigger: admin only (admin traverses adminFullAccess; this policy makes
// the intent explicit and is the only grant).
permit(principal, action == GalaxyIdentity::Action::"triggerReferenceSync",
        resource)
when { principal is User && principal.roles.contains("admin") };

// M2M order-intake surface: the product-ordering client may resolve party
// references (resolveReferenceByExternalId's per-item readPartyData decision).
// Named-Client permit — the orderIntakeProductOrder precedent (the client id is
// a deploy-time ComponentIdentities token, never a literal, never a blanket
// `principal is Client` grant). adminFullAccess requires `principal is User`
// and therefore does NOT cover M2M; this is the explicit M2M grant. Future M2M
// consumers (billing-bridge, project-management) add their own named-Client
// permits additively.
permit(principal == Client::<product-ordering m2m client id>,
       action == GalaxyIdentity::Action::"readPartyData",
       resource);
```

Admins are covered by the delivered `adminFullAccess` blanket permit. The
`principal is User` guard (ICA-08) short-circuits the roles lookup for Client
(M2M) principals — and `adminFullAccess` itself requires `principal is User`,
so it does **not** cover M2M; the named-Client permit above is the explicit
M2M grant (TM-PA-01). **Build verification with real Cedar** (the m-0015
lesson): an assigned PM is allowed; an unassigned PM is denied 403; a
non-order-operations caller recording an interaction is denied; a non-admin
triggering a sync is denied; the product-ordering M2M client is allowed on
`resolveReferenceByExternalId`; any other Client principal is denied.

**Collection row-filtering query.** A collection read makes **one**
`readPartyData` decision (`resource="PartyCollection"`, no `targetCustomer`),
then the handler **row-filters**: for a non-admin user principal (a PM) the
query is narrowed to the assigned customer keys — `WHERE external_id = ANY(%s)`
(`party_customer`) or `WHERE customer_external_id = ANY(%s)` (`party_role`,
`party_account`), the assigned keys as parameters (the delivered ICA-09
pattern — typed column + async index, no full-table scan). A PM filtering by an
**unassigned** customer is rejected with a TMF 403 (the delivered
`customer`-filter rule). Admins and M2M clients see all.

**Per-item decision for direct requests.** `getCustomer` / `getPartyRole` /
`getAccount` and `resolveReferenceByExternalId` load the item, then make a
**per-item** `readPartyData` decision (`resource="PartyRecord"`,
`resource_id=<id>`, `target_customer=<the item's customer external id>`). An
unassigned PM gets a 403 with **no item data**. (For `party_customer` the
item's customer key is its own `external_id`.) Admins pass via
`adminFullAccess`; the product-ordering M2M client passes via the named-Client
permit above (TM-PA-01 — `resolveReferenceByExternalId` returns the **full**
resource incl. `characteristic[]`, so it is **not** authentication-only).

**Resolution and the interaction/sync-run reads.** `resolvePartyContext` and
the interaction/sync-run reads make **no Cedar decision** (authentication-only,
as m-0308/m-0309 recorded). But `resolvePartyContext` is **not** an unscoped
cross-customer surface: on the sync REST path a **User principal** (PM) has its
resolution query **row-filtered** to the assigned customer keys (§4, the
delivered ICA-09 pattern — the same mechanism as the collection row-filter), so
a PM can resolve only references of assigned customers; references outside the
assigned scope are reported `unresolvable` (`reason='notFound'`), indistinguishable
from a genuinely unknown id, so no name/existence leak (TM-PA-02). Admins and
the async/M2M path are not row-filtered (they see all). The interaction list and
sync-run reads remain authentication-only operational records (accepted, §10).
### 7. Handlers

**Module layout** (`services/party-account`, Python 3.13, `uv` workspace member
on `galaxy_common`):

```text
services/party-account/
  pyproject.toml
  README.md
  src/party_account/
    __init__.py
    config.py          # env-var configuration (typed, fail-fast)
    deps.py            # injectable deps: connection provider, VP client, secrets, publisher, source client
    router.py          # path dispatch → per-route tmf_handlers (the API Lambda entry)
    reads.py           # list/get handlers for customer/partyRole/account (PM-scoped)
    resolution.py      # resolvePartyContext + resolveReferenceByExternalId handlers
    interactions.py    # create/list partyInteraction handlers
    sync_runs.py       # triggerSyncRun + list/get syncRun handlers
    sync.py            # the shared sync routine (§3) — pure, testable
    domain.py          # validation rules, the party-role diff, error mapping (pure)
    repository.py      # parameterized SQL work functions for db.transaction
    events.py          # EventSpec construction + post-commit publish ordering
    source_client.py   # the source-of-truth pull client (fixed base URL, timeouts)
    m2m.py             # dedicated M2M token provider (product-ordering pattern)
    consumer.py        # the SQS event-source entry (imports the command handlers)
    sync_entry.py      # the plain scheduled-sweep entry (no tmf_handler)
  migrations/          # 0001..0005 (five tables) + async indexes
  outbox/              # 0001..0002 (party_account_outbox + async index)
  tests/               # unit / contract / integration (see §13)
```

**Lambda entry points (three):**

| Entry | Trigger | Handler | Notes |
|---|---|---|---|
| **Router** | API Gateway HTTP API (proxy) | `party_account.router.handler` | `tmf_handler`-based; dispatches the 13 REST operations. The on-demand refresh REST trigger runs the sync routine **synchronously** here |
| **Consumer** | SQS ESM on the commands queue | `party_account.consumer.handler` | `ReportBatchItemFailures`, batch 10; runs the same idempotent command handlers (§5) |
| **Sync** | EventBridge Scheduler sweep rule | `party_account.sync_entry.handler` | **plain Lambda** (no `tmf_handler`, no HTTP surface — the delivered event-hub outbox-sweeper pattern); runs the sync routine for the scheduled sweep |

> **Refinement of the HLD component view:** the HLD drew the scheduler
> invoking the router Lambda; the router's `tmf_handler` is HTTP-only and
> cannot process a scheduled-invoke event, so the sweep gets its own plain
> entry point (the event-hub sweeper precedent). This is an implementation
> refinement of the view, not a change to the sync behaviour.

**Router dispatch** (`party_account.router.handler`): match the base path
(`customerManagement` / `partyManagement` / `accountManagement` / the Galaxy
extension), then method + remaining segments, to the per-route `tmf_handler`.
`AuthConfig`: `issuer=GALAXY_AUTH_ISSUER`, `audience` = PKCE web client +
future consumer clients (`GALAXY_AUTH_AUDIENCE`, comma-separated), `jwks_url` =
`GALAXY_AUTH_JWKS_URL` — the delivered handler-side pattern, so 401s keep the
TMF `Error` body (D1/D12).

**Authorization per operation class** (§6): collection reads → `readPartyData`
(collection decision + row-filter); direct-item reads (`getCustomer` /
`getPartyRole` / `getAccount`) **and `resolveReferenceByExternalId`** →
`readPartyData` (per-item decision; named-Client M2M + admin pass); interaction
recording → `recordPartyInteraction`; sync trigger → `triggerReferenceSync`;
`resolvePartyContext` and the interaction/sync-run reads → authentication-only
(`resolvePartyContext` additionally row-filters a User principal's resolution
query to the assigned customers, §4/§6). Fail-closed mapping is the delivered
one: deny → 403 + `denied` audit entry; VP unavailable → 503
`PolicyServiceUnavailable` + `failed` audit entry.

**Idempotency:** `resolvePartyContext`, `createPartyInteraction`,
`triggerSyncRun` use `IdempotencySpec(required=True)`; the reads use no
gateway. Commands require `Idempotency-Key` (missing → 400
`MissingIdempotencyKey`); a failed command does not consume its key.

**Events emitted:** only the sync routine emits (the two party-role events).
No REST operation emits an event directly.

### 8. Simulator mechanics

`simulators/party` (ADR-0008 shape): standalone stack `Galaxy-dev-PartySimulator`
with its own HTTP API and router Lambda; run state in a simulator-owned
DynamoDB single table (`party-simulator-state`, on-demand); reset =
delete-and-reseed.

**DynamoDB single-table schema** (PK `pk` (S) / SK `sk` (S), GSI `gsi1` on
`entity` + `created_at` epoch millis — the CPQ-simulator store pattern):

| `pk` | `sk` | `entity` | Contents | TTL |
|---|---|---|---|---|
| `CONFIG#current` | `META` | `CONFIG` | run config (`scenario`, `latencyMs`, `failureRate`, `seed`) | — |
| `SEED#customers` | `SEED` | `SEED` | the seeded customer snapshot (serve-seed source) | — |
| `SEED#partyRoles` | `SEED` | `SEED` | the seeded party-role snapshot | — |
| `SEED#billingAccounts` | `SEED` | `SEED` | the seeded billing-account snapshot | — |
| `CUSTOMER#<id>` | `CUSTOMER` | `CUSTOMER` | a live customer record | — |
| `PARTY_ROLE#<id>` | `PARTY_ROLE` | `PARTY_ROLE` | a live party-role record | — |
| `BILLING_ACCOUNT#<id>` | `BILLING_ACCOUNT` | `BILLING_ACCOUNT` | a live billing-account record | — |

Listing (`GET /customers` etc.) queries `gsi1` for the entity type; `offset`/
`limit` are applied in code (demo-scale volumes). **Reset** deletes all
`CUSTOMER`/`PARTY_ROLE`/`BILLING_ACCOUNT` items and re-creates the seed
snapshots + live records (delete-and-reseed).

**`stale-data` freeze semantics (serve-seed — resolves HLD Open Question 3).**
The `stale-data` scenario serves the **seed snapshots** (`SEED#*`), not the
live records. Mutations (create/rename) update the live records only; the seed
snapshots are never mutated. So a customer renamed **before** the scenario was
selected still returns its **pre-rename (seeded)** record under `stale-data` —
exactly the spec scenario. (The snapshot-at-selection alternative would return
the *renamed* record — the state at selection — which does **not** match the
spec scenario; serve-seed is chosen.) The scenario is deterministic for the
duration of the run: while `stale-data` is selected, every data read serves the
seed snapshots.

**Scenario switching mid-run.** The scenario is run state in the `CONFIG` item;
`PUT /_sim/party/config` updates it and subsequent data calls read the new
scenario — no redeployment of the platform or the simulator (the spec's
live-switch scenario).

**Config validation.** `PUT /_sim/party/config` validates every value before
writing: `failureRate` outside 0–100, a negative `latencyMs`, or an unknown
`scenario` → TMF-shaped `400` (`InvalidInput`) naming the offending field, and
the **previous configuration remains in effect** (the write is rejected before
it is applied).

**Idempotent seed.** `POST /_sim/party/seed` (and the deploy-time seed) is
get-or-create: it (re)creates the seed snapshots and the default config **if
absent** and never overwrites an existing config or clears live records (reset
is the explicit clear). The seeded customers' external ids are **aligned with
the identity-access demo customer keys** (`customer-a`, `customer-b`) so the
delivered PM→customer-A assignment scopes party-account's data with no change
to identity-access (D7/ADR-0011).

**Data endpoints unauthenticated, control admin-protected (D8).** The vendor
data API is unauthenticated (it stands in for a real source-of-truth API
reachable over the public internet); the `/_sim/party/*` control API is
handler-side Cognito JWT + the delivered `admin` role (the CPQ-simulator D7
pattern — no new role, no new Cedar policy). **No M2M client** — the simulator
makes no outbound calls (party-account pulls from it). Flagged for the security
reviewer (§10).
### 9. CDK stack and deployment wiring

Two new stacks plus three additive platform entries. Deploy order (stack
dependency):

```text
Foundation → Identity → ComponentIdentities → EventHub → PartyAccount
PartySimulator (independent; after Identity)
```

**Additive entries (exact config keys):**

| Stack | Key | Change |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | `PUBLISHER_REGISTRY` | += `{component: 'party-account', clientName: 'galaxy-dev-party-account-m2m', secretName: 'galaxy/dev/party-account/m2m-client-secret'}` (D9); its client id folds into the hub audience automatically |
| `Galaxy-dev-Identity` | `buildCedarSchema()` | += actions `readPartyData` (resourceTypes `PartyCollection`, `PartyRecord`), `recordPartyInteraction` (`PartyInteraction`), `triggerReferenceSync` (`PartyReferenceSync`); += entity types `PartyCollection`, `PartyRecord`, `PartyInteraction`, `PartyReferenceSync` |
| `Galaxy-dev-Identity` | role/group seed | += the `orderOperations` Cognito group + `identity_role` row (`is_system=true`) — the delivered `eventOperator` pattern (additive seed custom resource) |
| `Galaxy-dev-EventHub` | sweeper env `GALAXY_OUTBOX_TABLES` | += `party_account_outbox` |
| `Galaxy-dev-EventHub` | `GALAXY_AUTH_AUDIENCE` | += the party-account M2M client id (from ComponentIdentities) |

**`Galaxy-dev-PartySimulator`** (new, ADR-0008 shape) —
`infra/lib/party-simulator-stack.ts`. HTTP API (`galaxy-dev-party-simulator`),
simulator router Lambda, the `party-simulator-state` DynamoDB single table
(on-demand), and a seed custom resource (idempotent get-or-create seed). No M2M
client (D8). Outputs `ApiEndpoint`.

**`Galaxy-dev-PartyAccount`** (new) — `infra/lib/party-account-stack.ts`. Props
from the existing stacks' outputs: `dsqlClusterEndpoint`, `dsqlClusterArn`,
`idempotencyTableName`, `policyStoreId`, `policyStoreArn`, `userPoolId`,
`userPoolArn`, `webClientClientId`, `hubPublishUrl` (EventHub), `m2mClientId`
(ComponentIdentities — this component's publisher), `productOrderingM2mClientId`
(ComponentIdentities — the named-Client pin for `readPartyData`, §6/TM-PA-01),
`authTokenEndpoint` (Identity), `partySimulatorApiUrl` (PartySimulator — the
`PARTY_SYSTEM_BASE_URL`, D10).

| Construct | Notes |
|---|---|
| `PartyAccountApiFunction` | `GalaxyPythonFunction` (entry `services/party-account`, handler `party_account.router.handler`). Env: `GALAXY_DSQL_HOST/REGION`, **`GALAXY_DSQL_USER='admin'`** (ICA-12), `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`, `IDEMPOTENCY_TABLE_NAME`, `GALAXY_HUB_PUBLISH_URL`, `PARTY_SYSTEM_BASE_URL`, `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`. `GALAXY_POLICY_FORCE_FAIL` is **never** set by the stack (test-only) |
| `PartyAccountConsumerFunction` | `GalaxyPythonFunction` (handler `party_account.consumer.handler`), same env **minus only the JWT/Cedar vars** (`GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`, `GALAXY_VP_POLICY_STORE_ID`) — it **retains `IDEMPOTENCY_TABLE_NAME`** (TM-PA-03: the shared idempotent handlers run the delivered `IdempotencyGateway` on the queue path too, so the gateway table is required) and retains `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL` and `PARTY_SYSTEM_BASE_URL` (the shared handlers read the M2M secret for post-commit hub publish and the source URL on the queue path); no JWT/Cedar step on the queue path (§5); SQS event source on the commands queue, `ReportBatchItemFailures`, batch size 10 |
| `PartyAccountSyncFunction` | `GalaxyPythonFunction` (handler `party_account.sync_entry.handler`) — **plain Lambda** (no `tmf_handler`, no HTTP surface — the event-hub sweeper pattern); env as the API function **minus the JWT/Cedar vars** (the scheduled sweep is not a user request); invoked by the scheduler |
| `CommandsQueue` + `CommandsDlq` | standard SQS queue `galaxy-dev-party-account-commands` + DLQ, `maxReceiveCount` 5 (AGENTS.md §2.4); queue policy: `SendMessage` only from the granted roles (deploy/test today; product-ordering / order-operations backends when they land — scoped grants, never a wildcard); ESM: the consumer role gets `ReceiveMessage`/`DeleteMessage` on the queue + DLQ only |
| `SweepSchedule` | `aws-cdk-lib/aws-scheduler` `Schedule` with a `LambdaInvoke` target on `PartyAccountSyncFunction`, rate = the deployment-configured sweep interval (HLD: interval = deployment configuration) |
| `PartyAccountApi` | `GalaxyHttpApi` (`galaxy-dev-party-account`), **authorizer seam deliberately unset** (handler-side auth, D1), route `ANY /<proxy+>` → the API function (the four base paths), default stage throttle |
| `MigrationFunction` + `Custom::GalaxyPartyAccountMigrations` | byte-identical bundled copies of `services/party-account/migrations/` + `outbox/` (parity unit test); `GALAXY_DSQL_USER='admin'`; idempotent via the `schema_migrations` ledger |
| `CfnPolicy` ×6 | `name/partyReadCollection`, `name/partyReadAssignedRecord`, `name/partyRecordInteraction`, `name/partyTriggerReferenceSync`, `name/partyResolveReferenceClient` (the named-Client M2M grant pinning `productOrderingM2mClientId`, §6/TM-PA-01), and `name/partyAccountPublishBinding` (the D9 publish binding pinning the consumed ComponentIdentities `party-account` client id to `context.sourceComponent == "party-account"` — required by D9/§10/HLD; without it the hub denies `publishEvent` for the party-account publisher client and the party-role event leg fails) in the existing policy store |
| Outputs | `ApiEndpoint`, `CommandsQueueUrl`, `CommandsQueueArn` |

**IAM grants — least privilege per function:**

- *API function:* `dsql:DbConnect` + `dsql:DbConnectAdmin` (cluster ARN —
  ICA-12); `verifiedpermissions:IsAuthorized` (**policy-store ARN**, never a
  hand-built ARN string); `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/party-account/m2m-client-secret*`; DynamoDB **all five
  idempotency verbs** — `GetItem`, `PutItem`, `UpdateItem`, `ConditionCheckItem`,
  `DeleteItem` on the shared idempotency table (the m-0015 lesson); egress to
  the hub publish URL and the party-simulator URL. No SQS.
- *Consumer function:* SQS `ReceiveMessage`/`DeleteMessage` on the commands
  queue + DLQ, plus `secretsmanager:GetSecretValue` scoped to the same secret
  path, plus the same DSQL cluster grants and egress (the shared handlers read
  the M2M secret and the source URL on the queue path), plus DynamoDB **all five
  idempotency verbs** — `GetItem`, `PutItem`, `UpdateItem`, `ConditionCheckItem`,
  `DeleteItem` on the shared idempotency table (TM-PA-03: the shared
  `IdempotencyGateway` runs on the queue path, so the consumer needs the same
  five verbs as the API function). No VP (no Cedar step on the queue path), no
  JWT verification.
- *Sync function:* the same DSQL cluster grants, `secretsmanager:GetSecretValue`
  (scoped), and egress to the party-simulator URL and the hub publish URL (the
  sweep publishes party-role events). No VP, no DynamoDB, no JWT.
- *Migration function:* `dsql:DbConnect` + `DbConnectAdmin` only.
- *Scheduler:* `lambda:InvokeFunction` on `PartyAccountSyncFunction` (the
  `LambdaInvoke` target grant).
- No IAM users, no roles for team members, no VPC anywhere.

**Smoke (deploy verification, per the Migration Plan):** unauthenticated lookup
→ TMF 401; admin lookup by external id → 200 with system of record; unknown
external id → TMF 404 naming the id; PM collection query → only assigned
customers' items; PM direct request for an unassigned customer → TMF 403 with
no item data; resolution with one resolvable + one unresolvable reference →
explicit unresolvable list; duplicate `Idempotency-Key` on
resolution/recording/refresh → original result, one side effect; rename in the
simulator + on-demand refresh → new name with refreshed timestamp and **no**
party-account event (customer/account changes publish none); change a party
role's email characteristic + refresh → exactly one
`PartyRoleAttributeValueChangeEvent` on the bus (listener registered with
`component=party-account`); simulator `down` scenario → sync run records the
failure, last-known-good references intact, next scheduled run recovers;
non-admin refresh trigger → 403; PM interaction recording → 403. The m-0015
lesson applies: at least one **real-AWS** command check before the change is
"done".

### 10. Security and IAM (summary for the threat model)

Trust boundaries and controls are the HLD's Security section, now concrete:

- handler-side JWT auth (no gateway authorizer); audience = PKCE web client +
  future consumer clients;
- fail-closed Cedar decisions per operation class (§6): `readPartyData`
  (collection + row-filter / per-item), `recordPartyInteraction` (admin +
  order-operations), `triggerReferenceSync` (admin). **`resolveReferenceByExternalId`
  is per-item `readPartyData`-gated, not authentication-only** (TM-PA-01): it
  returns the full resource, so a User principal is scoped to assigned customers
  (unassigned PM → 403, no item data); admins pass via `adminFullAccess` and the
  product-ordering M2M client via the explicit named-Client permit
  (`name/partyResolveReferenceClient`) — `adminFullAccess` requires
  `principal is User` and does **not** cover M2M. **`resolvePartyContext` and the
  interaction/sync-run reads are authentication-only** (no Cedar decision), but
  `resolvePartyContext` **row-filters a User principal's resolution query** to the
  assigned customers (TM-PA-02), so a PM cannot learn cross-customer names or
  existence; the interaction list and sync-run reads are operational records
  (accepted). **Async trust boundary (TM-PA-02 note):** the SQS queue is IAM-only
  — a principal with `sqs:SendMessage` can submit all three async commands
  (resolution, recording, refresh), bypassing the per-operation Cedar gates, so
  the `SendMessage` grants are scoped to roles that should hold them (never
  wildcarded); recorded and accepted (the queue policy is the control);
- **the party simulator's data endpoints are unauthenticated and mutable**
  (D8) — demo infrastructure standing in for a vendor API; the spec explicitly
  scopes admin protection to the control endpoints. Flagged for the security
  reviewer; when a live system is swapped in, the registry's auth configuration
  governs (D10). The simulator holds only seeded demo records;
- the dedicated M2M publish client bound to `sourceComponent == "party-account"`
  (ADR-0003); the secret only in Secrets Manager
  (`galaxy/dev/party-account/m2m-client-secret`), written by the
  ComponentIdentities provisioner, read at run time by `m2m.py` — from the API,
  consumer **and** sync functions, each with `GetSecretValue` scoped to the
  secret path (§9); `assert_no_secrets` on every outbox envelope before the row
  is written;
- parameterized SQL only; closed Pydantic models at every boundary;
  `X-Correlation-Id` substitution (never echoed, never logged raw);
- **no caller-supplied URL is ever fetched** (the only outbound calls are the
  fixed `PARTY_SYSTEM_BASE_URL` and the hub publish URL from stack config — no
  SSRF surface);
- no inbound callbacks (no callback authentication needed in this change);
- data classification: party data is **internal/confidential** — customer names,
  party contact details and interaction content can be PII-adjacent. Interaction
  content is stored as provided (showcase scope) but never logged in full;
  sync-run records carry counts and reasons, never payloads.

### 11. Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | this stack (Foundation outputs) | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | this stack (Identity output) | Cedar policy store (API function only) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | this stack (Identity outputs) | JWT verification; audience = PKCE + future consumer clients (API function only) |
| `IDEMPOTENCY_TABLE_NAME` | this stack (Foundation output) | shared idempotency table (API **and** consumer functions — the shared idempotent handlers run the gateway on the queue path too, TM-PA-03) |
| `GALAXY_HUB_PUBLISH_URL` | this stack (EventHub output) | hub-boundary publish endpoint |
| `PARTY_SYSTEM_BASE_URL` | this stack (PartySimulator output — the D10 environment configuration) | the source-of-truth base URL the sync pulls from (fixed — no SSRF); swapping the simulator for a live system is a config change |
| `GALAXY_M2M_CLIENT_ID` | this stack (ComponentIdentities output — consumed, not provisioned; ADR-0004) | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | this stack (Identity output) | client-credentials token exchange |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

The scheduled sweep **interval** is a CDK parameter on the `SweepSchedule`
(HLD: interval = deployment configuration), not an env var. Secrets:
`galaxy/dev/party-account/m2m-client-secret` (Secrets Manager only; no SSM
parameters, no secret values in config, logs or responses). Feature flags:
none.

### 12. Error model

| Failure | Status | `code` / `reason` |
|---|---|---|
| Missing / malformed / bad-signature / expired token; wrong token type or audience | 401 | `401` / `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` (delivered auth reasons) |
| Cedar deny (a read of an unassigned customer, a non-order-operations interaction recording, a non-admin sync trigger) | 403 | `403` / `Forbidden` + `denied` audit entry; **no item data** |
| VP unavailable / timeout on a gated operation | 503 | `503` / `PolicyServiceUnavailable` + `failed` audit entry (fail closed) |
| Unknown platform id / sync-run id | 404 | `404` / `NotFound` |
| Unknown external id (single-reference resolve) | 404 | `404` / `NotFound` — the message **names the id**; no reference invented |
| Invalid payload: missing required field, unknown `fields=` attribute, malformed resolution reference, unknown interaction type, async message missing the `command`/`Idempotency-Key` attribute | 400 | `400` / `InvalidInput` — `message` names the offending field/reference; on the async entry these are **permanent** (logged + acked, §5) |
| Command without `Idempotency-Key` (resolution, recording, refresh) | 400 | `400` / `MissingIdempotencyKey` |
| Source of truth unavailable / timeout / 5xx during a sync | (sync run) | the sync-run record `status='failed'`, `reason='SourceOfTruthUnavailable'`; last-known-good references intact; the on-demand trigger returns the failed sync-run record (200) |
| OCC retries exhausted | 503 | `503` / `ServiceUnavailable` |
| Concurrent duplicate command still in progress | 503 | `503` / `CommandInProgress` |
| Any unexpected failure | 500 | `500` / `InternalServerError` — contained, no internal detail |

Downstream-error mapping: the source of truth is the only downstream dependency
— its unavailability maps to a **failed sync-run record** (not an API error for
the scheduled sweep; the on-demand trigger returns the failed record); the hub
publish failure is **not** an API error (absorbed post-commit, recovered by the
sweeper, §3).

### 13. Test design hooks

**Levels (galaxy-testing conventions):**

- **Unit** (pure, no AWS): `domain.py` — the party-role diff (create vs
  attribute-change vs unchanged), the resolution matching (resolved / notFound /
  ambiguous), the interaction type validation, the error-mapping rules;
  `sync.py` against fake source clients and an in-memory fake executor (the
  pull-before-upsert ordering, the batch transactions, the failure-isolation
  path); `repository.py` SQL against the in-memory fake executor; router
  dispatch; the event-spec construction (subject / extensions per event type);
  the outbox DDL parity test; the async error-classification predicate (§5).
- **Contract** (Schemathesis against `contracts/openapi/party-account.yaml`): a
  WSGI harness wrapping the router handler with fakes — fake connection
  provider, fake VP client (allow/deny/unavailable), fake source client, moto
  for the DynamoDB idempotency table — the `tests/contract/identity_wsgi.py`
  pattern. Covers the 400/401/403/404/503 response shapes, paging headers and
  `fields=` for every operation. The closed payloads (`additionalProperties:
  false`) are pinned by explicit tests; no header-parameter constraints to
  exclude (m-0139 lesson applied up front). The simulator contract is linted
  but not Schemathesis-tested here (it is exercised by the integration tests).
- **Integration** (real AWS, `GALAXY_RUN_CLOUD_TESTS=1`): the full flows against
  the deployed stack with real Cognito tokens (`galaxy-admin` for the admin
  paths; a PM user with a delivered assignment for the scoping paths; a
  non-order-operations caller for the 403 branch). **Seed data:** the party
  simulator is seeded through its control API (external ids aligned with the
  identity-access demo customer keys); the PM→customer-A assignment is the
  delivered one. The `down`-scenario leg uses the simulator's control API
  (select `down`, trigger a sync, assert the failed run + intact references,
  switch back to `happy`, assert recovery).
- **Event leg:** register a hub listener (TMF688 `POST /hub` on the event-hub
  API) with query `component=party-account` (the reliable source-prefix filter
  per the m-0082 caveat), introduce/change a party role via a sync, then poll
  the listener's delivery queue: exactly one envelope with `subject` = the party
  role id, `correlationid` = the sync run's, **no `orderid`**, and the expected
  `data.event.partyRole` body.
- **Traceability plan** (every one of the spec-delta scenarios maps to at least
  one automated test; the matrix lands in `factory/test-report.md`):

| Spec scenario | Test |
|---|---|
| Resolve a customer by external id | integration (admin lookup by external id → 200 with system of record) + unit (resolution matching) |
| Resolve a billing account by external id | integration + unit |
| Resolve a party role by external id | integration + unit |
| Unknown reference is reported, not guessed | contract (404 naming the id) + integration |
| Collection retrieval reports totals and honors field selection | contract (headers + `fields=`) + integration |
| Unauthenticated lookup is rejected | contract (401 shape) + integration |
| Interaction is linked to an order | integration (record with `orderId`, retrieve by party and by order) |
| Duplicate interaction submission is idempotent | integration (duplicate `Idempotency-Key`) + contract (gateway replay) |
| Invalid interaction payload is rejected | unit (type validation) + contract (400) |
| Caller without recording permission is forbidden | integration (PM recording → 403) |
| Async recording shares the idempotent handler | integration (async entry with the same key) |
| On-demand refresh picks up a renamed customer | integration (rename in simulator + refresh → new name + timestamp) |
| Scheduled sync picks up a new customer | integration (create in simulator + scheduled/refresh → resolvable) |
| Source-of-truth failure keeps last-known-good and records the failure | integration (`down` scenario → failed run, intact refs, recovery) |
| Staleness is detectable | integration (reference reports `lastSyncedAt`) |
| Duplicate refresh trigger is idempotent | integration (duplicate key → one sync run) |
| Non-admin cannot trigger a refresh | integration (PM trigger → 403) |
| Order intake resolves billing account | unit (resolution) + integration |
| Unresolvable references are reported, not guessed | unit (notFound/ambiguous) + integration |
| Async resolution with the same key returns the original result | integration (async entry with the same key) |
| Invalid resolution request is rejected | unit (malformed reference) + contract (400) |
| Unauthenticated resolution is rejected | contract (401 shape) + integration |
| PM collection query returns only assigned customers | integration (PM query → only assigned) |
| PM direct request for an unassigned customer is forbidden | integration (PM direct `getCustomer` → 403, no item data; **PM `resolveReferenceByExternalId` for an unassigned customer → 403, no item data** — TM-PA-01) |
| *(threat-model)* `resolvePartyContext` row-filters a PM to assigned customers | integration (PM resolves a reference of an unassigned customer → reported `unresolvable` `notFound`, no name/existence leak — TM-PA-02) |
| *(threat-model)* async idempotency holds on the queue path | integration (same `Idempotency-Key` submitted sync then via the queue → original result, one side effect — TM-PA-03) |
| Admin sees all customers | integration (admin query → all) |
| New party role publishes a create event | event leg (`PartyRoleCreateEvent`, subject + `correlationid`, no `orderid`) |
| Changed party role attributes publish an attribute-change event | event leg (`PartyRoleAttributeValueChangeEvent`, changed attributes) |
| Customer rename publishes no hub event | event leg (listener receives no party-account event for the customer change) + integration (customer reference reports updated `lastSyncedAt`) |
| Simulator: seeded customer resolvable by external id | integration (simulator data API lookup) |
| Simulator: rename reflected in subsequent lookups | integration (rename + re-lookup) |
| Simulator: created customer retrievable | integration (create + retrieve by id and external id) |
| Simulator: deployed API matches the published description | contract (the simulator contract is the published description; integration exercises each endpoint) |
| Simulator: down scenario makes lookups fail | integration (`down` → vendor-style error, no data) |
| Simulator: stale-data serves outdated records | integration (rename + select `stale-data` → pre-rename record) |
| Simulator: live scenario switch during a run | integration (switch `happy`→`down` mid-run → subsequent lookups fail) |
| Simulator: invalid configuration rejected | integration (`failureRate` 150 / negative latency → 400, previous config retained) |
| Simulator control: unauthenticated rejected / non-admin forbidden / admin authorized | integration (401 / 403 / 200) |

### Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** none — party-account is plain event-driven Lambdas plus one
  scheduled sync (no durable executions, no callbacks, no PONR/jeopardy/
  rollover concerns; those are orchestration's). The 1-year rollover guard is a
  plan-item concern and is deliberately **absent** here. The seam: the sync
  routine and the resolution operation are what future consumers (billing-bridge,
  project-management) call.
- **MCP/agents:** none (proposal scope; the party/account agent is roadmap
  change 12). The seam: `contracts/openapi/party-account.yaml` is kept strictly
  TMF629/632/666/630-conformant (Galaxy extensions clearly marked) so it doubles
  as the future AgentCore Gateway tool surface without rework.
- **UI:** none (the Studio party screens and Project Portal customer views are
  later changes). The seam: the contract is the generated-client source for
  `packages/api-clients`, and the two events are the feed later projections
  will consume.

### Resolved HLD open questions

1. **Exact TMF629/632/666 v5 resource shapes** — resolved in §1 and the
   contract files: `customer` follows the TMF629 v5 `Customer` schema (a
   PartyRole specialization); `partyRole` projects the generic TMF632 v5
   `PartyRole` base (the published API exposes `individual`/`organization`
   subtypes); `account` projects the generic TMF666 v5 `Account` base (the
   published API exposes `billingAccount`/`partyAccount`/… specializations).
   The system-of-record identifier is carried by TMF630 `externalId[]`
   (`owner` = system of record, `id` = external id); `lastSyncedAt` is the one
   Galaxy-extension field. The `fields=` allow-lists are the full resource
   attributes. Verified against the published TMF v5 OAS. Does not change the
   specs.
2. **Scheduled sweep: one run or per-entity runs** — resolved in §3: **one run
   pulls all three listings** (customers, party roles, accounts) before any
   upsert, so a source outage fails the run before the projection is touched;
   the sync-run record's per-entity counts cover all three. The on-demand
   refresh runs the same routine scoped to one customer (or all).
3. **`stale-data` freeze mechanics** — resolved in §8: **serve-seed** (the
   scenario serves the seed snapshots, never mutated). This satisfies the spec
   scenario (a customer renamed before the scenario was selected returns its
   pre-rename record); the snapshot-at-selection alternative would return the
   renamed record and does not match the spec scenario.