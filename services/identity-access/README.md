# `services/identity-access` — identity and access component

The identity-access component: Cognito-backed authentication and Verified
Permissions authorization for the Galaxy platform, fronted by **one HTTP API**
(`galaxy-dev-identity`) serving TMF672-shaped admin resources and
Galaxy-extended resources, all TMF630-conformant. One component folder, one
HTTP API (design › Handlers / service layout).

`add-pm-assignment-and-checklists` (roadmap #15) adds the **`programAssignment`
supervision resource** and the two new roles `programManager` and
`internalReadOnly` (role vocabulary throughout is the delivered camelCase
identifiers `customerProjectManager`, `programManager`, `internalReadOnly`,
`admin`). A supervision assignment is the decision-time source of truth the
shared policy helper reads — it takes effect for the **very next** policy
decision with no redeployment.

Contract: [`contracts/openapi/identity-access.yaml`](../../contracts/openapi/identity-access.yaml)
1.2.0.
Specs: [`openspec/changes/archive/2026-12-04-add-identity-access/specs/identity-access/spec.md`](../../openspec/changes/archive/2026-12-04-add-identity-access/specs/identity-access/spec.md)
(8 requirements / 30 scenarios) and the `add-pm-assignment-and-checklists` delta
[`specs/identity-access`](../../openspec/changes/add-pm-assignment-and-checklists/specs/identity-access/spec.md).

## Resources

Eight TMF-shaped resources, 25 operations under the base path
`/tmf-api/identityAccessManagement/v1`, all dispatched by the single Lambda
entry point `identity_access.router.handler` (an unknown route gets a
TMF-shaped 404 carrying the request's correlation id):

| Resource | Operations | Shape | Access |
|---|---|---|---|
| `role` | list / create / get / patch | TMF672 v5 | admin only |
| `userRole` | list / create / get / delete | TMF672 v5 | admin only |
| `user` | list / get / deactivate | Galaxy extension (directory status mirror + `AdminDisableUser`) | admin only |
| `customerAssignment` | list / create / get / delete | Galaxy extension (PM-to-customer) | admin only |
| `programAssignment` | list / create / get / delete | Galaxy extension (PM-to-program-manager supervision; contract 1.2.0) | admin only |
| `auditEntry` | list / get | Galaxy extension (admin-only audit trail) | admin only |
| `demoCustomer` | list / get | Galaxy extension (seeded customer registry) | Cedar decision per call |
| `demoCustomerRecord` | list / get | Galaxy extension (customer-scoped demo collection) | Cedar decision per call |

### `programAssignment` — supervision of project managers

`listProgramAssignment`, `createProgramAssignment`, `getProgramAssignment` and
`deleteProgramAssignment` (tag `programAssignment`; TMF630 paging with
`X-Total-Count`/`X-Result-Count`, `fields=`, filters `programManager` and
`projectManager`; commands require `Idempotency-Key` and a replay returns the
original result):

- **Admin only** — the decision is `manageIdentity` on `IdentityResource`
  (the delivered `adminFullAccess` blanket); any non-admin caller is refused
  with a TMF 403 and nothing changes.
- **Body** `{programManager: {id}, projectManager: {id}}` (reference-typed,
  `ProgramAssignmentCreate`); both sides are validated through the shared
  `galaxy_common.directory` helpers — both users must exist and be active and
  the project-manager side must hold the `customerProjectManager` role, else
  400 `InvalidInput`.
- A duplicate `(programManager, projectManager)` pair is 409 `Conflict`
  (the unique pair constraint); an unknown id on get/delete is 404.
- **Audited, same transaction** — every create/delete writes one
  `identity_audit_entry` row (`programAssignment.create` /
  `programAssignment.delete`, target = the assignment id).
- **Effective immediately** — `galaxy_common.policy.authorize` reads
  `identity_program_assignment` for callers whose verified roles contain
  `programManager`, adding the `supervisedPMs` Cedar context key and unioning
  those PMs' customers into `assignedCustomers` (ADR-0024 decision 3).
  Unassignment revokes the program manager's oversight on the **next**
  decision. Non-program-manager callers get a byte-identical decision context
  and zero extra queries.
- **Storage** — `identity_program_assignment` (`id`,
  `program_manager_user_id`, `project_manager_user_id`, `assigned_at`; unique
  pair, no FK), migrations `0013`/`0014`.

### Roles added by this change — scope rules

- **`programManager`** — oversees the projects of the PMs assigned to it
  through `programAssignment`. It reads, assigns and transfers projects within
  its oversight scope (the supervised PMs' customers, applied as the
  decision-time `assignedCustomers` union); projects outside that scope are
  refused `403` with a TMF-shaped body and no data. Supervision changes are
  admin-only; unassigning a PM revokes the oversight on the next decision.
  The unassigned queue is the shared cross-customer read exception for
  `programManager` too (summary-only entries; a direct project request stays
  `403`). Rule maintenance is oversight-scoped per rule; template maintenance
  is `admin` + `programManager` any (accepted residual).
- **`internalReadOnly`** — reads project data across **all** customers with no
  customer assignment (projects, sites, milestones, RAID items, tasks,
  appointments, checklists, reports, acceptance and the all-scope overdue-task
  report); **never** the unassigned queue (`403`), and **every** mutating
  command — claim/assign/transfer, task actions, checklist completion, rules,
  templates and readiness/close — is refused with a TMF-shaped `403` and no
  data changes. It is deny-by-absence: no mutation permit lists the role, so
  read access never implies write access; every future mutation permit must
  keep the role out.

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
decision path: it builds the Cedar principal (plus an inline `User` entity
carrying the caller's `cognito:groups` roles **and** `sub = caller.subject` —
user principals only; `Client` principals send no entities), fetches the
caller's PM-to-customer assignments from DSQL, and calls VP `IsAuthorized`
once, ~3 s timeout, no retry. Mapping: allow → proceed; deny → TMF 403 +
`denied` audit entry; VP error/timeout → TMF 503 + `failed` audit entry. A
failure of the audit write itself propagates as a contained 500 — the request
stays denied, never a silent allow.

For callers whose verified roles contain `programManager`, the same helper
adds the decision-time supervision resolution (ADR-0024 decision 3): it reads
`identity_program_assignment`, adds the `supervisedPMs` Cedar context key and
unions the supervised PMs' customers into `assignedCustomers`. A non-program-manager caller gets a byte-identical context and zero extra queries; a
supervision change applies to the very next decision.

The role vocabulary is the delivered camelCase set — `customerProjectManager`,
`programManager`, `internalReadOnly`, `admin` (plus `orderOperations`,
`integrationEngineer`, `catalogManager`, `serviceDesigner`, …). The four
delivered identity policies (`adminFullAccess`, `pmReadDemoCollection`,
`pmReadAssignedDemoRecord`, `m2mReadDemoCollection`) live in the identity
stack; see design › Verified Permissions policy store. The demo collection is
additionally row-filtered by the caller's assignments in the handler before
serialization, so a PM never receives unassigned customers' data.

The PM-workspace Cedar additions (`add-pm-assignment-and-checklists`):
`Galaxy-dev-Identity` declares `manageProjectAssignment`, the `UnassignedQueue`,
`ProjectAssignmentRule`, `ProjectChecklistTemplate` and `MyFollowUps` entity
types (the schema also declares `UnassignedQueue` under both `readProjectData`
and `manageProjectAssignment`, and `MyFollowUps` under `readProjectData`). The
permits themselves live in `Galaxy-dev-ProjectManagement` — `programManager`
added to the delivered read/manage role lists, the owning-PM/supervising-PGM
`ProjectRecord` permit, the `UnassignedQueue` dual-action role-only permit
(`customerProjectManager`/`programManager`/`admin` only), the oversight-scoped
`ProjectAssignmentRule` write permit, the `ProjectChecklistTemplate` permit for
`admin`/`programManager`, the `internalReadOnly` read-any permit (deny-by-absence
on every mutation), and the role-free `ProjectManagementOwnFollowUpsRead`
permit on `MyFollowUps`. See
[`services/project-management/README.md`](../project-management/README.md) ›
Program Manager workspace for the scope rules.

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

Eight `identity_*` tables in the shared DSQL cluster (Foundation stack),
migrations `migrations/0001..0014_*.sql` (eight tables + six `CREATE INDEX
ASYNC` files), applied by `galaxy_common.db.migrate` semantics.
`add-pm-assignment-and-checklists` adds `0013_identity_program_assignment.sql`
and `0014_idx_identity_program_assignment_pgm.sql` (the supervision table and
its async index on `program_manager_user_id`).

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

`add-pm-assignment-and-checklists` adds the **`programManager`** and
**`internalReadOnly`** Cognito groups declaratively in the identity stack
(`UserPoolGroup`, task 11.1); their `identity_role` rows are created through
the delivered `POST /role` API by the API-created seed script
(`scripts/seed_pm_assignment_and_checklists.py`), which also ensures the demo
users in every role (`pm-1`, `pm-2`, `pgm-1`, `internal-ro-1`, the deactivated
`pm-deactivated`), the PM→customer assignments (`pm-1`→`customer-a`,
`pm-2`→`customer-a`/`customer-b`) and the supervision pairs
(`pgm-1`→`pm-1`/`pm-2` via `/programAssignment`). The script is idempotent
(a second run creates nothing) and `--self-check` proves it against an
in-process fake API.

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
- `galaxy/dev/identity/fixture-<username>-password` — generated password for a
  fixture/demo user provisioned by the delivered identity seed mechanism (e.g.
  the `pm-1`, `pm-2`, `pgm-1`, `internal-ro-1` demo users created by
  `scripts/seed_pm_assignment_and_checklists.py`; created on demand, read at
  sign-in time, never logged)

## Run and test locally

From the repo root (the workspace is discovered automatically):

```bash
npm run test          # runs this workspace's pytest among all workspaces
```

Or directly, from this directory:

```bash
uv run pytest -q                          # unit tests (138 passing)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

The `add-pm-assignment-and-checklists` supervision tests are
`tests/test_program_assignments.py` (admin-only, idempotent, audited, both
sides validated, unassignment revoking oversight on the next decision).

The demo script that plays Act 3 against a deployed environment:
`scripts/demo-identity-access.py` — see `docs/demo/add-identity-access.md`.

## Links

- Contract: [`contracts/openapi/identity-access.yaml`](../../contracts/openapi/identity-access.yaml) (1.2.0 — `programAssignment` plus the camelCase role vocabulary)
- Spec: [`openspec/changes/archive/2026-12-04-add-identity-access/specs/identity-access/spec.md`](../../openspec/changes/archive/2026-12-04-add-identity-access/specs/identity-access/spec.md)
- Spec delta (PM assignment + checklists): [`specs/identity-access`](../../openspec/changes/add-pm-assignment-and-checklists/specs/identity-access/spec.md)
- Design: [`design.md`](../../openspec/changes/add-pm-assignment-and-checklists/design.md) · ADR [`0024 — program-manager supervision through decision-time context`](../../docs/adr/0024-program-manager-supervision-decision-time-context.md)
- Change: `openspec/changes/archive/2026-12-04-add-identity-access/` (proposal, design, tasks,
  `factory/threat-model.md`, `factory/test-report.md`)
- Deploy/teardown runbook: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md) (identity stack §3b; §3u — the `add-pm-assignment-and-checklists` operator release gate)
- Operations runbook: [`docs/runbooks/pm-assignment-and-checklists.md`](../../docs/runbooks/pm-assignment-and-checklists.md)
- Demo scripts: [`docs/demo/add-identity-access.md`](../../docs/demo/add-identity-access.md) · [`docs/demo/add-pm-assignment-and-checklists.md`](../../docs/demo/add-pm-assignment-and-checklists.md)