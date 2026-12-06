# ADR-0009: product-ordering consumes product-catalog via REST reads with its own M2M identity, and registers order references directly

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** solution-architect (factory: add-product-ordering, HLD stage)
- **Change:** add-product-ordering

## Context

Order acceptance (TMF622) must validate every order item against the product
catalog: the referenced product specification version must exist and be
`active`, and item characteristics must satisfy the version's typed
constraints (add-product-ordering spec delta). The facts live in
`services/product-catalog` (TMF620 v5 read API; reads are auth-only per its
D8). Two seams were left open for this change:

1. **How a non-catalog component reads catalog facts.** ADR-0005 chose
   caller-token forwarding for service-catalog's reads, because those reads
   always run on behalf of a human (`service-designer`). It explicitly
   delegated the machine-initiated case: "Any future system-initiated call
   (for example an order-time rule evaluation by service-ordering) is that
   change's decision." Order intake is exactly that case — the caller is the
   CPQ simulator's machine credential, which must **not** be folded into
   product-catalog's audience (it is an external-system identity, and change 7
   will register CPQ as an external system with its own credential shape).
2. **How order references are registered for the catalog's delete guard.**
   add-product-catalog D6 created `product_spec_usage` (spec id + consumer
   component + external ref) and named product-ordering as its writer,
   leaving the mechanism open ("internal API or event consumer — is its design
   choice; the table is the fixed seam").

## Decision

1. **product-ordering reads the product-catalog REST API synchronously with
   its own dedicated M2M identity** — the publisher client provisioned by the
   `Galaxy-dev-ComponentIdentities` registry (ADR-0003/0004 pattern, new
   `PUBLISHER_REGISTRY` entry). product-ordering's `GALAXY_AUTH_AUDIENCE`
   (ProductCatalog stack config) gains this client id — an additive change,
   the same pattern as the hub's audience fix (m-0076). Catalog reads are
   auth-only, so no Cedar call is involved on either side. No local projection
   or event-fed cache of catalog data is kept (the proposal states this change
   consumes no events); a short-TTL in-memory cache per execution environment
   is allowed (AGENTS.md §5 — active versions are immutable in place).
2. **Order references are registered by a direct insert into
   `product_spec_usage` inside the acceptance DSQL transaction**
   (`consumer_component = 'product-ordering'`, `external_ref` = order id).
   Same cluster ⇒ atomic with the order write: there is no window where an
   order exists but its referenced versions are unregistered. product-ordering
   writes only through the documented seam columns and never reads or deletes
   the table; product-catalog remains its owner and the only reader (delete
   guard).

## Consequences

- A new trust edge product-ordering → product-catalog, bounded by a
  read-only, auth-only API and a dedicated client id; the CPQ simulator's
  identity is never folded into the catalog's audience.
- The ProductCatalog stack gains one additive audience entry (no cycle:
  ComponentIdentities deploys before both).
- Acceptance latency includes 1–3 catalog GETs (walking skeleton: ≤ 3
  distinct versions per order), mitigated by the in-memory cache; a catalog
  outage fails intake with TMF 503 and stores nothing — the spec's intended
  behavior, and reads of existing orders are unaffected.
- The delete guard becomes effective for real orders (no seeded rows needed in
  integration tests beyond the change-1 ones); the cross-component write is a
  documented ownership exception with a parity test pinning the write shape.
- Change 6 (orchestration) and change 5 (service-ordering) may reuse the same
  read pattern for their own system-initiated catalog reads; each is that
  change's decision, as ADR-0005 intended.

## Alternatives

- **Forward the CPQ caller's token (ADR-0005 pattern):** rejected — the CPQ
  simulator's client is an external-system identity; folding it into the
  catalog's audience couples the catalog to a simulator and pre-empts change
  7's registry model.
- **Direct DSQL reads of `product_specification`:** rejected — schema coupling
  across component ownership; REST keeps the catalog's API the single
  contract.
- **Event-fed local projection of active versions:** rejected —
  eventual-consistency window (an order arriving right after activation would
  wrongly fail validation) and the proposal states this change consumes no
  events.
- **Internal registration endpoint on product-catalog for usage rows:**
  rejected — an extra endpoint, Cedar action, trust edge and synchronous hop
  for a write that must be atomic with acceptance; the direct insert in the
  same transaction is strictly simpler and atomic.