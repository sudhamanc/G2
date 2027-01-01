# Runbook: hardened Studio shell, admin screens and the `admin` system role

Operates the Galaxy Studio shell hardening and admin screens delivered by
`harden-studio-shell-and-admin` (roadmap row 15): the primary navigation
grouped into an **Operations** area and an **Admin** area with role filtering,
the Role definitions (`/admin/roles`), Model registry (`/admin/model-registry`)
and Audit trail (`/admin/audit`) screens over the delivered `identity-access`
and `model-registry` generated clients, the additive model-registry client
wiring and guarded dev proxy, the sign-out query-cache reset, the additive
dev-seed task that makes the `admin` `identity_role` row a seeded system role,
and the deferred CloudFront forwarding lines for
`/tmf-api/modelRegistryManagement/*`.

Design and decisions:
[`openspec/changes/harden-studio-shell-and-admin/design.md`](../../openspec/changes/harden-studio-shell-and-admin/design.md)
(Migration Plan, Configuration › Seed task — `admin` system role, › Deferred
hosting task, Risks / Trade-offs, Test criteria › Demo and runbook). Spec delta:
[`specs/studio/spec.md`](../../openspec/changes/harden-studio-shell-and-admin/specs/studio/spec.md).
Threat model:
[`factory/threat-model.md`](../../openspec/changes/harden-studio-shell-and-admin/factory/threat-model.md)
(§7 TM-1/2/3, §8 residuals R1–R6, V-14, V-17). Proposal:
[`proposal.md`](../../openspec/changes/harden-studio-shell-and-admin/proposal.md).
ADRs applied unchanged: [ADR-0024](../adr/0024-program-manager-supervision-decision-time-context.md)
(role claim), [ADR-0048](../adr/0048-web-hosting-same-origin-cloudfront.md)
(same-origin CloudFront hosting and path forwarding),
[ADR-0051](../adr/0051-group-administration-and-program-manager-oversight.md)
(group administration and the server-side authority probe). Contracts consumed
unchanged: [`contracts/openapi/identity-access.yaml`](../../contracts/openapi/identity-access.yaml)
(TMF672 `role`, `auditEntry`),
[`contracts/openapi/model-registry.yaml`](../../contracts/openapi/model-registry.yaml)
(`modelProfile`, `agentModelBinding`, `registryAuditEntry`). Studio README:
[`apps/studio/README.md`](../../apps/studio/README.md). Demo:
[`docs/demo/harden-studio-shell-and-admin.md`](../demo/harden-studio-shell-and-admin.md).

> **Release status.** Deployment is the deploy-stage operator gate: the single
> pre-approved dev release `node scripts/release.mjs apply --target=dev` run by
> `devops-engineer`. The release record and the post-release checks live in
> [`factory/deploy-report.md`](../../openspec/changes/harden-studio-shell-and-admin/factory/deploy-report.md);
> a check is marked passed only after it has been run. Until the release that
> deploys the deferred hosting lines is out, the hosted Studio cannot reach
> model-registry data — use the locally run Studio through the dev proxy
> (section 6). Commands against the deployed dev environment below are
> **operator commands**; the local build/test commands in section 10 are run
> from the checkout root.

## 0. Prerequisites, shell setup and dev rules

- `infra/cdk-outputs.dev.json` present, valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`), region `us-east-2`,
  profile `aws-toolkit`. No VPC, no NAT, no new or always-on resource: idle
  cost stays ≈ $0.
- **Dev operational rules:** dev Lambda concurrency is limited to 10 — run one
  live check at a time and never during a release; dev teardown is human-only.
  Passwords are read from Secrets Manager at run time into variables and never
  printed or echoed (secret names only:
  `galaxy/dev/identity/admin-user-password`,
  `galaxy/dev/identity/fixture-<username>-password`).
- The seeded users this runbook names are the identity seed's demo users
  (`galaxy-admin` in the `admin` Cognito group, `galaxy-pm` in
  `customerProjectManager`, `ops-1` in `orderOperations`). The component and
  browser suites use their own fixtures (`cat-1` in `catalogManager`,
  `ev-1` in `eventOperator`); no seeded dev user is a catalog manager.

Shell setup for the operator commands below (run from the repository root):

```bash
ID_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
ID_BASE="$ID_URL/tmf-api/identityAccessManagement/v1"
MR_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ModelRegistry']['ApiEndpoint'])")
MR_BASE="$MR_URL/tmf-api/modelRegistryManagement/v1"
STUDIO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['StudioUrl'])")
WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")

