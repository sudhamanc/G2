# Design

> **Ownership (FAST-TRACK combined pass):** the usual solution-architect (HLD) /
> technical-designer (LLD) split is collapsed for this change. Everything up to
> (but not including) `## Detailed design` is the **high-level design**;
> `## Detailed design` and everything after it is the **detailed design**. Both
> were produced in one pass by the **technical-designer** per the factory's
> fast-track decision (factory log §1). The BYO-model architecture itself is
> already decided in AGENTS.md §2.5 — this design references it and adds only
> the model-registry-specific decisions.

## Context

See `proposal.md` for motivation. What shapes the approach:

- **AGENTS.md §2.5 (decided):** agents reference a **model profile name**
  (`reasoning`, `fast`, …), never a provider or model id. Profiles live in
  `model-registry`; each holds provider, base URL, model id, auth type, secret
  ARN, timeouts and fallback, and is resolved at runtime through ADK's LiteLLM
  wrapper. **API keys live only in AWS Secrets Manager.**
- **Internal capability (AGENTS.md §2.1):** `model-registry` owns **no TMF Open
  API number**; its API still follows TMF630 conventions in full (§8.1).
- **Delivered foundations consumed as-is:** `identity-access` (Cognito JWT,
  Verified Permissions/Cedar with the `adminFullAccess` blanket, the audit
  pattern), `event-hub` (the `galaxy-events` bus, the hub publish boundary, the
  component-prefixed outbox + sweeper registry), `galaxy_common` (DSQL access +
  OCC retry, the transactional outbox + `HubPublisher`, the fail-closed policy
  helper, the TMF error model, secret-hygiene redaction). This change adds **no**
  platform machinery.
- **Downstream consumers:** the agent runtime (roadmap change 8) calls the
  resolution operation; the Studio model-registry admin screen (roadmap change
  15) and the model-registry agent (roadmap change 12) build on this API. This
  change must land **before** change 8.

## Goals / Non-Goals

**Goals**

- Admin-managed **model profiles** (named records) with the full runtime field
  set, validation, unique names, activate/deactivate, and delete-with-reference
  protection.
- **Resolution** of a profile **name** to its runtime configuration for
  authenticated callers, with distinguishable unknown / deactivated /
  dangling-secret failures and **no** credential value ever returned.
- **Credentials only as secret references** (Secrets Manager ARN/name), with
  rotation as a reference update and a hard never-a-value guarantee across
  records, responses, logs, errors and audit.
- **Agent-to-profile bindings** as registry records, unique per agent, validated
  against existing profiles, rebindable at runtime with no deploy.
- **Cycle-safe fallbacks** (a declaration that would create a cycle is rejected
  at validation) with the fallback name carried through resolution so the runtime
  can observe fallback usage.
- **Connectivity testing** — a minimal, bounded, admin-gated provider-side call
  through the referenced secret, reporting healthy/unhealthy with a reason.
- **Hub events** for every profile and binding mutation (transactional outbox)
  and an **audited** mutation trail readable by admins only.

**Non-Goals** (from `proposal.md` › Out of scope)

- The agent runtime, LiteLLM wrapper integration and MCP/AgentCore Gateway
  exposure (change 8, `ai-agents`).
- The Studio model-registry admin UI (change 15).
- The model-registry agent and its MCP tools (change 12).
- Creating, storing or rotating the secret **values** themselves (operators do
  that in the secret store; the registry only references them).
- Per-user / per-tenant model routing, quota metering, cost attribution.
- Token-budget enforcement and prompt-level redaction (agent-side, `ai-agents`).

## Decisions

The BYO-model architecture is fixed by AGENTS.md §2.5. These are the
model-registry-specific decisions this change makes. Each is stated with the
alternative rejected.

- **D1 — Internal capability, TMF630-styled, no TMF number.** The API is
  `/tmf-api/modelRegistryManagement/v1` with `modelProfile`,
  `agentModelBinding`, `registryAuditEntry` resources and a name-keyed
  `modelProfileResolution` operation. *Rejected:* inventing a TMF number (none
  fits — AGENTS.md §2.1 marks it internal); a non-TMF REST style (breaks the
  §8.1 contract-first + generated-client convention every other component
  follows).

- **D2 — Resolution is a dedicated, name-keyed read operation**
  (`GET /modelProfileResolution/{name}`), separate from the admin profile read
  (`GET /modelProfile/{id}`). Resolution enforces the runtime contract: active
  state, a live secret reference, and the three distinguishable failure modes
  (`404 ProfileNotFound`, `409 ProfileDeactivated`, `409 SecretReferenceMissing`);
  it never returns a credential and never mutates. *Rejected:* resolving by id
  (agents and bindings know the **name**, not the uuid); folding resolution into
  `GET /modelProfile/{id}` (the admin read must not enforce runtime failure
  modes, and the two have different authorization and failure semantics).

- **D3 — Credentials only as secret references; the registry never stores,
  echoes or logs a value.** A profile stores a Secrets Manager secret ARN or
  name. Rotation is a `secretReference` update. The registry validates only that
  the reference **exists and is readable** (`DescribeSecret`), never its value.
  The credential **value** is fetched only by the agent runtime at run time (and,
  bounded, by the connectivity test — D7). `galaxy_common.secrets`
  (`RedactionFilter`, `assert_no_secrets`) guards every log line and outbox
  payload. *Rejected:* storing the value (violates §2.5/§8.5); accepting a value
  through any operation (the spec forbids it — a submission carrying a raw value
  is a `400` and the value is never stored or echoed).

- **D4 — Idempotency by natural-key uniqueness, not a Powertools DynamoDB
  table.** `model_registry_profile.name` and `model_registry_binding.agent` are
  unique; a duplicate create is a `409` naming the existing record, never a
  second record. The `Idempotency-Key` header is still required on every
  state-changing command (TMF630 convention, consistent with every Galaxy
  contract) and is used for request tracing; the unique constraint is the
  functional no-duplicate guarantee. *Rejected:* a Powertools DynamoDB
  idempotency table (the proposal's Data section lists DSQL + outbox tables only;
  the natural key already gives the guarantee, and a duplicate is a meaningful
  `409`, not a silent replay).

- **D5 — Bindings map agent name → profile name; the agent is the unique key.**
  `agentModelBinding` is unique per agent; rebind is a merge-patch of
  `profileName` (the `agent` is immutable). The agent runtime resolves an
  agent's effective configuration by reading its binding, then resolving the
  profile name (D2). *Rejected:* storing the profile id in the binding (agents
  and Studio reason in **names**; a name is stable because profile names are
  immutable — D8); a separate "resolve agent" endpoint (the composition is a
  runtime concern; the registry exposes the two records, not a derived view).

