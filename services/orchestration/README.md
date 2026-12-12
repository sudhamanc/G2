# orchestration

The catalog-driven orchestration component (change `add-orchestration`).

Turns catalog data into running fulfillment:

- **Plans** — decomposition + fulfillment patterns build an orchestration
  plan (stored in Aurora DSQL); one plan per service order, keyed on the
  service order id, built by one shared idempotent module (sync REST
  trigger and the coordinator's async entry share one result).
- **Plan items** — each item runs as its own **Lambda Durable Functions**
  execution (the repo's first durable function, ADR-0020): steps call
  external systems through the integration hub, waits use callbacks with a
  polling fallback, a one-year rollover guard restarts long waits as
  generation `g+1`, and failures land in **fallout** with human actions
  (retry / skip / compensate / cancel).
- **Coordinator** — a plain, event-driven Lambda (no order-level execution,
  so orders can stay open past 12 months) that starts newly eligible items,
  rolls order state up from committed rows and sends upstream reports.
- **Reads** — TMF701-surface projections (`processFlow` with the embedded
  `job[]` graph, `job`, `falloutTask`, `orderStatus`) served from the plan
  tables and event-fed roll-ups, never by querying durable executions.

## Layout

| Path | Role |
|---|---|
| `src/orchestration/router.py` | HTTP API entry — 14 operations, JWT + Cedar gates |
| `src/orchestration/reads.py` / `commands.py` | read surface / command handlers |
| `src/orchestration/plan_builder.py` | shared idempotent plan building (D1) |
| `src/orchestration/coordinator.py` | SQS ESM coordinator (envelope validation, TM-ORCH-04) |
| `src/orchestration/item_execution.py` | the plan-item durable execution (ADR-0020) |
| `src/orchestration/sweeper.py` | jeopardy reconciliation + unconfirmed-start re-invoke |
| `src/orchestration/domain.py` | pure state machines, roll-up, rule tables |
| `src/orchestration/repository.py` | parameterized SQL work functions (OCC-retried) |
| `src/orchestration/events.py` | the seven `galaxy.orchestration.*` events + outbox |
| `src/orchestration/hub_client.py` / `upstream_client.py` / `catalog_client.py` / `m2m.py` | client seams |
| `src/orchestration/config.py` / `deps.py` | env configuration / DI seams |
| `migrations/` | DSQL migrations (task 2.1) |
| `outbox/` | `orchestration_outbox` DDL derived from py-common's `OUTBOX_DDL` (task 2.2) |
| `tests/` | unit tests; `tests/workflows/` for the durable local runner |

## Contracts

- REST: `contracts/openapi/orchestration.yaml` (TMF701 v4 reads + Galaxy
  extension commands under `/tmf-api/processFlowManagement/v4`).
- Events: `contracts/asyncapi/orchestration.yaml` (seven produced, five
  consumed; envelope = platform `CloudEventsEnvelope`).

## Local checks

```bash
uv sync
uv run ruff check services/orchestration
uv run ruff format --check services/orchestration
uv run mypy --strict services/orchestration
uv run pytest services/orchestration/tests -q
```

The full operational README (API surface, state machines, env vars, runbook
links) is written by the docs stage (task 9.1).