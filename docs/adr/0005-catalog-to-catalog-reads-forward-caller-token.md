# ADR-0005: service-catalog reads product-catalog synchronously, forwarding the caller's token

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** solution-architect (factory: add-service-catalog, HLD stage)
- **Change:** add-service-catalog

## Context

Decomposition-rule validation needs product-catalog facts: does product
specification version `ps-1` exist, what state is it in, which characteristics
does it declare, and which CFS/RFS service links (with roles) does it carry.
These checks run on rule save/activation, which are user-initiated mutations by
a `service-designer`. The product-catalog read API requires only a valid access
token whose audience is the PKCE web client or its own M2M client
(`GALAXY_AUTH_AUDIENCE`); it makes no Cedar call on reads.

A new service-to-service identity (service-catalog M2M calling product-catalog)
would require widening product-catalog's audience, a cross-stack change and a
new trust edge, for a read that is always performed on behalf of a human.

## Decision

service-catalog calls the **product-catalog REST read API** (fixed base URL from
stack configuration) **synchronously, forwarding the caller's bearer token**,
plus `X-Correlation-Id` and `traceparent`. No local projection or cache of
product specifications is kept; each rule save/activation performs the reads it
needs (at most two GETs). If product-catalog is unreachable or returns 5xx the
mutation fails closed with TMF 503; reads and all non-rule operations are
unaffected.

service-catalog does **not** get a service-to-service identity for this edge in
this change. Any future system-initiated call (for example an order-time rule
evaluation by service-ordering) is that change's decision.

## Consequences

- No change to product-catalog, its audience or its stack; no new trust edge.
- Product-catalog authorization stays the single source of truth (token valid ⇒ read).
- Rule save/activate latency includes 1–2 extra HTTP hops (target ≤ 250 ms each p95).
- The check is point-in-time: a product spec version retired after rule activation
  does not invalidate the rule. Ordering (change 4/5) must validate against current
  product state. Accepted and recorded as a risk.
- A caller token with only the M2M audience would be rejected if M2M callers ever
  mutate rules; acceptable because mutations are human-only today.

## Alternatives

- **Dedicated service-catalog M2M client calling product-catalog:** rejected; widens
  product-catalog's audience and adds a trust edge for no benefit.
- **Consume `ProductSpecificationStateChangeEvent` into a local projection:** rejected;
  adds a consumer queue/DLQ and eventual-consistency windows, and the event does not
  carry characteristics or links.
- **Skip validation, trust the caller:** rejected; violates the spec scenarios.
