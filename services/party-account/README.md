# `services/party-account` — the party-account component (TMF629/632/666 reference registry)

The Galaxy **read-only party reference registry** (change `add-party-account`,
change 2 of the full-platform roadmap): `Customer` (TMF629), `PartyRole`
(TMF632) and billing `Account` (TMF666) references **projected from the
registered party system of truth** — the party simulator until a live party
system is onboarded. Galaxy never owns or authors party data: every reference
identifies its system of record and carries a `lastSyncedAt` timestamp, and all
data enters through the projection sync. On top of the registry the component
provides **order party-context resolution** (resolved references plus an
explicit unresolvable list), **party-interaction recording** (idempotent,
role-gated), and **scheduled + on-demand sync** with sync-run records and
failure isolation. Downstream consumers: billing-bridge (change 4),
project-management (change 6) and the UIs that follow.

Contracts: [`contracts/openapi/party-account.yaml`](../../contracts/openapi/party-account.yaml)
(the API) and [`contracts/asyncapi/party-account.yaml`](../../contracts/asyncapi/party-account.yaml)
(the two party-role event types). Spec delta:
[`openspec/changes/archive/2026-12-08-add-party-account/specs/party-account/spec.md`](../../openspec/changes/archive/2026-12-08-add-party-account/specs/party-account/spec.md).
Design: [`openspec/changes/archive/2026-12-08-add-party-account/design.md`](../../openspec/changes/archive/2026-12-08-add-party-account/design.md).

## Resources — the 13-operation API surface

