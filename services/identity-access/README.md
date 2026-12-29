# `services/identity-access` — identity and access component

The identity-access component: Cognito-backed authentication and Verified
Permissions authorization for the Galaxy platform, fronted by **one HTTP API**
(`galaxy-dev-identity`) serving TMF672-shaped admin resources and
Galaxy-extended resources, all TMF630-conformant. One component folder, one
HTTP API (design › Handlers / service layout).

Contract: [`contracts/openapi/identity-access.yaml`](../../contracts/openapi/identity-access.yaml).
Spec: [`openspec/changes/archive/2026-12-04-add-identity-access/specs/identity-access/spec.md`](../../openspec/changes/archive/2026-12-04-add-identity-access/specs/identity-access/spec.md)
(8 requirements / 30 scenarios).

## Resources

Seven TMF-shaped resources, 15 routes under the base path
`/tmf-api/identityAccessManagement/v1`, all dispatched by the single Lambda
entry point `identity_access.router.handler` (an unknown route gets a
TMF-shaped 404 carrying the request's correlation id):

| Resource | Operations | Shape | Access |
|---|---|---|---|
| `role` | list / create / get / patch | TMF672 v5 | admin only |
| `userRole` | list / create / get / delete | TMF672 v5 | admin only |
| `user` | list / get / deactivate | Galaxy extension (directory status mirror + `AdminDisableUser`) | admin only |
| `customerAssignment` | list / create / get / delete | Galaxy extension (PM-to-customer) | admin only |
| `auditEntry` | list / get | Galaxy extension (admin-only audit trail) | admin only |
| `demoCustomer` | list / get | Galaxy extension (seeded customer registry) | Cedar decision per call |
| `demoCustomerRecord` | list / get | Galaxy extension (customer-scoped demo collection) | Cedar decision per call |

## Authentication and authorization model

**Authentication — handler-side JWT (Cognito).** Every protected handler is
built with `tmf_handler(..., auth=AuthConfig(...))` — auth is
required-by-default: constructing a handler with neither `auth` nor
`exempt=True` raises at construction, so a handler can never silently become
an anonymous endpoint. `galaxy_common.auth.authenticate` verifies the bearer
token inside the handler (not at the gateway, so 401s keep the TMF `Error`
body): RS256 signature against a cached JWKS (algorithm pinned to `["RS256"]`,
at most one JWKS refetch per URL per 60 s), `iss`/`exp`/`nbf`/`iat` checks,
`token_use == "access"` (ID tokens are rejected), audience via `aud`-or-
`client_id`. Failures map to TMF 401 reasons `MissingToken`, `InvalidToken`,
`ExpiredToken`, `InvalidTokenType`, `InvalidAudience`. The principal kind is
deterministic: `client` iff `sub == client_id` (M2M), else `user` — never
keyed on the absence of groups.

**Authorization — Cedar via Verified Permissions, fail closed.** Before doing
work, each handler calls `galaxy_common.policy.authorize(...)`, the single
decision path: it builds the Cedar principal (plus an inline entity carrying
the caller's `cognito:groups` roles), fetches the caller's PM-to-customer
assignments from DSQL (user principals only), and calls VP `IsAuthorized`
once, ~3 s timeout, no retry. Mapping: allow → proceed; deny → TMF 403 +
`denied` audit entry; VP error/timeout → TMF 503 + `failed` audit entry. A
failure of the audit write itself propagates as a contained 500 — the request
stays denied, never a silent allow.

The four Cedar policies (`adminFullAccess`, `pmReadDemoCollection`,
`pmReadAssignedDemoRecord`, `m2mReadDemoCollection`) live in the identity
stack; see design › Verified Permissions policy store. The demo collection is
additionally row-filtered by the caller's assignments in the handler before
serialization, so a PM never receives unassigned customers' data.

**Audit.** Role/role-assignment/user/assignment changes write an audit entry
in the same DSQL transaction as the change; denials and fail-closed 503s are
audited by the decision helper. `GET /auditEntry…` is admin-only, filterable
by actor/action/outcome and a `createdFrom`/`createdTo` window, newest first.
The audit table is append-only by convention (no update/delete API surface).

## How handlers are built

- Plain event-driven Lambdas on `galaxy_common.tmf_handler` — **no durable
  executions** in this change (no orchestration, no plan coordinator).
- Commands require `Idempotency-Key` (shared `galaxy-idempotency` DynamoDB
  table, principal-scoped from the verified caller's claims); validation
  failures → 400; non-admin callers → 403; duplicate commands return the
  original result.
- Thin parse → domain-service → map handlers; domain logic lives in plain
  modules; no secrets or PII in logs, step results or responses.

## Data, migrations and seed ordering

Seven `identity_*` tables in the shared DSQL cluster (Foundation stack),
migrations `migrations/0001..0012_*.sql` (seven tables + five `CREATE INDEX
ASYNC` files), applied by `galaxy_common.db.migrate` semantics.

**There is no manual migration step at deploy time.** The
`Galaxy-dev-Identity` stack applies the migrations itself during the deploy
(`Custom::GalaxyMigrations` custom resource, byte-identical copies of
`migrations/` with parity enforced by a unit test), and the seed custom
resource carries an explicit CloudFormation dependency on it — the seed
inserts `identity_*` rows but creates no tables (review fix ICA-02). Full
procedure: `docs/runbooks/deploy-dev.md` §3b.

The **seed** (idempotent, get-or-create everywhere) provisions: the `admin`
and `customerProjectManager` Cognito groups; the `galaxy-admin` and
`galaxy-pm` users (generated passwords → Secrets Manager, status mirrored in
DSQL); customers A and B; demo records for both; and the PM→customer-A
assignment. The confidential M2M client `galaxy-dev-m2m` is provisioned by a
separate custom-resource Lambda that writes its secret straight to Secrets
Manager and returns only the client id to CloudFormation.

## Configuration

Environment variables (set by the `Galaxy-dev-Identity` stack; no SSM
parameters, no secret values in config):

| Variable | Purpose |
|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | DSQL connection (Foundation stack outputs; region `us-east-2`, user `galaxy`) |
| `GALAXY_VP_POLICY_STORE_ID` | Cedar policy store (identity stack) |
| `GALAXY_AUTH_ISSUER` | JWT `iss` validation (user-pool issuer URL) |
| `GALAXY_AUTH_JWKS_URL` | JWKS endpoint (derived from the issuer when unset) |
| `GALAXY_AUTH_AUDIENCE` | allowed `aud`/`client_id` values (PKCE + M2M client ids, comma-separated) |
| `IDEMPOTENCY_TABLE_NAME` | shared idempotency table (Foundation stack) |
| `GALAXY_POLICY_FORCE_FAIL` | **test-only** fail-closed toggle — never set by the stack |

Secrets exist **only** in Secrets Manager, by name (values never in code,
config, logs or responses):

- `galaxy/dev/identity/m2m-client-secret` — M2M client secret
- `galaxy/dev/identity/admin-user-password` — seeded admin user password
- `galaxy/dev/identity/pm-user-password` — seeded PM user password

## Run and test locally

From the repo root (the workspace is discovered automatically):

```bash
npm run test          # runs this workspace's pytest among all workspaces
```

Or directly, from this directory:

```bash
uv run pytest -q                          # unit tests (114 passing)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

The demo script that plays Act 3 against a deployed environment:
`scripts/demo-identity-access.py` — see `docs/demo/add-identity-access.md`.

## Links

- Contract: `contracts/openapi/identity-access.yaml`
- Spec: `openspec/changes/archive/2026-12-04-add-identity-access/specs/identity-access/spec.md`
- Change: `openspec/changes/archive/2026-12-04-add-identity-access/` (proposal, design, tasks,
  `factory/threat-model.md`, `factory/test-report.md`)
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`
- Demo script: `docs/demo/add-identity-access.md`