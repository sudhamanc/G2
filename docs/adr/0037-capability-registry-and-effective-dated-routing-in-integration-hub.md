# ADR-0037: Capability vocabulary, adapters and effective-dated routing live in integration-hub — TMF630 resource families, DSQL typed columns + jsonb conditions, immutable route versions as audit, built-in manual adapter, pure deterministic resolution query

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-capability-registry, HLD stage)
- **Change:** add-capability-registry
- **Applies to:** `services/integration-hub` (existing stack/router/API) and the
  additive Cedar policies in the Identity and IntegrationHub stacks; consumed by
  `services/orchestration` through the resolution query.

## Context

OM-FUL-02/03 and OM-TTM-11/13 require a capability vocabulary whose calls are
resolved to adapters by deterministic, effective-dated, context-based routing,
queryable without side effects, per capability, with a generic manual-adapter
fallback. The two spec deltas pin the observable behavior: TMF630-style
`capability`, `capabilityAdapter` and `capabilityRoute` resources with
validation, versioning/audit, authorization and idempotency; a resolution query;
and the per-capability manual fallback.

Constraints that shape the decision:

- AGENTS.md §2.1: `integration-hub` already owns the system registry, mappings,
  connectors, callbacks and onboarding; routing resolves to a registered system
  operation, so the routing data belongs with the registry.
- AGENTS.md §5/§8.4: Aurora DSQL rules — no `CREATE TYPE` (text + CHECK enums),
  `jsonb` is not indexable (promote every filtered/sorted/compared field to a
  typed column), `CREATE INDEX ASYNC`, OCC retried transactions, parameterized
  SQL only.
- Delivered hub conventions: management API
  `/tmf-api/integrationHubManagement/v5` with one router Lambda and route-family
  dispatch; the registry's versioned entries (`hub_system` + immutable
  `hub_system_version` snapshots that double as the audit trail); fail-closed
  Cedar over every management operation; Powertools idempotency on the shared
  `galaxy-idempotency` table; the hub publishes no events for registry
  configuration.
- ADR-0007/0019: routing/decomposition conditions are restricted typed data
  evaluated by one pure shared function — not free-form expressions.
- Proposal: the generic manual adapter is built-in per capability, not
  configuration data, and reports no adapter/system/operation ids; routing
  configuration changes take effect by effective date with no deployment.

## Decision

1. **Everything lives in `integration-hub`**, served by the existing router
   Lambda under the existing management API base path: three Galaxy-extension
   TMF630 resource families — `capability` (create, read by id, collection
   retrieval), `capabilityAdapter` (create, read by id, collection retrieval),
   `capabilityRoute` (create, read by id, collection filtered by `capability`,
   merge-patch, prior versions readable) — plus one side-effect-free resolution
   query (`GET`, capability + optional context attributes + optional `instant`).
   No new service, stack, API, Lambda, queue, schedule or event type.
2. **DSQL storage:**
   - `hub_capability`: `id` uuid PK, `name` text with `UNIQUE` and a
     lowerCamelCase format check, optional `description`, timestamps/actor.
   - `hub_capability_adapter`: `id` uuid PK, typed `capability_name` text,
     `system_id` text, `operation` text, timestamps/actor; `CREATE INDEX ASYNC`
     on `capability_name` for the collection filter. Save-time validation loads
     the capability and the registered `hub_system` (not soft-deleted) and
     checks the operation against the entry's `operations` `jsonb` **in
     Python** (never a JSON predicate in SQL).
   - `hub_capability_route` (current head) + `hub_capability_route_version`
     (immutable versions): head carries typed `capability_name`, `adapter_id`,
     `priority` integer, `effective_from`/`effective_to` timestamptz,
     `conditions` `jsonb` (never filtered/sorted in SQL), `current_version`,
     timestamps; `UNIQUE (capability_name, priority)`, CHECK `priority > 0`,
     CHECK `effective_to IS NULL OR effective_to > effective_from`. Version
     rows are append-only (`route_id`, `version`, `snapshot`, `changed_fields`,
     `actor`, `created_at`) and **double as the audit trail** (the delivered
     `hub_system_version` precedent). Every create or update writes the head
     change + a new version row + the audit fields in one OCC-guarded
     transaction; prior versions stay readable; `capability` is immutable on
     patch (400). `CREATE INDEX ASYNC` on `capability_name` and
     `(capability_name, effective_from, effective_to)` for the resolution lookup.
   - No read cache: reads and resolution hit DSQL directly, so an effective-dated
     change takes effect at its instant without deployment and there is nothing
     to invalidate.
3. **Deterministic resolution as one pure function in the hub.** Given a
   capability, a context (any subset of `vendor`, `productSpecificationId`,
   `region`, `customerId`) and an instant (UTC, default now): unregistered
   capability → 404; malformed instant or context attribute → 400; select the
   current route heads for the capability with `effective_from <= instant` and
   (`effective_to IS NULL OR instant < effective_to`); a rule matches when
   **every** declared condition equals the corresponding context value exactly
   (string equality; an absent attribute matches only rules not declaring it;
   an empty `conditions` object matches every context); the matching rule with
   the **smallest priority** wins (unique priority per capability ⇒ unique
   winner); no matching rule ⇒ the capability's **manual fallback**
   (`adapterKind: manual`, no adapter/rule/system/operation ids). The response
   reports the capability, instant, adapter kind, and for an automated adapter
   the adapter id, routing-rule id, system id and operation. The query performs
   no write, calls no target and publishes no event. The same inputs always
   yield the same result.
