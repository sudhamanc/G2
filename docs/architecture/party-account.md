# Architecture: party-account (TMF629 / TMF632 / TMF666)

> Capability page for the `party-account` component, delivered by the
> OpenSpec change `add-party-account` (change 2 of the
> [full-platform](../roadmap/full-platform.md) initiative), together with the
> `simulators` capability's **party simulator**. The system-wide picture lives
> in [`architecture-brief.md`](architecture-brief.md); this page covers the
> capabilities this change delivers. Component READMEs:
> [`services/party-account/README.md`](../../services/party-account/README.md)
> and [`simulators/party/README.md`](../../simulators/party/README.md).

## What it is

Every order Galaxy accepts names a customer, parties (ordering contact, site
contacts) and a billing account, and every downstream view — billing
activation, project attribution, PM visibility — must attribute work to the
right customer. `party-account` is the **read-only party reference registry**
that resolves those references: `Customer` (TMF629), `PartyRole` (TMF632) and
billing `Account` (TMF666), **projected from the registered party system of
truth** — the party simulator until a live party system is onboarded. Galaxy
never owns or authors party data: every reference identifies its system of
record and carries a `lastSyncedAt`, and all data enters through the
projection sync.

Two deployable units: the `party-account` service (`services/party-account`,
three Lambdas — router, consumer, sync entry — behind one HTTP API
`galaxy-dev-party-account`) and the **party simulator**
(`simulators/party`, the customer source-of-truth stand-in behind
`galaxy-dev-party-simulator`). Plain event-driven Lambdas — no durable
executions, no coordinator, no UI, no agent in this change (the party/account
agent and MCP tools are roadmap change 12).

## Component map (this change's view)

```mermaid
graph TD
    subgraph Callers ["Callers"]
        ADM["🛠️ Admin / order-operations<br/>(Cognito JWT)"]
        PM["👤 Customer project manager<br/>(Cognito JWT, assigned customers)"]
        PO["📥 product-ordering<br/>planned consumer (M2M client)"]
        LIS["👂 Hub-registered listener<br/>(component=party-account)"]
    end

    subgraph New ["☁️ Delivered by add-party-account"]
        PA["🌐 galaxy-dev-party-account<br/>API Gateway HTTP API"]
        PFN["🧩 party-account Lambda<br/>router · consumer · sync entry"]
        Q=["📬 commands queue + DLQ<br/>(async channel)"]
        SIM["🌐 galaxy-dev-party-simulator<br/>vendor-style data + control API"]
        SIMDB[("🗄️ party-simulator-state<br/>DynamoDB single table")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito pool"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster")]
        IDEM[("⚡ galaxy-idempotency")]
        SEC["🔒 Secrets Manager<br/>m2m-client-secret"]
        HUB["🔌 event-hub<br/>publish boundary + sweeper"]
        BUS[["📨 EventBridge bus galaxy-events"]]
        SCHED["⏰ EventBridge Scheduler<br/>(sweep interval)"]
    end

    ADM -->|HTTPS + Bearer JWT| PA
    PM -->|HTTPS + Bearer JWT| PA
    PO -.->|planned: resolve party context| PA
    PA -->|proxy| PFN
    Q -->|ESM batch 10| PFN
    SCHED -->|invoke| PFN
    PFN -->|JWT verify| COG
    PFN -->|IsAuthorized fail closed| VP
    PFN -->|SQL via IAM auth token| FDB
    PFN -->|idempotency| IDEM
    PFN -->|token exchange| SEC
    PFN -->|pull /customers /partyRoles /billingAccounts| SIM
    SIM --> SIMDB
    PFN -->|POST /publish after commit| HUB
    HUB -->|PutEvents| BUS
    BUS -.->|rule match, per-listener queue| LIS
    HUB -.->|sweeper republishes unpublished rows| FDB
```

## TMF surface