sign_in() { # sign_in <username> <secret-id>
  local pw
  pw=$(aws secretsmanager get-secret-value --secret-id "$2" \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH \
    --client-id "$WEB_CLIENT_ID" \
    --auth-parameters USERNAME="$1",PASSWORD="$pw" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2
}

ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)
```

A read-only one-off SQL helper on the shared Foundation DSQL cluster (admin
role, IAM auth through the existing connector; reads only — the tables this
runbook inspects are `identity_role`, `identity_audit_entry`,
`model_registry_profile`, `model_registry_binding`, `model_registry_audit`):

```bash
dsql_q() { # dsql_q "<read-only SQL>"
  .venv/bin/python - "$DSQL_ENDPOINT" "$1" <<'PY'
import sys
from aurora_dsql_psycopg import connect
conn = connect(host=sys.argv[1], region="us-east-2", user="admin")
conn.autocommit = True
try:
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(sys.argv[2])
        for row in cur.fetchall():
            print(row)
finally:
    conn.close()
PY
}
```

(`DSQL_ENDPOINT` is `Galaxy-dev-Foundation`'s `DsqlClusterEndpoint` output; the
helper is the same one the
[`user-groups` runbook](user-groups.md) defines.)

## 1. What changed

- **Grouped navigation and role gating.** `apps/studio/src/lib/navigation.ts`
  is the one source of truth: `NAV_AREAS` lists the **Operations** area
  (Reference data, Orders, Umbrella orders, Fallout, Dead letter) and the
  **Admin** area (Users and groups, Role definitions, Model registry, Audit
  trail), each entry carrying its address, its area, the role set that may see
  it and its `data-testid`. `RootLayout` renders both areas filtered by
  `useRoles()` and `canSeeEntry`; the three new screens and their nav entries
  follow `ADMIN_ROLES = [admin]` (`src/lib/roles.ts`) and each route mounts its
  screen inside `<RoleGate roles={ADMIN_ROLES}>`. A gate miss renders the
  delivered `AccessRefused` naming `admin` and issues **zero requests** — the
  gated child never mounts.
- **Three admin screens** on lazy route chunks (`pendingComponent:
  RouteLoading`), registered on the delivered route tree beside
  `/admin/users-and-groups`:
  - `/admin/roles` → `RoleDefinitionsScreen` — list roles (`GET /role?limit=200`),
    create (`POST /role`), edit (`PATCH /role/{id}` merge-patch minimal diff);
    a system role's name is read-only with no input control; the only client
    rule is a trimmed non-empty name.
  - `/admin/model-registry` → `ModelRegistryScreen` — list profiles
    (`GET /modelProfile?limit=200`) and agent bindings
    (`GET /agentModelBinding?limit=200`), create/edit profiles, confirmed
    activate/deactivate (`POST /modelProfile/{id}/activate|deactivate`),
    connectivity test (`POST /modelProfile/{id}/test`, no `Idempotency-Key` and
    no body), bind (`POST /agentModelBinding`) and rebind
    (`PATCH /agentModelBinding/{id}` `{ profileName }`). Secret reference shown
    as text only; no credential-value field exists anywhere.
  - `/admin/audit` → `AuditTrailScreen` — platform audit entries newest first
    with filters passed to the read (`GET /auditEntry`), one-entry detail read
    (`GET /auditEntry/{id}`), and model-registry audit entries with changed
    fields old → new (`GET /registryAuditEntry?limit=200`). Two independent list
    states: a non-403 failure in one keeps the other's rows and retries alone.
- **Client wiring and guarded dev proxy.** `createModelRegistryClient` (already
  in `packages/api-clients`, unchanged) is wired as `modelRegistry` in
  `apps/studio/src/lib/api/clients.tsx` beside the identity-access client; the
  address comes from `VITE_MODEL_REGISTRY_API_BASE_URL` (build env, overridden
  by `window.__GALAXY_CONFIG__`, empty or `/` meaning same-origin, TMF base
  `/tmf-api/modelRegistryManagement/v1` appended). `apps/studio/vite.proxy.ts`
  and `vite.config.ts` add a dev-only proxy for
  `/tmf-api/modelRegistryManagement` from the non-`VITE_`
  `GALAXY_MODEL_REGISTRY_PROXY_TARGET` (guarded to an `https://` host under
  `execute-api.us-east-2.amazonaws.com`, no userinfo/path/query/hash; invalid
  value stops the dev server; unset means no proxy).
- **Sign-out query-cache reset (TM-2).**
  `apps/studio/src/lib/auth/SessionCacheReset.tsx` is rendered in `AppInner`
  and calls `queryClient.clear()` when `useAuth().status === 'signedOut'`, so
  no admin row (roles, profiles with secret references or base URLs, bindings,
  audit entries) stays in the in-memory TanStack Query cache for the next caller
  on the same tab.
- **Additive dev seed (TM-1).** `infra/lambda/seed/src/galaxy_seed/seed.py`
  seeds the `admin` `identity_role` row as a **system role**
  (`is_system = true`, description
  `Platform administrator — sees all customers and all admin APIs.`) through
  `store.ensure_system_role(...)` in `store.py`, which inserts when absent and
  converges an existing non-system `admin` row. It adds no Cognito group (the
  `admin` group is declared by `infra/lib/identity-stack.ts`), no user, no
  `identity_user_role` row, no migration, resource, IAM or secret; re-runs are
  idempotent.
