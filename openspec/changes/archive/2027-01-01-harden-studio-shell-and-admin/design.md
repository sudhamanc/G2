# Design

## Context

See `proposal.md` — Why. This section records only the delivered state and the
constraints that shape the approach.

**Delivered Galaxy Studio (`apps/studio`).** A React 19 + Vite SPA on TanStack
Router (code-based route tree, `src/router.tsx`) and TanStack Query, hosted on
CloudFront behind one WAF web ACL (ADR-0048). It has an authenticated shell
(`src/routes/RootLayout.tsx`) with a flat primary navigation, an index redirect
to `/operations/reference-data`, and the delivered screens: reference data, the
three order-operations routes, the umbrella cockpit, dead letter and Users and
groups (`/admin/users-and-groups`). `src/components/RoleGate.tsx` renders the
shared `AccessRefused` from `src/lib/roles.ts` role sets read from the access
token's `cognito:groups` claim (`useRoles`); the API's Cedar decisions remain
the enforcement (ADR-0024, ADR-0051). Screens are built from `packages/ui-kit`
(`DataTable`, `ConfirmAction`, `EmptyState`, `ErrorState`, `AccessRefused`,
`Skeleton`, `Modal`) and the generated `packages/api-clients` clients wired in
`src/lib/api/clients.tsx` (a fetch wrapper that adds `Authorization` and
`X-Correlation-Id` and maps non-2xx responses to the TMF error via
`src/lib/api/errors.ts`).

**Delivered APIs consumed unchanged.**

- `identity-access` (`/tmf-api/identityAccessManagement/v1`, TMF672 shapes,
  `contracts/openapi/identity-access.yaml`): `role` list/create/item/patch and
  `auditEntry` list (actor, action, outcome, `createdFrom`, `createdTo` filters,
  `offset`/`limit`, newest first)/item. Role reads/writes and audit reads are
  admin-only (admin blanket + `manageIdentity`); `POST /role` and
  `PATCH /role/{id}` require `Idempotency-Key`; `PATCH` is merge-patch; a
  system role's `name` is not changeable; role creates get-or-create the backing
  user-pool group.
- `model-registry` (`/tmf-api/modelRegistryManagement/v1`, internal TMF630-style
  API, `contracts/openapi/model-registry.yaml`): `modelProfile`
  list/create/get/patch/activate/deactivate/test/resolve,
  `agentModelBinding` list/create/get/patch/delete, `registryAuditEntry`
  list/get. Mutations are admin-only (`manageModelProfile`,
  `manageAgentModelBinding`, admin blanket), reads and resolution are available
  to any authenticated caller; `POST`, `PATCH`, activate and deactivate require
  `Idempotency-Key`, the connectivity test (`POST /modelProfile/{id}/test`)
  requires none; profile and binding mutations write change + audit row +
  outbox row in one DSQL transaction and publish `ModelProfileStateChangeEvent`
  / `AgentModelBindingChangeEvent` after commit via the event hub (the hub
  sweeper recovers unpublished rows). Secret references are validated against
  the deployed `galaxy-model-` prefix; credential values are refused; no
  credential value is ever returned or audited. The generated
  `createModelRegistryClient` exists in `packages/api-clients` but Studio does
  not wire it yet.
- Hosting (ADR-0048): the Studio distribution forwards `identityAccess`,
  `orchestration`, `productOrdering`, `productCatalog` and `serviceCatalog`
  paths and writes `window.__GALAXY_CONFIG__` with
  `VITE_IDENTITY_ACCESS_API_BASE_URL: '/'`. It does **not** forward
  `/tmf-api/modelRegistryManagement/*`. No API sends CORS headers; the Vite dev
  server proxies `/tmf-api/event` to a guarded event-hub origin
  (`vite.proxy.ts`).

**Constraints that shape the approach.**

- Writes are `apps/studio/**`, tests and docs, plus the additive dev-seed task
  (`infra/lambda/seed/**`, TM-1) and the group of deferred hosting lines
  (Configuration › Seed task and Deferred hosting task) — each requested with
  its own write-scope grant at plan time; no contract, event, schema/migration,
  service, simulator, agent, `packages/ui-kit`, `packages/api-clients`,
  `package.json` or lockfile change (proposal Impact / Out of scope).
- AGENTS.md §8.6: the UI is never the enforcement; the policy service decides and
  fails closed. AGENTS.md §8.2: `Idempotency-Key` on every command, duplicates
  return the original result. AGENTS.md §7: us-east-2 only, no VPC/NAT, Free-plan
  services, no always-on charge, tags via the existing aspect.
- The admin authority is a Cognito group claim, which refreshes only with a new
  access token; the group-admin authority of Users and groups is data and keeps
  its delivered server-side probe (ADR-0051).
- **Seed reality (spec-validation advisory VS-6; threat-model TM-1):** the dev
  seed creates the `customerProjectManager` `identity_role` row (as a system
  role) and per-component seeds add `orderOperations`, `eventOperator`,
  `catalogManager` and `serviceDesigner`, but the delivered seed creates **no
  `admin` `identity_role` row**, and the model-registry stack has **no seed
  resource**, so no profiles or bindings exist in a freshly seeded dev
  environment. The `admin` role is a **seeded system role**, never created from
  the Role definitions screen: the delivered `POST /role` cannot set `is_system`
  (`roles.py` insert omits it; the column default is `false`,
  `0001_identity_role.sql`), so a screen-created `admin` row would be non-system,
  shown as renamable, and a rename renames the backing `admin` Cognito group and
  removes the `admin` claim from every administrator (`adminFullAccess` requires
  `principal.roles.contains("admin")`) — locking out every admin with no
  in-product recovery (threat-model TM-1). The same caution applies to any role
  name that is a platform/Cedar role name. This change adds an additive dev-seed
  task that seeds the `admin` row with `is_system = true` and description
  "Platform administrator — sees all customers and all admin APIs." (see
  Configuration › Seed task — `admin` system role), records the later
  `identity-access` hardening for `solution-architect`, and the demo, runbook and
  design state the preconditions and the out-of-band `admin` Cognito-group
  recovery.

## Goals / Non-Goals

**Goals:**

- One source of truth for "which Studio entry opens which address for which
  cast of roles", used by both the grouped navigation and the route guards, so
  the navigation and the guards cannot drift.
- Every Studio screen opens directly from its own address, and the three admin
  screens are reachable only by a caller whose token carries the `admin` claim,
  with zero requests issued on a gate miss.
- The Role definitions, Model registry and Audit trail screens use the
  delivered generated clients and `ui-kit` components unchanged, render every
  documented state (loading, empty, refused, failed with correlation id and
  retry), and send idempotent commands.
- A measurable budget for first read, bundle weight and cost; no new AWS
  resource and an idle cost that stays near zero.
- The hosted Studio's model-registry path is planned as this change's last
  infrastructure task, with a documented interim local-proxy path.

**Non-Goals:**

- Any change to `contracts/**`, events, data models, services, simulators,
  agents, MCP tool exposure, `packages/ui-kit`, `packages/api-clients`,
  `package.json` or lockfiles.
- Live updates (AppSync channels) for admin screens; screens read on open and
  after their own changes.
- Profile deletion or binding removal, user/group/customer-assignment
  management, role assignment on users, and roadmap rows 16–19 screens.
- A new shared package, a new layout primitive, or a redesign of the delivered
  shell's look beyond grouping the navigation.
- A new test double, simulator or AWS resource.

## Decisions

**D1 — Data-driven grouped navigation + matching route guards.** A single
module in `apps/studio/src/lib/` defines the navigation entries with their
address, area (`operations`, `admin`), and the role set that may see them;
`lib/roles.ts` gains `ADMIN_ROLES = [ROLES.admin]` beside the delivered role
sets. `RootLayout` renders two areas (Operations: Reference data, Orders,
Umbrella orders, Fallout, Dead letter; Admin: Users and groups, Role
definitions, Model registry, Audit trail) filtering entries by the session's
`useRoles()`. Each of the three new routes mounts the screen inside
`<RoleGate roles={ADMIN_ROLES}>`; the gate wraps the screen so gated children
never mount and issue no request. *Alternatives rejected:* per-screen ad hoc
role checks (drift between nav and guard); hiding the admin routes from the
route tree (the spec requires direct addresses); gating with the delivered
server authority probe (admin is a token claim, not data; a probe adds a request
and an identity-access resource that does not exist); leaving the UI ungated
and relying on API 403 (a non-admin would issue admin reads and see a refusal
after loading, violating "issues no request").

**D2 — Admin gate is a claim affordance; policy stays the enforcement.** The
admin screens gate on the `admin` Cognito group in the access token, exactly as
the delivered order-operations and dead-letter screens do. A gate miss shows
`AccessRefused` naming the platform admin role and no data. A platform 403
renders `AccessRefused` with the TMF reason and correlation id and clears cached
data. An access change takes effect when the caller holds a new access token
(sign in again), because the claim updates only then — the screen, spec and
runbook say so. *Alternatives rejected:* caching the claim or probing the server
per navigation (adds a request and still needs a token refresh); relying on
token-expiry UX changes (out of scope).

**D3 — Model registry screen is admin-gated in Studio although the API permits
authenticated profile reads.** The screen sits in the Admin area and is gated on
`admin`; the narrowing is UI-only and changes no API policy. *Alternatives
rejected:* showing profiles to every signed-in caller (contradicts the roadmap
demo statement that non-admins cannot see admin screens); tightening the API
reads (contract change, out of scope). A non-admin calling the API directly can
still read profiles and bindings — that is the delivered behaviour and is
recorded for the security reviewer.

**D4 — One screen-state pattern per screen, built from delivered `ui-kit`
components.** Each new screen is a self-contained feature component that renders
one of: gate refusal (`RoleGate`), loading skeleton, empty state, error state
with correlation id and a retry that re-reads only the failed interface, or the
data table. Lists and forms read and write through TanStack Query (`retry:
false` inherited, no polling, no live subscription) on the generated clients;
query keys invalidate after an accepted mutation and after a 409/400 refusal
that requires a refresh. The Audit trail screen keeps two independent list
states (platform audit entries and model-registry audit entries) so one failing
read keeps the other's entries and retries alone. *Alternatives rejected:* a
new generic `ScreenState` component in `packages/ui-kit` (out of write scope;
would change a shared package); a global store (unnecessary; the delivered
per-feature query modules work).

**D5 — Command idempotency is held per submission.** Every command control mints
one key with the delivered `idempotencyKey()` helper when the submission or the
confirmation is made, keeps it with the form/confirmation state, and reuses it
on every retry of the same submission; a user-edited resubmission is a new
submission and gets a new key. The connectivity test sends no key. The delivered
idempotency gate returns the stored original response on a duplicate and does
not consume a key on a failed command. *Alternatives rejected:* a key per click
(a retry would send a second key and could apply the change twice); a
component-level key per screen (a retry after an edit would replay the old
submission).

**D6 — Wire the existing generated model-registry client the same way as the
other Studio clients.** `src/lib/api/clients.tsx` gains
`MODEL_REGISTRY_TMF_BASE = '/tmf-api/modelRegistryManagement/v1'` and a
`modelRegistry` client from `createModelRegistryClient`; the address comes from
`VITE_MODEL_REGISTRY_API_BASE_URL` (build environment, overridden by
`window.__GALAXY_CONFIG__`, empty meaning same-origin), as
`VITE_IDENTITY_ACCESS_API_BASE_URL` does today. No new dependency and no change
to `packages/api-clients`. *Alternatives rejected:* a null client when unset
(the event-hub pattern; the proposal fixes empty = same-origin for this client);
a hand-written fetch (contract-first, §8.1).

**D7 — A guarded local dev proxy path for `/tmf-api/modelRegistryManagement`.**
`vite.config.ts` adds a proxy entry beside `/tmf-api/event`; its target comes
from a non-`VITE_` variable (`GALAXY_MODEL_REGISTRY_PROXY_TARGET`) resolved by a
guard module that accepts only `https://` origins under
`execute-api.us-east-2.amazonaws.com` with no userinfo, path, query or hash, and
refuses to start the dev server on an invalid value. The proxy exists only in
`vite dev` and never in the build. *Alternatives rejected:* CORS on the model
registry API (changes a stack and widens browser destinations; ADR-0048);
commit a dev API host into the bundle (leaks an endpoint and cannot be
overridden); no proxy (a locally run Studio could not reach the dev API).

**D8 — Deferred hosting lines are the change's last infrastructure task.** The
hosted Studio reaches the model-registry API only after
`infra/lib/web-hosting-stack.ts` adds a `modelRegistry` prefix
(`/tmf-api/modelRegistryManagement/*`) to the forwarding map, includes it in
Studio's API pick and sets `VITE_MODEL_REGISTRY_API_BASE_URL: '/'` in Studio's
`runtimeConfig`, and `infra/bin/galaxy.ts` passes the model-registry API
endpoint into the `WebHostingStack` `apis`. The files are held by other
in-flight features until they merge, so the task is planned last and its write
scope requested at plan time. This applies ADR-0048 (an app forwards the TMF
paths it calls on its own distribution); it adds no resource, no origin and no
charge. Until it releases, the model-registry screen is shown from a locally run
Studio through the dev proxy (D7), and the demo and runbook say so. *Alternatives
rejected:* calling the API cross-origin (CORS, ADR-0048 rejected); a second
distribution or host (new resource and charge); shipping without the task and
dropping the hosted swap from the demo (the roadmap goal requires the hosted
swap path before demo).

**D9 — Consume only delivered operations; render the server's text verbatim.**
The screens call the operations listed under "Events and interfaces" with
generated types; they add no client-side rule where the spec expects the
platform's answer (a missing base URL, a fallback cycle, a duplicate profile, a
duplicated role name are all server refusals rendered from the response). Only
the blank role name is rejected before a request, as the spec requires. The
spec-validation advisory VS-5 (three scenario message fixtures differ from the
delivered wording) is handled by asserting the rendered server reason, message
and correlation id rather than the literal fixture strings.

**ADR record.** No new ADR is required: this change introduces no new service,
resource, pattern, dependency or deviation from AGENTS.md §2, §5 or §7. It
applies accepted ADR-0048 (same-origin CloudFront hosting and path forwarding),
ADR-0051 and ADR-0024 (UI gate by the `cognito:groups` claim with the Cedar
decision as enforcement; data-based authority keeps its server probe), and
ADR-0021 / ADR-0022 (the audit trails are append-only component-owned
collections, read-only to Studio).

## Risks / Trade-offs

- **[Hosted Studio reaches no model-registry data until the deferred task
  releases]** → the deferred task is planned last with its write-scope grant; the
  demo and runbook use a locally run Studio through the dev proxy; the release
  that deploys the forwarding lines verifies the hosted swap before the demo.
- **[The unforwarded path on hosted Studio returns the SPA fallback, not a 404]**
  → a same-origin model-registry read on an un-forwarded distribution returns
  `index.html` with 200; the screen must surface a non-JSON success as a
  retryable error state, never as data or an empty list. The hosting task removes
  the condition.
- **[Dev seed has no `admin` role record and no profiles or bindings — TM-1]** →
  the `admin` `identity_role` row is **seeded as a system role** (`is_system =
  true`, description "Platform administrator — sees all customers and all admin
  APIs.") by this change's additive dev-seed task (Configuration › Seed task —
  `admin` system role), and is **not created from the Role definitions screen**:
  the delivered `POST /role` writes `is_system` = the column default `false`, so
  a screen-created `admin` row would be non-system and its name editable;
  renaming it renames the backing `admin` Cognito group (`roles.py` rename
  sequence) and `adminFullAccess` requires `principal.roles.contains("admin")`,
  locking out every administrator with no in-product recovery. The demo and
  runbook rely on the seeded system `admin` row (or the seed task run on dev) and
  never create `admin` from the screen; the same note applies to any platform or
  Cedar role name (`programManager`, `internalReadOnly`, `integrationEngineer`).
  The demo's profiles (`reasoning`, `fast`) and the `order-intake` binding are
  created through the screen or API before the Act 5 swap. The seeded `admin`,
  `customerProjectManager` and per-component rows remain the data the Role
  definitions screen lists.
- **[TM-1 follow-up — `identity-access` must refuse renames of platform role
  names regardless of `is_system` (later change, owner `solution-architect`)]** →
  today `roles.py` applies `name` for any non-system row and renames the backing
  Cognito group; a non-system record whose name collides with a platform/Cedar
  role name (e.g. `programManager`, `internalReadOnly`, `integrationEngineer`)
  is renamable and would rename the platform group. This change cannot touch
  `services/**`: the UI keeps the system-role name read-only, relies on the
  delivered server refusal for a system role's name (`roles.py` skips `name` when
  `is_system`), and the seed task makes `admin` a system role. The server-side
  hardening (refuse renaming a role whose name is a platform/Cedar role name or
  whose backing Cognito group is platform-seeded, in `identity-access`, with a
  spec/contract update if needed) is recorded as a later change owned by
  `solution-architect`; the roadmap is not edited here.
- **[TM-2 — the in-memory query cache is not cleared on sign-out]** → the
  delivered `AuthProvider.signOut` clears tokens and user only; the whole
  TanStack Query cache is cleared when `useAuth().status` becomes `signedOut` by
  `SessionCacheReset` rendered in `AppInner` (Integration › Sign-out cache reset),
  listed in the file inventory with its component test (`sessionCache.test.tsx`).
  Admin rows (roles, profiles incl. secret references, bindings, audit rows) do
  not remain in the JS heap for the next caller on a shared tab.
- **[TM-3 accepted residual — non-admin authenticated reads of model-registry
  configuration]** → the delivered `readModelRegistry` Cedar permit allows any
  authenticated principal (User or Client) to read profiles and bindings, as the
  model-registry contract and spec require; Studio narrows only the UI (D3). No
  credential value is exposed (secret references only). Accepted for this change
  and recorded with owner `solution-architect` for a later policy decision (keep
  authenticated reads per spec, or narrow the permit in a separate change); full
  model in `factory/threat-model.md` §7 TM-3 and §8 R1.
- **[Admin access changes lag by a token]** → removal or grant of the `admin`
  Cognito group takes effect on the next access token; the screen, demo and
  runbook state "sign in again". The API 403 remains the fail-closed enforcement
  in the interim.
- **[Model registry gate is narrower than API reads]** → a non-admin calling the
  API directly can read profiles and bindings; the screen gate is not
  enforcement. Recorded for the security reviewer; the API policy is unchanged
  by scope.
- **[Role name changes touch the backing Cognito group]** → renaming a
  non-system role renames its group (delivered handler); the screen edits role
  records only, is admin-gated, and renders the platform's 409/400 verbatim.
  The `admin` role is a seeded system role whose name the screen shows read-only
  (no input control) and whose rename the delivered server refuses
  (`is_system`); the lockout consequence of a non-system `admin` row and the
  follow-up `identity-access` hardening for platform role names are recorded
  above (TM-1). Assignment of roles to users stays in Users and groups.
- **[Audit collections can be large]** → the screen reads a bounded newest-first
  page with server-side filters (`offset`/`limit`), so the showcase volume
  (thousands of rows) stays fast; no client-side unbounded fetch. The
  platform audit collection's growth is the delivered component's concern.
- **[Spec wording enumerates nav entries in an order that is not the grouped
  rendering order]** → the Admin scenario lists Users and groups before the
  operations entries; the grouped shell renders the Operations area then the
  Admin area. Tests assert presence/absence and Admin-area membership, not the
  enumeration order of the scenario sentence (advisory to the planner and test
  engineer).
- **[Message fixtures drift from delivered wording (VS-5)]** → tests assert the
  server's rendered reason, message and correlation id; the screen never hard-codes
  refusal text for server refusals.
- **[No live updates on admin screens]** → a change made by another admin
  elsewhere appears on reload/re-open; accepted (proposal out of scope) and
  stated in the runbook.
- **[A cached connectivity result is not a liveness guarantee]** → the result
  names the tested profile and test time; the screen runs the probe only when
  asked and never changes stored configuration.
- **[A11Y-1 — delivered `ui-kit` dialogs do not return focus to their trigger]** →
  Radix `DialogContentModal.onCloseAutoFocus` focuses
  `context.triggerRef.current`, which is set only by `Dialog.Trigger`; the
  delivered `Modal` (controlled open, no `Dialog.Trigger`) and `ConfirmAction`
  (own trigger outside `Dialog.Root`, no `onOpenChange`/trigger prop) never
  register one, so focus falls to `<body>`. This change cannot edit
  `packages/ui-kit` (proposal Out of scope; roadmap row 15), so `apps/studio`
  restores focus itself: `useDialogFocusReturn` (the screen captures the trigger
  in its open handler and refocuses it on close) and the local `ConfirmDialog`
  built on the delivered `Modal` for the activate/deactivate confirmations (UI ›
  Dialog focus return; task-level notes name the fix task's five files and write
  scope). The three red focus-return tests in `adminAccessibility.test.tsx` turn
  green with that fix task and the 54 green tests stay green; the delivered
  reference-data and order-operations callers keep the gap (no delivered
  assertion changes). The underlying ui-kit gap (add `Dialog.Trigger`/trigger
  ref or an `onOpenChange` + `onCloseAutoFocus`/trigger prop to `Modal` and
  `ConfirmAction`) is recorded as a follow-up for the ui-kit owners in the later
  Studio rows (16+) and is **not** scheduled in this change.

## Migration Plan

No schema, contract, event or data migration. Delivery order:

1. Studio app changes (navigation grouping, role constant, three routes and
   screens, client wiring, dev proxy, sign-out cache reset, Studio tests) —
   deployable on its own; the hosted Studio reaches no model-registry data but
   the existing screens behave as delivered.
2. Additive dev-seed task (TM-1) with its write-scope grant: seed the `admin`
   `identity_role` row as a system role (Configuration › Seed task — `admin`
   system role); run it on dev before the demo so the Role definitions screen
   lists `admin` as a system role and never creates it from the screen.
3. Deferred infrastructure task (D8) once the holding features merge and the
   write scope is granted: forwarding prefix, Studio API pick, Studio
   runtime-config address, `galaxy.ts` wiring, infra stack test assertions.
4. Tests (component, contract, integration, security, seed, e2e) and docs
   (`docs/demo/harden-studio-shell-and-admin.md`,
   `docs/runbooks/studio-shell-and-admin.md`) with the seed/demo preconditions
   (seeded system `admin` role, never created from the screen), the out-of-band
   `admin` Cognito-group recovery note and the locally run Studio path.
5. Deploy to dev through the release flow; run the seed task, verify the hosted
   swap path and the locally run path.

Rollback: the app rollback is the previous Studio bundle release (the change
adds routes and navigation entries only and changes no API); the infrastructure
lines are additive distribution rules, rolled back by the previous
infrastructure release; the seed row is a get-or-create insert (re-running the
seed is idempotent, and the `admin` row stays valid). No data is rewritten, so
no data rollback exists.

## Open Questions

- The exact write-scope grant and release slot for the deferred hosting task
  depend on the sibling features that hold `infra/lib/web-hosting-stack.ts` and
  `infra/bin/galaxy.ts`; the design and the task content are the same either
  way. Resolved at plan time by the supervisor.
- The exact write-scope grant and run slot for the additive dev-seed task
  (`infra/lambda/seed/src/galaxy_seed/seed.py`, `store.py` if the existing-row
  correction is taken, `infra/lambda/seed/tests/test_seed.py`) may be held by a
  sibling feature changing the seed; request the write scope at plan time and
  run the task on dev before the demo. Resolved at plan time by the supervisor.
- The TM-1 follow-up `identity-access` hardening (refuse renaming platform role
  names regardless of `is_system`) is out of this change's scope (no `services/**`
  write); it is recorded for `solution-architect` as a later change and does not
  block this change's LLD or build.

## High-level design

### Component view

Yellow = new; blue = delivered element extended or wired by this change; green =
delivered, unchanged.