TMF629 `customer`, TMF632 `partyRole` and TMF666 `account` reference
resources under TMF630 conventions (contract:
[`contracts/openapi/party-account.yaml`](../../contracts/openapi/party-account.yaml)):
six TMF reads over the three base paths (`customerManagement`,
`partyManagement`, `accountManagement` — list with paging/totals/`fields=`/
filters + get) plus seven marked **Galaxy extensions**:

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listCustomer` / `getCustomer` | `GET /tmf-api/customerManagement/v5/customer[/{id}]` | n/a | `readPartyData` + PM row-filter |
| `listPartyRole` / `getPartyRole` | `GET /tmf-api/partyManagement/v5/partyRole[/{id}]` | n/a | `readPartyData` + PM row-filter |
| `listAccount` / `getAccount` | `GET /tmf-api/accountManagement/v5/account[/{id}]` | n/a | `readPartyData` + PM row-filter |
| `resolveReferenceByExternalId` | `GET /galaxy/party-account/v1/reference/{resourceType}/{externalId}` | n/a | `readPartyData` per item |
| `resolvePartyContext` | `POST /galaxy/party-account/v1/resolvePartyContext` | **required** | auth-only + PM row-filter |
| `createPartyInteraction` / `listPartyInteraction` | `…/v1/partyInteraction` | **required** (create) | `recordPartyInteraction` (admin + order-operations) |
| `triggerSyncRun` / `listSyncRun` / `getSyncRun` | `…/v1/syncRun[/{id}]` | **required** (trigger) | `triggerReferenceSync` (admin) |

Auth: handler-side Cognito JWT (RS256/JWKS) on every route; fail-closed Cedar
decisions (`readPartyData`, `recordPartyInteraction`, `triggerReferenceSync`;
deny → 403 with no item data, VP unavailable → 503). **PM scoping** keys on
the system-of-record external id (ADR-0011): collection reads are row-filtered
to the caller's assigned customers, direct items make a per-item decision, and
`resolvePartyContext` reports out-of-scope references `unresolvable`
`notFound` — indistinguishable from an unknown id, so no cross-customer name
or existence leaks. Assignment management stays with the delivered
`identity-access` capability.

## Sync flow — projection from the source of truth

```mermaid
sequenceDiagram
    participant SCH as ⏰ Scheduler / admin trigger
    participant FN as 🧩 sync entry Lambda
    participant SIM as 🏭 party simulator (source of truth)
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub publish boundary
    participant BUS as 📨 galaxy-events bus

    SCH->>FN: sweep (interval) or POST /syncRun (on-demand, admin)
    FN->>DB: INSERT party_sync_run (status=running)
    FN->>SIM: GET /customers + /partyRoles + /billingAccounts (pull ALL first)
    alt source unavailable (down scenario / outage)
        SIM--xFN: vendor error
        FN->>DB: UPDATE party_sync_run (status=failed, reason=SourceOfTruthUnavailable)
        Note over FN,DB: NO projection row touched — last-known-good intact
    else source healthy
        SIM-->>FN: the three listings
        loop batches of ≤100, one transaction each
            FN->>DB: upsert keyed (system_of_record, external_id)<br/>+ party-role outbox rows in the SAME transaction
        end
        FN->>HUB: publish party-role events (after each batch commit)
        HUB->>BUS: PutEvents
        FN->>DB: UPDATE party_sync_run (status=completed, counts)
    end
    FN-->>SCH: sync-run record (on-demand trigger returns it, 200)
