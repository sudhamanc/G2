# ADR-0011: PM customer scoping keys on the system-of-record external id

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** solution-architect (factory: add-party-account, HLD stage)
- **Change:** add-party-account
- **Applies to:** `party-account` PM scoping now; the convention for every
  future customer-scoped component (project-management change 6, Project
  Portal change 20+, billing-bridge change 4)

## Context

The delivered `identity-access` capability owns the PM-to-customer assignment
mechanism: `identity_customer_assignment` rows in DSQL are the single source
of truth, and the delivered `galaxy_common.policy.authorize` helper reads the
caller's assignments at decision time and passes them as `assignedCustomers`
in the Cedar context (identity-access design Decision 4 — no entity sync, no
staleness window, revocations take effect on the very next decision).

`party-account` must scope its own collections by those assignments (spec:
"Customer project managers see only assigned customers' party data"), but it
holds no assignments and must not. The open question is the **join key**:
what value in an assignment row identifies a customer that party-account can
match its projected references against?

The candidates:

- **Platform customer id** (party-account's UUID primary key) — generated at
  sync time, unstable across reseeds and across environments; an assignment
  created before the first sync would point at nothing.
- **identity-access's `identity_demo_customer.customer_key`** — the registry
  that today validates assignment targets. But that registry is demo-scope
  sample data for the identity-access demo collection; it is not the customer
  registry, and keying the platform's scoping convention on it would bake the
  demo fixture into a cross-component contract.
- **The system-of-record external id** — the `external_id` every projected
  reference carries (ADR-0010). It is stable, environment-independent, and
  survives the simulator→live swap: a live party system's customer ids are
  exactly what assignments should name.

## Decision

**PM scoping keys on the system-of-record external id.** An assignment's
`customer_key` names a customer by its identifier **in the system of record**
(the party simulator until a live party system is onboarded). party-account
matches assigned `customer_key` values against its projected customers'
`external_id` column; party roles and accounts carry their customer's
external id as a typed column for the collection filter.

Mechanically, party-account uses the delivered `galaxy_common.policy` helper
unchanged: the helper reads `identity_customer_assignment` at decision time
and builds the `assignedCustomers` Cedar context; party-account's Cedar
policies reference that context, and the handler row-filters collections by
the assigned external ids (the delivered collection-decision-once +
row-filter, per-item-decision-for-direct-requests pattern).

The demo seed aligns the two registries: the party simulator's seeded
customers carry external ids equal to the identity-access demo customer keys
(`customer-a`, `customer-b`), so the delivered PM→customer-A assignment
scopes party-account's data with **no code change to identity-access** and no
change to the assignment table.

## Consequences

- **Positive:**
  - One convention for every customer-scoped component: assignments name
    customers the way the source of truth does; projections match on
    `external_id`; no component needs to know another's internal ids.
  - The convention survives the live-system swap — a live party system's
    customer ids are the natural assignment keys.
  - No schema change anywhere: the assignment table, the policy helper and
    the Cedar context are consumed exactly as delivered.
- **Negative / accepted:**
  - If a live system's external ids differ from the keys admins used in
    assignments, scoping silently returns nothing. Mitigation: the convention
    is documented here and in the runbooks; the durable fix — validating
    assignment targets against the party-account registry — is a later change
    (it belongs to identity-access's assignment API, not to this one).
  - party-account reads `identity_customer_assignment` (another component's
    table) directly. Accepted: the delivered policy helper already does
    exactly this for every component (decision-time read in the shared DSQL
    cluster); it is the platform's established scoping mechanism, not a new
    coupling.

## Alternatives

- **Keying on party-account's platform customer id (UUID).** Rejected:
  unstable across reseeds/environments; assignments created before the first
  sync would dangle; it inverts the ownership model (the source of truth
  names customers, not Galaxy's projection).
- **Keying on `identity_demo_customer.customer_key` as the platform
  convention.** Rejected: that registry is demo-scope sample data for one
  component's demo collection; promoting it to the platform's scoping key
  would make the demo fixture a cross-component contract and break when a
  live party system's ids differ.
- **party-account calling an identity-access API to resolve assignments.**
  Rejected: the delivered convention is a decision-time DSQL read through the
  shared policy helper (identity-access Decision 4 — chosen precisely to
  avoid sync/staleness machinery); an API hop would add latency, a failure
  surface and a new coupling for no behavioral gain.
- **Copying assignments into party-account (a local projection).** Rejected:
  a second source of truth for assignments; revocation staleness — exactly
  what the delivered decision-time-read design eliminates.