- **Deferred hosting lines (D8).** `infra/lib/model-registry-stack.ts` exposes
  `apiEndpoint`; `infra/lib/web-hosting-stack.ts` adds the `modelRegistry`
  prefix (`/tmf-api/modelRegistryManagement/*`), includes `modelRegistry` in the
  Studio API pick and sets `VITE_MODEL_REGISTRY_API_BASE_URL: '/'` in Studio's
  runtime config; `infra/bin/galaxy.ts` passes `modelRegistry.apiEndpoint` into
  the hosting stack. No new origin, CSP entry, IAM, secret, resource or charge.
- **Unchanged:** `contracts/**`, AsyncAPI, services, simulators, agents, data
  models, events, `packages/ui-kit`, `packages/api-clients`, `package.json` and
  lockfiles. Studio emits no events and subscribes to none for the admin screens
  (no polling, no live subscription). The delivered reference-data,
  order-operations, dead-letter, umbrella-cockpit and Users and groups screens
  and the delivered `Modal`/`ConfirmAction` keep their behaviour (the
  delivered `ui-kit` focus-return gap remains recorded for the ui-kit owners,
  rows 16+; the admin screens restore focus locally — see section 8).

Navigation grouping and the request path of an admin screen:

```mermaid
flowchart TD
    U["Signed-in caller<br/>cognito:groups claim"] --> R["useRoles() → canonical roles<br/>(rolesOfGroups)"]
    R --> N["NAV_AREAS filtered by canSeeEntry<br/>Operations area + Admin area"]
    N -->|"no admin claim"| H["Admin-only entries hidden<br/>Role definitions, Model registry, Audit trail"]
    N -->|"admin claim"| V["All nine entries visible"]
    V --> A["Open /admin/roles, /admin/model-registry or /admin/audit"]
    A --> G{"RoleGate [ADMIN_ROLES]"}
    G -->|miss| X["AccessRefused (access-refused)<br/>'This screen requires one of these roles: admin.'<br/>zero requests, no data"]
    G -->|pass| M["Screen mounts; admin-prefix reads issue<br/>GET /role, /modelProfile, /agentModelBinding,<br/>/auditEntry, /registryAuditEntry"]
    M --> CF["CloudFront same origin (hosted)<br/>or Vite dev proxy (local)"]
    CF --> API["identity-access / model-registry API"]
    API --> P["Verified Permissions Cedar decision<br/>fail closed"]
    P -->|allow| D["Screen renders rows / dialogs"]
    P -->|deny| F["403 Error reason Forbidden<br/>AccessRefused + reason + correlation id<br/>admin cache cleared"]
```

## 2. Route and access matrix

| Address | Screen | Area | Nav entry shown to | Route guard | Requests on gate miss |
|---|---|---|---|---|---|
| `/` | redirect → `/operations/reference-data` | — | — | delivered | — |
| `/operations/reference-data` | Reference data | Operations | every signed-in caller | delivered | — |
| `/operations/orders` | Orders | Operations | `orderOperations` or `admin` | delivered `RoleGate` | 0 |
| `/operations/orders/$orderId` | Order detail | Operations | `orderOperations` or `admin` | delivered `RoleGate` | 0 |
| `/operations/umbrella-orders` | Umbrella orders | Operations | `orderOperations` or `admin` | delivered | — |
| `/operations/fallout` | Fallout | Operations | `orderOperations` or `admin` | delivered `RoleGate` | 0 |
| `/operations/dead-letter` | Dead letter | Operations | `eventOperator` or `admin` | delivered `RoleGate` | 0 |
| `/admin/users-and-groups` | Users and groups | Admin | every signed-in caller | delivered server-side authority probe inside | probe only |
| `/admin/roles` | Role definitions | Admin | `admin` only (`ADMIN_ROLES`) | `<RoleGate roles={ADMIN_ROLES}>` | 0 |
| `/admin/model-registry` | Model registry | Admin | `admin` only (`ADMIN_ROLES`) | `<RoleGate roles={ADMIN_ROLES}>` | 0 |
| `/admin/audit` | Audit trail | Admin | `admin` only (`ADMIN_ROLES`) | `<RoleGate roles={ADMIN_ROLES}>` | 0 |
| any other path | Not found | — | every signed-in caller | delivered | — |

Role matrix (grouped rendering is Operations then Admin; tests assert entry
presence/absence and area membership, not enumeration order):

| Caller (`cognito:groups`) | Operations area entries | Admin area entries |
|---|---|---|
| `admin` | Reference data, Orders, Umbrella orders, Fallout, Dead letter | Users and groups, Role definitions, Model registry, Audit trail |
| `catalogManager` | Reference data | Users and groups |
| `orderOperations` | Reference data, Orders, Umbrella orders, Fallout | Users and groups |
| `eventOperator` | Reference data, Dead letter | Users and groups |
| `customerProjectManager` (or any other non-admin group) | Reference data | Users and groups |

- **Non-admins are refused at the three addresses with zero requests:** a
  caller without the `admin` claim (for example a catalog manager, or the
  seeded `galaxy-pm`) opening `/admin/roles`, `/admin/model-registry` or
  `/admin/audit` directly sees the `AccessRefused` message naming `admin` and
  issues **no** request to `/role`, `/modelProfile`, `/agentModelBinding`,
  `/auditEntry` or `/registryAuditEntry`.
