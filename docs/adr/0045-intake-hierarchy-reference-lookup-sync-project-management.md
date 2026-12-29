# ADR-0045: Child-order intake validates hierarchy references with a synchronous project-management read

- **Status:** Accepted (revised 2026-12-28, board m-4084: base URL via SSM config seam to break the CDK DependencyCycle)
- **Date:** 2026-12-28
- **Deciders:** solution-architect (factory HLD stage), scope set by product-analyst (proposal `add-project-hierarchy-model`, OM-INT-07, OM-LIF-09)
- **Change:** `add-project-hierarchy-model`

## Context

A child order MUST carry a parent-order reference, the parent's agreement and a
project reference, each validated at intake on both entries (sync REST and the
async SQS channel): the parent must exist, be an umbrella, and not be in a final
roll-up state; the agreement must be the parent's; the project must exist,
belong to the order's customer and be `active`; and every place must be a site
of that project in release state `released` (400 for a non-project place, 409
for an unreleased site). A revision of an umbrella order changing the ordered
scope of a released or live site is rejected with 409 naming the required path.

Project, site and release state are owned by project-management. The delivered
cross-component read pattern is an M2M HTTP client with a fixed, stack-configured
base URL and no cache (project-management's `order_client.py`, ADR-0015
event-as-trigger). The reverse edge — product-ordering reading project-management
at intake — is new. The spec fixes the failure behaviour: an unavailable
reference lookup fails intake cleanly with a TMF-shaped 503 and no order stored,
and a retry under the same `Idempotency-Key` creates exactly one order.

## Decision

1. **Add a `ProjectClient` read client to product-ordering** following the
   delivered `OrderClient` pattern: the component's own M2M token, connect 2 s /
   read 3 s, **no retries in the request path** (retry ownership is layered,
   AGENTS.md §2.4: the caller retries with the same idempotency key on the sync
   entry; SQS redelivery is the async entry's retry layer). The base URL comes
   from a **component-neutral SSM configuration seam** (amendment, board
   m-4084): the project-management stack writes
   `/galaxy/<env>/project-management/api-endpoint` from its own `ApiEndpoint`
   output; product-ordering receives only the parameter **name** as static
   configuration and resolves the value at invocation through the platform's
   Parameters mechanism (Lambda Extension or a cached boto3 read, AGENTS.md
   §5/§8.5). The value is written by infrastructure from the PM stack's own
   endpoint — never request- or event-derived, so the no-SSRF-surface property
   is preserved. There is **no stack-level product-ordering →
   project-management reference** (no CDK import, no `cdk.Lazy` workaround):
   the two stacks never import each other's resources, which is what breaks the
   CDK `DependencyCycle` the delivered project-management → product-ordering
   edge (`PRODUCT_ORDERING_BASE_URL`) would otherwise close.
2. **Fail closed.** A connection error, timeout, 5xx or unexpected status maps
   to a TMF-shaped `503 DependencyUnavailable`; no order is stored and no
   idempotency record is consumed as a success, so a retry under the same key
   re-runs validation and creates exactly one order once the service is readable
   (Powertools idempotency already guarantees the single-order outcome).
   A 404 from project-management for a named project/site is a **permanent**
   validation failure → TMF-shaped 400/409 per the spec, never a retry.
3. **One bounded lookup per intake.** Validation resolves the project (id,
   customer, state) and the order's places (site membership, release state) in
   a single read-model call, so intake adds at most one round trip. The
   umbrella-final check (409) is a local read in product-ordering (ADR-0044).
4. **Only umbrella-order revisions read site release state.** Child-order and
   transactional-order revisions keep the delivered revision rules and make no
   project-management call.

## Consequences

- Order-intake availability for child orders is now coupled to
  project-management availability; the coupling is bounded by the fail-closed
  503, the idempotent retry and the DLQ on the async entry — acceptance of
  transactional and umbrella orders is unaffected.
- No cache: site release state is read fresh, so a site released between
  submissions can never be accepted against a stale `unreleased` view (and vice
  versa a just-released site cannot be missed). Only the **base URL** is cached
  per execution environment (the Parameters mechanism), never the response.
- **Deployment order is unchanged** (delivered order: ProductOrdering before
  ProjectManagement — the PM stack consumes the PO `ApiEndpoint` output as
  `PRODUCT_ORDERING_BASE_URL`). The SSM seam removes the reverse stack-level
  edge instead of reordering the stacks: the PM stack owns and writes the
  parameter from its own endpoint output; the PO stack knows only the parameter
  name and resolves it at invocation. Until the PM stack has deployed and
  written the parameter, child-order intake fails closed with 503 (the same
  fail-closed semantics as an unavailable service); the deploy smoke checks run
  after both stacks.
- One new SSM parameter (`/galaxy/<env>/project-management/api-endpoint`, free)
  and one least-privilege `ssm:GetParameter` grant on the two product-ordering
  functions, scoped to that parameter ARN (constructed from account/region
  context, never imported from the PM stack). This amends the earlier
  "no new SSM parameter" configuration note.
- Threat model: the base URL remains infrastructure-written configuration —
  never request- or event-derived — so the no-SSRF-surface property is
  unchanged; the PM stack is the sole writer, the PO functions read-only.

## Alternatives

- **A local projection of project/site state inside product-ordering** fed by
  events: rejected — staleness would accept child orders against unreleased
  sites or reject released ones, duplicating ownership of data project-management
  owns and adding an event pipeline for a read that must be fresh at intake.
- **Validate after acceptance (compensating rejection)**: rejected — the spec
  requires rejection with no order created on both entries; a post-hoc
  cancellation would publish events the spec forbids and leave a rejected order
  in the feed.
- **Retries inside the request path**: rejected — layered retry ownership
  (AGENTS.md §2.4); the caller's idempotent retry is the retry layer.
- **Routing the read through the integration-hub `/invoke` seam** (board m-4089
  option 2): rejected — the hub seam is the external-system boundary (registry,
  SSRF guard, mappings); registering a Galaxy component as a hub system would
  add a hop to the intake critical path, re-express the fail-closed 503 through
  the hub's error model, and stretch the seam beyond its purpose. It also
  breaks the delivered direct-M2M-read pattern (PM→PO `order_client`,
  PO→InventorySync installed-base read).
- **`exportValue` / `Fn.importValue` to bypass the CDK cycle** (option 3):
  rejected — mutual CloudFormation imports break fresh-environment bootstrap
  and depend on a deploy ordering CDK does not enforce.
- **Revisiting the direct read (event-fed projection)** (option 4): rejected —
  this ADR's first alternative; staleness at intake is a spec violation.