4. **The generic manual adapter is built-in per capability**, not a row and not
   configuration data: resolution reports `adapterKind: manual` with no ids, and
   a manual outcome for one capability never affects how another capability
   resolves for the same context (per-capability isolation is a property of the
   resolution function).
5. **Authorization (fail closed):** additive Cedar actions `manageCapabilityRouting`
   (create capability/adapter/route; patch route), `viewCapabilityRouting`
   (configuration reads including versions) and `resolveCapability` (the
   resolution query); entity types `Capability`, `CapabilityAdapter`,
   `CapabilityRoute` added to the reference schema. Two additive Identity-stack
   policies grant all three actions to the `integrationEngineer` role
   (`principal is User` only; `admin` rides the delivered `adminFullAccess`
   blanket); the existing `integrationEngineerIntegrationHubAccess` policy text
   is left unchanged. The IntegrationHub stack adds one named-`Client` policy
   permitting **only** orchestration's M2M client the `resolveCapability`
   action (least privilege for the plan-build seam; the stack already receives
   `orchestrationM2mClientId`, so no CloudFormation cycle). Deny → 403, policy
   store error → 503, both TMF-shaped, nothing changed. The hub management API's
   JWT audience already includes caller M2M client ids, so orchestration's
   existing token authenticates.
6. **Idempotent creation** via the delivered Powertools idempotency gateway on
   `galaxy-idempotency`, principal-scoped `Idempotency-Key` required on the
   three create operations: a re-submission returns the original status and
   resource identity without a second entry/version; failed commands do not
   consume the key. Unique constraints are the race-safe backstop (duplicate
   capability name → 409; duplicate priority within a capability → 409;
   different keys with identical adapter content create separate adapters).
7. **No events:** the hub publishes nothing for capability, adapter or routing
   changes (routing configuration is versioned and audited instead; the hub's
   only events remain the delivered TMF646 notifications).

## Consequences

### Positive

- Zero new infrastructure; idle cost stays ≈ $0 (existing stack, router Lambda,
  shared DSQL cluster, existing idempotency table; additive Cedar policies only).
- Single owner of routing data and the resolution algorithm — orchestration
  calls one query instead of reading registry configuration or duplicating the
  matcher.
- Deterministic, replayable, auditable: priority-ordered exact matching over
  typed columns; immutable versions and actor/changed-fields audit; effective
  windows honoured at the resolution instant with no deployment.
- Per-capability manual fallback keeps shared capabilities automated (OM-TTM-13)
  and needs no configuration.
- Fail-closed authorization with least privilege for the machine caller.

### Negative / trade-offs

- Resolution is a sync HTTP call on orchestration's plan-build path (latency and
  a hub availability dependency). Mitigation: one call per distinct capability+
  context per plan build, 5 s bounded read timeout, transient classification
  (503 sync / SQS redelivery async), and no in-request retries.
- Resolution loads the effective current routes for one capability and matches
  in Python (conditions are `jsonb`, not indexed). Bounded by the NFR budget
  (≤ 100 routes per capability); an indexed priority prefilter can be added
  later if the budget is exceeded.
- Route versions double as the audit trail rather than using the shared
  `audit_record` table (the delivered hub precedent for registry configuration).
  Accepted: one consistent audit shape for hub configuration.
- An adapter referencing a system that is later soft-deleted is not re-validated
  at resolution; invocation fails cleanly through the delivered hub
  classification. Operators close the route with `effectiveTo` or correct it.
- No caching means every resolution is a DSQL read; negligible at showcase
  volumes and the requirement forbids a staleness window.

## Alternatives rejected

- **A new routing/capability service or resource family outside
  `integration-hub`** — splits routing from the registry it resolves into,
  breaks §2.1 component/API boundaries, and needs a new stack, API and role
  model for no gain.
- **Free-form expressions (JSONata/CEL/Python) for conditions** — rejected for
  the same reasons as ADR-0007/0019: non-determinism, security surface, no
  static save-time validation, drift over a long-lived plan.
- **DynamoDB for routing data** — loses the transactional head+version+audit
  write and typed-column querying that DSQL gives; adds a second store for
  configuration next to the hub's DSQL registry.
- **Storing the manual adapter as configuration rows** — contradicts the
  proposal (built-in per capability) and the spec (manual fallback reports no
  adapter id, routing-rule id, system id or operation).
- **Caching routing rules in the hub or in orchestration** — adds a staleness
  window against the effective-date requirement and an invalidation surface for
  a low-hundreds-row table.
- **Resolving routing inside orchestration by reading registry configuration** —
  duplicates the algorithm in two components, couples orchestration to hub
  tables/management reads, and breaks the single-owner rule.
- **Granting orchestration's M2M client the general config-read action** —
  broader than needed; the separate `resolveCapability` action plus its
  named-`Client` policy keeps the machine caller to the resolution query.
