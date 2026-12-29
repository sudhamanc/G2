# ADR-0035: Cross-catalog validation edges are synchronous forwarded-token reads, fail-closed, with the reverse endpoint resolved from an SSM parameter

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-archetype-registry, HLD stage)
- **Change:** `add-archetype-registry` (OM-ARC-01, OM-CAT-02, OM-LIF-01)
- **Applies to:** `services/product-catalog` (declaration validation, lifecycle
  and rollback revalidation, collection filter, new bounded client, IAM grant);
  `services/service-catalog` (extended product-catalog client, guards,
  resolution, SSM endpoint parameter); `infra/` (ServiceCatalog and
  ProductCatalog stack wiring only).

## Context

The specs require both catalogs to read each other synchronously:

- `product-catalog` MUST validate a product specification's archetype and
  modifier declaration against the registry at creation, on patch while
  `draft`/`test`, on transitions to `test`/`active` and on promotion rollback,
  rejecting invalid declarations (400/409) and failing closed with a 503 naming
  the registry when it cannot be reached.
- `service-catalog` MUST refuse archetype/modifier retirements and edits that
  would invalidate an active product specification declaration in any
  environment, and MUST serve resolution from a product specification version id,
  failing closed with a 503 naming product-catalog when it cannot be reached.

Constraints:

- The delivered edge `service-catalog → product-catalog` already exists:
  ADR-0005 — synchronous REST read, caller's bearer token forwarded with
  `X-Correlation-Id` and `traceparent`, bounded stdlib client with injectable
  transport, failures mapped to TMF 503, no cache.
- Catalog reads are authentication-only (any valid token, no Cedar call), and
  catalog mutations are human-initiated; there is no system-initiated caller in
  this change.
- `Galaxy-dev-ServiceCatalog` consumes `productCatalog.apiEndpoint` as a CDK
  prop, so the ProductCatalog stack is created first. Passing the service-catalog
  endpoint back into the ProductCatalog stack as a cross-stack prop would close
  a CloudFormation stack cycle.
- The ProductCatalog ContentSeed custom resource runs before the ServiceCatalog
  stack (and its seed) exists, so product-catalog seed declarations cannot be
  validated through the registry API at deploy time.
- DSQL (§8.4): snapshot isolation allows write skew; transactions are
  OCC-retried; there is no cross-cluster transaction between the two catalogs.
- ADR-0023 established runtime configuration through a fixed SSM parameter with a
  deterministic ARN-scoped `ssm:GetParameter` grant (no CDK parameter resource,
  no cross-stack reference).

## Decision

1. **Both edges are synchronous REST reads with the caller's forwarded bearer
   token** plus `X-Correlation-Id` and `traceparent`, no cache and no local
   projection in either catalog. `product-catalog` reads the registry (archetype
   by code and active modifier definitions — at most two bounded GETs);
   `service-catalog` reads active product specifications, filtered by
   `lifecycleStatus=active` and optionally by `archetype` (all environments,
   paged) through its existing client. No new M2M identity and no audience change
   are introduced for these human-initiated flows.
2. **The reverse edge resolves the service-catalog endpoint from a runtime SSM
   parameter.** The ServiceCatalog stack writes the non-secret fixed parameter
   `/galaxy/<env>/service-catalog/api-endpoint`; the product-catalog Lambda reads
   it via `ssm:GetParameter` (grant scoped to the deterministic parameter ARN,
   ADR-0023 style) on first use and caches it in the execution environment (the
   endpoint is fixed for a deployment). No CDK cross-stack prop is added, so no
   stack cycle is created and the deploy order
   `ProductCatalog → ServiceCatalog` is unchanged. A missing or unreachable
   parameter fails closed as 503 naming the registry.
3. **Bounded client discipline on both sides.** The new `ServiceCatalogClient`
   in product-catalog mirrors the delivered backend client: fixed base URL from
   configuration, canonical-UUID path ids, 1 s connect / 10 s total timeout
   (raised from 3 s on 2026-12-29: an idle peer needs over 3 s to answer first),
   response size cap, no redirects, no retries, header sanitisation, closed
   parsing and the token never logged. Any transport, timeout, 5xx, malformed or
   oversize response is mapped to a TMF-shaped 503 naming the unavailable
   catalog, storing/changing nothing and writing no audit record or event.