- **D6 — Fallbacks are cycle-safe by validation, and the registry carries the
  fallback *name*; the runtime carries the fallback *usage*.** On create/patch,
  the handler walks the `fallbackProfileName` chain and rejects a declaration
  that would create a cycle (directly or transitively) with a `400` reporting the
  cycle (e.g. `fast → reasoning → fast`). Resolution returns the fallback name;
  the agent runtime (change 8) performs the retry and emits the fallback-usage
  log + metric. *Rejected:* runtime-only cycle detection (a cycle would loop at
  run time); the registry counting fallback usage (the registry makes no model
  calls — usage is observed where the call is made).

- **D7 — Connectivity testing is a bounded, admin-gated, side-effect-free probe
  that the registry performs.** `POST /modelProfile/{id}/test` fetches the
  referenced secret (in memory, never logged), makes one minimal authenticated
  provider-side call to the profile's `baseUrl` under a small timeout, and reports
  `healthy`/`unhealthy` + reason. It never changes the profile, never sends
  customer data, never echoes the credential, and is subject to an **SSRF guard**
  (D12). *Rejected:* an unauthenticated reachability-only check (would not
  validate the credential the spec says the test uses); delegating the test to the
  runtime (it is an admin pre-bind operation).

- **D8 — Profile `name` and `state` are immutable through PATCH.** State changes
  go through the dedicated `activate` / `deactivate` actions (a distinct, audited,
  evented transition); `name` is the stable key agents and bindings reference.
  *Rejected:* a patchable `state` (loses the distinct activation-change audit/event
  semantics); a patchable `name` (would orphan bindings and fallback references —
  renaming a referenced profile is already impossible because delete is refused
  while referenced).

- **D9 — Events use the internal event-name convention through the transactional
  outbox.** `galaxy.model-registry.ModelProfileStateChangeEvent` (profile
  create/update/activation-change/delete) and
  `galaxy.model-registry.AgentModelBindingChangeEvent` (binding create/rebind/
  removal), written to `model_registry_outbox` in the same DSQL transaction as the
  mutation and published through the hub boundary with the component's dedicated
  M2M client bound to `sourceComponent == "model-registry"`. Non-order events —
  no `orderid` extension. *Rejected:* TMF event names (none exist for model
  profiles); publishing outside the transaction (loses the exactly-once-per-
  committed-change guarantee).

- **D10 — Audit is a component-owned, admin-readable trail written in the same
  transaction.** `model_registry_audit` records actor, actor kind, action, target,
  changed fields (old/new, stringified) and correlation id — never a credential
  value (a `secretReference` change records the old/new **reference
  identifiers**). *Rejected:* reusing `identity-access`'s central audit (the trail
  is model-registry-specific and carries changed-field detail the central trail
  does not); omitting the audit read API (the spec requires an admin-readable
  trail with a `403` for non-admins).

- **D11 — Authorization: admin-only mutations and the test; reads and resolution
  for any authenticated caller.** Cedar actions `manageModelProfile`,
  `manageAgentModelBinding`, `testModelProfile`, `readModelRegistryAudit` are
  admin-only (covered by the delivered `adminFullAccess` blanket for admin
  users); `readModelRegistry` (profile/binding reads + resolution) is permitted
  to any authenticated `User` or `Client` (agents resolve through the runtime's
  service identity). Decisions fail closed (the delivered policy helper). *Flagged
  for the security reviewer:* the any-authenticated read/resolution grant is what
  the spec requires ("reads and resolution MUST be available to authenticated
  callers"); if the reviewer prefers, resolution can be narrowed to the runtime's
  client — recorded here so the choice is visible, not silent.

- **D12 — The connectivity test's outbound call is SSRF-guarded.** The provider
  `baseUrl` is admin-supplied; the test resolves it and rejects private,
  link-local, loopback, metadata (`169.254.x`) and other reserved ranges before
  connecting, reusing the integration hub's pinned-client guard pattern. *Rejected:*
  calling the `baseUrl` unguarded (a compromised or mistaken admin input could
  reach the instance metadata service).

- **No new ADR.** The change introduces no architecture decision that contradicts
  or extends AGENTS.md §2/§5; the BYO-model architecture is already decided
  (§2.5). The decisions above are component-level refinements within that
  architecture, so no ADR is required (§3.1: an ADR is needed only for an
  architecture change).

## Risks / Trade-offs

- **R1 — Resolution makes a Secrets Manager `DescribeSecret` call** to detect a
  dangling reference (D3). This adds a bounded downstream dependency and latency
  to resolution. *Mitigation:* the agent runtime caches the resolved
  configuration (and the secret) in memory with a TTL, so resolution is called on
  cache misses, not per model call; `DescribeSecret` is fast and cheap. *Trade-off
  accepted:* accuracy (catches out-of-band secret deletion) over a cached
  existence check.
- **R2 — The connectivity test fetches the credential value** (in memory, bounded,
  never logged) to make an authenticated probe (D7). This is the one place the
  registry touches a value. *Mitigation:* `galaxy_common.secrets` redaction +
  `assert_no_secrets`; the value never enters a log, error, response or step
  result; the IAM `GetSecretValue` grant is scoped to the platform model-secret
  prefix. *Flagged for the security reviewer.*
- **R3 — The any-authenticated read/resolution grant** (D11) exposes internal
  model configuration (provider, `baseUrl`, model id, secret-reference ARN) to any
  authenticated principal. *Mitigation:* these are internal configuration
  identifiers, not customer PII or credentials; the spec mandates the grant.
  *Flagged for the security reviewer* (narrowing option recorded).
- **R4 — The connectivity test needs a controllable provider endpoint** for tests
  and the demo, but the proposal says "Simulators: none." *Resolution:* the test
  hook (§13) provides a mock provider endpoint (a test fixture / demo stub); no
  dedicated simulator **component** is added. Recorded so the test-engineer is not
  surprised; not a blocker.
- **R5 — Fallback-usage observability spans two changes.** This change returns the
  fallback name (resolution); the log + metric on actual fallback use is emitted by
  the runtime (change 8). *Mitigation:* the traceability matrix maps the scenario
  to both the resolution contract (this change) and the runtime behavior (change
  8); recorded here so the gap is deliberate, not an omission.

## Migration Plan

1. **Migrations** (`services/model-registry/migrations/` + `outbox/`): create
   `model_registry_profile`, `model_registry_binding`, `model_registry_audit` and
   the `model_registry_outbox` table (derived from `galaxy_common` `OUTBOX_DDL`),
   plus the async indexes — one DDL statement per file (DSQL rule 9). Applied by
   the stack's migration custom resource **before** the API is wired (the
   identity-access / party-account pattern).