```mermaid
flowchart LR
    subgraph Actors["Actors"]
        ADM["Platform admin<br/>cognito:groups holds admin"]
        NONADM["Signed-in caller without admin<br/>catalog manager, order operations, event operator"]
    end

    subgraph Studio["apps/studio — Galaxy Studio SPA"]
        SHELL["RootLayout shell<br/>primary nav grouped into<br/>Operations area and Admin area"]
        NAVDEF["Navigation entries + role sets<br/>one source for nav and guards"]
        GATE["RoleGate<br/>cognito:groups + AccessRefused"]
        ROLES["Role definitions screen<br/>/admin/roles"]
        REG["Model registry screen<br/>/admin/model-registry"]
        AUDIT["Audit trail screen<br/>/admin/audit"]
        STATE["Screen states<br/>Skeleton, EmptyState, ErrorState, AccessRefused, ConfirmAction, DataTable"]
        CLIENTS["ClientsProvider<br/>identity-access + model-registry clients"]
        STATE --> SHELL
        SHELL --> NAVDEF
        SHELL --> GATE
        GATE --> ROLES
        GATE --> REG
        GATE --> AUDIT
        ROLES --> CLIENTS
        REG --> CLIENTS
        AUDIT --> CLIENTS
        ROLES --> STATE
        REG --> STATE
        AUDIT --> STATE
    end

    subgraph Edge["Delivery edge"]
        CF["CloudFront Studio distribution<br/>same-origin /tmf-api paths<br/>forwarding list extended by deferred task"]
        PROXY["Vite dev proxy<br/>/tmf-api/modelRegistryManagement<br/>local dev only"]
        WAF["Web ACL, existing"]
    end

    subgraph Backend["component APIs, unchanged"]
        IAAPI["identity-access HTTP API<br/>/tmf-api/identityAccessManagement/v1"]
        MGAPI["model-registry HTTP API<br/>/tmf-api/modelRegistryManagement/v1"]
        IAL["identity-access Lambda<br/>role, auditEntry handlers"]
        MGL["model-registry Lambda<br/>modelProfile, agentModelBinding, registryAuditEntry handlers"]
        POL["Verified Permissions policy store<br/>admin actions, fail closed"]
    end

    subgraph Data["Aurora DSQL shared cluster"]
        IAT[("identity_role<br/>identity_audit_entry")]
        MGT[("model_registry_profile<br/>model_registry_binding<br/>model_registry_audit, model_registry_outbox")]
    end

    subgraph Plat["Platform services"]
        SEC["Secrets Manager<br/>galaxy-model-* secret references"]
        HUB["event-hub publish API + EventBridge bus<br/>existing subscribers"]
    end

    ADM --> SHELL
    NONADM --> SHELL
    CLIENTS --> CF
    CLIENTS -.-> PROXY
    CF --> IAAPI
    CF --> MGAPI
    PROXY --> MGAPI
    IAAPI --> IAL
    MGAPI --> MGL
    IAL --> POL
    MGL --> POL
    IAL --> IAT
    MGL --> MGT
    MGL --> SEC
    MGL --> HUB
    WAF -.-> CF

    classDef clsNew fill:#fff8e1,stroke:#f57f17,color:#4a2c00
    classDef clsExt fill:#e3f2fd,stroke:#1565c0,color:#0d2a4a
    classDef clsOld fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    class ROLES,REG,AUDIT,NAVDEF,STATE,PROXY clsNew
    class SHELL,CLIENTS,CF clsExt
    class ADM,NONADM,GATE,IAAPI,MGAPI,IAL,MGL,POL,IAT,MGT,SEC,HUB,WAF clsOld
```

`Skeleton`, `EmptyState`, `ErrorState`, `AccessRefused`, `ConfirmAction` and
`DataTable` are delivered `packages/ui-kit` components used unchanged; the
screen-state assembly is local to `apps/studio`. No AWS resource is new; the
Studio distribution, both component APIs, the shared DSQL cluster, Secrets
Manager, Verified Permissions and the event hub are delivered and untouched.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | Interface or resource | TMF API / resource | Capability |
|---|---|---|---|---|
| `apps/studio` shell (`RootLayout`, `router.tsx`, `lib/`) | Group the primary navigation into Operations and Admin areas; one entry/role definition used by nav and guards; add the three admin routes; keep the index redirect and 404 | Routes `/admin/roles`, `/admin/model-registry`, `/admin/audit`; nav entries and area grouping | — | `studio` |
| `apps/studio` RoleGate + `lib/roles.ts` | Gate the three screens on the `admin` claim; name the required role on refusal; issue no request on a miss; map a 403 to `AccessRefused` with reason and correlation id | `ADMIN_ROLES` role set; `<RoleGate>` | — | `studio` |
| `apps/studio` Role definitions screen | List roles (name, description, system flag); create a role; update description and a non-system role's name; system role name read-only; blank name rejected before a request | `GET/POST /role`, `GET/PATCH /role/{id}` | TMF672 `role` (delivered) | `studio` (consumes `identity-access`) |
| `apps/studio` Model registry screen | List profiles and bindings; create/edit profiles (name and state read-only in edit); confirmed activate/deactivate; connectivity test result; bind/rebind from active profiles; secret reference shown as text, no credential field | `GET/POST/PATCH /modelProfile`, `POST /modelProfile/{id}/activate`, `POST /modelProfile/{id}/deactivate`, `POST /modelProfile/{id}/test`, `GET/POST/PATCH /agentModelBinding` | `model-registry` resource family `modelProfile`, `agentModelBinding` (delivered, internal TMF630-style) | `studio` (consumes `model-registry`) |
| `apps/studio` Audit trail screen | List and filter platform audit entries newest first, inspect one entry; list model-registry audit entries with changed-field old/new values; per-list loading/empty/error/retry | `GET /auditEntry`, `GET /auditEntry/{id}`, `GET /registryAuditEntry` | TMF672 `auditEntry` (delivered); `registryAuditEntry` (delivered) | `studio` (consumes `identity-access`, `model-registry`) |
| `apps/studio` client wiring (`lib/api/clients.tsx`, `App.tsx`, `lib/auth/config.ts`) | Add the model-registry client from the existing generated factory; address from build env overridden by runtime config, empty = same-origin; keep the auth + correlation-id fetch wrapper | `MODEL_REGISTRY_TMF_BASE`, `modelRegistry` client, `VITE_MODEL_REGISTRY_API_BASE_URL` | — | `studio` |
| `apps/studio` dev proxy (`vite.config.ts`, `vite.proxy.ts`) | Local dev only: forward `/tmf-api/modelRegistryManagement` to a guarded dev API origin | `GALAXY_MODEL_REGISTRY_PROXY_TARGET` | — | `studio` (dev tooling) |
| `packages/api-clients` (unchanged) | Generated identity-access and model-registry clients and types consumed as delivered | `createIdentityAccessClient`, `createModelRegistryClient` | — | — |
| `packages/ui-kit` (unchanged) | Delivered screen components and `AccessRefused` rendered as delivered | `DataTable`, `ConfirmAction`, `EmptyState`, `ErrorState`, `AccessRefused`, `Skeleton`, `Modal` | — | — |
| `identity-access` (unchanged) | Serve `role` and `auditEntry`; admin-only policy; idempotent role commands; append role and audit rows in one transaction | `/tmf-api/identityAccessManagement/v1` | TMF672 `role`, `auditEntry` | `identity-access` |
| `model-registry` (unchanged) | Serve profiles, bindings, connectivity test and registry audit; admin-only mutations, authenticated reads; write change + audit + outbox in one transaction and publish after commit | `/tmf-api/modelRegistryManagement/v1` | `modelProfile`, `agentModelBinding`, `registryAuditEntry` | `model-registry` |
| CloudFront hosting (deferred task) | Forward `/tmf-api/modelRegistryManagement/*` from the Studio distribution and set Studio's model-registry address to same-origin | `infra/lib/web-hosting-stack.ts`, `infra/bin/galaxy.ts` | — | `studio` |
| Event hub + outbox sweeper (unchanged) | Deliver `ModelProfileStateChangeEvent` / `AgentModelBindingChangeEvent` to existing subscribers; republish unpublished outbox rows | EventBridge bus, TMF688 | TMF688 event delivery | `event-hub` |

### Route map, navigation grouping and role gating

| Address | Screen | Area | Shown to | Guard |
|---|---|---|---|---|
| `/` | redirect to `/operations/reference-data` | — | every signed-in caller | delivered |
| `/operations/reference-data` | Reference data (delivered) | Operations | every signed-in caller | delivered |
| `/operations/orders` | Orders (delivered) | Operations | `orderOperations` or `admin` | delivered |
| `/operations/orders/$orderId` | Order detail (delivered) | Operations | `orderOperations` or `admin` | delivered |
| `/operations/umbrella-orders` | Umbrella orders (delivered) | Operations | `orderOperations` or `admin` | delivered |
| `/operations/fallout` | Fallout queue (delivered) | Operations | `orderOperations` or `admin` | delivered |
| `/operations/dead-letter` | Dead letter (delivered) | Operations | `eventOperator` or `admin` | delivered |
| `/admin/users-and-groups` | Users and groups (delivered) | Admin | every signed-in caller; server-side authority probe inside (ADR-0051) | delivered probe |
| `/admin/roles` | Role definitions (new) | Admin | `admin` only | `RoleGate [admin]` |
| `/admin/model-registry` | Model registry (new) | Admin | `admin` only | `RoleGate [admin]` |
| `/admin/audit` | Audit trail (new) | Admin | `admin` only | `RoleGate [admin]` |
| `$` (catch-all) | Not found (delivered) | — | every signed-in caller | delivered |

- **Navigation grouping:** Operations area = Reference data, Orders, Umbrella
  orders, Fallout, Dead letter; Admin area = Users and groups, Role definitions,
  Model registry, Audit trail. A catalog manager sees Reference data and Users
  and groups; an order-operations user adds Orders, Umbrella orders and Fallout;
  an event operator adds Dead letter; an admin sees all nine. Every entry links
  to its own address; the screen is reachable only by its address, never by
  in-screen state.
- **Role gating:** the session's `cognito:groups` claim is normalised to canonical
  roles (`rolesOfGroups`) and compared against the role set attached to each
  entry and to each `RoleGate`. The nav and the guard read the same entry
  definition. A gate miss renders the shared `AccessRefused` naming the required
  role and the gated child never mounts, so no read is issued. The API policy is
  the enforcement; a 403 from any read or command renders `AccessRefused` with
  the reason and correlation id and clears the screen's data.
- **ScreenState / RoleGate pattern:** `RoleGate` wraps the screen; inside,
  `useQuery`/`useMutation` drives one of loading (`Skeleton`), error
  (`ErrorState` with correlation id and retry), empty (`EmptyState`), data
  (`DataTable` + form dialogs), or access refused (`AccessRefused` from a 403).
  The Audit trail screen holds two independent list states. A mutation shows a
  refusal banner (400/409: reason, message, correlation id) or an error state
  (503: correlation id, retry keeping the form values and the same
  `Idempotency-Key`), then refreshes the affected list.

### Key flows

**Flow 1 — sync path: admin reads the Model registry and swaps a profile (the
Act 5 rebind).**

```mermaid
sequenceDiagram
    actor Admin as Platform admin (browser)
    participant SPA as Studio SPA
    participant CF as CloudFront same origin
    participant MG as model-registry API
    participant DB as Aurora DSQL
    participant HUB as event-hub publish API

    Admin->>SPA: Open /admin/model-registry
    SPA->>SPA: RoleGate check, cognito:groups contains admin
    SPA->>CF: GET /tmf-api/modelRegistryManagement/v1/modelProfile?limit=200
    CF->>MG: forward uncached path
    MG->>DB: read model_registry_profile
    MG-->>SPA: 200 profiles reasoning, fast
    SPA->>CF: GET /tmf-api/modelRegistryManagement/v1/agentModelBinding?limit=200
    MG-->>SPA: 200 bindings order-intake to reasoning
    Admin->>SPA: Choose fast for order-intake and save
    SPA->>CF: PATCH /agentModelBinding/{id} with Idempotency-Key key-1, profileName fast
    CF->>MG: forward
    MG->>DB: one DSQL transaction holds the binding update, the registry audit row binding.rebind old reasoning new fast, and the outbox row
    MG->>HUB: publish AgentModelBindingChangeEvent after commit
    MG-->>SPA: 200 binding order-intake to fast
    SPA->>SPA: invalidate bindings key, show order-intake to fast
    Admin->>SPA: Re-open /admin/model-registry
    SPA->>CF: GET /agentModelBinding?limit=200
    MG-->>SPA: order-intake to fast
```

**Flow 2 — async path: the model-registry event through the outbox, and the
absence of a Studio subscription.**

```mermaid
sequenceDiagram
    participant MG as model-registry Lambda
    participant DB as Aurora DSQL
    participant HUB as event-hub publish API
    participant SW as event-hub outbox sweeper
    participant BUS as EventBridge bus
    participant SUB as existing subscribers
    participant SPA as Studio SPA

    MG->>DB: commit change + registry audit + model_registry_outbox row
    alt publish after commit succeeds
        MG->>HUB: publish ModelProfileStateChangeEvent or AgentModelBindingChangeEvent
        HUB->>BUS: put CloudEvents envelope with correlationid
        MG->>DB: mark outbox row published
    else publish fails
        SW->>DB: read unpublished rows of the registered outbox table
        SW->>HUB: republish the same event
        HUB->>BUS: put event
    end
    BUS-->>SUB: agentModelBindingChange or modelProfileStateChange channel
    Note over SPA: Studio emits no events and subscribes to none for admin screens.<br/>It re-reads on open and after its own accepted commands.
```

**Flow 3 — access-refusal path: a non-admin at a direct address, and a platform
403.**

```mermaid
sequenceDiagram
    actor Caller as Signed-in caller without admin
    participant SPA as Studio SPA
    participant CF as CloudFront same origin
    participant IA as identity-access API

    Caller->>SPA: Open /admin/roles directly
    SPA->>SPA: RoleGate check, cognito:groups has no admin
    SPA-->>Caller: AccessRefused naming the platform admin role
    Note over SPA,IA: zero requests to /role, /modelProfile, /agentModelBinding,<br/>/auditEntry or /registryAuditEntry
    Caller->>SPA: Open /admin/audit with a token whose admin claim was removed earlier
    SPA->>CF: GET /tmf-api/identityAccessManagement/v1/auditEntry?limit=200
    CF->>IA: forward
    IA-->>SPA: 403 Error reason Forbidden, X-Correlation-Id corr-3
    SPA->>SPA: clear cached audit entries
    SPA-->>Caller: AccessRefused with reason Forbidden and corr-3, no audit entry shown
```

**Flow 4 — failure and retry path: 503 with the same idempotency key, then a 409
refusal.**

```mermaid
sequenceDiagram
    actor Admin as Platform admin
    participant SPA as Studio SPA
    participant IA as identity-access API
    participant DB as Aurora DSQL

    Admin->>SPA: New role billingClerk with description, save
    SPA->>IA: POST /role with Idempotency-Key key-1 and X-Correlation-Id
    IA-->>SPA: 503 Error, X-Correlation-Id corr-9
    SPA-->>Admin: ErrorState showing corr-9 and retry, form values kept
    Admin->>SPA: Confirm retry
    SPA->>IA: POST /role with the same Idempotency-Key key-1 and the same payload
    IA->>DB: idempotency gate passes for the new key, insert role + identity_audit_entry role.create in one transaction
    IA-->>SPA: 201 role billingClerk
    SPA->>SPA: re-read /role, list shows billingClerk
    Note over Admin,IA: a repeated submission with key-1 returns the stored 201 and applies the change once
    Admin->>SPA: Rename billingClerk to billingOfficer and save
    SPA->>IA: PATCH /role/{id} with Idempotency-Key key-2
    IA-->>SPA: 409 Error reason Conflict, X-Correlation-Id corr-2
    SPA->>SPA: refresh the roles list
    SPA-->>Admin: refusal banner with Conflict and corr-2, list still shows billingClerk
```

### Events and interfaces

**Events.** Studio produces none and consumes none: the admin screens read on
open and after their own accepted commands, and subscribe to no live channel.
The delivered `model-registry` component publishes, as it always has, through
its outbox after commit; Studio's commands are one trigger of those events.

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Emitted by the platform because of a screen command (unchanged contract) | `galaxy.model-registry.ModelProfileStateChangeEvent` | `model-registry` (outbox after commit) | existing hub subscribers | TMF688 notification that a profile was created, updated, activated or deactivated |
| Emitted by the platform because of a screen command (unchanged contract) | `galaxy.model-registry.AgentModelBindingChangeEvent` | `model-registry` (outbox after commit) | existing hub subscribers | TMF688 notification that an agent was bound or rebound, naming old and new profile |
| Produced by Studio | — | — | — | none |
| Consumed by Studio | — | — | — | none (no AppSync channel, no polling) |

CloudEvents envelope as delivered: `source = urn:galaxy:model-registry`,
`subject` = profile or binding id, extensions `correlationid` (propagated from
the triggering request) and `orderid`.

**Interfaces consumed by Studio** (delivered operations, generated types, no
contract change; every request carries `Authorization: Bearer <access token>`
and `X-Correlation-Id`):

| Screen | Operation | Method and path (after the client base URL) | Key / notes |
|---|---|---|---|
| Role definitions | list roles | `GET /role?limit=200` | admin read; newest roles appear after re-read |
| Role definitions | create role | `POST /role` | `Idempotency-Key`; backing group get-or-create |
| Role definitions | read role | `GET /role/{id}` | admin read |
| Role definitions | update role | `PATCH /role/{id}` (merge-patch: `name`, `description`) | `Idempotency-Key`; system role `name` refused |
| Model registry | list profiles | `GET /modelProfile?limit=200` | authenticated read; screen admin-gated |
| Model registry | create profile | `POST /modelProfile` | `Idempotency-Key`; secret reference under `galaxy-model-` only |
| Model registry | update profile | `PATCH /modelProfile/{id}` (merge-patch) | `Idempotency-Key`; name and state not in the form |
| Model registry | activate / deactivate | `POST /modelProfile/{id}/activate`, `POST /modelProfile/{id}/deactivate` | `Idempotency-Key`; confirmed in a keyboard-operable dialog |
| Model registry | connectivity test | `POST /modelProfile/{id}/test` | **no** `Idempotency-Key`; read-only probe, no configuration change |
| Model registry | list bindings | `GET /agentModelBinding?limit=200` | authenticated read |
| Model registry | bind agent | `POST /agentModelBinding` (`agent`, `profileName`) | `Idempotency-Key`; 409 on an existing agent |
| Model registry | rebind agent | `PATCH /agentModelBinding/{id}` (`profileName`) | `Idempotency-Key`; the swap, effective on next resolution with no deploy |
| Audit trail | list platform audit entries | `GET /auditEntry?actor=&action=&outcome=&createdFrom=&createdTo=&limit=200` | admin read; newest first; filters passed to the read |
| Audit trail | read one audit entry | `GET /auditEntry/{id}` | admin read; 404 renders as not found |
| Audit trail | list registry audit entries | `GET /registryAuditEntry?limit=200` | admin read; entries carry changed fields old/new, never a credential value |

No request is issued for a list or record on a gate miss (D1/D2). The
connectivity test is the only call without an idempotency key.

### Data ownership

| Data | Owner | Studio relationship |
|---|---|---|
| `identity_role` (name, description, system flag, timestamps) | `identity-access` | Listed, created and updated through `role` operations; no local copy beyond the query cache; the `admin` row is a **seeded system role** (`is_system = true`) and is never created from the screen (TM-1; Configuration › Seed task); role assignment on users stays with Users and groups |
| `identity_audit_entry` (actor, action, target, outcome, correlation id, creation time) | `identity-access` (append-only, written in the change's transaction — ADR-0021) | Read-only newest-first collection (ADR-0022); filtered via the read; never written by Studio |
| `model_registry_profile` (name, provider, base URL, model id, auth type, **secret reference**, timeout, max tokens, fallback, state) | `model-registry` | Listed, created, updated, activated and deactivated through the API; Studio displays the secret reference text only |
| `model_registry_binding` (agent name, profile name) | `model-registry` | Listed, bound and rebound through the API; unique per agent |
| `model_registry_audit` (actor, action, target type/name, changed fields with old and new values, correlation id, time) | `model-registry` (append-only in the change's transaction) | Read-only list; changed-field rows shown old → new; no credential value exists in the record |
| Credential values under the `galaxy-model-` secret prefix | AWS Secrets Manager | **Never read or displayed by Studio**; the model-registry resolves the referenced secret at invocation; Studio's form accepts a reference only |
| Static Studio bundle and `runtime-config.js` | CloudFront/S3 delivery (built artifact) | Public identifiers only; runtime config carries the model-registry API address after the deferred task |
| Access and refresh tokens; query cache | Browser, in memory for the session | Never in `localStorage`/`sessionStorage`; tokens are cleared on sign-out by the delivered `AuthProvider.signOut`, and the whole TanStack Query cache is cleared when `useAuth().status` becomes `signedOut` by `SessionCacheReset` rendered in `AppInner` (TM-2; Integration › Sign-out cache reset) |

**Derived views:** none stored. The screens' lists are direct API reads (the
audit collections are themselves component-owned read-only audit collections).
Newest-first ordering, filtering and paging are server-side. No event-fed
projection is added; no Studio data is persisted.

### Integration

- **Internal systems and transport (sync):** Studio SPA → CloudFront same-origin
  `/tmf-api/identityAccessManagement/v1/**` and
  (after the deferred task) `/tmf-api/modelRegistryManagement/v1/**` → API
  Gateway HTTP API → component Lambda (HTTPS REST). No CORS, no cross-origin
  call (ADR-0048).
- **Authentication:** Cognito OAuth2 Authorization Code + PKCE, tokens in memory
  only; the client wrapper adds the Bearer token and `X-Correlation-Id`; the
  component handler verifies the JWT (RS256/JWKS, issuer, audience, expiry,
  `token_use=access`). Machine (M2M) tokens are not used by Studio.
- **Local development:** Vite dev server on `127.0.0.1:5174`; the new guarded
  proxy path forwards `/tmf-api/modelRegistryManagement` to
  `GALAXY_MODEL_REGISTRY_PROXY_TARGET` (an `https://` `execute-api.us-east-2`
  origin with no userinfo/path/query/hash; invalid value stops the dev server;
  unset means no proxy). No CORS change. The proxy and its target never enter
  the build or the bundle.
- **External systems / simulators:** none touched. No outbound connector, no
  SSRF surface beyond the configured API addresses and the guarded dev proxy; no
  new simulator or test double type.
- **Test doubles:** Vitest fetch mocks in `apps/studio/src/test` (the delivered
  helpers pattern) and Playwright request routing; the delivered contract WSGI
  doubles (`tests/contract/identity_wsgi.py`, `tests/contract/model_registry_wsgi.py`)
  stand in for the APIs in the integration suite. No new fake backend is
  introduced outside these.

### Agents and MCP

None. No Studio operation becomes an MCP tool, no agent, eval set, model
profile or AgentCore Gateway target changes. The operations the screens call
already exist and are unchanged; any MCP exposure of role, profile or audit
operations is a later change. The model registry's profiles and bindings are
edited through these screens, not by an agent.

### Security

**Trust boundaries.**

1. **Browser (Studio SPA, untrusted) → CloudFront / API Gateway:** TLS; Cognito
   access token from authorization-code + PKCE held in memory only; the SPA and
   its UI role gate are not trusted — the token's claim is a client-side
   affordance and every request is re-authorized server-side. All input is
   hostile until validated (server Pydantic boundary models, parameterized SQL).
2. **CloudFront → API Gateway HTTP APIs:** same-origin forwarding only for the
   configured prefixes; WAF web ACL in front (ADR-0048); no CORS origin added;
   the deferred model-registry prefix is one more path on the existing
   distribution, no new host.
3. **API Gateway → component Lambdas:** handler-side JWT verification;
   unauthenticated → TMF 401. One Cedar decision per request in Verified
   Permissions, fail closed: deny → TMF 403, policy outage → 503. `admin`
   converges on the delivered admin blanket and the `manageIdentity` /
   `manageModelProfile` / `manageAgentModelBinding` actions; the role and audit
   reads require the admin authority.
4. **Lambdas → Aurora DSQL and Secrets Manager:** IAM auth tokens, no VPC,
   parameterized SQL; change + audit (+ outbox) rows commit in one transaction;
   the model-registry reads only secret references under the `galaxy-model-`
   prefix and never returns a credential value to any caller.

**Authentication and authorization.**

- Cognito user JWT on every route; M2M tokens carry no permit for admin
  operations (implicit deny → 403) and are not used by Studio.
- **UI gate vs API enforcement:** the three admin screens and their nav entries
  follow the token's `admin` Cognito group (`ROLES.admin`). The Cedar decision is
  the enforcement; a 403 renders access refused with reason and correlation id
  and clears data. Because the claim lives in the access token, a grant or
  revocation takes effect only once the caller holds a new token (sign in
  again); in the interim the API still refuses or still permits as its policy
  decides — the gate is not the control.
- **Model registry screen narrower than the API:** the screen is admin-only
  although authenticated profile/binding reads are permitted by the delivered
  API; direct API reads by a non-admin remain possible and are outside this
  change. Mutations, the connectivity test and the registry audit trail are
  admin-only server-side (403, no side effect).
- **Data-based authority unchanged:** the Users and groups screen keeps its
  delivered server-side authority probe and group-admin isolation (ADR-0051);
  this change does not touch it. Roles on users and direct customer assignment
  stay on `manageIdentity` through that screen; the Role definitions screen
  manages role records only and does not assign roles.
- **No privilege escalation from the screens:** the Role definitions form cannot
  set the system flag; the API refuses a system role's name change; the Model
  registry form cannot set a profile's name or state or submit a credential
  value; binding an agent to an active profile is the deliberate, audited admin
  action that the showcase's Act 5 demonstrates (authored by the admin, no
  deploy).

**Secrets and data classification.**

- **Secret references only:** the profile form accepts a secret reference (ARN or
  name under `galaxy-model-`), offers no field for a credential value, and no
  credential value is ever displayed. The platform refuses a credential value
  submitted in place of or beside a reference with a validation error the screen
  renders. The registry audit entries carry old and new reference identifiers,
  never a value. Secret values stay in Secrets Manager.
