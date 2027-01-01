# ADR-0052: identity-access user-group commands are sync-only (deliberate §8.2 exception following ADR-0021, ADR-0029 and ADR-0034)

- **Status:** Accepted
- **Date:** 2026-12-30
- **Deciders:** solution-architect (factory: add-user-groups, HLD stage)
- **Change:** add-user-groups
- **Applies to:** the `userGroup`, `userGroupMember` and `userGroupAuthority`
  routes and the extended `user` search of the `identity-access` HTTP API
  (`contracts/openapi/identity-access.yaml`, `Galaxy-dev-IdentityAccess` stack).

## Context

AGENTS.md §8.2 defaults every inbound command API to a sync **and** async entry
sharing one idempotent handler. The delivered `identity-access` admin resources
(`role`, `userRole`, `user`, `customerAssignment`, `programAssignment`) are
sync REST only: one router Lambda over the shared `tmf_handler`, Powertools
idempotency with a required `Idempotency-Key`, no SQS command queue, no consumer
Lambda, no DLQ, and the capability emits **no events** (it has no AsyncAPI
contract; security-relevant outcomes are `auditEntry` rows).

This change adds user groups:
`userGroup` (create, rename, delete, set admins/members/covered customers),
`userGroupMember` (add/remove a member) and `userGroupAuthority` (read-only
authority probe), plus a search filter on `GET /user`. All of it is
human-driven, interactive Studio configuration (a platform admin or a group
admin saving a form), low volume, and needs immediate 201/200/204 or
400/403/409 feedback with the TMF reason and the correlation id — the spec
scenarios assert those interactive outcomes directly.

Accepted precedents for the §8.2 deviation, all recorded as Accepted:

- ADR-0021 decision 6 (reference-data maintenance sync-only; seam preserved);
- ADR-0029 (document and note commands sync-only);
- ADR-0034 decision 4 (archetype/modifier registry sync-only, identical to
  ADR-0021).

The proposal (Assumptions) states that the group commands are synchronous REST
only and that this HLD records the deviation.

## Decision

- **All user-group commands ship sync-only** (REST under TMF630 conventions,
  base path `/tmf-api/identityAccessManagement/v1`) — `POST/PATCH/DELETE
  /userGroup`, `POST /userGroupMember`, `DELETE /userGroupMember/{id}`. No SQS
  command queue, no DLQ, no consumer Lambda, no EventBridge rule or AsyncAPI
  channel is added for them in this change. `GET /userGroup`,
  `GET /userGroup/{id}`, `GET /userGroupAuthority` and `GET /user?search=` are
  reads.
- **The §8.2 invariants that matter are kept in full:** an `Idempotency-Key` is
  required on every command; a repeat with the same key returns the original
  status and body and performs no second write; one idempotent domain handler
  per command behind the delivered `tmf_handler`; the TMF `Error` model for
  every failure; authorization by the policy service, fail closed, before any
  work; every change audited in the same DSQL transaction, refused
  administration recorded as `denied`; `X-Correlation-Id` on every request and
  response.
- **The seam for a future async entry is preserved:** the handlers stay thin
  (parse → authorize → call the domain service → map the result) and the domain
  functions write the change and its audit row in one transaction. If a future
  change gets an async producer (for example a bulk directory sync), it adds a
  queue in front of the same domain handlers; the sync-only choice defers the
  §8.2 default, it does not foreclose it.
- **No events are produced or consumed.** Group changes are auditor-visible
  only; other components learn about a coverage change at decision time on
  their next request through the shared directory resolution, so nothing needs
  an event, a projection or an outbox row.

## Consequences

- **Positive:** zero new infrastructure — no queue, DLQ, consumer, ESM, event
  rule or secret; the idle footprint and deploy surface stay exactly as
  delivered (idle cost ≈ $0, AGENTS.md §7).
- **Positive:** interactive latency and error semantics the Studio screen
  needs — immediate 400/403/409/503 with reason and correlation id, the client
  rendering them and preserving the form.
- **Positive:** consistent with the delivered `identity-access` posture (no
  queue, no events, router Lambda + `tmf_handler`), so the contract, handlers,
  tests and Cedar wiring share the existing shape.
- **Negative (accepted):** a deliberate, documented inconsistency with the §8.2
  default and with components that do have command queues. Recorded here so
  reviewers do not "fix" it; the rationale is that no async producer or consumer
  exists or is specified for group administration, and every requirement is
  interactive.
- **Negative (accepted):** if a bulk or system-driven group mutation
  requirement ever lands, the queue must be added then — additive, no rework of
  the domain handlers.

## Alternatives rejected

- **Add an SQS command queue + DLQ + consumer for parity with §8.2:** no async
  producer or consumer requirement exists; it would add an idle-billed-shaped
  surface (queue, DLQ, consumer Lambda, IAM, error-path tests) and a second
  unauthorized path to validate for traffic that is by definition an interactive
  admin form. Rejected.
- **Async-only entry:** contradicts the spec scenarios (201 with a `Location`
  header, immediate 400/409/403 with the reason shown in the form) and the
  Studio save flow. Rejected.
- **Emit group-change events on the existing EventBridge bus:** `identity-access`
  emits no events and has no outbox; no consumer exists; coverage is resolved at
  decision time and must not depend on event delivery. Adding an AsyncAPI
  contract, outbox table and sweeper for no consumer would enlarge the change
  and introduce an asynchronous path where the spec requires next-request
  effect. Rejected.
- **Reuse another component's command queue (for example party-account's):**
  crosses the component ownership boundary (AGENTS.md §2.1, §8.4 "never read or
  write another component's tables/queues") and gains nothing. Rejected.