2. **ComponentIdentities:** register the `model-registry` publisher M2M client
   (`galaxy-dev-model-registry-m2m`); its secret is written to
   `galaxy/dev/model-registry/m2m-client-secret`. Its client id joins
   `GALAXY_AUTH_AUDIENCE` automatically (ADR-0004).
3. **Cedar:** add the `readModelRegistry` permit (any authenticated principal) and
   the `model-registry` publish binding (`sourceComponent == "model-registry"`) to
   the delivered policy store; admin mutations ride the delivered
   `adminFullAccess` blanket.
4. **Event-hub sweeper registry:** append `model_registry_outbox` to
   `GALAXY_OUTBOX_TABLES` (additive; nothing else in EventHub changes).
5. **Deploy** `Galaxy-dev-ModelRegistry` (migration custom resource → API
   function), then smoke: health `200`, three TMF `401` probes (no token), an
   admin create → resolve → bind → rebind → test → deactivate round-trip, and a
   hub listener receiving the `ModelProfileStateChangeEvent` /
   `AgentModelBindingChangeEvent` legs.
6. **Rollback:** the stack is additive (new tables, new function, additive Cedar
   and sweeper-registry entries); removing the stack leaves the delivered
   components untouched.

## Open Questions

None blocking. The two security-relevant choices (R2 the test fetches the value;
R3 the any-authenticated read/resolution grant) are flagged for the security
reviewer with the alternatives recorded, per the "raise, don't work around" rule.

---

## High-level design

### Component view

```text
            admin (Studio, change 15)          agent runtime (change 8)
                   │  Cognito JWT (user)              │  Cognito JWT (client)
                   ▼                                  ▼
        ┌───────────────────────────────────────────────────────┐
        │  API Gateway HTTP API  /tmf-api/modelRegistryManagement/v1 │
        │        (Cognito JWT authorizer, fail-closed)         │
        └───────────────────────────┬───────────────────────────┘
                                     ▼
                    ┌────────────────────────────────┐
                    │  Galaxy-dev-ModelRegistry stack │
                    │  ┌──────────────────────────┐  │
                    │  │ ModelRegistryApiFunction │  │  profiles / bindings /
                    │  │  (router → domain)       │──│─ resolution / test / audit
                    │  └────┬──────────┬─────────┘  │
                    └───────┼──────────┼────────────┘
        Verified Permissions│          │Secrets Manager
        (Cedar, fail closed)│          │ (DescribeSecret at resolution;
                            ▼          │  GetSecretValue for the test only)
                   ┌────────────────┐  ▼
                   │ Aurora DSQL    │  ┌──────────────────────────┐
                   │ model_registry_│  │ provider baseUrl (HTTPS, │
                   │ profile/binding│  │  SSRF-guarded, bounded)  │
                   │ /audit/outbox  │  └──────────────────────────┘
                   └───────┬────────┘
                           │ same-transaction outbox → HubPublisher
                           ▼
              ┌─────────────────────────────┐
              │ event-hub: galaxy-events bus │──► listeners (runtime cache,
              │  (M2M: model-registry)       │    Studio, change 15)
              └─────────────────────────────┘
```

### Responsibilities (internal capability, no TMF API)

`model-registry` owns exactly four things, and nothing else:

1. **Profile records** — the named, validated runtime model configuration
   (provider, base URL, model id, auth type, secret reference, timeouts, max
   tokens, fallback name, state).
2. **Resolution** — name → runtime configuration for authenticated callers, with
   the three distinguishable failure modes and no credential value.
3. **Bindings** — agent name → profile name, rebindable at runtime with no deploy.
4. **The mutation trail** — hub events (outbox) + the admin-readable audit.

It does **not** make model calls (except the bounded connectivity probe), does
**not** store or fetch credentials for resolution (only the reference), and does
**not** own the secret values.

### Key flows

- **Create profile:** admin `POST /modelProfile` → authorize
  (`manageModelProfile`) → validate (field rules, fallback existence + acyclicity,
  secret-reference shape) → `INSERT` profile + `INSERT` audit + `INSERT` outbox
  row in **one** DSQL transaction → commit → publish the outbox row → `201`.
  A duplicate `name` is a `409` naming the existing profile.
- **Resolve:** caller `GET /modelProfileResolution/{name}` → authorize
  (`readModelRegistry`) → look up by name → if missing `404 ProfileNotFound`; if
  `inactive` `409 ProfileDeactivated`; `DescribeSecret(secretReference)` → if
  missing `409 SecretReferenceMissing`; else return the runtime configuration
  (no credential). Read-only; no model call.
- **Rebind:** admin `PATCH /agentModelBinding/{id}` → authorize
  (`manageAgentModelBinding`) → validate the new profile exists → `UPDATE`
  binding + audit + outbox in one transaction → commit → publish → `200`. The
  runtime's next resolution of the agent's effective configuration returns the new
  profile — no deploy.
- **Deactivate:** admin `POST /modelProfile/{id}/deactivate` → authorize →
  `UPDATE` state + audit + outbox → commit → publish → `200`. The profile is then
  not resolvable (`409 ProfileDeactivated`).
- **Connectivity test:** admin `POST /modelProfile/{id}/test` → authorize
  (`testModelProfile`) → `DescribeSecret` + `GetSecretValue` (in memory) → SSRF
  guard the `baseUrl` → one bounded authenticated provider call → `healthy` /
  `unhealthy` + reason. The profile is unchanged.
- **Delete profile:** admin `DELETE /modelProfile/{id}` → authorize → if a binding
  or another profile's fallback references it, `409` naming the referencing
  records; else delete + audit + outbox → commit → publish → `204`.

### Events

Two internal event types (D9), both non-order (no `orderid`), through the
transactional outbox:

| Event | Emitted on | subject | body carries |
|---|---|---|---|
| `galaxy.model-registry.ModelProfileStateChangeEvent` | profile create / update / activate / deactivate / delete | profile id | profile id, name, new state, `changeType`, actor |
| `galaxy.model-registry.AgentModelBindingChangeEvent` | binding create / rebind / remove | binding id | binding id, agent, previous + new profile name, `changeType`, actor |

