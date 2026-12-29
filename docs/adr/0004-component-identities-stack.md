# ADR-0004: Component M2M publisher identities are provisioned by a dedicated ComponentIdentities stack (amends ADR-0003)

- **Status:** Accepted
- **Date:** 2026-12-05
- **Deciders:** solution-architect (factory: add-product-catalog, design-fix stage)
- **Change:** add-product-catalog
- **Amends:** ADR-0003 (provisioning-location clause only)
- **Trigger:** deploy blocker m-0076 / `openspec/changes/archive/2026-12-06-add-product-catalog/factory/deploy-report.md` §5

## Context

ADR-0003 decided that **each publishing component gets its own confidential
M2M client**, bound by a Cedar policy to exactly one `sourceComponent`, with
the secret only in Secrets Manager. The first implementation (add-product-catalog)
provisioned the product-catalog client — `galaxy-dev-product-catalog-m2m` —
inside the component's own stack (`Galaxy-dev-ProductCatalog`, custom resource
`Custom::GalaxyProductCatalogM2MClient`).

The deploy stage then hit a genuine architectural blocker (m-0076):

- The hub API's `GALAXY_AUTH_AUDIENCE` (`infra/lib/event-hub-stack.ts`) is
  `webClientClientId,identityM2mClientId`. The hub's `tmf_handler` validates the
  caller token's `aud`/`client_id` against that list **before** the Cedar
  `publishEvent` binding is evaluated.
- The dedicated product-catalog M2M client is **not** in that list, so the
  catalog's publish call fails closed with `401 InvalidAudience` — the event leg
  and the TM-02 real-Cedar proof cannot be demonstrated.
- Fixing it requires adding the catalog client id to the **hub's** audience, but
  the hub audience lives in the `EventHub` stack while the client id is produced
  by a custom resource in the `ProductCatalog` stack — and `ProductCatalog`
  already depends on `EventHub` for `hubPublishUrl` (`infra/bin/galaxy.ts`).
  That is a **circular stack dependency** CDK/CloudFormation cannot resolve.

The identity M2M client avoids this only because it is provisioned in
`IdentityStack`, which `EventHub` depends on and which does not depend on
`EventHub`. The dedicated per-component client broke that ordering: a component
stack cannot be a dependency of the hub it publishes to.

The open question is **where the per-component M2M publisher identities are
provisioned** so that (1) the hub can reference their ids without a cycle, and
(2) the dedicated-client security model of ADR-0003 is preserved and scales to
the future publishing components (product-ordering, service-ordering,
orchestration, inventory-sync, …).

## Decision

**Provision the component M2M publisher identities in a dedicated
`Galaxy-dev-ComponentIdentities` stack, deployed after `Identity` and before
`EventHub`.** This amends ADR-0003's "the component's own stack provisions it"
clause; the dedicated-client-per-component model, the Cedar `sourceComponent`
binding and the Secrets-Manager-only secret are **unchanged**.

### Stack topology and deploy order

```text
Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog
                                    │               ▲            │
                                    └── client ids ──┘            │
                                    └──── product-catalog client id ──┘
```

- **`Galaxy-dev-ComponentIdentities`** (new) is a **publisher-identity
  registry**. It holds a registry of publishing components — initially one
  entry, `{ component: "product-catalog", clientName:
  "galaxy-dev-product-catalog-m2m", secretName:
  "galaxy/dev/product-catalog/m2m-client-secret" }` — and for each entry it
  provisions, reusing the delivered `infra/lambda/m2m-provisioner` asset
  (get-or-create by client name):
  - the confidential Cognito M2M client, and
  - its secret written **straight to Secrets Manager** (never in CloudFormation
    state),
  and it exposes a `component → client id` map (plus the comma-joined id list
  for the hub audience). It depends only on `Identity` (user pool id/arn).
- **`EventHub`** gains a `componentM2mClientIds` input and assembles
  `GALAXY_AUTH_AUDIENCE = webClientClientId,identityM2mClientId,<component ids>`.
  Its Cedar `publishEvent` action and the D10 per-client binding logic are
  unchanged.
- **`ProductCatalog`** consumes its own client id from `ComponentIdentities`
  (for `GALAXY_M2M_CLIENT_ID`) and **keeps its own Cedar publish-binding policy
  `name/productCatalogPublishBinding`** (the component's authorization
  statement "I publish as product-catalog"), its `GetSecretValue` grant scoped
  to the product-catalog secret path, and its `catalogManager` role seed. It
  **removes** its local M2M provisioner/provider/custom resource (that now lives
  in `ComponentIdentities`). It still consumes `EventHub` for `hubPublishUrl`.

