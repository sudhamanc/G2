# model-registry

The Galaxy model-registry component (change `add-model-registry`): the
platform's single place to hold, validate and hand out **bring-your-own-model**
configuration (AGENTS.md §2.5). Every Galaxy agent runs on a language model the
platform operator chooses, referenced by a **profile name** (for example
`reasoning` or `fast`) — never a provider, model id or credential.

**Status: delivered and deployed to dev** (`Galaxy-dev-ModelRegistry`,
us-east-2; deploy report
`openspec/changes/archive/2026-12-08-add-model-registry/factory/deploy-report.md`).

## What it does

- **`modelProfile`** — a named record: provider, base URL, model id, auth type,
  a **secret reference** (a pointer into Secrets Manager — never the credential
  value), timeout, max tokens and an optional fallback profile name. Admin-managed
  (create, read, update, activate, deactivate, delete) with validation and
  unique names.
- **`modelProfileResolution`** — the agent-facing operation: given a profile
  **name**, returns the runtime configuration (provider, base URL, model id,
  auth type, secret reference, timeout, max tokens, fallback name). The agent
  runtime (roadmap change 8) feeds this to ADK's LiteLLM wrapper and fetches the
  credential itself from the secret store via the returned reference.
- **`agentModelBinding`** — the record mapping an **agent name** to a **profile
  name**, so an operator can rebind an agent at runtime with **no deploy**.
- **`registryAuditEntry`** — the append-only audit trail of every profile and
  binding mutation (actor, timestamp, changed fields — never a secret value).
  Admin-readable only.

## API surface

16 operations, TMF630-styled (no TMF number — this is an internal capability),
base path `/tmf-api/modelRegistryManagement/v1`. Contract:
`contracts/openapi/model-registry.yaml`.

| Operation | Route | Access |
|---|---|---|
| `listModelProfile` | `GET /modelProfile` | any authenticated |
| `createModelProfile` | `POST /modelProfile` | **admin** |
| `getModelProfile` | `GET /modelProfile/{id}` | any authenticated |
| `patchModelProfile` | `PATCH /modelProfile/{id}` | **admin** |
| `deleteModelProfile` | `DELETE /modelProfile/{id}` | **admin** |
| `activateModelProfile` | `POST /modelProfile/{id}/activate` | **admin** |
| `deactivateModelProfile` | `POST /modelProfile/{id}/deactivate` | **admin** |
| `testModelProfile` | `POST /modelProfile/{id}/test` | **admin** |
| `resolveModelProfile` | `GET /modelProfileResolution/{name}` | any authenticated |
| `listAgentModelBinding` | `GET /agentModelBinding` | any authenticated |
| `createAgentModelBinding` | `POST /agentModelBinding` | **admin** |
| `getAgentModelBinding` | `GET /agentModelBinding/{id}` | any authenticated |
| `patchAgentModelBinding` (rebind) | `PATCH /agentModelBinding/{id}` | **admin** |
| `deleteAgentModelBinding` | `DELETE /agentModelBinding/{id}` | **admin** |
| `listRegistryAuditEntry` | `GET /registryAuditEntry` | **admin** |
| `getRegistryAuditEntry` | `GET /registryAuditEntry/{id}` | **admin** |

Conventions: `Idempotency-Key` required on every state-changing command
(missing → `400 MissingIdempotencyKey`; the connectivity test is a read-only
probe and needs none); `X-Correlation-Id` echoed on every response; `offset` /
`limit` paging with `X-Total-Count` / `X-Result-Count`; `fields=` selection;
`PATCH` with `application/merge-patch+json`; TMF `Error` schema throughout.
Authorization is Verified Permissions (Cedar) and **fails closed** — an
unavailable policy service is a `503 PolicyServiceUnavailable`, never access.

## Profile resolution: name → runtime configuration

`GET /modelProfileResolution/{name}` is the operation the agent runtime calls.
It never returns a credential value, never mutates the profile and never
attempts a model call. The three failure modes are **distinguishable** by both
status and `reason`, each naming the profile:

| Failure | HTTP | `reason` |
|---|---|---|
| unknown profile name | `404` | `ProfileNotFound` |
| deactivated profile | `409` | `ProfileDeactivated` |
| dangling secret reference (referenced secret no longer exists) | `409` | `SecretReferenceMissing` |

