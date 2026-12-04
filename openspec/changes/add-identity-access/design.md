# Design

## Context

See `proposal.md` — Why. Changes 1–2 (archived) delivered the CDK baseline (with the `GalaxyHttpApi` optional-authorizer seam, baseline design Decision 5) and `galaxy_common` (handler factory, TMF error model, idempotency with principal-scoped keys, redaction). This is change 3 of the `platform-foundations` roadmap: the platform's single identity and authorization service, on which the event hub (change 4) and every later component authenticate from day one.

Constraints that shape this design:

- AGENTS.md §2.1 (`identity-access` = Cognito, roles, Verified Permissions (Cedar), PM-to-customer assignment), §5 (auth row: Cognito user pool + M2M client credentials, Verified Permissions; secrets only in Secrets Manager), §7 (us-east-2, Free plan, no VPC/NAT, no hourly-charged resources without an ADR), §8.6 (every API authenticated; authorization through Verified Permissions; a PM sees only assigned customers) are decided and binding.
- The baseline's `GalaxyHttpApi` takes an **optional authorizer** (`GalaxyHttpAuthorizerConfig { jwtIssuer, jwtAudience }` → `HttpJwtAuthorizer`); this change sets that property for the identity API and leaves the baseline health API unauthenticated per the recorded decision (proposal, carried forward from change 1).
- `galaxy_common` already extracts the idempotency principal from the **verified authorizer JWT claims** (`sub` for users, `client_id` for M2M — TM-01); this change makes that dimension live and must verify the claim extraction against the authorizer it configures (binding follow-up from the py-common design).
- The roadmap demo (Act 3) needs a seeded PM user, an assigned customer, a demo resource, and a live assignment flip — the seed/demo path is part of this design.
- Cost is a hard constraint: Cognito (MAU-based, first 50 MAUs free), Verified Permissions ($0.000005 per authorization request, no minimum) and Aurora DSQL (usage-based) are all per-request/per-month services; **no hourly-charged resource may be introduced**.
- Verified service facts this design relies on (checked against current AWS docs, 2026-12):
  - The API Gateway HTTP API JWT authorizer validates the `aud` claim **or** the `client_id` claim (it validates `client_id` only when `aud` is absent). Cognito M2M client-credentials tokens carry `client_id` (= `sub`) but **cannot** carry `aud` (resource binding is user-only), so the authorizer audience must include both app client ids.
  - Cognito puts user pool group membership in the `cognito:groups` claim on **both** access and ID tokens; M2M tokens have no `cognito:groups`.
  - Free-plan (new AWS experience) supported-services list includes Amazon Cognito, Amazon Verified Permissions, Amazon Aurora DSQL, AWS Secrets Manager, API Gateway, Lambda, DynamoDB and CloudWatch Logs.

## Goals / Non-Goals

**Goals:**

- A user directory (Cognito user pool) with a PKCE public client for users and a confidential client-credentials client for systems; roles ride the access token via group membership; deactivation blocks sign-in.
- Platform-wide authentication by populating the baseline's authorizer seam: every protected platform API requires a valid token, rejected with a TMF-shaped 401 (non-empty `code`/`reason`); the health probe stays unauthenticated with an opaque build identifier.
- Authorization by Amazon Verified Permissions (Cedar) with **fail-closed** decisions: explicit allow or nothing; policy-service unavailability yields a TMF-shaped 503, never access.
- PM-to-customer scoping: a PM sees only assigned customers' data; an admin sees all; assignment changes take effect for subsequent decisions **without redeployment** (and without any sync step — see Decision 4).
- TMF672-shaped admin APIs (roles, role assignments) plus Galaxy-extended resources for users, assignments, audit and the demo collection; commands idempotent; audit trail admin-readable only.
- A seeded demo path: admin + PM users, customers A and B, demo records, PM→A assignment, secrets in Secrets Manager, and a demo script that plays Act 3 end to end.
- The platform's first shared data infrastructure: one DSQL cluster and the shared idempotency DynamoDB table (the baseline design reserved exactly these for changes 3–4).