The dependency graph is acyclic: `ComponentIdentities → Identity`;
`EventHub → {Identity, ComponentIdentities}`; `ProductCatalog → {Identity,
ComponentIdentities, EventHub}`.

### Why the binding policy stays in the component stack

The binding ("Client X publishes as component Y") is the component's own
authorization statement and interpolates the client id the component already
consumes. Keeping it in `ProductCatalogStack` means **no policy rename and no
name collision** with the existing `name/productCatalogPublishBinding`, and the
component stack remains the single place that declares what its publisher
identity may do. `ComponentIdentities` stays a pure **client-identity registry**
(it does not need to know `sourceComponent`).

### Migration of the already-deployed client (no duplication, no regeneration)

The delivered provisioner is **get-or-create by client name** and its secret
step is idempotent (describe → no-op if present). `ComponentIdentities`
provisions with the **same** `ClientName` and `SecretName`, so it **adopts** the
already-deployed client (`2mkkg96kbb5eg0o7rdls3mfvk2`) and its secret — no
duplicate client, no secret regeneration, no downtime. Removing the
`Custom::GalaxyProductCatalogM2MClient` resource from `ProductCatalogStack`
does **not** delete the client or secret (the provisioner's Delete is a no-op by
design, TM-06/T-21); they survive and are adopted.

### How the blocked checks become demonstrable

After the reorder: the catalog presents its dedicated M2M token → the hub's
audience now contains that client id → `tmf_handler` audience validation passes
→ the Cedar `publishEvent` decision runs → the `name/productCatalogPublishBinding`
policy permits `sourceComponent == "product-catalog"` and rejects any other
source. The 9.2 event leg ("exactly one event delivered to a registered
listener") and the TM-02 real-Cedar proof (accepted as `product-catalog`, 403 as
any other source) both become provable.

## Consequences

### Positive

- **Cycle broken cleanly** without weakening any control: the hub audience and
  the Cedar binding both keep working exactly as designed.
- **Security model preserved:** each component still publishes only as itself,
  enforced by Cedar; secrets still only in Secrets Manager. No audience
  relaxation (option c) was needed.
- **Scales to every future publisher:** adding product-ordering (or any
  component that emits events) is one additive registry entry in
  `ComponentIdentities` + its own stack consuming the client id — no cycle, no
  split of the component's stack, no touching `Identity`.
- **Single source of truth** for "which machine principals exist and which
  client id belongs to which component."

### Negative / trade-offs

- One more stack in the deploy order (`ComponentIdentities` between `Identity`
  and `EventHub`). Accepted: it is small (a provisioner + custom resources +
  Cedar-free registry outputs) and the ordering is explicit.
- Adding a new publishing component requires redeploying `EventHub` (its
  audience list grows). Accepted and inherent: the hub audience is platform-wide
  configuration; the change is additive and the hub is otherwise untouched.
- The publisher identity is split across two stacks (client in
  `ComponentIdentities`, binding in the component stack). Accepted: the split is
  a clean separation — *who the principal is* (registry) vs *what it may do*
  (component authorization) — and it avoids a policy rename/collision.

## Alternatives considered

- **(b) Split `ProductCatalog` into a pre-EventHub M2M-client stack + a
  post-EventHub API stack.** Rejected: it solves the cycle for one component but
  does not scale — every future publisher would need its own two-stack split,
  and `EventHub` would still have to depend on N component stacks for the
  audience, recreating the coupling the registry removes.
- **(c) Relax the hub audience to accept any valid pool token, relying on the
  Cedar `sourceComponent` binding as the real control.** Rejected — and flagged
  as a **security-posture change**: it removes the audience gate that stops a
  token from an unrelated client in the pool from even reaching the Cedar
  decision, weakening ADR-0003's defense-in-depth. A clean cycle-break exists
  (this ADR), so the relaxation is unnecessary and was not taken.
- **(d) Decouple `hubPublishUrl` from the `EventHub` stack reference (shared
  config value).** Rejected: it does not address the actual blocker — the hub's
  audience still needs the catalog client id, so the `EventHub → ProductCatalog`
  edge (or an equivalent) remains; it only moves the cycle, and introduces a
  duplicated, drift-prone URL.
- **Fold the clients into `IdentityStack` (variant of (a)).** Rejected: it would
  redeploy the most security-critical stack (Cognito pool, Cedar store, admin
  API) for every new publisher and mix "platform identity infrastructure" with a
  component publisher registry. A dedicated registry stack keeps `Identity`
  stable and the concern single-purpose.