Three TMF base paths plus the marked **Galaxy extensions** (not published TMF
operations), dispatched by the single Lambda entry point
`party_account.router.handler` (an unknown route gets a TMF-shaped 404).

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listCustomer` | `GET /tmf-api/customerManagement/v5/customer` (`offset`/`limit`, `fields=`, filters `externalId`/`name`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readPartyData` + PM row-filter |
| `getCustomer` | `GET /tmf-api/customerManagement/v5/customer/{id}` | n/a (read) | `readPartyData` per item |
| `listPartyRole` | `GET /tmf-api/partyManagement/v5/partyRole` (same conventions; filter `customerExternalId`) | n/a (read) | `readPartyData` + PM row-filter |
| `getPartyRole` | `GET /tmf-api/partyManagement/v5/partyRole/{id}` | n/a (read) | `readPartyData` per item |
| `listAccount` | `GET /tmf-api/accountManagement/v5/account` (same conventions) | n/a (read) | `readPartyData` + PM row-filter |
| `getAccount` | `GET /tmf-api/accountManagement/v5/account/{id}` | n/a (read) | `readPartyData` per item |
| `resolveReferenceByExternalId` | `GET /galaxy/party-account/v1/reference/{resourceType}/{externalId}` (**Galaxy extension**; `resourceType` ∈ `customer`/`partyRole`/`account`) — returns the full reference or a TMF `404` **naming the id**; no reference is ever invented | n/a (read) | `readPartyData` per item (full resource incl. `characteristic[]`) |
| `resolvePartyContext` | `POST /galaxy/party-account/v1/resolvePartyContext` (**Galaxy extension**) — an order's `relatedParty` + `billingAccount` references → `{resolved, unresolvable}` with a reason each; **pure read**, nothing is written | **required** | authentication-only + PM row-filter (see below) |
| `listPartyInteraction` | `GET /galaxy/party-account/v1/partyInteraction` (**Galaxy extension**; filters `partyExternalId`/`orderId`) | n/a (read) | authentication-only |
| `createPartyInteraction` | `POST /galaxy/party-account/v1/partyInteraction` (**Galaxy extension**; types `query`/`appointmentRequest`/`note`/`call`/`email`/`meeting`/`other`, optional `orderId` link) | **required** | `recordPartyInteraction` (admin + order-operations) |
| `listSyncRun` | `GET /galaxy/party-account/v1/syncRun` (filters `trigger`/`status`) | n/a (read) | authentication-only |
| `triggerSyncRun` | `POST /galaxy/party-account/v1/syncRun` (**Galaxy extension**; `{scope}` = `"all"` (default) or one customer's external id) — runs the sync **synchronously within the request** and returns the sync-run record (a failed source returns the failed record with 200) | **required** | `triggerReferenceSync` (admin only) |
| `getSyncRun` | `GET /galaxy/party-account/v1/syncRun/{id}` | n/a (read) | authentication-only |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection (unknown attribute → 400), the TMF `Error` schema on every failure,
and `X-Correlation-Id` (a substitution rule — a malformed value is replaced,
never rejected). The command payloads are **closed**
(`additionalProperties: false` — an unknown key is rejected with a TMF `400`
naming it). Every projected resource carries `externalId[]` with `owner` = the
system of record (`party-simulator`) and `lastSyncedAt`.

## PM scoping (design › §6)

Reads go through the delivered `galaxy_common.policy.authorize` helper —
party-account holds **no** assignment state of its own; the caller's
`identity_customer_assignment` rows are read at decision time (ADR-0011).

- **Collection reads** (`listCustomer`/`listPartyRole`/`listAccount`): one
  collection decision, then a **row-filter** — a customer-project-manager
  caller sees only assigned customers' rows; filtering by an unassigned
  customer → 403.
- **Direct items** (`getCustomer`/`getPartyRole`/`getAccount` **and**
  `resolveReferenceByExternalId`): a per-item decision naming the item's
  customer — an unassigned PM gets a TMF `403` with **no item data**.
- **`resolvePartyContext`**: authentication-only (no Cedar decision), but on
  the sync REST path a **user principal's** resolution is **row-filtered** to
  the assigned customer keys — a reference outside the caller's scope is
  reported `unresolvable` (`reason: notFound`), indistinguishable from an
  unknown id, so no cross-customer name or existence is disclosed. Admins and
  the async/M2M path are not row-filtered.
- Admins pass via `adminFullAccess`; the product-ordering M2M client passes
  via a **named-Client permit** (`name/partyResolveReferenceClient` — pinned to
  that client id, never a blanket `principal is Client` grant).

## Sync mechanism (design › §3)

One routine (`sync.py`) shared by the scheduled sweep and the on-demand
refresh:

1. **Pull all three listings** (`/customers`, `/partyRoles`,
   `/billingAccounts`) from the fixed `PARTY_SYSTEM_BASE_URL` **before any
   upsert** — a source outage fails the run before the projection is touched.
   The base URL is stack configuration only; no caller-supplied URL is ever
   fetched (no SSRF surface).
2. **Upsert in batches of ≤100**, one DSQL transaction per batch, keyed on
   `(system_of_record, external_id)` (a unique-violation race converts to the
   UPDATE path). The party-role batch also writes the outbox rows **in the same
   transaction**; customers and accounts write none.
3. **Party-role diff**: not projected → INSERT +
   `PartyRoleCreateEvent`; projected with differing `characteristics` → UPDATE
   + `PartyRoleAttributeValueChangeEvent` (carrying the changed
   characteristics); unchanged → `last_synced_at` refresh only, **no event**.
4. **Sync-run record**: INSERT `running` before the pulls → UPDATE
   `completed` (with counts) or `failed` (with reason) at the end.
5. **Failure isolation**: a source outage → `status='failed'`,
   `reason='SourceOfTruthUnavailable'`, **no projection row touched** —
   last-known-good references survive; the next scheduled run retries.

The **scheduled sweep** is an EventBridge Scheduler schedule invoking the
`sync_entry` Lambda at the deployment-configured interval (CDK `sweepInterval`
prop, default 5 minutes). The **on-demand refresh** (`triggerSyncRun`, admin
only) runs the same routine **synchronously within the request**, so
"subsequent lookups return the new name" holds when the trigger returns.

## Events (design › §3/§4; `contracts/asyncapi/party-account.yaml`)

Published through the transactional outbox (`party_account_outbox`, written in
the same DSQL transaction as the projection change) and the hub boundary with
the component's dedicated M2M client:

- `galaxy.party-account.PartyRoleCreateEvent` — exactly one per party role a
  sync **introduces**; carries the full projected `partyRole` reference.
- `galaxy.party-account.PartyRoleAttributeValueChangeEvent` — exactly one per
  **existing** party role whose characteristics changed; carries
  `{id, characteristic}`.

Envelope invariants: `source = urn:galaxy:party-account`, `subject` = the party
role id, `correlationid` = the sync run's correlation id, **no `orderid`**
(non-order event). **Customer and account changes publish no hub event**
(TMF629/TMF666 publish no standard event names in the versions used) — they
are observable through `lastSyncedAt` and the sync-run record. Publish failure
is absorbed post-commit; the EventHub sweeper republishes.

## Async channel (design › §5)

One SQS queue + DLQ (`galaxy-dev-party-account-commands`, `maxReceiveCount` 5)
carries the async entries for the three commands. **Message contract:**

- `MessageBody` = the command's JSON — the same schema as the sync REST body
  (`PartyContextResolutionRequest`, `PartyInteractionCreate` or
  `SyncRunTrigger`).
- `MessageAttributes`: `command` (**required** — discriminator
  `resolvePartyContext` | `recordInteraction` | `triggerSync`),
  `Idempotency-Key` (**required**), `X-Correlation-Id` (optional). A message
  missing either required attribute, or with a malformed body, is a
  **permanent** 400-class rejection (logged + acked — retrying cannot help).

The consumer (`party_account.consumer.handler`) runs the **same idempotent
handlers** as the sync REST entries and **retains the idempotency table** — a
replayed or DLQ-redriven message cannot duplicate a side effect. The queue is
the authorization boundary (IAM-only; `SendMessage` grants are scoped, never
wildcarded), so there is no JWT/Cedar step. Ack/redelivery:
`ReportBatchItemFailures` (batch 10) — 400/401/403/404/409-class → log + ack;
503/unexpected-500 → batch item failure → redelivery → DLQ after 5 attempts.

> Idempotency keys are **scoped per entry path**: sync-REST records are
> principal-scoped by the real caller, queue-path records fall back to
> `"anonymous"` (the queue's single IAM trust domain) — a sync key and a queue
> key never collide.

## M2M identity seam (design › §10; ADR-0004)

The component publishes with a **dedicated M2M client**
(`galaxy-dev-party-account-m2m`, provisioned by
`Galaxy-dev-ComponentIdentities` — consumed, not provisioned here). The client
secret lives **only** in Secrets Manager
(`galaxy/dev/party-account/m2m-client-secret`), read at run time by
`m2m.py` from `GALAXY_AUTH_TOKEN_ENDPOINT` (client-credentials grant, warm
cache). The secret and the token are never logged, recorded or returned. The
hub's publish binding (`name/partyAccountPublishBinding`) pins the client to
`sourceComponent == "party-account"` — it can never forge another component's
events.

## Data model (design › §2)

Aurora DSQL tables (migrations in `migrations/`, one DDL statement per file):
`party_customer`, `party_role`, `party_account` (all keyed
`UNIQUE(system_of_record, external_id)` with `last_synced_at`),
`party_interaction`, `party_sync_run`; plus `outbox/0001..0002` —
`party_account_outbox`, derived statement-for-statement from py-common's
`OUTBOX_DDL`. Async indexes on every filter/sort field (jsonb `attributes`/
`counts` are never filtered on).

## Configuration (design › §11)

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | Foundation outputs | DSQL connection; user `admin` |
| `GALAXY_VP_POLICY_STORE_ID` | Identity output | Cedar policy store (API function only) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | Identity outputs | JWT verification (API function only) |
| `IDEMPOTENCY_TABLE_NAME` | Foundation output | shared idempotency table (API **and** consumer) |
| `GALAXY_HUB_PUBLISH_URL` | EventHub output | hub-boundary publish endpoint |
| `PARTY_SYSTEM_BASE_URL` | PartySimulator output | the source-of-truth base URL the sync pulls from (fixed — no SSRF; **swapping the simulator for a live system is a config change**, D10) |
| `GALAXY_M2M_CLIENT_ID` | ComponentIdentities output | the dedicated publisher client (consumed, not provisioned) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | Identity output | client-credentials token exchange |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

Secrets: `galaxy/dev/party-account/m2m-client-secret` (Secrets Manager only —
no secret values in config, logs or responses). The scheduled sweep **interval**
is a CDK parameter (`sweepInterval`), not an env var.

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv sync
uv run pytest -q                          # unit tests (no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

From the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). The contract suite (Schemathesis against
`contracts/openapi/party-account.yaml`), the security suite (real Cedar) and
the real-AWS integration suite (`GALAXY_RUN_CLOUD_TESTS=1`, run **after
deploy**) live under `tests/contract/`, `tests/security/` and
`tests/integration/` at the repo root.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3j, §5).
Demo notes: `docs/demo/add-party-account.md`.

## Forward obligation (threat-model T-13)

The contract is kept strictly TMF-conformant (Galaxy extensions marked) so it
doubles as the **future AgentCore Gateway MCP tool surface** for the
party/account agent (roadmap change 12). Until then: resolved references,
interaction content and sync-run records returned by these APIs are
**untrusted tool output** for any future agent — the change-12 agent must treat
them as such (prompt-injection safe, no side effects without the
`identity-access` permission model).

## Links

- Spec delta: [`specs/party-account`](../../openspec/changes/archive/2026-12-08-add-party-account/specs/party-account/spec.md)
- Design (LLD): [`design.md`](../../openspec/changes/archive/2026-12-08-add-party-account/design.md)
- API contract: [`contracts/openapi/party-account.yaml`](../../contracts/openapi/party-account.yaml)
- Event contract: [`contracts/asyncapi/party-account.yaml`](../../contracts/asyncapi/party-account.yaml)
- Simulator: [`simulators/party`](../../simulators/party/README.md)
- Runbook: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md)
- Demo: [`docs/demo/add-party-account.md`](../../docs/demo/add-party-account.md)