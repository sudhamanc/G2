# Proposal

## Why

Every later component — the event hub, the order walking skeleton, the UIs and the agents — must authenticate callers and enforce "a customer project manager sees only their assigned customers' data" from day one, and the roadmap explicitly forbids a retrofit ("no anonymous endpoints" for change 4). The platform baseline deliberately left the shared HTTP-API construct's authorizer seam empty and deferred this decision here; without it, no protected API can be deployed and Act 3 of the foundation demo cannot be shown.

## What Changes

- Introduce the `identity-access` capability: the platform's single identity and authorization service.
- **User sign-in:** users authenticate against the managed user directory through the authorization-code + PKCE flow and receive short-lived access tokens plus refresh tokens (observable: token exchange, refresh, and rejection of expired/tampered tokens).
- **Machine-to-machine access:** registered systems obtain access tokens through the client-credentials grant; client secrets live only in the managed secret store and never appear in logs, errors or responses.
- **Platform-wide authentication:** every platform API endpoint requires a valid access token, rejected with the TMF error model (401) when missing, expired or invalid. The single exception is the baseline's bounded, no-data health probe (decision recorded below).
- **Authorization via a policy service:** every request is decided by an external policy service evaluating policies over the caller's identity and the PM-to-customer assignments; decisions fail closed — if the policy service is unavailable, access is denied with a TMF-shaped 503, never allowed.
- **PM-to-customer assignment (TMF672-shaped admin APIs):** platform admins manage roles, role assignments to users, user deactivation, and PM-to-customer assignments; a change takes effect for subsequent policy decisions without redeployment. Commands are idempotent (`Idempotency-Key`) and validated against the TMF error model.
- **Demonstration resource:** a customer-scoped sample collection protected by the policy service, so a viewer can see a PM receive only assigned customers' data and a forbidden request rejected with 403.
- **Audit trail:** security-relevant operations (role/assignment/user changes, denied requests) are recorded with actor, action, target, outcome, timestamp and correlation id, and are readable by admins only.
- **Carry-forward items from changes 1–2 (scoped here):**
  - *TM-01 (py-common threat model):* bind `galaxy_common`'s idempotency principal claims to the real authorizer context now that a verified JWT authorizer exists — build-stage verification that the principal is derived from verified authorizer claims and that two callers cannot replay each other's idempotent results. No spec change to `py-common` (its observable behavior is unchanged); recorded as a build-stage task input.
  - *Baseline `/health` exposure revisit (recorded decision):* **keep the health endpoint unauthenticated as a bounded liveness probe** — no data, no side effects, GET-only, throttled — because a liveness probe must answer even when identity infrastructure is unhealthy, and the deploy smoke test must verify the environment before any token exists. To close the baseline's TM-01 fingerprint finding, the probe's `version` value changes from a git SHA to a non-revealing opaque build identifier; the `platform-baseline` spec still holds (it requires only a non-empty version string identifying the build), so no delta to that capability.
  - *SR-01 (Lambda execution-role scoping):* out of scope here — infrastructure hardening for when shared constructs mature (devops).

## Capabilities

### New Capabilities

- `identity-access`: user sign-in (PKCE), machine-to-machine client-credentials tokens, platform-wide token authentication, policy-service authorization decisions (fail closed), TMF672-shaped admin management of users, roles and PM-to-customer assignments, the customer-scoped demonstration resource, and the audit trail.

### Modified Capabilities

- None. `platform-baseline` keeps its observable behavior (the health decision changes only the `version` value's form, which its spec already permits); `py-common`'s idempotency behavior is unchanged — the TM-01 binding is an implementation verification, not a behavior change.

## Impact

- **TMF APIs:** TMF672 (User Roles & Permissions) shapes the admin resources (`role`, `userRole`, plus a Galaxy-extended `customerAssignment` for PM-to-customer scoping, TMF630-conformant). Authentication follows the OAuth2/OIDC shapes the user directory and token endpoint expose.
- **Contracts:** new `contracts/openapi/identity-access.yaml` (TMF672-shaped admin APIs + the demo customer-scoped collection); the security scheme is declared on it and becomes the standard security scheme later component contracts reference. No AsyncAPI contract — this change emits no events (audit records instead; event emission for identity changes is deferred).
- **Data:** managed user directory (users, credentials — owned by the directory, not Galaxy); domain data store tables for assignments, roles/role-assignments and audit records; secret store entries for M2M client secrets.
- **Infrastructure:** user directory and policy store provisioned in the dev environment; the shared HTTP-API construct's optional authorizer seam (baseline design Decision 5) is populated with the JWT authorizer; the health stack absorbs the authorizer as a property change, not a restructure.
- **UIs:** none — Studio admin screens and the Project Portal login flow come with later initiatives.
- **Agents/MCP tools:** none in this change; the agents' authorization consumption comes with the agents initiative.
- **Simulators:** none.
- **Downstream consumers:** the event-hub change (roadmap change 4) and every later component authenticate against this capability from day one.

## Out of scope

- Studio admin UI and Project Portal login screens (later initiatives).
- ADK agents, MCP tool exposure and the permission model for agent side effects (agents initiative).
- Per-component authorization policies beyond the demo resource (each component change adds its own policies on this service).
- Event emission for identity/assignment changes (no AsyncAPI contract here).
- SR-01 Lambda execution-role scoping; SR-02/SR-03 and RC carry-forwards (devops).
- Building CPQ, Cosmos, OSO or NRM or any external identity provider.

## Assumptions

- The managed user directory and the managed policy service (per AGENTS.md §5) provide the PKCE and client-credentials grants and the policy decision API; Galaxy configures them and stores domain data (assignments, audit), it does not re-implement credential storage.
- The seeded role set for the demo is `admin` and `customerProjectManager`; other personas' roles can exist in the directory but their component policies arrive with their components.
- The demo customer-scoped collection is sample data owned by this capability (like the py-common sample handler), not a future component's real resource.
- Token lifetimes, throttles and the audit retention window are design-stage decisions, not spec constraints.
- One factory run covers directory + M2M + policy decisions + assignment management; no UI.

## Demo story

Act 3 of the foundation narrative: a user signs in through the PKCE flow and receives a token; using it, a customer project manager queries the customer-scoped collection and sees only their assigned customer's records, while an admin sees all. The PM then requests another customer's record and is rejected with a 403 in the TMF error model — and an admin flips the assignment so the viewer watches the PM's access change live, without a redeploy. Finally, a machine-to-machine client obtains a client-credentials token and calls a protected endpoint, proving systems authenticate too.