- **Users and groups keeps its server-side probe (ADR-0051):** its authority is
  data, not a token claim; the screen stays reachable by every signed-in caller
  from the Admin area and the probe (`GET /userGroupAuthority`, uncached) decides
  what it shows.
- **The UI gate is an affordance; Cedar is the enforcement.** Every request is
  authorized server-side and fails closed: a 403 renders
  `AccessRefused` with the TMF `reason` and correlation id and clears the
  `admin` query-cache prefix (`removeQueries`). The cache prefix `admin` is
  distinct from the delivered `identity` prefix used by Users and groups, so a
  403 on an admin screen never clears that delivered screen's cache.
- **Access changes take effect with a new access token.** Granting or removing
  the `admin` role (Users and groups → the user's Roles picker, which writes
  `identity_user_role` and the Cognito group membership) changes the
  `cognito:groups` claim only on the next access token: the caller must **sign
  in again** and reload. Until then the API decides each request and fails
  closed, so a revoked admin is refused 403 even while the old token still
  lists the role.

## 3. The `admin` role record is a seeded system role (TM-1)

- **What the platform expects.** The `admin` `identity_role` row is a **seeded
  system role**: `is_system = true`, description
  `Platform administrator — sees all customers and all admin APIs.`. The Role
  definitions screen lists it with `System role` and shows its name read-only
  (`role-form-name-readonly`, label `Role name (system role — not editable)`,
  no input control). It is **never created from the Role definitions screen**.
- **Why never from the screen.** The delivered `POST /role` cannot set
  `is_system` (the column defaults to `false`), so an `admin` row created from
  the screen would be non-system, its name editable, and renaming it renames
  the backing `admin` Cognito group and removes the `admin` claim from every
  administrator. `adminFullAccess` requires `principal.roles.contains("admin")`,
  so that is an administrator lockout with no in-product recovery. The same
  caution applies to any platform/Cedar role name without a seeded row
  (`programManager`, `internalReadOnly`, `integrationEngineer`): do not create
  or rename them from the screen.
- **The seed.** `infra/lambda/seed/src/galaxy_seed/seed.py` calls
  `store.get_or_create_role(...)` for `customerProjectManager` as delivered and
  `store.ensure_system_role("admin", "Platform administrator — sees all
  customers and all admin APIs.")` beside it. `store.py`'s `ensure_system_role`
  inserts the row when absent and otherwise runs exactly one parameterized
  statement
  `UPDATE identity_role SET is_system = true, description = %s WHERE name = %s AND is_system = false`
  scoped to `name = 'admin'`, so a re-run converges an existing non-system
  `admin` row to the canonical system role without touching anything else. The
  seed is an idempotent CloudFormation custom resource of `Galaxy-dev-Identity`;
  the bundled seed code change changes its `contentHash`, so the next release
  re-runs it and inserts nothing twice.
- **Seed test and checks (run from the checkout root):**

  ```bash
  uv run --directory infra/lambda/seed pytest tests -q
  uv run --directory infra/lambda/seed ruff check .
  uv run --directory infra/lambda/seed mypy src
  ```

  `pytest` passes (21 tests), including: `admin` is written with
  `is_system = True` and the canonical description; a re-run inserts one row
  (idempotent); an existing non-system `admin` row is converged to
  `is_system = true`; the delivered `customerProjectManager` assertions stay
  green; no `identity_user_role` row is seeded for `galaxy-admin` (admin
  authority is the Cognito group claim). `ruff check .` is clean and `mypy src`
  reports no issues.
- **Verify the seeded row on dev after the release (operator command):**

  ```bash
  curl -s "$ID_BASE/role?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
    | jq -r '.[] | select(.name == "admin") | "\(.name) isSystem=\(.isSystem) description=\(.description)"'
  ```

  **Expected:** one line, `admin isSystem=true description=Platform
  administrator — sees all customers and all admin APIs.`. In the Studio Role
  definitions screen the row shows `admin`, that description and `System role`;
  editing it shows the name read-only with no input control.
- **One-off fallback fix.** If the existing-row correction was not taken (or a
  release cannot be re-run), the equivalent operator fix on the shared cluster
  is the single statement
  `UPDATE identity_role SET is_system = true WHERE name = 'admin'` (set the
  description to the canonical text in the same update if it drifted). Check
  first with a read-only query
  `SELECT name, is_system, description FROM identity_role WHERE name IN ('admin', 'customerProjectManager')`.
  Never create, rename or patch the `admin` role through the Role definitions
  screen. With the delivered seed, re-running the seed already converges the
  row, so this is only a fallback.

## 4. Out-of-band recovery for the `admin` Cognito group, and the TM-1 follow-up

- **Lockout scenario.** If the `admin` Cognito group is ever renamed or deleted
  (for example because a non-system `admin` role record was renamed through the
  delivered `/role` handler, which renames the backing group), every
  administrator loses the `admin` claim on their next token and no in-product
  recovery exists.