Contract: `contracts/asyncapi/model-registry.yaml` (references the platform
envelope in `contracts/asyncapi/event-hub.yaml`; adds only the `data.event`
bodies). Neither event ever contains a credential value.

### Data ownership

`model-registry` owns its four DSQL tables (profile, binding, audit, outbox). It
reads **no** other component's tables. It writes **no** other component's tables.
The secret **values** are owned by the platform secret store (Secrets Manager),
not by Galaxy.

### Integration

`model-registry` integrates with **two** things, neither through the
integration-hub connector framework:

- **Secrets Manager** — `DescribeSecret` (existence at resolution) and, for the
  connectivity test only, `GetSecretValue` (bounded, in memory, never logged).
- **Provider endpoints** — the connectivity test's single bounded HTTPS call to
  the profile's `baseUrl` (SSRF-guarded, D12).

There is **no** integration-hub connector, **no** JSONata mapping and **no**
simulator component for this change (the proposal's "Simulators: none"); the
test/demo provider endpoint is a mock fixture (§13, R4).

### Agents and MCP (seam)

No MCP tools or agents are exposed in this change. Seams for downstream changes:

- **Change 8 (agent runtime):** consumes `resolveModelProfile` (and the binding
  read) to feed ADK's LiteLLM wrapper; fetches the credential from Secrets
  Manager via the returned `secretReference`; emits the fallback-usage log +
  metric (D6/R5).
- **Change 12 (model-registry agent):** will expose the admin operations
  (`createModelProfile`, `patchModelProfile`, `resolveModelProfile`,
  `testModelProfile`, binding operations) as AgentCore Gateway MCP tools. The
  side-effecting ones (create/patch/delete/activate/deactivate/test/bind/rebind)
  require an explicit confirmation turn and a Verified Permissions check for the
  user, per AGENTS.md §2.5. Tool descriptions are written for an LLM reader in
  the OpenAPI `summary`/`description` (already done).

### Security

- **Authentication:** every operation requires a Cognito JWT (user PKCE or M2M
  client credentials); missing/expired/tampered → TMF `401`.
- **Authorization:** Verified Permissions/Cedar, fail closed (D11). Admin-only:
  profile + binding mutations, the connectivity test, the audit trail. Any
  authenticated caller: profile/binding reads + resolution.
- **Secrets:** credential values never enter a record, response, log, error or
  audit entry (D3); `galaxy_common.secrets` guards every log line and outbox
  payload (`assert_no_secrets` is fail-closed). The one value-touching path is the
  connectivity test (D7/R2), bounded and in-memory.
- **SSRF:** the connectivity test's outbound call is guarded against private /
  link-local / metadata ranges (D12).
- **Input validation:** closed command payloads (`additionalProperties: false`);
  a credential **value** submitted in place of a secret reference is a `400` and
  is never stored or echoed.

### NFRs

- **Latency:** resolution is a single-row read + one `DescribeSecret`; the runtime
  caches the result. Mutations are single-transaction writes. The connectivity
  test is bounded by a small timeout (one attempt).
- **Scale:** profiles and bindings are a small, admin-managed set (tens); reads
  are cache-friendly. No hot-row contention (mutations are low-frequency admin
  operations; resolution is read-only).
- **Availability:** the policy service fails closed (`503`); Secrets Manager
  unavailability at resolution surfaces as a contained error (no model call).
- **Cost:** scale-to-zero Lambda, DSQL scale-to-zero, no always-on compute, no
  VPC.

### AWS fit

API Gateway HTTP API + Lambda (Cognito JWT authorizer), Aurora DSQL (IAM auth, no
VPC), Secrets Manager, Verified Permissions/Cedar, EventBridge custom bus + the
delivered outbox sweeper, CloudWatch/X-Ray/Powertools. Everything works without a
VPC; region `us-east-2`; tagged `project=galaxy`, `env=<env>`,
`component=model-registry`; `cdk-nag` clean.

---

## Detailed design

### 1. Contracts

**Added:**

- `contracts/openapi/model-registry.yaml` (OpenAPI 3.1, TMF630-styled, no TMF
  number — D1). Operations:

  | Operation | Method + path | Auth | Notes |
  |---|---|---|---|
  | `listModelProfile` | `GET /modelProfile` | any authenticated | paging, `fields=`, filter `state`/`provider` |
  | `createModelProfile` | `POST /modelProfile` | admin | `Idempotency-Key`; duplicate name → `409` |
  | `getModelProfile` | `GET /modelProfile/{id}` | any authenticated | `fields=` |
  | `patchModelProfile` | `PATCH /modelProfile/{id}` | admin | merge-patch; `name`/`state` immutable |
  | `deleteModelProfile` | `DELETE /modelProfile/{id}` | admin | referenced → `409` |
  | `activateModelProfile` | `POST /modelProfile/{id}/activate` | admin | already-active → `409` |
  | `deactivateModelProfile` | `POST /modelProfile/{id}/deactivate` | admin | already-inactive → `409` |
  | `testModelProfile` | `POST /modelProfile/{id}/test` | admin | bounded probe; no `Idempotency-Key` (side-effect-free) |
  | `resolveModelProfile` | `GET /modelProfileResolution/{name}` | any authenticated | `404`/`409` distinguishable failures |
  | `listAgentModelBinding` | `GET /agentModelBinding` | any authenticated | filter `agent` |
  | `createAgentModelBinding` | `POST /agentModelBinding` | admin | profile must exist; duplicate agent → `409` |
  | `getAgentModelBinding` | `GET /agentModelBinding/{id}` | any authenticated | |
  | `patchAgentModelBinding` | `PATCH /agentModelBinding/{id}` | admin | rebind (`profileName`) |
  | `deleteAgentModelBinding` | `DELETE /agentModelBinding/{id}` | admin | |
  | `listRegistryAuditEntry` | `GET /registryAuditEntry` | admin | filter `targetType`/`targetId`/`action` |
  | `getRegistryAuditEntry` | `GET /registryAuditEntry/{id}` | admin | |

  Every operation declares `X-Correlation-Id` (request + response); every
  state-changing command declares `Idempotency-Key`; collections page with
  `offset`/`limit` + `X-Total-Count`/`X-Result-Count`; errors use the TMF `Error`
  schema. Lint: `npx --yes @redocly/cli lint` — **clean (0 errors, 0 warnings)**.

- `contracts/asyncapi/model-registry.yaml` (AsyncAPI 3.0). Two channels / two
  events (D9), referencing the platform envelope
  (`./event-hub.yaml#/components/schemas/TmfEventPayload`) and adding only the
  `data.event` bodies (`ModelProfileStateChangeEventBody`,
  `AgentModelBindingChangeEventBody`). Lint: **clean**.

**Versioning:** `info.version: 1.0.0`; base path `/v1`. Additive changes (new
optional fields, new operations) keep the major version; a breaking change bumps
the major and the base path (`/v2`), per the convention every Galaxy contract
follows. The `authType` enum is deliberately closed (`apiKey`,
`oauth2ClientCredentials`); adding an auth type (e.g. an auth-free `none` for
local endpoints) is a **contract change** (minor version + handler change), not a
silent addition — recorded so the choice is visible (the spec's scenarios all
assume a secret reference).

### 2. Data model

Aurora DSQL, component-prefixed tables, UUID primary keys, typed columns for
everything filtered or sorted, `jsonb` only for the opaque audit changed-fields
payload (never indexed), `text` + `CHECK` for enums (no `CREATE TYPE`),
`CREATE INDEX ASYNC` for secondary indexes, one DDL statement per migration file.

**`model_registry_profile`** (migration `0001`):

```sql
CREATE TABLE model_registry_profile (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name                  text NOT NULL,
  provider              text NOT NULL,
  base_url              text NOT NULL,
  model_id              text NOT NULL,
  auth_type             text NOT NULL,
  secret_reference      text NOT NULL,
  timeout_seconds       integer NOT NULL,
  max_tokens            integer NOT NULL,
  fallback_profile_name text,
  state                 text NOT NULL DEFAULT 'active',
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_model_registry_profile_name UNIQUE (name),
  CONSTRAINT ck_model_registry_profile_auth CHECK (auth_type IN ('apiKey', 'oauth2ClientCredentials')),
  CONSTRAINT ck_model_registry_profile_state CHECK (state IN ('active', 'inactive')),
  CONSTRAINT ck_model_registry_profile_timeout CHECK (timeout_seconds > 0),
  CONSTRAINT ck_model_registry_profile_tokens CHECK (max_tokens > 0)
);
```

- `name` is the natural key (unique — D4) and the resolution key.
- `secret_reference` is `NOT NULL` (D1/§1: every profile carries a secret
  reference; no auth-free type in this change).
- `fallback_profile_name` references `model_registry_profile.name` (self-reference,
  validated in the application — D6; no DB foreign key, so the `409`/`400` can name
  the referencing records and the cycle check is explicit).
- Filtered/sorted columns are typed: `state`, `provider` (list filters), `name`
  (resolution + unique). `created_at`/`updated_at` are timestamps.

**`model_registry_binding`** (migration `0002`):

```sql
CREATE TABLE model_registry_binding (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  agent        text NOT NULL,
  profile_name text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_model_registry_binding_agent UNIQUE (agent)
);
```

- `agent` is the unique natural key (D4/D5). `profile_name` references
  `model_registry_profile.name` (validated in the application — D5).

**`model_registry_audit`** (migration `0003`):

```sql
CREATE TABLE model_registry_audit (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  actor          text NOT NULL,
  actor_kind     text NOT NULL,
  action         text NOT NULL,
  target_type    text NOT NULL,
  target_id      text NOT NULL,
  target_name    text,
  changed_fields jsonb,
  correlation_id text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_model_registry_audit_actor_kind CHECK (actor_kind IN ('user', 'client')),
  CONSTRAINT ck_model_registry_audit_target_type CHECK (target_type IN ('modelProfile', 'agentModelBinding'))
);
```

- `changed_fields` is `jsonb` (`[{field, oldValue, newValue}]`) — **opaque, never
  indexed** (DSQL rule 5); it is not filtered or sorted on. Every filtered/sorted
  field (`created_at`, `target_type`, `target_id`, `action`) is a typed column.
- Written in the same transaction as the mutation (D10); never contains a
  credential value.

**Async indexes** (migrations `0004`+ , one statement each, `CREATE INDEX ASYNC`):

```sql
CREATE INDEX ASYNC model_registry_profile_state_idx ON model_registry_profile (state);
CREATE INDEX ASYNC model_registry_profile_provider_idx ON model_registry_profile (provider);
CREATE INDEX ASYNC model_registry_binding_profile_name_idx ON model_registry_binding (profile_name);
CREATE INDEX ASYNC model_registry_audit_created_at_idx ON model_registry_audit (created_at);
CREATE INDEX ASYNC model_registry_audit_target_idx ON model_registry_audit (target_type, target_id);
```

(`model_registry_profile.name` and `model_registry_binding.agent` are already
covered by their unique constraints.)

**Outbox** (`services/model-registry/outbox/0001_model_registry_outbox.sql`,
derived statement-for-statement from `galaxy_common.events.OUTBOX_DDL`, table
renamed `outbox` → `model_registry_outbox`; a unit test proves the parity):

```sql
CREATE TABLE IF NOT EXISTS model_registry_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
-- + CREATE INDEX ASYNC model_registry_outbox_published_at_idx ON model_registry_outbox (published_at);
```

Written by `galaxy_common.events.OutboxWriter(table="model_registry_outbox")`
**inside the mutation's transaction**; `assert_no_secrets` guards the full envelope
before the row is written. The event-hub sweeper republishes anything unpublished
past 60 s once `model_registry_outbox` joins `GALAXY_OUTBOX_TABLES` (Migration
Plan §4).

**DynamoDB tables: none.** Idempotency is the DSQL unique constraint (D4 — no
Powertools DynamoDB idempotency table); there are no durable callbacks, so there
is no callback-correlation table. This matches the proposal's Data section (DSQL +
outbox only).

