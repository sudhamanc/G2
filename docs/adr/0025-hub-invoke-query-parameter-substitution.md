# ADR-0025: The integration-hub invoke seam gains query-parameter substitution so filtered collection reads are expressible

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-installed-base-read-and-adopt, HLD stage)
- **Change:** add-installed-base-read-and-adopt

> **Note on numbering:** written while ten parallel factory changes share this
> checkout; 0024 was already taken by another change on the day of writing.
> The factory should renumber if 0025 collides at commit time.

## Context

OM-INV-03 requires inventory-sync to serve **installed-base reads**: TMF637/
638/639 collections over the assigned source of truth, *filterable by customer,
site, product-specification reference and state*, with `offset`/`limit` paging
and totals headers consistent with the query, and the local projection never
substituted for a live read. AGENTS.md §2.3 requires every outbound call to an
external system to go through the integration hub (registry, SSRF guard,
mappings, simulator→live swap with no deploy), so the reads must ride the hub's
`POST /invoke` seam.

The delivered seam (ADR-0016, extended by ADR-0018) builds the target URL as
`baseUrl + operation.path` with only **path-parameter** substitution: each
`{name}` in the path resolves from the request payload via
`operation.pathParams`, is URL-encoded and substituted before the SSRF guard.
There is **no query-parameter mechanism**: the request mapping transforms the
body only (a GET has no meaningful body), and the registry operation declares a
single static `path`. Consequently the delivered hub **cannot express a
filtered, paginated collection read** — the exact shape a TMF-conformant
TMF637/638/639 source of truth serves (TMF630 collection conventions:
attribute filters, `fields=`, `offset`/`limit`, totals headers).

Alternatives that keep the hub untouched were examined and rejected:

- **Direct reads from inventory-sync to the source of truth** — violates
  AGENTS.md §2.3 and destroys the showcase's core claim (flip a registry entry
  from simulator to live URL with no deploy); would need its own deviation ADR
  and human approval.
- **Encode filters in the operation path via `pathParams`** — `pathParams`
  requires *every* declared placeholder to resolve (missing value → non-
  retryable `missing-path-param`, no request sent), but the spec's filters are
  optional and combinable (customer-only, site-only, customer+site, …); and
  `quote(value, safe="")` cannot carry `?`/`&` syntax. Fabricated non-TMF
  endpoint shapes would also not exist on a live TMF-conformant system.
- **Fetch unfiltered collections and filter locally** — paging is itself
  inexpressible (no way to pass `offset`/`limit`), `X-Total-Count` "consistent
  with the query" cannot be produced, and it reads the customer's whole
  inventory per filtered request. It also nudges toward projection-served
  reads, which the spec forbids.

The precedent is explicit: ADR-0018 extended the same seam with `pathParams`
so a read-by-id operation is expressible, via an **additive** integration-hub
spec delta (resolved on change add-intake-routing-and-agreement, board hld-1).
This ADR is the sibling decision for collection reads.

## Decision

1. **Extend the hub's invoke seam with query-parameter substitution.** An
   operation may declare `queryParams: { "<queryParamName>":
   "<payloadFieldName>" }`. At invoke time, after the registry/operation
   lookup and **before** the SSRF guard, the hub builds the query string from
   the request payload: for each declared entry, if
   `payload[queryParams[name]]` is present and non-empty, the pair
   `name=urlEncode(value)` is appended; absent or empty fields are **omitted**
   (all query parameters are optional, so one operation serves filtered,
   partially filtered and unfiltered reads). The SSRF guard then validates the
   fully-built URL (host unchanged, registered-host pinning preserved).
2. **Save-time validation mirrors `pathParams`:** a registry save declaring a
   `queryParams` entry whose value is not a non-empty payload field name is
   rejected with a TMF-shaped 400 and no entry created.
3. **No new failure mode for missing values.** Unlike `pathParams` (a path
   segment cannot be empty), an absent query field simply omits the parameter —
   there is no `missing-query-param` error.
4. **Backward compatible:** operations without `queryParams` keep the verbatim
   `baseUrl + path` behaviour; the invoke wire shape, auth, idempotency,
   rate limiting, mappings and the `hub_caller` gate are unchanged.
5. **Delivered as an additive integration-hub spec delta** in
   `openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/specs/integration-hub/
   spec.md` (one ADDED requirement, six scenarios), with the proposal's
   capability list updated by the product-analyst (raised on the board).

## Consequences

- **Positive:** installed-base filtered collection reads (customer, site,
  product-specification reference, state, `offset`/`limit`) become declarable
  per registered source of truth — the same operation shape works against the
  inventory simulator and any live TMF-conformant system with no platform
  change; the "never projection-served" rule is enforceable because the filter
  and totals are computed by the source of truth itself.
- **Positive:** the seam gains the read vocabulary (read-by-id via ADR-0018 +
  filtered collection via this ADR) that future read integrations (inventory
  agents, PM views over live systems) will need.
- **Negative:** one more seam capability to implement, test and contract-lint
  (additive hub delta; registry save validation; invoke pipeline step 4c).
- **Negative:** query values are caller-controlled but confined to the query
  string of the registered host's URL — the SSRF guard on the final URL and
  per-parameter URL encoding keep injection surface unchanged from ADR-0018.
- **Risk accepted:** a maliciously long filter value could produce a long URL;
  bounded by the same input-validation limits as path parameters (LLD sets the
  per-value length cap).

## Alternatives considered

- **Direct TMF637/638/639 reads from inventory-sync (no hub)** — rejected:
  violates AGENTS.md §2.3; bypasses registry auth, SSRF guard, rate limiting
  and the simulator→live swap; would require a deviation ADR + human approval.
- **`pathParams`-encoded filters** — rejected: all-or-nothing placeholders
  cannot express optional/combinable filters; encoding forbids query syntax;
  fabricates non-TMF endpoints a live system will not serve.
- **Fetch-and-filter locally** — rejected: paging inexpressible; totals cannot
  be consistent with the query; reads the whole estate per request; drifts
  toward projection-served reads (forbidden).
- **A new connector type per inventory system** — rejected: the gap is in the
  seam's URL construction, not the transport; a connector type would duplicate
  registry/SSRF/mapping machinery for one URL-shape feature.