- **Data classification internal:** role names and descriptions; profile
  configuration (provider, base URL, model identifier, auth type, secret
  reference, timeout, max tokens, fallback, state); agent names and bound
  profile names; binding choices for API calls; audit rows (actor identifier,
  actor kind, action, target, outcome, correlation id, timestamp, changed
  field old and new values). No customer content, payment data, or health data;
  actor identifiers are internal `sub` values. The connectivity test sends no
  customer data and exposes no credential.
- **Logging and rendering:** client-side, no log statement carries tokens,
  claims, secret references or response bodies; every server-returned string
  (reason, message, correlation id) is rendered as a React text node, never raw
  HTML. Correlation ids are generated per request by the client wrapper and
  surfaced from `X-Correlation-Id` in error states and refusal banners.
- **Threat notes for the security reviewer:** stale-claim window (admin granted
  or revoked lands on the next token; API remains the enforcement); direct API
  reads of profiles by non-admins (delivered, unchanged, UI-only narrowing);
  the un-forwarded hosted path returning the SPA fallback (must render an error,
  not data); the dev proxy target guard (https, us-east-2 execute-api host only,
  no userinfo/path/query, dev-only, not in the bundle); no credential field and
  no credential value in any response, audit entry or rendered text; form and
  dialog keyboard/focus behavior; XSS via server-returned text; idempotency-key
  reuse scope (per submission, principal-scoped by the delivered gate); no new
  IAM, secret, origin or CSP change.

### NFRs

Measurable budgets for the showcase (dev) environment; the budgets apply to the
delivered components' responses as seen from Studio.

| Aspect | Target / budget |
|---|---|
| Sync latency | `GET /role` (≤ 200 roles) p95 ≤ 300 ms; `POST/PATCH /role` p95 ≤ 500 ms; `GET /auditEntry` or `GET /registryAuditEntry` (limit ≤ 200) p95 ≤ 400 ms; `GET /auditEntry/{id}` p95 ≤ 250 ms; `GET /modelProfile`, `GET /agentModelBinding` (limit ≤ 200) p95 ≤ 300 ms; profile and binding commands p95 ≤ 600 ms; connectivity test p95 ≤ 4 s (one bounded provider probe, one attempt); p99 ≤ 1.5 s for reads and writes. |
| First read | From a direct address on a warm browser, the screen's first read request starts within 1.5 s of route mount and the loading skeleton draws within 100 ms (`Skeleton`), with no layout shift when data or an error replaces it. Admin screens are route-level code-split chunks. |
| Bundle budget | No new vendor dependency; the Studio entry + vendor chunks stay within the delivered baseline size (± 0); the three admin screens and their shared local components add ≤ 60 kB gzipped of app JS in total, each screen chunk ≤ 25 kB gzipped. |
| Idempotency and duplicates | A retried submission reuses its key; a duplicate submission with the same key returns the original result and the change is applied once. |
| Volumes | ≤ 20 roles, ≤ 20 model profiles, ≤ 30 bindings, ≤ 5,000 platform audit rows, ≤ 5,000 registry audit rows; ≤ 20 reads/min and ≤ 5 writes/min human-driven; ≤ 5 rps. Payloads small (collections paged at limit ≤ 200). |
| Availability / failure | Serverless managed services; no availability SLO beyond delivered (showcase). A failed read always renders an error state with its correlation id and a retry, never an empty list. |
| Accessibility | WCAG 2.2 AA: keyboard-operable confirmation dialog with focus management, labelled controls, aria-live for refusal and connectivity-result regions, status never conveyed by color alone; verified with axe in component tests. |
| Cost / idle note | **Idle cost ≈ $0 and unchanged.** No new AWS resource, no new secret, no new queue, no new origin. All services used are usage-based (S3, CloudFront, API Gateway HTTP API, Lambda, Aurora DSQL ACU-seconds, DynamoDB on-demand, Verified Permissions, Cognito). The only hourly-charged service in the platform is the existing WAF web ACL from ADR-0048 (owner-approved, unchanged); no always-on compute or new hourly charge is introduced. The deferred forwarding lines add URL rewriting/cache-behavior entries on the existing distribution at no charge. |

### AWS fit (Platform fit)

- **Services used:** existing CloudFront distribution + S3 bucket for the Studio
  bundle (ADR-0048), existing `identity-access` and `model-registry` HTTP APIs
  and Lambdas, shared Aurora DSQL cluster, shared Verified Permissions policy
  store, existing Cognito user pool, existing event hub and EventBridge bus —
  all consumed, none created. The only infrastructure change is the deferred
  additive forwarding/runtime-config lines (D8) in the existing web hosting stack
  and app entry.
- **Constraints confirmation (AGENTS.md §7):** every regional resource remains in
  `us-east-2`; the CloudFront distribution and its web ACL keep the ADR-0048
  us-east-1 exception and nothing else is added there; no VPC, NAT, VPC-bound
  service, ElastiCache, MSK, Kinesis, MQ or RDS; no cross-Region feature; Free
  plan services only; no always-on or hourly-charged resource (idle ≈ $0); no
  new IAM role, user, secret or permission (existing execution roles already
  cover these calls; the app calls only delivered API operations); resource tags
  via the existing app aspect (`project=galaxy`, `env=dev`, `component=studio` /
  `web-hosting`); `cdk-nag` clean with no new suppression expected.

### Failure recovery

| Failure | Screen rendering | Recovery | Data |
|---|---|---|---|
| Gate miss (token has no `admin`) | `AccessRefused` naming the platform admin role | sign in again with the role; reload | no request issued, no data requested or shown |
| Platform 403 on a read or command | `AccessRefused` with reason and correlation id | sign in again to obtain a new token, reload | cached admin data cleared; change not applied |
| 400 or 409 refusal on a command | refusal banner with reason, message and correlation id; affected list refreshed | correct the value and submit again (new submission, new key) | change not applied; entered values remain for correction |
| 503 on a read | `ErrorState` with correlation id and retry; never an empty list in its place | retry re-reads only the failed interface | no data shown as empty |
| 503 on a command | `ErrorState` with correlation id and retry; form values retained | retry sends the same payload with the same `Idempotency-Key`; applied once | change unapplied; a failed command does not consume its key |
| Network failure (no response) | error state with no correlation id and a retry | retry once the network is back | none |
| Duplicate submission with the same key | original result shown | none needed | applied once |
| Connectivity test 403 / 503 | refusal with reason and correlation id (no result status for that test) / error state with correlation id and retry | sign in again / retry | test is read-only, stored configuration unchanged |
| One audit list read fails (503) | that list's error state with correlation id and retry; the other list keeps its entries | retry that list only | the other list's entries remain shown |
| Hosted Studio before the forwarding task releases | model-registry read returns the SPA fallback or a 404 → non-JSON success or error surfaced as a retryable error state, never data | run Studio locally through the dev proxy, or deploy the release with the deferred task | no data |
| Access change after the token was issued | gate and API keep the old decision until a new token | sign in again | API decision remains the enforcement |

### Hosting and the deferred forwarding task

- **Delivered now:** the Studio distribution forwards five prefixes; runtime
  config sets `VITE_IDENTITY_ACCESS_API_BASE_URL: '/'`. Neither is changed by
  the app work.
- **Deferred task (last infrastructure task of the change):**
  1. `infra/lib/web-hosting-stack.ts`: add `modelRegistry` to `WebHostingApis`
     and `/tmf-api/modelRegistryManagement/*` to `PREFIX`; include
     `'modelRegistry'` in the Studio `apis` pick; set
     `VITE_MODEL_REGISTRY_API_BASE_URL: '/'` in Studio's `runtimeConfig`.
  2. `infra/bin/galaxy.ts`: pass `modelRegistry: modelRegistry.apiEndpoint` in
     the `WebHostingStack` `apis` (the `ModelRegistryStack` is already created
     before the hosting stack).
  3. Infra stack tests assert the new prefix, the Studio API pick and the Studio
     runtime-config address; no new resource, origin, CSP change or charge.
  These two files are held by other in-flight features until they merge; the
  write scope is requested from the supervisor at plan time (roadmap row 15,
  advisory VS-6).
- **Interim path:** a locally run Studio (`npm run dev -w apps/studio`,
  `127.0.0.1:5174`) with
  `GALAXY_MODEL_REGISTRY_PROXY_TARGET=https://<model-registry-api-host>` and
  `VITE_MODEL_REGISTRY_API_BASE_URL=/` reaches the dev model-registry API
  through the guarded proxy with no CORS change. The demo and runbook state that
  the model-registry screen is shown from a locally run Studio until the
  deferred task releases, and that the hosted Studio reaches identity-access
  screens (Role definitions, Audit trail platform entries) as delivered.
- **Verification after release:** the hosted Studio at its CloudFront URL opens
  `/admin/model-registry`, lists profiles and bindings same-origin, and the
  Act 5 rebind is visible in the Audit trail with no deployment; the infra test
  and a smoke step cover the prefix and the runtime-config value.

### Test criteria

A change is verifiably complete when every scenario of
`specs/studio/spec.md` maps to at least one passing automated test
(traceability matrix in `factory/test-report.md`), lint, `tsc --strict`, contract
lint and `npx openspec validate harden-studio-shell-and-admin --strict` pass,
coverage is ≥ 80 % on changed app code, both reviews are PASS, and the demo and
runbook are updated. What proves the HLD:

- **Studio component tests (Vitest + Testing Library,
  `apps/studio/src/test`):** navigation grouping and role gating for four
  fixtures (admin, catalog manager, order operations, event operator), including
  the Admin area listing Users and groups, Role definitions, Model registry and
  Audit trail; each admin address opens its screen directly; a gate miss renders
  `AccessRefused` naming the role and the test asserts **zero requests** to role,
  profile, binding, audit and registry-audit paths; loading, empty, error with
  correlation id and retry (retry re-reads, shows data, no empty state in its
  place); 403 renders `AccessRefused` with reason and correlation id and clears
  data; role list/create/update, system role name read-only, blank name rejected
  with no request, 409/403/503 refusals leave the list unchanged; profile
  list/create/edit, name and state read-only, fallback choices from existing
  profiles plus "no fallback", no credential input field, secret reference
  shown as text; confirmed activate/deactivate with keyboard operation, dismiss
  sends nothing, 409 refreshes the state; connectivity test healthy/unhealthy
  with reason and time, 403/503 rendering, no `Idempotency-Key` header on the
  test; bind/rebind choice lists only active profiles, closing without saving
  sends nothing, exactly one request with an `Idempotency-Key` on save; audit
  list newest first, filters passed to the read, inspect one entry, registry
  audit changed fields old → new, per-list failure keeps the other list and
  retries alone; the retried save carries the **same** `Idempotency-Key` as the
  failed attempt; axe checks on each screen and dialog.
- **Contract tests (`tests/contract/test_studio_shell_and_admin.py`):** the
  operations, query parameters, request bodies, error shapes and headers Studio
  uses are the delivered `identity-access` and `model-registry` contract
  definitions (requests validated against the OpenAPI schemas, including the
  `Idempotency-Key` on every command except the connectivity test); the contract
  and AsyncAPI files are unchanged (digest guard); generated types match.
- **Integration tests (`tests/integration/test_studio_shell_and_admin.py`):**
  against the delivered contract WSGI doubles (or the dev environment with a
  locally run Studio): a created role and an updated role's name/description
  persist and reappear on re-read; a system role's name change is refused; a
  profile create/edit, activate/deactivate, connectivity test result and
  bind/rebind persist, and the rebind is visible to the next profile resolution
  with no deploy; a duplicate submission with the same key returns the original
  result and applies the change once; a non-admin caller is refused 403 with no
  data; a role/profile/binding command writes its audit entry (registry audit
  with changed field old and new); audit filters narrow the read. The seed test
  (`infra/lambda/seed/tests/test_seed.py`, TM-1) asserts the `admin` role row is
  seeded with `is_system = true` and the canonical description and is idempotent
  on re-run. Infra stack tests cover the deferred prefix, Studio API pick and
  runtime config.
- **Security tests (`tests/security/test_studio_shell_and_admin.py` and the
  component gate tests):** non-admin tokens are refused on role create/update,
  audit reads, registry audit reads, every profile/binding mutation and the
  connectivity test, with no change and no data; the screen gate issues zero
  requests and renders no admin data; no credential value appears in any
  response, audit entry or rendered text and the screen has no credential field;
  the dev proxy guard rejects non-`execute-api.us-east-2` hosts, `http://`,
  userinfo, path/query and malformed values, and the proxy is absent from the
  build; token and claims never reach storage or logs; no new origin is added
  to the CSP and no new IAM or secret is created; server-returned text is
  rendered as text; the query cache is empty after sign-out (`SessionCacheReset`,
  TM-2); and the seeded `admin` role is a system role precondition (TM-1,
  asserted by the seed test once the seed task lands).
- **End-to-end (`tests/e2e/studio-shell-and-admin.spec.ts`, Playwright):** the
  demo story: `galaxy-admin` sees both areas and all entries, creates a role,
  swaps `order-intake` from `reasoning` to `fast`, runs the connectivity test,
  and sees the rebind old → new in the Audit trail; a catalog manager sees only
  Reference data and Users and groups and is refused at `/admin/roles`,
  `/admin/model-registry` and `/admin/audit` with zero admin API requests; a
  role granted or removed with a new token flips access on re-open. The suite
  runs against the built Studio with the dev proxy (interim) and, after the
  deferred task, against the hosted Studio.
- **Demo and runbook:** `docs/demo/harden-studio-shell-and-admin.md` and
  `docs/runbooks/studio-shell-and-admin.md` carry the preconditions (the `admin`
  role record is a seeded system role — created by the seed task or already
  present in dev — and is **never** created from the Role definitions screen,
  TM-1; profiles `reasoning`/`fast` and the `order-intake` binding created;
  locally run Studio with the proxy until the forwarding task releases; sign in
  again for access changes) and the verification steps of the deferred task
  after release. The runbook also records the TM-1 out-of-band recovery: if the
  `admin` Cognito group is ever renamed or deleted, restore the `admin` group
  (re-create it and re-add the administrator usernames) before any admin signs
  in again, and never create or rename the `admin` role from the screen.

### For detailed design

Questions the technical designer must answer (HLD leaves these to `## Detailed design`):

1. **File and route structure:** where the three screens and their shared local
   modules live under `apps/studio/src/features/`; the navigation module shape
   (entry → address, area, role set) and how `RootLayout` and each route guard
   read the same definition; lazy route loading (route-level code splitting) in
   the code-based router; the exact `ADMIN_ROLES` addition in `lib/roles.ts`;
   confirm the delivered routes/screens are untouched.
2. **Screen-state implementation:** the local state type per screen, TanStack
   Query keys and the invalidation map for every command and for refusal-driven
   refreshes, the `staleTime`/no-polling policy, where the `Idempotency-Key` is
   held (form/confirmation state) and when it is cleared or replaced (edit =
   new submission, retry = same key), the confirmation dialog wiring with
   `ConfirmAction` (keyboard, focus, aria-live), `DataTable` columns and
   formatters, copy and `data-testid` conventions, and the non-JSON 200 (SPA
   fallback) handling.
3. **Role definitions screen details:** list columns, create/edit form fields,
   read-only system name presentation, the blank-name client rule (and no other
   client rule), how a 400/409 is rendered as a refusal banner with the affected
   list refreshed, and the handling of the role name change for a non-system
   role.
4. **Model registry screen details:** profile form fields and which are read-only
   (name, state), the fallback picker source and the "no fallback" option, the
   active-profile source for bind/rebind, the connectivity-result area (tested
   profile name, status, reason, test time, no credential), the secret-reference
   field's presentation and the absence of any credential-value control, the
   activate/deactivate confirmation copy, and how a 400 naming a field (base URL,
   fallback cycle, missing profile) and a 409 (duplicate name, already-inactive
   state, already-bound agent) map to the refusal banner and the list refresh.
5. **Audit trail screen details:** the platform list's filter form and its
   query-parameter mapping (`actor`, `action`, `outcome`, `createdFrom`,
   `createdTo`; ISO 8601 from the input converted to UTC), clearing filters,
   how one entry is opened (detail read `GET /auditEntry/{id}` versus an
   expanded record; 404 rendering), newest-first reliance on the server order,
   the registry audit list's columns and changed-field rendering (old → new),
   per-list loading/empty/error states and retry isolation, and the limit
   chosen for each list.
6. **Client wiring:** exact additions to `StudioEnv`, `readStudioEnv`,
   `ClientFactoryOptions`, `createGalaxyStudioClients` and `App.tsx`
   (`modelRegistryApiBaseUrl`, `MODEL_REGISTRY_TMF_BASE`, empty = same-origin,
   `/` = same-origin), the `ClientsProvider` shape and the test-double helpers
   in `apps/studio/src/test`; confirm `Authorization`, `X-Correlation-Id` and
   `Idempotency-Key` header handling in the delivered wrapper; how error
   correlation ids are read from `X-Correlation-Id` and how a network failure
   (no response, no correlation id) is distinguished.
7. **Dev proxy:** the guard module and resolver for
   `GALAXY_MODEL_REGISTRY_PROXY_TARGET` (reusing the delivered
   `vite.proxy.ts` allowlist pattern), the `vite.config.ts` proxy entry for
   `/tmf-api/modelRegistryManagement` beside `/tmf-api/event`, header pass-through,
   dev-only confirmation, and the `apps/studio/README.md` env-var and run
   instructions.
8. **Deferred infrastructure task exact diff:** `infra/lib/web-hosting-stack.ts`
   (`WebHostingApis`, `PREFIX`, Studio `apis` pick, Studio `runtimeConfig`) and
   `infra/bin/galaxy.ts` (`modelRegistry: modelRegistry.apiEndpoint`), the infra
   stack test assertions, the write-scope request wording, and the release
   ordering that verifies the hosted Studio before the demo.
9. **Error and accessibility rendering:** the status-to-state mapping (403 →
   `AccessRefused` with reason and correlation id and data cleared; 400/409 →
   refusal banner with reason, message and correlation id and list refresh; 503
   → `ErrorState` with correlation id and retry; no response → error with no
   correlation id), the preservation of form values on failure, aria-live and
   focus behavior, and how each server-returned string is rendered as text.
10. **Test design hooks:** `data-testid` inventory for areas, entries, forms,
    banners, result regions and dialogs; fetch-mock and Playwright routing
    conventions; assertions of zero requests, same-key retries and no-key
    connectivity tests; the traceability map from the 12 added requirements and
    56 scenarios to the suites above; confirm no server-side observability
    change is needed (the client generates correlation ids and surfaces the
    server's).

## Detailed design

This section resolves the ten "For detailed design" questions of the HLD and is
the buildable specification for the `studio` part of the change. It consumes the
delivered contracts (`contracts/openapi/identity-access.yaml`,
`contracts/openapi/model-registry.yaml`), the delivered generated clients
(`packages/api-clients`) and the delivered `packages/ui-kit` components
unchanged. No contract, AsyncAPI, shared package, service, simulator, data model
or AWS resource is modified.

| HLD question | Resolved in |
|---|---|
| 1. File and route structure | UI › File inventory; UI › Navigation, route map and role matrix |
| 2. Screen-state implementation | UI › Shared admin screen state machine; UI › Command idempotency lifecycle; UI › Service and query layer; UI › Rendering conventions |
| 3. Role definitions screen details | UI › Role definitions screen |
| 4. Model registry screen details | UI › Model registry screen |
| 5. Audit trail screen details | UI › Audit trail screen |
| 6. Client wiring | Integration › Client wiring |
| 7. Dev proxy | Integration › Dev proxy |
| 8. Deferred infrastructure task exact diff | Configuration › Deferred hosting task |
| 9. Error and accessibility rendering | Error model; UI › Accessibility; UI › Forms and validation |
| 10. Test design hooks | Test design hooks |

**Build-round fix (A11Y-1, factory build round):** the delivered `ui-kit`
`Modal`/`ConfirmAction` render no Radix `Dialog.Trigger`, so focus did not return
to the trigger on dialog close. This change keeps `packages/ui-kit` unchanged
and fixes it in `apps/studio`: a `useDialogFocusReturn` hook (screens capture the
trigger in their open handler and refocus it on close) plus a local
`ConfirmDialog` built on the delivered `Modal` for the activate/deactivate
confirmations — UI › Dialog focus return and Risks / Trade-offs; the ui-kit
follow-up is recorded for rows 16+ and not scheduled here.

**Threat-model review fixes (factory round 2):** TM-1 (major) — the `admin`
role is a seeded system role and is never created from the Role definitions
screen; the additive dev-seed task and its write-scope note are in
Configuration › Seed task — `admin` system role, and the follow-up
`identity-access` hardening (owner `solution-architect`) is recorded in Risks /
Trade-offs. TM-2 (advisory) — the TanStack Query cache is cleared on sign-out by
`SessionCacheReset` rendered in `AppInner`, listed in UI › File inventory and
covered by `sessionCache.test.tsx` (Integration › Sign-out cache reset). TM-3
(advisory, accepted residual) is recorded in Risks / Trade-offs; it needs no
design change.

---

### Contracts

**No contract or AsyncAPI file is added, changed or regenerated.** The change
consumes the two delivered OpenAPI contracts unchanged; their digests are pinned
by the contract test (`tests/contract/test_studio_shell_and_admin.py`). Both
files exist in the checkout:

| Contract | Path | Status | Studio operations consumed |
|---|---|---|---|
| identity-access | `contracts/openapi/identity-access.yaml` | unchanged | `listRole` (`GET /role`), `createRole` (`POST /role`), `getRole` (`GET /role/{id}` — optional detail read, not required by a screen), `patchRole` (`PATCH /role/{id}`, `application/merge-patch+json`), `listAuditEntry` (`GET /auditEntry`), `getAuditEntry` (`GET /auditEntry/{id}`) |
| model-registry | `contracts/openapi/model-registry.yaml` | unchanged | `listModelProfile` (`GET /modelProfile`), `createModelProfile` (`POST /modelProfile`), `patchModelProfile` (`PATCH /modelProfile/{id}`), `activateModelProfile` (`POST /modelProfile/{id}/activate`), `deactivateModelProfile` (`POST /modelProfile/{id}/deactivate`), `testModelProfile` (`POST /modelProfile/{id}/test`), `listAgentModelBinding` (`GET /agentModelBinding`), `createAgentModelBinding` (`POST /agentModelBinding`), `patchAgentModelBinding` (`PATCH /agentModelBinding/{id}`), `listRegistryAuditEntry` (`GET /registryAuditEntry`) |

Not consumed (deliberately out of scope): `deleteModelProfile`,
`deleteAgentModelBinding`, `resolveModelProfile`, `getRegistryAuditEntry`,
`getModelProfile`, `getRole` (the screens render list rows; the only detail read
is `getAuditEntry`), `getAgentModelBinding`, all other `identity-access`
operations (`/user`, `/userGroup`, `/userRole`, `/customerAssignment`,
`/userGroupAuthority`, `/demoCustomer`).

- **Versioning notes:** none. The contracts stay at their current `info` version
  and server URLs; the TMF base paths are the ones the delivered client factory
  already understands (`/tmf-api/identityAccessManagement/v1`,
  `/tmf-api/modelRegistryManagement/v1`). No CORS header, server URL, error
  schema, operation, header or event changes.
- **Headers guaranteed by the delivered contracts and the generated client:**
  `Authorization: Bearer <access token>` and `X-Correlation-Id` on every request
  (the auth-fetch wrapper adds both); `Idempotency-Key` on every command
  (`createRole`, `patchRole`, `createModelProfile`, `patchModelProfile`,
  `activateModelProfile`, `deactivateModelProfile`, `createAgentModelBinding`,
  `patchAgentModelBinding`) and **absent** on `testModelProfile`; merge-patch
  `Content-Type: application/merge-patch+json` on the three `PATCH` operations.
- **Events:** unchanged; Studio emits and consumes none (HLD Events and
  interfaces).

---

### Data model

**None.** No DSQL table, column, index, migration, DynamoDB table or TTL, S3
prefix, outbox row or projection is added or changed. The three screens keep no
local persistence: state lives in the browser's in-memory TanStack Query cache
and component state only (cleared on reload; never `localStorage` /
`sessionStorage`). The role, profile, binding and audit reads and writes are the
delivered components' resources (`identity_role`, `identity_audit_entry`,
`model_registry_profile`, `model_registry_binding`, `model_registry_audit`,
`model_registry_outbox`); Studio reads and writes them only through the
delivered APIs. No concurrency or consistency strategy is introduced in Studio;
the delivered write-side transaction and outbox behaviour (HLD Data ownership)
is unchanged.

---

### Workflows and jobs

**None.** No durable function, step, wait, callback, timer, jeopardy timer,
rollover guard, coordinator transition, plan-item rule, compensation or PONR
rule is added or changed. Studio is a synchronous SPA with no background job, no
queue consumer and no scheduled task.

---

### Handlers and modules

**None.** No Lambda handler, event-source mapping, event consumer, API Gateway
route or scheduled rule is added or changed. The browser-side modules this
change adds (screens, local components, query hooks, navigation, proxy guard)
are listed under **UI › File inventory**; each screen's trigger, input/output
and its API calls are under the per-screen subsections.

---

### Integration

#### Client wiring (HLD question 6)