**Non-Goals (design-level boundaries beyond the proposal's scope list):**

- No UI (Studio admin screens and Portal login come with later initiatives); no ADK agents, MCP tools or model profiles; no events (audit records instead — no AsyncAPI contract).
- No per-component authorization policies beyond the demo resource; each component change adds its own Cedar policies on this service.
- No agent permission model for side-effecting tools (agents initiative); no SR-01 execution-role scoping (devops).
- No external identity provider, no CPQ/Cosmos/OSO/NRM anything.
- No token revocation infrastructure (short-lived tokens bound the deactivation window instead — see Risks).

## Decisions

1. **User directory: one Cognito user pool; PKCE public client for users, confidential client-credentials client for systems; roles are user pool groups carried in the `cognito:groups` claim.** One pool `galaxy-dev-users` in us-east-2. App client `galaxy-dev-web` (authorization-code + PKCE, no secret, OIDC scopes `openid email profile`) serves the PKCE sign-in flow; app client `galaxy-dev-m2m` (confidential, client secret, client-credentials grant) serves machine identities. Seeded groups `admin` and `customerProjectManager` are the role set; the TMF672 `role` resource maps 1:1 to a Cognito group and `userRole` to group membership, so the admin API writes both the DSQL record (TMF672 shape, audit) and the directory (group create / add-remove), and the access token carries the user's roles natively. *Alternative considered:* a pre-token-generation Lambda trigger injecting a `custom:roles` claim from DSQL — rejected: it puts an always-on Lambda dependency on every token issuance, incurs Cognito token-customization cost, and adds a failure mode to sign-in; group membership is managed by the same admin API and needs no trigger. *Alternative considered:* an external IdP — out of scope (proposal).
2. **Platform-wide authentication: populate the baseline's `GalaxyHttpApi` authorizer seam with an `HttpJwtAuthorizer` whose audience is `[PKCE client id, M2M client id]`; TMF-shaped 401 via a stage gateway-response override.** The seam exists for exactly this (baseline Decision 5): setting `authorizer: { jwtIssuer, jwtAudience }` attaches the JWT authorizer as the API's default authorizer — no stack restructuring. Audience = both client ids because API Gateway validates `aud` **or** `client_id`: user tokens pass on `client_id` (no `aud` unless resource-bound), M2M tokens pass on `client_id` (they cannot carry `aud`), and tokens from any other client in the pool are rejected. Missing/expired/tampered tokens → API Gateway 401, with the body overridden to the TMF `Error` shape (non-empty `code`/`reason`) through a stage gateway-response. The baseline health API keeps **no** authorizer (recorded decision) and its `version` becomes an opaque build identifier (deterministic hash of the git SHA — stable across re-deploys, reveals no source-control detail); the platform-baseline spec still holds (it requires only a non-empty version string identifying the build — verified against the spec). *Alternative considered:* a Lambda authorizer doing JWT validation + Cedar in one place — rejected: the seam is built for a JWT authorizer, a Lambda authorizer cannot cleanly distinguish 401 (no/invalid token) from 403 (policy denial) with gateway-generated bodies, and it would add a per-request Lambda to every API. *Alternative considered:* resource servers + resource binding for `aud` — rejected: resource binding is user-only, so it cannot cover M2M tokens, and it adds configuration without security value here (Cedar does the real authorization).
3. **Authorization: Amazon Verified Permissions (Cedar) with decisions made inside each protected Lambda through a shared decision helper; fail closed.** A policy store holds the Cedar schema and policies (CDK-managed, static in this change). Every protected handler calls the helper, which builds the principal from the **verified** authorizer claims (user token → `User` entity with a `role` attribute from `cognito:groups`; M2M token → `Client` entity), assembles the request context, and calls VP `IsAuthorized`. Allow → proceed; explicit deny → TMF 403 + audit entry; VP timeout/unavailable/error → TMF 503 + audit entry — **access is never granted without an explicit allow**, and Cedar's default-deny semantics make "no matching policy" a deny. *Alternative considered:* VP's API-linked policy store with its managed Lambda authorizer — rejected: it couples the API's authorizer to VP, loses control of the TMF-shaped 401/403/503 bodies, and conflicts with the JWT-authorizer seam the baseline reserved. *Alternative considered:* IAM-based authorization — rejected: cannot express per-customer PM scoping.
4. **Assignments live in DSQL as the single source of truth and reach Cedar as request context — no entity sync to the policy store.** The decision helper reads the caller's `customer_assignment` rows at decision time and passes them (with the target customer id) in the Cedar request context; policies reference them in `when` clauses. Consequences: an assignment change takes effect for the **very next** decision (the demo's live flip needs no sync step); there is no staleness window (an entity-sync design would fail *open* for revocations whose sync failed); DSQL stays the single source of truth; no sync machinery exists. The helper is the convention that makes this safe — components never hand-assemble Cedar requests. *Alternative considered:* entity-based decisions (assignments synced into the policy store as relations, canonical VP pattern) — rejected: synchronous `PutEntities` after commit creates a dual-source-of-truth staleness window on revocation (fail-open risk), extra machinery, and the "immediate effect" spec requirement is trivially met by the context design. The trade-off (policies depend on the caller passing correct context) is mitigated by the shared helper and recorded in Risks.
5. **Cedar policy set (demo scope):** admin role → permit all actions/resources (this is also what makes the admin APIs and audit trail admin-only); `customerProjectManager` → permit reading the demo collection and reading items of customers in `context.assignedCustomers`; the M2M `Client` principal → permit reading the demo collection (demo-scope grant so the M2M scenario has a protected endpoint to call; row filtering applies to PMs only — recorded for the security reviewer). Collection queries are decided once ("may read the collection") and then **filtered by the caller's assignments in the handler**; direct item requests are decided per item with the item's customer id in context. Cedar is default-deny, so any unlisted caller/action is a 403.
6. **identity-access service layout: one HTTP API (`galaxy-dev-identity`, authorizer seam set) fronting TMF672-shaped admin resources and Galaxy-extended resources, all TMF630-conformant.** Resources: `role` and `userRole` (TMF672 v5 shapes), plus Galaxy extensions `user` (directory status mirror + deactivation), `customerAssignment` (PM-to-customer), `auditEntry` (admin-readable audit), `demoCustomer` (seeded customer registry — validates assignment targets) and `demoCustomerRecord` (the customer-scoped demo collection). Commands require `Idempotency-Key` (shared DynamoDB table, principal-scoped per TM-01); validation failures → 400; non-admin callers → 403 (Cedar deny). Deactivation calls `AdminDisableUser` (directory rejects sign-in) and mirrors status in DSQL. *Alternative considered:* separate APIs per resource group — rejected: one component group = one API (baseline convention), and the demo needs all of it behind one authorizer.
7. **This change creates the platform's first shared data infrastructure: one DSQL cluster (`Galaxy-dev-Foundation` stack) and the shared idempotency DynamoDB table.** The baseline design explicitly reserved these for changes 3–4 ("Cognito, event bus, DSQL, DynamoDB arrive in changes 3–4"). One shared cluster serves all component groups (tables namespaced per component, per the py-common ownership convention); the idempotency table is the one py-common's `Idempotency-Key` support needs and this is the first change to deploy idempotent commands. *Alternative considered:* per-component clusters — rejected: cost and complexity without benefit at showcase scale; DSQL is usage-based so a shared cluster idles near zero.
8. **Secrets: M2M client secret and seeded user passwords exist only in Secrets Manager, written by a provisioning custom resource that never returns secret values to CloudFormation.** The M2M client is provisioned by a small custom-resource Lambda (get-or-create via the Cognito API, because CloudFormation's user-pool-client resource does not surface the generated client secret) which writes the secret straight to Secrets Manager and returns only the client id in its response — secret values must never enter CFN stack state, outputs, logs or responses. The seed custom resource creates the demo users with generated passwords stored the same way. Demo and test scripts read secrets from Secrets Manager at run time.
9. **Seed/demo path: an idempotent seed (get-or-create everywhere) provisions groups, an admin user, a PM user, customers A and B, demo records for both, and the PM→A assignment; a demo script plays Act 3.** Re-deploys never duplicate seed data. The demo script: PKCE sign-in as the PM (hosted UI), query the demo collection (only customer A's records), request a customer-B item (403 TMF), admin flips the assignment to customer B (API call), the PM's next query includes B **without redeploy or sync**, then an M2M client obtains a client-credentials token (secret from Secrets Manager) and calls a protected endpoint.
10. **No ADRs; flagged items instead.** Every decision sits inside AGENTS.md §2/§5/§7/§8.6 — Cognito + Verified Permissions are the decided stack (§5), no new service class, no hourly-charged resource, no deviation. Flagged for the factory/security reviewer rather than blocked on: (a) the health endpoint stays unauthenticated (recorded decision, carried from change 1, now with the opaque-version closure of the baseline TM-01 fingerprint finding); (b) the decision helper is an **additive** module in `galaxy_common` (`galaxy_common.policy`) — py-common has no capability spec and its observable behavior is unchanged, but the factory should note the additive surface; (c) CDK support for DSQL and Verified Permissions needs build-stage verification (alpha modules or L1 constructs, possibly a CLI bootstrap for the DSQL cluster — see Risks).

## Risks / Trade-offs

- [DSQL cluster creation path uncertain in CDK/CloudFormation] → Build-stage verification: check for a stable CDK construct or L1 resource; fallback is a bootstrap script (AWS CLI) that creates the cluster once and CDK imports it. Flagged in Decision 10(c); the technical designer must resolve it before infra tasks are written.
- [VP CDK support is alpha (`@aws-cdk/aws-verifiedpermissions-alpha`)] → Acceptable for a showcase; fallback is L1 `CfnPolicyStore`/`CfnPolicy`. Either way the policy store is CDK-managed and policies are static text in the stack.
- [TMF-shaped 401 depends on a stage gateway-response override existing in the pinned aws-cdk-lib] → Build-stage verification of `GatewayResponse` (HTTP API) in aws-cdk-lib v2.278; if unavailable, the fallback is overriding the 401 via the authorizer's identity-source error path or a minimal Lambda authorizer for 401 shaping only — the technical designer must pick one and keep the spec's "non-empty code/reason" guarantee.
- [Deactivation window: existing access tokens stay valid until expiry (≤ 60 min)] → Accepted: access tokens are short-lived (60 min) and refresh tokens are revocable via `AdminDisableUser`'s session effects; recorded for the security reviewer. Token revocation (Cognito `origin_jti`/`jti` feature) is a future option, not built here.
- [M2M audience relies on API Gateway's `client_id` fallback] → Documented AWS behavior (verified against current docs); build-stage smoke test must prove an M2M token passes the authorizer on the deployed pool. If it ever fails, the fallback is a resource-server scope check on the M2M route — flagged as a build verification item.
- [PKCE sign-in scenarios need a browser (hosted UI)] → The four sign-in spec scenarios are verified against the deployed pool by the demo/e2e path (hosted UI sign-in, refresh grant programmatically, unknown-client rejection programmatically, deactivated-user attempt during the demo); unit tests cover the handler-side behavior with fakes. The test engineer designs the split.
- [Policy-service outage fails the whole platform closed (503 everywhere)] → That is the spec's intent (fail closed), but the demo must be able to *show* it: a test-only env toggle (like the baseline's `HEALTH_FORCE_FAIL`) forces the VP call to fail in a controlled scenario, never set by the stack.
- [Context-based Cedar decisions depend on callers passing correct context] → Mitigated by the shared helper (single code path assembles principal + context from verified claims and DSQL); components never hand-roll Cedar requests. Recorded as the accepted trade-off of Decision 4.
- [M2M client sees all demo records (demo-scope grant)] → Recorded for the security reviewer; real component policies arrive with their components and can scope M2M principals properly.
- [Seed data blocks user-pool deletion on teardown] → `cdk destroy` may fail on the non-empty user pool; teardown runbook notes the manual step (delete seeded users first or accept orphan cleanup).

## Migration Plan

Greenfield — no data or deployed state to migrate; two new stacks added to the existing CDK app.

1. Preflight: `aws sts get-caller-identity --profile aws-toolkit`; confirm bootstrap; resolve the DSQL creation path (Decision 10c) before infra tasks.
2. `npm run infra:check` (synth + nag + region/tag aspects) must pass with zero findings.
3. Deploy order: `Galaxy-dev-Foundation` (DSQL cluster, idempotency table) → `Galaxy-dev-Identity` (user pool, clients, VP store, API, Lambdas, seed custom resource). The seed runs as part of the identity deploy (custom resource), so one `cdk deploy` brings up the demo-ready environment.
4. Run the existing smoke test (health endpoint — still unauthenticated, now with the opaque version) and the new demo script (Act 3 end to end).
5. Re-deploy with no changes → "no changes" (idempotency requirement) and re-run the seed (get-or-create → no duplicates).
6. Rollback: CloudFormation rolls back failed deploys; teardown is `cdk destroy` per stack on human decision (§4.4), with the user-pool caveat above.

## Open Questions

- Access/refresh token lifetimes (60 min / 30 days assumed) and the audit retention window (keep-all assumed) — design-stage tunables, not spec constraints.
- Exact opaque build-identifier scheme (truncated SHA-256 of the git SHA assumed) — deterministic, no spec impact.
- Whether the demo script is Node or Python — naming/tooling only.
- VP CDK module choice (alpha vs L1) — deferrable to the technical designer within Decision 3.

## High-level design

### Component view

```mermaid
flowchart TB
  subgraph repo["Repository"]
    SVC["services/identity-access\nadmin APIs, demo collection, audit\n(Python 3.13, on galaxy_common)  [NEW]"]
    COMMON["packages/py-common\ngalaxy_common + policy helper  [EXTENDED — additive]"]
    INFRA["infra/lib\nfoundation-stack.ts  [NEW]\nidentity-stack.ts  [NEW]\nconstructs/galaxy-http-api.ts\n(seam populated — unchanged code)"]
    SCRIPTS["scripts/\ndemo-identity-access\nsmoke-test (existing)"]
  end

  subgraph aws["AWS us-east-2 (dev)"]
    subgraph found["Galaxy-dev-Foundation  [NEW]"]
      DSQL[("Aurora DSQL cluster\nidentity_* tables,\naudit, demo data")]
      DDB[("DynamoDB galaxy-idempotency\n(shared, TTL, PAY_PER_REQUEST)")]
    end
    subgraph idst["Galaxy-dev-Identity  [NEW]"]
      UP["Cognito user pool galaxy-dev-users\n+ PKCE client + M2M confidential client\n+ groups: admin, customerProjectManager"]
      VP["Verified Permissions policy store\n(Cedar schema + policies, CDK-managed)"]
      SM["Secrets Manager\nM2M client secret,\nseeded user passwords"]
      API["HTTP API galaxy-dev-identity\nJWT authorizer (seam set:\naudience = both client ids)"]
      FNL["identity-access Lambdas\n+ seed custom resource\n+ M2M provisioning custom resource"]
    end
    BASE["Galaxy-dev-Baseline\nhealth API — unauthenticated,\nversion now opaque  [EXISTING, minor change]"]
    LATER["later component APIs\n(event-hub change 4, …)\nseam set the same way  [FUTURE]"]
  end

  USER["User (browser)"] -->|"authorization-code + PKCE"| UP
  M2M["M2M system / demo script"] -->|"client credentials"| UP
  USER -->|"Bearer access token"| API
  M2M -->|"Bearer M2M token"| API
  API --> FNL
  FNL -->|"IsAuthorized — fail closed"| VP
  FNL --> DSQL
  FNL --> DDB
  FNL --> SM
  SCRIPTS -->|"Act 3 demo"| API
  SCRIPTS -->|"read demo secrets"| SM
  SVC --> COMMON
  FNL --> SVC
  INFRA --> found & idst
  LATER -. same authorizer seam .-> UP
```

Solid = created/changed by this change; dashed = reserved shape for later changes. The baseline health API changes only in its `version` value (opaque build identifier); its unauthenticated exposure is the recorded decision.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `services/identity-access` | TMF672-shaped admin management of roles and role assignments; Galaxy-extended `user` (deactivation), `customerAssignment` (PM-to-customer), `auditEntry` (admin-readable audit), `demoCustomer` (seeded registry), `demoCustomerRecord` (customer-scoped demo collection); all commands idempotent, TMF630-conformant | TMF672 (`role`, `userRole`) + Galaxy extensions, TMF630 conventions (`id`/`href`/`@type`, `offset`/`limit` + `X-Total-Count`/`X-Result-Count`, `Idempotency-Key`, TMF `Error`) | `identity-access` |
| Cognito user pool | User directory (users, credentials), PKCE sign-in, client-credentials M2M tokens, groups = roles (`cognito:groups` claim), deactivation blocks sign-in | OAuth2/OIDC shapes (authorize/token endpoints); no TMF resource | `identity-access` |
| Verified Permissions policy store | Cedar schema + policies; every protected request decided here; default-deny; fail closed | — | `identity-access` |
| `galaxy_common.policy` (additive) | Decision helper: principal from verified claims, context assembly (assignments from DSQL), VP call, allow/deny/503 mapping, deny audit write | — (implements §8.6 authorization convention) | `identity-access` (additive surface in `py-common`) |
| `Galaxy-dev-Foundation` stack | Platform's first shared DSQL cluster + shared idempotency DynamoDB table | — | platform infra (non-§2.1) |
| `Galaxy-dev-Identity` stack | User pool, clients, groups, VP store, identity HTTP API with authorizer seam set, Lambdas, seed + M2M provisioning custom resources | — | `identity-access` |
| Baseline health API | Unchanged exposure (recorded decision); `version` becomes an opaque build identifier (closes baseline TM-01 fingerprint finding) | — | `platform-baseline` (spec holds) |

### Key flows

**Sync path — user sign-in and a protected request (the demo's main path):**

```mermaid
sequenceDiagram
  participant U as User (browser)
  participant UP as Cognito user pool
  participant API as HTTP API (JWT authorizer)
  participant FN as identity-access Lambda
  participant H as galaxy_common.policy helper
  participant VP as Verified Permissions
  participant D as DSQL

  U->>UP: authorization-code + PKCE (hosted UI)
  UP-->>U: access token (sub, cognito:groups=[customerProjectManager]) + refresh token
  U->>API: GET /demoCustomerRecord (Bearer token)
  API->>API: verify signature, iss, exp; audience via client_id
  Note over API: missing/expired/tampered → 401 TMF-shaped (gateway response)
  API->>FN: invoke (claims in $context.authorizer.jwt.claims)
  FN->>H: authorize(action, resource, targetCustomer?)
  H->>D: read caller's customer_assignment rows
  H->>VP: IsAuthorized(principal=User+roles, context={assignedCustomers, targetCustomer})
  alt explicit allow
    VP-->>H: ALLOW
    H-->>FN: allow
    FN->>D: read demo records
    FN-->>U: 200 — only assigned customers' items (PM filtered by assignments)
  else explicit deny
    VP-->>H: DENY
    H->>D: write audit entry (actor, action, target, denied, correlation id)
    H-->>FN: deny
    FN-->>U: 403 TMF-shaped Error
  end
```

**Second entry path — M2M client credentials (still sync; this change has no event-driven async path — no events by design):**

```mermaid
sequenceDiagram
  participant S as M2M system / demo script
  participant SM as Secrets Manager
  participant UP as Cognito token endpoint
  participant API as HTTP API (JWT authorizer)
  participant FN as protected Lambda
  participant VP as Verified Permissions

  S->>SM: read M2M client secret
  S->>UP: POST /oauth2/token (grant_type=client_credentials, Basic client:secret)
  UP-->>S: M2M access token (sub = client_id, no cognito:groups)
  S->>API: GET protected endpoint (Bearer token)
  API->>API: audience check via client_id (M2M tokens carry no aud)
  API->>FN: invoke
  FN->>VP: IsAuthorized(principal=Client)
  VP-->>FN: ALLOW (demo-scope grant)
  FN-->>S: 200 — system authenticated and authorized
```

**Failure paths — fail closed, denied, and the live assignment flip:**

```mermaid
sequenceDiagram
  participant C as Caller
  participant API as HTTP API
  participant FN as protected Lambda
  participant H as policy helper
  participant VP as Verified Permissions
  participant D as DSQL
  participant ADM as Admin caller

  rect rgb(255, 235, 235)
    Note over C,VP: Policy service unavailable → fail closed
    C->>API: request with valid token
    API->>FN: invoke
    FN->>H: authorize(...)
    H->>VP: IsAuthorized
    VP--xH: timeout / error
    H->>D: audit entry (denied-by-failure, correlation id)
    H-->>C: 503 TMF-shaped — access NEVER granted without explicit allow
  end

  rect rgb(235, 245, 255)
    Note over ADM,D: Assignment flip takes effect immediately (demo climax)
    ADM->>API: POST /customerAssignment (Idempotency-Key)
    API->>FN: invoke (Cedar: admin required, else 403)
    FN->>D: one transaction: assignment row + audit entry
    FN-->>ADM: 201 (duplicate key → original result)
    Note over C,VP: PM's NEXT decision reads fresh assignments from DSQL — no sync, no redeploy
    C->>API: GET demo collection (PM token)
    API->>FN: invoke
    FN->>H: authorize(...)
    H->>D: read assignments (now includes customer B)
    H->>VP: IsAuthorized (context carries new assignment)
    VP-->>H: ALLOW
    FN-->>C: 200 — customer B's records now visible
  end
```

There are no plan coordinator or plan-item durable executions in this change (no orchestration); the flows above are the complete set.

### Events

**None produced or consumed.** The capability emits no events (proposal Impact; no AsyncAPI contract). Security-relevant outcomes are recorded as audit entries in DSQL instead. The event bus, hub/listener and outbox arrive with `add-event-hub` (change 4), which will authenticate against this capability's authorizer and Cedar policies from day one.

### Data ownership

| Data | Owner | Store | Note |
|---|---|---|---|
| Users, credentials, group membership | Cognito user pool (the directory — Galaxy configures it, does not re-implement it) | Cognito | Galaxy mirrors user status (`active`/`disabled`) in DSQL for the TMF672-shaped `user` resource |
| Roles, role assignments (TMF672 records), user status mirror | `identity-access` | DSQL (`identity_*` tables) | `role` ↔ Cognito group 1:1; `userRole` ↔ group membership |
| PM-to-customer assignments | `identity-access` | DSQL (`customer_assignment`) | Single source of truth for Cedar context (Decision 4); no copy in the policy store |
| Audit entries | `identity-access` | DSQL (`audit_entry`, append-only) | Written in the same transaction as changes; deny/503 outcomes written by the decision helper |
| Demo customers + demo records | `identity-access` (sample data, per proposal) | DSQL (`demo_customer`, `demo_customer_record`) | Seeded; customers A and B |
| Cedar schema + policies | `identity-access` | Verified Permissions policy store | Static, CDK-managed; no entities synced (Decision 4) |
| M2M client secret, seeded user passwords | `identity-access` | Secrets Manager only | Never in DSQL, code, config, logs, CFN state or responses |
| Idempotency records | shared platform | DynamoDB `galaxy-idempotency` | Principal-scoped keys (TM-01); TTL-managed |

No read models or projections in this change (no events to project from).

### Integration

No external systems are touched: no connectors, no simulators, no callbacks, no live onboarding. Cognito, Verified Permissions and Secrets Manager are AWS services configured by CDK, not integrated systems. The only non-Lambda clients are the demo/smoke scripts (which read demo secrets from Secrets Manager) and the hosted UI (browser sign-in).

### Agents and MCP

None. No MCP tools, no ADK agents, no model profiles in this change (proposal Impact). Agents' authorization consumption (acting through these same Cedar policies via MCP tools) comes with the agents initiative.

### Security

- **Trust boundaries:** public internet → API Gateway HTTP API (JWT authorizer) → Lambda → {VP, DSQL, DynamoDB, Secrets Manager, Cognito admin APIs}. No VPC, no public egress beyond AWS endpoints.
- **Authn:** Cognito-issued JWTs (RS256, JWKS-verified by API Gateway) on every protected endpoint; audience = both app client ids (`client_id` fallback covers M2M, which cannot carry `aud`). Missing/expired/tampered → 401 TMF-shaped (gateway response override). The health probe stays unauthenticated per the recorded decision — no data, no side effects, GET-only, throttled; its `version` becomes an opaque build identifier, closing the baseline TM-01 fingerprint finding.
- **Authz:** Verified Permissions (Cedar), default-deny, **fail closed** — explicit allow or nothing; VP unavailability/timeout → 503, never access. PM scoping: assignments read from DSQL at decision time (Decision 4) and evaluated inside Cedar policies. Admin-only surfaces (admin APIs, audit trail) enforced by the admin-role policy.
- **Secrets:** M2M client secret and seeded passwords exist only in Secrets Manager, written by custom resources that never return secret values to CloudFormation (stack state, outputs) — and never into logs, error bodies or responses (py-common redaction + payload guards apply). The spec's "client secret retrievable only from the secret store" scenario is satisfied by construction.
- **Audit:** every role/role-assignment/user/assignment change is audited in the same DSQL transaction (actor, action, target, outcome, timestamp, correlation id); every policy denial and fail-closed 503 is audited by the decision helper. Audit is readable by admins only (Cedar).
- **IAM:** least-privilege execution roles — identity Lambdas: VP `IsAuthorized`, DSQL read/write on `identity_*` tables, DynamoDB idempotency, Cognito admin ops (user/group management) scoped to the pool; seed/provisioning custom resources: Cognito + Secrets Manager write scoped to the galaxy secret paths; no IAM users; `cdk-nag` clean.
- **Data classification:** user emails and group membership are directory data (PII-adjacent, minimal); audit entries carry actor ids and correlation ids, no credentials; demo records are synthetic. No secrets or PII in step results, logs or responses.
- **Input validation:** Pydantic at every boundary; TMF `Error` model for all failures; assignment targets validated against `demo_customer` (unknown customer → 400).
- **Flagged for the security reviewer:** (a) health endpoint unauthenticated (recorded decision, mitigated as above); (b) deactivation window ≤ 60 min (existing tokens valid until expiry); (c) M2M demo-scope grant sees all demo records; (d) context-based Cedar decisions depend on the shared helper being the only decision path (enforced by convention + review); (e) pattern-based redaction inherited from py-common is not exhaustive.

### NFRs

| NFR | Target |
|---|---|
| Protected-request latency | p50 < 500 ms end to end (JWT authorizer ~10–50 ms warm with cached JWKS; VP `IsAuthorized` ~20–100 ms; DSQL reads on warm connections) |
| Sign-in latency | hosted-UI PKCE flow: seconds (human-interactive, not latency-bound) |
| Showcase volumes | a handful of requests per demo and per deploy; VP at $0.000005/request → negligible; Cognito at 2 seeded MAUs (first 50 free) |
| Availability | dev best-effort, no SLA; VP outage fails the platform closed (503) by design |
| Idempotency | admin commands at-most-once per `Idempotency-Key` (shared table, principal-scoped) |
| **Idle cost** | **≈ $0.** Cognito: per-MAU (2 seeded users, free tier), no hourly charge. VP: per authorization request, no minimum, no hourly charge. DSQL: usage-based (ACU-seconds), idles near zero. DynamoDB: on-demand. Lambda/API Gateway/CloudWatch Logs: per request/GB. Secrets Manager: ~$0.40/month per secret (2–3 secrets ≈ $1.20/month — a monthly, not hourly, charge; mandated by AGENTS.md §5/§8.5). **No hourly-charged resource is introduced; no ADR needed.** |

### AWS fit

Services used: Amazon Cognito (user pools), Amazon Verified Permissions, Amazon Aurora DSQL, Amazon DynamoDB, AWS Secrets Manager, AWS Lambda, Amazon API Gateway (HTTP API), CloudWatch Logs — **all on the Free-plan supported-services list** (verified against the current list), all Regional, all VPC-free.

- Region: every resource in `us-east-2` (pinned per stack; the region-confinement aspect rejects anything else). No `us-east-1` resources (the CloudFront exception does not apply — no web stack).
- No banned services: no Lambda@Edge, StackSets, MSK, Kinesis, MQ, ElastiCache, NAT/VPC, cross-Region features.
- CLI profile `aws-toolkit`; `cdk-nag` clean; tagging (`project=galaxy`, `env=dev`, `component=<group>`) on every taggable resource; no IAM users.
- Confirmed compliant with AGENTS.md §2/§5/§7/§8.6. **No deviation requiring an ADR.**

### For detailed design

Questions the technical designer must answer (left deliberately open here):

1. **DSQL cluster creation path** (Decision 10c, Risk 1): verify CDK/CloudFormation support for Aurora DSQL in the pinned aws-cdk-lib; choose construct vs L1 vs CLI-bootstrap-then-import; connection config for `galaxy_common.db` (`GALAXY_DSQL_*` env vars) and the first real use of `galaxy_common.db.migrate`.
2. **VP construct choice**: alpha module vs L1 `CfnPolicyStore`/`CfnPolicy`; the Cedar schema text (entity types, `role` attribute shape on the principal), the exact policy texts for admin / PM / M2M, and the VP API call shape (`IsAuthorized` principal/context JSON, timeouts, retry policy that still fails closed).
3. **Gateway-response override for the TMF-shaped 401**: verify `GatewayResponse` (HTTP API) in aws-cdk-lib v2.278; if unavailable, pick the fallback and keep non-empty `code`/`reason` guaranteed.
4. **`galaxy_common.policy` helper API surface**: signature (action, resource, target customer, context), principal construction from `$context.authorizer.jwt.claims` (`sub`/`client_id`/`cognito:groups`), assignment fetch, deny/503 audit write, and the **TM-01 binding verification** — the factory's principal-claim extraction must be verified against this change's authorizer configuration (claim names, M2M `sub == client_id`) without regressing the principal prefix.
5. **Cognito CDK specifics**: user pool + PKCE client + confidential M2M client (verify the client-credentials flow property shape), groups, domain (required for the token endpoint and hosted UI), token lifetimes, and the custom-resource design for M2M client provisioning + secret storage (get-or-create, secret never in CFN state) and idempotent seeding (groups, users, customers, records, assignment; passwords → Secrets Manager).
6. **DDL** for the `identity_*` tables (DSQL limits: uuid PKs, `text`+`CHECK` enums, typed columns for every filter/sort field, `CREATE INDEX ASYNC`, one statement per migration file) and the `demo_customer_record` filtering approach (typed `customer_id` column).
7. **Contract** `contracts/openapi/identity-access.yaml`: TMF672 v5 shapes for `role`/`userRole`, Galaxy-extended resources in TMF630 style, the security scheme declaration (the standard later contracts reference), `Idempotency-Key`/`X-Correlation-Id` conventions, Redocly-clean.
8. **Health `version` opaque identifier**: deterministic scheme (truncated SHA-256 of the git SHA assumed) that stays stable across re-deploys (idempotency) and reveals no source-control detail.
9. **Demo script**: PKCE sign-in step (hosted UI — interactive vs automated), M2M token acquisition from Secrets Manager, the assignment-flip sequence, and how the fail-closed 503 scenario is demonstrated (test-only toggle).
10. **Test strategy split**: unit (fakes/moto) vs integration against the deployed pool (which sign-in scenarios are programmatic — refresh grant, unknown client — vs browser-dependent), Schemathesis against the contract, and the traceability matrix mapping all 27 spec scenarios.

## Detailed design

This section is owned by the technical designer and is buildable as written. It resolves every "For detailed design" question above (answers are cross-referenced per subsection and summarised in the table at the end). One HLD mechanism is superseded on verified evidence — the TMF-shaped 401 (see *Authentication and authorization architecture*); the HLD's Risk 3 explicitly delegated that choice to the technical designer conditional on preserving the spec's "non-empty `code`/`reason`" guarantee, and the supersession keeps that guarantee.

### Resolutions of the HLD's "For detailed design" questions

| # | Question | Resolution |
|---|---|---|
| 1 | DSQL cluster creation path | L1 `CfnCluster` from `aws-cdk-lib/aws-dsql` (stable in 2.278.0); `AWS::DSQL::Cluster` is a valid CFN resource (verified against the live CFN resource spec). **No CLI bootstrap needed.** CLI-bootstrap-then-import is retained only as a documented contingency. Connection via `GALAXY_DSQL_HOST` (the cluster `Endpoint`); first real use of `galaxy_common.db.migrate` at deploy. |
| 2 | VP construct choice | L1 `CfnPolicyStore` + `CfnPolicy` from `aws-cdk-lib/aws-verifiedpermissions` (stable; **no alpha module**). Cedar schema + policy texts below. `IsAuthorized` shape verified against the botocore model (principal/action/resource `EntityIdentifier`, `context.contextMap`, inline `entities.entityList` with attributes). |
| 3 | Gateway-response 401 override | **Superseded — infeasible.** HTTP APIs do not support custom gateway responses (verified: not in the CFN resource spec, not in the apigatewayv2 API, not in aws-cdk-lib 2.278.0, and the AWS REST-vs-HTTP comparison table lists it as HTTP-API-unsupported). Lambda authorizers can only emit `{"errorMessage":…}`. **Fallback chosen: handler-side JWT authentication** (`galaxy_common.auth` wired into `tmf_handler`), which is the only option that preserves the TMF `code`/`reason` guarantee. |
| 4 | `galaxy_common.policy` helper API surface | `galaxy_common.auth` (authenticate + `Caller` contextvar) + `galaxy_common.policy.authorize(...)` (principal from verified claims, assignments from DSQL, VP call, deny/503 audit). TM-01 binding: `resolve_principal` reads the verified-claims contextvar first; principal prefix unchanged. Full surface below. |
| 5 | Cognito CDK specifics | Restructured `aws-cdk-lib/aws-cognito` (2.278.0): `UserPool` (token lifetimes), `UserPoolClient` with `oAuth.flows.authorizationCodeGrant` / `clientCredentials` + `generateSecret`, `UserPoolGroup`, `UserPoolDomain`. M2M client provisioned by a custom resource (secret → Secrets Manager, only client id to CFN). Details below. |
| 6 | DSQL DDL | Seven `identity_*` tables, uuid PKs, `text`+`CHECK` enums, typed filter/sort columns, `CREATE INDEX ASYNC`, one statement per migration file. Full DDL below. |
| 7 | Contract | `contracts/openapi/identity-access.yaml` written and Redocly-clean; TMF672-shaped `role`/`userRole` + Galaxy extensions, `cognitoBearer` security scheme (the standard later contracts reference), `Idempotency-Key`/`X-Correlation-Id` conventions. |
| 8 | Health `version` opaque identifier | `sha256(<git describe output>).hexdigest()[:16]`, stable across re-deploys, reveals no source-control detail; literal `0.0.0-dev` when git is unavailable. |
| 9 | Demo script | `scripts/demo-identity-access.py` (Python — boto3 for Secrets Manager/Cognito, matches the service stack). Semi-interactive PKCE sign-in (hosted UI) + fully automated M2M/assignment/flip steps; fail-closed 503 shown via the test-only toggle in the test suite (and an optional manual demo step). |
| 10 | Test strategy split | Unit (fakes/moto) for handlers + helper; integration against the deployed pool for the programmatic sign-in scenarios (refresh grant, unknown client, deactivated user) and the full Act-3 flow; Schemathesis against the contract; Playwright for the hosted-UI PKCE sign-in. Traceability matrix maps **all 30 spec scenarios** (the handoff's "27" undercounts; the spec has 30 `#### Scenario:` blocks across 8 requirements). |

### Contracts

**File:** `contracts/openapi/identity-access.yaml` (OpenAPI 3.1, Redocly-clean).

- **Security scheme** `cognitoBearer` (`type: http`, `scheme: bearer`, `bearerFormat: JWT`) declared at the top level and applied via `security:`. This is the **standard security scheme** every later component contract references (e.g. `$ref: 'identity-access.yaml#/components/securitySchemes/cognitoBearer'`). It documents the `aud`-or-`client_id` audience rule and the `cognito:groups` role claim.
- **TMF672-shaped resources:** `role` (`GET`/`POST /role`, `GET`/`PATCH /role/{id}`) and `userRole` (`GET`/`POST /userRole`, `GET`/`DELETE /userRole/{id}`). *Versioning note:* TM Forum's published TMF672 v5 resource set is `permissionSet`/`permissionSpecification` (verified against the TM Forum `tmforum-apis` repo); no published TMF672 version defines a standalone `role`/`userRole` pair. Galaxy's named-role model is therefore shaped **after** TMF672 (User Roles & Permissions Management) using TMF630 conventions, and the relationship is recorded in the contract's `info.description` rather than inventing upstream fields. Base path `/tmf-api/identityAccessManagement/v1`.
- **Galaxy-extended resources** (TMF630 style): `user` (list/get + `POST /user/{id}/deactivate`), `customerAssignment` (CRUD-lite: list/create/get/delete), `auditEntry` (list/get, admin-only), `demoCustomer` (list/get), `demoCustomerRecord` (list/get, PM row-filtered).
- **TMF630 conventions on every operation:** `id`/`href`/`@type` identity; `offset`/`limit` + `X-Total-Count`/`X-Result-Count` headers; `fields=` selection; `PATCH` with `application/merge-patch+json`; the TMF `Error` schema (`code`/`reason` required); `Idempotency-Key` (required on commands); `X-Correlation-Id` on every request and response.
- **Error responses** declared per operation: `400`/`401`/`403`/`404`/`409`/`500`/`503`, all `Error`-shaped, with examples.
- **No AsyncAPI contract** — this capability emits no events (audit records instead), per the proposal's Impact. Stated explicitly here so the absence is a recorded decision, not an omission.
- `contracts/openapi/health.yaml` updated (doc-only): the `version` field now describes the opaque build identifier and the exposure note records the resolved decision (kept unauthenticated as a bounded liveness probe).

### Authentication and authorization architecture

#### The TMF-shaped 401: handler-side authentication (supersedes HLD Decision 2's mechanism)

**Verified evidence that the HLD's gateway-response override is infeasible for an HTTP API:**

1. The AWS REST-vs-HTTP-API feature comparison lists **"Custom gateway responses: REST API — Yes, HTTP API — No."**
2. `AWS::ApiGatewayV2::GatewayResponse` is **not** in the live CloudFormation resource specification (checked against the CFN resource-spec JSON; only the REST-API `AWS::ApiGateway::GatewayResponse` exists).
3. The `apigatewayv2` API surface has **no** gateway-response operations (checked against the botocore `apigatewayv2` service model — no `UpdateGatewayResponse`/`GetGatewayResponses`/`DeleteGatewayResponse`).
4. aws-cdk-lib 2.278.0 has **no** HTTP-API gateway-response construct (the deprecated `@aws-cdk/aws-apigatewayv2-alpha` does not contain one either).
5. A Lambda authorizer can only return `{"errorMessage": …}` to produce a 401 — a body with no `code`/`reason`, so it fails the spec's TMF guarantee.

The HLD's Risk 3 anticipated this ("if unavailable, the fallback is … the technical designer must pick one and keep the spec's 'non-empty code/reason' guarantee"). Neither listed fallback preserves the TMF body, so the only option that does is **handler-side JWT authentication**. This keeps the HLD's *goal* (platform-wide authentication, TMF-shaped 401) and the baseline's *observable behaviour* unchanged; only the enforcement point moves from the gateway to the handler.

**Design:**

- The `GalaxyHttpApi` authorizer seam is **left unset** for the identity API (the construct is unchanged; the seam stays reserved for a future component that does not need a TMF-shaped 401). No `HttpJwtAuthorizer` is attached, so the gateway never generates a non-TMF 401.
- A new **`galaxy_common.auth`** module validates the bearer token inside each protected handler (surface below). The `tmf_handler` factory makes authentication **required-by-default** (closes TM-02): it requires an explicit auth decision — `auth=AuthConfig(...)` for a protected handler or `exempt=True` for a deliberately public one — and **raises at handler construction** (when `tmf_handler(...)` is called, not at request time) if neither is supplied, so a handler can never silently become an anonymous endpoint. With `auth` set it authenticates after parsing the request and before the core, so a 401 log record carries the request's correlation id and the verified principal is available to the idempotency gateway.
- The `exempt=True` marker is **reserved for deliberately public handlers** and is code-reviewed at build time against §8.6 ("every API is authenticated"). The health probe is the platform's only unauthenticated endpoint and is a standalone handler that never calls `tmf_handler`, so it needs no marker; any future `tmf_handler`-based public endpoint would use `exempt=True` with review.
- Every identity-access handler is built with `tmf_handler(..., auth=AuthConfig(...))`, so the guarantee is uniform across the component; later components inherit the required-by-default wiring and cannot forget it. Existing `tmf_handler` callers (the py-common sample handler) pass an explicit decision as part of this change's build (`exempt=True` for the sample, which is a convention demo, not a protected endpoint).

**Trade-offs (flagged for the security reviewer):**

- Unauthenticated requests reach the Lambda (the handler rejects them) instead of being rejected at the gateway. Mitigated by the stage throttle (100 rps / 50 burst, already on `GalaxyHttpApi`); cost/DoS exposure is negligible at showcase volumes.
- The first request per warm environment pays a JWKS fetch (~100 ms); keys are cached thereafter and re-fetched on an unknown `kid` (handles Cognito key rotation).
- Authorization enforcement lives in application code rather than at the gateway — but every handler routes through `tmf_handler`, so there is a single, reviewed code path.

#### `galaxy_common.auth` — authentication helper (additive surface in `py-common`)

```python
@dataclass(frozen=True)
class AuthConfig:
    issuer: str                 # https://cognito-idp.<region>.amazoncognito.com/<userPoolId>
    audience: tuple[str, ...]   # allowed client ids (PKCE client + M2M client)
    jwks_url: str               # <issuer>/.well-known/jwks.json

@dataclass(frozen=True)
class Caller:
    kind: Literal["user", "client"]
    subject: str                # `sub` (user) or `client_id` (M2M; sub == client_id)
    roles: tuple[str, ...]      # `cognito:groups` (empty for M2M)
    email: str | None = None

def authenticate(event: dict, config: AuthConfig) -> Caller: ...
def current_caller() -> Caller | None: ...   # contextvar set by authenticate()
```

`authenticate(event, config)`:

1. Read `Authorization: Bearer <token>`; missing/malformed → `TmfApiError(AUTHENTICATION, reason="MissingToken")` (→ 401).
2. Verify the signature against the JWKS with **algorithm pinning** — `jwt.decode(..., algorithms=["RS256"])` is passed explicitly, never a default that admits `none`/HS256 confusion (the pool's JWKS keys are RS256-only). Uses `PyJWT` `PyJWKClient`, one cached instance per `jwks_url`; **a refetch triggered by an unknown `kid` is rate-limited to at most one per `jwks_url` per 60 s** (TM-08 — closes T-7), so random-`kid` traffic cannot amplify outbound JWKS fetches (the stage throttle already bounds the request rate). Bad signature/`kid` → 401 `reason="InvalidToken"`.
3. Verify `iss` == `config.issuer` and `exp`/`nbf`/`iat`; expired → 401 `reason="ExpiredToken"`.
4. Verify **`token_use == "access"`** — Cognito access tokens carry this claim; an ID token (same pool, same signature, carries `cognito:groups`) must be rejected so a wrong-token-type substitution fails. Missing or `!= "access"` → 401 `reason="InvalidTokenType"`.
5. Verify audience with API Gateway's semantics — check `aud` when present, else `client_id`, against `config.audience` (this is what admits M2M tokens, which carry no `aud`); mismatch → 401 `reason="InvalidAudience"`.
6. Build `Caller` with a **deterministic principal-kind rule**: `kind = "client"` **iff** `claims["sub"] == claims["client_id"]` (Cognito sets `sub == client_id` only for client-credentials tokens; a user's `sub` is a per-user UUID that never equals the app client id), otherwise `kind = "user"`. **Never key the kind on the absence of `cognito:groups`** — a user with no group memberships must remain a `User`, because a `Client` would gain the `m2mReadDemoCollection` permit and see all demo records. User → `roles` from `cognito:groups`; client → `subject = client_id` (== `sub`) and no roles. Store it in the contextvar; return it.

**Build-verification requirements (TM-01 — closes threats T-1/T-2/T-3/T-6):** the three validation details above are build-verification items — (1) the deterministic kind rule (`sub == client_id` ⇒ `Client`, else `User`; a unit test proves a group-less user is classified `User`, never `Client`), (2) `token_use == "access"` (a unit test proves an ID token is rejected), and (3) explicit `algorithms=["RS256"]` (a unit test proves an HS256/`none` token is rejected).

**Dependency:** add `pyjwt[crypto]>=2.9,<3` to `packages/py-common` (RS256 verification). No other new dependency.

#### `galaxy_common.policy` — the decision helper (HLD question 4)

```python
class PolicyClient(Protocol):
    def is_authorized(self, *, policy_store_id: str, principal: dict, action: dict,
                      resource: dict, context: dict,
                      entities: list | None) -> IsAuthorizedResult: ...

def authorize(*, action: str, resource: str, resource_id: str | None = None,
              target_customer: str | None = None, extra_context: dict | None = None,
              *, policy_store_id: str | None = None,
              vp_client: PolicyClient | None = None,
              provider: ConnectionProvider | None = None) -> None: ...
```

`authorize(...)` is the **single decision path** (components never hand-assemble Cedar requests — Decision 4's mitigation):

1. `caller = current_caller()` — must be set (the handler authenticated first); absent → contained 500 (defensive).
2. Build the principal: user → `{"entityType": "User", "entityId": caller.subject}`; M2M → `{"entityType": "Client", "entityId": caller.subject}`.
3. Build the **inline principal entity** carrying the role attribute (user only): `{"identifier": principal, "attributes": {"roles": {"set": [{"string": r} for r in caller.roles]}}}`. This realises Decision 3's "User entity with a `role` attribute from `cognito:groups`" **without any entity sync** — the entity is passed in the request, not stored.
4. Fetch the caller's assignments (user principals only): `SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s` → `assignedCustomers`. (M2M principals skip this.)
5. Build the context: `{"assignedCustomers": [...], "targetCustomer": target_customer, **(extra_context or {})}`.
6. Call VP `IsAuthorized` (`policy_store_id` from `GALAXY_VP_POLICY_STORE_ID`; boto3 `verifiedpermissions` client, lazy import, ~3 s timeout).
7. Map the decision — **fail closed**:
   - `Allowed` → return (proceed).
   - `ExplicitDeny` / `ImplicitDeny` → write an audit entry (`outcome="denied"`, actor, action, target, correlation id) in the caller's DSQL transaction context, then raise `TmfApiError(AUTHORIZATION)` (→ 403).
   - VP timeout / throttling / error → write an audit entry (`outcome="failed"`), then raise `TmfApiError(DOWNSTREAM_UNAVAILABLE)` (→ 503). **No retry** — a retry only delays the fail-closed 503; the spec requires denial whenever a decision cannot be produced.
   - **Audit-write failure (TM-05 — closes T-9):** if the deny/503 audit write itself fails (DSQL error), the failure **propagates as a contained TMF 500** — the request **stays denied** (the helper never returns "allow" on an audit failure); only the audit entry is lost in that case. The audit write is never swallowed into a silent allow.

**Retry/timeout policy:** the VP call is made once with a short timeout; any failure is a fail-closed 503. This is deliberate — retrying an unavailable policy service would convert a fast, safe denial into a slow one.

#### TM-01 binding (build-stage verification)

`galaxy_common.idempotency.resolve_principal` is updated to read the **verified-claims contextvar first**: if `galaxy_common.auth.current_caller()` is set, the principal is that caller's `subject`; otherwise it falls back to the gateway-authorizer claims path (for a future gateway-authorizer API), then `"anonymous"`. The effective-key format `{handler}#{principal}#{hash(resolved_key)}` is **unchanged**, so no py-common observable behaviour regresses (the proposal records this as an implementation verification, not a spec change). Build-stage check: two callers presenting the same `Idempotency-Key` produce different effective keys (different `subject`), and an M2M principal's `sub == client_id` is used as-is.

#### Verified Permissions policy store (HLD question 2)

**CDK:** L1 `CfnPolicyStore` + `CfnPolicy` from `aws-cdk-lib/aws-verifiedpermissions` (stable in 2.278.0 — **no alpha module**). The policy store is CDK-managed; policies are static text in the stack.

**Cedar schema** (entity types + actions):

```cedar
principal User = {
  "roles": Set of String
};

principal Client = {
};

action readDemoCollection appliesTo {
  principal: [User, Client],
  resource: [DemoCollection]
};

action readDemoRecord appliesTo {
  principal: [User, Client],
  resource: [DemoRecord]
};

action manageIdentity appliesTo {
  principal: [User],
  resource: [IdentityResource]
};

action readAudit appliesTo {
  principal: [User],
  resource: [AuditEntry]
};
```

**Cedar policies** (demo scope — Decision 5). The three role-keyed policies carry a `principal is User` guard (**ICA-08**, code review): `Client` (M2M) principals have no `roles` attribute, and an unguarded `principal.roles.contains(...)` would raise a Cedar evaluation error that maps to fail-closed 503 for every M2M decision instead of the demo's allow. The guard short-circuits the roles lookup for non-`User` principals:

```cedar
// Admin: permit everything (this is also what makes the admin APIs and the
// audit trail admin-only). ICA-08: the `principal is User` guard short-circuits
// the roles lookup for Client (M2M) principals.
@id("adminFullAccess")
permit(principal, action, resource)
when { principal is User && principal.roles.contains("admin") };

// PM: may read the demo collection (row filtering happens in the handler).
// Same ICA-08 principal-type guard as adminFullAccess.
@id("pmReadDemoCollection")
permit(principal, action == GalaxyIdentity::Action::readDemoCollection, resource)
when { principal is User && principal.roles.contains("customerProjectManager") };

// PM: may read a demo record only when its customer is assigned (context-based,
// Decision 4 — takes effect for the very next decision). Same ICA-08 guard.
@id("pmReadAssignedDemoRecord")
permit(principal, action == GalaxyIdentity::Action::readDemoRecord, resource)
when {
  principal is User
    && principal.roles.contains("customerProjectManager")
    && context.assignedCustomers.contains(context.targetCustomer)
};

// M2M client: may read the demo collection (demo-scope grant so the M2M scenario
// has a protected endpoint to call; row filtering applies to PMs only — recorded
// for the security reviewer).
@id("m2mReadDemoCollection")
permit(principal is Client, action == GalaxyIdentity::Action::readDemoCollection, resource);
```

> **Build-stage verification (Cedar syntax):** the exact action-reference form (`GalaxyIdentity::Action::readDemoCollection` — the action entity type/namespace) and the `context.assignedCustomers.contains(...)` set-membership form are verified against the current Verified Permissions / Cedar docs at build time, and a build-stage smoke test proves each decision (admin allow, PM allow on an assigned customer, PM deny on an unassigned customer, M2M allow). The **semantics are fixed by the spec**; only the syntax may need adjustment. If inline principal attributes do not resolve (see Risk), the fallback is to carry `roles` in the request context instead (`context.roles.contains("admin")`, keeping the `principal is User` guard) — a one-line change in the helper plus the policy texts.

**Collection vs item decisions:** a collection query is decided once (`readDemoCollection`) and then **filtered by the caller's assignments in the handler**; a direct item request is decided per item (`readDemoRecord`) with the item's customer id as `targetCustomer` in context. Cedar is default-deny, so any unlisted caller/action is a 403.

### Cognito resources (HLD question 5)

All in the `Galaxy-dev-Identity` stack, us-east-2, built on the restructured `aws-cdk-lib/aws-cognito` (2.278.0):

- **User pool** `galaxy-dev-users` (`UserPool`): `autoVerify: { email }` (seeded users can sign in without email verification); access-token validity 60 min, ID-token validity 60 min, refresh-token validity 30 days (the deactivation window bound — HLD Risk); standard email/name schema; MFA off and **no Advanced Security Mode** (showcase — recorded for the security reviewer; **TM-07 records the acceptance**: the public token endpoint's brute-force exposure is low with 2 seeded users on strong generated passwords, and Cognito Advanced Security Mode / compromised-credentials detection is a later hardening item if within the free tier); a reasonable password policy (seeded passwords are generated strong regardless).
- **PKCE client** `galaxy-dev-web` (`UserPoolClient`): **public** (`generateSecret: false`), `oAuth.flows.authorizationCodeGrant: true`, scopes `openid email profile`, `preventUserExistenceErrors: true`, auth flows `ALLOW_USER_SRP_AUTH` + `ALLOW_REFRESH_TOKEN_AUTH`. PKCE is inherent to the authorization-code grant for a public client (no CDK toggle — Cognito supports RFC 7636 `code_challenge`/`code_verifier`); callback URLs are set to the demo redirect (build-stage value). CFN-managed (no secret → no CFN-state concern).
- **M2M client** `galaxy-dev-m2m`: **provisioned by a custom-resource Lambda**, not CFN (HLD Decision 8). The custom resource get-or-creates the confidential client via `cognito-idp` (`ListUserPoolClients`/`DescribeUserPoolClient` → `CreateUserPoolClient` with `AllowedOAuthFlows: [CLIENT_CREDENTIALS]`, `GenerateSecret: true`), reads the `ClientSecret` from the API response (verified: `CreateUserPoolClient`/`DescribeUserPoolClient` return `UserPoolClientType.ClientSecret`), writes it **straight to Secrets Manager**, and returns **only the client id** to CloudFormation — the secret value never enters CFN stack state, outputs, logs or responses. *Teardown caveat (TM-06 — closes T-21):* the client is not CFN-managed, so `cdk destroy` leaves **both the client and its Secrets Manager secret** (valid credentials, ~$0.40/month); the teardown runbook below deletes them explicitly.
- **Groups** (`UserPoolGroup`): `admin` and `customerProjectManager` (the seeded role set; the TMF672 `role` resource maps 1:1 to these).
- **Domain** (`UserPoolDomain`): a Cognito prefix domain (hosted UI) — required for the token endpoint and the PKCE sign-in flow.
- **Seeded users:** an `admin` user and a `customerProjectManager` (PM) user, created by the seed custom resource with **generated passwords stored in Secrets Manager** and activated for direct sign-in via the Cognito admin API (exact `AdminCreateUser` → password/status activation call sequence verified at build time); their status is mirrored in DSQL. Passwords never appear in CFN state, logs or responses.

### CDK construct design

- **`Galaxy-dev-Foundation` stack** (new): the platform's first shared data infrastructure (HLD Decision 7).
  - **DSQL cluster** — L1 `CfnCluster` (`aws-cdk-lib/aws-dsql`), single-Region, `deletionProtectionEnabled: false` (dev), tagged. `AWS::DSQL::Cluster` is a valid CFN resource (verified), so **no CLI bootstrap is needed**; CFN waits for the cluster to reach `ACTIVE`. The cluster `Endpoint` (`Fn::GetAtt Endpoint`) becomes the `GALAXY_DSQL_HOST` env var on every data-accessing Lambda. *Contingency (documented, not planned):* if CFN cluster creation proves unreliable, a one-time AWS CLI bootstrap creates the cluster and CDK imports it via `CfnCluster.fromClusterName`-style L1 import — kept as a fallback only.
  - **Idempotency DynamoDB table** `galaxy-idempotency` — shared, `PAY_PER_REQUEST`, PK `id` (the principal-scoped effective key), TTL attribute `expiration` (Powertools-managed, 24 h). This is the one table py-common's `Idempotency-Key` support needs and the first change to deploy idempotent commands.
- **`Galaxy-dev-Identity` stack** (new): user pool, clients, groups, domain, VP policy store, the identity HTTP API (`GalaxyHttpApi` with the authorizer seam **unset**), the identity-access Lambdas, the M2M-provisioning custom resource, and the seed custom resource. Deploy order: Foundation → Identity (one `cdk deploy` brings up the demo-ready environment).
- **Authorizer wiring:** the seam is simply not set (see *Authentication and authorization architecture*). No stack restructuring — the baseline construct is unchanged.
- **Custom resources:** M2M provisioning (above) and seeding (below) are small Python Lambdas with least-privilege roles (Cognito + Secrets Manager scoped to the galaxy paths; DSQL for seed rows). They are idempotent (get-or-create everywhere) so re-deploys never duplicate.
- **Teardown runbook (TM-06 — closes T-21):** `cdk destroy` does **not** remove the non-CFN M2M client or its secret, and may fail on the non-empty user pool. The runbook (next to the existing user-pool caveat) adds explicit cleanup: delete the galaxy Secrets Manager secret paths (M2M secret + seeded user passwords), delete the orphaned `galaxy-dev-m2m` client via `cognito-idp`, and delete the seeded users before the user pool (or accept orphan cleanup).

### Data model (HLD question 6)

DSQL rules applied throughout: uuid PKs (`gen_random_uuid()`), `text`+`CHECK` for enums (no `CREATE TYPE`), typed columns for every filter/sort field, `CREATE INDEX ASYNC`, **one DDL statement per migration file** (DSQL rule 9 — one DDL per transaction, so a file that both creates a table and creates an index would violate it), parameterized SQL only. Tables are prefixed `identity_` (the py-common ownership convention; this reconciles the HLD's shorthand `customer_assignment`/`audit_entry` names with the required component prefix). Migrations live in `services/identity-access/migrations/NNNN_<name>.sql`, applied by `galaxy_common.db.migrate` at deploy (the first real use) and in local test setup.

**Shipped layout (12 files):** seven table files `0001`–`0007` (one `CREATE TABLE` each) and five async-index files `0008`–`0012` (one `CREATE INDEX ASYNC` each). The indexes are separate files — not inline in the table files — because each `CREATE INDEX ASYNC` is its own DDL statement/transaction; `galaxy_common.db.migrate` waits for each async index job before recording the version.

```sql
-- 0001_identity_role.sql
CREATE TABLE identity_role (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL UNIQUE,
  description text,
  is_system   boolean NOT NULL DEFAULT false,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- 0002_identity_user_role.sql
CREATE TABLE identity_user_role (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     text NOT NULL,               -- Cognito sub
  role_id     uuid NOT NULL REFERENCES identity_role(id),
  assigned_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_user_role UNIQUE (user_id, role_id)
);

-- 0003_identity_user.sql  (directory status mirror)
CREATE TABLE identity_user (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     text NOT NULL UNIQUE,        -- Cognito sub
  email       text,
  status      text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- 0004_identity_customer_assignment.sql  (the Cedar scoping source of truth)
CREATE TABLE identity_customer_assignment (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     text NOT NULL,               -- Cognito sub (the PM)
  customer_key text NOT NULL,              -- references identity_demo_customer.customer_key
  assigned_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_assignment UNIQUE (user_id, customer_key)
);

-- 0005_identity_audit_entry.sql  (append-only)
CREATE TABLE identity_audit_entry (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  actor          text NOT NULL,
  actor_kind     text NOT NULL CHECK (actor_kind IN ('user', 'client')),
  action         text NOT NULL,
  target         text NOT NULL,
  outcome        text NOT NULL CHECK (outcome IN ('success', 'denied', 'failed')),
  correlation_id text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now()
);

-- 0006_identity_demo_customer.sql
CREATE TABLE identity_demo_customer (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_key text NOT NULL UNIQUE,       -- e.g. 'customer-a'
  name         text NOT NULL
);

-- 0007_identity_demo_customer_record.sql  (the customer-scoped demo collection)
CREATE TABLE identity_demo_customer_record (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_key text NOT NULL REFERENCES identity_demo_customer(customer_key),
  title        text NOT NULL,
  payload      jsonb,                      -- opaque synthetic data (not filtered on)
  created_at   timestamptz NOT NULL DEFAULT now()
);

-- 0008_idx_identity_user_role_role.sql
CREATE INDEX ASYNC idx_identity_user_role_role ON identity_user_role (role_id);

-- 0009_idx_identity_assignment_user.sql
CREATE INDEX ASYNC idx_identity_assignment_user ON identity_customer_assignment (user_id);

-- 0010_idx_identity_audit_created.sql
CREATE INDEX ASYNC idx_identity_audit_created ON identity_audit_entry (created_at DESC);

-- 0011_idx_identity_audit_actor.sql
CREATE INDEX ASYNC idx_identity_audit_actor ON identity_audit_entry (actor);

-- 0012_idx_identity_demo_record_customer.sql
CREATE INDEX ASYNC idx_identity_demo_record_customer ON identity_demo_customer_record (customer_key);
```

- **`demo_customer_record` filtering approach:** the typed `customer_key` column is the filter key — the handler queries `WHERE customer_key = ANY(<caller's assigned customers>)` for a PM (or no filter for an admin/M2M), so the PM's collection query returns only assigned customers' items. `payload` is `jsonb` (opaque, never filtered or sorted on).
- **OCC hot spots:** none in this change. The audit table is append-only (no contended row); assignment rows are per-user (low contention); demo records are read-mostly. The shared idempotency table is keyed per principal+handler (no hot row). `galaxy_common.db.transaction()`'s jittered OCC retry (≤ 5 attempts) covers transient conflicts; exhaustion maps to a TMF 503 (py-common behaviour, unchanged).
- **Outbox rows:** none — this capability emits no events (no outbox writes). The outbox pattern arrives with `add-event-hub`.
- **DynamoDB tables:** only the shared `galaxy-idempotency` table (above). **No callback-correlation table** — this change has no async/callback flows.

### Handlers

There are **no durable executions** in this change (no orchestration, no plan coordinator — HLD: "There are no plan coordinator or plan-item durable executions in this change"). All handlers are plain event-driven Lambdas on `galaxy_common.tmf_handler`. Each is a thin parse → domain-service → map handler.

| Handler | Trigger | Input → output | Domain service | Idempotency | Events |
|---|---|---|---|---|---|
| `role` (list/create/get/patch) | HTTP API `/role…` | `RoleCreate`/`RoleUpdate` → `Role` | role service (writes `identity_role` + Cognito group; audit) | `Idempotency-Key` (shared table) | none |
| `userRole` (list/create/get/delete) | HTTP API `/userRole…` | `UserRoleCreate` → `UserRole` | role-assignment service (writes `identity_user_role` + Cognito group membership; audit) | `Idempotency-Key` | none |
| `user` (list/get/deactivate) | HTTP API `/user…` | — / deactivate → `User` | user service (`AdminDisableUser` + DSQL mirror; audit) | deactivate: `Idempotency-Key` | none |
| `customerAssignment` (list/create/get/delete) | HTTP API `/customerAssignment…` | `CustomerAssignmentCreate` → `CustomerAssignment` | assignment service (writes `identity_customer_assignment` + audit; validates customer exists) | `Idempotency-Key` | none |
| `auditEntry` (list/get) | HTTP API `/auditEntry…` | filters → `AuditEntry[]` | audit query service (admin-only via Cedar) | n/a (reads) | none |
| `demoCustomer` (list/get) | HTTP API `/demoCustomer…` | — → `DemoCustomer` | demo registry service (read) | n/a (reads) | none |
| `demoCustomerRecord` (list/get) | HTTP API `/demoCustomerRecord…` | filters → `DemoCustomerRecord[]` | demo collection service (Cedar decision + PM row filtering) | n/a (reads) | none |
| M2M provisioning custom resource | CFN Create/Update/Delete | client request → `{clientId}` | Cognito get-or-create + Secrets Manager write | get-or-create | none |
| Seed custom resource | CFN Create/Update | — → `{status}` | idempotent seed (groups, users, customers, records, assignment) | get-or-create | none |

Every protected handler is built with `tmf_handler(..., auth=AuthConfig(...))` and calls `galaxy_common.policy.authorize(...)` for its action/resource before doing work. Reads of the demo collection additionally apply PM row filtering from the caller's assignments.

**TMF merge-patch allowlist (TM-04 — closes T-14):** the `role` PATCH handler applies an explicit mutable-field allowlist — `name` (only for non-system roles) and `description` — and **never** applies `id`, `href`, `@type`, `isSystem`, `createdAt` or `updatedAt` even if present in the body (Pydantic drops extras, and the merge-patch applier whitelists keys). Build-verification item: a unit test proves a PATCH body carrying `isSystem: true` or `id` cannot alter those fields.

### Integration

**None.** No external systems are touched: no connectors, no simulators, no callbacks, no live onboarding (HLD Integration). Cognito, Verified Permissions and Secrets Manager are AWS services configured by CDK, not integrated systems. The only non-Lambda clients are the demo/smoke scripts and the hosted UI.

### MCP and agents

**None.** No MCP tools, no ADK agents, no model profiles in this change (proposal Impact). Agents' authorization consumption (acting through these same Cedar policies via AgentCore Gateway tools) comes with the agents initiative.

### UI

**None.** No Studio admin screens and no Project Portal login flow in this change (proposal Impact; they come with later initiatives). The contract and the seeded demo path are the deliverables; the UIs consume them later.

### Audit design

- **What is audited** (spec requirement): role and role-assignment changes, user deactivation, assignment changes, and **every request denied by the policy service** (deny → `outcome="denied"`; fail-closed 503 → `outcome="failed"`).
- **Where:** `identity_audit_entry` (append-only). Change entries are written **in the same DSQL transaction** as the change they record (actor, action, target, outcome, timestamp, correlation id). Deny/503 entries are written by `galaxy_common.policy.authorize` (the decision helper), so a denial is never lost even though the request is rejected; if that audit write fails, the failure propagates as a contained 500 and the request **stays denied** (TM-05) — the entry is lost only in that case.
- **Append-only by convention (TM-05 — records the T-15 limitation):** `identity_audit_entry` is append-only **by convention only** — the shared DSQL database role can write and delete it. This is acceptable for the showcase; a later hardening item restricts the audit table via a dedicated insert-only DSQL database user. No API surface updates or deletes audit entries.
- **Fields:** `actor` (principal subject), `actor_kind` (`user`/`client`), `action` (e.g. `role.create`, `userRole.create`, `user.deactivate`, `assignment.create`, `assignment.delete`, `request.denied`, `request.unavailable`), `target` (resource id or description), `outcome` (`success`/`denied`/`failed`), `correlation_id`, `created_at`. No credentials or PII beyond actor ids and correlation ids.
- **Read access:** `GET /auditEntry…` is **admin-only** — enforced by the Cedar admin policy (a non-admin gets a TMF 403 and no entries). Queryable by actor/action/outcome and a `createdFrom`/`createdTo` window, newest first.
- **Retention:** keep-all (design-stage tunable, HLD Open Questions); no TTL on the audit table.

### Seed / demo path (HLD questions 8 and 9)

**Seed (idempotent, get-or-create everywhere — re-deploys never duplicate):** the seed custom resource provisions the `admin` and `customerProjectManager` groups, an admin user and a PM user (generated passwords → Secrets Manager, status mirrored in DSQL), customers A and B (`identity_demo_customer`), demo records for both customers (`identity_demo_customer_record`), and the PM→customer-A assignment (`identity_customer_assignment`). The M2M client is provisioned by the separate M2M-provisioning custom resource.

**Health `version` opaque identifier (question 8):** `infra/lib/build-version.ts` changes from returning `git describe --always --dirty` to returning `sha256(<git describe output>).hexdigest()[:16]` — deterministic (same git SHA → same hash, so re-deploy idempotency is unaffected), stable, and revealing no source-control detail. When git is unavailable the literal `0.0.0-dev` is returned (already non-revealing). The `platform-baseline` spec still holds (it requires only a non-empty version string).

**Demo script (question 9):** `scripts/demo-identity-access.py` (Python — boto3 for Secrets Manager/Cognito, matching the service stack; the existing smoke test stays Node). It plays Act 3:

1. **PKCE sign-in as the PM** (semi-interactive — the hero moment): the script generates a `code_verifier`/`code_challenge` (S256), prints the hosted-UI authorize URL, and the operator signs in; the script exchanges the returned authorization code + `code_verifier` at the token endpoint for the PM's access/refresh tokens. (For non-interactive runs it accepts `GALAXY_DEMO_PM_TOKEN`.)
2. **PM queries the demo collection** → only customer A's records.
3. **PM requests a customer-B item** → TMF 403.
4. **Admin flips the assignment** to customer B (`POST /customerAssignment`, `Idempotency-Key`) — needs an admin token (a second hosted-UI sign-in or `GALAXY_DEMO_ADMIN_TOKEN`).
5. **PM re-queries** → now includes customer B, **without redeploy or sync** (the demo climax — the next decision reads fresh assignments from DSQL).
6. **M2M token** (client credentials; secret read from Secrets Manager at run time) → calls a protected endpoint → 200.

**Fail-closed 503 demonstration:** a test-only env toggle `GALAXY_POLICY_FORCE_FAIL` (like the baseline's `HEALTH_FORCE_FAIL`, never set by the stack) forces the VP call to fail in a controlled scenario. It is demonstrated by the **test suite** (a unit/integration test flips the toggle and asserts a TMF 503 + a `failed` audit entry); an optional manual demo step can set it on the deployed Lambda (`aws lambda update-function-configuration`) to show the 503 live, then unset it.

### Security and IAM

- **Least-privilege execution roles** (per function, `cdk-nag` clean, no IAM users):
  - *identity-access Lambdas:* VP `verifiedpermissions:IsAuthorized` on the policy store; DSQL connect + read/write on `identity_*` tables (via the DSQL IAM database user); DynamoDB idempotency read/write on `galaxy-idempotency`; Cognito admin ops (`AdminDisableUser`, group/user management) scoped to `galaxy-dev-users`; Secrets Manager read on the galaxy secret paths (demo script only, not the Lambdas).
  - *M2M-provisioning custom resource:* `cognito-idp` create/describe/list user-pool-client scoped to the pool; `secretsmanager:CreateSecret`/`PutSecretValue` on the galaxy M2M secret path.
  - *Seed custom resource:* Cognito group/user admin scoped to the pool; `secretsmanager` write on the galaxy user-password paths; DSQL write on `identity_*` tables.
- **Secrets:** M2M client secret and seeded user passwords exist **only** in Secrets Manager, written by custom resources that never return secret values to CloudFormation (stack state, outputs) — and never into logs, error bodies or responses (py-common redaction + `assert_no_secrets` apply). The spec's "client secret retrievable only from the secret store" scenario is satisfied by construction. **Build-verification item (TM-06 — closes T-17):** a test proves the M2M-provisioning and seed custom resources never log the `ClientSecret`/generated passwords returned by the Cognito APIs (their log path runs redaction + `assert_no_secrets`). **No rotation (TM-06):** the M2M secret and seeded passwords are **not rotated** in this change — recorded acceptance for the showcase; Secrets Manager rotation is a later hardening item.
- **Callback authentication:** none — this change has no callback endpoints (no async flows).
- **Authn/authz:** as per *Authentication and authorization architecture* — handler-side JWT auth (TMF 401), Cedar decisions (fail closed, TMF 403/503), PM scoping from DSQL assignments at decision time.
- **Flagged for the security reviewer:** (a) health endpoint unauthenticated (recorded decision, bounded liveness probe, opaque version); (b) **handler-side authentication** — unauthenticated requests reach the Lambda (throttle-mitigated) and enforcement lives in application code rather than at the gateway; (c) **revocation window ≤ 60 min** — existing access tokens stay valid until expiry, which covers **both** user deactivation **and role removal/demotion** (a removed admin keeps `cognito:groups: ["admin"]` on their existing token, so `adminFullAccess` still permits, for up to 60 min — TM-03); same bound and same future `origin_jti` revocation option for both; (d) M2M demo-scope grant sees all demo records; (e) context-based Cedar decisions depend on the shared helper being the only decision path (convention + review); (f) inline principal-entity attributes for Cedar (fallback to context roles if they do not resolve); (g) pattern-based redaction inherited from py-common is not exhaustive; (h) Cognito MFA off and no Advanced Security Mode for the showcase — brute-force acceptance recorded (TM-07).

### Configuration

**Environment variables (identity-access Lambdas):**

| Variable | Source | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` | Foundation stack (cluster `Endpoint`) | DSQL connection host |
| `GALAXY_DSQL_REGION` | `us-east-2` | DSQL region |
| `GALAXY_DSQL_USER` | `galaxy` | DSQL IAM database user |
| `GALAXY_VP_POLICY_STORE_ID` | Identity stack (policy store) | Cedar policy store |
| `GALAXY_AUTH_ISSUER` | Identity stack (user pool issuer) | JWT `iss` validation |
| `GALAXY_AUTH_JWKS_URL` | Derived from issuer | JWKS endpoint |
| `GALAXY_AUTH_AUDIENCE` | Identity stack (PKCE + M2M client ids) | allowed `aud`/`client_id` |
| `IDEMPOTENCY_TABLE_NAME` | Foundation stack | shared idempotency table |
| `GALAXY_POLICY_FORCE_FAIL` | **never set by the stack** | test-only fail-closed toggle |

**SSM parameters:** none required for this change (configuration is env vars from CDK; secrets are in Secrets Manager). **Feature flags:** only the test-only `GALAXY_POLICY_FORCE_FAIL` toggle (mirrors the baseline's `HEALTH_FORCE_FAIL` convention).

### Error model

TMF `Error` schema (`code`/`reason` required, non-empty; optional `message`/`status`/`referenceError`/`@type`). Status mapping (py-common `TmfErrorKind`, unchanged):

| Condition | Status | `reason` example |
|---|---|---|
| Missing/malformed token | 401 | `MissingToken` |
| Invalid/tampered token (signature, `kid`) | 401 | `InvalidToken` |
| Expired token | 401 | `ExpiredToken` |
| Wrong audience | 401 | `InvalidAudience` |
| Validation failure (missing `name`, unknown customer) | 400 | `InvalidInput` |
| Cedar explicit/implicit deny | 403 | `Forbidden` |
| Resource not found | 404 | `NotFound` |
| State conflict (duplicate role, already-disabled user) | 409 | `Conflict` |
| VP unavailable/timeout (fail closed) | 503 | `PolicyServiceUnavailable` |
| OCC exhaustion / downstream timeout | 503 | `ServiceUnavailable` |
| Unexpected failure (contained) | 500 | `InternalServerError` |

**Downstream → TMF mapping:** VP deny → 403; VP timeout/unavailable → 503 (fail closed, audited); DSQL OCC exhaustion → 503 (py-common `map_exception`); Cognito admin failures → 503 (downstream unavailable) or 409 (state conflict). No internal detail (stack traces, exception text, config values) appears in any response body.

### Test design hooks (HLD question 10)

**Split — unit vs integration:**

- **Unit (fakes/moto, no AWS):** handler logic (parse → domain → map), the `galaxy_common.auth` validator (fake JWKS, forged/expired/wrong-audience tokens), the `galaxy_common.policy.authorize` helper (fake `PolicyClient` + fake DSQL provider: allow → proceed, deny → 403 + `denied` audit, VP error → 503 + `failed` audit, fail-closed toggle), idempotency principal binding (TM-01), audit-entry writes, PM row filtering, seed/M2M custom-resource get-or-create logic.
- **Integration against the deployed pool (dev):** the **programmatic** sign-in scenarios — refresh-token grant (`POST /oauth2/token`, `grant_type=refresh_token`), unknown-client rejection, deactivated-user attempt (refresh after `AdminDisableUser`) — plus the full Act-3 flow (PM collection query, 403 on unassigned item, admin assignment flip, PM re-query, M2M client-credentials token + protected call) and the fail-closed 503 (toggle set on the deployed Lambda).
- **Browser-dependent (Playwright e2e):** the hosted-UI PKCE sign-in (the four sign-in spec scenarios' browser path) — the only part that needs a real browser.
- **Contract (Schemathesis):** against `contracts/openapi/identity-access.yaml` — validates every operation's request/response shapes, the TMF `Error` bodies, and the `Idempotency-Key`/pagination conventions.

**Simulator controls / seed data the tests need:** no simulators (no external systems). Tests need the seeded demo data (customers A/B, demo records, PM→A assignment, admin + PM users) — provided by the seed custom resource on the deployed stack, and by a local fixture (DSQL container + fake Cognito/VP) for unit/integration runs. The M2M secret and seeded passwords are read from Secrets Manager at run time (never hard-coded).

**Traceability matrix (all 30 spec scenarios across 8 requirements):**

| # | Scenario (spec) | Test |
|---|---|---|
| 1 | Successful sign-in issues tokens | Playwright hosted-UI PKCE + token-claim assertion |
| 2 | Refresh token yields a new access token | Integration (refresh grant) |
| 3 | Unregistered client is rejected | Integration (unknown client_id) |
| 4 | Deactivated user cannot sign in | Integration (refresh after disable) + demo attempt |
| 5 | Valid client credentials issue a token | Integration (M2M grant + protected call) |
| 6 | Invalid secret is rejected without leaking it | Integration (bad secret; assert no credential in body/logs) |
| 7 | Client secret retrievable only from the secret store | Inspection test (no secret in DSQL/code/config; only Secrets Manager) |
| 8 | Missing token is rejected with a TMF error | Unit + integration (no token → 401 TMF) |
| 9 | Tampered token is rejected | Unit (altered signature → 401 TMF) |
| 10 | Expired token is rejected | Unit + integration (expired → 401 TMF) |
| 11 | Health probe stays reachable without a token | Existing smoke test + opaque-version assertion |
| 12 | Allowed decision proceeds | Unit (fake VP allow) + integration |
| 13 | Denied decision yields a TMF 403 | Unit (fake VP deny) + integration (PM unassigned item) |
| 14 | Policy-service timeout fails closed with a TMF 503 | Unit (toggle) + integration (toggle on deployed Lambda) |
| 15 | PM collection query returns only assigned customers | Unit (row filtering) + integration |
| 16 | PM direct request for an unassigned customer is forbidden | Unit + integration (403, no item data) |
| 17 | Admin sees all customers | Integration (admin collection query) |
| 18 | Admin creates a role | Integration (201 + Location + TMF body) |
| 19 | Role assignment takes effect for later decisions | Integration (assign admin → fresh token → admin call authorized) |
| 20 | Non-admin cannot manage roles | Integration (403, no role created) |
| 21 | Invalid role payload is rejected | Unit + integration (400, no role created) |
| 22 | Duplicate role creation is idempotent | Unit + integration (same key → same result, one role) |
| 23 | Assignment grants access | Integration (assign B → PM query includes B) |
| 24 | Unassignment revokes access | Integration (unassign A → PM request 403) |
| 25 | Duplicate assignment submission is idempotent | Unit + integration (same key → one record) |
| 26 | Assignment to an unknown customer is rejected | Unit + integration (400, no assignment) |
| 27 | Non-admin cannot change assignments | Integration (403, no change) |
| 28 | Assignment change produces an audit entry | Integration (admin queries audit → entry present) |
| 29 | Denied request produces an audit entry | Unit + integration (denied → audit entry) |
| 30 | Non-admin cannot read the audit trail | Integration (403, no entries) |

> Note: the handoff cited "27 scenarios"; the spec contains **30** `#### Scenario:` blocks (4+3+4+3+3+5+5+3 across 8 requirements). The matrix above maps all of them.