Resolution does one bounded `DescribeSecret` (existence/readability only —
never the value) per call; the runtime caches the result.

**Fallbacks are cycle-safe.** A profile may declare a `fallbackProfileName`
used when the primary model call fails with a provider-side error or timeout.
Fallback chains must be acyclic: a declaration that would create a cycle
(directly or transitively, including self-reference) is rejected at validation
with a `400` reporting the cycle (e.g. `fast → reasoning → fast`). Resolution
carries the fallback name as-is; the runtime resolves the fallback separately
on a primary failure (change 8 — the fallback-usage log + metric live there).

## Secret references: ARNs, never values

A profile stores a pointer into the platform secret store (a Secrets Manager
ARN or name whose secret name starts with `GALAXY_MODEL_SECRET_PREFIX`,
default `galaxy-model-`), never the credential value. The registry never
accepts a credential value through any operation — submitting one fails
validation (`400`) and the value is never stored, echoed or logged.

**Rotation** is a `secretReference` update: store the new key in Secrets
Manager, then `PATCH /modelProfile/{id}` pointing at the new ARN. The audit
trail records the old and new **reference identifiers** only. See
`docs/runbooks/deploy-dev.md` §3n for the rotation procedure.

## Agent-to-profile bindings

The runtime composes "agent → effective profile" as: read the binding by agent
(`GET /agentModelBinding?agent=<name>`) → `resolveModelProfile(binding.profileName)`.
The registry exposes the two records, not a derived view. Bindings are unique
per agent; the `agent` is immutable; a rebind (`PATCH profileName`) takes
effect at runtime with **no deploy**. Binding to a nonexistent profile is a
`400` naming it; a duplicate agent is a `409`.

## Connectivity test

`POST /modelProfile/{id}/test` (admin-only) performs a minimal, bounded
provider-side call using the profile's referenced secret and reports
`healthy` or `unhealthy` + a fixed reason (`timeout`,
`authenticationFailed`, `unreachable`, `providerError`,
`secretReferenceMissing`). It is the **one value-touching path** in the
component (threat-model R2/T-2):

- the credential value is fetched **in memory only** — never logged, persisted,
  returned or echoed (redaction + sentinel tests); released after the probe;
- the `baseUrl` is **SSRF-guarded before any socket connect** (private,
  link-local, loopback, metadata `169.254.x`, reserved ranges rejected);
- one attempt, timeout bounded by `GALAXY_CONNECTIVITY_TEST_TIMEOUT_S`
  (≤ 10 s, clamped), no customer data sent;
- the profile record is unchanged; a non-admin gets `403` and **no provider
  call is made**.

## Events

Two internal hub events (no TMF event name exists for model profiles or agent
bindings). Contract: `contracts/asyncapi/model-registry.yaml`.

- `ModelProfileStateChangeEvent` — one per profile create, update, activation
  change or deletion (`changeType: created|updated|activated|deactivated|deleted`);
- `AgentModelBindingChangeEvent` — one per binding create, rebind or removal
  (`changeType: created|rebound|removed`, with `previousProfileName` /
  `profileName`).

Envelope invariants (platform contract, `contracts/asyncapi/event-hub.yaml`):
`type = galaxy.model-registry.<TmfEventType>`; `source =
urn:galaxy:model-registry`; `subject` = the affected resource id (profile id /
binding id); `correlationid` = the mutation's correlation id; **no `orderid`**
(non-order events); `data.eventId` == envelope `id`. Neither event ever
contains a credential value (a secret reference is an identifier and may
appear). The outbox row is written in the **same DSQL transaction** as the
mutation (`model_registry_outbox`); publication is at-least-once through the
hub publish boundary with the component's dedicated M2M client
(`galaxy-dev-model-registry-m2m`, secret
`galaxy/dev/model-registry/m2m-client-secret` — the value is never logged,
cached or returned; only the exchanged token is cached, 55 min). Consumers
deduplicate on `data.eventId`; the hub sweeper republishes anything
unpublished past 60 s.

## Audit

Every profile and binding mutation writes a `model_registry_audit` row in the
same transaction: actor (user `sub` or M2M `client_id`), actor kind, action
(`profile.create|update|activate|deactivate|delete`,
`binding.create|rebind|remove`), target, changed fields (old/new — a
`secretReference` change records reference identifiers only), correlation id.
The audit read API is admin-only; a non-admin gets `403` and no records.

