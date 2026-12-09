# ADR-0015: service-ordering consumes product-ordering and service-catalog via REST reads with its own M2M identity; events are triggers, not data sources

- **Status:** Accepted
- **Date:** 2026-12-07
- **Deciders:** solution-architect (factory: add-service-ordering, HLD stage)
- **Change:** add-service-ordering
- **Extends:** ADR-0009 (which explicitly delegated this decision: "Change 6
  (orchestration) and change 5 (service-ordering) may reuse the same read
  pattern for their own system-initiated catalog reads; each is that change's
  decision, as ADR-0005 intended")

## Context

Decomposition (TMF641) needs three kinds of facts from delivered components:

1. **The current product order** — items, cited product specification
   versions, characteristics, sites (`place`), and whether the order is a
   revision (`orderRelationship` `relationshipType: "supplements"`). These
   live in `services/product-ordering` (TMF622 v5 read API; reads are
   auth-only per its D12).
2. **The decomposition rule evaluation** — the single `active` rule version of
   the cited product specification version, its condition, and the ordered
   per-site/per-item results with mapped characteristics. These live in
   `services/service-catalog` (TMF633), which delivers the deterministic
   read-style endpoint `POST /decompositionEvaluation` (auth-only) and the
   shared pure evaluator behind it (ADR-0007).
3. **Fulfillability** — whether each target service specification has a
   published fulfillment pattern (`fulfillable` flag), "so the ordering chain
   can flag it" — this change is that chain. Also service-catalog.

Two seams were left open:

1. **How a non-catalog component reads these facts.** ADR-0005 chose
   caller-token forwarding for human-initiated reads and explicitly delegated
   the machine-initiated case to ADR-0009, which chose dedicated per-component
   M2M identities (ADR-0003/0004 registry) for product-ordering →
   product-catalog. service-ordering's triggers are machine contexts: a hub
   event (no caller token at all) and a sync command from an operator or
   tooling client.
2. **Whether the trigger event carries the data or is only a trigger.**
   `ProductOrderCreateEvent` carries the accepted `ProductOrder` resource;
   the cancellation events carry the cancellation. Decomposition could run
   straight from the payload.

## Decision

1. **service-ordering reads product-ordering and service-catalog via
   synchronous REST with its own dedicated M2M identity** — the publisher
   client provisioned by the `Galaxy-dev-ComponentIdentities` registry (new
   `PUBLISHER_REGISTRY` entry `galaxy-dev-service-ordering-m2m`, ADR-0003/0004
   pattern). The ProductOrdering and ServiceCatalog stacks'
   `GALAXY_AUTH_AUDIENCE` each gain this client id — additive changes, the
   same pattern as the hub's audience fix (m-0076) and ADR-0009. Both targets'
   reads (and the evaluation endpoint) are auth-only, so no Cedar call is
   involved on either side. No local projection or event-fed cache of catalog
   or order data is kept; a short-TTL in-memory cache per execution
   environment is allowed for the immutable active service specifications
   (AGENTS.md §5).
2. **Rule evaluation goes through the delivered
   `POST /decompositionEvaluation` seam** — not by importing
   `galaxy_fulfillment_dsl` and reading rule rows, and not by re-implementing
   condition evaluation. The endpoint selects the single active rule version,
   evaluates the condition with the shared pure evaluator, and returns ordered
   results stamped with the rule version; its three outcomes
   (`MATCHED`, `NO_APPLICABLE_RULE`, `NO_ACTIVE_RULE`) map directly to the
   spec's decomposition failure reasons. Fulfillability is read from
   `GET /serviceSpecification/{id}`.
3. **Events are triggers, not data sources.** Both decomposition entries
   (hub event, sync command) resolve the trigger to a product order id and
   read the **current** order via REST before decomposing. The event's
   `correlationid`/`orderid` extensions are propagated; its payload is not
   used as the decomposition input.

## Consequences

- Two new bounded trust edges, service-ordering → product-ordering and
  service-ordering → service-catalog, each read-only, auth-only, and pinned to
  one dedicated client id; no caller (human or simulator) identity is folded
  into either target's audience.
- The ProductOrdering and ServiceCatalog stacks each gain one additive
  audience entry (no cycles: ComponentIdentities deploys before both).
- Decomposition latency includes 1 order GET + ≤ 1 evaluation POST per item +
  cached spec GETs (walking skeleton: ≤ 3 items, ≤ 20 targets); a dependency
  outage fails decomposition with TMF 503 and stores nothing — the spec's
  intended retryable behavior — while reads of existing service orders are
  unaffected.
- Stale-event risk is eliminated by construction: an event published before a
  cancellation or further revision cannot make decomposition act on outdated
  state, because the handler reads current state.
- The evaluation endpoint's determinism guarantees (same input → same output,
  ordered results) become service-ordering's determinism guarantees for free;
  the spec's "same order data decomposes identically" scenario holds without
  service-ordering reimplementing anything.
- Change 6 (orchestration) may reuse the same read pattern for its own
  system-initiated reads, as ADR-0005/0009 intended.

## Alternatives

- **Decompose from the event payload:** rejected — the sync entry has no
  payload (two data paths for one handler), and an event can be stale (order
  cancelled or further revised between publish and consume); reading current
  state is strictly more correct and barely slower.
- **Direct DSQL reads of `product_order` / rule tables:** rejected — schema
  coupling across component ownership; REST keeps each component's API the
  single contract (the ADR-0009 rationale, applied to both targets).
- **Import `galaxy_fulfillment_dsl` and evaluate rules locally:** rejected —
  requires reading the catalog's rule rows directly (same schema coupling) and
  duplicates the delivered, contract-tested evaluation seam; the endpoint
  already returns exactly the ordered, stamped results decomposition needs.
- **Forward the caller's token (ADR-0005 pattern):** rejected — the async
  trigger carries no caller token at all (the bus is the trust boundary), and
  the sync callers are machine/tooling identities that must not be folded into
  the catalog's or product-ordering's audience.
- **Event-fed local projection of rules/specs:** rejected —
  eventual-consistency window (an order accepted right after a rule
  activation would wrongly fail decomposition) and no need at showcase
  volumes.
