# `services/service-ordering` — the service-ordering component (TMF641)

> **Stub (task 1.2 scaffolding).** The full README (the 10-operation API
> surface, env vars, the five events, the dual-entry idempotency model, the
> change-6 seams and the T-13/AR-1 forward obligations) is written by the docs
> stage (task 9.1). This stub records the module layout and the build entry
> points only.

The Galaxy TMF641 service-ordering edge (change `add-service-ordering`, change
5 of the order-walking-skeleton initiative): accepted product orders (TMF622,
delivered product-ordering) become TMF641 `ServiceOrder` resources by
evaluating the service catalog's decomposition rules — over **two entries
(sync REST command + the hub-delivered `ProductOrderCreateEvent`) sharing one
idempotent handler** keyed on the product order id — and every later lifecycle
change (progression, hold, revision, cancellation) flows through this
component with PONR-aware reporting.

Contracts: [`contracts/openapi/service-ordering.yaml`](../../contracts/openapi/service-ordering.yaml)
(the API) and [`contracts/asyncapi/service-ordering.yaml`](../../contracts/asyncapi/service-ordering.yaml)
(the five event types). Spec delta:
[`openspec/changes/add-service-ordering/specs/service-ordering/spec.md`](../../openspec/changes/add-service-ordering/specs/service-ordering/spec.md).
Design: [`openspec/changes/add-service-ordering/design.md`](../../openspec/changes/add-service-ordering/design.md).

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
migrations/                   five tables + seven async indexes (task 2.1)
outbox/                       service_ordering_outbox + async index (task 2.2)
tests/                        unit tests (no AWS)
```

## Build entry points

- `service_ordering.router.handler` — the API Lambda (HTTP API proxy).
- `service_ordering.consumer.handler` — the consumer Lambda (SQS ESM).

## Checks

```bash
uv run ruff check services/service-ordering
uv run ruff format --check services/service-ordering
uv run mypy --strict services/service-ordering/src/service_ordering
uv run pytest services/service-ordering/tests -q
```