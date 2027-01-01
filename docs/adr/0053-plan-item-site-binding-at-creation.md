# ADR-0053: A plan item binds the site of its work once, at creation, in orchestration — not in the shared expander, never rewritten

- **Status:** Accepted
- **Date:** 2027-01-01
- **Deciders:** solution-architect (factory: bind-plan-items-to-their-site, HLD stage)
- **Change:** bind-plan-items-to-their-site
- **Applies to:** `services/orchestration` (plan builder, amendment item additions; reads,
  events, manual tasks and the outbound work payload consume the stored column unchanged),
  `contracts/openapi/orchestration.yaml` and `contracts/asyncapi/orchestration.yaml`
  (description-only), `scripts/demo-walking-skeleton.py`. **Qualifies ADR-0006 decision 2**
  for the item's site alone: the preview and the real plan still share one expansion
  function, but the site binding happens after expansion, in orchestration.

## Context

The first live walking-skeleton runs (2027-01-01) stopped on the first per-site work: plan
items of a single-site service order item were stored with `site_id` NULL, so the work
request handed to the integration hub carried no `siteId`, the `cosmos` / `oso` request
mappings rendered no `siteRef`, and both simulators refused the work with 400.

Repository facts that shape the decision:

- `packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/expand.py` gives a site only to the
  instances of a step in a per-site fan-out group (`:158-162`); a `fanOut` join item is
  always `siteId` null (`:171-178`). The expander is pure and knows only the pattern and a
  `Sample` of sites; it is shared with the `service-catalog` dry-run preview (ADR-0006
  decision 2: preview and real plan cannot drift).
- `services/orchestration/src/orchestration/plan_builder.py:414-432` expands each service
  order item with `Sample.of(sites_of(soi))`, and `:753-763` stores `site_id =
  prepared_item.item.site_id` — straight from the expansion. `commands.py:1050-1072` and
  `:1195-1219` do the same for items added by an amendment. So an item outside a fan-out
  group of a single-site service order item is stored without a site.
- `sites_of(soi)` (`plan_builder.py:206-217`) reads the service order item's
  `service.place[]` entries, taking `id` or `code`, de-duplicated and order-preserving; a
  per-site decomposition item names exactly one site.
- The site is already consumed from the stored column everywhere it is observable: job
  reads and the `siteId` filter (`reads.py:583-584`, `:821`, `:872`), the plan-item
  events that declare `siteId` (`events.py:191-192`, `:307-308`, `:338-339`), the manual
  task (`item_execution.py:1007-1018`, `manual_tasks.py:207-208`) and the call-step
  payload handed to the hub (`item_execution.py:421-425`).
- The site value is validated by the expander's `validate_sample`
  (`expand.py:120-128`, called unconditionally at `:137`): `^[A-Za-z0-9._-]{1,64}$`, at
  most 100 distinct sites per sample (`MAX_SITES`).
- `orchestration_plan_item.site_id` is an existing typed column (migration 0002);
  `orchestration_manual_task.site_id` exists and is copied from the item. No DDL is
  needed.
- In-place amendment refreshes only `input_fingerprint` and `input_values`
  (`item_execution.py:836-871`); it never writes `site_id`.

Constraints: the spec delta of `bind-plan-items-to-their-site` fixes the rule (fan-out
branch site first, else the single site of the service order item; several sites or none
leave the item without a site; no inference), forbids rewriting stored plans, and keeps
the dry-run preview unchanged (every preview item outside a fan-out group still reports
`siteId` null with a single-site sample). AGENTS.md §2.2: orders outlive 12 months, so a
plan item's facts are stored and immutable; §8.4: typed columns, no `jsonb` filtering;
§7: no new AWS resource.

## Decision

1. **The site binding rule lives in orchestration, applied after expansion, in one pure
   helper used by both insert paths.** For an expanded item with branch site `b` of
   service order item `soi`: `b` when the item is a member of a per-site fan-out branch
   (`b is not None`); else the sole entry of `sites_of(soi)` when that list has exactly one
   entry; else `None`. The value comes from the same `service.place` read that builds the
   fan-out sample — no other source, and no site is inferred or invented. The shared
   expander `expand()` is **not** changed: the preview and the real plan continue to
   expand the same function, and the item's site is an order-binding fact on the plan
   item, not a pattern-expansion fact. This qualifies ADR-0006 decision 2 for the site
   field only; structural expansion (ids, dependencies, PONR, attributes) still comes from
   one function.
2. **The recorded site is written once at item creation and is immutable for the item's
   lifetime.** Plan build (`plan_builder`) and amendment-added items (`commands`) apply
   the rule. An amendment never sets, clears or recomputes the site of an item that
   already exists — not for items amended in place, whose build inputs
   (`input_fingerprint`, `input_values`) are refreshed but whose `site_id` stays as
   recorded. Duplicate plan-build triggers and duplicate revision notifications return the
   original result and write nothing.