## Configuration

Environment variables (`ModelRegistryApiFunction`; design §11):

| Variable | Purpose |
|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | DSQL connection (IAM auth) |
| `GALAXY_VP_POLICY_STORE_ID` | Cedar decisions (fail closed) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_AUDIENCE` / `GALAXY_AUTH_JWKS_URL` | JWT authentication (JWKS derived from the issuer when absent) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` / `GALAXY_M2M_CLIENT_ID` | M2M token exchange (hub publish) |
| `GALAXY_HUB_PUBLISH_URL` | hub publish boundary |
| `GALAXY_OUTBOX_TABLE` | the component's outbox table (`model_registry_outbox`) |
| `GALAXY_MODEL_SECRET_PREFIX` | scopes secret-reference validation + test (default name prefix `galaxy-model-`) |
| `GALAXY_CONNECTIVITY_TEST_TIMEOUT_S` | bounds the probe (≤ 10 s, clamped) |

SSM parameters: none beyond the stack outputs above. Feature flags: none —
`GALAXY_POLICY_FORCE_FAIL` (the delivered test-only fail-closed toggle) is
never set by the stack. Secrets: only the M2M client secret
(`galaxy/dev/model-registry/m2m-client-secret`) and the `galaxy-model-*` model
secrets the profiles reference — by name only, never values.

## Layout

- `src/model_registry/` — the component (design §9 module layout): `router.py`
  (path dispatch), `profiles.py` / `bindings.py` / `resolution.py` / `audit.py`
  (operations), `domain.py` (validation, resolution, the connectivity probe),
  `repository.py` (DSQL), `events.py` (outbox + publish), `m2m.py` (token
  provider), `config.py`, `deps.py`, `tmf_helpers.py`.
- `migrations/` + `outbox/` — DSQL migrations (one DDL statement per file;
  the outbox files are derived from py-common's `OUTBOX_DDL`).
- `tests/` — unit tests (no AWS; fakes + moto).

## Run and test locally

```bash
# unit tests (no AWS; fakes + moto)
uv run --with pytest-cov pytest services/model-registry/tests -q --cov=model_registry

# contract tests (Schemathesis + explicit shape tests, all 16 operations)
uv run --with schemathesis pytest tests/contract/test_model_registry_contract.py -q

# security tests (R2/R3 build-verify + T-1…T-12 legs; real Cedar engine)
uv run pytest tests/security/test_model_registry_security.py -q
uv run --with cedarpy pytest tests/security/test_model_registry_security.py -q
```

## Forward obligations (seams)

- **Change 8 (agent runtime):** consumes `resolveModelProfile` (+ the binding
  read) to feed ADK's LiteLLM wrapper; fetches the credential from Secrets
  Manager via the returned `secretReference` (cached, never logged); performs
  the fallback retry and emits the fallback-usage log + metric (design R5 —
  the runtime-side halves of the fallback scenarios are recorded there).
- **Change 12 (model-registry agent):** exposes the admin operations as
  AgentCore Gateway MCP tools; the side-effecting ones (create/patch/delete/
  activate/deactivate/test/bind/rebind) require an explicit confirmation turn
  and a Verified Permissions check for the user (threat-model §4 forward note).
- **Change 15 (Studio):** the model-registry admin screen builds on these
  operations and invalidates live via AppSync Events fed by the hub events.

## Links

- Spec: `openspec/specs/model-registry/` (change deltas:
  `openspec/changes/archive/2026-12-08-add-model-registry/specs/model-registry/spec.md`)
- Design: `openspec/changes/archive/2026-12-08-add-model-registry/design.md` (§3 resolution, §4
  fallbacks, §5 connectivity test, §7 events, §11 configuration, §12 error model)
- Threat model: `openspec/changes/archive/2026-12-08-add-model-registry/factory/threat-model.md`
  (R2/T-2 the connectivity probe, R3/T-3 resolution grants, T-6 no secret in
  events/audit)
- Contracts: `contracts/openapi/model-registry.yaml`,
  `contracts/asyncapi/model-registry.yaml`
- Demo: `docs/demo/add-model-registry.md`; runbook: `docs/runbooks/deploy-dev.md` §3n