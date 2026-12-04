# `services/identity-access` — identity and access component

The identity-access component: Cognito-backed authentication and Verified
Permissions authorization for the Galaxy platform, fronted by **one HTTP API**
(`galaxy-dev-identity`) serving TMF672-shaped admin resources and
Galaxy-extended resources, all TMF630-conformant. One component folder, one
HTTP API (design › Handlers / service layout).

Contract: [`contracts/openapi/identity-access.yaml`](../../contracts/openapi/identity-access.yaml).

## Resources

| Resource | Operations | Shape |
|---|---|---|
| `role` | list / create / get / patch | TMF672 v5 |
| `userRole` | list / create / get / delete | TMF672 v5 |
| `user` | list / get / deactivate | Galaxy extension (directory status mirror + `AdminDisableUser`) |
| `customerAssignment` | list / create / get / delete | Galaxy extension (PM-to-customer) |
| `auditEntry` | list / get | Galaxy extension (admin-only audit trail) |
| `demoCustomer` | list / get | Galaxy extension (seeded customer registry) |
| `demoCustomerRecord` | list / get | Galaxy extension (customer-scoped demo collection) |

## How handlers are built

- Plain event-driven Lambdas on `galaxy_common.tmf_handler` — **no durable
  executions** in this change (no orchestration, no plan coordinator).
- Every protected handler is built with `tmf_handler(..., auth=AuthConfig(...))`
  (auth is required-by-default; construction fails without an explicit
  decision) and calls `galaxy_common.policy.authorize(...)` before doing work
  (fail closed: VP deny → 403, VP unavailable → 503, both audited).
- Commands require `Idempotency-Key` (shared `galaxy-idempotency` DynamoDB
  table, principal-scoped); validation failures → 400; non-admin callers → 403.
- Thin parse → domain-service → map handlers; domain logic lives in plain
  modules; no secrets or PII in logs, step results or responses.

## Data

Seven `identity_*` tables in the shared DSQL cluster, migrations in
`migrations/NNNN_<name>.sql`, applied by `galaxy_common.db.migrate`.

## Run and test locally

From the repo root (the workspace is discovered automatically):

```bash
npm run test          # runs this workspace's pytest among all workspaces
```

Or directly, from this directory:

```bash
uv run pytest -q                          # unit tests
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

## Links

- Contract: `contracts/openapi/identity-access.yaml`
- Change: `openspec/changes/add-identity-access/` (proposal, design, specs,
  tasks, `factory/threat-model.md`)