**OCC hot spots and retry strategy.** Resolution is **read-only** (no OCC
conflict). Mutations are low-frequency admin writes; the only contention point is
the unique constraint on a duplicate `name`/`agent`, which surfaces as a
`UniqueViolation` (SQLSTATE `23505`) that **aborts the transaction** — the handler
maps it to a `409` naming the existing record (it is **not** retried; a retry would
hit the same violation). Serialization conflicts (`40001` / `OC000`) are retried by
`galaxy_common.db.transaction()` with jittered backoff (≤ 5 attempts). The audit +
outbox rows are written in the same transaction as the mutation, so an aborted
attempt never double-publishes (the rows roll back with it).

### 3. Profile resolution (runtime configuration)

`resolveModelProfile(name)` is the agent-facing read (D2). Sequence:

1. Authorize `readModelRegistry` (fail closed).
2. `SELECT … FROM model_registry_profile WHERE name = %s`. If no row → `404
   ProfileNotFound` (message names the profile).
3. If `state = 'inactive'` → `409 ProfileDeactivated` (message names the profile).
4. `DescribeSecret(SecretId = secret_reference)` (existence + readability only,
   never the value). If the secret is missing/inaccessible → `409
   SecretReferenceMissing` (message names the profile **and** the missing
   reference). *This is R1 — a bounded `DescribeSecret` per resolution; the runtime
   caches the result.*
