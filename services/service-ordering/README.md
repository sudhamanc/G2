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

Change `scope-order-reads-to-assigned-customers` makes every service-order read
**policy-decided, fail-closed and customer-scoped**: reads resolve the caller
through `readServiceOrderData` and scope service orders by the **originating
product order's current customer references at read time** — see
[Order-read authorization and customer scoping](#order-read-authorization-and-customer-scoping-scope-order-reads-to-assigned-customers).

Contracts: [`contracts/openapi/service-ordering.yaml`](../../contracts/openapi/service-ordering.yaml)
1.1.0 (the API — 1.1.0 adds `403`/`503` TMF `Error` responses and the
policy/scoping rules to the four read operations only) and
[`contracts/asyncapi/service-ordering.yaml`](../../contracts/asyncapi/service-ordering.yaml)
1.0.0 (the five event types — unchanged). Spec delta:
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
audit, policy service unavailable → 503); reads require `readServiceOrderData`
(fail closed, customer-scoped for `customerProjectManager`/`programManager`
callers — see
[Order-read authorization and customer scoping](#order-read-authorization-and-customer-scoping-scope-order-reads-to-assigned-customers)).

| Operation | Method + path | `Idempotency-Key` | AuthZ | Notes |
|---|---|---|---|---|
| `listServiceOrder` | `GET /serviceOrder` | — | `readServiceOrderData` on `ServiceOrderCollection` (fail closed) | `offset`/`limit`, `fields=` allow-list, filters `state` + `productOrderId`; scoped totals — see below |
| `getServiceOrder` | `GET /serviceOrder/{id}` | — | `readServiceOrderData`: `ServiceOrderCollection` gate + `ServiceOrder` record (fail closed) | unknown id → 404 |
| `updateServiceOrder` | `PATCH /serviceOrder/{id}` | optional | `manageServiceOrder` | `application/merge-patch+json`, closed patchable allowlist `{description, category, priority, requestedStartDate, requestedCompletionDate, relatedParty}`; only in `acknowledged`/`inProgress` (else 409) |
| `reportFulfillmentStatus` | `POST /serviceOrder/{id}/fulfillmentStatusReport` | **required** | `manageServiceOrder` | **Galaxy extension** — the status-report seam (below) |
| `holdServiceOrder` | `POST /serviceOrder/{id}/hold` | optional | `manageServiceOrder` | **Galaxy extension** — hold only from `inProgress` |
| `unholdServiceOrder` | `POST /serviceOrder/{id}/unhold` | optional | `manageServiceOrder` | **Galaxy extension** |
| `runDecomposition` | `POST /decomposition` | **required** | `manageServiceOrder` | **Galaxy extension** — the sync entry; closed payload `{productOrderId}`; `201` + `Location` (create) / `200` (revision); 409 when the order is in a cancellation/final state **or is an umbrella order / umbrella revision** (`add-project-hierarchy-model` — no run recorded) |
| `getDecomposition` | `GET /decomposition/{productOrderId}` | — | `readServiceOrderData`: `ServiceOrderCollection` gate + `ServiceOrderDecomposition` record (fail closed) | **Galaxy extension** — the durable run record / failure report |
| `createCancelServiceOrder` | `POST /cancelServiceOrder` | **required** | `manageServiceOrder` | TMF641 v4.2 published resource shape; required field `serviceOrder`; `201` + `Location` + `X-ServiceOrderState` |
| `getCancelServiceOrder` | `GET /cancelServiceOrder/{id}` | — | `readServiceOrderData`: `ServiceOrderCollection` gate + parent `ServiceOrder` record (fail closed) | includes the `pastPonrReport` (PONR-blocked cancellations) |

There is deliberately **no `POST /serviceOrder`** — decomposition is the only
creation path. Every `productOrderId` boundary (command body, run path,
collection filter, async `orderid` extension) is UUID-validated before any
outbound call or storage (TM-SO-02).

## Order-read authorization and customer scoping (scope-order-reads-to-assigned-customers)

Every service-order read is decided by Amazon Verified Permissions and fails
closed. The Cedar schema and statements live in `infra/lib/identity-stack.ts`
(ADR-0050): the action `readServiceOrderData` applies to the resource types
`ServiceOrderCollection`, `ServiceOrder` and `ServiceOrderDecomposition`; the
additive permits `orderReadUnrestricted` (unrestricted users),
`orderReadScopedCollections` (scoped collection gate),
`orderReadScopedServiceOrderRecord` (scoped record decision) and
`orderReadClient` (M2M `Client` principals) grant the rules below — the
unchanged `GALAXY_AUTH_AUDIENCE` lists are the registered-system boundary. No
existing permit is changed.

**Decision flow (the same rule as product-ordering).**

1. Validate first: paging bounds, `state`, `fields=` and the path/query
   `productOrderId` — a malformed `productOrderId` is `400 InvalidInput` and
   a malformed path id is `404 NotFound`, both with **0 policy calls** and no
   SQL.
2. Collection **gate**: `authorize(action="readServiceOrderData",
   resource="ServiceOrderCollection")` before any load. Deny → `403`;
   unavailable → `503`.
3. Collection reads: a customer-scoped caller's count and page share the
   scoped predicate `EXISTS (SELECT 1 FROM product_order_customer c WHERE
   c.product_order_id::text = service_order.product_order_id AND c.customer_key
   = ANY(%s))` (with `state` and `productOrderId` conditions combined), so
   `X-Total-Count`, `X-Result-Count` and the `state` filter count only visible
   orders. An empty scope returns `200` with 0 items and totals 0 (no
   count/page query) when no filter is present. Unrestricted callers keep the
   existing query.
4. Single and sub-resource reads: load the target (unknown → `404`), then the
   **record** decision `authorize(action="readServiceOrderData", resource=…,
   resource_id=…, targetCustomers=<the product order's current keys>)` —
   `ServiceOrder` for `getServiceOrder` (`resource_id` = service order id) and
   `getCancelServiceOrder` (its parent service order id), and
   `ServiceOrderDecomposition` for `getDecomposition` (`resource_id` = the path
   product order id). Deny (out-of-scope customer, or the product order has no
   customer reference) → `403` with no data and no count headers; unavailable
   → `503`. Loaded rows are discarded on a deny.

**Scope source — the originating product order at read time.** A service order
belongs to the customer of the product order it was decomposed from, taken
from that product order's **current** customer references at read time. Those
references are read from the `product_order_customer` projection (owned and
written only by `product-ordering` — accept sync+async, `PATCH relatedParty`,
migrations `0037`–`0040`; ADR-0049) through a **read-only join**:
`service-ordering` never writes `product_order_customer` and never reads
`product_order` or `order_payload`. The service order's own
`order_payload.relatedParty` snapshot copied at decomposition is data only, not
scope: a `PATCH /productOrder/{id}` of `relatedParty` moves the product order
and its service orders on the next request, while a `PATCH /serviceOrder/{id}`
of `relatedParty` does not change scope. No event is published for a scope
change and there is no staleness window. A schema change to
`product_order_customer` is a shared-contract change.

**Who is customer-scoped.** A user caller holding `customerProjectManager` or
`programManager` and **none** of `admin`, `orderOperations`,
`integrationEngineer`, `internalReadOnly`. A program manager's scope is its own
customer assignments unioned with the customers of the project managers it
supervises (`galaxy_common.directory.customer_scope`). Unrestricted: those four
roles (a mixed role such as `customerProjectManager` + `orderOperations` is
unrestricted), users holding neither scoped role, and M2M `Client` principals.
Assignments and supervision are read at decision time: an assignment change
takes effect on the next request; a role change needs a fresh token.

**`productOrderId` filter.** For a customer-scoped caller the named product
order's current keys are resolved from the projection first: if the product
order is unknown or shares no assigned customer, the request is refused with
`403 Forbidden` — the identical body and status for both cases, with no orders
and no `X-Total-Count`/`X-Result-Count`, so existence is not disclosed (an
empty scope fails this check too; a `request.denied` audit row is written). An
in-scope filter returns the page. Unrestricted callers keep the unchanged
behaviour (an unknown `productOrderId` yields an empty `200` page).

**Refusal model.** `403 Forbidden` (`{"code":"403","reason":"Forbidden",
"status":"403"}`) is a policy deny (collection gate, record decision, or the
`productOrderId` filter refusal) and writes one `identity_audit_entry` row
(`request.denied`, outcome `denied`, target `ServiceOrderCollection` /
`ServiceOrder:<id>` / `ServiceOrderDecomposition:<id>`, actor subject,
correlation id); `503 PolicyServiceUnavailable` is a failed decision context
(Verified Permissions timeout/throttling/error after 3 s with no retry, or the
identity-directory read failing inside `authorize()`) and writes
`request.unavailable` / `failed`; a handler-side scope-lookup failure also
returns `503 PolicyServiceUnavailable` with no audit row; an order-store DSQL
failure is `503 ServiceUnavailable`; a deny/503 audit-write failure is the
contained generic `500` (`InternalServerError`, no detail) while the request
stays denied. Every refusal carries only TMF `Error` keys — no service-order
data, items, customer references or external ids — no
`X-Total-Count`/`X-Result-Count` header, and an echoed `X-Correlation-Id`.
Success reads write no audit row.

Contract: `contracts/openapi/service-ordering.yaml` 1.1.0 (the four read
operations add `403`/`503` and the policy/scoping rules; AsyncAPI 1.0.0
unchanged). Runbook:
[`docs/runbooks/scope-order-reads-to-assigned-customers.md`](../../docs/runbooks/scope-order-reads-to-assigned-customers.md).
Demo:
[`docs/demo/scope-order-reads-to-assigned-customers.md`](../../docs/demo/scope-order-reads-to-assigned-customers.md).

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
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | API only | JWT verification; audience = the PKCE web client + the service-ordering M2M client + the orchestration M2M client (unchanged) |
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

`scope-order-reads-to-assigned-customers` adds no environment variable, IAM
grant, audience entry, secret or migration: read decisions use the existing
`GALAXY_VP_POLICY_STORE_ID` and the existing `verifiedpermissions:IsAuthorized`
grant on the policy-store ARN, and the reads join the product-ordering-owned
`product_order_customer` table read-only through the existing shared-cluster
DSQL grants.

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
`scope-order-reads-to-assigned-customers` read-scoping suite is
`tests/test_order_read_scoping.py` (the scoped repository goldens are in
`tests/test_repository.py`). The integration suite seeds catalog data through
the catalog APIs, points the CPQ simulator's template at it (data only), and
tears its seeded service orders down — see the file header for the full setup
contract.