- **Out-of-band recovery (operator action, before any admin signs in again):**
  1. In the Cognito user pool of `Galaxy-dev-Identity`, re-create the `admin`
     group if it is missing (the identity stack declares it), and confirm its
     name is exactly `admin`.
  2. Re-add the administrator usernames to the `admin` group.
  3. Have each administrator **sign in again** to obtain a fresh access token
     (`cognito:groups` refreshes only with a new token), then reload Studio.
  4. Confirm with the operator read: the Role definitions screen shows `admin`
     as `System role`, and the role list includes the seeded row.
  Do not try to repair this through the Role definitions screen — the screen
  edits role records only and its `POST /role` cannot set `is_system`.
- **TM-1 follow-up (owner `solution-architect`).** A later `identity-access`
  change must refuse renaming a role whose name is a platform/Cedar role name
  (or whose backing Cognito group is platform-seeded) **regardless of
  `is_system`**, with a spec/contract update if needed. This change cannot touch
  `services/**`; the UI keeps a system role's name read-only, and the delivered
  server refuses a system role's name (`roles.py` skips `name` when `is_system`).
  The follow-up is recorded in the design (Risks / Trade-offs), the threat model
  (§8 R6) and here; it does not block this change.

## 5. Demo and dev preconditions

- **Seeded system `admin` role present:** verify `GET /role` shows `admin` with
  `isSystem: true` and the canonical description (section 3). If it is missing,
  the seed custom resource has not re-run — release `Galaxy-dev-Identity` through
  the operator gate and re-verify. Never create `admin` from the screen.