The model-registry client is built by the existing generated factory
`createModelRegistryClient` (already exported by `packages/api-clients`) and
wired exactly like the identity-access client: same auth-fetch wrapper, same
base-URL convention (build env, overridden by `window.__GALAXY_CONFIG__`, empty
= same-origin). No new dependency, no change to `packages/api-clients`.

**`apps/studio/src/lib/auth/config.ts`** (additive only):

```ts
// StudioEnv — add beside eventHubApiBaseUrl (optional so existing test env
// literals keep compiling; readStudioEnv always supplies it):
/** Model-registry API base URL; empty string means same-origin. */
modelRegistryApiBaseUrl?: string;

// ResolvedStudioEnv — extend the intersection:
export type ResolvedStudioEnv = StudioEnv & {
  eventHubApiBaseUrl: string;
  modelRegistryApiBaseUrl: string;
};

// readStudioEnv — add:
modelRegistryApiBaseUrl: env.VITE_MODEL_REGISTRY_API_BASE_URL ?? '',
```

`appEnv()` already merges `window.__GALAXY_CONFIG__` over `import.meta.env`, so
the hosting stack's runtime-config value (`'/'` after the deferred task)
overrides the build environment without code change. Empty/unset and `'/'` both
resolve to the same-origin path `/tmf-api/modelRegistryManagement/v1` when
joined by the factory (`joinUrl` trims trailing slashes; a relative path is
resolved against the page origin by the browser, as the event-hub test already
proves).

**`apps/studio/src/lib/api/clients.tsx`** (additive only):

```ts
import { createModelRegistryClient /* ...existing factories */ } from '@galaxy/api-clients';
import type { paths as ModelRegistryPaths } from '@galaxy/api-clients/generated/model-registry';

export const MODEL_REGISTRY_TMF_BASE = '/tmf-api/modelRegistryManagement/v1';
export type ModelRegistryClient = Client<ModelRegistryPaths>;

export interface GalaxyStudioClients {
  // ...existing clients
  modelRegistry: ModelRegistryClient; // always a client (empty base = same-origin)
}

export interface ClientFactoryOptions {
  // ...existing options
  /** Model-registry API base URL (the TMF base path is appended). Empty/omitted ⇒ same-origin. */
  modelRegistryApiBaseUrl?: string;
}

// inside createGalaxyStudioClients:
modelRegistry: createModelRegistryClient(
  joinUrl(opts.modelRegistryApiBaseUrl ?? '', MODEL_REGISTRY_TMF_BASE),
  { fetch: authFetch },
),
```

`ResolvedGalaxyStudioClients` is unchanged in shape (it only resolves `eventHub`
to `null`); `modelRegistry` is required on `GalaxyStudioClients` and flows
through `ClientsProvider`'s spread. Hand-built `GalaxyStudioClients` literals in
existing tests get the required `modelRegistry` stub (the same
`{} as unknown as GalaxyStudioClients['modelRegistry']` pattern those files
already use for the other clients; listed in UI › File inventory).
`fakeStudioClients` in `apps/studio/src/test/helpers.tsx` gains
`modelRegistry: fakeCatalogClient(opts, calls).client` (the existing GET/POST/
PATCH path-dispatching fake, sharing the one `calls` log; no path collides with
the identity-access paths). Fixtures added to `helpers.tsx` (or an imported
`adminFixtures.ts`): `roleFixture`, `modelProfileFixture`,
`agentModelBindingFixture`, `auditEntryFixture`, `registryAuditEntryFixture`,
`profileTestResultFixture`; `tmfError` is reused for `{ error }` results.

**`apps/studio/src/App.tsx`** — pass `modelRegistryApiBaseUrl: env.modelRegistryApiBaseUrl ?? ''`
into `createGalaxyStudioClients` and add it to the `useMemo` dependency array;
render `<SessionCacheReset />` in `AppInner` so the query cache is cleared when
the session ends (Integration › Sign-out cache reset).

**Confirmed wrapper behaviour (unchanged, `authFetch` in `clients.tsx`):**

- Copies the `Request` headers openapi-fetch built (including `Content-Type`
  and a command's `Idempotency-Key` set through `params.header` or `headers`),
  adds `Authorization: Bearer <in-memory token>` when a token is present, and
  adds `X-Correlation-Id: crypto.randomUUID()` when the request has none.
- Any non-2xx response is cloned, its JSON body parsed (best effort) and thrown
  as `ApiError` (`parseTmfError(status, body, res.headers.get('X-Correlation-Id'))`).
  `ApiError` exposes `status`, `reason`, `message`, `parsed.correlationId`.
- A **network failure** (no response: DNS/TLS/CORS/offline) rejects inside
  `baseFetch` as a `TypeError` that the wrapper does not catch — it reaches the
  query/mutation as a non-`ApiError` with **no correlation id** (rendered as an
  `ErrorState` with `correlationId=null` and Retry).
- A **non-JSON 200** (the SPA fallback `index.html` served by an un-forwarded
  hosted distribution) is `res.ok`, so the wrapper returns it; the generated
  client returns a non-array/non-record `data` (or a text string). The read
  hooks reject it with the `expectList`/`expectRecord` guard below, producing a
  retryable `ErrorState` with no correlation id — never a list and never an
  empty state.
- Correlation ids are generated per request by the wrapper; the id rendered on
  an error/refusal is the **response's** `X-Correlation-Id` carried into
  `ApiError.parsed.correlationId` (null when the response omitted it).

#### Dev proxy (HLD question 7)

**`apps/studio/vite.proxy.ts`** (additive; the event-hub function keeps its
exact messages so `deadLetterProxy.test.ts` stays green):

```ts
export const MODEL_REGISTRY_PROXY_TARGET_ENV = 'GALAXY_MODEL_REGISTRY_PROXY_TARGET';

/**
 * Resolve the dev proxy target for /tmf-api/modelRegistryManagement.
 * Same guard as the event hub: unset/blank ⇒ null (no proxy); otherwise the
 * parsed https:// URL of an execute-api.us-east-2.amazonaws.com host with no
 * userinfo, path, query or hash, or a throw (dev server refuses to start).
 */
export function resolveModelRegistryProxyTarget(raw: string | undefined): URL | null;
```

Implementation: factor the existing body of `resolveEventHubProxyTarget` into a
private helper `resolveGuardedProxyTarget(raw, subject: 'Event hub' | 'Model registry')`
that builds the same checks and message shapes (keep the substrings `https`,
`credentials`, `path, query or hash`, `not a valid URL` and the
`execute-api.us-east-2.amazonaws.com` wording for both subjects); each public
resolver calls it with its subject. A raw value is never echoed into an error
message (it could carry userinfo).

**`apps/studio/vite.config.ts`**:

```ts
import {
  EVENT_HUB_PROXY_TARGET_ENV,
  MODEL_REGISTRY_PROXY_TARGET_ENV,
  resolveEventHubProxyTarget,
  resolveModelRegistryProxyTarget,
} from './vite.proxy';

const eventHubProxyTarget = resolveEventHubProxyTarget(process.env[EVENT_HUB_PROXY_TARGET_ENV]);
const modelRegistryProxyTarget = resolveModelRegistryProxyTarget(
  process.env[MODEL_REGISTRY_PROXY_TARGET_ENV],
);

// server.proxy:
proxy:
  eventHubProxyTarget || modelRegistryProxyTarget
    ? {
        ...(eventHubProxyTarget
          ? { '/tmf-api/event': { target: eventHubProxyTarget.origin, changeOrigin: true, secure: true } }
          : {}),
        ...(modelRegistryProxyTarget
          ? {
              '/tmf-api/modelRegistryManagement': {
                target: modelRegistryProxyTarget.origin,
                changeOrigin: true,
                secure: true,
              },
            }
          : {}),
      }
    : undefined,
```

- Header pass-through: the Vite proxy forwards the incoming request headers
  unchanged (no `rewrite`, no `configure` hook, no header logging) — the
  browser's `Authorization` and `X-Correlation-Id` reach the dev API; the
  `Idempotency-Key` of a command passes through the same way.
- Dev-only: the proxy lives under `server` (read by `vite dev` only);
  `build` carries no proxy. The target variable is non-`VITE_` and read with
  `process.env` in `vite.config.ts` only, so it never reaches `import.meta.env`
  or the bundle. Both proxy modules sit at `apps/studio/vite.proxy.ts` (outside
  `src`), and nothing under `apps/studio/src` imports them.
- Fail fast: an invalid `GALAXY_MODEL_REGISTRY_PROXY_TARGET` throws at config
  load, so the dev server refuses to start; unset/blank means no proxy.
- **`apps/studio/README.md`** adds `VITE_MODEL_REGISTRY_API_BASE_URL` to the
  configuration table and the local run example, documents
  `GALAXY_MODEL_REGISTRY_PROXY_TARGET`, the three routes/screens and the Admin
  area in the routes and access tables, the interim "run Studio locally through
  the proxy" note for the hosted Studio, and the new source-map folders.

#### Sign-out cache reset (TM-2)

The delivered `AuthProvider.signOut` clears tokens, user and the refresh timer
only (`AuthProvider.tsx` `clearSession`), while the `QueryClient` is created once
in `AppProviders` (`App.tsx`), so the in-memory TanStack Query cache — including
admin rows (roles, profiles with secret references and base URLs, bindings,
audit rows) — would otherwise stay in the JS heap for the next caller signing in
on the same tab. Mitigation (low-risk, additive): a tiny component rendered
inside `AppInner`, which is below both `AuthProvider` and `QueryClientProvider`:

```tsx
// apps/studio/src/lib/auth/SessionCacheReset.tsx
import { useEffect } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useAuth } from './AuthProvider';

/**
 * Clears the in-memory TanStack Query cache when the session ends (TM-2).
 * Rendered in AppInner; a no-op while the session is loading or signed in.
 */
export function SessionCacheReset() {
  const { status } = useAuth();
  const queryClient = useQueryClient();
  useEffect(() => {
    if (status === 'signedOut') queryClient.clear();
  }, [status, queryClient]);
  return null;
}
```

- `queryClient.clear()` (verified `clear(): void` on the installed TanStack Query
  5 client) clears every query and mutation; it runs on an explicit sign-out and
  on a failed refresh / expired session that sets `status` to `signedOut`. It is
  in-memory only and touches no storage; tokens stay cleared by the delivered
  `AuthProvider.clearSession`.
- `App.tsx` `AppInner` imports and renders `<SessionCacheReset />` beside the
  providers (after adding `getAccessToken`/`modelRegistryApiBaseUrl` wiring). The
  file inventory lists `SessionCacheReset.tsx` and the `App.tsx` edit.
- Component test (`apps/studio/src/test/sessionCache.test.tsx`): render
  `AuthContext.Provider` (fake auth whose `status` starts `signedIn`) +
  `QueryClientProvider` + `<SessionCacheReset />`; seed the admin cache with
  `queryClient.setQueryData(['admin', 'modelRegistry', 'modelProfileList'],
  [modelProfileFixture(...)])` and an identity key; re-render with
  `status: 'signedOut'`; assert `queryClient.getQueryCache().getAll()` is empty
  (no `admin` key, `getQueryData` undefined) and the mutation cache is empty;
  assert a `signedIn` or `loading` render leaves the cache untouched. The
  delivered `identity` prefix and the new `admin` prefix are both cleared, so no
  cached row survives sign-out for the next caller.

#### Connectors, simulators and test doubles

- **Connectors / mapping templates / simulator scenarios:** none. Studio is a
  browser SPA calling the delivered REST APIs over the same-origin CloudFront
  distribution (and the guarded dev proxy locally); it uses no integration-hub
  connector, no JSONata mapping and no simulator.
- **Test doubles:** no new fake backend. The existing Vitest fetch mocks in
  `apps/studio/src/test` (fake generated clients) and Playwright request routing
  cover the screens; the delivered contract WSGI doubles
  (`tests/contract/identity_wsgi.py`, `tests/contract/model_registry_wsgi.py`)
  stand in for the APIs in the integration suite. No SSRF surface beyond the
  configured API addresses and the guarded dev proxy.

---

### MCP and agents

**None.** No operation becomes an MCP tool; no agent, eval set, model profile,
AgentCore Gateway target or Langfuse trace changes. The model-registry profiles
and bindings are edited through the screens, not by an agent.

---

### UI

#### File inventory (HLD question 1)

All new files live under `apps/studio`. Shared `packages/ui-kit` and
`packages/api-clients` are untouched.

**Modified files**

| File | Change |
|---|---|
| `apps/studio/src/lib/roles.ts` | Add exactly `export const ADMIN_ROLES: Role[] = [ROLES.admin];` (beside the delivered role sets). Nothing else changes: `ROLES`, `ALL_ROLES`, `REFERENCE_DATA_MANAGE_ROLES`, `ORDER_OPERATIONS_VIEW_ROLES`, `EVENT_OPERATOR_ROLES`, `groupsOf`, `rolesOfGroups`, `hasAnyRole` stay as delivered. |
| `apps/studio/src/routes/RootLayout.tsx` | Primary nav rendered from `NAV_AREAS` filtered by `useRoles()` and `canSeeEntry`; Operations then Admin area groups with visible labels and group `aria-labelledby`; the header, live indicator, stale banner, current-user and sign-out are unchanged; `data-testid="studio-shell"` kept. |
| `apps/studio/src/router.tsx` | Three new routes (`/admin/roles`, `/admin/model-registry`, `/admin/audit`) using `lazyRouteComponent` with `pendingComponent: RouteLoading`, added to `rootRoute.addChildren([...])`. All nine delivered routes (`/` index redirect, the reference-data, three order-operations, umbrella, dead-letter, users-and-groups routes, the `$` catch-all) and their components are **unchanged**. |
| `apps/studio/src/lib/api/clients.tsx` | Additive client wiring (Integration › Client wiring). |
| `apps/studio/src/lib/auth/config.ts` | Add `modelRegistryApiBaseUrl` to `StudioEnv`, `ResolvedStudioEnv` and `readStudioEnv` (Integration › Client wiring). |
| `apps/studio/src/App.tsx` | Pass `modelRegistryApiBaseUrl` into `createGalaxyStudioClients` and its dependency array; render `<SessionCacheReset />` in `AppInner` so the TanStack Query cache is cleared when `useAuth().status` becomes `signedOut` (TM-2; Integration › Sign-out cache reset). |
| `apps/studio/vite.proxy.ts` | Add the model-registry target env constant and `resolveModelRegistryProxyTarget` (Integration › Dev proxy). |
| `apps/studio/vite.config.ts` | Add the `/tmf-api/modelRegistryManagement` proxy entry beside `/tmf-api/event`. |
| `apps/studio/src/test/helpers.tsx` | Add `modelRegistry` to `fakeStudioClients`; add the admin fixtures. |
| `apps/studio/src/test/auth.test.tsx`, `apps/studio/src/test/usersAndGroupsScreen.test.tsx`, `apps/studio/src/test/usersAndGroupsEditors.test.tsx` | Existing hand-built `GalaxyStudioClients` literals gain the required `modelRegistry` stub (`modelRegistry: {} as unknown as GalaxyStudioClients['modelRegistry']`, the pattern already used for the other clients in those files). Test-only, no assertion change. (`deadLetterQueries.test.tsx` spreads `fake.clients`, so it needs no edit; `usersAndGroupsQueries.test.tsx`, `runtimeConfig.test.ts` and `studioFoundation.test.tsx` use `createGalaxyStudioClients`.) |
| `apps/studio/src/features/role-definitions/RoleDefinitionsScreen.tsx` | A11Y-1: capture the trigger element in `openCreate`/`openEdit` (`event.currentTarget`), keep it in a `dialogTrigger` state and call `useDialogFocusReturn(dialogOpen, dialogTrigger)` so closing the role form returns focus to its trigger (`role-definitions-new-role` / `role-edit-${id}`). No other change. |
| `apps/studio/src/features/model-registry/ModelRegistryScreen.tsx` | A11Y-1: capture the trigger element in the profile-form, bind/rebind and confirmation open handlers and call `useDialogFocusReturn` for each; replace the two ui-kit `ConfirmAction` usages for activate/deactivate with plain trigger buttons and the local `ConfirmDialog` (same labels, copy, test ids, outcomes and key handling). No other change. |
| `apps/studio/src/features/audit-trail/AuditTrailScreen.tsx` | A11Y-1: capture the `audit-inspect-${id}` trigger element when opening the detail dialog and call `useDialogFocusReturn(inspectId !== null, detailTrigger)`. No other change. |
| `apps/studio/README.md` | Routes, access table, env/proxy configuration, source map, interim-hosted note. |

**New files**

```text
apps/studio/src/
  lib/navigation.ts                             navigation entries, areas, canSeeEntry
  lib/auth/SessionCacheReset.tsx                 clears queryClient.clear() when auth status is signedOut (TM-2)
  lib/a11y/useDialogFocusReturn.ts               restores focus to the captured trigger on dialog close (A11Y-1)
  routes/RouteLoading.tsx                        lazy-chunk pending skeleton (route-loading)
  components/AdminScreenFrame.tsx                local frame: title, description, testId
  components/RefusalBanner.tsx                   local role="alert" 400/409 refusal banner
  components/ConfirmDialog.tsx                   local confirm dialog on the delivered Modal; trigger rendered by the screen (A11Y-1)
  features/admin-common/
    adminQueryKeys.ts                            query-key factory, ADMIN_LIST_LIMIT, filter types
    adminState.ts                                AdminListState, listState(), isForbidden(), correlationIdOf()
    adminResponse.ts                             expectList(), expectRecord() non-JSON guards
    adminCommand.ts                              PendingCommand<TBody>, classifyCommandError(), outcome types
  features/role-definitions/
    RoleDefinitionsScreen.tsx                    /admin/roles screen (RoleGate + list + dialogs)
    RoleFormDialog.tsx                           create/edit role dialog
    roleDefinitionsQueries.ts                    useAdminRoles, useCreateRole, useUpdateRole
  features/model-registry/
    ModelRegistryScreen.tsx                      /admin/model-registry screen
    ModelProfileFormDialog.tsx                   create/edit profile dialog
    AgentBindingDialog.tsx                       bind/rebind agent dialog
    modelRegistryQueries.ts                      profiles, bindings, commands, connectivity test
    modelRegistryFormat.ts                       state/outcome tones, timestamp/value formatters, profile-name lookup
  features/audit-trail/
    AuditTrailScreen.tsx                         /admin/audit screen (two independent lists)
    AuditFilters.tsx                             platform audit filter form (draft/applied)
    AuditEntryDetailDialog.tsx                   inspect one platform audit entry (detail read)
    auditTrailQueries.ts                         platform audit, audit entry detail, registry audit
    auditTrailFormat.ts                          formatValue, formatChangedField, formatTimestamp
```

No new layout primitive, store or shared package; screen-level 403 rendering uses
the delivered `AccessRefused` from `@galaxy/ui-kit` with the screen's own
`testId`. `Modal`, `DataTable`, `EmptyState`, `ErrorState`, `AccessRefused`,
`Skeleton`, `StatusBadge` are the delivered `ui-kit` components. The admin
screens do **not** use the delivered `ConfirmAction` (its internal trigger and
open state give apps/studio no way to restore focus): the activate/deactivate
confirmations use the local `ConfirmDialog` built on `Modal` (UI › Dialog focus
return). `ConfirmAction` stays delivered and unchanged for the delivered
reference-data and order-operations screens. `RoleFormDialog`,
`ModelProfileFormDialog`, `AgentBindingDialog` and `AuditEntryDetailDialog` are
unchanged (they already take controlled `open`/`onOpenChange`; the screen owns
the focus restore).

**New test files**

```text
apps/studio/src/test/adminNavigation.test.tsx        nav grouping, role matrix, direct addresses
apps/studio/src/test/roleDefinitionsScreen.test.tsx  loading/empty/error/refused, list/create/edit, status map
apps/studio/src/test/modelRegistryScreen.test.tsx    profiles, profile form, state confirmation, connectivity, bindings
apps/studio/src/test/auditTrailScreen.test.tsx       platform list/filters/inspect, registry list, per-list isolation
apps/studio/src/test/adminCommands.test.ts            idempotency-key lifecycle (same-key retry, no-key test)
apps/studio/src/test/modelRegistryProxy.test.ts       dev proxy target guard + vite config (node env)
apps/studio/src/test/modelRegistryRuntimeConfig.test.ts  env/base factory wiring (or extend runtimeConfig.test.ts)
apps/studio/src/test/adminAccessibility.test.tsx      axe (WCAG 2.2 AA) on each screen state and dialog, keyboard and focus-return assertions (A11Y-1)
apps/studio/src/test/sessionCache.test.tsx            sign-out clears the TanStack Query cache (SessionCacheReset, TM-2)
```

Existing tests must keep passing unchanged: `studioShell.test.tsx`,
`studioFoundation.test.tsx`, `usersAndGroupsScreen.test.tsx`,
`runtimeConfig.test.ts`, `deadLetterProxy.test.ts`,
`deadLetterScreen.test.tsx`, `referenceData.test.tsx` and the order-operations
suites (the delivered links and routes retain their role names and hrefs).

#### Navigation, route map and role matrix

**One source of truth — `apps/studio/src/lib/navigation.ts`.** Entries carry
their address, area and the role set that may see the entry; the grouped
navigation and the route guards read the same role sets (`ADMIN_ROLES` for the
three new routes, the delivered role sets for the rest).

```ts
import {
  ADMIN_ROLES,
  EVENT_OPERATOR_ROLES,
  ORDER_OPERATIONS_VIEW_ROLES,
  type Role,
} from './roles';

export type NavAreaId = 'operations' | 'admin';

/** Literal union of the nine addresses so `<Link to={entry.to}>` type-checks with no cast. */
export type NavAddress =
  | '/operations/reference-data'
  | '/operations/orders'
  | '/operations/umbrella-orders'
  | '/operations/fallout'
  | '/operations/dead-letter'
  | '/admin/users-and-groups'
  | '/admin/roles'
  | '/admin/model-registry'
  | '/admin/audit';

export interface NavEntry {
  readonly to: NavAddress;
  readonly label: string;
  readonly area: NavAreaId;
  /** Roles that may see the entry; `null` = every signed-in caller. */
  readonly roles: readonly Role[] | null;
  readonly testId: string;
}

export interface NavArea {
  readonly id: NavAreaId;
  readonly label: string;
  readonly entries: readonly NavEntry[];
}

export const NAV_AREAS: readonly NavArea[] = [
  {
    id: 'operations',
    label: 'Operations',
    entries: [
      { to: '/operations/reference-data', label: 'Reference data', area: 'operations', roles: null, testId: 'nav-link-reference-data' },
      { to: '/operations/orders', label: 'Orders', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-orders' },
      { to: '/operations/umbrella-orders', label: 'Umbrella orders', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-umbrella-orders' },
      { to: '/operations/fallout', label: 'Fallout', area: 'operations', roles: ORDER_OPERATIONS_VIEW_ROLES, testId: 'nav-link-fallout' },
      { to: '/operations/dead-letter', label: 'Dead letter', area: 'operations', roles: EVENT_OPERATOR_ROLES, testId: 'nav-link-dead-letter' },
    ],
  },
  {
    id: 'admin',
    label: 'Admin',
    entries: [
      { to: '/admin/users-and-groups', label: 'Users and groups', area: 'admin', roles: null, testId: 'nav-link-users-and-groups' },
      { to: '/admin/roles', label: 'Role definitions', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-role-definitions' },
      { to: '/admin/model-registry', label: 'Model registry', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-model-registry' },
      { to: '/admin/audit', label: 'Audit trail', area: 'admin', roles: ADMIN_ROLES, testId: 'nav-link-audit-trail' },
    ],
  },
];

export function canSeeEntry(granted: readonly Role[], entry: NavEntry): boolean {
  return entry.roles === null || entry.roles.some((role) => granted.includes(role));
}
```

- `RootLayout` obtains the canonical roles with `useRoles()` (already normalises
  `cognito:groups` through `rolesOfGroups`, so the legacy `order-operations`
  alias keeps working) and renders each area:

```tsx
<nav aria-label="Primary" className="flex flex-wrap items-start gap-6">
  {NAV_AREAS.map((area) => (
    <div key={area.id} role="group" aria-labelledby={`nav-area-${area.id}`} data-testid={`nav-${area.id}`}>
      <p id={`nav-area-${area.id}`} data-testid={`nav-area-${area.id}`} className="mb-1 text-xs font-medium uppercase text-muted-foreground">
        {area.label}
      </p>
      <ul className="flex flex-wrap gap-1">
        {area.entries
          .filter((entry) => canSeeEntry(granted, entry))
          .map((entry) => (
            <li key={entry.to}>
              <Link to={entry.to} data-testid={entry.testId} className={NAV_LINK_CLASS} activeProps={{ className: NAV_ACTIVE_CLASS }}>
                {entry.label}
              </Link>
            </li>
          ))}
      </ul>
    </div>
  ))}
</nav>
```

- **Route guard reads the same role sets:** each new screen's exported component
  wraps its body in `<RoleGate roles={ADMIN_ROLES}>` (the delivered pattern used
  by `OrdersScreen`, `FalloutQueueScreen`, `OrderDetailScreen`,
  `DeadLetterScreen`). The gate mounts before any query hook runs, so a miss
  renders the delivered `AccessRefused` default (`data-testid="access-refused"`,
  message `This screen requires one of these roles: admin.`) and **zero
  requests** are issued — the gated child never mounts.
- **Lazy route loading (route-level code splitting):** `router.tsx` imports
  `lazyRouteComponent` from `@tanstack/react-router` (verified exported in the
  installed 1.171.0) and declares the three routes:

```tsx
import { lazyRouteComponent } from '@tanstack/react-router';
import { RouteLoading } from './routes/RouteLoading';

const roleDefinitionsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/admin/roles',
  pendingComponent: RouteLoading,
  component: lazyRouteComponent(
    () => import('@/features/role-definitions/RoleDefinitionsScreen'),
    'RoleDefinitionsScreen',
  ),
});
const modelRegistryRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/admin/model-registry',
  pendingComponent: RouteLoading,
  component: lazyRouteComponent(
    () => import('@/features/model-registry/ModelRegistryScreen'),
    'ModelRegistryScreen',
  ),
});
const auditTrailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/admin/audit',
  pendingComponent: RouteLoading,
  component: lazyRouteComponent(
    () => import('@/features/audit-trail/AuditTrailScreen'),
    'AuditTrailScreen',
  ),
});
// rootRoute.addChildren([...delivered..., roleDefinitionsRoute, modelRegistryRoute, auditTrailRoute])
```

  `pendingComponent: RouteLoading` on each route is the Suspense fallback the
  router uses for that matched route's lazy import (`Match.js` resolves
  `route.options.pendingComponent`), so the loading skeleton shows while the
  screen chunk downloads and before the first read starts. `RouteLoading`
  renders `data-testid="route-loading" role="status" aria-label="Loading screen"`
  with three `Skeleton` bars (the same shape as the table loading state, so no
  layout shift when the screen replaces it). Setting it per route (not only on
  `createRouter`) keeps the behaviour visible to tests that build their own
  router from `routeTree` (as `studioRender.tsx` does).