5. Return `ModelProfileResolution` (provider, baseUrl, modelId, authType,
   secretReference, timeoutSeconds, maxTokens, fallbackProfileName, resolvedAt).
   **No credential value.** Read-only; no model call; the profile is unchanged.

The three failure modes are distinguishable by both status and `reason`
(`ProfileNotFound` / `ProfileDeactivated` / `SecretReferenceMissing`), each naming
the profile — satisfying the spec's "Resolution failure modes are distinguishable."

**LiteLLM seam (change 8, not built here):** the runtime calls this operation,
then fetches the credential from Secrets Manager via the returned
`secretReference` (cached in memory with a TTL, never logged), and constructs the
ADK model through the LiteLLM wrapper from `provider` + `baseUrl` (`api_base`) +
`modelId` + `authType`. The registry never sees the value.

### 4. Fallback resolution (cycle-safe)

- **Validation (create/patch).** When `fallbackProfileName` is set, the handler
  walks the chain `name → fallback → fallback's fallback → …` (each step a
  `SELECT` by name) and rejects if it returns to a profile already visited —
  including the trivial self-reference (`fallbackProfileName = own name`). A cycle
  is a `400 InvalidInput` whose message reports the cycle (e.g.
  `fast → reasoning → fast`). A fallback naming a nonexistent profile is a `400`
  naming it. The walk is bounded by the visited set, so it terminates.
- **Resolution.** `resolveModelProfile` returns `fallbackProfileName` as-is (the
  runtime resolves the fallback separately on a provider-side failure). The
  registry does **not** walk the chain at resolution time (the chain is guaranteed
  acyclic by validation, so a runtime walk would terminate, but it is unnecessary —
  the runtime only follows the fallback when the primary call actually fails).
- **Usage observability (change 8).** The runtime, on a primary provider-side
  error or timeout, resolves `fallbackProfileName` and retries; it emits the
  fallback-usage log record + metric there (D6/R5). This change's contract
  obligation is to **carry the fallback name** through resolution, which it does.

### 5. Connectivity testing

`testModelProfile(id)` is the admin-gated probe (D7). Sequence:

1. Authorize `testModelProfile` (admin; a non-admin is `403` and **no provider
   call is made**).
2. Load the profile. `DescribeSecret` + `GetSecretValue(secret_reference)` — the
   value is held in memory only, never logged, never returned (R2;
   `galaxy_common.secrets` redaction is active).
3. **SSRF guard** the `baseUrl` (D12): resolve the host, reject private /
   link-local / loopback / metadata (`169.254.x`) / reserved ranges before
   connecting (the integration-hub pinned-client pattern).
4. One minimal authenticated provider-side call (e.g. a models-list or a 1-token
   completion) under a small timeout (≤ ~10 s), **at most one attempt**, sending no
   customer data.
5. Return `ModelProfileTestResult`: `healthy` (2xx) or `unhealthy` + `reason`
   (`timeout` / `authenticationFailed` / `unreachable` / …). The profile record is
   **unchanged**; the credential is never echoed.

The operation is a read-only probe, so it requires **no** `Idempotency-Key` (a
repeated call simply re-probes) — documented in the contract.

### 6. Agent-to-profile bindings

- **Create** (`createAgentModelBinding`): authorize `manageAgentModelBinding`;
  validate `profileName` exists (a nonexistent profile is a `400` naming it);
  `INSERT` binding + audit + outbox in one transaction. Duplicate `agent` → `409`.
- **Rebind** (`patchAgentModelBinding`): authorize; validate the new `profileName`
  exists; `UPDATE` binding + audit (old + new profile names) + outbox in one
  transaction. The `agent` is immutable. The runtime's next resolution of the
  agent's effective configuration returns the new profile — **no deploy** (the spec
  scenario).
