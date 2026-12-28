# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` and
> `## For detailed design` — is owned by the **solution-architect** (HLD stage).
> `## Detailed design` is owned by the **technical-designer** (LLD stage).

## Context

See `proposal.md` for motivation and the three spec deltas
(`integration-hub`, `orchestration` and `fulfillment-patterns`) for observable
behavior. What shapes the approach:

- **Delivered foundation (consume as-is):**
  - `integration-hub` (`services/integration-hub`, stack `Galaxy-dev-IntegrationHub`,
    API `/tmf-api/integrationHubManagement/v5`, one `integration_hub.router`
    Lambda): the system registry (`hub_system` + immutable `hub_system_version`
    snapshots that double as the audit trail), mappings, the `/invoke` + `/poll`
    seam, callbacks, SSRF guard, Cedar gating over the management API
    (`manageIntegrationSystem`, `viewIntegrationSystem`, `manageMapping`,
    `viewMapping` granted to the `integrationEngineer` role), Powertools
    idempotency on the shared `galaxy-idempotency` table, and the router's
    route-family dispatch pattern.
  - `orchestration` (`services/orchestration`, stack `Galaxy-dev-Orchestration`,
    API `/tmf-api/processFlowManagement/v4`): the single idempotent plan builder
    (`plan_builder.build_plan_for_service_order`, plan + items + outbox in one
    DSQL transaction, `UNIQUE (service_order_id)` backstop), the event-driven
    plan coordinator, the plan-item durable execution (ADR-0020: named execution
    `<planItemId>-g<generation>-a<attempt>`, one callback per wait carrying
    `result` or `control`, 1-year rollover guard, layered retries), `job` /
    `processFlow` / `falloutTask` TMF701 reads, the audit trail (ADR-0021/0022),
    and the outbox (ADR-0032).
  - `service-catalog` + `packages/fulfillment-dsl`: pattern content is validated
    by one pure DSL module (`galaxy_fulfillment_dsl.validate`,
    `expand`, `canonical`) and stored immutable-once-published (ADR-0006);
    `CallSystemStep` currently requires `system` + `operation` +
    `completionMode` and forbids extra fields (`models.py`, `validate.py` phase 3
    `_REQUIRED["callSystem"]`, phase 4 `known_systems` check); the shared
    expander previews items for both dry run and plan building.
  - AuthN/AuthZ: Cognito JWT handler-side verification in `tmf_handler`, fail-closed
    Cedar decisions through `galaxy_common.policy.authorize` (deny → 403,
    policy-store error → 503, never access), role-keyed policies in the Identity
    stack plus named-`Client` policies in the consuming stack (client id comes
    from `ComponentIdentities`, after Identity — board m-1143/m-1333).
  - Order context sources: `service-ordering` service orders (`relatedParty`
    copied from the product order, item `serviceCharacteristic` produced by
    decomposition characteristic mapping, `productOrderItemId`, `place`);
    `product-ordering` product orders (item `product.productSpecification.id`).
    No site master with a country exists in the delivered base (TMF673/674 in
    `party-account` is a planned baseline), and delivered simulators include
    `cosmos` and `oso` as registered systems.
- **Binding constraints:** AGENTS.md §2.1 (component ownership), §2.2 (one
  durable execution per plan item, no order-level execution), §2.3 (integration
  hub is the only path to external systems; live onboarding by configuration),
  §2.4 (outbox, CloudEvents envelope, layered retry ownership), §5 (Python 3.13,
  API Gateway HTTP API + Lambda, DSQL, Cognito + Verified Permissions,
  Powertools), §7 (us-east-2 only, no VPC/NAT, Free-plan services, idle cost ≈
  $0), §8.1 (TMF630), §8.2 (idempotency), §8.4 (DSQL rules), §8.6 (fail-closed
  authorization).
- **Board resolutions adopted:** m-2844 (resolution and pinning at plan-item
  creation), m-2845 (positive-integer priority unique per capability, exact
  string condition match, zero-condition default rule, per-capability manual
  fallback), m-2846 (manual fallback as a manual task; completion captures data
  and advances the unchanged workflow).
- **m-2847 (red-flag, major, owner solution-architect) and VAL-A2 (minor,
  owner solution-architect):** the orchestration delta assumes a *published*
  pattern whose call step invokes a capability, while the delivered DSL 1.0
  call step requires `system` + `operation` + `completionMode` and forbids
  extra fields; the delivered `fulfillment-patterns` spec only describes
  system-targeted call steps. This HLD resolves both: the DSL/validation/
  contract extension is defined in D3 and ADR-0034, and the HLD concluded that
  a **`fulfillment-patterns` spec delta is required** in this change. That
  delta has since been authored by the product-analyst (ADDED requirements plus
  the MODIFIED `Step kinds carry the fields their kind requires` requirement,
  per m-2941/m-2945/m-2952) and validated by the spec-validator in cycle 2.
- **Advisories noted:** VAL-A1 (sync-only coverage vs `openspec/config.yaml`
  rule 30) — this design follows the proposal Assumptions and the delivered
  precedent: hub routing configuration is sync-only (configuration data, no
  external event source; the delivered hub management API is sync-only) and
  manual-task completion is sync-only (a human action has no asynchronous
  source; delivered fallout actions are sync-only). The spec-validator's
  advisory that the unregistered-capability 400 is undefined on the async
  plan-build path is answered in D4 (delivered permanent-error classification:
  logged TMF-shaped rejection + ack, no plan, no event).

## Goals / Non-Goals

**Goals (design-level):**

- One capability vocabulary, adapter binding and effective-dated routing model
  owned by `integration-hub`, resolved by one pure deterministic function, with
  no new service, stack, API, Lambda, queue, schedule or event type.
- A capability-target call step as an additive form of the delivered
  `callSystem` step — no new step kind, no new workflow engine, `dslVersion`
  1.0, fully backward compatible with existing system-targeted patterns and
  in-flight plans; the DSL/schema/validation/contract surface and dry-run
  preview are defined here (D3, ADR-0034).
- Resolution at **plan-item creation** (plan build or amendment addition),
  pinned on the plan item for its lifetime in typed DSQL columns; exactly one
  resolution instant per plan; existing and past-PONR items never re-resolved.
- A manual fallback that runs the plan item as a `manualTask` with no external
  call, keeps the pattern version, steps, dependencies and timing rules, and
  whose synchronous completion command owns the atomic state transition while
  keeping `completionData` confined to one DSQL column (never logs, events,
  audit values, callback payloads or durable step results).
- Fail-closed authorization for every new operation, reuse of the delivered
  outbox/callback/idempotency/audit machinery, and measurable latency, volume,
  cost, durable-limit and test budgets (D12, HLD NFRs).

**Non-Goals (design-level):**

- No new event type, capability name, event-hub rule or queue; no
  integration-hub events for routing configuration (proposal).
- No UI screen, MCP tool or ADK agent in this change (proposal); the API and
  `manualTask` read shapes are the seam for the later Studio screens/agents.
- No simulator change; existing Cosmos/OSO simulators act as the registered
  systems behind adapters, and a second vendor adapter is registered against an
  already-registered system/operation.