- **Delivered routes/screens unchanged:** `indexRoute` (redirect to
  `/operations/reference-data`), reference data, orders, order detail, fallout,
  dead letter, umbrella orders, users and groups and the `$` catch-all keep their
  paths, search validation and components. Users and groups stays gated by its
  delivered server-side authority probe (not a `RoleGate`), reached from the
  Admin area.

**Route map, area, and role matrix**

| Address | Screen component | Area | Nav entry shown to | Route guard | Requests on gate miss |
|---|---|---|---|---|---|
| `/` | redirect → `/operations/reference-data` | — | — | delivered | — |
| `/operations/reference-data` | `ReferenceDataScreen` (delivered) | Operations | every signed-in caller (`roles: null`) | delivered | — |
| `/operations/orders` | `OrdersScreen` (delivered) | Operations | `orderOperations` or `admin` | delivered `RoleGate [ORDER_OPERATIONS_VIEW_ROLES]` | 0 |
| `/operations/orders/$orderId` | `OrderDetailScreen` (delivered) | Operations | `orderOperations` or `admin` | delivered `RoleGate` | 0 |
| `/operations/umbrella-orders` | `UmbrellaCockpitScreen` (delivered) | Operations | `orderOperations` or `admin` | delivered | — |
| `/operations/fallout` | `FalloutQueueScreen` (delivered) | Operations | `orderOperations` or `admin` | delivered `RoleGate` | 0 |
| `/operations/dead-letter` | `DeadLetterScreen` (delivered) | Operations | `eventOperator` or `admin` | delivered `RoleGate` | 0 |
| `/admin/users-and-groups` | `UsersAndGroupsScreen` (delivered) | Admin | every signed-in caller (`roles: null`) | delivered server authority probe inside | probe only (delivered) |
| `/admin/roles` | `RoleDefinitionsScreen` (new) | Admin | `admin` only (`ADMIN_ROLES`) | `<RoleGate roles={ADMIN_ROLES}>` | 0 |
| `/admin/model-registry` | `ModelRegistryScreen` (new) | Admin | `admin` only (`ADMIN_ROLES`) | `<RoleGate roles={ADMIN_ROLES}>` | 0 |
| `/admin/audit` | `AuditTrailScreen` (new) | Admin | `admin` only (`ADMIN_ROLES`) | `<RoleGate roles={ADMIN_ROLES}>` | 0 |
| `$` (catch-all) | `NotFoundRoute` (delivered) | — | every signed-in caller | delivered | — |

Role matrix outcomes (four fixtures, matching the spec scenarios):

| Caller (`cognito:groups`) | Operations area entries | Admin area entries |
|---|---|---|
| `admin` | Reference data, Orders, Umbrella orders, Fallout, Dead letter | Users and groups, Role definitions, Model registry, Audit trail |
| `catalogManager` | Reference data | Users and groups |
| `orderOperations` | Reference data, Orders, Umbrella orders, Fallout | Users and groups |
| `eventOperator` | Reference data, Dead letter | Users and groups |

Tests assert entry **presence/absence and Admin-area membership** (`within(getByTestId('nav-admin'))`), not the enumeration order of the admin scenario's sentence (grouped rendering is Operations then Admin; HLD advisory).

#### Shared admin screen state machine (HLD questions 2 and 9)

Each admin screen follows the same state precedence. "Refused" covers both the
client gate miss and a platform 403; the two use different `AccessRefused`
test ids so tests can tell them apart (gate miss: delivered `access-refused`;
platform 403: `<screen>-access-refused`).

```mermaid
flowchart TD
    GATE{"RoleGate [admin]<br/>useRoles() contains admin?"}
    GATE -- miss --> REFUSE_GATE["AccessRefused<br/>testid=access-refused<br/>message naming admin<br/>zero requests, no data"]
    GATE -- pass --> MOUNT["Screen mounts; read query(ies) issue"]
    MOUNT --> PENDING{"query.isPending?"}
    PENDING -- yes --> LOAD["Skeleton / DataTable table-loading<br/>(role=status, aria-label=Loading)"]
    PENDING -- no --> ERR{"query.error?"}
    ERR -- "ApiError 403" --> REFUSE_403["AccessRefused testid=<screen>-access-refused<br/>reason + correlationId<br/>removeQueries(admin prefix)"]
    ERR -- "other error (400/401/404/503/network/non-JSON)" --> ERRSTATE["ErrorState testid=error-state<br/>correlationId (null if none) + Retry=refetch()"]
    ERR -- no --> EMPTY{"rows.length == 0?"}
    EMPTY -- yes --> EMPTYSTATE["EmptyState testid=<screen>-empty<br/>with next action where one exists"]
    EMPTY -- no --> DATA["DataTable rows + controls"]
```

- **Derived once per screen (`features/admin-common/adminState.ts`):**
  `listState(query)` → `'loading' | 'empty' | 'error' | 'data'`; `isForbidden(error)`
  = `error instanceof ApiError && error.status === 403`; `correlationIdOf(error)`
  = `error instanceof ApiError ? error.parsed.correlationId : null`.
- **State precedence across a screen with more than one read** (only the Audit
  trail screen): any `403` from either read wins → screen-level `AccessRefused`
  with that error's reason and correlation id and `removeQueries` for the
  `admin` cache prefix (both lists cleared). A non-403 failure belongs to its
  own list only: that list renders `ErrorState` with its correlation id and a
  Retry that refetches **that list's query alone**, while the other list keeps
  its rows (implemented by each section passing its own `error`, `isLoading`,
  `onRetry`, `correlationId` to its own `DataTable`).
- **Never an empty list in place of a failed read:** `DataTable` checks `error`
  before `isLoading` and before `rows.length === 0`, and the screens never render
  `EmptyState` while a query is pending or errored; `rows` come from `query.data`
  only on success.
- **`ErrorState` retry semantics:** `onRetry={() => void query.refetch()}` on the
  failed query only (`retry: false` on the QueryClient means no automatic
  retries). `ErrorState` carries the correlation id from `ApiError.parsed.correlationId`
  (null for network/non-JSON failures); the delivered component's test ids
  (`error-state`, `error-correlation-id`, `error-retry`) are used inside the
  screen (or with a `testId` override on a section/dialog-scoped `ErrorState`).
- **Refusal clearing:** on a 403 from any read or command the screen sets a
  `refusal: { reason: string; correlationId: string | null } | null` state and an
  effect runs
  `queryClient.removeQueries({ predicate: (q) => q.queryKey[0] === 'admin' })`,
  so no cached role/profile/binding/audit row remains and the screen renders
  `AccessRefused testId="<screen>-access-refused"` with the server `reason` and
  `correlationId` (ui-kit child ids `access-refused-reason`,
  `access-refused-correlation-id`). The cache prefix `admin` is distinct from the
  delivered `identity` prefix used by Users and groups, so a 403 never clears
  that delivered screen's cache.
- **Result-state type:**

```ts
// features/admin-common/adminState.ts
export type AdminListState = 'loading' | 'empty' | 'error' | 'data';
export interface RefusalState {
  readonly reason: string;
  readonly correlationId: string | null;
}
```

- **Dialogs and commands** keep their own local state (form fields, validation
  message, `failure`, `pending: PendingCommand<...> | null`, `busy`) and follow
  the command lifecycle below. The activate/deactivate confirmation is the local
  `ConfirmDialog` built on the delivered `Modal` (Radix dialog); the other
  dialogs use the delivered `Modal` (UI › Dialog focus return).

#### Command idempotency lifecycle (HLD question 2, Decision D5)

One `Idempotency-Key` per submission, minted once with the delivered
`idempotencyKey()` helper (`crypto.randomUUID()`), kept with the form/confirmation
state and reused on every retry of the **same** submission; a user-edited
submission is a new submission and gets a new key. The connectivity test sends
no key.

```ts
// features/admin-common/adminCommand.ts
export interface PendingCommand<TBody> {
  /** Minted once per submission with idempotencyKey(); reused on every retry. */
  readonly key: string;
  readonly kind: 'create' | 'update' | 'activate' | 'deactivate' | 'bind' | 'rebind';
  readonly targetId?: string;
  readonly body: TBody;
}

export type CommandOutcome = 'forbidden' | 'refusal' | 'retryable';

/** 403 → forbidden; 400/409 → refusal; anything else (503/5xx/network/non-JSON) → retryable. */
export function classifyCommandError(error: unknown): CommandOutcome;
```

| Control | When the key is minted | Retry | User edit / new intent | Success / dismiss |
|---|---|---|---|---|
| Role create (`POST /role`) | on first valid `handleSubmit` → `PendingCommand\{key: idempotencyKey(), kind: 'create', body}` | Retry re-sends the same `pending.body` with the same `pending.key` (503/network) | any field change clears `pending` (and its key); the next submit mints a new key | success closes the dialog and clears `pending` |
| Role update (`PATCH /role/{id}`) | on valid submit when the minimal diff is non-empty → new key; empty diff closes with no request | same as create | field change clears `pending` → new key | success closes and clears |
| Profile create / update | same pattern with `ModelProfileCreate` / minimal `ModelProfileUpdate` | same | same | same |
| Profile activate / deactivate (local `ConfirmDialog`) | first `onConfirm` for a `(profileId, action)` confirmation → key kept in a ref keyed `profileId\|action`; re-used across retries and re-open of the same confirmation | a 503 leaves the key ref in place; the screen-level `ErrorState` Retry re-sends the same action with the same key | switching profile/action mints a new key; a dismissed confirmation never calls `onConfirm` → no key, no request | success clears the key ref and the outcome state |
| Bind (`POST /agentModelBinding`) / rebind (`PATCH /agentModelBinding/{id}`) | on valid submit when the form differs → new key | 503/network re-sends the same body with the same key | choosing another profile or editing the agent clears `pending` → new key; closing without saving sends nothing | success closes and clears |
| Connectivity test (`POST /modelProfile/{id}/test`) | **no key** — the request is built with `params: { path: { id } }` only and no `Idempotency-Key` header; a 503 Retry re-probes | re-runs the same probe | n/a | result kept in screen state |

Rules enforced by the query hooks (interfaces mirror the delivered
`usersAndGroupsQueries.ts` pattern): each command input accepts an optional
`idempotencyKey` which the caller supplies from its `PendingCommand`; if omitted
the hook mints a fresh one (for one-off commands). The hooks put the key on the
generated client call with `params: { header: { 'Idempotency-Key': key } }`. A
failed command does not consume its key (server behaviour, HLD D5); a retry
sending the same key and body applies the change once. Keys are never logged or
persisted.

#### Service and query layer (HLD question 2)

TanStack Query defaults from `App.tsx` are unchanged (`queries: { retry: false,
staleTime: 5_000 }`, `mutations: { retry: false }`). Admin list queries are
declared with `staleTime: 0` and `refetchOnMount: 'always'` so every screen open
re-reads (the HLD's "reads on open and after its own accepted commands", no
polling, no live subscription); they add **no** `refetchInterval`. `retry:
false` is inherited. Query keys all live under one `admin` prefix:

```ts
// features/admin-common/adminQueryKeys.ts
export const ADMIN_LIST_LIMIT = 200;

export type AuditOutcome = 'success' | 'denied' | 'failed';

export interface PlatformAuditFilters {
  readonly actor: string;        // trimmed, '' = no filter
  readonly action: string;       // trimmed, '' = no filter
  readonly outcome: AuditOutcome | '';
  readonly createdFrom: string;  // ISO 8601 UTC, '' = no filter
  readonly createdTo: string;    // ISO 8601 UTC, '' = no filter
}

export const EMPTY_AUDIT_FILTERS: PlatformAuditFilters = {
  actor: '', action: '', outcome: '', createdFrom: '', createdTo: '',
};

export const adminQueryKeys = {
  roles: ['admin', 'identity', 'roleList'] as const,
  platformAudit: (filters: PlatformAuditFilters) =>
    ['admin', 'identity', 'auditEntryList', filters] as const,
  auditEntry: (id: string) => ['admin', 'identity', 'auditEntry', id] as const,
  modelProfiles: ['admin', 'modelRegistry', 'modelProfileList'] as const,
  agentBindings: ['admin', 'modelRegistry', 'agentModelBindingList'] as const,
  registryAudit: ['admin', 'modelRegistry', 'registryAuditEntryList'] as const,
} as const;
```

| Hook (file) | Operation and query | Query key | Notes |
|---|---|---|---|
| `useAdminRoles` (`roleDefinitionsQueries.ts`) | `GET /role?limit=200` | `roles` | returns `Role[]`; `expectList` guard |
| `useCreateRole` | `POST /role` + `Idempotency-Key` | mutation `['admin', 'createRole']` | `onSettled` invalidates `roles` |
| `useUpdateRole` | `PATCH /role/{id}`, `Content-Type: application/merge-patch+json`, `Idempotency-Key` | mutation `['admin', 'updateRole']` | `onSettled` invalidates `roles` |
| `useModelProfiles` (`modelRegistryQueries.ts`) | `GET /modelProfile?limit=200` | `modelProfiles` | returns `ModelProfile[]`; `expectList` guard (non-JSON fallback rejected) |
| `useAgentBindings` | `GET /agentModelBinding?limit=200` | `agentBindings` | returns `AgentModelBinding[]`; `expectList` guard |
| `useCreateModelProfile` | `POST /modelProfile` + `Idempotency-Key` | mutation `['admin', 'createModelProfile']` | `onSettled` invalidates `modelProfiles` |
| `useUpdateModelProfile` | `PATCH /modelProfile/{id}` merge-patch + `Idempotency-Key` | mutation `['admin', 'updateModelProfile']` | `onSettled` invalidates `modelProfiles` |
| `useActivateModelProfile` / `useDeactivateModelProfile` | `POST /modelProfile/{id}/activate` / `/deactivate` + `Idempotency-Key` | mutations `['admin', 'activateModelProfile']` / `['admin', 'deactivateModelProfile']` | `onSettled` invalidates `modelProfiles` |
| `useTestModelProfile` | `POST /modelProfile/{id}/test` — **no `Idempotency-Key`** | mutation `['admin', 'testModelProfile']` | no invalidation (read-only probe) |
| `useCreateAgentBinding` | `POST /agentModelBinding` + `Idempotency-Key` | mutation `['admin', 'createAgentBinding']` | `onSettled` invalidates `agentBindings` |
| `useRebindAgent` | `PATCH /agentModelBinding/{id}` merge-patch `{ profileName }` + `Idempotency-Key` | mutation `['admin', 'rebindAgent']` | `onSettled` invalidates `agentBindings` |
| `usePlatformAuditEntries(filters)` (`auditTrailQueries.ts`) | `GET /auditEntry?limit=200` + non-empty `actor`/`action`/`outcome`/`createdFrom`/`createdTo` | `platformAudit(filters)` | returns `Paged<AuditEntry>` with `X-Total-Count`; `expectList` guard |
| `useAuditEntry(id)` | `GET /auditEntry/{id}` (`enabled: id !== null`) | `auditEntry(id)` | returns `AuditEntry`; `expectRecord` guard; 404 = not found |
| `useRegistryAuditEntries` | `GET /registryAuditEntry?limit=200` | `registryAudit` | returns `Paged<RegistryAuditEntry>` with `X-Total-Count`; `expectList` guard |

