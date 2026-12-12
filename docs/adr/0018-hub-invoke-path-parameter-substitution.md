# ADR-0018: The integration-hub invoke seam gains path-parameter substitution so a read-by-id operation is expressible

- **Status:** Accepted
- **Date:** 2026-12-12
- **Deciders:** solution-architect (factory: add-intake-routing-and-agreement, HLD stage)
- **Change:** add-intake-routing-and-agreement

## Context

The agreement path (OM-INT-02/09) requires product-ordering to read a TMF651
Agreement **by id** at intake: `GET /tmf-api/agreementManagement/v5/agreement/{id}`.
The proposal commits that this read is "reached through the delivered
integration-hub registry/connector mechanism (a registered system, repointable
from simulator to live URL with no deploy); no new connector type."

The delivered hub's invoke seam (`POST /invoke`, ADR-0016) builds the target URL
as `baseUrl + operation.path` **verbatim** (`services/integration-hub/src/
integration_hub/invoke.py`: `target_url = base_url.rstrip("/") +
str(operation.get("path", ""))`). Only the **poll** status path substitutes
`{id}` (`poll.py`: `status_path.replace("{id}", request.externalRef)`). The
`InvokeRequest` wire shape is fixed by ADR-0016 as
`{systemId, operation, payload, idempotencyKey, correlationId, callbackId?}` —
there is no path-parameter field, and the request mapping transforms the body
only (a GET has no body), so the mapping cannot affect the URL either.

Consequently the delivered hub **cannot express a read-by-id operation**.
`billing-bridge` worked around this for its vendor API by posting the id in the
body to a fixed path (design D5 there) — but a live TMF651 system is a REST
resource that will not accept that. The agreement read therefore needs a way to
substitute a path parameter on invoke.

## Decision

1. **Extend the hub's invoke seam with path-parameter substitution.** An
   operation may declare `pathParams: { "<pathParamName>": "<payloadFieldName>" }`.
   At invoke time, after the registry/operation lookup and **before** the SSRF
   guard, the hub resolves each `{name}` in `operation.path` to
   `payload[pathParams[name]]`, stringifies and URL-encodes it, and substitutes
   it. The SSRF guard then validates the fully-substituted URL (host unchanged,
   so the guard semantics are preserved).
2. **The `InvokeRequest` wire shape (ADR-0016) is unchanged.** Path parameters
   resolve from the `payload` that is already in the request — no new field on
   the seam. ADR-0016 stands.
3. **Save-time validation:** an operation whose `path` contains a `{name}` with
   no matching `pathParams` entry, or whose `pathParams` value is not a
   non-empty string field name, is rejected `400` at registry save. At runtime a
   missing/empty payload field yields a `failed` (non-retryable) invoke result.
4. **Backward compatible:** an operation with no `pathParams` behaves exactly as
   today. The change is additive to the delivered hub.
5. **Optionally**, the registry `SystemKind` enum gains `agreement` so the
   agreement system is a first-class, filterable kind (product-ordering resolves
   the system by a configured id, so the kind is not load-bearing for this
   change; adding it is recommended for semantic correctness and future
   `?kind=agreement` filtering).

## Consequences

- The agreement read is expressible through the hub with the existing `rest-sync`
  transport — **no new connector type** (the proposal's constraint is honoured).
- The agreement system inherits the delivered hub's SSRF guard, rate limiting,
  registry-secret management, audit trail and simulator→live repointability.
- **Scope impact:** this is an additive change to the delivered integration-hub
  (operation model + invoke pipeline + contract), so the change needs an
  **integration-hub spec delta** that the proposal does not currently list. This
  is flagged to product-analyst (board m-1300) and raised as an open question in
  design.md — the analyst must add the delta or the factory arbitrates.
- The seam remains a single, well-understood path; the substitution is a pure
  string operation on data, testable in isolation.

## Alternatives

- **product-ordering reads the agreement system directly (bypassing the hub),
  with the URL/credential sourced from the registry:** rejected — it contradicts
  the proposal's explicit "reached through the delivered integration-hub
  registry/connector mechanism", and it loses the SSRF guard, rate limiting,
  registry-secret management and audit for the agreement read, duplicating
  connector logic inside product-ordering. Every other external system
  (billing-bridge, inventory-sync) goes through the hub; this would be the first
  exception.
- **Model the read as a collection query (`GET /agreement` + client-side filter):**
  rejected — the hub does not build query strings from the payload, and
  fetching a paginated collection to find one agreement is wasteful and
  non-conformant for a live TMF651 system.
- **Add a path-parameter field to `InvokeRequest`:** rejected — it changes the
  ADR-0016 seam wire shape (a delivered, consumer-side-fixed contract) for no
  benefit, since the payload already carries the id.
- **A new connector transport for "REST read-by-id":** rejected — the proposal
  forbids a new connector type, and it is unnecessary: path substitution is a
  registry/operation-model concern, not a transport.