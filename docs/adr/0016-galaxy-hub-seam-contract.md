# ADR-0016: The GALAXY_HUB_SEAM contract is fixed by the delivered consumer-side adapter

- **Status:** Accepted
- **Date:** 2026-12-07
- **Deciders:** solution-architect (factory: add-integration-hub, HLD stage)
- **Change:** add-integration-hub
- **Applies to:** `services/integration-hub` now; sets the seam every future
  caller (orchestration change 6, billing-bridge, project-management) codes
  against

## Context

The integration hub (change 7) is the single outbound/inbound edge between
Galaxy and every external system (AGENTS.md §2.3). Its consumer-side contract
is **already coded and deployed**: `add-inventory-sync` ships
`services/inventory-sync/src/inventory_sync/hub_adapter.py` — deliberately the
only code that touches the hub — implementing:

- a `HubSeam` protocol with `invoke(system_id, operation, payload,
  idempotency_key, correlation_id) -> ConnectorResult` and
  `poll_status(system_id, operation, external_ref, correlation_id) ->
  PollResult`;
- `HttpHubSeam`, which posts `{systemId, operation, payload, idempotencyKey,
  correlationId}` to `{GALAXY_HUB_URL}/invoke` and
  `{systemId, operation, externalRef, correlationId}` to
  `{GALAXY_HUB_URL}/poll` with an M2M bearer, mapping any `HTTPError` to
  `failed(retryable: true)` and reading `status` / `externalRef` / `data` /
  `error{retryable, code, message}` (invoke) and `status` / `data` /
  `confirmedAt` (poll) from the response;
- a signed callback receiver at `POST /callbacks/inventory-sync` verifying
  `X-Galaxy-Signature` = HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"`
  with the receiver secret `galaxy/dev/inventory-sync/callback-hmac`
  (5-minute replay window, constant-time comparison), expecting the delivery
  payload `{externalRef, confirmationId, result}`;
- the seam toggle `GALAXY_HUB_SEAM` = `stub` | `http`, where `stub` is a
  test-scoped in-process stand-in that is never deployed.

Board red-flag **m-0345** records the consequence: the deployed
`Galaxy-dev-InventorySync` stack runs with `GALAXY_HUB_SEAM='stub'`, so the
component accepts instructions but cannot dispatch until change 7 delivers the
hub. Orchestration (change 6) will consume the same seam from Lambda Durable
Functions executions, where completion happens by completing a durable
callback rather than an HTTP POST.

The question is what contract change 7's hub must satisfy, and whether the
hub may shape its API differently.

## Decision

**The hub satisfies the seam exactly as the delivered adapter defines it; the
adapter is the fixed consumer-side contract, not a draft to be renegotiated.**

1. **Seam semantics.** `GALAXY_HUB_SEAM` is the only toggle. `stub` means an
   in-process, test-scoped implementation that plays the hub role against a
   simulator/stub target; it lives under `tests/`, is never bundled or
   deployed, and is retired when the hub lands. `http` means the real hub's
   REST API at the fixed `GALAXY_HUB_URL` (stack config — no caller-supplied
   URL is ever fetched).
2. **Invoke.** `POST {GALAXY_HUB_URL}/invoke` with
   `{systemId, operation, payload, idempotencyKey, correlationId, callbackId?}`
   (M2M bearer) returns `200` with
   `{status: "completed"|"accepted"|"failed", externalRef?, data?,
   error?: {retryable, code, message}}` for **every business outcome** —
   `failed` is a normal result, never an HTTP error (the seam classifies any
   `HTTPError` as retryable, so a permanent failure must not surface as one).
   Non-200 is reserved for transport-level faults (401/403 auth, 400 schema).
   The hub applies the registry entry's timeout, rate limit and SSRF guard and
   forwards the caller's idempotency key to the target.
3. **Poll.** `POST {GALAXY_HUB_URL}/poll` with
   `{systemId, operation, externalRef, correlationId}` returns `200` with
   `{status: "confirmed"|"pending"|"failed", data?, confirmedAt?}`.
4. **Completion delivery (http-mode callers).** The hub delivers the
   completion of an `accepted` result as a signed `POST` to the caller's
   registered callback URL (e.g. `POST /callbacks/inventory-sync`) with
   `{externalRef, confirmationId, result}`, `X-Galaxy-Signature` =
   HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"` and the receiver
   secret `galaxy/dev/<caller>/callback-hmac`; 5-minute replay window;
   redelivery is a no-op on the caller's guarded transition.
5. **Durable callers (additive extension).** The optional `callbackId` field
   on invoke is the seam extension for Lambda Durable Functions callers
   (change 6): when present, the hub records the correlation
   (`systemId#externalRef` → `callbackId`) before returning the invoke
   response and completes the durable wait with `{kind: "result", ...}`
   instead of an HTTP delivery. The field is absent for http-mode callers, so
   the delivered adapter is unaffected.
6. **Inbound receiver.** External systems complete work by posting to the
   hub's per-system callback endpoint (`POST /callbacks/{systemId}` shape),
   signed with the registry entry's callback secret in the hub-managed
   namespace `galaxy/dev/integration-hub/registry/<systemId>/callback-hmac`
   (or an OAuth bearer per entry config). The two secret namespaces are
   distinct: the registry secret authenticates the **system → hub** leg; the
   receiver secret authenticates the **hub → caller** leg.

## Consequences

### Positive

- **m-0345 resolves by delivery, not rework:** the deployed inventory-sync
  adapter works against the hub unchanged once the seam flips to `http`
  (change 7 migration plan step 4); no consumer code changes.
- **One stable contract for every future caller:** orchestration,
  billing-bridge and project-management code against the same
  invoke/poll/completion shapes; the `callbackId` extension covers durable
  callers without breaking http-mode ones.
- **The seam stays testable:** the stub/http toggle keeps components
  independently deliverable and testable before the hub exists (the
  inventory-sync pattern), and the hub itself can be tested against the stub
  target (design D15).

### Negative / trade-offs

- The hub's API shape is constrained by an already-deployed consumer: the
  wire fields, the 200-for-every-business-outcome rule and the HMAC canonical
  string are fixed. Accepted — renegotiating them would cost rework of
  delivered code and delay the m-0345 resolution for no gain.
- The optional `callbackId` makes the invoke request slightly asymmetric
  (durable vs http callers). Accepted — it is additive, documented in the
  contract, and the alternative (a separate durable-completion endpoint)
  would split the seam in two.
- The hub must know each caller's completion mode and callback URL
  (`hub_caller` registry, CDK-seeded) rather than receiving a URL per
  request. Accepted — it keeps caller-supplied URLs out of the request path
  (no SSRF/redirect surface) and the registry is audited configuration.

## Alternatives considered

- **Renegotiate the wire shape** (e.g. TMF630-style resources for invoke,
  HTTP status codes for business outcomes). Rejected: the seam is deployed
  code; a different shape forces rework of inventory-sync and breaks the
  m-0345 resolution; HTTP-status-encoded business outcomes would make the
  seam retry permanent failures forever.
- **Callback URL in the invoke request.** Rejected: the delivered adapter
  does not send one; accepting caller-supplied URLs would add an SSRF/redirect
  surface the hub_caller registry avoids.
- **A separate durable-completion API for change 6** instead of the optional
  `callbackId` field. Rejected: it would fragment the seam into two
  contracts; the field is additive and keeps one invoke path.
- **Keep the stub deployed** (bundle it, flip nothing). Rejected: the stub is
  test-scoped by design (it holds both callback secrets and plays the hub
  role in-process); a deployed stub would be a second, drifting implementation
  of the hub's behavior.