`Paged<T>` is `{ items: T[]; total: number | null }` (total read from the
response `X-Total-Count` header); the list `DataTable`s render a footer when
`total !== null && total > items.length` ("Showing the newest 200 of N
entries.").

**Invalidation map (the "refusal-driven refresh" uses the same `onSettled`
invalidation):**

| Command | Invalidates on settle (success or 400/409 refusal) | 403 outcome |
|---|---|---|
| create role / update role | `adminQueryKeys.roles` | screen refusal + clear all `admin` keys |
| create profile / update profile | `adminQueryKeys.modelProfiles` (+ `agentBindings` not needed — bindings carry profile names only, and the bind/rebind dialog reads the fresh profiles list) | screen refusal + clear all `admin` keys |
| activate / deactivate profile | `adminQueryKeys.modelProfiles` (a 409 "already inactive/active" refreshes the state shown) | screen refusal + clear all `admin` keys |
| bind / rebind agent | `adminQueryKeys.agentBindings` | screen refusal + clear all `admin` keys |
| connectivity test | none (result is local state; no list changes) | screen refusal + clear all `admin` keys |

The mutations invalidate in `onSettled` (the delivered `usersAndGroupsQueries.ts`
pattern), so a 400/409 refusal refreshes the affected list; on 403 the screen's
refusal effect then removes the `admin` queries and renders `AccessRefused`.

**Response guards (`features/admin-common/adminResponse.ts`):**

```ts
export function expectList<T>(data: unknown, interfaceName: string): T[] {
  if (!Array.isArray(data)) {
    throw new Error(
      `The ${interfaceName} interface returned an unexpected response (not a JSON array). ` +
        'If this Studio is hosted and the API path is not forwarded, run Studio locally through the dev proxy.',
    );
  }
  return data as T[];
}

export function expectRecord<T>(data: unknown, interfaceName: string): T {
  if (
    data === null ||
    typeof data !== 'object' ||
    Array.isArray(data) ||
    typeof (data as { id?: unknown }).id !== 'string'
  ) {
    throw new Error(
      `The ${interfaceName} interface returned an unexpected response (not a JSON object).`,
    );
  }
  return data as T;
}
```

Each list hook applies `expectList(res.data, 'identity-access role')` (or the
model-registry / audit name); each detail hook applies `expectRecord`. A
non-JSON 200 (HTML SPA fallback) fails the guard, throws a plain `Error` with no
correlation id, and renders `ErrorState` with Retry — never data, never an empty
list.

#### Rendering conventions

- **Copy and screen frames:** each screen renders
  `<AdminScreenFrame testId="<screen>-screen" title="…" description="…">` with a
  fixed heading and description:
  - Role definitions — "List, create and update role records. Assigning roles to
    users happens in Users and groups."
  - Model registry — "Manage bring-your-own-model profiles and the
    agent-to-profile bindings that resolve them at runtime. Secret references
    only — no credential value is shown or accepted."
  - Audit trail — "Platform audit entries and model-registry audit entries,
    newest first."
- **Server text is rendered as React text nodes only** (never
  `dangerouslySetInnerHTML`, never a URL or HTML injected from a response):
  every `reason`, `message`, `correlationId`, `actor`, `action`, `target`,
  changed-field value and rejected-input message is placed inside a JSX text
  child or `<code>` child.
- **Status is never conveyed by colour alone:** profile `state`
  (`active`/`inactive`) renders with the delivered `StatusBadge`
  (`status={profile.state}`, `tone={profile.state === 'active' ? 'success' : 'cancelled'}`,
  `label={profile.state}`, `testId={\`model-profile-state-${id}\`}`);
  platform audit `outcome` renders with `StatusBadge`
  (`tone={outcome === 'success' ? 'success' : 'danger'}`, `label={outcome}`,
  `testId={\`audit-outcome-${id}\`}`); connectivity `status` renders with
  `StatusBadge` (`healthy` → success, `unhealthy` → danger, `label={status}`,
  `testId="model-registry-connectivity-status"`). The `role-system` cell renders
  the text `System role` or `Not a system role` (no colour-only signal).
- **Formatters (`modelRegistryFormat.ts`, `auditTrailFormat.ts`):**
  `formatValue(value)` renders `null`/`undefined` as `—` and booleans/numbers as
  `String(value)`; `formatChangedField(change)` renders
  `${field}: ${formatValue(oldValue)} → ${formatValue(newValue)}`;
  `formatTimestamp(iso)` renders the ISO string verbatim (the platform's UTC
  value) or `—` when absent; `formatList` renders an empty array as `—`.
  No date library is added.
- **`DataTable` usage:** every list passes `caption`, `columns` (with
  `cellTestId` prefixes), `rows` (from query data only), `rowKey`,
  `rowTestId`, `isLoading={query.isPending}`, `error={query.error}`,
  `onRetry={() => void query.refetch()}`, `correlationId={correlationIdOf(query.error)}`,
  and `empty={<EmptyState testId="…" …/>}`. `DataTable` renders `table-loading`
  while loading, `error-state` with `error-retry` on error (never `table-empty`
  in place of an error), and `table-empty` wrapping the supplied `EmptyState`
  when the successful list is empty.
- **No polling and no live subscription:** the admin screens register no
  AppSync Events subscription (`LiveEventsProvider` channels are not used) and
  set no `refetchInterval`; a change made elsewhere appears on the next open
  (every mount re-reads) or reload.

#### Role definitions screen (HLD question 3)

`/admin/roles` → `RoleDefinitionsScreen` (route lazy chunk; `<RoleGate roles={ADMIN_ROLES}>`).

- **List (`GET /role?limit=200`):** `DataTable` caption "Roles", rows in server
  order, `rowTestId="role-row"`, columns:
  - `Name` (cellTestId `role-name`),
  - `Description` (cellTestId `role-description`; `—` when empty),
  - `System` (cellTestId `role-system`; text `System role` / `Not a system role`),
  - `Actions` (Edit button `role-edit-${id}`, `aria-label={\`Edit role ${role.name}\`}`).
  Empty state `testId="role-definitions-empty"`, title "No roles yet",
  description "Create a role to name a set of platform permissions.", action =
  the "New role" button. "New role" primary button `role-definitions-new-role`
  is rendered in the section header whenever the list has roles, and inside the
  empty state when it has none.
- **Form dialog (`RoleFormDialog`, delivered `Modal`):** create (no `role` prop)
  or edit (existing `role`).
  - Fields:
    - `name` — create: `<input data-testid="role-form-name">` (label "Role
      name", `autoComplete="off"`, `disabled={busy}`); edit non-system: same input
      seeded from the role; edit system (`isSystem === true`): **read-only text**
      `<p data-testid="role-form-name-readonly">{role.name}</p>` with the label
      "Role name (system role — not editable)" and **no input control**.
    - `description` — `<textarea>` or `<input>` `data-testid="role-form-description"`
      (label "Description", optional).
  - **Only client rule:** the role name trimmed must be non-empty; otherwise
    set `validationError = 'Role name is required.'`, render it
    `role="alert" data-testid="role-form-name-error"` (naming the name field,
    wired with `aria-invalid` and `aria-describedby` on the input), move focus to
    the name input and **submit no request**. No other client-side validation and
    no server-rule duplication (duplicate name, invalid payload and platform
    refusals are the server's 400/409 rendered verbatim). No `maxLength`.
  - **Create submit:** body `RoleCreate = { name: trimmedName, ...(trimmedDescription ? { description: trimmedDescription } : {}) }`
    sent with `POST /role` and the `PendingCommand` key.
  - **Edit submit:** build a minimal `RoleUpdate` diff against the loaded role:
    include `name` only if `!role.isSystem && trimmedName !== role.name`; include
    `description` only if `trimmedDescription !== (role.description ?? '')`
    (an empty string clears the description). An empty diff closes the dialog
    and sends nothing. Sent as `PATCH /role/{id}` with
    `Content-Type: application/merge-patch+json` and the `PendingCommand` key.
  - **Non-system rename:** the diff carries `name` (and `description` when
    changed) in one `PATCH`; the delivered handler renames the backing group;
    a 409/400 refusal is rendered in the banner and the list refreshed (shows the
    old name).
  - **Command outcomes:** as in the command lifecycle — 2xx closes the dialog
    and the `onSettled` invalidation re-reads `roles`; 400/409 shows the
    `RefusalBanner` inside the dialog (`data-testid="role-form-error"`,
    children `-reason`, `-message`, `-correlation-id`), keeps the form values and
    the refreshed list shows the unchanged role; 403 calls the screen's
    `onAccessRefused(error)` → screen renders `AccessRefused` with reason and
    correlation id and clears the `admin` cache (dialog unmounts); 503/network
    shows `ErrorState` `testId="role-form-error-state"` with correlation id
    (null for network) and a Retry that re-sends the **same body with the same
    `Idempotency-Key`** while the form values stay.
  - Buttons: `role-form-save` ("Create role" / "Save changes"), `role-form-cancel`.
- **Platform roles are seeded, never created here (TM-1):** the `admin` role is a
  seeded system role (`isSystem === true`), listed by the screen with `System
  role` and its name read-only (no input control); the screen cannot mark a
  created role as a system role (the delivered `POST /role` cannot set
  `is_system`; the column defaults to `false`), so an `admin` row created from
  the screen would be non-system and its name editable, and renaming it renames
  the backing `admin` Cognito group and locks out every administrator. The
  seed task makes `admin` a system role (Configuration › Seed task — `admin`
  system role); neither the demo nor the runbook creates `admin` (or any
  platform/Cedar role name) from the screen. The delivered server refuses a
  system role's name change (`roles.py` skips `name` when `is_system`); a later
  `identity-access` hardening will refuse renaming platform role names regardless
  of `is_system` (TM-1 follow-up, owner `solution-architect`, Risks /
  Trade-offs).
- **Error precedence on the screen:** read 403 → screen refusal
  (`role-definitions-access-refused`); read other error → `ErrorState` with the
  correlation id and Retry refetching `roles` only; loading → `table-loading`;
  empty → `role-definitions-empty`; data → table.

#### Model registry screen (HLD question 4)

`/admin/model-registry` → `ModelRegistryScreen` (route lazy chunk;
`<RoleGate roles={ADMIN_ROLES}>`). Two sections on one screen, each with its own
`DataTable` and its own read state, sharing the read-error precedence (any read
403 → screen refusal `model-registry-access-refused`; a non-403 read failure
shows `ErrorState` in that section only).

- **Profiles section (`data-testid="model-registry-profiles"`), `GET /modelProfile?limit=200`:**
  `DataTable` caption "Model profiles", `rowTestId="model-profile-row"`, columns:
  - `Name` (`model-profile-name`), `Provider` (`model-profile-provider`),
    `Base URL` (`model-profile-base-url`), `Model identifier`
    (`model-profile-model-id`), `Auth type` (`model-profile-auth-type`),
    `Secret reference` (`model-profile-secret-reference` — the reference text
    only, never a credential value), `Timeout (s)` (`model-profile-timeout`,
    `align: 'end'`), `Max tokens` (`model-profile-max-tokens`, `align: 'end'`),
    `Fallback` (`model-profile-fallback`; profile name or `—`), `State`
    (`model-profile-state`; `StatusBadge` icon + label), `Actions`.
  - Actions per row: `Edit` (`model-profile-edit-${id}`), the connectivity
    `Test` button (`model-profile-test-${id}`), and a plain state-change trigger
    button that opens the local `ConfirmDialog` (UI › Dialog focus return): when
    `state === 'active'` the trigger is `Deactivate`
    (`model-profile-deactivate-${id}`); when `state === 'inactive'` the trigger
    is `Activate` (`model-profile-activate-${id}`).
  - Empty state `model-registry-profiles-empty`, title "No model profiles yet",
    description "Create a profile to name the runtime configuration of a
    language model.", action = "New profile".
  - "New profile" button `model-registry-new-profile` in the section header (and
    in the empty state).
- **Profile form (`ModelProfileFormDialog`, delivered `Modal`):** create (no
  `profile`) or edit (existing `profile`).
  - Fields and test ids:
    - `name` — create: input `model-profile-form-name`; edit: read-only text
      `model-profile-form-name-readonly` with label "Profile name (immutable)" and
      **no input control**.
    - `provider` — input `model-profile-form-provider`
    - `baseUrl` — input `model-profile-form-base-url`, `type="text"` (not
      `type="url"` so browser-native validation never blocks the server's 400),
      `inputMode="url"`, `autoComplete="off"`
    - `modelId` — input `model-profile-form-model-id`
    - `authType` — `<select data-testid="model-profile-form-auth-type">` with the
      two contract options `apiKey`, `oauth2ClientCredentials`
    - `secretReference` — **text** input `model-profile-form-secret-reference`
      (label "Secret reference"), `autoComplete="off"`; helper text
      `model-profile-form-secret-help`: "A Secrets Manager ARN or name under the
      `galaxy-model-` prefix — never a credential value." **No credential-value
      control exists anywhere on the screen** (no `type="password"`, no
      "credential"/"api key"/"token" field); the reference is rendered as text in
      the form and the table.
    - `timeoutSeconds` — input `model-profile-form-timeout`, `type="text"`
      `inputMode="numeric"`
    - `maxTokens` — input `model-profile-form-max-tokens`, `type="text"`
      `inputMode="numeric"`
    - `fallbackProfileName` — `<select data-testid="model-profile-form-fallback">`
      whose options come from the profiles list: one `<option value="">` **"No
      fallback"** plus every existing profile name **except the profile being
      edited** (a profile cannot fall back to itself; cross-profile cycles such
      as `fast → reasoning → fast` remain in the list and are refused by the
      platform, rendered verbatim). Selecting a profile sets its name with no
      text typed; selecting "No fallback" clears the fallback.
    - No `state` field in the form (state changes only through the confirmed
      Activate/Deactivate).
    - **No client-side validation rule** (D9): numeric inputs are parsed with
      `Number(value)` (empty string → omitted from the body); a malformed or
      missing value is the server's 400 naming the field, rendered verbatim.
  - **Create submit:** `ModelProfileCreate` body `{ name, provider, baseUrl,
    modelId, authType, secretReference, timeoutSeconds, maxTokens,
    ...(fallbackProfileName ? { fallbackProfileName } : {}) }` (the contract's
    create schema rejects `null` for `fallbackProfileName`, so an absent fallback
    is omitted). Sent `POST /modelProfile` with the key.
  - **Edit submit:** a minimal `ModelProfileUpdate` diff against the loaded
    profile over the eight mutable fields; `fallbackProfileName` is sent as
    `null` when the fallback is cleared (the update schema allows `string|null`)
    and as the name when set; `name` and `state` are never in the body. Empty
    diff closes with no request. Sent `PATCH /modelProfile/{id}` merge-patch with
    the key.
  - **Command outcomes:** 2xx closes and invalidates `modelProfiles`; 400/409
    renders the `RefusalBanner` in the dialog (`model-profile-form-error` +
    `-reason`/`-message`/`-correlation-id`) and keeps form values while the
    refreshed list shows the unchanged profile (400 `InvalidInput` naming
    `baseUrl`, a fallback cycle message, 409 duplicate name); 403 →
    `onAccessRefused` → screen `AccessRefused` + clear cache; 503/network →
    `ErrorState` `model-profile-form-error-state` with Retry re-sending the same
    body + same key, form values kept.
- **Activate / deactivate confirmation (local `ConfirmDialog` on the delivered
  `Modal`, keyboard-operable Radix dialog; UI › Dialog focus return):**
  - Deactivate (profile active): trigger label `Deactivate`,
    `title={\`Deactivate profile "${name}"?\`}`,
    `description="A deactivated profile cannot be resolved for new agent runs.
    Agents bound to it fail to resolve until it is activated or rebound."`,
    `confirmLabel="Deactivate profile"`, `destructive`,
    trigger test id `model-profile-deactivate-${id}`,
    dialog test id `model-profile-deactivate-dialog-${id}`,
    confirm test id `model-profile-deactivate-confirm-${id}`.
  - Activate (profile inactive): trigger label `Activate`,
    `title={\`Activate profile "${name}"?\`}`,
    `description="An active profile can be resolved for new agent runs."`,
    `confirmLabel="Activate profile"`, not destructive, test ids
    `model-profile-activate-${id}`, `model-profile-activate-dialog-${id}`,
    `model-profile-activate-confirm-${id}`.
  - Wiring: the trigger button is rendered by the screen (`onClick` captures
    `event.currentTarget` and opens the confirmation); `onConfirm` mints/reuses
    the key ref for `(profileId, action)` (command lifecycle), calls the
    activate/deactivate hook, and never throws — it maps the outcome to screen
    state and resolves so `ConfirmDialog` closes (`onConfirm` resolve →
    `onOpenChange(false)`):
    - 2xx → clear outcome and key ref; `onSettled` invalidation re-reads the
      profiles so the row shows the new state (active → offers Activate only;
      inactive → offers Deactivate only);
    - 400/409 → clear key ref; set screen-level `commandRefusal`
      (`RefusalBanner data-testid="model-registry-state-error"` with reason,
      message, correlation id — e.g. `Conflict` for an already-inactive profile
      — while the `onSettled` refresh shows the new state);
    - 403 → `onAccessRefused` → screen `AccessRefused` with reason and
      correlation id, cache cleared (change not applied);
    - 503/network → keep the key ref; set screen-level `commandError` →
      `ErrorState data-testid="model-registry-command-error"` above the profiles
      section with the correlation id (null for network) and a Retry that
      re-sends the same action with the same key.
  - Dismissing (Cancel, Escape, overlay) never calls `onConfirm` → no key minted,
    no request, state unchanged; `useDialogFocusReturn` returns focus to the
    captured trigger on close (the confirmation trigger stays connected on a
    dismissal; a confirmed state change replaces it, so the `isConnected` guard
    skips the detached node).
- **Connectivity test:**
  - Trigger `model-profile-test-${id}` (disabled while that profile's test is in
    flight). The hook calls `POST /modelProfile/{id}/test` with **no
    `Idempotency-Key` header** and no body. It never invalidates the list.
  - On start, any previous result for that profile is removed from
    `connectivityResults` (so a stale result is never shown as this test's
    result).
  - Success: store `ModelProfileTestResult` in
    `connectivityResults[profileId]` and render the result region
    `<section data-testid="model-registry-connectivity" aria-live="polite" aria-label="Connectivity test results">`
    with one entry per tested profile
    (`data-testid={\`model-registry-connectivity-${profileId}\`}`) showing:
    tested profile name (`model-registry-connectivity-profile`), status
    `StatusBadge` (`model-registry-connectivity-status`, `healthy` or
    `unhealthy`), reason (`model-registry-connectivity-reason`: the platform's
    reason for `unhealthy`, `—` when healthy), and test time
    (`model-registry-connectivity-time`: `testedAt` verbatim). No credential
    value is rendered; the stored configuration is unchanged.
  - Failure: 403 → screen `AccessRefused` with reason and correlation id (no
    result status for that profile); 400/404 → `RefusalBanner`
    `data-testid="model-registry-test-error"` (reason, message, correlation id)
    and no result; 503/network → `ErrorState`
    `data-testid="model-registry-test-error-state"` with correlation id (null
    for network) and a Retry that re-runs the same test for that profile (no
    key).
- **Bindings section (`data-testid="model-registry-bindings"`), `GET /agentModelBinding?limit=200`:**
  `DataTable` caption "Agent model bindings", `rowTestId="agent-binding-row"`,
  columns `Agent` (`agent-binding-agent`), `Profile` (`agent-binding-profile`),
  `Actions` (Rebind button `agent-binding-rebind-${id}`,
  `aria-label={\`Rebind ${binding.agent}\`}`). Empty state
  `model-registry-bindings-empty`, title "No agent bindings yet", description
  "Bind an agent to an active profile."; the section header carries "Bind agent"
  (`model-registry-bind-agent`) alongside "New profile" (both always available
  when data is shown; in empty states too).
- **Bind / rebind dialog (`AgentBindingDialog`, delivered `Modal`):**
  - Rebind (existing binding): `agent` shown read-only
    (`agent-binding-form-agent-readonly`); `profileName` is a
    `<select data-testid="agent-binding-form-profile">` listing **only the active
    profiles** from the loaded profiles list (`profiles.filter(p => p.state ===
    'active').map(p => p.name)`), plus a placeholder option "Select an active
    profile" (`value=""`, not submittable). If no active profile exists, the
    select is empty and a hint `agent-binding-form-no-active` ("No active
    profiles — activate a profile first.") shows; the save button stays disabled
    with no request on click.
  - Bind (new binding): `agent` is a text `<input data-testid="agent-binding-form-agent">`
    (trimmed; required for a body — a blank agent is left to the server's 400,
    no client rule), same active-profile `<select data-testid="agent-binding-form-profile">`.
  - Submit: rebind → `PATCH /agentModelBinding/{id}` merge-patch
    `{ profileName }`; bind → `POST /agentModelBinding` `{ agent, profileName }`;
    both carry the `PendingCommand` key; exactly one binding-change request per
    submit. Closing without saving sends nothing and discards the pending key.
  - Outcomes: 2xx closes, invalidates `agentBindings` and the list shows the new
    binding on re-open; 400 `InvalidInput` naming a missing profile / 409
    already-bound agent → `RefusalBanner` (`agent-binding-form-error` +
    `-reason`/`-message`/`-correlation-id`), bindings list refreshed and
    unchanged; 403 → screen `AccessRefused` + cache cleared; 503/network →
    `ErrorState` `agent-binding-form-error-state` with Retry re-sending the same
    body + same key, form values kept.

#### Audit trail screen (HLD question 5)

`/admin/audit` → `AuditTrailScreen` (route lazy chunk;
`<RoleGate roles={ADMIN_ROLES}>`). Two independent list sections (`audit-trail-platform`,
`audit-trail-registry`), each with its own query state, `DataTable`, `ErrorState`
and `EmptyState`, so one failing read keeps the other list's rows and retries
alone. `limit=200` for both lists (bounded newest-first page); the server order is
relied on (no client sort).

- **Platform audit section (`data-testid="audit-trail-platform"`), `GET /auditEntry`:**
  - **Filter form (`AuditFilters`, `<form data-testid="audit-filters-form">`):**
    - `actor` text `audit-filter-actor` (trimmed)
    - `action` text `audit-filter-action` (trimmed)
    - `outcome` select `audit-filter-outcome`: `Any` (`''`), `success`, `denied`,
      `failed` (the contract enum)
    - `createdFrom` `<input type="datetime-local" data-testid="audit-filter-created-from">`
    - `createdTo` `<input type="datetime-local" data-testid="audit-filter-created-to">`
    - `Apply` submit button `audit-filters-apply`; `Clear` button
      `audit-filters-clear`.
  - **Draft vs applied:** the form edits `draftFilters`; the query key and
    request use `appliedFilters`. `Apply` builds `PlatformAuditFilters` from the
    draft and sets `appliedFilters` (triggering a read with those values);
    `Clear` resets both to `EMPTY_AUDIT_FILTERS` (the read then carries no filter
    params and shows both entries). Typing alone issues no request.
  - **Query-parameter mapping:** empty fields are omitted from `params.query`;
    `limit: 200` always; `actor`/`action` trimmed; `outcome` sent only when
    chosen; `createdFrom`/`createdTo` convert the `datetime-local` value
    (`YYYY-MM-DDTHH:mm`, local) to UTC ISO 8601 via
    `new Date(value).toISOString()` (e.g. `2026-12-04T10:05:00.000Z`); an empty or
    unparsable value is omitted.
  - **List columns:** `Actor` (`audit-actor`), `Action` (`audit-action`),
    `Target` (`audit-target`), `Outcome` (`audit-outcome`; `StatusBadge` icon +
    label), `Timestamp` (`audit-created-at`, `createdAt` verbatim), `Correlation
    id` (`audit-correlation-id`), `Actions` (Inspect button
    `audit-inspect-${id}`, `aria-label={\`Inspect audit entry ${id}\`}`).
    `rowTestId="audit-row"`. Footer `audit-platform-footer` when
    `total > items.length`: "Showing the newest 200 of N audit entries."
  - Empty state `audit-platform-empty`, title "No audit entries match",
    description depends on whether filters are applied ("No platform audit
    entries match these filters." / "No platform audit entries yet.").
  - Loading/error/retry: the section's `DataTable` receives the platform query's
    `isPending`, `error`, `onRetry`, `correlationId`; a 503 shows the section's
    `ErrorState` with the correlation id and a Retry that refetches the platform
    query only; the registry section stays as it was.
  - **Inspecting one entry (`AuditEntryDetailDialog`, delivered `Modal`):**
    opening an entry sets `inspectId` and issues `GET /auditEntry/{id}` (query
    enabled only while the dialog has an id; cache key `adminQueryKeys.auditEntry(id)`).
    Choose the **detail read** over rendering the row alone because it is the
    delivered operation and returns the full record. Dialog states: loading
    skeleton `audit-detail-loading`; 404 → `audit-detail-not-found` ("Audit entry
    not found") with no error state; 403 → screen refusal (`onAccessRefused`,
    `AccessRefused` with reason and correlation id, cache cleared); other
    failure → `ErrorState data-testid="audit-detail-error-state"` with correlation
    id and Retry refetching that entry only; success → full record fields:
    `audit-detail-actor`, `audit-detail-actor-kind`, `audit-detail-action`,
    `audit-detail-target`, `audit-detail-outcome` (badge), `audit-detail-correlation-id`,
    `audit-detail-created-at`, rendered as text nodes.
- **Model-registry audit section (`data-testid="audit-trail-registry"`),
  `GET /registryAuditEntry?limit=200`:** no filters exposed in this change (the
  contract's `targetType`/`targetId`/`action` filters are not part of the studio
  delta). Columns: `Actor` (`registry-audit-actor`), `Action`
  (`registry-audit-action`), `Target type` (`registry-audit-target-type`),
  `Target name` (`registry-audit-target-name`; `—` when null), `Changed fields`
  (`registry-audit-changed-fields`; one line per `changedFields[]` entry, test id
  `registry-audit-change-${rowId}-${index}`, text
  `${field}: ${old ?? '—'} → ${new ?? '—'}`; `—` when `changedFields` is absent or
  empty), `Correlation id` (`registry-audit-correlation-id`), `Timestamp`
  (`registry-audit-created-at`). `rowTestId="registry-audit-row"`. No credential
  value exists in the record and none is rendered. Footer
  `audit-registry-footer`; empty state `audit-registry-empty`.
  Loading/error/retry are the registry query's own; a 503 shows the section's
  `ErrorState` with the correlation id and a Retry that refetches the registry
  query only, keeping the platform rows. A 403 from either read is a screen-level
  refusal (reason, correlation id, cache cleared) as in the shared state machine.

#### Forms and validation

| Form | Fields | Read-only / absent | Client rule | Server refusals rendered verbatim |
|---|---|---|---|---|
| Create role (`POST /role`) | `name`, `description` | `isSystem` is never a field; `state` n/a | name blank/whitespace → "Role name is required.", no request | 409 duplicate / 400 invalid / 403 forbidden |
| Edit role (`PATCH /role/{id}`) | `description`; `name` only when `!isSystem` | system role: `name` shown as text, no control; `isSystem` not editable | blank name (non-system) → same validation, no request; empty diff → close, no request | 409 (e.g. rename conflict) / 400 / 403 |
| Create profile (`POST /modelProfile`) | `name`, `provider`, `baseUrl`, `modelId`, `authType`, `secretReference`, `timeoutSeconds`, `maxTokens`, `fallbackProfileName` (select incl. "No fallback") | no credential-value field; no `state`; fallback excludes the edited profile | none | 400 naming `baseUrl`/cycle/secret reference; 409 duplicate name; 403 |
| Edit profile (`PATCH /modelProfile/{id}`) | the eight mutable fields | `name` static text (`model-profile-form-name-readonly`), no `state` field; empty diff → close, no request | none | 400 cycle / invalid; 409; 403 |
| Activate / deactivate (local `ConfirmDialog` on `Modal`) | none (confirmation dialog) | — | dismissed → no request | 409 already-in-state; 403; 503 |
| Connectivity test (no form) | — | sends no `Idempotency-Key` | — | 403 refusal; 503 retry |
| Bind agent (`POST /agentModelBinding`) | `agent`, `profileName` (select of active profiles) | profile choice excludes inactive profiles | no active profile → save disabled, no request | 400 missing profile; 409 already bound; 403 |
| Rebind agent (`PATCH /agentModelBinding/{id}`) | `profileName` (select of active profiles) | `agent` read-only text | no active profile → save disabled, no request; close without saving → no request | 400 missing profile; 403 |
| Platform audit filters | `actor`, `action`, `outcome`, `createdFrom`, `createdTo` | — | none (typing alone issues no request; Apply submits) | 400 invalid filter; 403 |

All server text (`reason`, `message`, `correlationId`) is rendered as React text
nodes in the `RefusalBanner`, `ErrorState` or `AccessRefused`; no server refusal
text is hard-coded (VS-5: tests assert the rendered server values, not the
literal fixture strings).

#### Accessibility

WCAG 2.2 AA for all three screens and their dialogs:

- **Keyboard:** every control is a native `<button>`, `<input>`, `<select>`,
  `<textarea>` or an anchor (`Link`); forms submit with Enter through
  `<form onSubmit>`; the role/profile/binding dialogs and the audit detail
  dialog use the delivered `Modal` (Radix Dialog: focus trap, Escape closes,
  accessible title/description); the activate/deactivate confirmations use the
  local `ConfirmDialog` built on `Modal` (Radix Dialog, keyboard-operable
  confirm and cancel). No control is mouse-only.
- **Focus management:** on dialog open focus moves into the dialog (Radix
  default); after a dialog closes focus returns to the element that opened it —
  the screen captures the trigger element in its open handler
  (`event.currentTarget`) and `useDialogFocusReturn` focuses it on close (UI ›
  Dialog focus return; A11Y-1; `isConnected` guard for a replaced trigger); on a
  failed client validation the invalid role-name input receives focus and
  carries `aria-invalid="true"` and `aria-describedby` pointing at
  `role-form-name-error`.
- **Labels and descriptions:** every form control is wrapped in a `<label>` with
  visible text; inputs carry `autoComplete="off"` where a browser autofill could
  offer a credential-like value (the secret-reference field is a plain text field
  with help text, never `type="password"`); the secret-reference help text is
  associated with the input (`aria-describedby`).
- **Live regions:** `AccessRefused`, `ErrorState` and `RefusalBanner` are
  `role="alert"`; the connectivity result region is
  `aria-live="polite"` (`role="status"` on new results is provided by the
  `StatusBadge` label region wrapper); the loading skeleton has `role="status"`
  and `aria-label="Loading"` (delivered `DataTable`/`RouteLoading`).
- **Status not by colour alone:** profile state, audit outcome and connectivity
  status render with `StatusBadge` (inline SVG icon + text label); the system
  role cell is text; no state is conveyed by colour only.
- **Tables:** `DataTable` renders a `<caption class="sr-only">` and `<th
  scope="col">` headers; numeric columns (`Timeout`, `Max tokens`) are
  end-aligned; rows are not interactive beyond their labelled buttons.
- **axe:** component tests run `axe.run(container, { runOnly: { type: 'tag',
  values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] } })` (the
  pattern already used in `deadLetterScreen.test.tsx`) against each screen's
  loading, empty, error, refusal and loaded states and against each open dialog
  (role form, profile form, deactivate/activate confirmation, bind/rebind, audit
  detail), asserting zero violations.

#### Dialog focus return (A11Y-1)

**Problem.** Radix `DialogContentModal`'s `onCloseAutoFocus` calls
`event.preventDefault()` and focuses `context.triggerRef.current`, which is
registered only by `Dialog.Trigger`. The delivered `packages/ui-kit` `Modal`
(controlled `open`/`onOpenChange`, no `Dialog.Trigger`) and `ConfirmAction` (a
plain trigger button outside `Dialog.Root`, internal open state, no
`onOpenChange`/trigger prop) never register one, so the `?.focus()` is skipped
and after the dialog content unmounts focus falls to `<body>`. That breaks the
Accessibility requirement that focus returns to the trigger.

**Decision (within this change's scope — `packages/ui-kit` unchanged).**
No new ADR is required: this is an `apps/studio`-only helper plus a local dialog
on the delivered `Modal`, with no new dependency, service, resource or deviation
from AGENTS.md §2, §5 or §7. apps/studio restores focus itself, in two parts:

1. **Focus-restoration hook — new `apps/studio/src/lib/a11y/useDialogFocusReturn.ts`:**

   ```ts
   import { useEffect, useRef } from 'react';

   /**
    * Returns focus to the element that opened a dialog when the dialog closes
    * (design › UI › Dialog focus return; A11Y-1).
    * The screen captures the trigger element in its open handler
    * (`event.currentTarget`), keeps it in state and passes it here. On an
    * open -> closed transition the hook focuses the trigger with preventScroll
    * if it is still connected; a confirmed state change that replaced the
    * row's trigger leaves the old node detached and focus falls back naturally.
    */
   export function useDialogFocusReturn(open: boolean, trigger: HTMLElement | null): void {
     const wasOpen = useRef(false);
     useEffect(() => {
       const closed = wasOpen.current && !open;
       wasOpen.current = open;
       if (!closed || !trigger || !trigger.isConnected) return;
       trigger.focus({ preventScroll: true });
     }, [open, trigger]);
   }
   ```

   - The hook lives in the **screen**, not in the dialog: the screens unmount
     their dialog component when it closes (`{dialogOpen ? <Dialog/> : null}`),
     so the component that observes the open → closed transition is the screen
     that stays mounted.
   - The trigger is captured **synchronously in the open handler**
     (`event.currentTarget`), not from `document.activeElement`, because the
     trigger element is the same node the test holds
     (`expect(document.activeElement).toBe(trigger)`); a mouse click that does
     not leave the button focused still passes the node.
   - A passive effect is sufficient: Radix's close auto-focus is dispatched from
     a `setTimeout(0)` and, with `triggerRef.current === null`, calls
     `event.preventDefault()` and skips the optional `?.focus()` (no focus
     move), so the hook's `trigger.focus()` is not undone whichever runs first.
   - The `isConnected` guard avoids focusing a detached node: a confirmed
     deactivation replaces the row's trigger (`model-profile-deactivate-${id}` →
     `model-profile-activate-${id}`) and a 403 screen refusal unmounts the
     trigger; in those cases focus is left to the browser rather than pointed at
     a removed element.

2. **Local confirmation dialog — new `apps/studio/src/components/ConfirmDialog.tsx`:**
   built on the delivered `Modal` (Radix Dialog: focus trap, Escape,
   title/description), controlled by the screen (`open`, `onOpenChange`), with
   the trigger rendered by the screen. It carries the same copy and test ids as
   the delivered `ConfirmAction` it replaces, so the model registry screen's
   tests stay green:

   ```tsx
   export interface ConfirmDialogProps {
     open: boolean;
     onOpenChange: (next: boolean) => void;
     title: string;
     description: ReactNode;
     confirmLabel: string;
     destructive?: boolean;
     dialogTestId: string;
     confirmTestId: string;
     onConfirm: () => Promise<void> | void;
   }
   ```

   - Renders `<Modal open={open} onOpenChange={onOpenChange} title={title}
     description={description} testId={dialogTestId}>`; content action row:
     a `Cancel` button `data-testid={`${dialogTestId}-cancel`}` (calls
     `onOpenChange(false)`, disabled while busy) and a confirm button
     `data-testid={confirmTestId}` (text `confirmLabel`, `Working…` while busy,
     destructive styling when `destructive`), plus an optional `role="alert"`
     line `data-testid={`${dialogTestId}-error`}` if `onConfirm` throws.
     `onConfirm` is awaited then `onOpenChange(false)` on resolve (matching
     `ConfirmAction`); `onConfirm` never throws for activate/deactivate (the
     screen maps outcomes to screen state), so the dialog closes on every
     outcome.
   - `Modal` also renders its accessible Close button `${dialogTestId}-close`;
     no test asserts its absence and it is the same Escape/overlay close path.

3. **Screen wiring (exact changes):**
   - `RoleDefinitionsScreen.tsx`: `openCreate(event)` / `openEdit(role, event)`
     store `event.currentTarget` in a `dialogTrigger` state (kept after close so
     the hook can read it on the transition) and call
     `useDialogFocusReturn(dialogOpen, dialogTrigger)`. Triggers:
     `role-definitions-new-role` and `role-edit-${id}`.
   - `ModelRegistryScreen.tsx`: capture the trigger in the open handlers for
     `model-registry-new-profile`, `model-profile-edit-${id}`,
     `model-registry-bind-agent` and `agent-binding-rebind-${id}`, and in the
     activate/deactivate trigger; one `useDialogFocusReturn` call per dialog
     (profile form, binding dialog, confirmation). Replace the two
     `ConfirmAction` blocks with plain `<button type="button">` triggers carrying
     the same labels (`Deactivate` / `Activate`, with the delivered destructive
     / neutral trigger styling) and test ids
     (`model-profile-deactivate-${id}` / `model-profile-activate-${id}`); their
     `onClick` sets `{ pendingConfirmation: { profileId, action }, confirmTrigger }`
     and the content renders `<ConfirmDialog open onOpenChange={...}
     title={`${Action} profile "${name}"?`} description={...}
     confirmLabel={`${Action} profile`}
     destructive={action === 'deactivate'}
     dialogTestId={`model-profile-${action}-dialog-${profileId}`}
     confirmTestId={`model-profile-${action}-confirm-${profileId}`}
     onConfirm={() => executeStateChange(profileId, action)} />`.
     `executeStateChange`, the per-`profileId|action` key ref, the
     409/403/503 outcome mapping, the screen-level `RefusalBanner`
     (`model-registry-state-error`) / `ErrorState` (`model-registry-command-error`)
     and every test id are unchanged.
   - `AuditTrailScreen.tsx`: the `audit-inspect-${id}` `onClick` captures
     `event.currentTarget` into `detailTrigger`;
     `useDialogFocusReturn(inspectId !== null, detailTrigger)`.
   - `RoleFormDialog.tsx`, `ModelProfileFormDialog.tsx`, `AgentBindingDialog.tsx`,
     `AuditEntryDetailDialog.tsx`: **no change** — they already take controlled
     `open`/`onOpenChange` props and use `Modal`; the screen owns the restore.

**Behaviour asserted by the three red tests in `adminAccessibility.test.tsx`**
(the fix lands; the test file is unchanged):

| Test | Trigger | Close path | Assertion after the fix |
|---|---|---|---|
| `admin_accessibility__role_definitions_keyboard` — "dismisses the create-role dialog with Escape and returns focus to its trigger" | `role-definitions-new-role` | Escape → `Modal.onOpenChange(false)` → screen `dialogOpen=false` | `document.activeElement` is the captured trigger |
| `admin_accessibility__model_registry_keyboard` — "dismisses the confirmation with Escape, sends nothing and returns focus to its trigger" | `model-profile-deactivate-p-fast` | Escape → `ConfirmDialog.onOpenChange(false)` → screen clears `pendingConfirmation`; no POST sent | `document.activeElement` is the captured trigger; `calls` has no POST |
| `admin_accessibility__audit_trail_keyboard` — "opens the audit detail dialog by keyboard, closes it with Escape and returns focus to its trigger" | `audit-inspect-e-2` | Escape → `Modal.onOpenChange(false)` → screen `inspectId=null` | `document.activeElement` is the captured trigger |

Also covered by the same mechanism (no new assertions needed): the profile form,
bind/rebind dialog, activate confirmation and the create/edit role dialogs
return focus to their triggers on Escape/Cancel/close; the 54 currently green
accessibility tests stay green. A confirmed deactivation replaces the row's
trigger, so the captured node is detached; the `isConnected` guard leaves focus
where the browser places it rather than focusing the detached node.

**Existing suites that must stay green (no assertion changes expected):**
`roleDefinitionsScreen.test.tsx` (role form create/edit/cancel/Escape),
`modelRegistryScreen.test.tsx` (deactivate confirm/cancel/Escape, activate,
409/403/503 outcomes, keyboard confirmation — same test ids, copy and close
behaviour), `auditTrailScreen.test.tsx` (inspect open/close, 404, Escape),
`modelRegistryDialogs.test.tsx`, `adminCommands.test.ts`, `adminNavigation.test.tsx`,
`adminComponents.test.tsx`, `sessionCache.test.tsx`, and the delivered suites
(`studioShell`, `studioFoundation`, `usersAndGroupsScreen`, `deadLetterScreen`,
`referenceData`, order-operations) because `packages/ui-kit` and the delivered
screens are untouched.

**ui-kit follow-up (recorded, not scheduled in this change):** the delivered
`packages/ui-kit` `Modal` and `ConfirmAction` still render no `Dialog.Trigger`,
so every other caller (the delivered `ReferenceDataFormDialog`, the
reference-data and order-operations `ConfirmAction` confirmations, the
users-and-groups dialogs) has the same focus-return gap. A later ui-kit change
(rows 16+) should add a `Dialog.Trigger`/trigger ref or an `onOpenChange` +
`onCloseAutoFocus`/trigger prop to `Modal` and `ConfirmAction` so callers need no
local helper. `packages/ui-kit`, `packages/api-clients`, `package.json` and the
lockfiles are out of scope here.

**Task-level notes for the delivery planner (A11Y-1 fix task):**

- New fix task (owner `frontend-developer`), write scope: **new**
  `apps/studio/src/lib/a11y/useDialogFocusReturn.ts`, **new**
  `apps/studio/src/components/ConfirmDialog.tsx`, **modified**
  `apps/studio/src/features/role-definitions/RoleDefinitionsScreen.tsx`,
  `apps/studio/src/features/model-registry/ModelRegistryScreen.tsx`,
  `apps/studio/src/features/audit-trail/AuditTrailScreen.tsx`. No
  `packages/ui-kit`, `packages/api-clients`, `package.json` or lockfile change;
  every path is under `apps/studio`.
- Task 3.2 (`apps/studio/src/test/adminAccessibility.test.tsx`) depends on this
  fix task. The test file is **not** edited: its 3 red focus-return tests
  (role-form Escape, deactivate-confirm Escape, audit-detail Escape) turn green
  and its 54 passing tests stay green (57/57).
- Verify: `npm run lint -w apps/studio && npm run typecheck -w apps/studio &&
  npm run test -w apps/studio` passes, including `adminAccessibility.test.tsx`
  (57/57), `roleDefinitionsScreen.test.tsx`, `modelRegistryScreen.test.tsx`,
  `auditTrailScreen.test.tsx`, `modelRegistryDialogs.test.tsx`,
  `adminCommands.test.ts`, `adminNavigation.test.tsx`, `adminComponents.test.tsx`,
  `sessionCache.test.tsx` and the delivered suites.
- The ui-kit follow-up (`Modal`/`ConfirmAction` trigger registration) stays
  recorded for the ui-kit owners (rows 16+) and is **not** scheduled here.

---

### Security and IAM

- **Least privilege:** no IAM user, role, policy, permission or trust change is
  added. The screens call only delivered `identity-access` and `model-registry`
  operations; the existing execution roles and the delivered CloudFront
  distribution already authorize them. The deferred hosting task adds only a
  forwarding prefix and a runtime-config value on the existing distribution — no
  new resource, origin, IAM or secret.
- **Secrets:** no new secret in Secrets Manager. Studio **never reads Secrets
  Manager** and never sees a credential value; the profile form accepts a secret
  reference (an ARN or name under `galaxy-model-`, validated by the delivered
  server `validate_secret_reference`) as plain text and offers **no field for a
  credential value** (no `type="password"`, no credential/api-key/token input);
  no credential value is rendered or logged; the platform refuses a credential
  value submitted in place of a reference with a 400 the screen renders. The
  model-registry resolves the referenced secret at invocation time.
- **Callback authentication:** not applicable — this change adds no inbound
  callback, webhook, listener or event consumer.
- **UI gate vs API enforcement (ADR-0024, ADR-0051):** the `admin` claim on the
  access token is a client-side affordance only; every request is authorized
  server-side by the Cedar decision in Verified Permissions, which fails closed
  (403 on deny, 503 on policy outage). A gate miss issues zero requests; a
  platform 403 renders `AccessRefused` with reason and correlation id and clears
  cached admin data. Because `cognito:groups` refreshes only with a new access
  token, a grant or revocation takes effect once the caller holds a new token
  (sign in again); the screen, demo and runbook say so. The model-registry screen
  is admin-gated in Studio although the delivered API permits authenticated
  profile/binding reads; direct API reads by a non-admin remain possible (UI-only
  narrowing, delivered policy unchanged — recorded for the security reviewer).
- **Dev proxy guard:** `GALAXY_MODEL_REGISTRY_PROXY_TARGET` is non-`VITE_` and
  read only by `vite.config.ts` (`process.env`), so it never enters the bundle;
  the guard accepts only `https://` hosts matching
  `(*\.)?execute-api\.us-east-2\.amazonaws\.com` with no userinfo, path, query or
  hash and refuses to start the dev server otherwise; the proxy exists only in
  `vite dev` and never in `build`; no raw target value is echoed in an error
  message. No header logging or rewrite/configure hook is added.
- **CSP and origins:** no change. The hosted Studio calls only same-origin paths;
  `connect-src` keeps its delivered value; no new origin is added.
- **Tokens and claims:** held in memory only by the auth layer, never in
  `localStorage`/`sessionStorage`, never logged; no log statement in the new
  modules carries tokens, claims, secret references or response bodies.
- **In-memory query cache (TM-2):** the cache holds internal admin rows for the
  session in the JS heap only (never persisted); a 403 clears the `admin` prefix
  and `SessionCacheReset` (Integration › Sign-out cache reset) clears the whole
  cache when `useAuth().status` becomes `signedOut`, so a later caller signing in
  on the same tab sees no cached admin row. The `RoleGate` stays an affordance;
  Cedar remains the enforcement.
- **Admin role integrity (TM-1):** the `admin` role record is a **seeded system
  role** (`is_system = true`) and is never created from the Role definitions
  screen (`POST /role` cannot set `is_system`); the screen shows a system role's
  name read-only with no input control and relies on the delivered server refusal
  for a system role's name (`roles.py` skips `name` when `is_system`). A
  non-system record colliding with a platform/Cedar role name would be renamable
  and rename the backing Cognito group; the server-side hardening is recorded as
  a later `identity-access` change owned by `solution-architect` (Risks /
  Trade-offs), and the runbook records the out-of-band `admin` Cognito-group
  recovery.
- **XSS / untrusted text:** all server-returned strings (reasons, messages,
  correlation ids, actor/action/target values, changed-field values) are rendered
  as React text nodes; there is no `dangerouslySetInnerHTML`; no `href` is built
  from server text.
- **Data classification (internal):** role names/descriptions; profile
  configuration incl. secret reference, provider, base URL, model id, auth type,
  timeout, max tokens, fallback, state; agent names, bound profile names; audit
  rows (actor sub, actor kind, action, target, outcome, correlation id, timestamp,
  changed field old/new values). No customer content, payment or health data; the
  connectivity test sends no customer data. Actor identifiers are internal `sub`
  values.
- **Idempotency-key scope:** per submission (one key per submit/confirmation,
  reused on retry); the delivered server gate is principal-scoped and returns the
  original result for a duplicate; the key carries no data and is never logged.

---

### Configuration

#### Environment variables and runtime config

| Setting | Where read | Value / meaning |
|---|---|---|
| `VITE_MODEL_REGISTRY_API_BASE_URL` | build env (Vite) in `readStudioEnv`; overridden by `window.__GALAXY_CONFIG__.VITE_MODEL_REGISTRY_API_BASE_URL` (hosting runtime config) | API host or `/`; empty/unset ⇒ same-origin; the client factory appends `/tmf-api/modelRegistryManagement/v1` |
| `GALAXY_MODEL_REGISTRY_PROXY_TARGET` | `vite.config.ts` via `process.env` only (dev server) | `https://<api-id>.execute-api.us-east-2.amazonaws.com`; unset/blank ⇒ no proxy; invalid ⇒ dev server refuses to start |
| `VITE_IDENTITY_ACCESS_API_BASE_URL` | unchanged | `'/'` in the hosted Studio runtime config (delivered) |
| `VITE_EMPTY` — none | — | No SSM parameter and no feature flag are added for Studio (the delivered Studio has none); no secret in any `VITE_*` variable |

Local development (interim path until the deferred task releases):

```bash
VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
VITE_COGNITO_CLIENT_ID=<public PKCE app client id> \
VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ \
VITE_IDENTITY_ACCESS_API_BASE_URL=https://<identity-access-api-host> \
VITE_MODEL_REGISTRY_API_BASE_URL=/ \
GALAXY_MODEL_REGISTRY_PROXY_TARGET=https://<model-registry-api-host> \
npm run dev -w apps/studio
```

The model-registry base `/` on `127.0.0.1:5174` is proxied by the guarded dev
proxy to the dev API with no CORS change; `VITE_IDENTITY_ACCESS_API_BASE_URL`
points the identity-access screens at the dev API (or `/` when a dev proxy for
identity-access is used as delivered). The dev-server port, loopback host and
`strictPort` are unchanged.

#### Deferred hosting task — exact file-level plan (HLD question 8)

Planned **last** in the change, once the holding features merge; the write scope
is requested at plan time (roadmap row 15 lists no `infra/**` path — VS-4/VS-6).
Owner: `devops-engineer`. It adds no resource, origin, CSP entry or charge.

1. **`infra/lib/model-registry-stack.ts`** — expose the endpoint as a property:
   add `public readonly apiEndpoint: string;` to `ModelRegistryStack` and assign
   `this.apiEndpoint = modelApi.api.apiEndpoint;` in the constructor (today only
   the `ApiEndpoint` `CfnOutput` exposes it; the HLD's `modelRegistry.apiEndpoint`
   reference requires this one-line property — no resource change).
2. **`infra/lib/web-hosting-stack.ts`** — four additive edits:
   - `WebHostingApis`: add `readonly modelRegistry: string;`
   - `PREFIX`: add `modelRegistry: '/tmf-api/modelRegistryManagement/*',`
   - Studio `runtimeConfig`: `runtimeConfig({ ...baseConfig,
     VITE_IDENTITY_ACCESS_API_BASE_URL: '/', VITE_MODEL_REGISTRY_API_BASE_URL: '/' })`
   - Studio `apis` pick: `pick(props.apis, ['identityAccess', 'orchestration',
     'productOrdering', 'productCatalog', 'serviceCatalog', 'modelRegistry'])`
     (the Portal pick stays `['projectManagement', 'identityAccess',
     'productOrdering']`).
3. **`infra/bin/galaxy.ts`** — assign the model-registry stack to a variable
   (`const modelRegistry = new ModelRegistryStack(app, 'Galaxy-dev-ModelRegistry', {...});`)
   and add `modelRegistry: modelRegistry.apiEndpoint,` to the `WebHostingStack`
   `apis` object. The `ModelRegistryStack` is already constructed before
   `WebHostingStack` (no dependency cycle).
4. **`infra/test/web-hosting-stack.test.ts`**:
   - add `modelRegistry: api('model-registry')` to the `apis` fixture of the
     `WebHostingStack` construction;
   - Studio forwarded paths expectation adds `'/tmf-api/modelRegistryManagement/*'`
     (six sorted paths); the Portal list stays three;
   - `PUBLIC_RUNTIME_CONFIG.Studio` adds `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`;
     Portal config unchanged;
   - all existing assertions stay green: no new resource, no new origin, no CSP
     change (`script-src 'self'`, the documents host appears once), no secret in
     the runtime config, no new cache behavior function association.

Write-scope note for the planner: request `infra/lib/model-registry-stack.ts`,
`infra/lib/web-hosting-stack.ts`, `infra/bin/galaxy.ts` and
`infra/test/web-hosting-stack.test.ts` for this task only; schedule it after the
sibling changes holding those files have merged. Release ordering: deploy the app
change first (screens reachable via locally run Studio + proxy; hosted Studio
serves identity-access screens as delivered) → release the deferred task → verify
the hosted Studio at its CloudFront URL opens `/admin/model-registry`, lists
profiles and bindings same-origin, and the Act 5 rebind is visible in the Audit
trail with no deployment → demo. Rollback: revert the additive infra lines (and
the model-registry-stack property) with the previous infrastructure release; no
data rollback.

#### Seed task — `admin` system role (TM-1)

Additive dev-seed task, planned with its own write-scope grant (roadmap row 15
lists no `infra/**` path — VS-4/VS-6). Owner: `devops-engineer`. It adds no
migration (the delivered `identity_role.is_system` column and
`store.get_or_create_role(name, description, is_system)` insert already carry
`is_system`), no Cognito group (the `admin` group is declared by the Identity
stack and created by the seed's existing group loop), no user-role membership
(admin authority is the `admin` Cognito group claim, not `identity_user_role`),
no resource and no charge.

1. **`infra/lambda/seed/src/galaxy_seed/seed.py`** — beside the delivered
   `customerProjectManager` get-or-create (`add-user-groups` task 2.6, around
   lines 272-280), add the `admin` system role row:

   ```python
   ADMIN_ROLE = "admin"
   ADMIN_ROLE_DESCRIPTION = (
       "Platform administrator — sees all customers and all admin APIs."
   )
   # get-or-create the admin identity_role row as a SYSTEM role (TM-1): the
   # Role definitions screen cannot create an is_system row (POST /role omits
   # is_system; the column defaults to false), so the seeded row is the only
   # in-product way for the Role definitions list to show `admin` as a system
   # role whose name is not editable. No new group, user or user-role row:
   # admin authority is the Cognito group claim.
   store.get_or_create_role(ADMIN_ROLE, ADMIN_ROLE_DESCRIPTION, is_system=True)
   ```

   Keep it idempotent (get-or-create by name; re-runs insert nothing twice).
   **Existing-row convergence (recommended, same package):** the delivered
   `DsqlSeedStore.get_or_create_role` only inserts when the row is missing, so a
   non-system `admin` row created earlier from the screen would keep
   `is_system = false`. Add an idempotent correction in
   `infra/lambda/seed/src/galaxy_seed/store.py` (for example a new
   `ensure_system_role(name, description)` used by the seed that inserts when
   absent and otherwise
   `UPDATE identity_role SET is_system = true, description = %s WHERE name = %s AND is_system = false`,
   one parameterized statement) so re-running the seed converges an existing
   non-system `admin` row to `is_system = true` with the canonical description.
   If the correction is not taken, the runbook records the one-off dev fix
   (`UPDATE identity_role SET is_system = true WHERE name = 'admin'`).
2. **`infra/lambda/seed/tests/test_seed.py`** — assert the seed writes the
   `admin` `identity_role` row with `is_system = True` and description "Platform
   administrator — sees all customers and all admin APIs." (existing test style:
   the fake seed store records `roles[name] = {description, is_system}` and
   `role_inserts`), that a re-run inserts one row (idempotent), and — if the
   store correction is added — that an existing non-system `admin` row is
   corrected to `is_system = true`. The fake seed store in the test carries the
   same `get_or_create_role` shape (and the correction helper if added). The
   delivered project-manager role assertion stays green.
3. **Runbook and demo** (`docs/runbooks/studio-shell-and-admin.md`,
   `docs/demo/harden-studio-shell-and-admin.md`) — the `admin` role record is a
   seeded system role and is **never** created from the Role definitions screen;
   the runbook records the out-of-band recovery (restore the `admin` Cognito
   group: re-create the `admin` group and re-add the administrator usernames)
   should the group ever be renamed or deleted, and states that a later
   `identity-access` hardening (TM-1 follow-up, owner `solution-architect`) will
   refuse renaming platform role names regardless of `is_system`.

Write-scope note for the planner: request
`infra/lambda/seed/src/galaxy_seed/seed.py`,
`infra/lambda/seed/src/galaxy_seed/store.py` (if the existing-row correction is
taken) and `infra/lambda/seed/tests/test_seed.py` for this task only (plus the
docs files with the writer's normal scope). No service, contract, event or
schema change; the later `identity-access` hardening is a separate change.

#### Task-level plan for the infrastructure writer (`devops-engineer`)

Two write-scope-granted tasks in this change, in this order relative to the
demo:

1. **Additive dev-seed task (TM-1)** — write scope
   `infra/lambda/seed/src/galaxy_seed/seed.py`,
   `infra/lambda/seed/src/galaxy_seed/store.py` (if the existing-row correction
   is taken), `infra/lambda/seed/tests/test_seed.py`. Not blocked by the
   sibling features holding the hosting stack; can land with the app change.
   Run the seed on dev before the demo; verify the Role definitions screen lists
   `admin` as `System role` with its name read-only (and the security suite
   asserts the seeded `admin` row is a system role).
2. **Deferred hosting task (D8, HLD question 8)** — write scope
   `infra/lib/model-registry-stack.ts`, `infra/lib/web-hosting-stack.ts`,
   `infra/bin/galaxy.ts`, `infra/test/web-hosting-stack.test.ts`. Planned
   **last** once the sibling features holding those files merge; verify the
   hosted Studio swap path (`/admin/model-registry` same-origin, Act 5 rebind in
   the Audit trail) before the demo.

---

### Error model

Errors are already TMF-shaped from `identity-access` and `model-registry`
(`Error` schema: `code`, `reason`, `message`, `status`, `referenceError`); the
shared auth-fetch wrapper converts a non-2xx into `ApiError(status, code,
reason, message, correlationId)` where `correlationId` is the response
`X-Correlation-Id` header (null when absent). Studio adds no error-code
translation; it renders the server's `reason` and `message` verbatim and the
correlation id.

| Status / condition | Operation class | Rendering | Data | Retry / key |
|---|---|---|---|---|
| Gate miss (`cognito:groups` has no `admin`) | — | delivered `RoleGate` → `AccessRefused` (`access-refused`) message "This screen requires one of these roles: admin." | none; **zero requests** | sign in again with the role / reload |
| 403 (deny from policy service) | read or command | `AccessRefused` (`<screen>-access-refused`) with `reason` and `correlationId`; cached `admin` data removed (`removeQueries`) | no rows, change not applied | sign in again (new access token) and reload |
| 400 (`InvalidInput` etc.) on a command | command | `RefusalBanner` (`role="alert"`) in the dialog: `Reason`, `message`, `Correlation id`; list refreshed via `onSettled` invalidation | change not applied; form values kept | correct input and submit again → new submission, new key |
| 409 (`Conflict`) on a command | command | `RefusalBanner` same shape; list refreshed (e.g. duplicate rename leaves the old name; already-inactive shows the new state; duplicate profile/agent leaves one record) | change not applied; form values kept | correct/reload, submit again → new key |
| 503 on a read | read | `ErrorState` (`error-state`, `error-correlation-id`, `error-retry`) with `correlationId`; never `EmptyState` or `table-empty` in its place | no rows | Retry refetches **that** query only |
| 503 on a command | command | dialog `ErrorState` with `correlationId` and Retry; form values retained; screen-level `ErrorState` for activate/deactivate | change unapplied; failed command does not consume its key | Retry re-sends the **same body with the same `Idempotency-Key`** → applied once |
| 401 / 404 / 500 on a read | read | `ErrorState` with the server's reason/message and correlation id and Retry (401 re-auth is handled by the delivered session gate on the next request) | no rows | Retry |
| 404 on `GET /auditEntry/{id}` | detail read | `audit-detail-not-found` ("Audit entry not found"), no error state | list unchanged | close |
| Network failure (no response: DNS/TLS/offline) | read or command | `ErrorState` with `correlationId=null` and Retry | no rows / form values kept | Retry once reachable |
| Non-JSON 200 (SPA fallback `index.html` on an un-forwarded hosted path) | read | `expectList`/`expectRecord` guard throws → `ErrorState` with `correlationId=null` and Retry; message names the unexpected response and the local-proxy interim path | **never** treated as data or an empty list | Retry (or run Studio locally through the proxy / deploy the deferred task) |
| Connectivity test 403 | test | screen `AccessRefused` with reason + correlation id; no result status for that test | stored config unchanged | sign in again |
| Connectivity test 503/network | test | `model-registry-test-error-state` `ErrorState` with correlation id (null for network) and Retry re-running the test (no key) | stored config unchanged | Retry |
| One audit list 503 | read | that section's `ErrorState` with correlation id and Retry; the other section keeps its rows | other list's rows remain | Retry that list only |
| Duplicate submission with the same key | command | the original response is returned by the server and rendered as success | applied once | none |
| Access change after the token was issued | — | gate and API keep the old decision until a new access token | — | sign in again |

HTTP status mapping for the screens' requests is the delivered contract mapping
(400 validation, 401 unauthenticated, 403 authorization, 404 missing, 409
conflict/state, 500 internal, 503 downstream/policy unavailable). No new error
code or status is introduced.

---

### Test design hooks (HLD question 10)

#### `data-testid` inventory

Delivered ui-kit ids used unchanged: `studio-shell`, `table-loading`,
`table-empty`, `error-state`, `error-correlation-id`, `error-retry`,
`access-refused`, `access-refused-message`, `access-refused-reason`,
`access-refused-correlation-id`, `status-badge`, `modal`, `${modalTestId}-close`.
Cells pass a `cellTestId` prefix and `DataTable` renders `${cellTestId}-${rowKey}`;
rows render `${rowTestId}-${rowKey}`.

| Area | Test ids |
|---|---|
| Shell / navigation | `nav-operations`, `nav-admin` (area groups), `nav-area-operations`, `nav-area-admin` (visible labels), `nav-link-reference-data`, `nav-link-orders`, `nav-link-umbrella-orders`, `nav-link-fallout`, `nav-link-dead-letter`, `nav-link-users-and-groups`, `nav-link-role-definitions`, `nav-link-model-registry`, `nav-link-audit-trail`, `route-loading` |
| Role definitions | `role-definitions-screen`, `role-definitions-new-role`, `role-definitions-empty`, `role-definitions-access-refused`, `role-row-${id}`, cells `role-name-${id}`, `role-description-${id}`, `role-system-${id}`, `role-edit-${id}` |
| Role form dialog | `role-form-dialog`, `role-form-name`, `role-form-name-readonly`, `role-form-description`, `role-form-name-error`, `role-form-save`, `role-form-cancel`, `role-form-error`, `role-form-error-reason`, `role-form-error-message`, `role-form-error-correlation-id`, `role-form-error-state` |
| Model registry | `model-registry-screen`, `model-registry-profiles`, `model-registry-bindings`, `model-registry-new-profile`, `model-registry-bind-agent`, `model-registry-profiles-empty`, `model-registry-bindings-empty`, `model-registry-access-refused`, `model-registry-state-error` (+ `-reason`, `-message`, `-correlation-id`), `model-registry-command-error` |
| Model profile table | `model-profile-row-${id}`, cells `model-profile-name-${id}`, `model-profile-provider-${id}`, `model-profile-base-url-${id}`, `model-profile-model-id-${id}`, `model-profile-auth-type-${id}`, `model-profile-secret-reference-${id}`, `model-profile-timeout-${id}`, `model-profile-max-tokens-${id}`, `model-profile-fallback-${id}`, `model-profile-state-${id}`, buttons `model-profile-edit-${id}`, `model-profile-test-${id}`, `model-profile-activate-${id}`, `model-profile-deactivate-${id}` |
| Profile form dialog | `model-profile-form-dialog`, `model-profile-form-name`, `model-profile-form-name-readonly`, `model-profile-form-provider`, `model-profile-form-base-url`, `model-profile-form-model-id`, `model-profile-form-auth-type`, `model-profile-form-secret-reference`, `model-profile-form-secret-help`, `model-profile-form-timeout`, `model-profile-form-max-tokens`, `model-profile-form-fallback`, `model-profile-form-save`, `model-profile-form-cancel`, `model-profile-form-error` (+ `-reason`, `-message`, `-correlation-id`), `model-profile-form-error-state` |
| Activate / deactivate confirmation (local `ConfirmDialog` on `Modal`) | `model-profile-deactivate-${id}`, `model-profile-deactivate-dialog-${id}` (+ `-cancel`, `-error`, and Modal's `-close`), `model-profile-deactivate-confirm-${id}`; `model-profile-activate-${id}`, `model-profile-activate-dialog-${id}` (+ `-cancel`, `-error`, `-close`), `model-profile-activate-confirm-${id}` |
| Connectivity | `model-registry-connectivity`, `model-registry-connectivity-${profileId}`, `model-registry-connectivity-profile`, `model-registry-connectivity-status`, `model-registry-connectivity-reason`, `model-registry-connectivity-time`, `model-registry-test-error` (+ `-reason`, `-correlation-id`), `model-registry-test-error-state` |
| Bindings | `agent-binding-row-${id}`, cells `agent-binding-agent-${id}`, `agent-binding-profile-${id}`, `agent-binding-rebind-${id}`; dialog `agent-binding-form-dialog`, `agent-binding-form-agent`, `agent-binding-form-agent-readonly`, `agent-binding-form-profile`, `agent-binding-form-no-active`, `agent-binding-form-save`, `agent-binding-form-cancel`, `agent-binding-form-error` (+ `-reason`, `-message`, `-correlation-id`), `agent-binding-form-error-state` |
| Audit trail | `audit-trail-screen`, `audit-trail-platform`, `audit-trail-registry`, `audit-trail-access-refused`; filters `audit-filters-form`, `audit-filter-actor`, `audit-filter-action`, `audit-filter-outcome`, `audit-filter-created-from`, `audit-filter-created-to`, `audit-filters-apply`, `audit-filters-clear` |
| Platform audit list | `audit-row-${id}`, cells `audit-actor-${id}`, `audit-action-${id}`, `audit-target-${id}`, `audit-outcome-${id}`, `audit-created-at-${id}`, `audit-correlation-id-${id}`, `audit-inspect-${id}`, `audit-platform-empty`, `audit-platform-footer` |
| Audit detail dialog | `audit-detail-dialog`, `audit-detail-loading`, `audit-detail-not-found`, `audit-detail-error-state`, `audit-detail-actor`, `audit-detail-actor-kind`, `audit-detail-action`, `audit-detail-target`, `audit-detail-outcome`, `audit-detail-correlation-id`, `audit-detail-created-at` |
| Registry audit list | `registry-audit-row-${id}`, cells `registry-audit-actor-${id}`, `registry-audit-action-${id}`, `registry-audit-target-type-${id}`, `registry-audit-target-name-${id}`, `registry-audit-changed-fields-${id}`, per-field `registry-audit-change-${id}-${index}`, `registry-audit-correlation-id-${id}`, `registry-audit-created-at-${id}`, `audit-registry-empty`, `audit-registry-footer` |

For the two-error-state isolation tests, scope with `within(screen.getByTestId('audit-trail-platform'))`
/ `within(screen.getByTestId('audit-trail-registry'))` because both `DataTable`s
use the delivered `error-state` / `error-correlation-id` / `error-retry` ids.

#### Fetch-mock and Playwright conventions

- **Component tests (`apps/studio/src/test/*.test.tsx`):** render the real route
  tree with `renderStudioRoute('/admin/roles', { user: { sub: 'admin-1', groups:
  ['admin'], email: 'admin@galaxy.test' }, clients: { GET, POST, PATCH },
  endpoint: null })` (or the screen inside `renderStudioProviders`). The fake
  generated clients dispatch by path, record every call (method, path, query,
  path params, body, headers — including a command's `params.header`
  `Idempotency-Key`) on the shared `calls` log and throw `ApiError` from a
  `tmfError(status, reason, message, correlationId)` result. Assertions:
  - **zero requests on a gate miss:** `expect(rendered.calls).toHaveLength(0)`
    after rendering `/admin/roles`, `/admin/model-registry`, `/admin/audit` with
    `groups: ['catalogManager']`; also assert no admin screen testid is in the
    document.
  - **same-key retry:** filter `calls` for the command path (`POST /role`, etc.)
    and assert `attempts.length === 2` and
    `attempts.every(c => c.headers?.['Idempotency-Key'] === attempts[0].headers?.['Idempotency-Key'])`.
  - **no-key connectivity test:** the `POST /modelProfile/{id}/test` call has
    `headers` with no `Idempotency-Key` property (`expect(call.headers ?? {})
    .not.toHaveProperty('Idempotency-Key')`); assert no body.
  - **exactly one binding-change request per save:** count `PATCH /agentModelBinding/{id}`
    (or `POST /agentModelBinding`) calls === 1; closing the dialog without saving
    leaves the count 0.
  - **clicking dismiss sends no request:** open the `ConfirmDialog` from its
    trigger (`model-profile-deactivate-${id}`), press
    `model-profile-deactivate-dialog-${id}-cancel` (or Escape), assert the
    activate/deactivate path is absent from `calls`.
  - **keyboard operation:** `userEvent.tab()` to the trigger, `Enter` opens the
    dialog (focus moves inside), tab to the confirm button, `Enter` confirms;
    Escape closes and `document.activeElement` is the captured trigger again
    (A11Y-1; verified by the three focus-return tests in
    `adminAccessibility.test.tsx` — role-form Escape from
    `role-definitions-new-role`, deactivate-confirm Escape from
    `model-profile-deactivate-p-fast`, audit-detail Escape from
    `audit-inspect-e-2`).
  - **no credential control:** assert the profile form contains no
    `input[type="password"]` and no field whose name/testid mentions credential,
    api key or token; assert the secret reference text `galaxy-model-…` is
    rendered as text.
  - **refusal/error rendering:** assert the server `reason`, `message` and
    `correlationId` appear as text (not the frozen scenario literals) and that
    `table-empty`/`empty` is absent when an error is shown; assert the 403 clears
    data (no row testids) and renders `AccessRefused` with reason/correlation id.
  - **filter mapping:** capture the `GET /auditEntry` call's `query` and assert
    `actor`, `action`, `outcome`, `createdFrom`, `createdTo` equal the entered/
    UTC-converted values (and are absent when cleared).
  - **pagination footer:** return `response: new Response(null, { status: 200,
    headers: { 'Content-Type': 'application/json', 'X-Total-Count': '5' } })`
    from the fake GET to drive the footer text.
  - **axe:** `expectNoViolations(container)` (the delivered helper pattern) on
    each state and open dialog.
- **Proxy test (`apps/studio/src/test/modelRegistryProxy.test.ts`,
  `// @vitest-environment node`):** mirror `deadLetterProxy.test.ts`: the env
  var's literal name is assembled from parts in the test and only appears in
  `vite.proxy.ts` / `vite.config.ts` (never under `apps/studio/src`);
  `resolveModelRegistryProxyTarget` returns null for unset/blank; accepts
  `https://<id>.execute-api.us-east-2.amazonaws.com` and `…/`; throws for
  `http:`, another host/Region, lookalike suffixes (`evil-execute-api…`,
  `fakeexecute-api…`), userinfo, path/query/hash, and malformed input;
  `vite.config.ts` exposes `server.proxy['/tmf-api/modelRegistryManagement']` with
  `target`, `changeOrigin: true`, `secure: true` and no `rewrite`/`configure`
  keys, leaves the proxy unset when the target is absent, refuses to load on an
  invalid target, keeps port `5174`/host `127.0.0.1`/`strictPort`, and `build`
  has no proxy. Add a check that the model-registry env name does not occur
  under `apps/studio/src` and that no `VITE_` var carries the proxy target.
- **Config/factory test:** `readStudioEnv` yields `''` for unset
  `VITE_MODEL_REGISTRY_API_BASE_URL`, the host for a build value and `'/'` for
  the runtime-config override; `MODEL_REGISTRY_TMF_BASE ===
  '/tmf-api/modelRegistryManagement/v1'`; `createGalaxyStudioClients` builds the
  model-registry client at the host base and at same-origin for `''`/`'/'`,
  sending `Authorization: Bearer …` and an `X-Correlation-Id` UUID (reuse
  `recordingFetch` / `withRelativeRequestResolution` from
  `runtimeConfig.test.ts`); a command preserves its `Idempotency-Key` header and
  the merge-patch `Content-Type`; the connectivity test call has no key;
  `AppProviders` passes `modelRegistryApiBaseUrl` to the client.
- **Playwright e2e (`tests/e2e/studio-shell-and-admin.spec.ts`):** gated on
  `GALAXY_STUDIO_BASE_URL`, `GALAXY_E2E_USERNAME`, `GALAXY_E2E_PASSWORD` (skips
  cleanly when unset, like the delivered Studio specs); uses `page.route('**/tmf-api/modelRegistryManagement/v1/**', …)`
  and `page.route('**/tmf-api/identityAccessManagement/v1/**', …)` to serve
  deterministic fixtures and to count admin-path requests (assert 0 on the
  catalog-manager refusal walk); assert `request.headers()['idempotency-key']`
  present on commands and absent on `/test`; runs against the built Studio with
  the dev proxy (interim) and, after the deferred task, against the hosted
  Studio. The demo story: `galaxy-admin` sees both areas and all nine entries,
  creates a role, swaps `order-intake` from `reasoning` to `fast`, runs the
  connectivity test, sees the rebind old → new in the Audit trail; a catalog
  manager sees only Reference data and Users and groups and is refused at the
  three addresses; a role granted/removed with a new token flips access on
  re-open.

#### Seed data / fixtures

- **Roles:** `admin` (system, description "Platform administrator — sees all
  customers and all admin APIs." — the **seeded system role** from the seed task,
  never created from the Role definitions screen; TM-1), `customerProjectManager`
  (system, description "Customer project manager — sees only assigned customers'
  data."), `billingClerk` (not system, description "Can read billing-bridge
  records.") — the seeded rows plus the admin-created role. The seed test
  (`infra/lambda/seed/tests/test_seed.py`) asserts the `admin` row has
  `is_system = True`; the screen lists it as `System role` with its name
  read-only. (The delivered seed had no `admin` row — VS-6; the additive seed
  task adds it, and `admin` is never created through `POST /role`.)
- **Profiles:** `reasoning` (openai, `gpt-4o`, `https://api.openai.com/v1`,
  `apiKey`, `galaxy-model-openai-primary`, 60, 4096, fallback `fast`, active),
  `fast` (anthropic, `claude-3-5-haiku-20241022`, `https://api.anthropic.com`,
  `apiKey`, `galaxy-model-anthropic-fast`, 30, 2048, no fallback, active),
  `slowpoke` (vllm, `https://vllm.example.test/v1`, `llama-3`, `apiKey`,
  `galaxy-model-slowpoke`, 90, 2048, no fallback, inactive for the active-profile
  choice scenario). Secret references are valid `galaxy-model-` references (VS-1).
- **Bindings:** `order-intake` → `reasoning`; `catalog-design` unbound.
- **Platform audit entries:** `e-2` (actor `admin-demo-sub`, `assignment.create`,
  target `9c4e8a1b-0000-4000-8000-000000000002`, `success`, `corr-b-2`,
  `2026-12-04T10:10:00Z`) then `e-1` (actor `pm-1`, `request.denied`, target
  `customer-b`, `denied`, `corr-a-1`, `2026-12-04T10:00:00Z`) — newest first.
- **Registry audit entries:** `r-1` (`binding.rebind`, `agentModelBinding`,
  `order-intake`, field `profileName` `reasoning` → `fast`, `corr-rebind-123`,
  `2026-12-08T10:20:00Z`), `r-2` (`profile.update`, `modelProfile`, `reasoning`,
  field `modelId` `model-a` → `model-b`, `corr-2`, `2026-12-08T10:30:00Z`).
- **Connectivity results:** healthy `fast` with `testedAt 2026-12-08T10:05:00Z`;
  unhealthy `slowpoke` with reason `timeout`.
- **Contract WSGI doubles** (`tests/contract/identity_wsgi.py`,
  `tests/contract/model_registry_wsgi.py`) supply the API responses with the
  delivered wording (VS-5: assert rendered values, not the literal scenario
  fixtures).

#### Test plan and traceability (12 requirements, 56 scenarios)

Legend: **C** Studio component/integration-via-fake tests (`apps/studio/src/test`),
**CT** contract test (`tests/contract/test_studio_shell_and_admin.py`),
**I** integration (`tests/integration/test_studio_shell_and_admin.py`, delivered
WSGI doubles), **S** security (`tests/security/test_studio_shell_and_admin.py`
plus the component gate/security tests), **E** Playwright e2e
(`tests/e2e/studio-shell-and-admin.spec.ts`), **INF** infra stack test
(`infra/test/web-hosting-stack.test.ts`, deferred task), **SEED** dev-seed test
(`infra/lambda/seed/tests/test_seed.py`, TM-1 seed task).

| # | Requirement (studio delta) | Scenarios → suites |
|---|---|---|
| R1 | Studio shell groups navigation by area and shows admin entries only to permitted roles (5) | Admin sees every area + Admin entries → C, E; Catalog manager sees no admin-only entry → C, E; Order-operations user sees ops entries only → C; Event operator sees Dead letter only → C; Every admin screen opens from its own address → C, E |
| R2 | Admin screens are usable only by platform admins (3) | Non-admin refused with no admin reads → C (zero calls), S, E; Platform refusal renders AccessRefused with reason + correlation id → C, S; Access change takes effect with a new access token → I, S (server decision), E (sign in again) |
| R3 | Admin screens show loading, empty and retryable failure states (3) | Loading state while read pending → C; Empty role collection shows empty state → C; Read failure renders retryable error with correlation id + retry → C |
| R4 | Role definitions screen lists, creates and updates roles (8) | Admin sees every role → C, I, SEED (seeded system `admin` row); Admin creates a role → C, I, E; Admin updates non-system name + description → C, I; System role description changes, name not editable → C, I, SEED; Refused save shows reason, leaves change unapplied → C, CT, I; Blank role name rejected before any request → C (no POST); Forbidden role save shows refusal, list unchanged → C, S; Failed save shows error state with correlation id + retry → C |
| R5 | Admin commands carry an idempotency key and apply once (3) | Retried save sends same idempotency key → C (header equality), CT; Duplicate submission with same key applies once → CT, I; Connectivity test sends no idempotency key → C, CT, S |
| R6 | Model registry screen lists profiles and agent bindings without credentials (3) | Admin sees profiles and bindings → C, I; Screen shows secret reference, never a credential value → C, S; Profile form offers existing profiles as fallback choices + no fallback → C |
| R7 | Model registry screen creates and edits model profiles (7) | Admin creates a model profile → C, I, E; Admin edits model identifier and secret reference → C, I; Name and state not editable in form → C; Missing base URL refused naming field → C, CT, I; Duplicate profile name refused, list unchanged → C, I; Fallback cycle refused with platform reason → C, I; Failed profile save keeps values and retries → C |
| R8 | Model registry screen activates and deactivates profiles with confirmation (4) | Confirmed deactivation shows inactive → C, I, E; Dismissing confirmation sends no state change → C (no request); Already inactive reported and state refreshes → C, I; Forbidden state change reported, state unchanged → C, S (AccessRefused; server state unchanged verified in I/S) |
| R9 | Model registry screen tests a profile's connectivity (4) | Healthy profile reports healthy → C, I, E; Unhealthy profile reports platform reason → C, I; Refused test shows reason + correlation id, no result status → C, S; Failed test renders retryable error with correlation id + retry → C |
| R10 | Model registry screen binds and rebinds agents to profiles (8) | Admin rebinds an agent → C (exactly one request with key), I, E; Profile choice lists only active profiles → C; Closing rebind form without saving sends no change → C (no request); Rebinding to missing profile refused → C, I; Admin binds an unbound agent → C, I; Binding for already-bound agent refused → C, I; Forbidden rebind leaves binding unchanged → C, S; Rebind from screen takes effect with no deploy → I (next resolution returns `fast`), E (event + Audit trail), CT (event shape unchanged) |
| R11 | Audit trail screen lists and filters platform audit entries (5) | Admin sees platform audit entries newest first → C, I, E; Filtering by outcome narrows and is passed to the read → C (query assertion), CT; Filtering by actor, action and time window → C (query assertion incl. UTC conversion), CT; No matching entry shows empty state → C; Opening an entry shows its full record → C, I |
| R12 | Audit trail screen shows model-registry audit entries with changed fields (3) | Registry audit entry shows changed fields → C, I, E; Profile update entry shows changed model and no credential value → C, S; Failed registry audit read shows retryable error and keeps platform entries → C |

Supporting suites not tied to a single scenario:

- **C** also asserts axe (WCAG 2.2 AA) on every state and dialog, keyboard
  operation and focus return to the trigger on close (A11Y-1: the three
  focus-return tests in `adminAccessibility.test.tsx` — role-form Escape from
  `role-definitions-new-role`, deactivate-confirm Escape from
  `model-profile-deactivate-p-fast`, audit-detail Escape from
  `audit-inspect-e-2`; with the A11Y-1 fix task landed the file is 57/57), the
  loading skeleton and lazy `route-loading` fallback, the non-JSON 200 guard,
  the API client wiring and the dev proxy guard/config.
- **CT** validates each Studio-built request body against the contract schemas
  (`RoleCreate`, `RoleUpdate`, `ModelProfileCreate`, `ModelProfileUpdate`,
  `AgentModelBindingCreate`, `AgentModelBindingUpdate`), the `Idempotency-Key`
  presence/absence rules, `Content-Type: application/merge-patch+json` on PATCH,
  query parameters (`limit`, audit filters), the TMF `Error` shape rendered, and
  the unchanged contract/AsyncAPI digests.
- **I** verifies persistence on re-read, system-role name immutability, the
  409/400 refusals, duplicate-key apply-once, non-admin 403 with no data, audit
  rows written with changed fields, filters narrowing the read, and the rebind
  visible to the next profile resolution.
- **S** verifies non-admin refusal on every admin read/command/test (no change,
  no data), zero requests on the screen gate, no credential value anywhere and
  no credential field, the dev-proxy guard rejects bad targets and the proxy is
  absent from the build, tokens/claims never in storage or logs, the query cache
  is empty after sign-out (TM-2, asserted by `sessionCache.test.tsx`), no new CSP
  origin, no new IAM/secret, and server text rendered as text.
- **SEED** (TM-1 seed task, `infra/lambda/seed/tests/test_seed.py`): the seed
  writes the `admin` `identity_role` row with `is_system = True` and description
  "Platform administrator — sees all customers and all admin APIs.", is
  idempotent on re-run (one row), and — if the existing-row correction is taken —
  converges an existing non-system `admin` row to `is_system = true`; the
  delivered `customerProjectManager` assertion stays green. The security suite
  asserts the seeded `admin` row is a system role precondition.
- **E** runs the demo story and the access-change-with-new-token flip against the
  built Studio (dev proxy interim, hosted after the deferred task).
- **INF** (deferred task): Studio forwards the model-registry prefix, Studio's
  API pick includes `modelRegistry`, Studio's runtime config carries
  `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`, Portal unchanged, no new resource,
  origin, CSP entry or secret; plus the hosted swap smoke check before the demo.

**Server-side observability:** no change is needed. The generated client wrapper
already mints `X-Correlation-Id` per request (`crypto.randomUUID()`) and
propagates it to the component APIs, whose delivered structured logs and metrics
carry the correlation id; the screens surface the response `X-Correlation-Id` on
every refusal/error state and refuse to show an empty list in place of a failed
read. Studio adds no server metric, log line, alarm, dashboard or X-Ray change,
and no new CloudWatch resource.