- **Profiles and bindings exist before the swap.** The model-registry stack has
  no seed resource, so no profile or binding exists in a freshly seeded dev
  environment. Create them through the Model registry screen or the API before
  showing the swap: at least `reasoning` and `fast` (both `active`) and the
  `order-intake` → `reasoning` binding (see the demo note's setup). Model
  profiles accept a **secret reference** only — a Secrets Manager ARN or a name
  under the `galaxy-model-` prefix (for example `galaxy-model-openai-primary`,
  `galaxy-model-anthropic-fast`); any other value, including a credential value,
  is the platform's 400 rendered verbatim. Studio never reads Secrets Manager
  and never displays a credential value.
- **Sign in again after an access change.** Granting or removing the `admin`
  role through Users and groups takes effect only with a new access token.
- **Interim path until the deferred hosting lines are released.** The hosted
  Studio cannot reach the model-registry API until the release carrying the
  forwarding lines is deployed (section 6). Show the Model registry screen from
  a locally run Studio through the dev proxy; the hosted Studio serves the Role
  definitions screen and the platform audit list through the delivered
  identity-access forwarding.

## 6. Running Studio locally through the dev proxy, and hosted verification after release

### Interim: locally run Studio (needed for the Model registry screen)

The hosted Studio distribution forwards five API prefixes (identity-access,
orchestration, product-ordering, product-catalog, service-catalog) — not
`/tmf-api/modelRegistryManagement/*`. On an un-forwarded distribution a
same-origin read returns the SPA fallback `index.html` with status `200`; the
screen's `expectList`/`expectRecord` guard rejects the non-JSON response and
renders a retryable error state (`error-state`, `error-retry`, no correlation
id) — never data and never an empty list. The hosted Studio reaches no
model-registry data until the release that deploys the deferred hosting lines.

Run Studio locally from the repository root with the guarded dev proxy (values
are placeholders; export your own):

```bash
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<public PKCE app client id> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ \
VITE_IDENTITY_ACCESS_API_BASE_URL=$ID_URL \
VITE_MODEL_REGISTRY_API_BASE_URL=/ \
GALAXY_MODEL_REGISTRY_PROXY_TARGET=$MR_URL \
npm run dev -w apps/studio
```

- The dev server binds loopback at `127.0.0.1:5174` (`strictPort`); open
  `http://localhost:5174/` (the delivered Studio local convention).
  Same-origin `/tmf-api/modelRegistryManagement/*` calls are proxied to the dev
  model-registry API with no CORS change, and `/tmf-api/identityAccessManagement/*`
  goes directly to `VITE_IDENTITY_ACCESS_API_BASE_URL`.
- `GALAXY_MODEL_REGISTRY_PROXY_TARGET` is non-`VITE_` (read only through
  `process.env` in `vite.config.ts`, never in the bundle or `build`). The guard
  accepts only `https://` origins under
  `execute-api.us-east-2.amazonaws.com` with no userinfo, path, query or hash
  — **use the dev API endpoint** (`Galaxy-dev-ModelRegistry`'s `ApiEndpoint`
  output). Unset/blank means no proxy; an invalid value makes the dev server
  refuse to start (the error never echoes the raw value).
- **Locally run checks (one at a time):**
  1. `/admin/roles` — `admin` lists as `System role` with its name read-only and
     the description `Platform administrator — sees all customers and all admin
     APIs.`; a role created here persists and re-opens.
  2. `/admin/model-registry` — profiles and bindings list; the Act 5 rebind of
     `order-intake` from `reasoning` to `fast` sends **one** command request
     carrying an `Idempotency-Key` and the bindings list shows `order-intake`
     → `fast`; a connectivity test sends **no** `Idempotency-Key` and no body
     and shows `healthy` or the platform's reason; the profiles list shows the
     secret reference text and no credential value; a dismissed confirmation
     sends nothing.
  3. `/admin/audit` — the rebind appears in the registry audit list with
     `profileName` old → new (`reasoning → fast`), and the platform list honours
     the filters (Apply sends a read, typing alone does not).
  4. A non-admin caller (`galaxy-pm`, or any user without the `admin` claim)
     signs in: only Reference data and Users and groups are in the navigation,
     and `/admin/roles`, `/admin/model-registry` and `/admin/audit` render
     `AccessRefused` with **zero** admin API requests in the browser network
     panel.
  5. The delivered Reference data, order-operations, dead-letter and Users and
     groups screens behave as delivered.

Record each check with its exact path, result and date in
`openspec/changes/harden-studio-shell-and-admin/factory/deploy-report.md`; never
mark a check passed without a run.

### After the release that carries the deferred hosting lines

The Studio distribution then forwards six forwarded Studio paths (the five
delivered plus `/tmf-api/modelRegistryManagement/*`), Studio's API pick includes
`modelRegistry`, and Studio's `/runtime-config.js` sets
`VITE_MODEL_REGISTRY_API_BASE_URL: '/'`. The new behavior inherits
`CACHING_DISABLED`, `HTTPS_ONLY`, `ALL_VIEWER_EXCEPT_HOST_HEADER`, the web ACL
and no rewrite function; no new origin, CSP entry, IAM, secret, resource or
charge.

Verify against the hosted Studio at `$STUDIO_URL` (operator commands, after the
release, never during a release):

```bash
# Studio runtime config carries the same-origin model-registry address:
curl -s "$STUDIO_URL/runtime-config.js" | grep -o "VITE_MODEL_REGISTRY_API_BASE_URL[^,}]*"

# The hosted distribution forwards the model-registry path same-origin
# (the SPA fallback serves index.html for un-forwarded paths; a forwarded
# path reaches the API, which answers a TMF Error without a token):
curl -s -o /dev/null -w '%{http_code}\n' \
  "$STUDIO_URL/tmf-api/modelRegistryManagement/v1/modelProfile?limit=200"
```

**Expected:** the runtime-config line shows `VITE_MODEL_REGISTRY_API_BASE_URL:
'/'`; the unauthenticated model-registry call returns an authentication error
(TMF `Error`, not the SPA `200`). Then, in a browser at `$STUDIO_URL`, sign in as
`galaxy-admin`, open `/admin/model-registry` (profiles and bindings list
same-origin), perform the Act 5 rebind of `order-intake` from `reasoning` to
`fast`, and open `/admin/audit` to see `profileName` old → new in the registry
audit list — **with no deployment**. Confirm the non-admin refusal walk (zero
admin API requests) and that the delivered screens still behave as delivered.
Record the result in `factory/deploy-report.md`; this check stays pending until
the hosting release is deployed.

## 7. Troubleshooting

| Status / `reason` or condition | When | Screen rendering | Action |
|---|---|---|---|
| Gate miss (token has no `admin` claim) | Opening `/admin/roles`, `/admin/model-registry` or `/admin/audit` directly | `AccessRefused` (`access-refused`), `This screen requires one of these roles: admin.` | zero requests issued, no data; sign in with the `admin` role and reload |
| `403 Forbidden` | Cedar deny on any read or command (role, profile, binding, audit, registry audit, connectivity test) | screen `AccessRefused` (`<screen>-access-refused`) with the server `reason` and `correlationId`; the `admin` cache prefix cleared | change not applied; sign in again with the `admin` role to obtain a new token, reload |
| `400 InvalidInput` | Command validation (e.g. missing base URL, fallback cycle, duplicate role/profile/agent, a credential value submitted in place of a secret reference, a missing profile on rebind) | `RefusalBanner` (`role="alert"`) with the server `reason`, `message` and `correlationId` verbatim; the affected list refreshes and shows the old state | correct the input and submit again — a new submission gets a new `Idempotency-Key` |
| `409 Conflict` | State or uniqueness conflict (duplicate role/profile, rename conflict, already-inactive/active profile, already-bound agent) | same `RefusalBanner`; `onSettled` refresh shows the current state (e.g. `inactive`) | reload / correct and submit again (new key) |
| `404 NotFound` on `GET /auditEntry/{id}` | The inspected audit entry does not exist | `audit-detail-not-found` (`Audit entry not found`), no error state | close the dialog; the list is unchanged |
| `503 PolicyServiceUnavailable` or a downstream 503 on a read | Verified Permissions timeout, DSQL/downstream unavailable | `ErrorState` (`error-state`, `error-correlation-id`, `error-retry`) with the correlation id; never an empty list in its place; on Audit trail that list alone shows the error and retries alone | Retry refetches only the failed query; no visible change means the platform is still unavailable |
| `503` on a command | Same, on a command | dialog `ErrorState` (`<form>-error-state`) or screen `ErrorState` (`model-registry-command-error`) with the correlation id and Retry; form values kept | Retry re-sends the **same body with the same `Idempotency-Key`**; a failed command does not consume its key |
| Network failure (no response: DNS/TLS/offline) | Any read or command | `ErrorState` with `correlationId=null` and Retry | restore connectivity and retry |
| Non-JSON `200` (the SPA fallback `index.html` on an un-forwarded hosted path) | Hosted Studio before the deferred hosting release, or a wrong `VITE_MODEL_REGISTRY_API_BASE_URL` | `ErrorState` with `correlationId=null`; the message names the unexpected response and the local-proxy interim path; never data, never an empty list | run Studio locally through the dev proxy (section 6) or deploy the release with the hosting lines |
| `401 Unauthorized` | Missing, expired or invalid access token | `ErrorState` with the server reason and Retry; the session gate handles re-authentication on the next request | sign in again |
| Access change not visible | Role granted or removed while an old token is still held | the gate and API keep the old decision until a new token | sign in again and reload |
| `409` "already inactive/active" on state confirmation | Another admin changed the state in the meantime; or the profile was changed concurrently | screen `RefusalBanner` (`model-registry-state-error`) with `Conflict` and the correlation id; the profiles list refreshes to the new state | no action needed — the refreshed list shows the current state |
| A change made by another admin does not appear | There are no live updates on admin screens (no polling, no live subscription) | nothing changes until a read | re-open the screen or reload |

Correlation ids: every request carries a client-generated `X-Correlation-Id`,
and the API echoes the response header; the id rendered on an error or refusal
is the **response's** `X-Correlation-Id` (empty for a network failure and for a
non-JSON 200). Look up audit rows by correlation id with the delivered read
(operator, admin only):

