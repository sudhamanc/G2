# ADR-0046: The release-driven hierarchy is new project-management tables with a stored release state and a derived change path

- **Status:** Accepted
- **Date:** 2026-12-28
- **Deciders:** solution-architect (factory HLD stage), scope set by product-analyst (proposal `add-project-hierarchy-model`, OM-PM-30/32, OM-LIF-09)
- **Change:** `add-project-hierarchy-model`

## Context

The delivered project model is flat: `project_site` (unique per project by
`site_code`, opaque `place_ref` jsonb, `rolled_up_status` text) fed from accepted
orders, with no release gate, no sub-projects and no execution batches. The
change adds rollout groups (sub-projects with an optional own PM), releases
(execution batches within a group), a site release lifecycle state
(`unreleased`/`released`) with a derived change path (`inPlace` /
`inFlightChange` / `changeOrder`), and five new events. Constraints: DSQL has no
`CREATE TYPE` (text + `CHECK` enums), `jsonb` is not indexable (every filter or
sort field must be a typed column), `CREATE INDEX ASYNC`, no `TRUNCATE`;
`live` is a derived condition, not a stored state (proposal Assumptions);
pre-existing sites start `released` as a data migration producing no event and
no audit entry; releasing a release must flip all its sites atomically.

## Decision

1. **New tables in project-management** (migrations 0145–0159, the numbers after 0144):
   - `project_rollout_group` — id, owning project id, name, optional own PM
     (typed columns for every filter: `customer_project_id`,
     `customer_external_id` for scoping, `own_pm_external_id`);
   - `project_release` — id, rollout group id, state (`pending`/`released`,
     text + `CHECK`), typed `customer_project_id`;
   - `project_release_site` — release id + site id membership (a site is in at
     most one release: unique constraint on `site_id`);
   - `project_site` gains a typed `release_state` column
     (`unreleased`/`released`, text + `CHECK`) and a nullable
     `rollout_group_id`; membership and release state are final once released.
2. **Backfill is a migration, not a state change.** Existing `project_site`
   rows are set `release_state = 'released'` in no release by the migration; no
   `ProjectSiteStateChangeEvent` and no audit entry are produced (spec
   requirement: sites registered before the release lifecycle start released).
3. **The change path is derived at read time, never stored.** `inPlace` when
   `unreleased`; `changeOrder` when `released` with at least one active service
   and every active service of its released execution orders `completed`;
   otherwise `inFlightChange` (including a released site with no active
   service). Deriving avoids a stored flag drifting from the order state the
   projection already maintains.
4. **Releasing is one DSQL transaction.** The release command loads the
   release's sites, refuses (409, naming the site and its state) if any is
   already `released`, then flips the release to `released` and every site
   `unreleased → released`, writing one `ReleaseStateChangeEvent` and one
   `ProjectSiteStateChangeEvent` per site as outbox rows in the same
   transaction (ADR-0032 pattern). OCC retry with jittered backoff; idempotency
   via `Idempotency-Key` (Powertools/DynamoDB) so a duplicate returns the
   original result and publishes nothing further.
5. **Commands are TMF630 REST** with `Idempotency-Key`, customer-scoped Cedar
   authorization (new actions for `rolloutGroup` and `release` commands,
   fail-closed 503 on policy outage), and the delivered per-component audit
   trail for state changes.

## Consequences

- Atomic release and final membership are enforced by the transaction and the
  unique constraints, not by application checks alone.
- The derived change path costs one read-model join per site read; showcase
  volumes (≤ 50 sites per project) keep it trivial.
- The backfill migration is one-way in shape but harmless: re-running it is a
  no-op (`UPDATE … WHERE release_state IS NULL` style guard), and rollback is
  dropping the added columns/tables — no delivered behaviour depends on them.
- product-ordering's intake validation (ADR-0045) reads this data over the
  project-management API; it never reads these tables directly.

## Alternatives

- **Store the change path or a `live` flag on `project_site`**: rejected — both
  are functions of order/service state the projection already tracks; a stored
  copy would need event-driven maintenance and can drift (the spec explicitly
  calls `live` a condition, not a state).
- **Model groups/releases in product-ordering**: rejected — the project view,
  milestones and portal aggregation are project-management's ownership; orders
  only reference the project.
- **A single `project_hierarchy` jsonb blob**: rejected — jsonb is not
  indexable in DSQL and every field here is a filter or constraint target.