- **Read:** `listAgentModelBinding?agent=<name>` (the runtime's lookup) and
  `getAgentModelBinding/{id}`. Any authenticated caller.
- **Remove** (`deleteAgentModelBinding`): authorize; delete + audit + outbox. After
  removal, resolving the agent's effective configuration fails with a clear error
  identifying the agent (no binding).

The runtime composes "agent → effective profile" as: read the binding by agent →
`resolveModelProfile(binding.profileName)`. The registry exposes the two records,
not a derived view (D5).

### 7. Events + outbox

Every profile and binding mutation writes its outbox row **in the same DSQL
transaction** as the change (D9), then publishes right after commit through
`galaxy_common.events.HubPublisher` with the component's dedicated M2M token
(`galaxy/dev/model-registry/m2m-client-secret`, exchanged at the Cognito token
endpoint, cached 55 min — the party-account `m2m.py` pattern). Publication is
**at-least-once**: on `HubPublishError` the mutation is unaffected (already
committed), a `PublishFailures` metric is recorded, and the event-hub sweeper
republishes the row. Consumers dedupe on `data.eventId` (== envelope `id` ==
outbox row id).

`EventSpec` construction (`services/model-registry/src/model_registry/events.py`):

- `ModelProfileStateChangeEvent`: `component="model-registry"`,
  `event_type="ModelProfileStateChangeEvent"`, `subject=<profile id>`, body
  `{modelProfile: {id, href, @type, name, state, changeType, actor}}`.
- `AgentModelBindingChangeEvent`: `subject=<binding id>`, body
  `{agentModelBinding: {id, href, @type, agent, previousProfileName, profileName,
  changeType, actor}}`.

Envelope invariants: `source = urn:galaxy:model-registry`, **no** `orderid`
(non-order), `correlationid` = the mutation's correlation id. `assert_no_secrets`
guards the full envelope before the outbox row is written (a credential-shaped
value is rejected, fail-closed).

### 8. Audit

Every profile and binding mutation writes a `model_registry_audit` row **in the
same transaction** (D10): `actor` (user `sub` or M2M `client_id`), `actor_kind`,
`action` (`profile.create|update|activate|deactivate|delete`,
`binding.create|rebind|remove`), `target_type`, `target_id`, `target_name`,
`changed_fields` (old/new, stringified — a `secretReference` change records the old
and new **reference identifiers**, never a value), `correlation_id`, `created_at`.

The audit read API (`listRegistryAuditEntry` / `getRegistryAuditEntry`) is
**admin-only** (`readModelRegistryAudit`; a non-admin is `403` and no records are
returned). Newest first; filter by `targetType` / `targetId` / `action`.

### 9. Handlers

One API Lambda behind the HTTP API; the router dispatches to per-resource
handlers, each thin (parse → authorize → domain service → map). Event publication
happens inline (after the mutation transaction commits) in the same invocation; the
event-hub sweeper is the retry backstop (no separate publisher Lambda, no durable
function).

| Module | Role |
|---|---|
| `router.py` | API Gateway HTTP API event → route → resource handler; auth via `galaxy_common.auth`; contained `500` on unmatched routes |
| `profiles.py` | `listModelProfile`, `createModelProfile`, `getModelProfile`, `patchModelProfile`, `deleteModelProfile`, `activateModelProfile`, `deactivateModelProfile`, `testModelProfile` |
| `resolution.py` | `resolveModelProfile` (D3 sequence) |
| `bindings.py` | `listAgentModelBinding`, `createAgentModelBinding`, `getAgentModelBinding`, `patchAgentModelBinding`, `deleteAgentModelBinding` |
| `audit.py` | `listRegistryAuditEntry`, `getRegistryAuditEntry` |
| `domain.py` | validation (field rules, `secretReference` shape, fallback existence + acyclicity walk), profile/binding/audit repositories, the connectivity probe (SSRF-guarded) |
| `events.py` | `EventSpec` construction + outbox write + publish ordering (§7) |
| `m2m.py` | the dedicated M2M token provider (party-account pattern) |
| `deps.py` / `config.py` | dependency injection + environment configuration |

**Per-handler contract** (trigger / input / output / domain service / idempotency /
events):

| Handler | Trigger | Input | Output | Domain service | Idempotency | Events |
|---|---|---|---|---|---|---|
| `createModelProfile` | `POST /modelProfile` | `ModelProfileCreate` | `201 ModelProfile` | `domain.create_profile` | `Idempotency-Key` + unique `name` | `ModelProfileStateChangeEvent` (created) |
| `patchModelProfile` | `PATCH /modelProfile/{id}` | `ModelProfileUpdate` | `200 ModelProfile` | `domain.update_profile` | `Idempotency-Key` | `…StateChangeEvent` (updated/…) |
| `activate/deactivate` | `POST /modelProfile/{id}/…` | — | `200 ModelProfile` | `domain.set_state` | `Idempotency-Key` | `…StateChangeEvent` (activated/deactivated) |
| `deleteModelProfile` | `DELETE /modelProfile/{id}` | — | `204` | `domain.delete_profile` | `Idempotency-Key` | `…StateChangeEvent` (deleted) |
| `testModelProfile` | `POST /modelProfile/{id}/test` | — | `200 ModelProfileTestResult` | `domain.test_profile` | none (probe) | none |
| `resolveModelProfile` | `GET /modelProfileResolution/{name}` | — | `200 ModelProfileResolution` | `domain.resolve` | n/a (read) | none |
| `createAgentModelBinding` | `POST /agentModelBinding` | `AgentModelBindingCreate` | `201 AgentModelBinding` | `domain.create_binding` | `Idempotency-Key` + unique `agent` | `AgentModelBindingChangeEvent` (created) |
| `patchAgentModelBinding` | `PATCH /agentModelBinding/{id}` | `AgentModelBindingUpdate` | `200 AgentModelBinding` | `domain.rebind` | `Idempotency-Key` | `…ChangeEvent` (rebound) |
| `deleteAgentModelBinding` | `DELETE /agentModelBinding/{id}` | — | `204` | `domain.delete_binding` | `Idempotency-Key` | `…ChangeEvent` (removed) |
| reads (`list`/`get`) | `GET …` | query params | `200` collection/item | repository read | n/a | none |

### 10. Security and IAM (summary for the threat model)

**Cedar actions** (namespace `GalaxyIdentity::Action`), added to the delivered
policy store:

- `readModelRegistry` — profile/binding reads + resolution. Permit:
  `permit(principal, action == GalaxyIdentity::Action::"readModelRegistry", resource);`
  (any authenticated `User` or `Client` — D11/R3).
- `manageModelProfile`, `manageAgentModelBinding`, `testModelProfile`,
  `readModelRegistryAudit` — admin-only. Covered by the delivered
  `adminFullAccess` blanket (`principal is User && principal.roles.contains("admin")`);
  a non-admin gets an implicit deny → `403`, and a Client gets no permit → `403`.

**Publish binding** (the delivered `productOrderingPublishBinding` pattern):

```cedar
permit(principal == Client::<model-registry m2m client id>,
       action == GalaxyIdentity::Action::"publishEvent", resource)
when { context.sourceComponent == "model-registry" };
```

**Least-privilege IAM per function:**

| Function | Grants |
|---|---|
| `ModelRegistryApiFunction` | `dsql:DbConnect` + `dsql:DbConnectAdmin` on the cluster (the delivered ICA-12 admin-role pattern); `secretsmanager:DescribeSecret` + `secretsmanager:GetSecretValue` scoped to the platform model-secret prefix (`arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-*`) **and** the M2M client-secret path (`galaxy/dev/model-registry/m2m-client-secret`); `cognito-idp:*` **none** (the token exchange is an HTTPS call to the token endpoint, not an IAM action); CloudWatch logs + X-Ray traces; `AWSXRayDaemonWriteAccess` |
| migration custom resource | `dsql:DbConnectAdmin` on the cluster (DDL) |

No `events:PutEvents` grant — publication goes through the hub publish **endpoint**
(HTTP) with the M2M bearer token, not direct `PutEvents`. No S3, no SQS, no
always-on compute. `cdk-nag` clean.

**Callback authentication:** none — this component has no inbound callbacks (no
durable executions, no async command entry). The M2M **publish** path is
authenticated by the Cognito client-credentials token bound to
`sourceComponent == "model-registry"`.

**Secrets (Secrets Manager names):**

- `galaxy/dev/model-registry/m2m-client-secret` — the dedicated publisher client
  secret (provisioned by ComponentIdentities; the SecretString **is** the client
  secret).
- `arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-*` — the operator-
  stored model credentials a profile's `secretReference` points at. The registry
  reads these **only** for the connectivity test (D7/R2), never for resolution.

### 11. Configuration

**Environment variables** (`ModelRegistryApiFunction`):

| Variable | Source | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | Foundation stack output | DSQL connection (IAM auth) |
| `GALAXY_VP_POLICY_STORE_ID` | identity-access stack output | Cedar decisions (fail closed) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` / `GALAXY_M2M_CLIENT_ID` | identity-access / ComponentIdentities | M2M token exchange |
| `GALAXY_HUB_PUBLISH_URL` | event-hub stack output | hub publish boundary |
| `GALAXY_OUTBOX_TABLE` | constant (`model_registry_outbox`) | the component's outbox table |
| `GALAXY_MODEL_SECRET_PREFIX` | constant (`arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-`) | scopes the secret-reference validation + test |
| `GALAXY_CONNECTIVITY_TEST_TIMEOUT_S` | constant (≤ 10) | bounds the probe (D7) |
| `POWertools` log level / tracing | standard | observability |

**SSM parameters:** none beyond the stack outputs above (no dynamic configuration
in this change). **Feature flags:** none — `GALAXY_POLICY_FORCE_FAIL` (the
delivered test-only fail-closed toggle) is the only availability toggle and is
never set by the stack.

### 12. Error model

TMF `Error` schema throughout (`code`, `reason` required; `message` never carries a
secret). Mapping:

| Condition | HTTP | `reason` |
|---|---|---|
| validation failure (missing field, unknown auth type, non-positive timeout, fallback nonexistent/cyclic, binding to nonexistent profile, credential value submitted) | `400` | `InvalidInput` |
| command without `Idempotency-Key` | `400` | `MissingIdempotencyKey` |
| missing/expired/tampered token | `401` | `Unauthorized` |
| policy deny (non-admin mutation/test/audit; Client on an admin action) | `403` | `Forbidden` |
| unknown profile/binding/audit id or name | `404` | `NotFound` / `ProfileNotFound` (resolution) |
| duplicate name/agent; delete of a referenced profile; activate/deactivate in the same state; resolution of a deactivated profile or a dangling secret | `409` | `Conflict` / `ProfileDeactivated` / `SecretReferenceMissing` |
| unexpected failure (contained; no internal detail) | `500` | `InternalServerError` |
| policy service unavailable (fail closed) | `503` | `PolicyServiceUnavailable` |

**Downstream mapping:** a Secrets Manager `DescribeSecret`/`GetSecretValue` failure
at resolution is **not** surfaced as a raw AWS error — a missing secret maps to
`409 SecretReferenceMissing`; an inaccessible-but-present secret (permissions/
throttle) maps to a contained `503` (no model call). The connectivity test's
provider failure is **not** an HTTP error — it is the `unhealthy` result with a
`reason` (the probe succeeded as an operation). The hub publish failure is contained
(the mutation already committed; the sweeper republishes).

### 13. Test design hooks

- **Secrets Manager:** faked with `moto` — seed `galaxy-model-*` secrets; the
  dangling-reference test deletes one and asserts `409 SecretReferenceMissing`.
- **Provider endpoint (connectivity test):** a **mock provider fixture** — a small
  local HTTP server (test fixture) the test points `baseUrl` at, scripted to return
  `2xx` (healthy), a timeout (unhealthy/`timeout`), a `401`
  (unhealthy/`authenticationFailed`) or an unreachable host (unhealthy/`unreachable`).
  No dedicated simulator component (R4). The SSRF-guard tests point `baseUrl` at
  `169.254.169.254` / RFC1918 ranges and assert the call is rejected **before**
  connecting.
- **Cedar:** the delivered policy-test harness — admin allow, non-admin `403` on
  each admin action, any-authenticated allow on `readModelRegistry`, Client `403` on
  admin actions.
- **Outbox/events:** assert the outbox row is written in the mutation transaction;
  a hub listener (registered `component=model-registry`) receives exactly one
  `ModelProfileStateChangeEvent` / `AgentModelBindingChangeEvent` per mutation; a
  duplicate delivery is deduped on `eventId`.
- **Seed data for the demo:** profiles `reasoning` (fallback `fast`) and `fast`;
  binding `order-intake → reasoning`; the demo rotates `reasoning`'s
  `secretReference` and rebinds `order-intake → fast`, asserting the next resolution
  returns `fast` and a listener shows the `AgentModelBindingChangeEvent` live.
- **Traceability:** every spec scenario maps to a test; the fallback-usage scenario
  maps to (a) resolution returning the fallback name (this change) and (b) the
  runtime log + metric (change 8) — recorded so the split is deliberate (R5).

### Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows (durable functions):** none. Every operation is a synchronous REST
  call; there are no durable executions, no callbacks, no waits. The seam: the
  agent runtime (change 8) and orchestration (change 6) are the durable consumers
  of the resolution API.
- **MCP/agents:** none exposed here (seams in the HLD › Agents and MCP — change 8
  consumes resolution; change 12 exposes the admin operations as Gateway tools with
  confirmation turns + Verified Permissions for the side-effecting ones).
- **UI:** none here (the Studio model-registry admin screen is change 15; it will
  use these operations and invalidate live via AppSync Events fed by the hub
  events).

### Resolved HLD open questions

The fast-track collapsed the HLD/LLD split, so there is no separate architect's
open-questions list. The questions a split pass would have raised are resolved
here:

1. **Resolution by name or id?** By **name** (D2) — agents and bindings reference
   names; the spec says "given a profile name."
2. **Does the registry fetch the credential?** **No** for resolution (it returns
   the reference; the runtime fetches — D3). **Yes, bounded and in-memory** for the
   connectivity test (D7/R2), flagged for the security reviewer.
3. **Powertools DynamoDB idempotency or natural key?** **Natural key** (D4) — the
   proposal's Data section lists DSQL + outbox only; a duplicate is a meaningful
   `409`.
4. **Is there a `none`/auth-free auth type?** **No** in this change (§1 versioning
   note) — the spec's scenarios all assume a secret reference; adding one is a
   future contract change. Recorded so the closed enum is a visible decision.
5. **Who observes fallback usage?** The **runtime** (change 8); the registry carries
   the fallback name (D6/R5).
6. **Admin-only or any-authenticated reads?** **Any authenticated** for reads +
   resolution (the spec mandates it); **admin-only** for mutations, the test and the
   audit (D11/R3), flagged for the security reviewer with the narrowing option.