```bash
# Recent role commands in the platform audit (action is an exact match):
curl -s "$ID_BASE/auditEntry?action=role.create&limit=20" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.createdAt) \(.actor) \(.action) target=\(.target) \(.outcome) \(.correlationId)"'
curl -s "$ID_BASE/auditEntry?action=role.update&limit=20" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | "\(.createdAt) \(.actor) \(.action) target=\(.target) \(.outcome) \(.correlationId)"'
```

or a read-only query on the shared cluster
(`SELECT action, target, outcome FROM identity_audit_entry WHERE correlation_id = '<x-correlation-id>'`,
and `model_registry_audit` for model-registry changes) through the `dsql_q`
helper from section 0. Studio emits no events for admin screens; a role, profile
or binding command triggers the delivered `ModelProfileStateChangeEvent` /
`AgentModelBindingChangeEvent` through the component's outbox after commit (the
hub sweeper recovers unpublished rows).

## 8. Accepted residuals and follow-ups (with owners)

| Id | Residual | Owner | Notes |
|---|---|---|---|
| TM-3 / R1 | Non-admin authenticated callers can read model-registry profiles and bindings directly from the delivered API | `solution-architect` | The delivered `readModelRegistry` permit allows authenticated reads per the model-registry spec; Studio narrows only the UI (admin-gated screen); no credential value is exposed (secret references only). A later policy decision (keep authenticated reads or narrow the permit) is out of this change. |
| R2 | Revoking the `admin` Cognito group takes effect only with a new access token (up to the access-token lifetime) | `solution-architect` | Delivered platform property (ADR-0024/0051); Cedar remains the fail-closed enforcement in the interim; the screen and this runbook say "sign in again". |
| R3 | The dev-proxy host guard accepts any `execute-api.us-east-2.amazonaws.com` subdomain (a developer could point it at another API Gateway in the region and send their dev bearer token there) | `technical-designer` | Dev-only, loopback-bound, explicit env var, not in the bundle. Always set `GALAXY_MODEL_REGISTRY_PROXY_TARGET` to the dev model-registry endpoint from `infra/cdk-outputs.dev.json` — **use the dev API endpoint**. |
| R5 | Direct API calls bypass CloudFront/WAF | platform property | The APIs enforce JWT + Cedar themselves; WAF is defense-in-depth for the browser edge only. |
| R6 | Platform/Cedar role names without a seeded `identity_role` row (`programManager`, `internalReadOnly`, `integrationEngineer`) are exposed to the same rename class as TM-1 if an admin creates a non-system role record with such a name and renames it | `solution-architect` (follow-up change) | Admin-only, deliberate action; never create or rename platform/Cedar role names from the Role definitions screen; the `identity-access` hardening that refuses renaming platform role names regardless of `is_system` is a later change (section 4). |
| A11Y-1 follow-up | The delivered `packages/ui-kit` `Modal`/`ConfirmAction` register no Radix `Dialog.Trigger`, so other callers (reference-data, order-operations, users-and-groups dialogs) keep the focus-return gap | ui-kit owners (later Studio rows 16+) | This change restores focus in `apps/studio` (`useDialogFocusReturn` + `components/ConfirmDialog.tsx`) and leaves `packages/ui-kit` unchanged; the ui-kit follow-up is recorded and not scheduled here. |