```

The scheduled sweep (EventBridge Scheduler, deployment-configured interval —
the `sweepInterval` CDK prop, default 5 minutes) and the on-demand refresh
(`triggerSyncRun`, admin only, runs **synchronously within the request**) share
one routine. The source-of-truth base URL is fixed stack configuration
(`PARTY_SYSTEM_BASE_URL`) — no caller-supplied URL is ever fetched (no SSRF
surface), and swapping the simulator for a live system is a **configuration
change** (D10 — live onboarding). The party-role diff drives the events:
not projected → `PartyRoleCreateEvent`; projected with differing
characteristics → `PartyRoleAttributeValueChangeEvent`; unchanged → timestamp
refresh only, **no event**. Customer and account changes publish **no** hub
event (TMF629/TMF666 publish no standard event names in the versions used) —
they are observable through `lastSyncedAt` and the sync-run record.

## Async channel

One SQS queue + DLQ (`galaxy-dev-party-account-commands`, `maxReceiveCount` 5)
carries the three commands (resolution, recording, refresh) discriminated by a
`command` message attribute with a **required** `Idempotency-Key`. The
consumer runs the **same idempotent handlers** as the sync REST entries and
retains the idempotency table — a replayed or DLQ-redriven message cannot
duplicate a side effect. The queue is IAM-only (the authorization boundary;
`SendMessage` grants are scoped, never wildcarded), so there is no JWT/Cedar
step. Permanent 400-class messages (missing attribute, malformed body) are
logged and acked; transient failures are redelivered to the DLQ after 5
attempts.

## Security posture

- Handler-side JWT auth (no gateway authorizer — 401s keep the TMF `Error` body).
- Fail-closed Cedar decisions per gated operation; PM reads row-filtered to
  assigned customers (collections, per-item, and resolution).
- Dedicated M2M publisher client bound to `sourceComponent == "party-account"`
  (ADR-0003/0004) — it can never forge another component's events.
- The client secret lives only in Secrets Manager
  (`galaxy/dev/party-account/m2m-client-secret`); `assert_no_secrets` runs
  before every outbox row is written.
- Closed command payloads (`additionalProperties: false`); parameterized SQL
  only; the source-of-truth URL is fixed stack configuration (no SSRF surface).
- Full detail: `openspec/changes/archive/2026-12-08-add-party-account/factory/threat-model.md`.

## Seams (deliberately not built here)

| Seam | Owner | What arrives |
|---|---|---|
| Party-context resolution enforced at order acceptance | product-ordering (later refinement) | an order with an unresolvable billing account is rejected at intake |
| Party/account agent + MCP tools | change 12 | the OpenAPI contract doubles as the AgentCore Gateway tool surface (its outputs are untrusted tool input — T-13) |
| Integration-hub system registry for the party system | integration-hub | the `PARTY_SYSTEM_BASE_URL` seam is superseded by the registry + onboarding wizard |
| Studio party screens / Project Portal customer views | later changes | the contract is the generated-client source |

## Related decisions and docs

- ADR-0010 — party-account holds read-only reference projections synced by
  pull ([`docs/adr/0010-party-reference-projection-sync-pattern.md`](../adr/0010-party-reference-projection-sync-pattern.md))
- ADR-0011 — PM customer scoping keys on the system-of-record external id
  ([`docs/adr/0011-pm-scoping-keys-on-system-of-record-external-id.md`](../adr/0011-pm-scoping-keys-on-system-of-record-external-id.md))
- ADR-0008 — simulators deploy as standalone units with ephemeral DynamoDB run
  state ([`docs/adr/0008-simulator-deployment-and-run-state.md`](../adr/0008-simulator-deployment-and-run-state.md))
- ADR-0003/0004 — per-component M2M publisher identity + ComponentIdentities
  stack ([`docs/adr/0003-per-component-m2m-publisher-identity.md`](../adr/0003-per-component-m2m-publisher-identity.md),
  [`docs/adr/0004-component-identities-stack.md`](../adr/0004-component-identities-stack.md))
- Design (HLD + LLD): `openspec/changes/archive/2026-12-08-add-party-account/design.md`
- Spec deltas: `openspec/changes/archive/2026-12-08-add-party-account/specs/party-account/spec.md`,
  `…/specs/simulators/spec.md`
- Deploy/teardown runbook: [`docs/runbooks/deploy-dev.md`](../runbooks/deploy-dev.md) (§3j, §5)
- Demo notes: [`docs/demo/add-party-account.md`](../demo/add-party-account.md)