4. **Guard semantics.** Service-catalog applies a candidate edit or retirement in
   memory and re-evaluates every active product specification declaration it
   reads from product-catalog across all environments; any declaration that
   would become invalid rejects the operation with 409 naming the specification
   version. Resolution is read-only and reports retired archetypes and stale
   declarations as 409. Product-catalog rejects stale declarations on transition
   and promotion rollback with 409 naming the item (state unchanged, no event);
   promotion approval copies the declaration verbatim (no registry read).
   To narrow the cross-component write-skew window between a registry edit and a
   concurrent product-specification activation, both handlers re-read the peer
   and re-validate immediately before their OCC-retried write transaction; the
   residual sub-second race at showcase configuration volume is accepted and
   flagged for the threat model.
5. **Seed content never calls the peer API at deploy time.** `service-catalog`
   seeds the six published patterns (with matching dry-run rows and named
   PONR-flagged steps), the eight modifier definitions, the six archetypes and
   the construction variant idempotently, with no events. `product-catalog`
   seeds its seed product specifications' declarations directly from the same
   seed catalogue constants (shared code constants, not a runtime call) and
   backfills already-deployed seed rows by the idempotent seed/migration.
6. **Guard scope for patterns stays local.** The pattern retirement guard and the
   pattern reservation rule query `service-catalog`'s own tables (see
   ADR-0034); no cross-component read is needed for them.

## Consequences

- **Positive:** the delivered trust model is preserved — one authentication
  model (Cognito JWT), forwarded caller tokens, no new identities, audiences or
  secrets; catalog reads stay authentication-only and the Cedar actions on the
  mutating routes are the single authorization point.
- **Positive:** fail-closed behavior and "takes effect immediately" hold by
  construction because there is no cache or projection to invalidate; both
  catalogs rely on standard 400/404/409/503 responses predictable in contract
  tests.
- **Positive:** the SSM endpoint parameter avoids a CloudFormation stack cycle
  and keeps the existing deploy order; the parameter is non-secret and
  deterministic, with a single scoped IAM grant (cdk-nag clean).
- **Negative (accepted):** product-specification declaration mutations fail with
  503 while service-catalog is unavailable, and service-catalog edit/retire/
  resolution fail with 503 while product-catalog is unavailable. Read-only
  operations that need only local data remain available.
- **Negative (accepted):** guard reads page over the active product-specification
  collection; bounded by the client timeout and by showcase volume.
- **Negative (accepted):** promotions approved before this change can carry an
  active version with no declaration (VS-ADV-1 residual), covered by seed
  backfill; arbitrary pre-existing rows are not migrated.
- **Risk:** cross-component write skew — mitigated by re-reading the peer before
  the write transaction and re-validating inside the OCC retried transaction;
  residual race documented for the threat model.
- **Risk:** a missing SSM parameter or mis-scoped grant turns every declaration
  mutation into a 503 — asserted by the deploy smoke test (declaration create).

## Alternatives rejected

1. **A local projection fed by catalog events** — eventual consistency leaves a
   fail-open window against the fail-closed scenarios and adds consumer queues,
   DLQs and a re-read of outdated event payloads (event does not carry the full
   declaration/registry content).
2. **A TTL read cache in either catalog** — a stale validation window against the
   "takes effect immediately" requirement; the registry tables are tiny.
3. **A dedicated service-to-service M2M identity for product-catalog →
   service-catalog** — reads need only a valid token and no Cedar decision, and
   every call is on behalf of a human; a new identity would add a trust edge,
   audience change and secret for no benefit (same reasoning as ADR-0005).
4. **A CDK cross-stack prop passing the service-catalog endpoint into the
   ProductCatalog stack** — closes a CloudFormation cycle with the existing
   `GALAXY_PRODUCT_CATALOG_URL` prop.
5. **A CloudFormation dynamic reference to the SSM parameter in the
   product-catalog Lambda environment** — the parameter does not exist on the
   first deploy of the earlier stack; runtime resolution works on first deploy
   because validation is only invoked after both stacks exist.
6. **Seeding product-catalog declarations through the registry API** — the
   registry stack is deployed after product-catalog; seed content is inserted
   directly in final state in both catalogs anyway.
7. **Reversing the deploy order and resolving the product-catalog endpoint from
   SSM inside service-catalog** — moves the same problem to the other side and
   churns delivered configuration and tests for no gain.
8. **Making service-catalog own and store the declaration** — the declaration is
   a product-specification attribute owned by TMF620's component; splitting it
   across components would break ownership and the `archetype` collection filter.
