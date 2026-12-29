# `services/service-ordering` — the service-ordering component (TMF641)

The Galaxy TMF641 service-ordering edge (change `add-service-ordering`, change
5 of the order-walking-skeleton initiative): accepted product orders (TMF622,
delivered product-ordering) become TMF641 `ServiceOrder` resources by
evaluating the service catalog's decomposition rules — over **two entries
(sync REST command + the hub-delivered `ProductOrderCreateEvent`) sharing one
idempotent handler** keyed on the product order id — and every later lifecycle
change (progression, hold, revision, cancellation) flows through this
component with PONR-aware reporting.

Decomposition is rule-driven and per-site: for each product order item the
single `active` decomposition rule version of the cited product specification
version is evaluated (via the delivered service-catalog
`POST /decompositionEvaluation` seam); per-site targets expand one result per
site, per-item targets produce exactly one. Every service order item records
its source product order item id, the rule version used, the mapped
characteristics and its site — full traceability, deterministic by
construction. Failures are honest: a missing rule, a condition that matches
nothing or a non-fulfillable target fails the **whole order** with a
TMF-shaped error naming the item, stores no partial service orders, records a
durable failure report and publishes exactly one `DecompositionFailedEvent`.

Change `add-project-hierarchy-model` **excludes umbrella orders and their
revisions from decomposition** — an umbrella order is planning scope fulfilled
only through its child orders, so no service order, decomposition run, failure
report or event is produced for one (see
[Umbrella exclusion](#umbrella-exclusion-add-project-hierarchy-model)).

Contracts: [`contracts/openapi/service-ordering.yaml`](../../contracts/openapi/service-ordering.yaml)
(the API) and [`contracts/asyncapi/service-ordering.yaml`](../../contracts/asyncapi/service-ordering.yaml)
(the five event types). Spec delta:
[`openspec/changes/archive/2026-12-08-add-service-ordering/specs/service-ordering/spec.md`](../../openspec/changes/archive/2026-12-08-add-service-ordering/specs/service-ordering/spec.md)
and
[`openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/service-ordering/spec.md`](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/service-ordering/spec.md).
Design: [`openspec/changes/archive/2026-12-08-add-service-ordering/design.md`](../../openspec/changes/archive/2026-12-08-add-service-ordering/design.md)
and [`openspec/changes/archive/2026-12-29-add-project-hierarchy-model/design.md`](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/design.md).
Demo: [`docs/demo/add-service-ordering.md`](../../docs/demo/add-service-ordering.md)
and [`docs/demo/add-project-hierarchy-model.md`](../../docs/demo/add-project-hierarchy-model.md)
(the umbrella-exclusion leg).

## API surface — 10 operations (base path `/tmf-api/serviceOrderingManagement/v5`)

All operations follow TMF630 conventions (`id`/`href`/`@type`, TMF `Error`
bodies, paging with `X-Total-Count`/`X-Result-Count` on collections). Commands
require the `manageServiceOrder` Cedar action (fail closed: deny → 403 +
audit, policy service unavailable → 503); reads are auth-only.

| Operation | Method + path | `Idempotency-Key` | Notes |
|---|---|---|---|
| `listServiceOrder` | `GET /serviceOrder` | — | `offset`/`limit`, `fields=` allow-list, filters `state` + `productOrderId` |
| `getServiceOrder` | `GET /serviceOrder/{id}` | — | unknown id → 404 |
| `updateServiceOrder` | `PATCH /serviceOrder/{id}` | optional | `application/merge-patch+json`, closed patchable allowlist `{description, category, priority, requestedStartDate, requestedCompletionDate, relatedParty}`; only in `acknowledged`/`inProgress` (else 409) |
| `reportFulfillmentStatus` | `POST /serviceOrder/{id}/fulfillmentStatusReport` | **required** | **Galaxy extension** — the status-report seam (below) |
| `holdServiceOrder` | `POST /serviceOrder/{id}/hold` | optional | **Galaxy extension** — hold only from `inProgress` |
| `unholdServiceOrder` | `POST /serviceOrder/{id}/unhold` | optional | **Galaxy extension** |
| `runDecomposition` | `POST /decomposition` | **required** | **Galaxy extension** — the sync entry; closed payload `{productOrderId}`; `201` + `Location` (create) / `200` (revision); 409 when the order is in a cancellation/final state **or is an umbrella order / umbrella revision** (`add-project-hierarchy-model` — no run recorded) |
| `getDecomposition` | `GET /decomposition/{productOrderId}` | — | **Galaxy extension** — the durable run record / failure report |
| `createCancelServiceOrder` | `POST /cancelServiceOrder` | **required** | TMF641 v4.2 published resource shape; required field `serviceOrder`; `201` + `Location` + `X-ServiceOrderState` |
| `getCancelServiceOrder` | `GET /cancelServiceOrder/{id}` | — | includes the `pastPonrReport` (PONR-blocked cancellations) |

There is deliberately **no `POST /serviceOrder`** — decomposition is the only
creation path. Every `productOrderId` boundary (command body, run path,
collection filter, async `orderid` extension) is UUID-validated before any
outbound call or storage (TM-SO-02).

## Events (produced) and consumed triggers

Five produced types, all CloudEvents 1.0 envelopes written through the
transactional outbox (`service_ordering_outbox`, same DSQL transaction as the
state change) and published after commit through the hub boundary:

| Type | `subject` | `data.event` |
|---|---|---|
| `galaxy.service-ordering.ServiceOrderCreateEvent` | service order id | the full created `ServiceOrder` |
| `galaxy.service-ordering.ServiceOrderStateChangeEvent` | service order id | `{serviceOrder: {id, state}}` |
| `galaxy.service-ordering.CancelServiceOrderCreateEvent` | service order id | `{cancelServiceOrder: {id, state, serviceOrder: {id}, creationDate}}` |
| `galaxy.service-ordering.CancelServiceOrderStateChangeEvent` | service order id | `{cancelServiceOrder: {id, state, serviceOrder: {id}}}` |
| `galaxy.service-ordering.DecompositionFailedEvent` | **product order id** (no service order exists — m-0326) | `{decompositionFailed: {productOrderId, productOrderItemId, reasonCode, reason, productSpecificationVersionId, failedAt}}` |

Envelope invariants: `source = urn:galaxy:service-ordering`; **all five carry
the `orderid` (= the root product order id) and `correlationid` extensions**;
`data.eventId` == envelope `id` (consumers dedupe on it); exactly one event
per committed state change, zero for rejected transitions.

Consumed (via the hub delivery queue, listener query `component=product-ordering`):
`ProductOrderCreateEvent` (acceptance **and revisions** — the event is a
trigger, not a data source; the handler reads current state from
product-ordering REST), `CancelProductOrderCreateEvent` (cancellation
propagation). The two product-order state-change events are deduped and
logged, no behavior. The create event now carries the order's
`orderClassification` (`add-project-hierarchy-model`) — the consumer reads it
to apply the umbrella exclusion below.

## Umbrella exclusion (add-project-hierarchy-model)

**Umbrella orders and their revisions are not decomposed** — an umbrella order
is planning scope; its items are fulfilled only through its child orders
(product-ordering › Umbrella orders are fulfilled only through their child
orders). The exclusion is event-as-trigger (ADR-0015):

- **Async path:** the decomposition consumer reads the order's
  `orderClassification` from the `ProductOrderCreateEvent` and **skips**
  `umbrella` and `umbrellaRevision` — no service order, no decomposition run,
  no failure report, no decomposition or failure event.
- **Sync path:** `POST /decomposition` refuses an umbrella with a TMF-shaped
  **409** naming the reason and records no run.
- **Child orders and transactional orders keep the delivered decomposition
  chain** — service orders + `ServiceOrderCreateEvent` per order, unchanged.

Because orchestration builds plans from service orders only, an umbrella order
produces no orchestration plan — no orchestration change was needed.

Spec delta:
[`openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/service-ordering/spec.md`](../../openspec/changes/archive/2026-12-29-add-project-hierarchy-model/specs/service-ordering/spec.md);
unit tests: `tests/test_decomposition_exclusion.py`.

## Dual-entry idempotency model

Two guards converge on exactly one decomposition per product order:

1. **`decomposition_run` `UNIQUE(product_order_id)`** — the cross-entry,
   cross-principal guard, written in the same DSQL transaction as the result.
   A duplicate trigger on either entry (redelivered event, retried or
   concurrent sync call) resolves to the original run and returns its result —
   no second set of service orders, no second event. Concurrent triggers: one
   INSERT wins; the loser loads the winner's run. Success and business failure
   are committed results; **transient** failures (503 dependency/policy/OCC)
   write nothing, so the trigger can be retried.
2. **The principal-scoped `Idempotency-Key` gateway** (Powertools, shared
   `galaxy-idempotency` table) on the sync entry — covers the same caller
   retrying the same key; failed commands do not consume their key.

The async entry skips the gateway (no caller principal on the channel) and
dedupes on `eventId` via the shared `galaxy-event-dedupe` table
(`service-ordering#<eventId>`, 7-day TTL; the claim is released on transient
failure so a post-fix redrive reprocesses).

## The status-report seam (change 6)

`POST /serviceOrder/{id}/fulfillmentStatusReport` is the internal REST command
by which fulfillment drives state progression (`signal` → state mapping in
`domain.py`), reports per-item PONR facts (`items[].pastPONR`, monotonic,
stored on the item, never a state change by themselves) and confirms
cancellations (`cancellationConfirmed` → `cancelled` + the cancellation record
`done`). Today the test harness delivers reports; **change 6's plan coordinator
will call the same endpoint** — the seam is the endpoint, not the caller. Two
operational notes for that day:

- **Re-report after a hold release:** any state-changing report delivered
  while a service order is `held` is rejected 409 (the hold freezes reports,
  not cancellation). The coordinator must re-report after unhold.
- **The cancellation-confirmation loop back to product-ordering is change
  6's roll-up:** service-ordering deliberately does not call
  product-ordering's command API in this change; a product order cancelled
  mid-flight stays `pendingCancellation` until the coordinator confirms on
  product-ordering's own report path.

PONR is **reported, never decided** here: the fact is stored and reported
(`pastPonrReport` on blocked cancellations, revision outcomes `updated` /
`reported`), the decision belongs to orchestration (change 6).

## Forward obligations (from the threat model)

- **T-13 (future agent tool surface).** This component's OpenAPI contract is
  the future service-ordering agent's MCP tool surface via AgentCore Gateway.
  Order, event and failure-report payloads returned by these operations are
  **untrusted tool output** for that agent (prompt-injection safe); any agent
  write must traverse this same Cedar-gated API — never direct database
  access. The contract is kept strictly TMF641/TMF630-conformant (Galaxy
  extensions marked) so it doubles as the tool schema without rework.
- **AR-1 (async channel authorization boundary).** The async entry's
  authorization boundary is the **bus registration**: the delivery queue
  accepts `SendMessage` only from EventBridge via the hub's bus rule
  (scoped queue policy + SSL-only), and messages carry no caller token. When
  change 6/7 widens who can publish product-ordering events or creates new bus
  rules — or any external principal gains account credentials — the async
  channel must either carry caller identity or the queue policy must pin the
  specific rule ARN.

## Configuration (environment variables, design §10)

Set by the `Galaxy-dev-ServiceOrdering` stack; no SSM parameters, no secret
values in config.

| Variable | Set on | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | API + consumer | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | API only | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | API only | JWT verification; audience = PKCE web client + the service-ordering M2M client id |
| `IDEMPOTENCY_TABLE_NAME` | API only | shared idempotency table |
| `GALAXY_DEDUPE_TABLE` | consumer only | shared `galaxy-event-dedupe` table |
| `GALAXY_HUB_PUBLISH_URL` | API + consumer | hub-boundary publish endpoint |
| `GALAXY_PRODUCT_ORDERING_API_URL` | API + consumer | product-order read base URL (fixed — no SSRF) |
| `GALAXY_SERVICE_CATALOG_API_URL` | API + consumer | service-catalog read/evaluation base URL (fixed — no SSRF) |
| `GALAXY_M2M_CLIENT_ID` | API + consumer | the dedicated client (one client, three audiences: hub, ProductOrdering, ServiceCatalog) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | API + consumer | client-credentials token exchange |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

**Secrets (by name only):** `galaxy/dev/service-ordering/m2m-client-secret`
(Secrets Manager; provisioned by the `Galaxy-dev-ComponentIdentities` registry,
read at run time by `m2m.py`, token cached 55 min; never logged, cached or
returned).

## Module layout (design §5)

```text
src/service_ordering/
  config.py                   env-var configuration (typed, fail-fast)
  deps.py                     injectable deps (connection provider, VP client,
                              secrets, publisher, clients, dedupe table)
  router.py                   path dispatch → per-route tmf_handlers
  decomposition.py            the shared idempotent decomposition module
  orders.py                   list/get/patch handlers + resource mapping
  reports.py                  status-report, hold, unhold handlers
  cancellation.py             cancel + get handlers
  domain.py                   state machine, signal mapping, diff rules (pure)
  repository.py               parameterized SQL work functions
  events.py                   EventSpec construction + publish ordering
  product_order_client.py     product-order reads (timeouts, 503 mapping)
  service_catalog_client.py   evaluation + spec reads (cache, 503 mapping)
  m2m.py                      the dedicated M2M token provider
  consumer.py                 the SQS event-source entry
migrations/                   five tables + seven async indexes
outbox/                       service_ordering_outbox + async index
tests/                        unit tests (no AWS)
```

## Build entry points

- `service_ordering.router.handler` — the API Lambda (HTTP API proxy).
- `service_ordering.consumer.handler` — the consumer Lambda (SQS ESM,
  `ReportBatchItemFailures`, batch 10).

## Run and test locally

```bash
uv sync
uv run ruff check services/service-ordering
uv run ruff format --check services/service-ordering
uv run mypy --strict services/service-ordering/src/service_ordering
uv run pytest services/service-ordering/tests -q          # unit suite (no AWS)

# contract + security suites (repo root)
uv run --with schemathesis pytest tests/contract/test_service_ordering_contract.py -q
uv run pytest tests/security -q

# real-AWS integration suite (after deploy; GALAXY_RUN_CLOUD_TESTS=1)
uv run pytest tests/integration/test_service_ordering_dev.py -q
```

The unit suite runs entirely against fakes (no AWS, no network). The
integration suite seeds catalog data through the catalog APIs, points the CPQ
simulator's template at it (data only), and tears its seeded service orders
down — see the file header for the full setup contract.