3. **No back-fill and no rewrite of stored rows.** Plan items stored before this change
   keep their `site_id` (NULL), on reads, duplicate triggers and amendments. There is no
   migration, no back-fill job and no write path that recomputes a stored site.
4. **Observable behaviour needs no new read, event, mapping or projection code.** Reads,
   the `siteId` job filter, the four site-carrying plan-item events, the manual task and
   the call-step payload already read the stored column; an item without a site carries no
   `siteId` on each surface (the hub payload keeps its `siteId` key with a null value —
   the simulator's 400 refusal is the observable failure, not the key's absence).
   `PlanItemFalloutEvent`, `PlanJeopardyRaisedEvent`/`PlanJeopardyClearedEvent`,
   `PlanMilestoneReachedEvent` and the plan-level events stay without `siteId`.
5. **A no-site item is not an error at build or amendment; it fails visibly at the
   external system and becomes fallout.** Building and amending still succeed for an item
   whose service order item names several sites or none. When its call step reaches a
   system that requires a site, the hub returns the target's 400 as `target-4xx`
   (non-retryable, `integration_hub/domain.py:44,57-63`), the durable execution takes the
   delivered non-retryable failure path to `fallout` (item `fallout`, one open fallout
   task, one `PlanItemFalloutEvent`, wait for operator) and the operator retries,
   compensates or cancels from Studio.
6. **Description-only contract edits.** The `siteId` descriptions of `Job` and
   `ManualTask` (`contracts/openapi/orchestration.yaml:1932`, `:2213`) and of the three
   site-declaring event bodies (`contracts/asyncapi/orchestration.yaml:1449`, `:1643`,
   `:1701`) widen from "the site for per-site fan-out items" to the site the item's work
   is for. No schema, no new attribute, operation, channel or event name; no mapping or
   simulator change; no DDL; no infrastructure.
7. **`processFlowSpecification` stays absent.** The contract marks it optional; the plan
   read does not carry it; the service does not fabricate a value. The demo script and the
   tests that mirror it are corrected (proposal A4).

## Consequences

### Positive

- Every plan item of a per-site decomposed order names its site from creation, so the
  delivered `cosmos`/`oso` mappings render `siteRef` and the work is accepted — without a
  contract schema change, a mapping change, a simulator change or a new AWS resource.
- One rule, one helper, both insert paths: build and amendment-added items cannot drift;
  the stored column is the single fact read by reads, events, manual tasks and outbound
  payloads.
- Pricing, capacity and rollout cost are zero beyond the deploy: no new resource, no new
  IAM permission, no hourly charge, no migration.
- Preview and plan still expand one function; the dry-run preview of a pattern is
  unchanged and independent of order data.

### Negative / trade-offs

- **Preview and plan differ on the site for non-fan-out steps of a single-site item by
  design:** the preview shows `siteId` null, the real plan records the service order
  item's site. Accepted by the spec (dry-run preview does not change); the shared
  expansion function keeps structural parity.
- **Items of a multi-site service order item stay without a site** and fail at the
  external system into fallout on every attempt until a later change splits or chooses a
  site. Visible, not silent.
- **An amended-in-place item keeps the site recorded at creation** even if a revision
  changes the service order item's `place`; the change is visible only in the audit
  `revisionAmended` old/new `input_values` (`siteId`) and not on the item. Required by
  the spec.
- **Existing plans from the first live run keep NULL sites** (proposal A9); the demo
  creates fresh run-suffixed artifacts.
- The description-only contract edit leaves the generated client's comments
  (`packages/api-clients/src/generated/orchestration.ts`) stale until regenerated; that
  file is outside row 10's writes (proposal A7).

## Alternatives rejected

- **Give every item the sample's site in `expand()`** — changes the dry-run preview (spec
  forbids) and makes the pure pattern expander depend on order data; rejected.
- **Derive the site at read/execute time from the current service order** — reads and
  work requests would change after an amendment, contradicting "an item keeps the site
  recorded at its creation" and the no-rewrite rule, and it would query the service order
  on every job read; rejected.
- **Back-fill stored rows with a migration or sweep** — explicitly out of scope (proposal
  A9) and rewrites item facts; rejected.
- **Infer a site (first place, default site, fan-out of one) for a multi-site or no-site
  item** — invents data the order does not name; rejected by the spec.
- **Refuse to build or amend a plan whose item has no site** — the spec builds the plan
  and keeps its items, and the refusal belongs to the external system that requires a
  site; rejected.
- **Add `siteId` to the fallout, jeopardy, milestone and plan-level events** — a contract
  change outside this row (proposal A5); rejected.
- **Return a fabricated `processFlowSpecification`** — the attribute is optional and the
  plan does not carry it; rejected (proposal A4).
