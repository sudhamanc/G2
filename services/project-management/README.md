# `services/project-management` — the project-management component (customer-project core)

The Galaxy **customer-project core** (change `add-project-management-core`,
roadmap change 6 of the full-platform roadmap): a TMF630-conformant
**`customerProject`** resource — a Galaxy-custom resource grouping a
customer's orders, sites, milestones, RAID items and tasks — fed
**automatically by product-ordering events**. An accepted order (TMF622)
creates or joins the customer's project, registers the order's sites from its
`place[]` and derives a milestone from its requested completion date; order
state changes move the per-site roll-up and the milestone; the PM raises risks
and tasks against a project or a site; every read and write is scoped to the
caller's assigned customers through the platform policy service. The five
`galaxy.project-management.*` events are the live-update feed the Project
Portal (roadmap #20–23) builds on.

This component is **two plain event-driven Lambdas** (an API router and an SQS
event-source consumer) plus the shared event-hub outbox sweeper — no durable
executions, no callbacks, no scheduled sweep of its own (design D11). It
**references but does not own** customer data (party-account), order data
(product-ordering) and the PM-to-customer assignments (identity-access).

Contracts: [`contracts/openapi/project-management.yaml`](../../contracts/openapi/project-management.yaml)
(the API) and [`contracts/asyncapi/project-management.yaml`](../../contracts/asyncapi/project-management.yaml)
(the five events + the consumed channels). Spec delta:
[`openspec/changes/add-project-management-core/specs/project-management/spec.md`](../../openspec/changes/add-project-management-core/specs/project-management/spec.md).
Design: [`openspec/changes/add-project-management-core/design.md`](../../openspec/changes/add-project-management-core/design.md).

## Resources — the 16-operation API surface

Five resources under `/tmf-api/projectManagement/v5`, dispatched by the single
Lambda entry point `project_management.router.handler` (an unknown route gets
a TMF-shaped 404). **`customerProject` is a Galaxy-custom TMF630 resource**
(design D1 — there is no published TMF schema for a customer project; TMF701
process-flow and TMF697 work-order shapes are referenced for the task view,
but the resource follows the TMF630 conventions).

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listCustomerProject` | `GET /customerProject` (`offset`/`limit`, `fields=`, filters `customerExternalId`/`state`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getCustomerProject` | `GET /customerProject/{id}` | n/a (read) | `readProjectData` per item |
| `createCustomerProject` | `POST /customerProject` (manual source; closed payload `{customerExternalId, name, description}`) | **required** | `manageProjectData` |
| `patchCustomerProject` | `PATCH /customerProject/{id}` (merge-patch; patchable `name`/`description`/`state`) | **required** | `manageProjectData` |
| `listProjectSite` | `GET /projectSite` (filter `customerProjectId`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getProjectSite` | `GET /projectSite/{id}` | n/a (read) | `readProjectData` per item |
| `listMilestone` | `GET /milestone` (filters `customerProjectId`/`state`/`jeopardy`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getMilestone` | `GET /milestone/{id}` | n/a (read) | `readProjectData` per item |
| `listRaItem` | `GET /raItem` (filters `customerProjectId`/`raType`/`status`/`siteId`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getRaItem` | `GET /raItem/{id}` | n/a (read) | `readProjectData` per item |
| `createRaItem` | `POST /raItem` (closed payload; `raType` ∈ `risk`/`assumption`/`issue`/`dependency`) | **required** | `manageProjectData` |
| `patchRaItem` | `PATCH /raItem/{id}` (merge-patch; patchable `title`/`description`/`owner`/`dueDate`/`status`) | **required** | `manageProjectData` |
| `listProjectTask` | `GET /projectTask` (filters `customerProjectId`/`status`/`siteId`/`owner`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getProjectTask` | `GET /projectTask/{id}` | n/a (read) | `readProjectData` per item |
| `createProjectTask` | `POST /projectTask` (closed payload) | **required** | `manageProjectData` |
| `patchProjectTask` | `PATCH /projectTask/{id}` (merge-patch; patchable `title`/`description`/`owner`/`dueDate`/`status`) | **required** | `manageProjectData` |

**The #7 boundary is hard:** this API exposes **no appointment (TMF646)
resource and no exportable-report resource** — exactly the 16 contracted
operations, nothing "for later". Appointments and exportable status reports
are roadmap #7 (`add-project-reporting-and-appointments`).

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection against a per-resource allow-list (unknown attribute → 400),
`application/merge-patch+json`, the TMF `Error` schema on every failure, and
`X-Correlation-Id` (a substitution rule — a malformed value is replaced, never
rejected). The six command payloads are **closed**
(`additionalProperties: false` — an unknown or non-patchable key
(`id`/`customerExternalId`/`externalId`/`source`) is rejected with a TMF 400
naming it). Commands require `Idempotency-Key` (missing → 400
`MissingIdempotencyKey`; a replay returns the original status + body; a failed
command does not consume its key).

Resource states: `customerProject` `active | closed`; `milestone`
`pending | achieved` (plus a `jeopardy` flag + reason); `raItem`
`open → inProgress → closed`; `projectTask` `open → inProgress → completed` —
the terminal statuses reject any further transition with a TMF `409`
(`StateConflict`, resource unchanged). Every RAID/task transition appends a
server-side `{from, to, at, by}` entry to the row's `transitions` log — the
actor is built from the authenticated principal, never accepted from the
payload.

## PM scoping (design › §5)

Reads and writes go through the delivered `galaxy_common.policy.authorize`
helper unchanged — project-management holds **no** assignment state; the
caller's `identity_customer_assignment` rows are read at decision time and
passed as `assignedCustomers` (the delivered ICA-09 pattern). Two new Cedar
actions: `readProjectData` and `manageProjectData`.

- **Collection reads**: one collection decision (`resource=ProjectCollection`),
  then a **row-filter** — a PM sees only assigned customers' rows; sub-resource
  collections inherit the scoping through their project's join. Filtering by an
  **unassigned** customer → 403.
- **Direct items** (`get*` and the writes): a **per-item** decision
  (`resource=ProjectRecord`, `target_customer=<the item's customer>`) — an
  unassigned PM gets a TMF `403` with **no item data**.
- **Writes** require `manageProjectData` (PM and order-operations roles,
  scoped to assigned customers). Admins pass via the delivered
  `adminFullAccess` blanket permit.
- **Fail closed:** a Cedar deny → 403 + `denied` audit entry; an unavailable
  policy service → 503 `PolicyServiceUnavailable` + `failed` audit entry — no
  request proceeds without a decision.

## Event-fed projection (design › §3)

The consumer (`project_management.consumer.handler`) is an SQS event-source
entry (batch 10, `ReportBatchItemFailures`) over the hub-registered delivery
queue (listener query `component=product-ordering`). It is **plain
event-driven** — idempotency comes from event deduplication plus the
find-or-create / re-derive logic, not an idempotency gateway.

- **Events are triggers, not data sources** (ADR-0015 pattern). For every
  trigger the consumer reads the **current** order from product-ordering
  (`GET /productOrder/{id}`, dedicated M2M token, fixed `PRODUCT_ORDERING_BASE_URL`
  — no caller-supplied URL, no SSRF surface), so a stale, forged or
  out-of-order event cannot poison the projection.
- **Dedupe before any side effect:** every message is deduplicated on
  `detail.data.eventId` against the platform event-dedupe table
  `(consumer="project-management", eventId, TTL)` — redelivery, a sweeper
  republish and a DLQ redrive are effect-free.
- **`ensure_project(order_id)`** (acceptance / state change): resolve the
  order's `relatedParty` customer through **party-account**
  (`resolveReferenceByExternalId` — the authoritative registry; an
  unresolvable customer is transient → DLQ, never a phantom project, D12) →
  find-or-create the customer's single active `orderFeed` project (D2, partial
  unique index) → register the order's `place[]` sites deduplicated by
  `(project, site_code)` (D6) → link the order + one item row per item (state
  mirrors the order state until orchestration delivers item-level signals, D4)
  → derive the milestone (`due_date = requestedCompletionDate`, D7). Events are
  appended **only for new rows**.
- **`refresh_rollup(order_id)`** (state change / cancellation): update the
  order + item states, recompute each affected site's `rolledUpStatus`
  (cancelled items shown as cancelled and **excluded from the active roll-up**),
  re-evaluate each affected milestone (`achieved` when all its order's items
  are in a final successful state). `MilestoneStateChangeEvent` only when a
  milestone's state or jeopardy actually changed.
- **`apply_jeopardy(...)`** (forward seam): validate the pinned payload, set
  the item's jeopardy, **recompute the milestone's jeopardy from the projection
  rows** (any underlying item in jeopardy → milestone in jeopardy, reason names
  only the item id; all recovered/complete → clears) — never trust a raw
  signal.
- **Error classification (layered):** **permanent** failures (malformed
  envelope, unknown order) are logged + acked; **transient** failures
  (product-ordering / party-account 5xx/timeout, OCC exhaustion) raise → SQS
  redelivery → DLQ after 5 attempts. Feeding is asynchronous — it **never
  blocks or fails order acceptance**.
- **No Cedar call in the consumer** — the queue policy is the authorization
  boundary (the delivered AR-1 pattern).

## Events (design › §1; `contracts/asyncapi/project-management.yaml`)

Five event types, written through the transactional outbox (`project_outbox`,
the row committed in the **same DSQL transaction** as the change) and published
post-commit through the hub boundary with the component's dedicated M2M client
bound to `sourceComponent == "project-management"` (named-Client publish
binding — it can never forge another component's events):

| Event | Emitted by | When |
|---|---|---|
| `galaxy.project-management.CustomerProjectCreateEvent` | consumer | a new project is created (event-fed or manual) |
| `galaxy.project-management.CustomerProjectStateChangeEvent` | write handlers | a project patch changes `state` |
| `galaxy.project-management.MilestoneStateChangeEvent` | consumer | a milestone's state or jeopardy changed (raise / clear / achieved) |
| `galaxy.project-management.RaItemStateChangeEvent` | write handlers | a RAID item status transition |
| `galaxy.project-management.ProjectTaskStateChangeEvent` | write handlers | a task status transition |

Envelope invariants: `source = urn:galaxy:project-management`, `subject` = the
resource id, `correlationid` always (the acting request's correlation id, or on
the event-fed path the trigger event's), `orderid` where an order tie exists
(project created from / milestone derived from an order), `data.eventId` ==
envelope `id` (consumers dedupe on it). Publication is **at-least-once** — the
EventHub sweeper republishes anything unpublished past 60 s
(`GALAXY_OUTBOX_TABLES` includes `project_outbox`). A **rejected change
publishes nothing** (400/403/409 paths emit no event); a read emits nothing.
Publish failure is absorbed post-commit (recovered by the sweeper — not an API
error).

## Forward seams (delivered, inert until their producers/consumers land)

- **Jeopardy producer — orchestration (skeleton #6, `add-orchestration`):**
  the milestone-jeopardy trigger is an orchestration-owned event. The
  consumer-side payload is **pinned** in the AsyncAPI contract —
  `{orderId, orderItemId, jeopardy, reason, at}` — and the consumer branches on
  the **pinned payload, not the event name**, so the exact name/envelope is
  safely reconcilable when skeleton #6 lands without changing this component.
  Until then no such events exist and the consumer leg is **inert**; the test
  suite seeds the signal directly (the roll-up logic is delivered and
  unit-tested).
- **Project Portal (roadmap #20–23):** consumes the five events (the live
  AppSync-Events feed) and this contract as the generated-client source for
  `packages/api-clients`. No Portal screens ship here.
- **project-status agent (roadmap #13):** wraps this API as its MCP tool
  surface through AgentCore Gateway. The contract is kept strictly
  TMF630-conformant (the custom resource clearly marked) so it doubles as the
  tool surface without rework; until the agent lands, everything these APIs
  return is **untrusted tool output** for any future agent — prompt-injection
  safe, no side effects without the `identity-access` permission model.

## Data model (design › §2)

Aurora DSQL tables (migrations in `migrations/`, one DDL statement per file;
enums are `text` + CHECK; every filter/sort field is a typed column with a
`CREATE INDEX ASYNC`): `project_customer_project` (the partial unique index
`WHERE source='orderFeed' AND state='active'` enforces one active order-fed
project per customer, D2), `project_site` (unique `(customer_project_id,
site_code)` — the D6 dedup key), `project_order` (unique `order_id`),
`project_order_site`, `project_order_item`, `project_milestone` (unique
`order_project_id` — one milestone per order, D7), `project_ra_item`,
`project_task` (typed `status` CHECK columns; append-only `transitions` jsonb
log, D9); plus `outbox/0001..0002` — `project_outbox`, derived
statement-for-statement from py-common's `OUTBOX_DDL` (parity test). No new
platform tables: command idempotency uses the shared `galaxy-idempotency`
table; consumer dedupe uses the platform event-dedupe table.

## Configuration (design › §8)

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | Foundation outputs | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | Identity output | Cedar policy store (**API function only**) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | Identity outputs | JWT verification; audience = PKCE web client + the M2M client (**API function only**) |
| `IDEMPOTENCY_TABLE_NAME` | Foundation output | shared idempotency table (**API function only**) |
| `EVENT_DEDUPE_TABLE_NAME` | EventHub output | consumer event-dedupe table (**consumer function only**) |
| `GALAXY_HUB_PUBLISH_URL` | EventHub output | hub-boundary publish endpoint (API + consumer) |
| `PRODUCT_ORDERING_BASE_URL` | ProductOrdering output | the order-context read base URL (fixed — no SSRF; API + consumer) |
| `PARTY_ACCOUNT_BASE_URL` | PartyAccount `ApiEndpoint` output | the customer-reference resolution base URL for `resolveReferenceByExternalId` (fixed — no SSRF; **consumer only**) |
| `GALAXY_M2M_CLIENT_ID` | ComponentIdentities output | the dedicated publisher client (consumed, not provisioned; ADR-0004) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | Identity output | client-credentials token exchange |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

The consumer's env drops **only** the JWT/Cedar/idempotency vars
(`GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`,
`GALAXY_VP_POLICY_STORE_ID`, `IDEMPOTENCY_TABLE_NAME`). Secrets:
`galaxy/dev/project-management/m2m-client-secret` (Secrets Manager only — read
at run time by `m2m.py` from **both** functions with `GetSecretValue` scoped to
the secret path; no secret values in config, logs, responses or step results;
`assert_no_secrets` on every outbox envelope before the row write). Feature
flags: none.

## Run and test locally

From the repo root (installs every workspace member + the dev tooling):

```bash
uv sync --all-packages
```

From this directory:

```bash
uv run pytest -q                          # unit tests (no AWS: fakes + moto) — 239
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

From the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). The contract suite (Schemathesis against
`contracts/openapi/project-management.yaml`), the security suite (real Cedar)
and the real-AWS integration suite live at the repo root:

```bash
uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -q
uv run --with cedarpy pytest tests/security/test_project_management_security.py -q
# real-AWS integration (run AFTER deploy; needs the dev stack + credentials):
GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_project_management_dev.py -q
```

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3o, §5).
Demo notes: `docs/demo/add-project-management-core.md`.

## Links

- Spec delta: [`specs/project-management`](../../openspec/changes/add-project-management-core/specs/project-management/spec.md)
- Design (LLD): [`design.md`](../../openspec/changes/add-project-management-core/design.md)
- API contract: [`contracts/openapi/project-management.yaml`](../../contracts/openapi/project-management.yaml)
- Event contract: [`contracts/asyncapi/project-management.yaml`](../../contracts/asyncapi/project-management.yaml)
- Runbook: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md)
- Demo: [`docs/demo/add-project-management-core.md`](../../docs/demo/add-project-management-core.md)