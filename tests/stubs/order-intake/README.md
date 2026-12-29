# `tests/stubs/order-intake` — the order-intake stub receiver

A **minimal, deployable stand-in** for the product-ordering intake edge
(change `add-cpq-simulator`, HLD D6). The CPQ simulator's target is runtime
configuration; until `add-product-ordering` (change 4) delivers the real
endpoint, this stub gives the simulator a contract-conformant receiver so its
scenarios — idempotent duplicate, TMF 400 rejection, retry with the same key,
async channel — are observable end to end.

It implements the **published product-ordering baseline**
(`openspec/specs/product-ordering`) at demo scale: idempotent accept on
`Idempotency-Key` **and** `externalId`, TMF-shaped 400 validation, 201
`acknowledged`, plus the async-channel recorder.

> **Scope and retirement:** this is **test infrastructure, not a platform
> component** — no capability of its own. It deploys as the test-scoped
> `Galaxy-dev-OrderIntakeStub` stack and is **retired when change 4 lands**:
> change 9 repoints the simulator's `targetUrl` config at the real
> product-ordering endpoint (base-URL change only — the stub serves the same
> TMF630 paths), then the stack is destroyed (`docs/runbooks/deploy-dev.md`
> §5).

Contract: the stub serves the TMF622 v5 paths the simulator appends —
`POST /tmf-api/productOrderingManagement/v5/productOrder` and
`.../cancelProductOrder`. Design:
[`openspec/changes/archive/2026-12-06-add-cpq-simulator/design.md`](../../openspec/changes/archive/2026-12-06-add-cpq-simulator/design.md)
§2b, §5.3, §6c, §7.

## Endpoints

| Endpoint | Behaviour |
|---|---|
| `POST /tmf-api/productOrderingManagement/v5/productOrder` | sync intake — see below |
| `POST /tmf-api/productOrderingManagement/v5/cancelProductOrder` | `201` `CancelProductOrder` (`{productOrder: {id, @type: ProductOrderRef}, cancellationReason, state: acknowledged, creationDate}`); **accepts any order reference** — existence/state validation is the real product-ordering's behaviour (change 4); records to `CANCEL#` |
| SQS queue (async channel) | `StubRecorderFunction` (SQS event source) runs the **same** idempotent handler as the sync endpoint — one handler for both entries |

**Auth:** M2M Bearer only — RS256/JWKS-verified, audience = the CPQ
simulator's dedicated client id (`galaxy-dev-cpq-simulator-m2m`, provisioned
by `Galaxy-dev-ComponentIdentities`). Unauthenticated → 401.

### Sync intake

**Minimal validation → TMF 400 naming the offending item** (enough for the
`invalid-payload` scenario; the first failure wins):

1. `externalId` — a non-empty array with ≥ 1 entry carrying a non-empty `id`;
2. `productOrderItem[]` — non-empty; every item carries an `action` ∈
   `{add, modify, delete, noChange}` and a `product.productSpecification.id`;
3. `place[]` — non-empty.

The 400 is a TMF `Error` whose `message` names the offending item (e.g.
`productOrderItem[1].product is required`).

On success: `201` `ProductOrder`
`{id, href, @type, state: acknowledged, externalId}` + `Location` header.

**Dedupe** (the stub's core contract): lookup order `IDEM#<key>` →
`EXTERNAL#<ext>` → create; a hit replays the **original result** (status +
body), no second order. A create writes **both** records in one go. This is
what makes the simulator's duplicate and retry-with-same-key scenarios
observable: a deduplicating target sees exactly one order.

## Data

`stub-orders` — a simulator-owned DynamoDB table (on-demand, PK/SK, TTL 30
days; design §2b):

| `pk` | `sk` | Contents |
|---|---|---|
| `IDEM#<idempotencyKey>` | `RESULT` | `{responseStatus, responseBody, orderId, externalId, createdAt}` — the original result to replay |
| `EXTERNAL#<externalId>` | `ORDER` | `{orderId, idempotencyKey, createdAt}` — the natural-key record |
| `CANCEL#<cancelId>` | `CANCEL` | `{productOrderId, cancellationReason, state, createdAt}` |

## Configuration (environment)

Set by the `Galaxy-dev-OrderIntakeStub` stack:

| Variable | Purpose |
|---|---|
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` | JWT verification |
| `GALAXY_AUTH_AUDIENCE` | the CPQ simulator's M2M client id (the stub's audience) |
| `STUB_ORDERS_TABLE_NAME` | the `stub-orders` table |

No secrets of its own — the stub only verifies tokens; the simulator holds
the M2M credential.

## Run and test locally

From this directory (the uv workspace is discovered automatically):

```bash
uv sync
uv run pytest -q                          # unit tests (fakes — no AWS)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

From the repo root: `npm run test` runs this workspace's pytest among all
workspaces. The real-AWS integration legs (dedupe against the deployed stub,
async recorder) run with the CPQ simulator's integration suite — **after
deploy** (`tests/integration/test_cpq_simulator_dev.py`, task 7.5).

## Links

- Design: `openspec/changes/archive/2026-12-06-add-cpq-simulator/design.md` (§2b, §5.3, §6c, §7)
- Simulator: `simulators/cpq/README.md`
- Baseline spec it implements: `openspec/specs/product-ordering/`
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md` (§3h, §5)