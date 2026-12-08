# Proposal

## Why

Every Galaxy agent must run on a language model the platform operator chooses, and no agent configuration may hard-code a provider or model id (AGENTS.md §2.5). Today nothing in the platform can hold, validate or hand out model configuration: the agent runtime (roadmap change 8) and every agent (changes 9–14) need a place to resolve profile names like `reasoning` or `fast` to provider, base URL, model id, authentication and fallback — with credentials living only in the secret store and never in Galaxy's data, responses or logs. This is roadmap change 5 of the full-platform initiative and the first enabler of the agents critical path.

## What Changes

- New `model-registry` component: an internal (non-TMF) management API, TMF630-styled per AGENTS.md §8.1, for **bring-your-own-model profiles**. Each profile is a named record holding provider, base URL, model id, authentication type, a **secret reference** (a pointer into the platform secret store — never the credential value), timeouts, maximum tokens and an optional fallback profile name. Profiles are admin-managed (create, read, update, activate, deactivate, delete) with validation and unique names.
- **Resolution for agents:** an agent (or the agent runtime on its behalf) resolves a profile name to the full runtime configuration — provider, base URL, model id, auth type, secret reference, timeouts, max tokens and fallback — through a read operation that never returns a credential value. Unknown, deactivated and profiles with dangling secret references fail with clear, distinguishable errors and no model call is attempted.
- **Credentials only as references, with rotation:** a profile stores a reference to a secret, never the value. Rotating credentials is a reference update (point the profile at a new secret); the old and new values never appear in records, responses, logs, errors or audit entries.
- **Agent-to-profile bindings as registry records:** which profile each agent uses is stored in the registry, so an operator can rebind an agent (for example from `reasoning` to `fast`) at runtime with no deploy. Bindings are admin-managed, audited, and validated against existing profiles; an agent's effective profile is its binding, resolved at run time.
- **Fallback:** a profile may declare a fallback profile used when the primary model call fails with a provider-side error or timeout; fallback usage is observable (logged and counted). Fallback cycles are rejected at validation, so a chain can never loop.
- **Connectivity test:** an admin can test a profile (a minimal provider-side call through the referenced secret) before binding agents to it; the result reports healthy/unhealthy with a reason and never exposes the credential.
- **Events:** every profile state change (create, update, activation change, delete) and every binding change is announced on the platform event hub through the transactional outbox, so consumers (agent-runtime caches, the future Studio admin screen) can invalidate and reflect changes live. No TMF event name exists for model profiles; the events use the internal event-name convention.
- **Audit:** every profile and binding mutation is recorded with actor, timestamp and changed fields (excluding any secret value), readable by platform administrators.
- Refines the planned-baseline `model-registry` spec into delivered behavior: adds the resolution operation, secret-reference rotation, agent-to-profile bindings, connectivity testing, hub events and cycle-safe fallbacks; keeps the baseline's name-uniqueness, secret-reference-only, name-only-binding, fallback, disable-without-delete and audit requirements.

## Capabilities

### New Capabilities

(none — `model-registry` already exists as a planned baseline)

### Modified Capabilities

- `model-registry`: refine the planned baseline into delivered behavior — admin-managed profile records with the full runtime field set and validation; resolution of a profile name to runtime configuration with clear failure modes; secret references with rotation and never-a-value guarantees; agent-to-profile bindings rebindable without deploy; fallback with cycle rejection and observable usage; connectivity testing; profile and binding state-change events on the hub; and an audited mutation trail.

## Impact

- **Code:** new service workspace `services/model-registry` (Python, on `galaxy_common`). No changes to existing services.
- **TMF APIs:** none — this is an internal capability (AGENTS.md §2.1 marks it "internal"); its API follows TMF630 conventions (id/href/`@type`, paging with totals headers, `fields=`, merge-patch updates, TMF error shape) without a TMF Open API number.
- **Contracts:** new `contracts/openapi/model-registry.yaml` (profiles, bindings, resolution, test-call operations); new `contracts/asyncapi/model-registry.yaml` for the profile and binding state-change event channels.
- **Events:** publishes `galaxy.model-registry.ModelProfileStateChangeEvent` and `galaxy.model-registry.AgentModelBindingChangeEvent` on the platform event bus (subject = profile/binding id, `correlationid` extension, no `orderid` — not order-scoped), committed in the same transaction as the mutation via the component-prefixed outbox table.
- **Data:** new Aurora DSQL tables for model profiles, agent-to-profile bindings and the registry audit trail, plus a component-prefixed outbox table; no existing table changes.
- **Secrets:** the registry reads only secret *references*; the actual credential values stay in the platform secret store (Secrets Manager) and are fetched only by the agent runtime at resolution/test time, cached in memory with a TTL, never logged (per the `galaxy-adk-agents` skill).
- **Auth:** new Cedar policy set on the delivered `identity-access` — profile and binding mutations for platform admins only; reads and resolution for authenticated callers (agents resolve through the runtime's service identity).
- **UIs:** none in this change — the Studio model-registry admin screen arrives with roadmap change 15 (harden-studio-shell-and-admin).
- **Agents/MCP tools:** none exposed here — the agent runtime (roadmap change 8) consumes the resolution API, and the model-registry agent is roadmap change 12. This change must land before change 8.
- **Simulators:** none — the registry talks to the platform secret store and, for connectivity tests, to the configured provider endpoint directly.

## Out of scope

- The agent runtime, LiteLLM wrapper integration and MCP/AgentCore Gateway exposure (roadmap change 8, `ai-agents`).
- The Studio model-registry admin UI (roadmap change 15).
- The model-registry agent and its MCP tools (roadmap change 12).
- Creating, storing or rotating the secret values themselves — operators manage secrets in the secret store; the registry only references them.
- Per-user or per-tenant model routing, quota metering and cost attribution: profiles are platform-wide; finer routing is a future refinement, not assumed here.
- Token-budget enforcement and prompt-level redaction (agent-side concerns owned by `ai-agents`).

## Assumptions

- The delivered foundations (event hub with outbox, `galaxy_common` error model and idempotency, `identity-access` with an admin role and Cedar policies, DSQL access) are consumed as-is; this change adds no platform machinery.
- All registry operations are synchronous admin/agent operations with no external long-running work, so no async command entry point is needed; idempotency is expressed through unique profile names and binding uniqueness (a duplicate create is a conflict returning the existing record's identity, never a second record).
- The platform secret store is the single credential store; a "secret reference" is its identifier, and the registry validates only that the reference exists and is readable, never its value.
- Provider connectivity tests are minimal, bounded calls (small timeout, no retries beyond one) that never send customer data.
- Agent configurations name profiles only; enforcing "no hard-coded provider/model id" in agent code is a review concern for `ai-agents`, while this change makes name-only configuration possible and rebindable.

## Demo story

An admin creates a `reasoning` profile and a `fast` profile, declares `fast` as `reasoning`'s fallback, and tests both — the connectivity check reports healthy without ever echoing the credential. A sample agent bound to `reasoning` runs on the reasoning model; when the admin rotates the profile's secret reference (pointing it at a freshly stored key) and rebinds the agent to `fast`, the very next run uses the fast model with no deploy, and a listener on the event hub shows the binding-change event live. A non-admin attempt to create a profile is refused with a TMF-shaped 403, and no response, log or audit entry anywhere in the flow contains a secret value — closing Act 5 of the roadmap narrative ("swap the model profile behind an agent with no deploy").