- No schema-based `completionData` validation, capability-level compensation,
  adapter execution semantics for partial success/throttling, manual-adapter
  reporting, or active-only vendor reference-data validation (proposal Out of
  scope; roadmap #7/#24/OM-TTM-12).
- No change to existing requirements, tables' existing column semantics,
  existing Cedar policy texts, existing event type names, existing hub routes or
  existing orchestration command/read semantics.
- No `## Detailed design`: DDL, exact contract schemas, step-level durable code
  and test cases are listed as questions under "For detailed design".

## Decisions

Full rationale, alternatives rejected and consequences for D1–D3 are in
**ADR-0034** (`docs/adr/0034-capability-targeted-call-steps-additive-dsl-form.md`),
**ADR-0035** (`docs/adr/0035-capability-registry-and-effective-dated-routing-in-integration-hub.md`)
and **ADR-0036**
(`docs/adr/0036-orchestration-pins-capability-routing-manual-task-completion.md`).
Summary:

- **D1 — The capability registry, adapters and routing rules live in
  `integration-hub`** as three Galaxy-extension TMF630 resource families
  (`capability`, `capabilityAdapter`, `capabilityRoute`) plus one side-effect-free
  resolution query on the existing management API base
  (`/tmf-api/integrationHubManagement/v5`), served by the existing router
  Lambda. No new service, stack, API, function or event. *(ADR-0035)*
- **D2 — Routing storage and resolution:** DSQL tables `hub_capability`,
  `hub_capability_adapter`, `hub_capability_route` (current head) and
  `hub_capability_route_version` (immutable versions, append-only, doubling as
  the audit trail — the delivered `hub_system_version` precedent). Typed
  columns for every filtered/sorted/compared field (`capability_name`,
  `system_id`, `operation`, `adapter_id`, `priority`, `effective_from`,
  `effective_to`); `conditions` is `jsonb` and never filtered or sorted in SQL
  (evaluated by the pure Python matcher). `UNIQUE (name)` on capabilities,
  `UNIQUE (capability_name, priority)` and CHECKs (`priority > 0`,
  `effective_to IS NULL OR effective_to > effective_from`, adapter kind) on
  routes; `CREATE INDEX ASYNC` for collection filters and the effective-window
  lookup. Resolution: half-open window `effective_from <= instant < effective_to`,
  every declared condition exact-string-matched against the context (absent
  attribute matches only rules not declaring it; `{}` matches every context),
  smallest priority wins (unique per capability ⇒ unique winner), no match ⇒
  built-in per-capability manual adapter (`adapterKind: manual`, no ids). Pure,
  deterministic, no write, no target call, no event; **no read cache** (direct
  DSQL read at the instant, so effective-dated changes take effect with no
  deploy and nothing to invalidate). Route create/patch writes head + new
  immutable version + actor/changed-fields audit in one OCC-guarded transaction;
  `capability` is immutable on patch (400). *(ADR-0035)*
- **D3 — Capability-targeted call step as an additive form of the delivered
  `callSystem` step** (resolves m-2847 / VAL-A2): keep `kind: "callSystem"` and
  allow exactly one of two target forms — the delivered system form (`system` +
  `operation` + `completionMode`, optional `pollInterval`) or the new capability
  form (`capability` lowerCamelCase, optional `mappingId`/`parameters`; no
  `system`/`operation`/`completionMode`/`pollInterval` — the resolved adapter's
  registered operation supplies target and completion mode). Declaring both or
  neither is a 400 naming the step/field. Common fields (`id`, `name`,
  `dependsOn`, `retryPolicy`, `timeout`, `jeopardyAfter`, `ponr`,
  `compensatedBy`) are unchanged and apply identically to capability steps and
  their manual fallback. **Save-time validation is syntax and exclusivity only**
  — capability names are *not* checked against the registry at pattern save/publish
  (otherwise the orchestration delta's "published pattern with unregistered
  capability → 400 at plan building" scenario would be unreachable, and pattern
  authoring would be coupled to registry state); registry-membership validation
  happens at resolution at plan-item creation. Dry run previews a capability
  step **unresolved** (carries the `capability` attribute; no hub call; stays
  pure and side-effect-free per ADR-0006 #5). `dslVersion` stays `1.0` (additive,
  backward compatible; breaking DSL changes still bump it per ADR-0006). Shared
  implementation in `packages/fulfillment-dsl` (models/validation/canonical/
  expander) plus the service-catalog step schema in
  `contracts/openapi/service-catalog.yaml`; service-catalog save/dry-run and
  orchestration plan build/execution consume the same library. **A
  `fulfillment-patterns` spec delta is required** for the new observable
  behavior (capability form, exclusivity, backward compatibility, save-time vs
  plan-build validation, dry-run preview) — authored by the product-analyst
  (ADDED requirements plus the MODIFIED `Step kinds carry the fields their kind
  requires` requirement) and validated by the spec-validator before LLD
  (m-2941/m-2945/m-2952). *(ADR-0034)*
- **D4 — Resolution and pinning at plan-item creation (orchestration):** the
  shared plan builder derives the order context per service order item (D5),
  captures **one resolution instant per plan build** (the plan creation instant,
  passed explicitly as `instant` so every item of one plan resolves against the
  same effective window), calls the hub resolution query once per distinct
  `(capability, context)` pair, and persists the pinned target as typed nullable
  columns on `orchestration_plan_item`: `capability_name`, `adapter_kind`
  (`automated`|`manual` via text+CHECK), `adapter_id`, `routing_rule_id`,
  `resolved_system_id`, `resolved_operation`, `resolved_completion_mode`,
  `resolved_at` (no backfill; fixed-system/other steps leave them null). The
  builder short-circuits on an existing plan for the service order **before any
  resolution**, so a re-submitted sync trigger returns the original plan without
  a second resolution (the `UNIQUE (service_order_id)` constraint stays the
  backstop). Unregistered capability (hub 404) → TMF-shaped 400 naming the
  capability, raised before the transaction: no plan, no outbox row, no event;
  on the async path (coordinator consuming `ServiceOrderCreateEvent`) the
  delivered permanent-`TmfApiError` classification logs the TMF-shaped rejection
  and acks (no redelivery, no plan, no event). Hub unavailable/timeout/5xx →
  transient: sync path 503 TMF-shaped; async path transient exception → SQS
  redelivery; no partial plan, no event. **Amendments:** items added by an
  accepted amendment resolve at the amendment instant (before the revision
  transaction, same derivation and error mapping); existing items — including
  amended-in-place items — keep their pinned routing, and past-PONR in-place
  changes remain rejected with the pinned routing unchanged. Pinned columns are
  written only by the plan-item insert path (build and amendment-add) and are
  never recomputed on retry, rollover, fallout retry or execution restart.
  Fixed-system call steps behave exactly as delivered (no capability columns).
  *(ADR-0036)*
- **D5 — Order context derivation (design decision; the vendor carrier was
  named a design decision by the spec validator):** per service order item —
  `customerId` = the service order `relatedParty` entry with `role == "customer"`
  (`id`); `productSpecificationId` = the referenced product order item's
  `product.productSpecification.id` (keyed by the item's `productOrderItemId`;
  one product-ordering read per plan build/amendment when capability steps
  exist); `region` = the service order item's `serviceCharacteristic` named
  `country` (expected ISO 3166-1 alpha-2; no site master exists in the delivered
  base); `vendor` = the service order item's `serviceCharacteristic` named
  `vendor` (non-empty string). An absent attribute is **omitted** from the
  context, so it matches only rules not declaring it (proposal Assumption).
  Characteristic names are constants in orchestration configuration (LLD pins
  the names). Values are matched exactly (case-sensitive) by the hub.
  *(ADR-0036)*
- **D6 — Manual fallback execution:** adapter kind `manual` → the plan item
  runs as a manual task and calls no external system. The durable execution
  creates `orchestration_manual_task` (state `open`, capability, plan-item,
  order and site refs, the order item's characteristics snapshot) and moves the
  item `running → waiting`, writes the audit entry and the single
  `PlanItemStateChangeEvent` (waiting; payload names capability and adapter
  kind) outbox row in one transaction; then waits on the existing callback
  primitive with the pattern step's `jeopardyAfter`/`timeout` (no polling —
  nothing to poll) and the 1-year rollover guard (rollover re-enters the wait
  without a second task or event). Jeopardy threshold → `PlanJeopardyRaisedEvent`;
  timeout → item fallout + manual task cancelled + fallout task +
  `PlanItemFalloutEvent`; pre-PONR cancellation → coordinator's existing cancel
  control callback drives the execution to cancel the manual task in the same
  transaction as the item's cancelled/compensated transition; past PONR → item
  not cancelled, reported, manual task remains open and completable.
  *(ADR-0036)*
- **D7 — Manual task completion command:** synchronous
  `POST /manualTask/{id}/completion` (`Idempotency-Key` required, matching
  delivered orchestration commands; `orchestrationCommand` authorization;
  401/403/400/404/409 per the delta). The **command owns the atomic transition**:
  one OCC-guarded DSQL transaction completing the task and the item, storing
  `completion_data` (non-empty JSON object, size-bounded) on the plan-item row,
  writing audit entries (state changes only — no completion-data value) and
  exactly one `PlanItemStateChangeEvent` (completed; no completion data) outbox
  row; publish post-commit; then signal the waiting execution through the
  existing callback primitive with a minimal result-kind payload carrying **no
  completion data**. The execution on wake re-reads the item state (a step) and
  finalizes as a no-op when already completed (no second event/transition); if
  the signal is lost, the committed row and event stay authoritative — the
  coordinator advances dependents from the event and the execution re-checks
  item state before raising jeopardy/falling out. Completion data exists only
  in `orchestration_plan_item.completion_data` (jsonb, never indexed, never
  logged, never in events/audit old-new values/callback payloads/step results)
  and is returned only by authorized plan-item reads. Duplicate key → original
  result; different key on a non-open task → 409; rejects publish nothing; no
  async entry (proposal Assumption). *(ADR-0036)*
- **D8 — Authorization (fail closed):** additive Cedar actions
  `manageCapabilityRouting` (capability/adapter/route mutations),
  `viewCapabilityRouting` (capability/adapter/route config reads) and
  `resolveCapability` (resolution query); entity types `Capability`,
  `CapabilityAdapter`, `CapabilityRoute`, `ManualTask`. Identity stack adds two
  role policies for `integrationEngineer` (User only; admin rides the delivered
  `adminFullAccess` blanket); the IntegrationHub stack adds one named-`Client`
  policy permitting **only orchestration's M2M client** the `resolveCapability`
  action (least privilege for the plan-build seam; the client id is already a
  stack prop, so no CFN cycle). The existing `integrationEngineerIntegrationHubAccess`
  policy text is left unchanged. Manual-task reads use the existing
  `viewOrchestrationData` and completion uses the existing `orchestrationCommand`
  action, with `ManualTask` added to their schema `appliesTo`; customer-project-manager
  holds neither. Deny → 403, policy-store error → 503, both TMF-shaped, nothing
  changed. *(ADR-0035, ADR-0036)*
- **D9 — Idempotency:** capability, adapter and route creation require
  `Idempotency-Key` on the shared `galaxy-idempotency` table via the delivered
  Powertools gateway (principal-scoped; replay returns original status and
  resource identity, no second entry/version; failed commands do not consume the
  key). Unique constraints are the race-safe backstop (capability name → 409,
  route priority per capability → 409, duplicate sync trigger → original plan
  via pre-check + `UNIQUE (service_order_id)`). *(ADR-0035, ADR-0036)*
- **D10 — Events and outbox:** **no new event types**; integration-hub publishes
  nothing for capability/adapter/route configuration (versioning + audit records
  instead). Orchestration reuses `PlanItemStateChangeEvent` (waiting and
  completed), `PlanItemFalloutEvent` and `PlanJeopardyRaisedEvent` with additive
  payload fields (capability, adapterKind, manualTaskId), through the existing
  transaction outbox (`orchestration_outbox`), `assert_no_secrets` and
  post-commit publish with absorbed failure + sweeper. Rejected commands and
  plan-build rejections write no outbox row. *(ADR-0036)*
- **D11 — Contracts touched (additive only):**
  `contracts/openapi/integration-hub.yaml` (capability, capabilityAdapter,
  capabilityRoute, resolution query), `contracts/openapi/orchestration.yaml`
  (job resolved-routing + completionData fields, `manualTask` resource,
  completion command), `contracts/openapi/service-catalog.yaml` (capability call
  step variant), `contracts/asyncapi/orchestration.yaml` (additive payload
  fields); `contracts/asyncapi/integration-hub.yaml` unchanged (no new hub
  events). No new simulator, UI, MCP tool or agent.
- **D12 — Measurable budgets, recovery and test criteria** are stated in the HLD
  (NFRs, Security, Test criteria); no new always-on or hourly-charged resource
  is introduced (idle cost stays ≈ $0).

## Risks / Trade-offs

- **[`fulfillment-patterns` spec delta]** The HLD concluded a delta was
  required (D3/ADR-0034) beyond the roadmap's two capabilities → Resolved: the
  product-analyst wrote the `fulfillment-patterns` delta (ADDED requirements
  plus the MODIFIED `Step kinds carry the fields their kind requires`
  requirement, per m-2941/m-2945/m-2952) and the spec-validator validated it in
  cycle 2; this design and the LLD carry the schema/validation/contract
  extension; archive confirms the delta remains in the change.
- **[A published pattern with an unregistered capability is unbuildable]** By
  design (save-time validation is syntax-only, D3) → Mitigation: plan building
  returns a TMF-shaped 400 naming the capability, stores no plan and publishes
  no event (sync), and logs + acks the permanent rejection (async); the service
  order simply has no plan until the capability is registered or the pattern is
  corrected. No automatic retry, so no redelivery storm. Accepted trade for
  authoring-decoupling and scenario reachability.
- **[Hub on the plan-build critical path]** Each distinct `(capability, context)`
  costs one sync hub call → Mitigation: one instant per plan, dedupe identical
  pairs, bounded 5 s read timeout, transient classification (503 sync / SQS
  redelivery async), no in-request retries, and hub availability matches the
  platform. At showcase volumes the added cost is milliseconds per call.
- **[Order-context carriers are conventions, not a master data model]** `country`
  and `vendor` are service-order-item characteristics (no site master or vendor
  API in the delivered base) → Mitigation: fixed, documented keys; absent
  attribute matches only rules not declaring it (falls back to manual rather
  than mis-routing); replacing the carrier with a site master / vendor registry
  later changes only orchestration's context builder, not the routing contract;
  active-only vendor validation and ISO country validation are deferred by
  proposal scope. Residual: an order omitting `country`/`vendor` cannot match
  rules that declare them and may become a manual task — visible, not silent.
- **[Exact string matching is case-sensitive]** `vendor=acme` ≠ `ACME` →
  Mitigation: documented; routing rules are authored to the vocabulary values
  (case-sensitive exact equality is the spec's wording); operators can add a
  lower-priority default rule to avoid unintentional manual fallback.
- **[Adapter pointing at a soft-deleted system]** Adapter save validates the
  system is registered; a later soft delete of the system does not cascade →
  Mitigation: documented; resolution still returns the adapter and the invoke
  fails cleanly through the delivered hub classification; operators close the
  route with `effectiveTo` or open a follow-on change. Not re-validated at
  resolution (would add a second lookup and surprise semantics).
- **[Two writers on a manual-task item state]** Completion command and durable
  execution can both touch the item → Mitigation: the command owns the guarded
  `waiting → completed` transition and the single completed event; the execution
  finalizes as a guarded no-op and re-reads item state before any timer fires;
  tests cover lost callback, duplicate key and concurrent wake.
- **[Completion data is business-confidential]** Serial numbers/circuit IDs are
  stored to advance the workflow → Mitigation: one DSQL `jsonb` column, never
  indexed, size-bounded, excluded from logs, events, audit old/new values and
  callback/step-result payloads; read access limited by the existing
  orchestration-read authorization (order operations and integration engineers;
  customer-project-manager denied); LLD pins redaction/logging tests.
- **[Route count per capability grows]** Resolution loads current effective
  routes for the capability and matches in Python → Mitigation: NFR budget
  (≤ 100 routes per capability); the SQL prefilter is on indexed typed columns
  (`capability_name`, `effective_from`, `effective_to`); beyond budget, add an
  indexed priority prefilter in a later change.
- **[Sync-only configuration and completion]** VAL-A1 advisory → Accepted:
  config changes are data (effective-dated), not events; human completion has no
  asynchronous source and follows the delivered operator-action precedent; the
  handler seam keeps a future async entry open without rework.
- **[Manual fallout edge]** On step timeout the item becomes fallout and the
  outstanding manual task is cancelled; a fallout retry starts a fresh attempt
  and a fresh manual task → Accepted: keeps "one actionable task per item" and
  reuses delivered fallout actions; the alternative (completing a task on a
  fallout item) would bypass fallout resolution. LLD pins the state machine and
  tests.
- **[Cedar schema drift]** Validation mode is OFF in the policy store →
  Mitigation: schema entries added for the new actions/entity types (as the
  delivered notification-service fix did); deploy smoke proves the decisions
  (orchestration M2M accepted on resolution, integration engineer accepted, CPM
  denied 403, VP outage 503), per the m-0015 lesson.

## Migration Plan

All changes are **additive**; no existing table semantics, route, policy text,
event type name or pattern behavior changes.

1. **`packages/fulfillment-dsl`:** add the capability-target form to the call
   step model/validation/canonicalization/expander (D3/ADR-0034), keeping the
   delivered system-target form and all existing tests green; new unit tests for
   the form, exclusivity and backward compatibility.
2. **`service-catalog`:** accept the new form in pattern save/dry run through
   the shared library; update the OpenAPI step schema. No storage change.
3. **Identity stack:** additive Cedar schema entries (three actions +
   `Capability`/`CapabilityAdapter`/`CapabilityRoute`/`ManualTask` entity types)
   and two additive `integrationEngineer` role policies (D8). Existing policy
   texts untouched. Deploy first (every consuming stack depends on it).
4. **`integration-hub`:** new route families + resolution query in the existing
   router Lambda and management API; DSQL migrations for the four tables +
   async indexes via the existing migrations custom resource; one additive
   named-`Client` Cedar policy (`resolveCapability` for orchestration's M2M
   client — the stack already receives `orchestrationM2mClientId`). No seed, no
   event-hub, no `hub_caller`, no receiver, no connector change.
5. **`orchestration`:** DSQL migrations — nullable routing columns on
   `orchestration_plan_item`, the `orchestration_manual_task` table + indexes,
   audit CHECK additions for the new entity type/actions; plan builder context
   derivation + resolution + pinning; amendment-add resolution; durable
   execution capability target + manual wait; `manualTask` reads and completion
   command in the existing router Lambda; `job` read additions; additive
   AsyncAPI payload fields. No new Lambda, queue, schedule or function.
6. **Contracts/clients:** update the four contract files, Redocly-clean, regenerate
   `packages/api-clients`.
7. **Deploy & verify (dev, us-east-2, profile `aws-toolkit`):** stack order
   Identity → IntegrationHub → (ServiceCatalog, Orchestration); existing
   migrations CR applies the new steps; `cdk-nag` clean; deploy smoke proves the
   Cedar decisions and that the orchestration M2M resolution query and the
   integration-engineer CRUD work while a CPM is denied; run the change's demo
   script (capability + two adapters + effective-dated rules → order resolves
   contract add-on per vendor → capability with no route becomes a manual task →
   completion advances dependents → in-flight item keeps routing after a new rule
   takes effect → next order picks the new adapter with no deploy → fixed-system
   pattern unchanged).
8. **Rollback:** additive migrations are backward compatible (new columns
   nullable, new tables unused by old code); the DSL form is additive so old
   documents remain valid; no data migration needed. A rollback of the hub
   routes simply leaves capability steps unbuildable (400); regenerate contracts
   accordingly. Dev teardown stays `cdk destroy`.
9. **No seeds/defaults:** no default capabilities or routing rules are seeded
   (routing is configuration created through the API, demo-driven); delivered
   simulator definitions and system registry seeds are unchanged.

## Open Questions

- Whether the `country`/`vendor` characteristic key convention is later promoted
  to configuration or to a site/vendor master (roadmap #22, #1/#2) — can be
  answered later without changing the routing contract or this design; the
  context builder is the single seam.
- Whether a future Studio dry run should resolve capability targets against a
  sample context (side-effect-free resolution) — deferred; the resolution query
  already makes such a preview possible without spec change.
- Whether manual-task volume/aging reporting (OM-TTM-12, roadmap) reads the
  `orchestration_manual_task` table directly or a projection — deferred; the
  table carries typed `state`/`created_at`/`completed_at` columns to support
  either.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. No new external
system, no new simulator, no new stack, API, Lambda or event type. The
integration-hub stack gains routes, tables and one Cedar policy; the
service-catalog stack gains DSL acceptance; the orchestration stack gains
columns, one table, routes and execution behaviour; `identity-access` (the
Identity stack policy store) gains additive actions/policies.

```mermaid
flowchart LR
    subgraph Callers["Callers"]
        IE["🛠️ Integration engineer<br/>Cognito JWT · integrationEngineer role"]
        OPS["🛠️ Order operations<br/>Cognito JWT · orderOperations role"]
        VIEW["🔎 Hub read caller<br/>Cognito JWT"]
        OM2M["🤖 orchestration M2M client<br/>client-credentials token"]
    end

    subgraph HUB["☁️ Galaxy-dev-IntegrationHub — existing stack"]
        HAPI["🌐 integrationHubManagement API<br/>/tmf-api/integrationHubManagement/v5<br/>[new] capability · capabilityAdapter · capabilityRoute · resolution"]
        HFN["🧩 integration_hub.router Lambda<br/>[new] capability routing module"]
        HSEAM["🔌 /invoke · /poll seam<br/>delivered · unchanged"]
        HDB[("🗄️ [new] hub_capability · hub_capability_adapter<br/>[new] hub_capability_route + _version<br/>delivered hub_system + _version")]
    end

    subgraph ORCH["☁️ Galaxy-dev-Orchestration — existing stack"]
        OAPI["🌐 processFlowManagement API<br/>/tmf-api/processFlowManagement/v4<br/>[new] manualTask resource + completion<br/>job reads gain resolved routing"]
        OFN["🧩 orchestration.router Lambda<br/>reads · commands · [new] manualTask"]
        COORD["🎼 plan coordinator Lambda<br/>delivered"]
        PB["📐 plan builder<br/>[new] context · resolution · pinning"]
        DUR["⚙️ plan-item durable execution<br/>[new] capability target + manual wait"]
        OHUB["🔌 hub client<br/>[new] resolution query · delivered invoke/poll"]
        ODB[("🗄️ [new] orchestration_manual_task<br/>orchestration_plan_item + [new] routing/completion columns<br/>delivered plan · fallout · audit · outbox")]
    end

    subgraph SC["☁️ Galaxy-dev-ServiceCatalog — existing stack"]
        SFN["🧩 service_catalog.router Lambda<br/>pattern save + dry run"]
        DSL["📦 galaxy_fulfillment_dsl<br/>[new] capability call form"]
        SDB[("🗄️ delivered service_pattern · service_dry_run")]
    end

    subgraph PLATFORM["Delivered platform — consumed as-is"]
        COG["🔑 Cognito user pool + M2M clients"]
        VP["🛡️ Verified Permissions<br/>[new additive actions + policies]"]
        DSQL[("🗄️ shared Aurora DSQL cluster")]
        IDEM[("⚡ galaxy-idempotency DynamoDB")]
        EHUB["🔌 event-hub publish boundary + outbox sweeper"]
        BUS[["📨 EventBridge bus galaxy-events"]]
        SO["🧮 service-ordering API"]
        PO["📥 product-ordering API"]
        SIM["📡 Cosmos / OSO simulators<br/>registered systems · unchanged"]
        PROJ["📊 delivered projections<br/>project-management · order status"]
    end

    IE -->|CRUD routing config| HAPI
    VIEW -->|reads + resolution| HAPI
    OM2M -->|resolution query · M2M| HAPI
    OPS -->|manualTask reads + completion| OAPI
    HAPI --> HFN
    HFN -->|JWT verify| COG
    HFN -->|IsAuthorized fail closed| VP
    HFN -->|idempotency| IDEM
    HFN -->|SQL via IAM token| HDB
    HDB --- DSQL
    OAPI --> OFN
    OAPI --> COORD
    OFN -->|JWT verify + Cedar| COG
    OFN --> VP
    OFN -->|SQL| ODB
    ODB --- DSQL
    COORD --> PB
    PB -->|service order read| SO
    PB -->|product spec read| PO
    PB -->|resolution query M2M| HAPI
    COORD -->|async invoke qualified ARN| DUR
    DUR --> OHUB
    OHUB -->|GET resolution query| HAPI
    OHUB -->|POST /invoke · /poll| HSEAM
    HSEAM -->|vendor-shaped call| SIM
    SFN --> DSL
    SFN --> SDB
    SDB --- DSQL
    PB -->|expand pattern| DSL
    DUR -->|expand/pinned step| DSL
    COORD --> EHUB
    OFN --> EHUB
    DUR --> EHUB
    EHUB -->|PutEvents| BUS
    BUS -->|item/plan events| COORD
    BUS -->|order/item events| PROJ

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    class HDB,ODB,DSL new
    class HAPI,HFN,HSEAM,OAPI,OFN,COORD,PB,DUR,OHUB,SFN,SDB,COG,VP,DSQL,IDEM,EHUB,BUS,SO,PO,SIM,PROJ existing
```

`HAPI`/`HFN` and `OAPI`/`OFN` are the delivered router Lambdas with
**additional routes** (no new Lambda). `PB` (plan builder) is the shared module
called by the sync trigger handler and by the coordinator's async branch; `DUR`
is the delivered plan-item durable function. `OM2M` reuses orchestration's
existing M2M client/token provider (the hub management API's audience already
includes caller M2M client ids). Everything stays in `us-east-2`, no VPC (DSQL
via IAM auth token from the Lambdas).

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `integration-hub` **[new routes + tables]** | `capability` (create/read/list), `capabilityAdapter` (create/read/list), `capabilityRoute` (create/read/list filtered by capability/merge-patch/versions read), validation, immutable route versions + audit, idempotent creation, deterministic resolution query + per-capability manual fallback | Galaxy extensions in TMF630 style under TMF652/TMF640 southbound registry base `/tmf-api/integrationHubManagement/v5`: `capability`, `capabilityAdapter`, `capabilityRoute`, resolution query (`GET`) | `integration-hub` |
| `packages/fulfillment-dsl` **[additive]** | Capability-target `callSystem` form: models, pure validation (syntax/exclusivity), canonicalization, expander preview attributes — shared by service-catalog and orchestration (ADR-0006 #2) | — (shared library) | `fulfillment-patterns` (DSL) |
| `service-catalog` **[validation acceptance]** | Accept the capability form at pattern save and dry run; preview capability items unresolved; existing system-targeted patterns unchanged | TMF633 pattern resources under `/tmf-api/serviceCatalogManagement/v5` (step schema updated) | `service-catalog` |
| `orchestration` — plan builder **[new logic]** | Derive order context, resolve capability items at plan-item creation through the hub (one instant per plan), pin typed routing columns, reject unregistered capability (400 sync / permanent-log-ack async), transient failure handling, amendment-added resolution, pre-check for idempotent re-submission | TMF701 `processFlow` / `job` under `/tmf-api/processFlowManagement/v4` (build trigger, amendment) | `orchestration` |
| `orchestration` — durable execution **[new logic]** | Read pinned target for capability steps (fallback to step fields for fixed-system items), create/await manual task, jeopardy/timeout/fallout/cancellation/rollover for manual waits, complete/finalize handshake with the completion command | TMF701 `job` state changes (internal execution) | `orchestration` |
| `orchestration` — reads/commands **[new routes]** | `manualTask` resource reads (`GET /manualTask`, `GET /manualTask/{id}`) under orchestration-read authorization; completion command `POST /manualTask/{id}/completion` under orchestration-command authorization; job reads expose capability/adapter/routing/manualTaskId/completionData | TMF701 `Job` Galaxy-extension fields + Galaxy-extension `manualTask` resource and completion command | `orchestration` |
| `orchestration` — coordinator **[unchanged]** | Starts eligible items (including capability/manual items), advances dependents on item completion events, cancellation control callbacks; no new trigger type | TMF701 | `orchestration` |
| `identity-access` (Identity stack) **[additive policies/schema]** | Cedar actions `manageCapabilityRouting`, `viewCapabilityRouting`, `resolveCapability`; entity types `Capability`, `CapabilityAdapter`, `CapabilityRoute`, `ManualTask`; integration-engineer role policies; `ManualTask` added to `viewOrchestrationData`/`orchestrationCommand` appliesTo | TMF672-shaped roles/permissions | `identity-access` |
| `integration-hub` stack **[additive policy]** | Named-`Client` policy permitting only orchestration's M2M client `resolveCapability` | — | `identity-access` |
| `event-hub` (delivered) | Publish boundary, envelope validation, bus delivery, outbox sweeper — **zero change** (existing outbox table and event types) | TMF688 | `event-hub` |
| `product-ordering`, `service-ordering` (delivered) | Read-only context sources (product specification id; service order `relatedParty`/characteristics); **zero change** | TMF622 / TMF641 (reads) | — |
| `simulators/cosmos`, `simulators/oso` (delivered) | Registered systems behind adapters; second vendor adapter is configuration only; **zero change** | — | `simulators` |
| UIs, agents, MCP tools | **None in this change**; API reads and `manualTask` resource are shaped for the later Studio routing/task views and MCP tools | — | `studio`, `ai-agents` (seam only) |

### Key flows

No new durable execution type: the delivered plan-item durable function gains a
capability target path and a manual-task wait path. The sync path covers
routing configuration/resolution and sync plan building; the async path covers
the coordinator and the plan-item durable executions; the failure path lists
the guard rails.

**Flow 1 — Sync path: routing configuration, versioning/audit and the
resolution query (integration-hub).**

```mermaid
sequenceDiagram
    participant IE as 🛠️ Integration engineer
    participant API as 🌐 integrationHubManagement API
    participant FN as 🧩 integration-hub Lambda
    participant VP as 🛡️ Verified Permissions
    participant IDEM as ⚡ galaxy-idempotency
    participant DB as 🗄️ DSQL hub tables

    IE->>API: POST /capability + JWT + Idempotency-Key<br/>{name: "activateService", description}
    API->>FN: proxy (X-Correlation-Id)
    FN->>FN: verify JWT
    FN->>VP: IsAuthorized manageCapabilityRouting (fail closed)
    alt denied / VP error
        FN-->>IE: 403 or 503 TMF Error, nothing stored
    end
    FN->>IDEM: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>IE: original 201 + same capability id
    end
    FN->>FN: validate lowerCamelCase name (400 naming the value)
    FN->>DB: INSERT hub_capability (UNIQUE name)
    alt duplicate name
        DB-->>FN: unique violation
        FN-->>IE: 409 TMF Error naming activateService
    end
    FN-->>IE: 201 + Location + id/href/@type/name

    IE->>API: POST /capabilityAdapter {capability, systemId, operation}
    FN->>VP: IsAuthorized manageCapabilityRouting
    FN->>DB: load capability + hub_system (deleted_at IS NULL)
    alt unregistered capability/system/operation
        FN-->>IE: 400 TMF Error naming the offending field/value, nothing stored
    end
    FN->>DB: INSERT hub_capability_adapter
    FN-->>IE: 201 + id/href/@type

    IE->>API: POST /capabilityRoute<br/>{capability, conditions {vendor: ACME, region: US}, priority 10,<br/>adapterId, effectiveFrom: 2026-12-01T00:00:00Z}
    FN->>FN: validate condition keys/values, priority, adapter belongs to capability,<br/>effective window (effectiveTo after effectiveFrom)
    FN->>DB: one Tx: INSERT hub_capability_route (head v1, UNIQUE capability+priority)<br/>+ INSERT hub_capability_route_version v1 (actor, timestamp, changedFields)
    alt duplicate priority for the capability
        DB-->>FN: unique violation
        FN-->>IE: 409 TMF Error naming the conflicting rule
    end
    FN-->>IE: 201 + rule id, priority 10, conditions, window

    IE->>API: PATCH /capabilityRoute/route-1 (merge-patch)<br/>{conditions: {...}, effectiveTo: 2027-01-01T00:00:00Z}
    FN->>FN: reject capability patch (400 naming capability)
    FN->>DB: one Tx: update head to v2 + INSERT version v2 (changed fields, actor, ts)
    FN-->>IE: 200 v2, v1 remains readable at /capabilityRoute/route-1/versions

    IE->>API: GET /capabilityResolution (capability=activateService, vendor=ACME, region=US, instant=2026-12-15T10:00:00Z)
    FN->>VP: IsAuthorized resolveCapability (fail closed)
    FN->>DB: SELECT current route heads WHERE capability=... AND effective_from at or before instant<br/>AND (effective_to IS NULL OR instant before effective_to)
    FN->>FN: exact-match every declared condition (AND), smallest priority wins,<br/>no match -> built-in manual adapter
    FN-->>IE: 200 {capability, instant, adapterKind: automated, adapterId,<br/>routingRuleId, systemId, operation} or {adapterKind: manual}
    Note over FN,DB: no write, no target call, no event, unregistered capability 404,<br/>malformed instant/context attribute 400
```

**Flow 2 — Sync path: plan build resolves and pins capability routing
(orchestration).** The same shared builder serves the async branch.

```mermaid
sequenceDiagram
    participant C as 🔐 Sync caller
    participant FN as 🧩 orchestration.router Lambda
    participant PB as 📐 plan builder
    participant SO as 🧮 service-ordering API
    participant PO as 📥 product-ordering API
    participant SC as 🗂️ service-catalog API
    participant HUB as 🌐 integration-hub resolution
    participant DB as 🗄️ orchestration DSQL
    participant EH as 🔌 event-hub publish boundary

    C->>FN: POST /planBuildingTrigger (so-1) + JWT + Idempotency-Key
    FN->>FN: verify JWT, IsAuthorized orchestrationCommand (fail closed)
    FN->>FN: IdempotencyGateway (replay -> original result)
    FN->>PB: build_plan_for_service_order(so-1)
    PB->>DB: pre-check: plan exists for so-1?
    alt plan exists (re-submission / duplicate event)
        PB-->>FN: original plan + items (created=false) — NO second resolution
        FN-->>C: original plan
    end
    PB->>SO: GET serviceOrder/so-1
    PB->>PO: GET productOrder (once, if any capability step)
    PB->>SC: resolve published pattern per service order item
    PB->>PB: expand with galaxy_fulfillment_dsl (capability steps keep capability attr)
    PB->>PB: derive context per item: customer (relatedParty role=customer),<br/>productSpecificationId, region (characteristic country),<br/>vendor (characteristic vendor), capture ONE resolutionInstant
    loop each distinct (capability, context) pair
        PB->>HUB: GET /capabilityResolution with capability, vendor, productSpecificationId,<br/>region, customerId, instant=resolutionInstant (M2M)
        alt 404 unregistered capability
            PB-->>FN: TMF 400 naming the capability, no plan, no outbox row, no event
            FN-->>C: 400 TMF Error
        else hub unavailable / timeout / 5xx
            PB-->>FN: transient failure
            FN-->>C: 503 TMF Error (caller retries, idempotent)
        else 200 automated / manual
            HUB-->>PB: {adapterKind, adapterId?, routingRuleId?, systemId?, operation?}
        end
    end
    PB->>DB: one Tx: INSERT orchestration_plan (UNIQUE service_order_id)<br/>+ items with pinned typed columns (capability_name, adapter_kind, adapter_id,<br/>routing_rule_id, resolved_system_id, resolved_operation,<br/>resolved_completion_mode, resolved_at) + audit + outbox OrchestrationPlanCreateEvent
    DB-->>PB: committed
    PB->>EH: publish outbox row (absorbed failure, sweeper recovers)
    PB-->>FN: plan + items (created=true)
    FN-->>C: 201 plan (pattern version/steps unchanged, fixed-system items report no capability)
```

**Flow 3 — Async path: coordinator, durable execution for an automated
capability target, callback and dependents.**

```mermaid
sequenceDiagram
    participant Q as 📨 SQS queue (event-hub delivery)
    participant CO as 🎼 plan coordinator
    participant PB as 📐 plan builder
    participant HUB as 🌐 integration-hub resolution
    participant DUR as ⚙️ plan-item durable execution
    participant SEAM as 🔌 hub /invoke seam
    participant EXT as 📡 registered system (simulator or live)
    participant DB as 🗄️ orchestration DSQL
    participant EH as 🔌 outbox + bus
    participant CO2 as 🎼 coordinator (advance)

    Q->>CO: galaxy.service-ordering.ServiceOrderCreateEvent (so-1)
    CO->>CO: dedupe claim (eventId), transient -> redelivery
    CO->>PB: plan build (Flow 2: context + resolution at build instant + pin)
    PB->>HUB: resolution queries (one per distinct capability+context)
    HUB-->>PB: automated target {adapterId, routingRuleId, systemId, operation}
    PB->>DB: Tx plan + items + outbox -> publish OrchestrationPlanCreateEvent
    CO->>DB: advance: mark ready items running (state guard) + outbox
    CO->>DUR: async invoke qualified ARN<br/>execution name itemId-g-gen-a-attempt
    DUR->>DUR: load-context step: item + plan + pattern version + step,<br/>adapter_kind automated -> take pinned resolved_system_id /<br/>resolved_operation / resolved_completion_mode
    DUR->>SEAM: POST /invoke {systemId: pinned, operation: pinned, payload,<br/>idempotencyKey: itemId-a-attempt, callbackId}
    SEAM->>EXT: vendor-shaped call (SSRF guard, auth, mapping)
    EXT-->>SEAM: accepted + externalRef
    SEAM-->>DUR: accepted (correlation stored)
    DUR->>DUR: wait_for_callback (jeopardyAfter) -> poll fallback -> timeout,<br/>1-year rollover guard (state persisted, g+1 fresh execution)
    EXT->>SEAM: signed completion callback (HMAC / OAuth)
    SEAM->>DUR: complete durable callback {kind: result}
    DUR->>DB: complete-item Tx: item completed + audit + outbox PlanItemStateChangeEvent<br/>(payload adds capability, adapterKind, manualTaskId?)
    DB-->>DUR: committed, publish outbox row
    EH->>CO2: PlanItemStateChangeEvent (item completed)
    CO2->>DB: advance: dependents eligible -> running -> outbox
    CO2->>DUR: async invoke dependent items (same pattern version/steps)
```

**Flow 4 — Manual fallback: manual task creation, completion command and the
unchanged workflow continuing.**

```mermaid
sequenceDiagram
    participant DUR as ⚙️ plan-item durable execution
    participant DB as 🗄️ orchestration DSQL
    participant EH as 🔌 outbox + bus
    participant OPS as 🛠️ Order operations
    participant FN as 🧩 orchestration.router Lambda
    participant VP as 🛡️ Verified Permissions
    participant IDEM as ⚡ galaxy-idempotency
    participant CO as 🎼 plan coordinator

    Note over DUR: load-context sees adapter_kind = manual (no external call)
    DUR->>DB: create-manual-task Tx: INSERT orchestration_manual_task (open,<br/>capability provisionDevice, plan-item/order/site refs, characteristics)<br/>+ item running -> waiting + audit + outbox PlanItemStateChangeEvent (waiting)<br/>payload names capability + adapterKind manual
    DB-->>DUR: committed, publish exactly one waiting event
    EH-->>OPS: (projection) item waiting, manual task mt-7 open
    DUR->>DUR: wait_for_callback (timeout chunks: jeopardyAfter, then remaining timeout,<br/>no polling, no external call, rollover guard)

    OPS->>FN: POST /manualTask/mt-7/completion + JWT + Idempotency-Key<br/>{completionData: {serialNumber: "SN-12345"}}
    FN->>FN: verify JWT
    FN->>VP: IsAuthorized orchestrationCommand (fail closed)
    alt missing/invalid token, CPM, VP error
        FN-->>OPS: 401 / 403 / 503 TMF Error, nothing changed, no event
    end
    FN->>IDEM: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>OPS: original 200 result, no second completion or event
    end
    FN->>FN: validate completionData: non-empty JSON object (400 if missing/empty/too large)
    FN->>DB: load task mt-7 (404 if unknown)
    alt task not open (completed or cancelled)
        FN-->>OPS: 409 TMF Error, nothing changed, no event
    end
    FN->>DB: one OCC-guarded Tx: task open -> completed, item waiting -> completed,<br/>store completion_data on plan_item (jsonb), audit entries (state only, no data value),<br/>outbox PlanItemStateChangeEvent (completed, no completion data)
    DB-->>FN: committed
    FN->>EH: publish outbox row (absorbed failure, sweeper recovers)
    FN-->>OPS: 200 completed manual task
    FN->>DUR: SendDurableExecutionCallbackSuccess<br/>{kind: result, source: manualTask} — NO completion data
    DUR->>DUR: wake, read-item-state step sees completed -> finalize as no-op<br/>(no second transition, no second event)
    EH->>CO: PlanItemStateChangeEvent (item completed)
    CO->>DB: advance: pi-8 eligible -> running -> outbox, start pi-8 execution
    Note over CO,DB: workflow continues with the SAME pattern version and steps,<br/>completion data stays only in orchestration_plan_item.completion_data
```

If the callback signal in Flow 4 is lost or the execution had rolled over, the
committed item row and the outbox event remain authoritative: the coordinator
still starts dependents from the event, and the execution's wait re-checks item
state before raising jeopardy or falling out (no spurious event).

**Flow 5 — Main failure paths (guard rails).**

```mermaid
sequenceDiagram
    participant C as 🔐 Caller (sync) / 🎼 coordinator (async)
    participant FN as 🧩 orchestration / hub Lambda
    participant VP as 🛡️ Verified Permissions
    participant HUB as 🌐 integration-hub
    participant DB as 🗄️ DSQL
    participant DUR as ⚙️ plan-item durable execution
    participant CO as 🎼 plan coordinator

    Note over C,DB: A — unregistered capability at plan building
    C->>FN: sync trigger for so-1 (pattern step invokes teleportCustomer)
    FN->>HUB: resolution query teleportCustomer
    HUB-->>FN: 404 (capability not registered)
    FN-->>C: 400 TMF Error naming teleportCustomer, no plan stored, no event
    Note over C,FN: async path: coordinator classifies the permanent TmfApiError<br/>-> logs TMF-shaped rejection + acks (no redelivery), no plan, no event

    Note over C,DB: B — hub unavailable during plan building
    C->>FN: sync trigger (or async event)
    FN->>HUB: resolution query
    HUB--xFN: timeout / 5xx / unreachable
    FN-->>C: sync 503 TMF Error (caller retries)<br/>async: transient exception -> SQS redelivery (maxReceiveCount 5 -> DLQ)<br/>no partial plan, no event

    Note over C,DB: C — routing configuration validation and authorization
    C->>FN: create route with unknown condition key "country", priority 0,<br/>adapter of another capability, effectiveTo before effectiveFrom, patch capability
    FN-->>C: 400 TMF Error naming offending field/value, nothing stored
    C->>FN: create route with duplicate priority / duplicate capability name
    FN-->>C: 409 TMF Error, nothing stored
    C->>FN: mutation without integration-engineer role (e.g. CPM)
    FN->>VP: IsAuthorized manageCapabilityRouting
    VP-->>FN: deny -> 403 TMF Error, VP error -> 503 TMF Error, nothing changed

    Note over DUR,DB: D — manual task timing, fallout and cancellation
    DUR->>DB: jeopardy threshold passes without completion -> jeopardy flag + PlanJeopardyRaisedEvent
    DUR->>DB: step timeout elapses -> item fallout (timeout reason) + manual task cancelled<br/>+ fallout task + PlanItemFalloutEvent (operator acts with delivered fallout actions)
    CO->>DUR: cancellation pre-PONR -> cancel control callback
    DUR->>DB: same Tx cancels manual task + item (compensations unchanged) + event
    CO->>DB: cancellation past PONR -> item not cancelled, reported, manual task stays open
    DUR->>DB: wait near 1-year limit -> persist state, new execution g+1, re-enter wait<br/>without a second manual task or event

    Note over DB: E — effective-date boundary (OM-TTM-11)
    DB->>DB: item pi-3 created 2026-12-20 pinned manual keeps manual after<br/>a rule effective 2027-01-01 exists
    DB->>DB: new plan built 2027-01-02 resolves automated, amendment-added item resolves<br/>at addition instant, past-PONR amendment rejected, pinned routing unchanged
```

### Events

No new event types; integration-hub publishes no events for this change. The
envelope invariants are the delivered ones (CloudEvents 1.0,
`type = galaxy.orchestration.<EventType>`, `source = urn:galaxy:orchestration`,
`subject` = plan/item id, extensions `correlationid` and `orderid`,
`data.eventId == envelope id`, outbox row in the same transaction, post-commit
publish with absorbed failure + sweeper, consumers dedupe on `eventId`).

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.orchestration.PlanItemStateChangeEvent` **[payload additive]** | orchestration — plan-item durable execution (waiting, cancelled/compensated) and manual-task completion command (completed) | delivered subscribers: coordinator's own queue (advance), project-management projections, Studio ops/event-hub listeners | Announce item state change; payload adds `capability`, `adapterKind`, `manualTaskId` for capability items; **never** completion data |
| Produced | `galaxy.orchestration.PlanItemFalloutEvent` **[payload additive]** | orchestration — plan-item durable execution (manual-task timeout or call/retry exhaustion) | delivered subscribers (coordinator, projections, Studio ops) | Announce fallout; payload names the failure reason and capability/adapter kind |
| Produced | `galaxy.orchestration.PlanJeopardyRaisedEvent` **[payload additive]** | orchestration — plan-item durable execution wait timer / scheduled check | delivered subscribers (coordinator, projections, Portal-facing project-management) | Raise jeopardy for a waiting manual task (or any capability step) at the threshold |
| Consumed | `galaxy.service-ordering.ServiceOrderCreateEvent` | service-ordering (existing) | orchestration coordinator → plan build (now includes capability resolution) | Trigger plan building (unchanged contract) |
| Consumed | `galaxy.product-ordering.ProductOrderCreateEvent` (revision) | product-ordering (existing) | orchestration coordinator → amendment diff; **new**: added items resolve capability routing at addition | Amendment flow (unchanged contract) |
| Consumed | `galaxy.orchestration.PlanItemStateChangeEvent` (own) | orchestration | coordinator advance | Start dependents after a capability/manual item completes (unchanged) |
| Not produced | — | integration-hub | — | Capability, adapter and routing changes are versioned and audited, not events (proposal) |

**Interfaces (sync):** integration-hub management API — `capability`,
`capabilityAdapter`, `capabilityRoute` (TMF630 create/read/list/merge-patch;
filter `capability`, paging headers, `fields=`, versions read) and the
side-effect-free resolution query (GET, `capability` + context attributes +
optional `instant`); orchestration — `manualTask` reads and completion command
on the existing TMF701 base, job/processFlow reads extended with resolved
routing + `manualTaskId` + `completionData`, existing plan-build trigger,
amendment, cancellation, hold, fallout-action and audit-history routes
unchanged. `contracts/asyncapi/integration-hub.yaml` unchanged.

### Error model

All errors use the TMF `Error` schema (non-empty `code` and `reason`, optional
`message`, `status`, `referenceError`) with the delivered `TmfApiError` mapping;
rejections never change state and never write an outbox row. A failed outcome of
a hub `/invoke` remains a 200 business envelope (delivered), not an HTTP error.

| Condition | Status | Where | Effect |
|---|---|---|---|
| Missing/invalid access token | 401 | every new route (hub and orchestration) | nothing changed |
| Cedar deny; missing role (`manageCapabilityRouting`/`viewCapabilityRouting`/`resolveCapability`; CPM on `manualTask` completion or reads; M2M without the named-Client permit) | 403 | hub management routes, orchestration routes | nothing changed, denied decision audited |
| Policy store error/unavailable | 503 | same | nothing changed, fail closed, audited |
| Capability name invalid/duplicate; adapter names unregistered capability/system/undeclared operation; route has unknown condition key, empty/non-string value, unregistered capability, unknown adapter, adapter of another capability, non-positive/non-integer priority, malformed instant/effective time, `effectiveTo` not after `effectiveFrom`; merge-patch changing `capability`; resolution query malformed instant/context attribute | 400 | hub | nothing stored/changed/authored |
| Duplicate priority within a capability; duplicate capability name | 409 | hub | nothing stored; current version unchanged |
| Unknown capability id/adapter id/route id; unknown plan/job/manual-task/fallout id; unregistered capability on resolution query | 404 | hub, orchestration | no data disclosed, nothing changed |
| Unregistered capability at plan building (hub resolution 404) | 400 (sync); permanent log + ack (async coordinator) | orchestration plan build | no plan, no outbox row, no event |
| Hub unavailable/timeout/5xx at plan build (or hub resolution missing/unreachable) | 503 (sync); transient → SQS redelivery (async) | orchestration plan build | no partial plan, no event; idempotent rebuild |
| Missing/empty/oversized `completionData`, unknown field | 400 | orchestration completion command | task stays open, item stays waiting, no event |
| Completing a non-open manual task (completed or cancelled) | 409 | orchestration completion command | no change, no event |
| Duplicate `Idempotency-Key` on a succeeded command | original status (201/200) | hub creates; orchestration completion | original resource identity/result, no second entry/version/event |
| Missing `Idempotency-Key` on a command that requires it | 400 | hub creates, orchestration commands | nothing changed |
| `manualTask` step timeout / call failure with retries exhausted | n/a (plan item state) | orchestration durable execution | item `fallout`, fallout task + `PlanItemFalloutEvent`; operator actions as delivered |

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `hub_capability` **[new]** | `integration-hub` | `id` uuid PK; `name` text + unique lowerCamelCase pattern; `description`; timestamps; actor columns; `UNIQUE(name)` |
| `hub_capability_adapter` **[new]** | `integration-hub` | `id` uuid PK; `capability_name` text (typed filter, indexed), `system_id` text, `operation` text; timestamps/actor. Save-time checks reference the delivered `hub_system` (registered, not soft-deleted) and its `operations` jsonb in Python; no JSON filter in SQL |
| `hub_capability_route` **[new]** (current head) + `hub_capability_route_version` **[new]** (immutable versions) | `integration-hub` | Head carries typed `capability_name`, `adapter_id`, `priority` integer, `effective_from`/`effective_to` timestamptz, `conditions` jsonb (never filtered/sorted), `current_version`, timestamps; `UNIQUE(capability_name, priority)`, CHECKs `priority > 0`, `effective_to IS NULL OR effective_to > effective_from`. Version rows are append-only (`route_id`, `version`, `snapshot` jsonb, `changed_fields` jsonb, `actor`, `created_at`) and double as the audit trail (delivered `hub_system_version` precedent); prior versions readable via `/capabilityRoute/{id}/versions`; head + version + audit commit in one transaction; `capability` immutable after create |
| `orchestration_plan_item` **[new nullable columns]** | `orchestration` | Pinned resolved routing in typed columns: `capability_name` text, `adapter_kind` text + CHECK (`automated`|`manual`), `adapter_id`, `routing_rule_id`, `resolved_system_id`, `resolved_operation`, `resolved_completion_mode` text + CHECK (`sync`|`callback`|`poll`), `resolved_at` timestamptz; plus `completion_data` jsonb (never indexed, never filtered). No backfill; existing rows read with nulls (fixed-system behavior) |
| `orchestration_manual_task` **[new]** | `orchestration` | `id` uuid PK; `plan_item_id` uuid UNIQUE (one task per item); typed `plan_id`, `product_order_id`, `service_order_id`, `service_order_item_id`, `site_id`, `capability` text, `state` text + CHECK (`open`|`completed`|`cancelled`); `characteristics` jsonb (snapshot, never filtered, `assert_no_secrets` before write); `completed_at`, `completed_by` actor, timestamps; `CREATE INDEX ASYNC` on `state`, order ids |
| `orchestration_plan`, `orchestration_fallout_task`, `orchestration_order_status`, `orchestration_outbox`, `orchestration_audit_record` (delivered) | `orchestration` | Unchanged semantics; the plan tables remain the read model (D10 delivered precedent — no new projection); audit gains the `manualTask` entity type (CHECK addition) and uses existing state-change actions; completion data is never written into audit values |
| `galaxy-idempotency` (DynamoDB) | platform (Foundation) | Shared; principal-scoped `Idempotency-Key` for hub creation and manual completion |
| Cedar policy store + schema (Identity), additive policies | `identity-access` store / stacks | New actions, entity types, two role policies (Identity stack) and one named-`Client` policy (IntegrationHub stack); no new role, no edit to existing policy texts |
| Vendor codes | `product-catalog` reference-data vocabulary (roadmap #22) | Referenced by value in routing conditions; this change validates condition values as non-empty strings only (proposal); **not depended on via any API** |

**Read models / projections:** none new. The hub registry tables are the
authoritative routing data read directly by the resolution function (no cache,
D2). Orchestration's plan/item/manual-task/fallout tables serve reads directly
(delivered D10); status for UIs keeps coming from event-fed projections fed by
the existing orchestration events (payload additive). No projection queries
durable executions.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| `integration-hub` resolution query (management API) | orchestration → hub, inbound to hub | sync HTTPS GET (one per distinct capability+context per plan build / amendment-add) | orchestration M2M client-credentials bearer; Cedar `resolveCapability` via named-`Client` policy in the IntegrationHub stack; JWT audience already includes caller M2M client ids | Returns the resolved target or manual fallback; 404 unregistered capability → 400 in orchestration; timeout/5xx → transient (sync 503 / async redelivery). Bounded: connect 2 s, read 5 s, no in-request retries |
| `integration-hub` registry + `/invoke` + `/poll` seam | orchestration → hub → registered systems | sync HTTP (delivered) | orchestration M2M + `hub_caller` row (`mode=durable`) — unchanged | **Zero change** to the seam; capability steps use the pinned `systemId` + `operation` and the resolved operation's completion mode through the same invoke/poll contract |
| Registered systems (Cosmos, OSO simulators; any later live system) | hub → external | delivered connectors (REST sync/callback/poll/queue), SSRF guard, mappings | registry entry auth (unchanged) | No new system, connector or simulator; a second vendor adapter is adapter + route configuration only; vendor-shaped payloads unchanged |
| `service-ordering`, `product-ordering` APIs | orchestration → read | sync HTTPS (delivered clients) | orchestration M2M (delivered) | Context sources: service order (`relatedParty`, item characteristics, `productOrderItemId`), product order (`product.productSpecification.id` once per plan build). No change |
| `service-catalog` API + `galaxy_fulfillment_dsl` | service-catalog save/dry-run; orchestration plan build/execution | in-process library + delivered HTTP read | delivered | Pattern save/dry run accept the capability form; plan build/execution read pattern content and expand via the same library |
| Identity / Verified Permissions / Cognito | every component | HTTPS (delivered) | delivered | Additive actions/policies; fail closed |
| Event hub publish boundary + bus + sweeper | orchestration → hub → bus | sync HTTP post-commit (delivered) | orchestration M2M publish binding, `sourceComponent == orchestration` (unchanged) | Existing event types, additive payload fields, same outbox table/sweeper |
| UIs / agents / MCP | — | — | — | None in this change (API is the seam) |

**Test doubles needed:** none new for external systems (delivered Cosmos/OSO
simulators and registry entries cover it). Unit/integration doubles: a fake hub
resolution client in orchestration tests, in-memory repositories for the hub's
routing services, a local DSQL-subset database plus the dev DSQL cluster for the
new tables and migrations, and the durable SDK local test runner for manual-task
waits, callbacks, rollover and control commands.

### Agents and MCP

None in this change (proposal). The new OpenAPI operations (capability/adapter/
route CRUD, resolution query, `manualTask` reads/completion) become the future
AgentCore Gateway MCP tool surface for the integration-onboarding and
orchestration/fallout agents and the Studio routing/task screens; no agent,
tool binding or eval set ships here. Agents will call through tools with the
caller's token, inheriting the same Cedar decisions.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API on the existing
  integration-hub and orchestration APIs (handler-side Cognito JWT verification
  so 401s keep the TMF `Error` body — no gateway authorizer); (2) Lambdas →
  shared DSQL cluster (IAM auth token, no VPC); (3) orchestration → hub
  management API (M2M bearer, Cedar `resolveCapability`); (4) Lambdas → Cognito
  JWKS / Verified Permissions (AWS-internal); (5) hub → registered external
  systems (delivered SSRF guard, registered hosts only, HMAC/OAuth callback
  verification — unchanged; this change adds no new outbound URL).
- **AuthN:** Cognito JWT (RS256, cached JWKS, `token_use=access`) on every route
  via the delivered `tmf_handler`; missing/invalid → 401 TMF-shaped, no change.
  M2M client-credentials tokens are Cognito tokens classified as Cedar `Client`
  principals.
- **AuthZ (fail closed):** new actions `manageCapabilityRouting` (capability,
  adapter, route create; route merge-patch), `viewCapabilityRouting` (config
  reads incl. versions), `resolveCapability` (resolution query); new entity
  types `Capability`, `CapabilityAdapter`, `CapabilityRoute`, `ManualTask`.
  Identity stack: two additive policies permit the three actions to the
  `integrationEngineer` role (`principal is User` only); `admin` rides the
  delivered `adminFullAccess` blanket; the existing
  `integrationEngineerIntegrationHubAccess` policy text is untouched.
  IntegrationHub stack: one named-`Client` policy permits **only** orchestration's
  M2M client the `resolveCapability` action (least privilege — the client cannot
  enumerate or mutate routing config). Manual-task reads use the delivered
  `viewOrchestrationData` (order operations + integration engineers), completion
  uses `orchestrationCommand` (order operations); `ManualTask` is added to their
  schema `appliesTo`; customer-project-manager holds neither (403). Deny → 403,
  Verified Permissions error/unavailable → 503, both TMF-shaped with no state
  change. Policy-store validation stays OFF (delivered posture); deploy smoke
  proves the decisions (the m-0015 lesson: moto cannot prove Cedar).
- **Input validation:** Pydantic v2 at every boundary; capability name lowerCamelCase
  regex; adapter references validated against the registry (capability,
  registered non-deleted system, declared operation); route conditions restricted
  to the four keys with non-empty string values; positive-integer priority;
  ISO-8601 `effectiveFrom`/`effectiveTo` with `effectiveTo > effectiveFrom`;
  merge-patch field allow-list with `capability` immutable; resolution query
  validates the capability (404), context keys/values and instant (400);
  completion command validates `completionData` is a non-empty JSON object
  within a bounded size (400). Parameterized SQL only (§8.4); `conditions` is
  never interpolated into SQL; the resolution matcher is a pure function over
  parsed data. No caller-supplied URL is fetched (hub is stack-configured).
- **Secrets:** no new secret. Routing configuration carries no credentials; the
  orchestration M2M token is the delivered client secret; `assert_no_secrets`
  runs before outbox writes (unchanged) and before manual-task characteristics
  snapshot persistence; no secret is returned by any new response.
- **Data classification:** routing configuration is internal operational
  topology (role-gated reads: integration engineer/admin; resolution: also the
  orchestration M2M client). Capability descriptions, adapter bindings and
  conditions are non-personal. `manualTask` carries the order item's
  characteristics (customer business data) — readable only under orchestration
  read authorization. `completionData` (serial numbers, circuit IDs) is
  business-confidential: stored only in `orchestration_plan_item.completion_data`,
  excluded from logs, published events, audit old/new values, callback payloads
  and durable step results; covered by structured-log redaction and the
  no-PII-in-step-results rule; never indexed. Context attributes (`customerId`,
  `vendor`, `region`, `productSpecificationId`) sent to the hub resolution
  query are internal identifiers, not PII, and are not logged with the payload.
- **Idempotency and replay:** `Idempotency-Key` required on hub creates and the
  completion command (principal-scoped; replay returns original result, no
  second entry/version/completion/event; failed commands do not consume the
  key). Unique constraints back-stop concurrent creates (409). Outbox
  at-least-once with consumer dedupe on `eventId`; callback first-completion-wins
  (delivered). Duplicate plan triggers return the original plan without a second
  resolution.
- **Abuse resistance:** plan-build resolution calls are bounded (one per
  distinct capability+context, 5 s read timeout, no in-request retries); route
  save inputs bounded; completion body bounded; collections paged with the
  delivered `limit` maximum. Resolution is side-effect-free so it cannot be used
  to trigger calls or events. No new SSRF surface (no new outbound URL).

### NFRs

- **Latency targets (sync APIs, measured on dev; p95/p99):**
  - resolution query ≤ 250 ms / 500 ms (one DSQL SELECT on indexed typed columns
    for the capability + pure Python match at ≤ 100 routes per capability);
  - capability/adapter/route create, read, list, merge-patch ≤ 500 ms / 1 s (one
    OCC-guarded DSQL transaction + one Cedar decision + idempotency check; same
    envelope as the delivered hub registry);
  - manual-task reads ≤ 300 ms; completion command ≤ 700 ms / 1.5 s (one
    transaction + audit + outbox row, publish absorbed, callback send bounded);
  - plan build added cost: ≤ 1 resolution call per distinct `(capability,
    context)`; ≤ 500 ms p95 overhead for 10 distinct contexts (plan build p95
    ≤ 3 s for a representative 5-service-order-item, 3-step plan, including
    delivered pattern/product reads); resolution read timeout 5 s, connect 2 s.
- **Throughput / showcase volumes:** capabilities ≤ 100; adapters ≤ 200;
  routes ≤ 500 total (≤ 100 per capability); resolution queries ≤ 1,000/day
  (plan builds + amendment-added items); manual tasks ≤ 200/day; completion
  data ≤ 64 KiB per item (bounded); plan items per order ≤ 500 (delivered
  expander limit); collections paged (`limit` max 1,000, default 50).
- **Durable limits:** one durable execution per plan item (never order level);
  plan items start async via qualified alias with execution name
  `<planItemId>-g<generation>-a<attempt>`; manual-task wait uses
  `wait_for_callback` with wait chunks bounded by `jeopardyAfter` and the step
  `timeout`, and the 1-year rollover guard (`365d − elapsed − 7d margin`,
  persist state, generation `g+1`); async invocation allows long executions;
  durable executions suspend during waits (no compute charge during waits);
  layered retries never doubled (durable step retries → SQS redelivery →
  fallout; hub resolution has no in-request retry).
- **Availability / failure recovery:** hub/DSQL/Lambda multi-AZ as delivered;
  hub unavailable during plan build → 503 (sync) / SQS redelivery up to 5 →
  DLQ (async), no partial plan/event, idempotent rebuild; unregistered capability
  → permanent 400/ack, no plan/event; outbox sweeper republishes failed
  publishes; duplicate callbacks/commands are effect-free; VP outage degrades
  gated routes to 503 (fail closed), reads unaffected; lost completion callback
  is recovered by the committed row/event and the execution's state re-check.
- **Idle-cost note:** **≈ $0 — no service with an hourly charge is introduced.**
  No new CDK stack, HTTP API, Lambda, queue, schedule, secret or DynamoDB table;
  new routes run in the existing router Lambdas and the existing plan-item
  durable function; new data lives in tables/rows in the **existing** shared
  DSQL cluster (serverless, scales to zero); existing DynamoDB idempotency,
  existing outbox table, additive Cedar policies. Reused services are already
  deployed for the showcase.
- **Cost notes:** no per-request charge beyond existing API Gateway/Lambda/DSQL
  usage; each capability resolution adds at most one Lambda invocation + DSQL
  read; costs stay negligible at showcase volumes.

### AWS fit

- **Region:** `us-east-2` only for every resource; no cross-Region feature, no
  CloudFront exception needed.
- **No VPC/NAT:** DSQL via IAM auth token from the Lambdas; all other calls are
  AWS-internal HTTPS or the delivered hub seam; no ElasticCache, no NAT.
- **Free-plan services only:** API Gateway HTTP API, Lambda (incl. Durable
  Functions already deployed), Aurora DSQL, DynamoDB, EventBridge, Cognito,
  Verified Permissions — all already in use; nothing new to validate against the
  Free-plan list.
- **Banned-service check:** no MQ/MSK/Kinesis/ElastiCache, no always-on
  compute, no Lambda@Edge/StackSets; no Amazon MQ; none touched.
- **Hard rules:** durable function already exists with durable configuration
  (no new function); invoked with qualified ARN by the coordinator (unchanged);
  `ExecutionTimeout` rule unchanged (async start); migrations via the existing
  deploy-time custom resources with `schema_migrations`; one DDL statement per
  transaction; `CREATE INDEX ASYNC`; `jsonb` never indexed; parameterized SQL.
- **Tagging/IaC:** additive changes deploy through the existing
  `Galaxy-dev-Identity`, `Galaxy-dev-IntegrationHub`, `Galaxy-dev-ServiceCatalog`
  and `Galaxy-dev-Orchestration` CDK stacks with the shared constructs, tagged
  `project=galaxy`, `env=dev`, `component=<component>`, `cdk-nag` clean
  (AGENTS.md §7).

### Test criteria

- **Traceability:** each of the 19 ADDED requirements / 67 scenarios of the two
  deltas maps to ≥ 1 automated test (traceability matrix in
  `factory/test-report.md`); plus the fulfillment-patterns delta scenarios once
  authored.
- **Unit (fast, pure):**
  - resolution: smallest-priority win; AND exact match; mismatching condition;
    zero-condition default rule; half-open window at exact `effectiveFrom`
    (effective) and exact `effectiveTo` (not effective); repeat determinism;
    per-capability isolation of manual fallback; unregistered capability; route
    validation matrix (unknown key, empty/non-string value, unknown capability,
    unknown adapter, adapter of another capability, non-positive/non-integer
    priority, malformed instants, `effectiveTo` not after `effectiveFrom`,
    duplicate priority); patch capability refused; version/audit row creation;
  - DSL: capability form accepted; system+capability mix rejected; neither
    target rejected; system-target missing operation still rejected; capability
    name regex; canonical hash of existing system-targeted documents unchanged;
    expander previews capability items unresolved and stays pure; dry run has no
    hub call;
  - orchestration: context derivation from service order + product order
    (customer, productSpecificationId, region, vendor, absent attributes);
    pinned target selection for capability items vs fallback for fixed-system
    items; completion-data validation; manual-task state machine; audit/event
    payload exclusion of completion data.
- **Contract:** Redocly lint on the four changed contract files; Schemathesis
  against the integration-hub capability/adapter/route/resolution operations and
  the orchestration `manualTask` reads/completion + job read fields (status
  codes, TMF error shape, paging headers, `fields=`); generated clients
  regenerated and type-checked.
- **Integration (DSQL + durable local runner + simulators):**
  - hub routes over the DSQL-subset local Postgres and the dev DSQL cluster:
    OCC conflicts, `UNIQUE(name)`, `UNIQUE(capability_name, priority)`,
    version immutability, `CREATE INDEX ASYNC` migrations, one DDL per file;
    idempotent re-submission; Cedar deny/allow with a policy fake and a VP
    outage → 503;
  - orchestration plan build/amendment with a real hub resolution service
    (local DSQL): pinning, determinism, one instant per plan, pre-check
    returning the original plan without a second resolution, unregistered
    capability 400 with no plan/event, hub timeout → 503/redelivery, amendment
    added vs existing/past-PONR item routing, fixed-system patterns unchanged;
  - durable local runner: capability automated item (invoke with pinned target,
    callback complete, replay after wait); manual task happy path; replay after
    callback; duplicate callback; jeopardy threshold event; timeout → fallout +
    cancelled manual task + fallout task; pre-PONR cancel cancels manual task and
    item (compensations reverse order); past-PONR cancel leaves task open and
    item reported; rollover near 1 year re-enters wait without duplicate task or
    event; lost callback signal → no spurious jeopardy/fallout;
  - simulators: capability adapters bound to the delivered Cosmos/OSO systems
    (e.g. an `activateService` operation) via JSONata mappings; a second vendor
    adapter is configuration only (no simulator change); scripted failure drives
    retries/fallout as delivered; a capability with no matching route creates
    one manual task and makes no outbound call (asserted by the simulator
    control API / request log).
- **End-to-end (demo story, deployed dev):** register capability; register two
  vendor adapters; create effective-dated routing rules (ACME/US → adapter,
  scheduled swap at an effective instant); submit an order whose `activateService`
  step resolves to the matching adapter with no pattern change; its
  `provisionDevice` step with no route appears as an open manual task for order
  operations; operator completes it with a serial number; dependents start and
  the next step of the same pattern version runs unchanged; a viewer reads the
  in-flight order keeping its routing after a new rule takes effect while a new
  order picks up the new adapter with no deploy; sync and async plan building
  for the same order yield the same pinned target; a fixed-system pattern still
  calls its fixed system; completion data is absent from logs, events and audit.
- **Performance:** the latency budgets above measured on dev (resolution,
  CRUD, completion, plan-build overhead) and recorded in `factory/test-report.md`;
  regression test for one-resolution-per-distinct-context.
- **Quality gates:** line coverage ≥ 80% on changed packages; `ruff` +
  `mypy --strict`; contract lint; `npx openspec validate add-capability-registry
  --strict`; `cdk-nag` clean; `npm run smoke` after dev deploy; code and security
  reviews PASS.

## For detailed design

Questions the **technical-designer** must answer (none may change the specs — if
one would, raise it to the product-analyst instead):

1. **Contracts:** exact OpenAPI paths/schemas for `capability`,
   `capabilityAdapter`, `capabilityRoute` (fields, `fields=` allow-lists, paging
   headers, version-read route, error codes), the resolution query request/
   response and error mapping, and the orchestration `manualTask` resource,
   completion command body/response and extended `Job` fields (`capability`,
   `adapterKind`, `adapterId`, `routingRuleId`, `systemId`, `operation`,
   `manualTaskId`, `completionData`); additive AsyncAPI payload fields for
   `PlanItemStateChangeEvent`, `PlanItemFalloutEvent`, `PlanJeopardyRaisedEvent`;
   Redocly-clean and generated `packages/api-clients`.
2. **DSL implementation:** the Pydantic union/model shape for the capability
   form, validation-phase placement (exclusivity/completeness before references;
   capability name regex), canonicalization/hash stability for existing
   documents, expander preview attributes, service-catalog OpenAPI step
   variants, `dslVersion` 1.0 handling and tests proving backward compatibility
   and dry-run purity.
3. **DSQL DDL (hub):** exact column types/constraints for `hub_capability`,
   `hub_capability_adapter`, `hub_capability_route`,
   `hub_capability_route_version`; `UNIQUE` constraints, CHECKs, FK choices
   (system soft delete), `CREATE INDEX ASYNC` statements for collection filters
   and the effective-window lookup; migration numbers (next 0024+) and one DDL
   per transaction; head+version+audit transaction and OCC retry; actor capture;
   route-id and capability-id format (server-generated opaque).
4. **Resolution implementation:** SQL prefilter vs Python matcher boundary;
   instant parsing/precision (UTC, timestamptz boundaries at exact
   `effectiveFrom`/`effectiveTo`); exact string comparison semantics; ordering
   and determinism; pure module location in `integration-hub`; response shape
   (whether to include the rule version as an additive field, or pin only the
   rule id); collection paging/filter validation; idempotency gateway wiring for
   the three creation operations (required key, replay semantics, no-consume on
   failure); Cedar resource strings/authorization call sites and audit entries
   for denied/VP-error decisions.
5. **Orchestration context + resolution client:** derivation code and constants
   for `country`/`vendor` characteristic names; product-order read reuse and
   failure mapping; the single `resolutionInstant` capture point; dedupe map for
   `(capability, context)`; hub resolution client method (GET, M2M token,
   connect/read timeouts, error classification: 404 permanent → 400 naming
   capability; 400/401/403 upstream → 400/503 semantics; 5xx/timeout →
   transient); pre-check-before-resolution placement; amendment-add resolution
   before the revision transaction; audit entries for added items; no-resolution
   invariants (retry, rollover, fallout retry, re-submission).
6. **Plan-item data and reads:** nullable column DDL + CHECK constraints, no
   backfill; `completion_data` column and exclusion rules; `orchestration_manual_task`
   DDL (uniqueness, indexes, state CHECK), task-id exposure on item reads; job
   read projection and `fields=` allow-list; audit entity type/action CHECK
   additions and the no-completion-data rule; migration numbers (next 0025+).
7. **Durable execution (manual wait and capability target):** load-context
   reading pinned columns with fixed-system fallback (replay-safe); manual-task
   creation transaction (guarded transition, single waiting event, audit,
   idempotent under rollover/retry); wait loop choreography (wait_for_callback
   chunks to `jeopardyAfter` then remaining timeout, no polling, rollover guard,
   re-check item state on wake); control-callback validation for manual waits
   (cancel/retry/skip acceptance and PONR refusal, no-op + audit); the
   completion callback payload shape from the command (no completion data) and
   the execution's guarded no-op finalize; compensation/cancel path cancelling
   the manual task; fallout transition (timeout reason, task cancelled, fallout
   task, event); fallout retry semantics for manual items (fresh attempt/task);
   idempotency and exactly-one-event assertions.
8. **Manual task completion handler:** route dispatch and auth
   (`orchestrationCommand`, `ManualTask` resource), `IdempotencySpec(required=True)`,
   body model, validation order (auth → body → task 404 → open/state 409),
   `completionData` bounds, transaction guards (`WHERE state='open'`, item
   `WHERE state='waiting'`), audit entries (actor human, old/new states, no
   data value), outbox row, publish ordering, callback send failure handling
   (retry/absorb; state remains authoritative), response body, and rejection
   paths publishing nothing.
9. **Cedar policies and schema:** exact policy texts (`capabilityRoutingManage`,
   `capabilityRoutingRead` in the Identity stack; named-`Client`
   `orchestrationCapabilityResolution` in the IntegrationHub stack),
   schema `actions`/`entityTypes` additions, `ManualTask` appliesTo additions,
   resource strings used by each handler, and deploy-smoke assertions
   (orchestration M2M resolution allowed; integration engineer CRUD allowed; CPM
   denied 403; VP outage 503).
10. **Configuration and wiring:** env vars/constants (characteristic names,
    resolution timeouts), migration-runner registration, no new IAM grants beyond
    the delivered Lambda roles' DSQL access (new tables in the same cluster/
    database), no secret or `hub_caller` change, and confirmation that no new
    stack/function/queue/schedule is added.
11. **Test design hooks:** contract/integration/e2e test file map and traceability
    table; durable local-runner scenarios; simulator fixtures for the two-adapter
    demo; performance measurement method for the NFR budgets; and the
    fulfillment-patterns delta test coverage once authored.

## Detailed design

> Owned by the **technical-designer** (LLD stage). Answers `## For detailed
> design` Q1–Q11 without changing any spec: every choice below implements the
> observable behavior the specs require. Constants, paths and column names in
> `code` font are pinned here for the build stage. Contracts were updated first
> and linted (`@redocly/cli lint` exit 0 on the three changed OpenAPI files;
> `@asyncapi/cli validate` exit 0 on the changed AsyncAPI file).

### 0. Question-to-section map

| Q | Topic | Section |
|---|---|---|
| Q1 | Contracts: paths, schemas, paging, fields=, errors, events | 1 |
| Q2 | DSL implementation + service-catalog contract | 2 |
| Q3 | DSQL DDL (hub), migrations, OCC, actor capture | 3 |
| Q4 | Resolution implementation + query/idempotency/Cedar call sites | 4 |
| Q5 | Orchestration context derivation + resolution client wiring | 5 |
| Q6 | Plan-item columns/reads/audit CHECK additions + manual-task store | 3, 6 |
| Q7 | Durable execution: capability target + manual wait | 7 |
| Q8 | Manual-task completion handler | 8 |
| Q9 | Cedar policy texts, schema, smoke assertions | 9, 10 |
| Q10 | Configuration and wiring | 11 |
| Q11 | Test design hooks, build-group deliverables | 15 |

---

### 1. Contracts (Q1)

All edits are **additive**; no existing path, operation, schema property,
example or error shape changes semantics. Contract-first order: contracts →
lint → generated clients (`npm run codegen --workspace @galaxy/api-clients`
in the build stage) → models.

#### 1.1 `contracts/openapi/integration-hub.yaml` — version `1.2.0` → `1.3.0`

New resource families under the existing management base
`/tmf-api/integrationHubManagement/v5`, served by the existing router Lambda
(no new API). Every operation declares `X-Correlation-Id`, the TMF `Error`
responses (400/401/403/404/409/500/503 as applicable), TMF630 paging headers
(`X-Total-Count`, `X-Result-Count`) on collections, top-level `fields=`
allow-lists, and request/response examples. Authentication is the existing
top-level `cognitoBearer` scheme (the orchestration M2M client-credentials
token is a Cognito JWT whose audience already includes the hub API; M2M
authorization is the Cedar `resolveCapability` decision).

| Method + path | operationId | Cedar action (resource) | Idempotency-Key | Success |
|---|---|---|---|---|
| `GET /capability` | `listCapability` | `viewCapabilityRouting` (`Capability`) | — | 200 `{capability: [...]}` |
| `POST /capability` | `createCapability` | `manageCapabilityRouting` (`Capability`) | **required** | 201 `Capability` + `Location` |
| `GET /capability/{id}` | `retrieveCapability` | `viewCapabilityRouting` (`Capability`, id) | — | 200 `Capability` |
| `GET /capabilityAdapter` | `listCapabilityAdapter` | `viewCapabilityRouting` (`CapabilityAdapter`) | — | 200 `{capabilityAdapter: [...]}` |
| `POST /capabilityAdapter` | `createCapabilityAdapter` | `manageCapabilityRouting` (`CapabilityAdapter`) | **required** | 201 `CapabilityAdapter` + `Location` |
| `GET /capabilityAdapter/{id}` | `retrieveCapabilityAdapter` | `viewCapabilityRouting` (`CapabilityAdapter`, id) | — | 200 `CapabilityAdapter` |
| `GET /capabilityRoute` (`?capability=`) | `listCapabilityRoute` | `viewCapabilityRouting` (`CapabilityRoute`) | — | 200 `{capabilityRoute: [...]}` |
| `POST /capabilityRoute` | `createCapabilityRoute` | `manageCapabilityRouting` (`CapabilityRoute`) | **required** | 201 `CapabilityRoute` + `Location` |
| `GET /capabilityRoute/{id}` | `retrieveCapabilityRoute` | `viewCapabilityRouting` (`CapabilityRoute`, id) | — | 200 `CapabilityRoute` |
| `PATCH /capabilityRoute/{id}` (`application/merge-patch+json`) | `patchCapabilityRoute` | `manageCapabilityRouting` (`CapabilityRoute`, id) | — | 200 `CapabilityRoute` |
| `GET /capabilityRoute/{id}/versions` | `listCapabilityRouteVersions` | `viewCapabilityRouting` (`CapabilityRoute`, id) | — | 200 `{capabilityRouteVersion: [...]}` |
| `GET /capabilityResolution` (`?capability=&vendor=&productSpecificationId=&region=&customerId=&instant=`) | `resolveCapability` | `resolveCapability` (`Capability`) | — | 200 `CapabilityResolution` |

Schemas added: `CapabilityName` (`^[a-z][A-Za-z0-9]{0,63}$`), `Capability`,
`CapabilityCreate`, `CapabilityAdapter`, `CapabilityAdapterCreate`,
`CapabilityRouteConditionValue`, `CapabilityRouteConditions` (propertyNames
enum `[vendor, productSpecificationId, region, customerId]`, maxProperties 4,
string values `minLength 1 maxLength 256`; `{}` allowed), `CapabilityRoute`,
`CapabilityRouteCreate`, `CapabilityRoutePatch`, `CapabilityRouteVersion`,
`CapabilityResolution`.

Field decisions (Q1/Q4):
- `Capability.id`, `CapabilityAdapter.id`, `CapabilityRoute.id` are
  server-generated **UUIDs** (opaque; unknown or malformed → 404).
  Adapters/routes reference a capability by its **name** (`capability`);
  routes reference an adapter by `adapterId` (UUID).
- `CapabilityRoute.effectiveTo` is always present on read (`string | null`;
  `null` = open-ended); create accepts absent or `null`; merge-patch rejects
  `null` (delivered hub merge-patch semantics), so closing a route is a PATCH
  to a timestamp. `CapabilityRoute.version` is the current version.
- `fields=` allow-lists (always keep `id, href, @type`): `CapabilityFields` =
  `id, href, @type, name, description, createdAt, updatedAt`;
  `CapabilityAdapterFields` = `id, href, @type, capability, systemId,
  operation, createdAt`; `CapabilityRouteFields` = `id, href, @type,
  capability, conditions, priority, adapterId, effectiveFrom, effectiveTo,
  version, createdAt, updatedAt`; `CapabilityRouteVersionFields` = `routeId,
  version, action, actor, changedFields, createdAt, snapshot`.
- Paging bounds follow the delivered hub: `offset ≥ 0` default 0; `limit`
  1..1000 default 50; stable collection order (`capability`: `name`;
  `capabilityAdapter`: `id`; `capabilityRoute`: `capability_name, priority`;
  versions: `version DESC`).
- **Resolution response aliases (decision):** the integration-hub delta
  requirement text names the output `instant` while its scenario asserts
  `resolvedAt`. Both are returned, required, with the identical RFC 3339 UTC
  value (documented compatibility alias; no ambiguity for clients). Additive
  fields `routingRuleVersion` (winning rule's `current_version`, automated
  only) and `completionMode` (the bound operation's declared `completion`
  `sync|callback|poll`, automated only) are returned so orchestration can pin
  them; manual results carry only `capability`, `instant`, `resolvedAt`,
  `adapterKind: manual`. Automated results carry `adapterId`, `routingRuleId`,
  `systemId`, `operation` (all omitted for manual).
- Query validation: allowed query keys are exactly `capability`, `vendor`,
  `productSpecificationId`, `region`, `customerId`, `instant`; `capability` is
  required (missing/invalid name → 400 naming `capability`; unregistered →
  404); an empty context value, an unknown query attribute, an over-length
  value (>256) or a malformed `instant` → 400 naming it. A naive `instant` is
  normalized to UTC (the delivered `_datetime_filter` precedent).

#### 1.2 `contracts/openapi/orchestration.yaml` — version `1.1.0` → `1.2.0`

New paths (same base `/tmf-api/processFlowManagement/v4`; the router matches
by family segment):

| Method + path | operationId | Auth | Idempotency-Key | Success |
|---|---|---|---|---|
| `GET /manualTask` (`?state=&orderId=&capability=`) | `listManualTask` | `viewOrchestrationData` (`ManualTask`) | — | 200 array of `ManualTask` + paging headers |
| `GET /manualTask/{id}` | `retrieveManualTask` | `viewOrchestrationData` (`ManualTask`, id) | — | 200 `ManualTask` |
| `POST /manualTask/{id}/completion` | `completeManualTask` | `orchestrationCommand` (`ManualTask`, id) | **required** | 200 `ManualTask` (state `completed`) |

Schemas added: `ManualTask` (`id, href, @type, state open|completed|cancelled,
planItemId, planId, productOrderId, serviceOrderId, serviceOrderItemId,
siteId?, capability, characteristics[], createdAt, updatedAt, completedAt?,
completedBy?`; `characteristics` reuses `Characteristic`; **no
`completionData` on the manualTask resource**) and `ManualTaskCompletion`
(`completionData`: object, `minProperties: 1`, bounded to 64 KiB in the
handler). New parameter `ManualTaskId`; new tag `manualTask`.

Extended `Job` schema (optional properties, additive): `capability`,
`adapterKind` (`automated|manual`), `adapterId`, `routingRuleId`, `systemId`,
`operation`, `manualTaskId`, `completionData`. `Job`'s `fields=` allow-list
(`reads._JOB_FIELDS`) is extended with those eight names; existing names and
identity-field behavior unchanged. `AuditEntityType` enum gains `manualTask`
(actions unchanged — manual-task transitions audit as `stateChange`).
`completionMethod` stays as delivered (no behavior change).

#### 1.3 `contracts/openapi/service-catalog.yaml` — version `1.1.0` → `1.2.0`

- `CallSystemStep` documents the two exclusive target forms. Because the
  delivered step schemas are `allOf` compositions (which cannot express closed
  objects — see `models.py`), the contract carries all properties with
  `required: [kind]` (plus `StepBase`) and documents the exclusivity and
  per-form completeness rules the shared DSL validator enforces; this is the
  same contract/validator split already used for cross-field rules
  (`pollInterval` for `poll`, closure).
- `PlanPreviewItem` gains optional `capability` (`^[a-z][A-Za-z0-9]{0,63}$`)
  — present for a capability-target step; the preview stays unresolved (no
  `adapterId`, `routingRuleId`, `systemId`, `operation` or `completionMode`).
- `PatternValidationError.code` enum gains `ConflictingTarget` (both target
  forms / capability alongside a system-target field). `MissingField` covers
  the neither-form and missing system-target fields (delivered code).
- `info.description` documents syntax-only save validation and the unresolved
  dry-run preview.

#### 1.4 `contracts/asyncapi/orchestration.yaml` — version `1.0.0` → `1.1.0`

No new channels, messages or event types. Additive optional properties
`capability`, `adapterKind` (`automated|manual|null`) and `manualTaskId` are
added to `PlanItemStateChangeEventBody.planItem`,
`PlanItemFalloutEventBody.planItem` and `PlanJeopardyEventBody.planItem`, and
the message descriptions note that completion data is never in any payload.
`contracts/asyncapi/integration-hub.yaml` is **unchanged** (no hub events for
routing configuration).

#### 1.5 Error reasons (contract-level)

- Hub (`integration-hub`): `InvalidInput` (field/format/condition/priority/
  window/merge-patch/instant/context validation; message names the offending
  value), `UnknownReference` (unregistered capability, unregistered system,
  undeclared operation, unknown adapter, adapter of another capability;
  message names the value and requirement), `MissingIdempotencyKey` (400),
  `StateConflict` (409: duplicate capability name or duplicate route priority
  — message names the name or conflicting rule id), `NotFound` (404),
  `Forbidden` (403), `Unauthorized` (401), `PolicyServiceUnavailable` /
  `ServiceUnavailable` (503).
- Orchestration: `UnknownCapability` (400 on the sync plan build; message
  names the capability), `InvalidInput` (400), `MissingIdempotencyKey` (400),
  `NotFound` (404), `StateConflict` (409), `Forbidden` (403), `Unauthorized`
  (401), `ServiceUnavailable` (503). Full status map in §12.

---

### 2. Fulfillment-pattern DSL (Q2)

All changes live in `packages/fulfillment-dsl` (single source of truth for
service-catalog save/dry run and orchestration build/execution); `dslVersion`
stays `1.0`.

#### 2.1 Models (`models.py`)

- Add `_CAPABILITY = r"^[a-z][A-Za-z0-9]{0,63}$"`.
- `CallSystemStep` stays one closed, strict model with **optional** target
  fields:
  - delivered system-target fields: `system: StrictStr | None` (pattern
    `_SYSTEM`), `operation: StrictStr | None` (pattern `_OPERATION`),
    `completionMode: Literal["sync","callback","poll"] | None`,
    `pollInterval: StrictStr | None`;
  - new capability-target field: `capability: StrictStr | None` (pattern
    `_CAPABILITY`);
  - shared: `mappingId`, `parameters` (unchanged).
  Keeping both forms parseable in one model is deliberate: exclusivity is
  reported by validation phase 3 (ADR-0034 #1), not by Pydantic, so the 400
  carries the DSL issue shape (`stepId`, `field`, stable code) in the
  delivered phase order. Invalid capability **syntax** (`ActivateService`,
  `activate_service`) fails the field pattern in phase 1 → `code: InvalidStep`,
  `stepId`, `field: capability` (the spec's 400 naming step and field is
  satisfied; same mechanism as the delivered `system` pattern).

#### 2.2 Validation (`validate.py`)

- `_REQUIRED["callSystem"]` becomes `()`: `callSystem` completeness is handled
  entirely in `_check_step_completeness`, preserving phase 3 (after phase 1
  syntax and phase 2 uniqueness; before phase 4 references).
- Phase 3 call-system rules (retry/timeout/jeopardy checks as delivered, then
  target-form issues):
  - `has_capability = "capability" in step` (presence, not truthiness).
  - If `has_capability` and any of `system`, `operation`, `completionMode`,
    `pollInterval` is present → one `ValidationIssue(code="ConflictingTarget",
    message=f"Step {sid}: '{field}' must not be declared with 'capability'",
    step_id=sid, field=field)` per conflicting field (naming the step and the
    conflicting field(s)).
  - If `has_capability` and no system-target field: valid capability target
    (`mappingId`/`parameters` optional; no `pollInterval` check).
  - If not `has_capability` (system-target form): the delivered rules —
    `MissingField` for each missing `system`/`operation`/`completionMode` (so
    "system `oso` without `operation`" still reports `field: operation`;
    "neither form" reports the missing target fields `system`, `operation`,
    `completionMode`); `pollInterval` required when `completionMode == poll`;
    `pollInterval` duration validated when present.
- Phase 4 references unchanged: `system` is `None` for capability steps so
  `known_systems` is not consulted; capability names are **never** checked
  against the registry (save/publish/dry run stay pure; registry membership is
  resolved at plan-item creation).
- Phase 1 length/size limits unchanged; the secret scan (`_scan`) covers
  `capability` and `parameters` automatically.

#### 2.3 Canonicalization (`canonical.py`)

No code change required, with one test-proven property: `_canonical_step`
drops `None` values, so a delivered system-targeted step emits exactly the
same canonical JSON as before (the new `capability` key is `None` → omitted)
and `content_sha256` is unchanged. New capability steps emit `capability` and
omit `system`/`operation`/`completionMode`/`pollInterval`. Golden test
`test_hash_is_stable_golden` (`b18ab41f…` for `fixtures/act1.json`) must stay
green unchanged; add a golden-hash test for a capability document and a
"canonical round-trip of a pre-change system document is byte-identical" test.

#### 2.4 Expander (`expand.py`)

- Add `"capability"` to `_ATTRIBUTES` (after `completionMode`): preview items
  carry `capability` for capability steps and nothing else target-related (no
  `system`/`operation`/`completionMode`/`pollInterval`, no adapter/rule ids).
  `PlanItem.to_dict` shape unchanged otherwise.
- `expand` remains pure (no I/O, no clock, no hub call); dry run therefore
  previews an unresolved capability item (also when a matching routing rule
  exists).

#### 2.5 Service-catalog consumption and tests

`services/service-catalog` needs **no code change** (it calls
`validate`/`canonical_document`/`expand` from the shared library; its
`known_systems` seam is bypassed for capability steps); only the contract
(§1.3) changes. Tests to add in `packages/fulfillment-dsl/tests`:
`test_validate.py` (capability accepted; invalid name syntax; both forms;
capability + each system-target field; neither form; system without operation;
system-target unknown system still rejected; capability accepted even when the
`known_systems` predicate returns false), `test_canonical.py` (golden hash
unchanged; capability canonical shape; shuffle-invariance for capability docs),
`test_expand.py` (capability preview attributes, no adapter fields),
`test_purity.py` (capability dry run performs no I/O). Service-catalog tests
add the spec scenarios (save 201 capability pattern, dry-run preview
unresolved, unregistered capability accepted at save/publish, existing
system-targeted pattern unchanged, `dslVersion 1.1` rejected).

---

### 3. Data model: DSQL DDL, migrations, stores (Q3, Q6)

DSQL rules applied: UUID PKs (`gen_random_uuid()`), typed columns for every
filtered/sorted/compared field, `text + CHECK` enums (no `CREATE TYPE`),
`jsonb` only for opaque payloads (`conditions`, `characteristics`,
`completion_data`, version snapshots) and never indexed or filtered, one DDL
statement per migration file, unique constraints declared inline with
`CREATE TABLE` where possible (race-safe from the first write), non-unique
indexes via `CREATE INDEX ASYNC` (the migration runner waits for the jobs),
parameterized SQL only.

#### 3.1 `integration-hub` migrations — next number `0024` (last delivered `0023`)

`0024_hub_capability.sql`:

```sql
CREATE TABLE IF NOT EXISTS hub_capability (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL,
  description text,
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT hub_capability_name_uk UNIQUE (name),
  CONSTRAINT ck_hub_capability_name CHECK (name <> '')
);
```

`0025_hub_capability_adapter.sql`:

```sql
CREATE TABLE IF NOT EXISTS hub_capability_adapter (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  capability_name text NOT NULL,
  system_id       text NOT NULL,
  operation       text NOT NULL,
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_hub_capability_adapter_fields
    CHECK (capability_name <> '' AND system_id <> '' AND operation <> '')
);
```

`0026_hub_capability_route.sql`:

```sql
CREATE TABLE IF NOT EXISTS hub_capability_route (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  capability_name text NOT NULL,
  adapter_id      uuid NOT NULL,
  priority        integer NOT NULL,
  effective_from  timestamptz NOT NULL,
  effective_to    timestamptz,
  conditions      jsonb NOT NULL DEFAULT '{}',
  current_version integer NOT NULL DEFAULT 1,
  created_by      text NOT NULL,
  updated_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_hub_capability_route_priority CHECK (priority > 0),
  CONSTRAINT ck_hub_capability_route_window
    CHECK (effective_to IS NULL OR effective_to > effective_from),
  CONSTRAINT ck_hub_capability_route_version CHECK (current_version >= 1),
  CONSTRAINT hub_capability_route_priority_uk UNIQUE (capability_name, priority)
);
```

`0027_hub_capability_route_version.sql`:

```sql
CREATE TABLE IF NOT EXISTS hub_capability_route_version (
  route_id       uuid NOT NULL REFERENCES hub_capability_route (id),
  version        integer NOT NULL,
  action         text NOT NULL CHECK (action IN ('created','updated')),
  snapshot       jsonb NOT NULL,
  changed_fields jsonb NOT NULL DEFAULT '[]',
  actor          text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (route_id, version)
);
```

`0028_idx_hub_capability_adapter_capability.sql`:

```sql
CREATE INDEX ASYNC hub_capability_adapter_capability_idx
ON hub_capability_adapter (capability_name);
```

`0029_idx_hub_capability_route_window.sql`:

```sql
CREATE INDEX ASYNC hub_capability_route_window_idx
ON hub_capability_route (capability_name, effective_from, effective_to);
```

Notes:
- FK choices: `hub_capability_route_version.route_id → hub_capability_route(id)`
  (append-only integrity; routes are never deleted — the delivered
  `hub_system_version` precedent). No FK on `capability_name`, `system_id` or
  `adapter_id`: capabilities/systems are validated in Python at save time
  (a system soft-delete must not block the adapter), and DSQL FK violations
  are non-retryable — a backstop FK would block legitimate operator
  corrections. The unique constraints are the race-safe backstops for
  duplicate capability name and duplicate route priority.
- `conditions` is `jsonb` and never filtered, sorted or compared in SQL; the
  resolution prefilter uses only typed columns (`capability_name`,
  `effective_from`, `effective_to`). Format validation (name/conditions) is
  Python/Pydantic, not a regex in DDL.
- Indexes: the `(capability_name, priority)` unique constraint serves the
  route collection filter/order; `hub_capability_route_window_idx` serves the
  resolution window prefilter; `hub_capability_adapter_capability_idx` serves
  the adapter filter; `hub_capability_name_uk` serves the capability list
  order. No index on `jsonb` columns.
- The existing migrations custom resource bundles the migration directory and
  re-runs the idempotent runner on content change; no stack change, no manual
  step.

#### 3.2 Hub transaction, OCC and actor capture

- **Create capability / adapter / route**: `galaxy_common.db.transaction`
  (whole-transaction OCC retry, ≤5 attempts, jittered backoff) wrapping a short
  transaction. Route create (`create_route`) runs in **one** transaction:
  re-validate references inside the Tx (capability row by name; adapter row by
  id and `adapter.capability_name == route capability_name`; for adapter
  create, the registered non-deleted `hub_system` row and its `operations`
  jsonb checked in Python for the operation name), insert the head
  (`current_version = 1`, Python-generated `uuid.uuid4()` id), insert the
  version row (`version=1`, `action='created'`, `snapshot` = rule fields,
  `changed_fields` = sorted `["capability","conditions","priority",
  "adapterId","effectiveFrom"]` plus `"effectiveTo"` when non-null, `actor` =
  verified caller subject), return the loaded head. Post-commit: no publish
  (no hub events).
- **Patch route**: allow-list check (`conditions`, `priority`, `adapterId`,
  `effectiveFrom`, `effectiveTo`) outside the Tx (unknown key / `capability` /
  `null` → 400 naming the field, nothing touched); inside the Tx load the head
  (404 if unknown), merge the patch, re-validate the merged rule (same
  validation as create), compute `changedFields` (sorted patch keys whose
  merged value differs from the current value), update the head columns and
  `updated_by`, `current_version = current_version + 1`, insert the new
  version row (`action='updated'`, snapshot, changedFields, actor). A patch
  changing no field returns the current rule unchanged (no new version/audit).
  Concurrent patches collide on the head row → OCC retry reads the fresh
  version; the PK `(route_id, version)` backstops version uniqueness.
- **Actor capture**: `current_caller().subject` from the verified Cognito
  caller (the delivered hub `_actor()` helper; never a header or body value),
  stored in `created_by` / `updated_by` (capability, adapter, route head) and
  `actor` (route version).
- **409 handling**: catch SQLSTATE `23505` (the delivered
  `registry._is_unique_violation` helper) outside the transaction →
  `TmfApiError(STATE_CONFLICT, reason="StateConflict", message naming the
  duplicate capability name, or the conflicting rule id looked up by
  `(capability_name, priority)` for a route priority clash)`.
- **OCC hot spots**: route head updated on every patch; capability/adapter are
  insert-only. Transactions are one or two statements; no plan-level hot row is
  touched.

#### 3.3 `orchestration` migrations — next number `0025` (last delivered `0024`)

`0025_alter_orchestration_plan_item_capability.sql` (single `ALTER TABLE`; new
columns nullable — no backfill; existing rows read `NULL` and keep the
delivered fixed-system behavior):

```sql
ALTER TABLE orchestration_plan_item
  ADD COLUMN capability_name text,
  ADD COLUMN adapter_kind text CHECK (adapter_kind IN ('automated','manual')),
  ADD COLUMN adapter_id uuid,
  ADD COLUMN routing_rule_id uuid,
  ADD COLUMN resolved_system_id text,
  ADD COLUMN resolved_operation text,
  ADD COLUMN resolved_completion_mode text
    CHECK (resolved_completion_mode IN ('sync','callback','poll')),
  ADD COLUMN resolved_at timestamptz,
  ADD COLUMN manual_task_id uuid,
  ADD COLUMN completion_data jsonb;
```

`0026_orchestration_manual_task.sql`:

```sql
CREATE TABLE IF NOT EXISTS orchestration_manual_task (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_item_id           uuid NOT NULL REFERENCES orchestration_plan_item (id),
  plan_id                uuid NOT NULL REFERENCES orchestration_plan (id),
  product_order_id       text NOT NULL,
  service_order_id       text NOT NULL,
  service_order_item_id  text NOT NULL,
  site_id                text,
  capability             text NOT NULL,
  state                  text NOT NULL DEFAULT 'open'
    CHECK (state IN ('open','completed','cancelled')),
  characteristics        jsonb NOT NULL DEFAULT '[]',
  completed_at           timestamptz,
  completed_by           text,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now()
);
```

`0027_orchestration_manual_task_open_uk.sql` — **partial unique index: at most
one open task per plan item** (mirrors `orchestration_fallout_task_open_uk`):

```sql
CREATE UNIQUE INDEX ASYNC orchestration_manual_task_open_uk
ON orchestration_manual_task (plan_item_id) WHERE state = 'open';
```

`0028_idx_orchestration_manual_task_state.sql`:

```sql
CREATE INDEX ASYNC orchestration_manual_task_state_idx
ON orchestration_manual_task (state);
```

`0029_idx_orchestration_manual_task_order.sql`:

```sql
CREATE INDEX ASYNC orchestration_manual_task_order_idx
ON orchestration_manual_task (product_order_id, created_at);
```

`0030_idx_orchestration_manual_task_capability.sql`:

```sql
CREATE INDEX ASYNC orchestration_manual_task_capability_idx
ON orchestration_manual_task (capability, created_at);
```

`0031_drop_orchestration_audit_record_entity_type_check.sql`:

```sql
ALTER TABLE orchestration_audit_record
  DROP CONSTRAINT orchestration_audit_record_entity_type_check;
```

`0032_add_orchestration_audit_record_entity_type_check.sql`:

```sql
ALTER TABLE orchestration_audit_record
  ADD CONSTRAINT ck_orchestration_audit_record_entity_type
  CHECK (entity_type IN ('plan','planItem','manualTask')) NOT VALID;
```

`0033_validate_orchestration_audit_record_entity_type_check.sql`:

```sql
ALTER TABLE ASYNC orchestration_audit_record
  VALIDATE CONSTRAINT ck_orchestration_audit_record_entity_type;
```

Notes:
- **Uniqueness refinement (LLD decision):** the HLD data-ownership table says
  `plan_item_id uuid UNIQUE (one task per item)` while D6/ADR-0036 require a
  fallout retry to start a fresh attempt with a **fresh manual task**. An
  unconditional unique constraint would block that retry. The LLD pins the
  delivered precedence instead: **one open task per item** via the partial
  unique index `orchestration_manual_task_open_uk`; completed/cancelled task
  rows remain as history. No spec change; recorded on the board as a decision.
- **`manual_task_id` pointer (LLD refinement):** the nullable
  `orchestration_plan_item.manual_task_id` column is the job read's
  `manualTaskId`. It is **not** a pinned routing column: it is written only by
  the `create-manual-task` transition (same transaction that inserts the task
  and moves the item `running → waiting`) and never cleared; a fallout retry
  overwrites it with the new task id. This keeps reads a single-table
  projection (no join in `reads.py`).
- `completion_data` is `jsonb`, never indexed, never filtered or sorted, and
  written only by the completion command's guarded item UPDATE (§8). There is
  **no** `completion_data` column on `orchestration_manual_task` (confinement).
- Pinned routing columns (`capability_name` … `resolved_at`) are written only
  by `repository.insert_item` on the plan-build and amendment-add paths.
  `_INSERT_ITEM`, `_ITEM_COLUMNS` and `_item_from_row` append the ten new
  columns at the end (indices 32–41) so the explicit column list stays aligned;
  no other statement touches the pinned columns.
- Audit: `orchestration_audit_record.entity_type` CHECK widened to include
  `manualTask` via the delivered drop → add NOT VALID → async validate pattern
  (migrations 0013–0015 precedent). Actions unchanged (`stateChange` covers
  manual-task transitions; operator actions continue to use the delivered
  `retry`/`skip`/`compensate`/`cancel` on the item and `stateChange` on the
  task). `galaxy_common.audit.ORCHESTRATION_ENTITY_TYPES` gains
  `"manualTask"` (py-common; `audit.py`, the audit-read filter enum and the
  contract enum stay in lock-step — the delivered contract test cross-checks
  all three).

#### 3.4 Concurrency and consistency strategy

- **Hub**: per-row OCC via `db.transaction`; unique constraints are the
  race-safe backstop for capability name and route priority. No cross-row
  consistency window (head + version + audit in one transaction).
- **Orchestration plan items (hot spots)**:
  - Plan row: unchanged (coordinator roll-up in its own small transaction).
  - Plan item row is touched by the execution (`running → waiting`,
    `waiting → completed`/terminal), the completion command
    (`waiting → completed`) and the coordinator (`pending → running`). Every
    manual-path write is a **conditional UPDATE**: `WHERE id = %s AND state =
    'running'` (create-task transition), `WHERE id = %s AND state = 'waiting'`
    (completion command, and the execution's guarded cancel/fallout/skip
    finalize). Rowcount 0 is a safe no-op or 409, never a blind overwrite. The
    item row is read inside the same transaction before transitioning.
  - Manual task row: `UPDATE ... WHERE id = %s AND state = 'open'` for
    completion/cancellation/characteristics refresh; rowcount 0 → 409 (command)
    or no-op (execution).
  - OCC conflicts (`40001`/`OC000`) retry the whole transaction with jittered
    backoff inside `db.transaction`; unique violations are non-retryable and
    mapped to 409.
- **Event consistency**: outbox row in the same transaction as each state
  change; publish post-commit with absorbed failure + sweeper (unchanged).
  Rejected commands write no row and publish nothing.

---

### 4. Resolution implementation (hub) (Q4)

#### 4.1 Module placement and boundary

- **Pure resolution core:** new `services/integration-hub/src/integration_hub/
  resolution.py` — `select_route(rules: Sequence[Mapping], context:
  Mapping[str, str]) -> Mapping | None` (deterministic, no I/O, no clock):
  rules are pre-ordered by `priority ASC` (the SQL `ORDER BY priority`); the
  function returns the first rule for which
  `all(context.get(key) == value for key, value in conditions.items())` is
  true. Exact, case-sensitive string equality; an absent attribute
  (`context.get(key)` is `None`) never equals a non-empty declared value and
  therefore matches only rules that do not declare it; `{}` matches every
  context. Smallest priority wins; the unique `(capability_name, priority)`
  constraint guarantees a unique winner. No match → `None` → manual fallback.
- **Boundary:** SQL prefilter on typed columns only:

  ```sql
  SELECT id, capability_name, adapter_id, priority, effective_from,
         effective_to, conditions, current_version
  FROM hub_capability_route
  WHERE capability_name = %s
    AND effective_from <= %s
    AND (effective_to IS NULL OR %s < effective_to)
  ORDER BY priority
  ```

  (`%s` bound parameters: capability name, instant, instant.) The window is
  **half-open** `effective_from <= instant < effective_to`; an exact
  `effective_from` is effective, an exact `effective_to` is not. Prefilter +
  Python match run in one `db.transaction` read (no write). Route count per
  capability is bounded by the NFR budget (≤100).
- **Service:** new `integration_hub/routing.py` holds the Pydantic v2 boundary
  models, validation (`_invalid`/`unknown_reference` helpers, condition key/
  value validation, priority > 0, window `effectiveTo > effectiveFrom`),
  resource serialization (`to_resource`, `apply_fields` with the allow-lists
  of §1.1), and the domain services `create_capability`, `get_capability`,
  `list_capabilities`, `create_adapter`, `get_adapter`, `list_adapters`,
  `create_route`, `get_route`, `patch_route`, `list_routes`,
  `list_route_versions`, and `resolve_capability`. SQL helpers live in
  `integration_hub/repository.py` (`insert_capability`, `load_capability`,
  `load_capability_by_name`, `list_capabilities`, `count_capabilities`,
  `insert_adapter`, `load_adapter`, `list_adapters`, `count_adapters`,
  `insert_route_with_version`, `load_route`, `update_route_with_version`,
  `list_routes`, `count_routes`, `list_route_versions`,
  `count_route_versions`, `select_effective_routes`).
- **Resolution service flow (`resolve_capability`):**
  1. validate query (allowed keys, capability name pattern, context values
     non-empty strings ≤256, `instant` RFC 3339) → 400 naming the field;
  2. load the capability by `name` → `404 NotFound` when absent;
  3. `instant = parsed or now(UTC)`, normalized to UTC;
  4. one transaction: `select_effective_routes` at `instant`, then
     `select_route(rules, context)`; if a rule matches, load its adapter
     (`hub_capability_adapter` by id) and the adapter's system row
     (`hub_system` by `system_id`, **including soft-deleted rows** — no live-
     check at resolution, per the HLD risk on a soft-deleted system) and find
     the operation by `name` in the system's `operations` jsonb (Python);
     produce `adapterId`, `routingRuleId`, `routingRuleVersion =
     current_version`, `systemId = adapter.system_id`, `operation =
     adapter.operation`, `completionMode = operation.completion`;
  5. if the system row is missing or no longer declares the operation (only
     reachable after a later system patch removes it), the response still
     returns `adapterKind: automated` with the adapter/rule/system/operation
     and **omits `completionMode`**; orchestration treats the missing
     `completionMode` as a permanent 400 `UnknownReference` naming the
     adapter/system/operation (§5);
  6. no matching rule → `{capability, instant, resolvedAt: instant,
     adapterKind: "manual"}` with no ids.
- **Instant handling / precision:** parse with `datetime.fromisoformat`
  (accepts `Z`); naive values get `UTC`; store/compare as `timestamptz`
  (microsecond precision preserved). Response renders `instant`/`resolvedAt`
  as UTC ISO-8601 with `Z` (`value.astimezone(UTC).isoformat().replace(
  "+00:00", "Z")`). Default instant is captured once per request.
- **Response shape:** `CapabilityResolution` (§1.1). `resolved_at` pinned on
  the plan item is the orchestration build/amendment instant, not the hub's
  clock.
- **Collection filter validation:** `capability` filter is a name-pattern
  string with `minLength 1`; an unregistered name yields an empty page (not
  400). `fields=` unknown attribute → 400 naming it. `offset`/`limit`/
  `fields`/filters validated before any query.
- **Cedar call sites (hub router):** constants
  `_MANAGE_ROUTING = "manageCapabilityRouting"`,
  `_VIEW_ROUTING = "viewCapabilityRouting"`,
  `_RESOLVE_ROUTING = "resolveCapability"`; `_authorize` is called first in
  every new handler (fail closed; VP outage → 503; deny → 403 with the
  delivered `identity_audit_entry` write via `policy.authorize`):
  capability CRUD → resource `Capability` (item id as `resource_id` when
  present); adapter CRUD → `CapabilityAdapter`; route CRUD/versions →
  `CapabilityRoute`; resolution → `Capability` with `resource_id` = capability
  name. Resource strings match the Cedar schema `appliesTo` of §10.
- **Idempotency wiring:** the three create handlers are
  `tmf_handler(..., idempotency=IdempotencySpec(required=True),
  handler_name="hub.capability.create" | "hub.capabilityAdapter.create" |
  "hub.capabilityRoute.create", auth=_AUTH)` — the delivered principal-scoped
  Powertools gateway on `galaxy-idempotency`; a replay returns the stored
  201 + `Location` + body and writes no second row/version; a failed command
  deletes its in-progress record so the key is not consumed. Reads and route
  patch are not idempotency-wrapped. Unique constraints (23505 → 409) remain
  the race-safe backstop.

---

### 5. Orchestration: context derivation and resolution client (Q5)

#### 5.1 Context derivation constants and function

- Constants in `orchestration/config.py`:
  `CUSTOMER_RELATED_PARTY_ROLE = "customer"`,
  `PRODUCT_ORDER_RELATED_ENTITY_ROLE = "productOrder"` (already used by
  `_product_order_id`), `CHARACTERISTIC_COUNTRY = "country"`,
  `CHARACTERISTIC_VENDOR = "vendor"`.
- Pure function `order_context(order, product_order, soi) -> dict[str, str]`
  in `plan_builder.py`:
  - `customerId`: the service order `relatedParty` entry with
    `role == "customer"` → its `id` (non-empty string; omitted otherwise).
  - `productSpecificationId`: the product order item whose `id ==
    soi["productOrderItemId"]` → `product.productSpecification.id`
    (non-empty string; omitted when the product order is absent, the item is
    not found, or the path is absent). One product-ordering read per plan
    build / amendment batch, **only when at least one expanded item is a
    capability-target step** (`deps.get_product_ordering_client()
    .get_product_order(product_order_id)`); its failures map as the delivered
    client: 404 → TMF 404 (permanent; synchronised with the delivered
    coordinator classification), 5xx/timeout → 503 `DependencyUnavailable`
    (transient). The product order is read for the plan's product order id.
  - `region`: the service order item's `serviceCharacteristic` entry with
    `name == CHARACTERISTIC_COUNTRY` → its value when it is a non-empty
    string (expected ISO 3166-1 alpha-2; no site master in the delivered
    base); omitted otherwise.
  - `vendor`: same for `CHARACTERISTIC_VENDOR` (non-empty string); omitted
    otherwise.
  - **Absent attributes are omitted** from the returned dict (never `None`).
  - Values are matched exactly (case-sensitive) by the hub; no normalization
    is applied.
- `sites_of`/`site_of`, `input_values`, `input_fingerprint` unchanged.

#### 5.2 Resolution instant, dedupe and pinning

- **One instant per plan build:** `resolution_instant = datetime.now(UTC)`
  captured once in `build_plan_for_service_order` after the expansions and
  before any hub call, formatted RFC 3339 UTC with `Z`, passed explicitly as
  the `instant` query parameter to every resolution call and persisted as
  `resolved_at` on every capability item of the plan.
- **Dedupe:** `cache: dict[tuple[str, str], ResolutionOutcome]` keyed by
  `(capability, json.dumps(context, sort_keys=True, separators=(",", ":")))`;
  identical `(capability, context)` pairs call the hub **once** (fan-out
  instances and repeated items reuse the result). Cache lifetime = one build
  or one amendment batch (no cross-request cache).
- **Pinned columns per preview item:** for each expander item carrying
  `capability` in `attributes`, map the outcome to `insert_item` parameters:
  `capability_name=capability`, `adapter_kind=outcome.adapterKind`,
  `adapter_id`, `routing_rule_id`, `resolved_system_id`, `resolved_operation`,
  `resolved_completion_mode`, `resolved_at=resolution_instant` for automated;
  `adapter_kind="manual"` and the rest `None` for manual. Fixed-system items
  (no `capability` attribute) pass all pinned parameters as `None` — the
  delivered behavior is unchanged.
- **Pre-check before resolution (D4):** at the top of
  `build_plan_for_service_order`, `repository.load_plan_by_service_order`
  (one read transaction); if a plan exists, return
  `PlanBuildResult(plan, items, created=False)` immediately — no service-order
  read, no pattern read, no product-order read, **no resolution**, no publish.
  `UNIQUE (service_order_id)` remains the concurrent backstop (the existing
  `UniqueViolation` branch still loads and returns the original).
- **Amendments:** in `apply_amendment`, for the `diff.added` items only,
  after expanding and before the revision transaction: derive each added
  SOI's context, read the product order once if any added item is a capability
  step, capture one `amendment_instant = now(UTC)`, resolve with the same
  dedupe and error mapping, and pass the pinned parameters to `insert_item`.
  Existing items (untouched, amended in place), removed items and past-PONR
  rejections are never re-resolved and keep their pinned routing.
- **No-resolution invariants:** resolution is called only from the plan-build
  and amendment-add paths. `item_execution.load-context`, the coordinator,
  the sweeper and the fallback retry/rollover/amend legs read the pinned
  columns and never call the hub resolution query (asserted by call-count
  tests on a fake hub client).

#### 5.3 Hub resolution client (`orchestration/hub_client.py`)

- Extend `HubClient` with:
  ```python
  def resolve_capability(self, *, capability: str, context: dict[str, str],
                         instant: str) -> ResolutionOutcome: ...
  ```
  HTTP `GET {GALAXY_HUB_URL}/tmf-api/integrationHubManagement/v5/
  capabilityResolution?capability=…&<context keys>&instant=…` (context keys
  percent-encoded; `vendor`, `productSpecificationId`, `region`, `customerId`
  only), `Authorization: Bearer <orchestration M2M token>` (existing
  `m2m_token_provider`), `Accept: application/json`, **connect 2 s, read 5 s**
  (new constants `RESOLUTION_CONNECT_TIMEOUT_S = 2.0`,
  `RESOLUTION_READ_TIMEOUT_S = 5.0`; the bounded transport applies the read
  budget to the header wait and body), no in-request retries, 1 MiB response
  bound, `HUB_MANAGEMENT_BASE = "/tmf-api/integrationHubManagement/v5"`.
- Response model `CapabilityResolutionResponse` (Pydantic, `extra="ignore"`
  for forward-compatible additive hub fields): `capability`, `instant`,
  `resolvedAt`, `adapterKind` (`automated|manual`), optional `adapterId`,
  `routingRuleId`, `routingRuleVersion`, `systemId`, `operation`,
  `completionMode`; validated against the closed field set and required
  fields.
- **Error classification** (new exception types or mapped `TmfApiError`):
  - `404` from the hub (TMF error body) → `TmfApiError(VALIDATION,
    reason="UnknownCapability", message=f"capability '{capability}' is not
    registered in the integration hub")` → **400, permanent** (coordinator
    `_is_permanent` classifies 400 → log + ack, no redelivery).
  - `400` from the hub (our query rejected) → `TmfApiError(VALIDATION,
    reason="InvalidInput", message naming "resolution query rejected by the
    integration hub")` → **400, permanent** (surfaces a server bug without a
    redelivery storm).
  - `401`/`403` from the hub (our token/audience or the named-Client Cedar
    policy is misconfigured) → `TmfApiError(DOWNSTREAM_UNAVAILABLE,
    reason="DependencyUnavailable")` → **503, transient** (fail closed; SQS
    redelivery solves once configured).
  - timeout / transport error / `5xx` / malformed body / an automated result
    missing `completionMode` → missing `completionMode` is mapped by the
    plan builder to **400 `UnknownReference`** naming adapter/system/operation
    (permanent); timeout/transport/5xx/malformed → `TmfApiError(
    DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable")` → **503,
    transient** (sync trigger 503; coordinator releases the dedupe claim and
    fails the batch item → SQS redelivery up to 5 → DLQ). No partial plan, no
    outbox row, no event.
- Wiring in `deps.py`: `get_hub_client()` already builds `HubClient(base_url=
  os.environ.get("GALAXY_HUB_URL", ""))`; the resolution call reuses the same
  seam (tests inject a fake with a call counter and error injection). The
  router and coordinator environments must gain `GALAXY_HUB_URL` (§11).

---

### 6. Orchestration reads (Q6)

- `reads.py` `_JOB_FIELDS` adds `capability`, `adapterKind`, `adapterId`,
  `routingRuleId`, `systemId`, `operation`, `manualTaskId`, `completionData`.
  `job_to_resource(item)` maps the new item-row keys when not `None`:
  `capability ← capability_name`; `adapterKind ← adapter_kind`;
  `adapterId ← adapter_id`; `routingRuleId ← routing_rule_id`;
  `systemId ← resolved_system_id`; `operation ← resolved_operation`;
  `manualTaskId ← manual_task_id`; `completionData ← completion_data` (dict).
  Absent for fixed-system items and for manual items without adapter ids.
  `completionData` is read only through these authorized job reads (the
  existing `viewOrchestrationData` gate); it is never logged.
- New module `orchestration/manual_tasks.py`: Pydantic boundary model
  `ManualTaskCompletionPayload` (`completionData: dict[str, Any]`, extra
  forbid), `manual_task_to_resource(row)`, `_MANUAL_TASK_FIELDS` allow-list
  (all `ManualTask` schema attributes; identity fields `id, href, @type,
  state, planItemId, planId, productOrderId, serviceOrderId,
  serviceOrderItemId, capability, characteristics, createdAt, updatedAt`
  always kept under `fields=`), list/retrieve handlers authorized with
  `_authorize_view("ManualTask")` (fail closed `viewOrchestrationData`; CPM
  denied 403), TMF630 paging (`offset ≥ 0`, `limit` 1..100 default 50) and
  filters validated against the contract (`state` enum, `orderId` ≤128,
  `capability` name pattern). Ordering: `created_at DESC, id DESC`.
- Repository additions: `insert_manual_task`, `load_manual_task`,
  `load_latest_manual_task_for_item` (returning the row referenced by the
  item's `manual_task_id` is unnecessary — the item column is authoritative),
  `list_manual_tasks`, `count_manual_tasks`,
  `complete_manual_task_row` (conditional `state='open'`),
  `cancel_open_manual_task_for_item` (conditional `state='open'`),
  `update_open_manual_task_characteristics`,
  `transition_item_to_waiting_manual` (conditional `state='running'`, sets
  `manual_task_id`), `complete_item_from_manual` (conditional
  `state='waiting'`, sets `state='completed'`, `past_ponr = past_ponr OR ponr`,
  `completion_data`, `state_changed_at`).
- Audit read: `_audit_entity_exists` also checks `load_manual_task`
  (entityId of a manual-task audit entry), and `_AUDIT_ENTITY_TYPES` picks up
  `manualTask` from the widened py-common constant.

---

### 7. Durable execution: capability target and manual wait (Q7)

The delivered `orchestration.plan-item` durable function (`item_execution.py`)
gains a capability-target path and a manual-task wait path; **no new durable
function**, same `@durable_execution` handler, same stable-tuple invoke
payload `{planItemId, executionGeneration, attempt}`, same invocation contract
(async, qualified `live` alias ARN, execution name
`<planItemId>-g<generation>-a<attempt>`), same `ExecutionTimeout` posture.

#### 7.1 `load-context`: pinned target with fixed-system fallback

Inside the existing `load-context` step (replay-safe: all reads/times inside
the step; result is checkpointed), read the item row (which now carries the
pinned columns) and resolve the target:

| `item.adapter_kind` | system / operation / completion_mode | `manual` |
|---|---|---|
| `automated` | `resolved_system_id` / `resolved_operation` / `resolved_completion_mode` (pattern step fields ignored) | false |
| `manual` | `""` / `""` / none (no external call) | true |
| `NULL` (fixed-system item or pre-existing row) | the delivered fallback: pattern step `system` / `operation` / `completionMode` | false |

- Context fields added to the step result: `capability` (`capability_name` or
  `None`), `adapter_kind`, `manual` (bool), `manual_task_id`,
  `manual_resume` (the item's `resume_state` dict when the state was
  `rolled_over`, else `None`). No secret/PII beyond the delivered `payload`
  (`serviceCharacteristic` snapshot, already in the step result — the
  delivered boundary; `assert_no_secrets` guards every persistence).
- `completion_mode` drives dispatch: `sync` → `_run_sync` (delivered); else
  `_invoke_and_wait` (delivered); `manual` → `_run_manual` (new). An automated
  item with any of `resolved_system_id`/`resolved_operation`/
  `resolved_completion_mode` null raises inside the step (fail the execution
  — data corruption, never guessed).
- Poll cadence for an automated capability resolved to `poll`: the capability
  step declares no `pollInterval`; the delivered fallback default **60 s** is
  used (`_parse_duration_seconds(step.get("pollInterval")) or 60.0` stays
  unchanged). The completion mode is the resolved operation's, so the wait
  path matches the hub seam's behavior.

#### 7.2 `_run_manual` — manual-task creation, wait, timers, rollover

Named steps (order; suffix `-r<reentry>` on re-entries, delivered
`_suffix` convention; operation names deterministic per replay position):

1. **`create-manual-task{suffix}`** (step; one OCC-guarded transaction):
   - Load the item inside the Tx. If `state` is terminal or not `running`/
     `rollover`-resumed → return `{"skipped": True}` (no writes).
   - If `manual_task_id` is set and that task exists with `state == 'open'` →
     **reuse** it (rollover resume / replay / amend re-entry): return
     `{"task_id": id, "wait_started_at": task.created_at ISO,
     "jeopardy_raised": item.jeopardy, "created": False}` — no insert, no
     transition, no event.
   - Else: `new_task_id = uuid.uuid4()`; guarded conditional update
     `transition_item_to_waiting_manual(conn, item_id, new_task_id)`
     (`UPDATE orchestration_plan_item SET state='waiting', manual_task_id=%s,
     state_changed_at=now(), updated_at=now() WHERE id=%s AND state='running'`)
     — rowcount 0 → `{"skipped": True}` (item changed concurrently; no task,
     no event). Rowcount 1 → insert `orchestration_manual_task` (state `open`,
     `capability = item.capability_name`, `plan_item_id/plan_id/
     product_order_id/service_order_id/service_order_item_id/site_id` from the
     item, `characteristics = ctx["payload"].get("serviceCharacteristic") or
     []` after `assert_no_secrets(characteristics, context="manual task
     characteristics")`); load the task; write audit entries in the same Tx —
     `manualTask` `stateChange` (`old {}` → `new {"state": "open"}`; context
     `{capability, planItemId}`; actor system) and `planItem` `stateChange`
     (`running` → `waiting`; context `{capability, adapterKind: "manual",
     manualTaskId}`; actor system); write the single outbox row
     `events.item_state_change_spec(item, previous_state="running")`
     (payload names capability/adapterKind/manualTaskId, never completion
     data). Return `{"task_id": new_task_id, "wait_started_at": <now ISO
     inside step>, "jeopardy_raised": False, "created": True}`.
   - Publication: following the delivered durable-execution convention, the
     outbox row is committed with the transition and published by the
     event-hub outbox sweeper (the durable execution does not call
     `publish_rows` inside a step; publication is at-least-once, consumers
     dedupe on `eventId`). Exactly one waiting event exists per transition
     (the reuse branch writes none).
2. **`rollover-guard-manual{name}`** (step before every wait callback):
   computes inside the step: `elapsed_timeout` = now − `wait_started_at`
   (from the task's `created_at`), `needed` = remaining to the current phase
   threshold (`jeopardyAfter − elapsed` while not yet in jeopardy and
   `jeopardyAfter` is set, else `timeout − elapsed`); `cap = 365d −
   (now − execution_started_at) − margin_days` (delivered formula, margin env
   `GALAXY_ROLLOVER_MARGIN_DAYS`). Returns `{rollover: needed > cap or cap
   <= 0, capped_wait: min(max(needed, 0), cap), needed, expired: needed <= 0}`.
3. **`wait-for-manual-task{suffix}`** (callback primitive; **no polling** —
   nothing to poll): before creating the callback, if `expired`:
   - pre-jeopardy phase (threshold reached) → run **`raise-jeopardy{suffix}`**
     (guarded: re-read item; only if item `state` is `waiting` and not already
     `jeopardy`: set `jeopardy=True`, `jeopardy_raised_at=now`, write
     `PlanJeopardyRaisedEvent` outbox row (payload adds capability/
     adapterKind/manualTaskId) + `jeopardyRaised` audit; actor system) then
     continue into the post-jeopardy phase;
   - post-jeopardy (`timeout` reached) → **`fallout{suffix}`** then the
     delivered `_wait_for_operator`.
   If `rollover` → **`rollover-manual{suffix}`** (step): persist
   `resume_state = {"phase": "wait-for-manual-task", "stepId": …,
   "savedAt": now, "jeopardyRaised": <flag>}` on the item
   (`update_item_rollover`, `execution_generation = g+1`,
   `started_execution_generation = g+1`), set item state `rolled_over`, write
   `PlanItemStateChangeEvent(rolled_over)` + `stateChange` audit (delivered
   `_run_rollover` behavior, payload adds capability fields), self-invoke the
   `g+1` execution at the qualified alias (absorbed), return `rolled_over`.
   Else create `callback = context.create_callback(
   name=f"wait-for-manual-task{suffix}" or `-{iteration}` on re-entry,
   config=CallbackConfig(timeout=Duration.from_seconds(capped_wait)))`;
   persist its id on the item via `refresh-callback{suffix}` step
   (`update_item_callback`) — this is the callback id the completion command
   signals. Then `raw = callback.result()`:
   - `CallbackTimeoutError`: if `capped_wait < needed` the 1-year cap truncated
     the wait → rollover step (above) instead of a threshold action; otherwise
     the phase threshold truly elapsed → proceed as the `expired` branch above.
   - `CallbackExternalError`: guarded manual fallout (`fallout{suffix}`,
     reason "callback failed externally") then `_wait_for_operator`.
   - payload parsed by `_parse_callback_payload` (closed models);
     `assert_no_secrets` on the parsed payload; log only kind/itemId.
   - `kind == "control"`: validate with `domain.validate_control(command,
     WAIT_FOR_COMPLETION, ponr_position, False)`; invalid → no-op + audit
     (structured warning) and re-enter the wait with a fresh callback
     (`-{iteration}`) and the rollover guard applied (delivered RC-2
     pattern). Accepted:
     - `cancel` / `compensate` → `_run_compensation_manual`: run the
       delivered compensation steps (named, reverse order) and
       `compensate-finalize{suffix}` — in that one Tx: guarded item update
       `waiting → cancelled|compensated` (`WHERE id=%s AND state='waiting'`;
       rowcount 0 → no-op, return the current item state, no event/audit);
       guarded cancel of the open manual task (`cancel_open_manual_task_for_item`,
       `WHERE plan_item_id=%s AND state='open'`) + `manualTask` `stateChange`
       audit (`open → cancelled`, context `{reason: command, planItemId}`);
       item audit + outbox event (payload adds capability/adapterKind/
       manualTaskId).
     - `skip` → `skip{suffix}` guarded: conditional item `waiting → skipped`
       (`WHERE id=%s AND state='waiting'`; rowcount 0 → no-op), cancel the
       open manual task in the same Tx + audit, item audit + outbox event.
     - `amend` → re-run `load-context-amend{suffix}` (pinned routing kept;
       fresh payload/characteristics), refresh `input_fingerprint`/
       `input_values` as delivered, then `refresh-manual-task{suffix}` (step:
       guarded `update_open_manual_task_characteristics` on the open task
       after `assert_no_secrets`; no new task, no event, no-op when no open
       task) and re-enter `_wait_manual` with `reentry+1` (same task, same
       `wait_started_at`, same jeopardy flag).
     - `retry` during `wait-for-completion` is rejected by the rule table →
       no-op + audit + re-enter.
   - `kind == "result"`: for a manual item the result is only the data-free
     completion signal. Run **`finalize-manual-result{suffix}`** (step: read
     the item inside the step; **no writes, no event, no audit**): if the item
     state is `completed` → return `{"status": "completed"}`; else return
     `{"status": "noop", "itemState": state}` (the committed row/event stay
     authoritative; no spurious transition). The command owns the completion
     transition and its single event.
4. **`fallout{suffix}` for manual items** (reuses `_make_fallout` with a
   manual branch): inside the Tx load the item; if `state != 'waiting'` (e.g.
   already completed by the command or cancelled) → `{"skipped": True}`, no
   writes; else: cancel the open manual task (`cancel_open_manual_task_for_item`)
   + `manualTask` `stateChange` audit (`open → cancelled`, context
   `{reason: "timeout", planItemId, capability}`); item update `state='fallout'`,
   `last_error=redacted(reason)`; insert the delivered fallout task (payload
   `{stepId, reason}` plus `capability`/`manualTaskId` when manual;
   `assert_no_secrets`); write `PlanItemFalloutEvent` outbox row (payload adds
   capability/adapterKind/manualTaskId) and `planItem` `stateChange` audit
   (`waiting` → `fallout`). Then `_wait_for_operator` (delivered): `retry`
   control → `_run_retry`; for a manual item it sets the item `running` with
   the new attempt and re-enters `_run_manual` (new attempt, `reentry+1`);
   `create-manual-task` sees the pointer's task is `cancelled` (not open),
   creates a **fresh** task, sets the pointer, writes exactly one waiting
   event. `skip` / `cancel` / `compensate` in the operator wait behave as
   delivered; manual-task cancellation is a guarded no-op (the task is already
   cancelled).
5. **Rollover resume (`g+1`):** `load-context` transitions `rolled_over →
   running` (delivered) and returns `manual_resume`; the handler dispatches to
   `_run_manual` with `resume` = the persisted `jeopardyRaised`; step 1 finds
   the open task and **reuses** it (no second task, no second event); the wait
   continues with the remaining `timeout`/`jeopardyAfter` measured from the
   task's `created_at` (so the wall-clock budget survives rollover) and the
   1-year guard applied to the fresh execution.

Event builders (`events.py`): `item_state_change_spec`, `item_fallout_spec`,
`jeopardy_raised_spec`, `jeopardy_cleared_spec` add optional
`capability`/`adapterKind`/`manualTaskId` to their `planItem` body when the
item row carries `capability_name` (manual items add `manualTaskId`; automated
capability items carry capability + adapterKind only; fixed-system items
unchanged). `assert_no_secrets` on the full envelope stays; completion data is
never read by any builder.

Exactly-one-event assertions: each state transition writes one outbox row in
its transaction; the reuse/no-op/skip branches write none; replay returns the
checkpointed step result instead of re-running the transaction.

---

### 8. Manual-task completion handler (Q8)

New module `services/orchestration/src/orchestration/manual_tasks.py`; router
row `POST /manualTask/{id}/completion` → `complete_manual_task_handler`
(`tmf_handler(completion_request, idempotency=IdempotencySpec(required=True),
handler_name="manualTask.completion", auth=config.auth_config())`). Reads
(`GET /manualTask`, `GET /manualTask/{id}`) are `tmf_handler` reads without
idempotency.

#### 8.1 Request, validation order, authorization, idempotency

- AuthN: handler-side Cognito JWT (delivered `tmf_handler`), missing/invalid
  → 401 TMF-shaped, nothing changed.
- AuthZ: `_authorize_command("ManualTask", resource_id=task_id)` →
  `authorize(action="orchestrationCommand", resource="ManualTask",
  resource_id=task_id)`; denied → 403; VP unavailable → 503; fail closed, no
  state change.
- Validation order (matching the contract and HLD Q8): **auth (401) →
  authorization (403/503) → body parse + `completionData` validation (400) →
  task id parse / task load (404) → open-state check (409) → transaction**.
  - Body model `ManualTaskCompletionPayload` (`extra="forbid"`,
    `completionData: dict[str, Any]`): absent/non-object/empty (`len == 0`)/
    more than 100 keys or serialized UTF-8 size > 65536 bytes →
    `TmfApiError(VALIDATION, reason="InvalidInput", message naming
    completionData)` (400). Unknown top-level field → 400 `InvalidInput`.
  - `task_id` parse: malformed/unknown → 404 `NotFound` (no data disclosed).
  - Task not `open` → 409 `StateConflict` (message `"manual task is already
    <state>"`), no change, no event.
- Idempotency: `IdempotencySpec(required=True)` (missing key → 400
  `MissingIdempotencyKey`); principal-scoped replay returns the stored 200 +
  body without a second completion/event; a failed command deletes its
  in-progress record so the key is not consumed.

#### 8.2 Transaction (one OCC-guarded DSQL transaction; the command owns the transition)

Inside `db.transaction(work)`:
1. Load task by id (`load_manual_task`) → 404 if missing (idempotent with the
   pre-check).
2. `complete_manual_task_row(conn, task_id, completed_by=actor_id)`:
   `UPDATE orchestration_manual_task SET state='completed',
   completed_at=now(), completed_by=%s, updated_at=now() WHERE id=%s AND
   state='open'` — rowcount 0 → `TmfApiError(STATE_CONFLICT)` (rolls back the
   whole Tx; nothing changed, nothing published).
3. `complete_item_from_manual(conn, item_id, completion_data=<jsonb>)`:
   `UPDATE orchestration_plan_item SET state='completed', past_ponr =
   past_ponr OR ponr, completion_data=%s, state_changed_at=now(),
   updated_at=now() WHERE id=%s AND state='waiting'` — rowcount 0 →
   `TmfApiError(STATE_CONFLICT)` (rolls back; the task update is undone).
   `completion_data` is serialized with `json.dumps` and bound as a parameter
   (never interpolated, never logged, never passed to `assert_no_secrets`).
4. Load updated task + item.
5. Audit entries in the same Tx (state changes only — **no completion-data
   value**): `manualTask` `stateChange` (`old {state: open}` → `new {state:
   completed}`; actor = verified operator `(sub, "human")`; context
   `{planItemId, planId, capability}`) and `planItem` `stateChange`
   (`old {state: waiting}` → `new {state: completed}`; same actor; context
   `{manualTaskId, capability}`). No `oldValues`/`newValues`/`context` key
   ever holds the data value.
6. Outbox rows in the same Tx: exactly one `PlanItemStateChangeEvent`
   (`completed`, `previousState: waiting`, payload adds capability/
   adapterKind/manualTaskId; **no completion data**) via
   `events.write_outbox`; plus the delivered completion side effects —
   `events.milestone_specs_for_completion(item)` (one `PlanMilestoneReachedEvent`
   when the step has a non-empty name) and, when `item.jeopardy` is true, the
   delivered jeopardy clear (`set_item_jeopardy(False, None)`,
   `PlanJeopardyClearedEvent`, `jeopardyCleared` audit with reason
   `completed-within-due-date`/`completed`).
7. Return updated task + item + outbox rows.

#### 8.3 Post-commit: publish, then signal the execution

- Publish the committed outbox rows via `events.publish_rows(rows,
  provider=deps.get_provider())` — **absorbed failure** (a publish error never
  fails the request; the event-hub outbox sweeper republishes). This is the
  delivered command-handler pattern (`commands.py`).
- Then signal the waiting execution: read the updated item's `callback_id`
  (persisted by the execution's `refresh-callback` step); if absent, log a
  warning and return (execution ended/rolled over — the committed row and
  event stay authoritative; the coordinator advances dependents from the
  event; the execution re-checks item state before any timer fires). Send via
  the delivered Lambda client:
  `send_durable_execution_callback_success(CallbackId=callback_id,
  Result=json.dumps({"kind": "result", "source": "manualTask",
  "manualTaskId": task_id}).encode("utf-8"))` — **no completion data**;
  wrapped in try/except with a warning log (error type only) so a send
  failure (e.g. `CallbackTimeoutException`, execution closed) never fails the
  already-committed request. The orchestration router already holds the
  scoped `lambda:SendDurableExecutionCallbackSuccess` grant on the plan-item
  function (delivered for control callbacks) — no new IAM.
- Response: `200` with `manual_tasks.manual_task_to_resource(task)` (state
  `completed`, `completedAt`, `completedBy`). Rejections (400/401/403/404/409)
  write no outbox row, publish nothing, send no callback.

#### 8.4 Completion-data confinement (tests pin every clause)

`completionData` exists only in `orchestration_plan_item.completion_data`:
- not in `orchestration_manual_task` (no column);
- not in any event payload (`events.*` builders never read it; the outbox
  envelope guard runs on data-free payloads);
- not in audit `old_values`/`new_values`/`context`;
- not in the durable callback payload (`{"kind":"result","source":
  "manualTask","manualTaskId":...}`);
- not in durable step results (the execution's `finalize-manual-result` reads
  only the item state and returns a status);
- not in structured logs (handlers log task id / outcome only; the completion
  body is never logged; add a sentinel test capturing log records);
- returned only by authorized job reads (`Job.completionData` under
  `viewOrchestrationData`); never indexed or filtered in SQL.

---

### 9. Handlers (module map)

| Entry point | Trigger / input | Output | Domain service called | Idempotency | Events emitted |
|---|---|---|---|---|---|
| `integration_hub.router.handler` (existing Lambda) — new family dispatch for `capability`, `capabilityAdapter`, `capabilityRoute` (item + `versions`), `capabilityResolution` (GET query) | API Gateway HTTP API proxy; Cognito JWT verified in each `tmf_handler`; query/body validated per contract | TMF630 responses (`Location`, paging headers, `X-Correlation-Id`) | `routing.py` (`create_capability`/`get_…`/`list_…`/`create_adapter`/`create_route`/`patch_route`/`list_route_versions`/`resolve_capability`), `resolution.py` (pure matcher), `repository.py` SQL | create handlers `IdempotencySpec(required=True)` (principal-scoped, replay returns original 201 + identity); reads/patch unwrapped | **none** (no hub events for routing config) |
| `orchestration.plan_builder.build_plan_for_service_order` (shared module; called by `orchestration.router` `POST /planBuildingTrigger` and the coordinator `ServiceOrderCreateEvent` branch) | service order id + correlation id | `PlanBuildResult` (plan, items, created) | `upstream_client` (service order read; product order read once when capability steps exist), `catalog_client` (published pattern), `galaxy_fulfillment_dsl.expand`, `hub_client.resolve_capability` (deduped), `repository.insert_plan`/`insert_item` | service order id pre-check + `Idempotency-Key` at the sync handler + `UNIQUE (service_order_id)` backstop | in-Tx `OrchestrationPlanCreateEvent` outbox row, published post-commit (absorbed) |
| `orchestration.commands.apply_amendment` (called by `POST /processFlow/{id}/amendment` and the coordinator revision branch) | plan id + revision ref | `AmendmentOutcome` | diff engine, pattern read/expand, **amendment-add resolution** (`order_context` + `resolve_capability` deduped at one amendment instant), `repository.insert_item` (pinned columns) | `last_applied_revision_ref` compare-and-set + `Idempotency-Key` at the handler + `(plan_id, revision_ref)` unique index | in-Tx `OrchestrationPlanStateChangeEvent` (generation bump) + audit; rejected amendments publish nothing |
| `orchestration.manual_tasks` handlers via `orchestration.router.handler`: `GET /manualTask`, `GET /manualTask/{id}` (read) and `POST /manualTask/{id}/completion` (command) | proxy event; JWT; query filters / completion body (`completionData`) | 200 array/`ManualTask`; 200 `ManualTask` on completion | `manual_tasks.complete_manual_task` (one OCC Tx), `repository.list_manual_tasks`/`load_manual_task`, `events.write_outbox`/`publish_rows`, `audit.write`, `deps.get_lambda_client().send_durable_execution_callback_success` | completion `IdempotencySpec(required=True)`; reads unwrapped | in-Tx `PlanItemStateChangeEvent(completed)` (+ milestone, + jeopardy clear when flagged) outbox row; published post-commit (absorbed); rejected commands publish nothing |
| `orchestration.item_execution.handler` (existing durable function) | async invoke `{planItemId, executionGeneration, attempt}` (qualified `live` alias ARN) | final status dict | `load-context` (pinned target/manual flag), `_run_manual` (create task, wait, raise jeopardy, fallout, rollover, compensation, skip, amend), delivered sync/invoke paths | durable named execution + replay checkpointing; task-row guards; one active callback | in-Tx outbox rows for waiting/completed/fallout/jeopardy/rolled_over events (published by the event-hub outbox sweeper); completion data never in payloads |
| `orchestration.coordinator.handler` | SQS ESM (`ServiceOrderCreateEvent`, `ProductOrderCreateEvent` revision, `CancelServiceOrderCreateEvent`, own item events) | batch item failures | **unchanged logic**; plan build/amendment now resolve through the shared builder; permanent `TmfApiError` (including 400 `UnknownCapability`) logs + acks; transient (503 / OCC / revision pending / report 409) releases the dedupe claim + redelivers | event dedupe claim + state guards | unchanged (advance events/outbox, upstream reports) |
| `orchestration.sweeper` | EventBridge Scheduler | scan outcomes | unchanged — re-invokes unconfirmed starts, raises/clears jeopardy; never resolves routing | — | unchanged outbox events |
| `service_catalog.router` pattern save/dry run | unchanged | unchanged | `galaxy_fulfillment_dsl.validate`/`expand` now accepts capability steps | unchanged | unchanged |
| `event-hub` outbox sweeper | scheduled | — | unchanged; already lists `orchestration_outbox` in `GALAXY_OUTBOX_TABLES` | — | republishes unpublished rows (incl. execution-written manual-task events) |

No new Lambda, API, queue, schedule, secret or DynamoDB table.

---

### 10. Security and IAM (Q9)

#### 10.1 Trust boundaries and data classification

Unchanged boundaries plus: (3) orchestration router/coordinator → hub
management API `GET /capabilityResolution` with the orchestration M2M bearer
(Cedar `resolveCapability`, named-Client policy); no new outbound URL host
(the hub URL is stack configuration). Completion data is business-confidential
(serial numbers, circuit IDs): stored only in `orchestration_plan_item.
completion_data`, never logged, never in events/audit/callback/step results,
returned only by authorized job reads. Manual-task characteristics are
customer business data readable only under `viewOrchestrationData` (CPM
denied). Routing configuration is internal topology (integration engineer /
admin; resolution also orchestration's M2M client only). Resolution context
attributes (`customerId`, `vendor`, `region`, `productSpecificationId`) are
internal identifiers, not PII, and are not logged with their values.

#### 10.2 Cedar policies — exact texts

**Identity stack (`infra/lib/identity-stack.ts`, `cedarPolicies` map) — two
additive `integrationEngineer` role policies** (`name/`-prefixed at the
`CfnPolicy`, existing policy texts untouched):

`capabilityRoutingManage`:

```cedar
permit(principal, action == GalaxyIdentity::Action::"manageCapabilityRouting", resource)
  when { principal is User && principal.roles.contains("integrationEngineer") };
```

`capabilityRoutingRead`:

```cedar
permit(principal, action in [
    GalaxyIdentity::Action::"viewCapabilityRouting",
    GalaxyIdentity::Action::"resolveCapability"
  ], resource)
  when { principal is User && principal.roles.contains("integrationEngineer") };
```

`admin` rides the delivered `adminFullAccess` blanket (`principal is User &&
roles.contains("admin")`); `customerProjectManager` holds none (403).

**IntegrationHub stack (`infra/lib/integration-hub-stack.ts`) — one additive
named-`Client` policy**, emitted only when `props.orchestrationM2mClientId`
is set (the stack already receives the client id; no CFN cycle — board
m-1333): `orchestrationCapabilityResolution` (`name/
orchestrationCapabilityResolution`):

```cedar
permit(principal == Client::"${props.orchestrationM2mClientId}",
       action == GalaxyIdentity::Action::"resolveCapability", resource);
```

Least privilege: orchestration's client can call only the resolution query —
not read or mutate routing configuration; no other M2M client is granted the
action.

**Orchestration stack**: no new policy (manual-task reads ride
`viewOrchestrationData`, completion rides `orchestrationCommand`; both already
grant order-operations, and reads include integration-engineer; CPM holds
neither). **Manual-task resource strings used by handlers:**
`viewOrchestrationData` against `ManualTask` (list/retrieve; `resource_id`
for retrieve), `orchestrationCommand` against `ManualTask` with
`resource_id = task_id` for completion. Hub resource strings: `Capability`,
`CapabilityAdapter`, `CapabilityRoute` (see §4.1).

#### 10.3 Cedar schema (`buildCedarSchema()`, `GalaxyIdentity`) — additive

- `actions` additions:
  ```yaml
  manageCapabilityRouting:
    appliesTo: { principalTypes: [User], resourceTypes: [Capability, CapabilityAdapter, CapabilityRoute] }
  viewCapabilityRouting:
    appliesTo: { principalTypes: [User], resourceTypes: [Capability, CapabilityAdapter, CapabilityRoute] }
  resolveCapability:
    appliesTo: { principalTypes: [User, Client], resourceTypes: [Capability] }
  ```
- `viewOrchestrationData.appliesTo.resourceTypes` gains `ManualTask`;
  `orchestrationCommand.appliesTo.resourceTypes` gains `ManualTask`.
- `entityTypes` additions: `Capability`, `CapabilityAdapter`,
  `CapabilityRoute`, `ManualTask` (empty attribute records, like the delivered
  decision resources).
- Validation mode stays OFF (reference schema); the decisions are proven by
  the deploy smoke (§10.5) and unit tests with the policy fake.

#### 10.4 IAM least privilege per function (no new grants)

- **`integration-hub` router** (existing role): DSQL `DbConnect`/
  `DbConnectAdmin` on the existing cluster (new tables live in the same
  database — no new statement); `verifiedpermissions:IsAuthorized` on the
  existing policy store (existing); `galaxy-idempotency` five verbs (existing,
  used by the three new create handlers); no S3/secret/queue change. The
  existing hub secrets grants are untouched. **No new secret.**
- **`orchestration` router** (existing role): existing DSQL, VP,
  `galaxy-idempotency`, M2M secret read, `HubPublisher` publish binding, and
  the existing `lambda:SendDurableExecutionCallbackSuccess/Failure` grant on
  the plan-item function (delivered for control callbacks — reused by manual
  completion); no `lambda:InvokeFunction` added. Only env change: add
  `GALAXY_HUB_URL` (§11).
- **`orchestration` coordinator** (existing role): existing grants (DSQL,
  dedupe table, M2M secret, publish, `alias.grantInvoke` on the plan-item
  function, three consumer queues). Only env change: add `GALAXY_HUB_URL`.
- **`orchestration` plan-item durable function**: unchanged role/env (already
  has `GALAXY_HUB_URL`, catalog/service-ordering URLs, DSQL, own alias
  invoke). It has no `SendDurableExecutionCallback*` (it is the waiter).
- **service-catalog, event-hub, identity**: unchanged.

Secrets (names only, existing — no new or rotated values): the delivered
orchestration M2M client secret (Secrets Manager, in-memory only via the
existing `m2m` module) and the existing hub registry namespaces. Callback
authentication is unchanged (hub `/callbacks/{systemId}` HMAC/OAuth; manual
completion is a user JWT + Cedar command, no network callback; durable
callback completion is an IAM-scoped `SendDurableExecutionCallbackSuccess`
from the router).

#### 10.5 Deploy smoke assertions (m-0015 lesson: moto cannot prove Cedar)

Extend `scripts/smoke_orchestration_deploy.py` (or add
`scripts/smoke_capability_routing.py`) to assert, against dev:
1. integration engineer (Cognito user with `integrationEngineer` role) can
   create capability + adapter + route and read them (201/200);
2. a user with only `customerProjectManager` gets 403 on create/read/resolve
   (capability routing) and on `GET /manualTask` and `POST /manualTask/{id}/
   completion`; 401 for no token;
3. orchestration's M2M client (client-credentials token) gets 200 on
   `GET /capabilityResolution` (named-Client policy) and cannot create a
   capability (403);
4. Cedar policy-store unavailability path is covered in unit tests (policy
   fake raising / `GALAXY_POLICY_FORCE_FAIL=true` test env only → 503, never
   access);
5. end-to-end demo path (capability + two adapters + effective-dated rules →
   order resolves to matching adapter → unmatched capability creates a manual
   task → completion with serial number → dependents start → in-flight item
   keeps routing after a new rule takes effect → new order picks up the new
   adapter → fixed-system pattern unchanged).

---

### 11. Configuration and wiring (Q10)

- **Environment variables** — no new variable *names*; two existing stack
  props are wired to existing names in `infra/lib/orchestration-stack.ts`:
  - orchestration router environment: add `GALAXY_HUB_URL: props.hubUrl`;
  - orchestration coordinator environment: add `GALAXY_HUB_URL: props.hubUrl`.
  (The plan-item function env already sets `GALAXY_HUB_URL`.)
  Everything else unchanged: `GALAXY_DSQL_*`, `GALAXY_VP_POLICY_STORE_ID`,
  `GALAXY_AUTH_*`, `GALAXY_M2M_*`, `GALAXY_AUTH_TOKEN_ENDPOINT`,
  `GALAXY_SERVICE_ORDERING_API_URL`, `GALAXY_PRODUCT_ORDERING_API_URL`,
  `GALAXY_SERVICE_CATALOG_API_URL`, `GALAXY_PLAN_ITEM_FUNCTION_ARN`,
  `GALAXY_HUB_PUBLISH_URL`, `GALAXY_DEDUPE_TABLE`,
  `GALAXY_ROLLOVER_MARGIN_DAYS=7`, `IDEMPOTENCY_TABLE_NAME`,
  `GALAXY_HUB_AUDIENCE_CLIENT_IDS`, `GALAXY_KNOWN_SYSTEMS`.
- **Constants pinned in code (not env):**
  - orchestration `config.py`: `CUSTOMER_RELATED_PARTY_ROLE = "customer"`,
    `PRODUCT_ORDER_RELATED_ENTITY_ROLE = "productOrder"`,
    `CHARACTERISTIC_COUNTRY = "country"`, `CHARACTERISTIC_VENDOR = "vendor"`;
  - orchestration `hub_client.py`: `RESOLUTION_CONNECT_TIMEOUT_S = 2.0`,
    `RESOLUTION_READ_TIMEOUT_S = 5.0`, `HUB_MANAGEMENT_BASE =
    "/tmf-api/integrationHubManagement/v5"`; default poll interval 60 s (existing);
  - integration-hub: `API_BASE_PATH` exists; context key allow-list
    `("vendor","productSpecificationId","region","customerId")`; limit max
    1000 default 50; resolution instant default now UTC;
  - orchestration reads: job `fields=` allow-list extended; manual-task list
    limit 1..100 default 50.
- **Migrations registration:** no CDK change — the existing migrations custom
  resources bundle `services/integration-hub/migrations/` and
  `services/orchestration/migrations/` (+ `outbox/`) and re-run the idempotent
  runner on content hash; the new `0024…`/`0025…` files are picked up.
- **CDK changes (additive only):** `identity-stack.ts` (schema entries +
  two role policies), `integration-hub-stack.ts` (one named-Client policy),
  `orchestration-stack.ts` (two `GALAXY_HUB_URL` env entries). No new stack,
  HTTP API, Lambda, queue, schedule, secret, DynamoDB table, S3 bucket or VPC
  resource; `cdk-nag` clean; idle cost stays ≈ $0.
- **Secrets / SSM parameters / feature flags:** none new. No `hub_caller`
  change (resolution authorization is Cedar, not the seam gate). No seed.
- **Generated clients:** after contract edit, run
  `npm run codegen --workspace @galaxy/api-clients`; generated types recompile
  (`npm run typecheck --workspace @galaxy/api-clients`).

---

### 12. Error model

| Condition | HTTP status | Reason (TMF `Error`) | Where | Effect |
|---|---|---|---|---|
| Missing/invalid/expired access token | 401 | `Unauthorized` | every new route (hub + orchestration) | nothing changed |
| Cedar deny (role/action/`ManualTask`/named-Client) | 403 | `Forbidden` | hub routing routes; manual-task reads/completion; resolution by non-permitted client | nothing changed; `identity_audit_entry` denied write (delivered `policy.authorize`) |
| Policy store unavailable/error | 503 | `PolicyServiceUnavailable` (hub, via helper) / `ServiceUnavailable` (orchestration `tmf_handler` mapping) | gated routes | nothing changed, fail closed, audited |
| Hub field/format validation: invalid capability name, unknown/empty/non-string condition key/value, priority ≤0 or non-integer, malformed `effectiveFrom`/`effectiveTo`, `effectiveTo` not after `effectiveFrom`, patch of `capability`/unknown key/`null`, malformed `instant`, empty/unknown/over-length resolution context attribute, missing query `capability`, unknown `fields=` attribute | 400 | `InvalidInput` (message names the offending field/value) | hub | nothing stored/changed |
| Hub reference validation: unregistered capability, unregistered (or soft-deleted) system, undeclared operation, unknown adapter, adapter of another capability | 400 | `UnknownReference` (message names the value and requirement) | hub | nothing stored/changed |
| Duplicate capability name; duplicate route priority within a capability | 409 | `StateConflict` (message names the name or the conflicting rule id) | hub | nothing stored; current version unchanged |
| Unknown capability/adapter/route id; unregistered capability on resolution query (or unknown route on versions) | 404 | `NotFound` | hub | no data disclosed, nothing changed |
| Missing required `Idempotency-Key` | 400 | `MissingIdempotencyKey` | hub creates; orchestration commands incl. completion | nothing changed |
| Duplicate `Idempotency-Key` on a succeeded command | original 201/200 | — | hub creates; completion | original resource identity/result, no second entry/version/completion/event |
| Plan build: unregistered capability (hub resolution 404) | **sync: 400**; **async: logged + acked** | `UnknownCapability` (message names the capability) | orchestration plan build (`plan_builder` maps hub 404) | no plan, no outbox row, no event (async: permanent `TmfApiError` classification → no redelivery) |
| Plan build: hub resolution 5xx/timeout/unreachable/malformed; product-order/catalog/service-order 5xx (delivered clients) | **sync: 503**; **async: transient → SQS redelivery** | `DependencyUnavailable` | orchestration plan build | no partial plan, no event; idempotent rebuild |
| Plan build: product order / service order 404 (delivered clients) | 404 (permanent) | `NotFound` | orchestration plan build | no plan, no event; async log + ack |
| Plan build: automated resolution without `completionMode` (broken adapter binding after system patch) | 400 (permanent) | `UnknownReference` naming adapter/system/operation | orchestration plan build | no plan, no event |
| Plan build: hub resolution 400 (query rejected — server bug) | 400 (permanent) | `InvalidInput` | orchestration plan build | no plan, no event |
| Plan build: hub resolution 401/403 (our token/policy misconfigured) | 503 (transient) | `DependencyUnavailable` | orchestration plan build | fail closed; redelivery after fix |
| Completion: missing/non-object/empty/oversized `completionData`, unknown body field | 400 | `InvalidInput` | orchestration completion command | task stays open, item stays waiting, no event |
| Completion: unknown/malformed manual-task id | 404 | `NotFound` | orchestration completion command | nothing changed, no event |
| Completion: task not `open` (completed/cancelled) or item not `waiting` (guard rowcount 0) | 409 | `StateConflict` | orchestration completion command | nothing changed (Tx rolled back), no event |
| Manual-task timeout / callback failure | n/a (plan-item state) | — | durable execution | item `fallout`, manual task `cancelled`, fallout task + `PlanItemFalloutEvent`; operator actions as delivered |
| DSQL OCC serialization conflict | — | — | any transaction | whole transaction retried (≤5, jittered backoff); exhausted → contained 500/503 as delivered |
| Duplicate key (23505) on hub create | 409 | `StateConflict` | hub | race-safe backstop (idempotency replay handled before) |

Downstream error mapping summary: hub resolution client (§5.3); product-order/
service-order/catalog clients keep the delivered mapping (404 → 404, other
failures → 503 `DependencyUnavailable`); hub `/invoke` failed outcomes remain
200 business envelopes (delivered). Rejections never write an outbox row and
never publish.

---

### 13. Integration (adapters, mappings, test doubles)

- **Connector/transport:** none new. `integration-hub`'s `POST /invoke` and
  `POST /poll` seam is unchanged; capability steps call the pinned
  `systemId`/`operation` through it, with the pinned `resolved_completion_mode`
  selecting the execution wait path (`sync` → complete; `callback` → one
  durable callback; `poll` → wait-for-condition at the delivered 60 s default,
  since capability steps declare no `pollInterval`). The step's optional
  `mappingId`/`parameters` remain pattern attributes; the hub applies the
  bound operation's registered JSONata mappings exactly as for a
  system-targeted call (no mapping template changes).
- **New outbound call:** orchestration → hub management API
  `GET /tmf-api/integrationHubManagement/v5/capabilityResolution` (M2M bearer,
  Cedar `resolveCapability`, connect 2 s/read 5 s, no retry) — the
  `hub_client.resolve_capability` adapter (§5.3); test double is a fake
  implementing the same method with a call counter and error injection.
- **Upstream reads:** service-order read (delivered), product-order read once
  per plan build / amendment batch only when capability steps exist
  (delivered `ProductOrderingClient`, unchanged mapping). No API changes to
  product-ordering/service-ordering.
- **Systems and simulators:** delivered Cosmos/OSO simulators and their
  registered systems unchanged; a second vendor adapter is configuration only
  (a second adapter bound to a registered system/operation; no new simulator,
  no vendor-shaped payload change). Simulator controls used by tests/demo:
  existing `/_sim/*` scenario selection (`happy`, `slow`, `flaky`, `reject`,
  `never-callback`, `partial`), latency/failure rate/callback delay, reset and
  seed; a `reject`/`flaky` scenario drives the delivered retry → fallout
  path; a capability with no matching route creates one manual task and makes
  no outbound call (asserted via the simulator request log).
- **Test doubles (code-level):**
  - orchestration: fake hub client (`resolve_capability` returning scripted
    automated/manual outcomes, recording calls, raising the mapped errors),
    fake Lambda client (callback send + capture), fake DSQL provider/fakedb
    extended for the new columns/tables, durable SDK local test runner;
  - integration-hub: in-memory/repository-fake routing services for unit
    tests, the DSQL-subset local Postgres and the dev cluster for the new
    migrations and OCC/unique checks; VP policy fake (allow/deny/raise) and
    `GALAXY_POLICY_FORCE_FAIL=true` (test-only) for 503;
  - service-catalog/DSL: existing pure-library tests (no fakes needed).
- **No new SSRF surface:** no caller-supplied URL; the hub URL and management
  base path are stack constants.

---

### 14. MCP and agents; UI

None in this change (proposal). No new UI route, screen, component, AppSync
Events channel, MCP tool, AgentCore Gateway binding, agent, model profile or
eval set is added; no `packages/ui-kit` or `apps/*` change. The new OpenAPI
operations (capability/adapter/route CRUD, resolution query, `manualTask`
reads/completion) and the extended `Job` read fields are the seam the later
Studio routing/task screens and integration-onboarding / orchestration-fallout
agents will expose as MCP tools (callers keep their own token, inheriting the
same Cedar decisions).

---

### 15. Test design hooks and build-group deliverables (Q11)

#### 15.1 Contract and lint checks

- `npx --yes @redocly/cli lint contracts/openapi/integration-hub.yaml`,
  `.../orchestration.yaml`, `.../service-catalog.yaml` → exit 0;
- `npx --yes @asyncapi/cli validate contracts/asyncapi/orchestration.yaml` →
  exit 0 (delivered 3.0.0; only the delivered "latest version" info);
- `npx openspec validate add-capability-registry --strict` → valid;
- `npm run codegen --workspace @galaxy/api-clients` + `npm run typecheck
  --workspace @galaxy/api-clients` (build stage, after contracts);
- generated clients are not edited by hand.

#### 15.2 Test file map (new / extended)

| Area | Files |
|---|---|
| DSL (`packages/fulfillment-dsl`) | `tests/test_validate.py` (capability form, exclusivity matrix, invalid name, neither/both, missing operation, known-systems bypass), `tests/test_canonical.py` (golden hash unchanged, capability canonical shape, shuffle invariance), `tests/test_expand.py` (capability preview attributes, no adapter fields), `tests/test_purity.py` (no I/O for capability dry run) |
| service-catalog | `tests/test_patterns.py`, `tests/test_api_patterns.py` (save/publish/dry-run capability scenarios; `dslVersion 1.1` rejected; system-targeted unchanged) |
| py-common | `tests/test_audit.py` (`ORCHESTRATION_ENTITY_TYPES` includes `manualTask`; DDL/contract cross-check) |
| integration-hub | new `tests/test_resolution.py` (pure matcher: priority, AND exact match, absent attribute, `{}` default, half-open window boundaries at exact `effectiveFrom`/`effectiveTo`, determinism, manual fallback per capability); new `tests/test_routing.py` (validation matrix, resource mapping, `fields=`, paging/filter validation, route versions); new `tests/test_capability_api.py` (router: 201/200/400/401/403/404/409/503, idempotent replay, Cedar action strings, no events); extend `tests/test_migrations.py` (four tables, constraints/CHECKs/indexes, one DDL per file, async indexes, no jsonb index); extend `tests/test_domain.py`/`test_router.py` as needed |
| orchestration | `tests/test_plan_builder.py` (context derivation incl. absent attributes, product-order read once/skip when no capability, one instant, dedupe call count, pre-check returns original with zero hub calls, unknown capability 400 no plan/no outbox/no event, hub timeout 503, manual vs automated pinning, fixed-system rows null, amendment-add resolves at amendment instant while existing/past-PONR keep routing); `tests/test_hub_client.py` (`resolve_capability` URL/query/timeouts/response parsing, error mapping 404→UnknownCapability, 400, 401/403→503, 5xx/timeout→503); new `tests/test_manual_tasks.py` (completion validation order, 400/401/403/404/409, idempotent replay, guarded transitions, audit without data value, single completed event + milestone + jeopardy clear, publish absorbed, callback payload data-free, callback send failure absorbed, no publish on rejection, confinement/log sentinel); `tests/test_reads.py` (job resolved fields, `manualTaskId`, `completionData` under authorization, `fields=` allow-list, manual-task list/retrieve, CPM 403); `tests/test_events.py` (additive capability fields, no completion data); `tests/test_router.py` (manualTask routes/auth); `tests/test_audit.py`; `tests/test_migrations.py` (new columns/table/indexes, audit CHECK widening, existing rows null); `tests/workflows/test_item_execution.py` (durable scenarios below) |
| contract tests | `tests/contract/integration_hub_wsgi.py` / `orchestration_wsgi.py` route the new paths; new `tests/contract/test_capability_routing_contract.py`, `tests/contract/test_manual_task_contract.py` (Schemathesis: status codes, TMF error shape, paging headers, `fields=`) |
| e2e / smoke | `scripts/smoke_capability_routing.py` (deploy smoke of §10.5 + §15.5 demo); `tests/e2e/` API-level demo flow (no UI screen) |
| performance | timing harness in the smoke script (see §15.5) |

#### 15.3 Durable local-runner scenarios (`tests/workflows/test_item_execution.py`)

1. Automated capability item: `load-context` uses pinned target, hub
   `/invoke` receives pinned `systemId`/`operation` and key
   `<planItemId>-a<attempt>`, callback completes, replay after wait is
   idempotent.
2. Manual happy path: `create-manual-task` inserts open task + `waiting`
   transition + audit + exactly one waiting event; wait; completion callback
   (`{"kind":"result","source":"manualTask"}`) → `finalize-manual-result`
   no-op returns completed.
3. Replay after callback / duplicate callback: no second transition, no
   second event.
4. Jeopardy threshold: first wait chunk times out → `PlanJeopardyRaisedEvent`
   + audit + `jeopardy` flag; second chunk continues to timeout.
5. Timeout → fallout: item `fallout`, open task `cancelled`, fallout task
   exists (payload names item), one `PlanItemFalloutEvent` with capability
   fields, then `wait-for-operator`.
6. Fallout retry: `retry` control → new attempt → fresh manual task (old
   cancelled, pointer updated), one waiting event for the new attempt.
7. Pre-PONR cancel: `cancel` control → compensation steps (reverse order) →
   `compensate-finalize` cancels task + item in one Tx, one event; guarded
   no-op when item already terminal.
8. Past-PONR cancel: control callback rejected by rule table (no-op + audit);
   item stays waiting, task stays open/completable.
9. Skip while waiting: item `skipped`, task `cancelled`, one event.
10. Amend while waiting: pinned routing unchanged; task characteristics
    refreshed; wait re-entered with fresh callback; no new task/event.
11. Rollover near 1 year: guard persists `resume_state`, `g+1` execution
    reuses the open task without duplicate task/event and resumes timers from
    `task.created_at`; cap-truncated wait rolls over instead of fallout.
12. Lost completion callback: committed row + event still advance dependents
    (coordinator from the event); execution's `finalize-manual-result`/timers
    re-check item state and produce no spurious jeopardy/fallout.
13. Completion-command race with timeout: command commits first → timeout
    step sees `completed` → no fallout; timeout commits first → command sees
    task cancelled → 409.
14. Automated capability `poll` mode (resolved operation completion `poll`):
    wait-for-condition at 60 s default; confirmed → complete.
15. Fixed-system item and pre-existing (`adapter_kind` null) item fallback
    unchanged.

#### 15.4 Simulator and seed fixtures

- No new seed. Tests/demo create (via the management API with
  `Idempotency-Key`) capability `activateService` and `provisionDevice`,
  adapters bound to the delivered registered systems' declared operations
  (e.g. `cosmos`/`oso` as delivered in the dev seed), and routing rules with
  explicit `effectiveFrom`/`effectiveTo` (ACME/US priority 10; scheduled
  swap rule effective at a future instant; a zero-condition default rule
  where needed). Simulator controls: `happy` for the success path,
  `reject`/`flaky` for retry → fallout, callback delay for wait/jeopardy
  timing; reset between scenarios. Capability with no matching route ⇒ one
  manual task, zero outbound calls (assert via simulator request log).

#### 15.5 Performance measurement method (NFR budgets)

- Local: unit/integration timing for the pure matcher and repository calls
  (not the NFR evidence).
- Dev: extend `scripts/smoke_capability_routing.py` with a timing loop
  (`time.perf_counter`, N = 20, warm Lambda) measuring resolution query,
  capability/adapter/route CRUD, manual-task read, completion command,
  and plan build (with and without capability steps); compute p50/p95/p99 and
  record them in `factory/test-report.md` against the HLD budgets (resolution
  p95 ≤ 250 ms / p99 ≤ 500 ms; CRUD ≤ 500 ms / 1 s; manual-task read ≤ 300 ms;
  completion ≤ 700 ms / 1.5 s; plan build ≤ 500 ms p95 overhead for 10
  distinct contexts). Also assert call counts: one resolution call per
  distinct `(capability, context)`, zero on a duplicate trigger.

#### 15.6 Traceability

`factory/test-report.md` carries the traceability matrix: each of the
19 integration-hub/orchestration requirements / 67 scenarios, plus the 5
`fulfillment-patterns` ADDED requirements / 13 scenarios and the 4 delivered
scenarios of the MODIFIED `Step kinds carry the fields their kind requires`,
maps to at least one passing automated test (or the deploy smoke for the
Cedar/demo paths). Line coverage ≥ 80% on changed packages; `ruff` +
`mypy --strict`; contract lint; `cdk-nag` clean.

#### 15.7 Build-group deliverables

| Build group | Deliverables |
|---|---|
| `packages/py-common` | `ORCHESTRATION_ENTITY_TYPES` gains `manualTask`; test + DDL/contract cross-check update |
| `packages/fulfillment-dsl` | `models.py` optional target fields + `_CAPABILITY`; `validate.py` phase-3 call-system rules (`_REQUIRED["callSystem"] = ()`, `ConflictingTarget`, per-form completeness); `expand.py` `_ATTRIBUTES` + `capability`; tests (golden hash unchanged) |
| `services/service-catalog` | no source change; extend tests for the new accepted pattern form and dry-run preview |
| `services/integration-hub` | migrations `0024`–`0029`; `routing.py` + `resolution.py` (pure matcher) + `repository.py` SQL; `router.py` routes/handlers/auth/idempotency/query validation; tests + fakedb/WSGI contract adapters |
| `services/orchestration` | migrations `0025`–`0033`; `config.py` constants; `hub_client.py` `resolve_capability` + timeout/error mapping; `plan_builder.py` `order_context`/product-order read/instant/dedupe/pre-check/pinning; `commands.py` amendment-add resolution; `repository.py` new columns/rows/SQL for manual tasks; `events.py` additive payload fields; `item_execution.py` target resolution + `_run_manual` + guarded fallout/cancel/skip/amend/rollover + `finalize-manual-result`; `manual_tasks.py` + router dispatch + `reads.py` fields/allow-lists/entity-exists; `audit.py` vocabulary via py-common; tests (durable local runner included) |
| `infra` | `identity-stack.ts` Cedar schema + `capabilityRoutingManage`/`capabilityRoutingRead`; `integration-hub-stack.ts` `orchestrationCapabilityResolution`; `orchestration-stack.ts` `GALAXY_HUB_URL` in router + coordinator env; `cdk-nag` clean; migrate via existing CRs |
| `apps/*`, `packages/ui-kit`, `packages/api-clients` (hand-written), `agents/*`, `simulators/*` | none (api-clients regenerated only) |
| `test-engineer` | tests above, traceability matrix, perf numbers, `factory/test-report.md` |
| `devops-engineer` | deploy order Identity → IntegrationHub → ServiceCatalog/Orchestration (us-east-2, profile `aws-toolkit`), smoke (§10.5/§15.5), `factory/deploy-report.md` including idle-cost ≈ $0 |

#### 15.8 Decisions recorded on the board

LLD key choices posted as `decision` messages for downstream challenge:
1. Resolution response carries both `instant` and `resolvedAt`, plus additive
   `routingRuleVersion` and `completionMode` (dual alias to satisfy the
   requirement text and scenario; completionMode needed for pinning).
2. Manual-task uniqueness is **one open task per item** (partial unique index)
   not a global `plan_item_id` unique, so fallout retries create a fresh task;
   plus the nullable `orchestration_plan_item.manual_task_id` pointer column.
3. Orchestration resolution error mapping (404 → 400 `UnknownCapability`; hub
   400 → 400 `InvalidInput` permanent; 401/403 → 503 transient; 5xx/timeout/
   malformed → 503 transient).
4. `GALAXY_HUB_URL` added to the orchestration router and coordinator
   environments (plan builder now calls the hub resolution query).
5. Durable-execution-origin outbox rows rely on the delivered event-hub outbox
   sweeper (no `publish_rows` inside durable steps); the completion command
   publishes post-commit directly like the other orchestration commands.