Resolved: **R4** (dev-seed preconditions) — the `admin` `identity_role` row is
seeded with `is_system = true` by this change's additive dev-seed task
(section 3); the profiles/bindings precondition stays a demo/runbook note.

## 9. Release ordering, operator gate and rollback

**Release ordering** (one change, additive on every edge):

1. **Studio app bundle first** — grouped navigation, the three routes and
   screens, client wiring, dev proxy, sign-out cache reset, tests/README. The
   app is deployable on its own; the hosted Studio serves identity-access
   screens as delivered, while model-registry data is shown from the locally run
   Studio through the dev proxy.
2. **Dev seed (`Galaxy-dev-Identity`)** — the bundled seed change re-runs the
   seed custom resource; it get-or-creates/`ensure_system_role`s the `admin`
   system role. Verify `GET /role` shows `admin` with `isSystem: true` (section
   3).
3. **Deferred hosting lines** — the additive prefix, Studio API pick, Studio
   runtime-config value, `galaxy.ts` wiring and `model-registry-stack.ts`
   `apiEndpoint` property; released only once the sibling features holding
   `infra/lib/web-hosting-stack.ts` and `infra/bin/galaxy.ts` have merged and
   the write scope is granted.
4. **Verification** — locally run Studio checks through the dev proxy (section
   6), then the hosted Studio verification after the hosting lines release,
   recorded in `factory/deploy-report.md`.

**Operator gate.** The only deployment operation in this change is the one
pre-approved dev release, run **exactly** as:

```bash
node scripts/release.mjs apply --target=dev
```

by `devops-engineer` once the deploy stage is assigned (evidence check) and both
code and security reviews are PASS. Exit 0 = released and smoke-tested (then
`node scripts/smoke-test.mjs` reports pass); exit 1 = deploy or smoke failure
routed to its owner; exit 3 = safety stop — report BLOCKED with the printed
reason and leave dev untouched. No other deployment command form is used.
Preflight (not deployment, run from the checkout root):
`npm run synth --workspace @galaxy/infra` is cdk-nag clean. Dev teardown is
human-only.

**Rollback guidance.**

- **App:** redeploy the previous Studio bundle release. The change is additive
  routes, navigation entries and screens and changes no API, contract or data;
  the previous bundle restored removes the three admin routes and the grouped
  navigation.
- **Infrastructure:** the deferred hosting lines are additive distribution rules
  (one forwarding prefix, one API-pick entry, one runtime-config value) plus the
  read-only `apiEndpoint` property; the previous infrastructure release removes
  them. No origin, CSP entry, IAM role, secret or resource was added, so nothing
  else needs reverting.
- **Seed:** the `admin` role row is a get-or-create/`ensure_system_role` insert
  and the seed is idempotent; the row stays valid across releases, and a re-run
  inserts nothing twice. Do not delete or rename the row by hand.
- **No data rollback exists:** no table, migration or data is rewritten by this
  change; a role, profile or binding command is an ordinary platform write and
  is undone through the screen/API (edit or deactivate), not a rollback step.
  Removing the additive forwarding lines only makes the hosted model-registry
  reads fail closed into the retryable error state (it never opens anything) and
  must never be "fixed" by widening a Cedar permit.

## 10. Local checks (from the checkout root)

| Command | What it proves |
|---|---|
| `npm run lint -w apps/studio` | Studio ESLint clean |
| `npm run typecheck -w apps/studio` | Studio `tsc --noEmit` strict, no `any` |
| `npm run test -w apps/studio` | Studio Vitest + Testing Library + axe suites (includes `adminNavigation`, `adminAccessibility` 57/57, `roleDefinitionsScreen`, `modelRegistryScreen`, `auditTrailScreen`, `adminCommands`, `modelRegistryProxy`, `sessionCache`, the delivered suites) |
| `npm run build -w apps/studio` | Studio TypeScript + Vite build; the three admin screens build as lazy chunks; no proxy in the bundle |
| `npm test --workspace @galaxy/infra -- --runInBand test/web-hosting-stack.test.ts` | six Studio forwarded paths, three Portal paths, `VITE_MODEL_REGISTRY_API_BASE_URL: '/'` in Studio's runtime config, CSP/Portal/no-new-resource assertions, `modelRegistry.apiEndpoint` on the stack |
| `npm run synth --workspace @galaxy/infra` | infra synth preflight is cdk-nag clean (not a deployment) |
| `uv run --directory infra/lambda/seed pytest tests -q` | `admin` seeded as `is_system = True` with the canonical description, idempotent re-run, existing-row convergence |
| `uv run --directory infra/lambda/seed ruff check .` | seed ruff clean |
| `uv run --directory infra/lambda/seed mypy src` | seed source type-check clean (`--strict` per `pyproject.toml`) |
| `npx openspec validate harden-studio-shell-and-admin --strict` | the change validates strictly |
| `node scripts/release.mjs apply --target=dev` | **deploy-stage operator gate** — the one pre-approved dev release (not a local check) |
| `node scripts/smoke-test.mjs` | post-release smoke test run after exit 0 of the release (operator gate) |
