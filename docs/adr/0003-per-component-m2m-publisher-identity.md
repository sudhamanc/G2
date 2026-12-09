# ADR-0003: Each publishing component gets a dedicated M2M client bound to its source component

- **Status:** Accepted — **amended by ADR-0004** (the *provisioning location*
  clause below is superseded: the clients are provisioned by a dedicated
  `Galaxy-dev-ComponentIdentities` stack, not by each component's own stack;
  the dedicated-client-per-component model, the Cedar binding and the
  Secrets-Manager-only secret are unchanged)
- **Date:** 2026-12-05
- **Deciders:** solution-architect (factory: add-product-catalog)
- **Change:** add-product-catalog

## Context

ADR-0001 makes the hub-boundary publish endpoint
(`POST /tmf-api/event/v4/publish`) the **only** write path to the
`galaxy-events` bus, authenticated with M2M client-credentials tokens. The
`add-event-hub` design decision D10 (threat-model TM-01) binds each publishing
M2M client to the component it may publish as: a Cedar policy pins the client
to `context.sourceComponent == "<component>"`, and publishing under any other
`source` fails closed with a TMF 403. The delivered client `galaxy-dev-m2m`
is bound to `demo` (the event-hub demo publisher).

The first real publishing component — `product-catalog`, publishing
`galaxy.product-catalog.ProductSpecificationStateChangeEvent` as
`urn:galaxy:product-catalog` — must now obtain a publish identity. The open
question is whether to reuse the existing platform M2M client with an
additional Cedar binding, or to provision a dedicated confidential M2M client
per publishing component.

## Decision

**Each publishing component gets its own confidential M2M client**, provisioned
by the component's own CDK stack:

- the Cognito client is created by a custom-resource Lambda in the publishing
  component's stack (the identity stack's M2M-provisioner pattern);
- its secret is written **straight to Secrets Manager** and never enters
  CloudFormation state, outputs or logs (the delivered identity pattern);
- an **additive Cedar policy** in the existing policy store pins that client to
  exactly one source component
  (`permit(principal == Client::<id>, action == GalaxyIdentity::Action::"publishEvent", resource) when { context.sourceComponent == "<component>" };`);
- the component's Lambda fetches the token at run time (client credentials,
  secret read from Secrets Manager) and publishes through `HubPublisher`
  (py-common), exactly as the demo publisher does.

The shared `galaxy-dev-m2m` client stays bound to `demo` only.

## Consequences

### Positive

- **Blast-radius isolation:** a leaked component secret can publish as that
  one component only — it can never impersonate another component's events
  (D10 / TM-01 isolation holds per component, not per platform).
- **Per-component revocation:** retiring a component's publish path is
  disabling one client + one policy, with no effect on any other publisher.
- **Auditable bindings:** each `sourceComponent` binding names exactly one
  client; the hub's per-client binding proof (add-event-hub deploy report)
  extends naturally.
- **Scales to every future publisher** (product-ordering, orchestration,
  inventory-sync, …) with the same pattern — no shared mutable binding list.

### Negative / trade-offs

- One Cognito client + one Secrets Manager secret per publishing component.
  Cognito clients are free; each secret is ~$0.40/month — the same accepted
  category as the delivered identity secrets (M2M secret, seeded user
  passwords). No hourly-charged service is introduced (AGENTS.md §7).
- Each publishing stack carries M2M-provisioning boilerplate. Mitigated by
  reusing the identity stack's custom-resource pattern; a shared construct is
  a candidate when the second publisher lands.

## Alternatives considered

- **Reuse `galaxy-dev-m2m` with additional bindings** (one client bound to
  `demo`, `product-catalog`, …). Rejected: one secret could then publish as
  any component, revocation is all-or-nothing, and the binding list becomes
  shared mutable security configuration — weakening exactly the isolation
  D10/TM-01 exists to provide.
- **Component Lambdas call `PutEvents` directly with an IAM role, bypassing
  the hub boundary.** Rejected: violates ADR-0001 — the hub boundary is the
  single validation and rejection point for the platform envelope; bypassing
  it would let malformed events reach listeners.
- **A second auth scheme on the publish endpoint (IAM/SigV4) for Lambdas.**
  Rejected: the hub boundary is M2M/OAuth by design (D10); a second scheme
  complicates the authorize-before-validate order and the threat model for no
  gain at showcase scale.