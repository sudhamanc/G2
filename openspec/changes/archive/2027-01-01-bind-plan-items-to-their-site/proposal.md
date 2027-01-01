# Proposal

## Why

The first live runs of the walking-skeleton demo on 2027-01-01 stopped when the
plan started work on each site: plan items carried no site. Decomposition
already splits a multi-site order into one service order item per site, so
every service order item names a single site — but the plan records a site only
on the steps of a per-site fan-out group. The ordinary items of a single-site
service order item were stored with `siteId` null, so the work requests that
reached Cosmos and OSO carried no `siteRef` and both simulators refused them
with 400. No order can walk the chain to completion until every plan item says
which site its work is for. The same live run also found that
`scripts/demo-walking-skeleton.py` asserts an optional plan attribute the
service does not return.

## What Changes

- **Every plan item records the site its work is for** (`orchestration`): on
  plan build an item takes the site of its per-site fan-out branch when it is a
  member of one; otherwise, when its service order item names exactly one site,
  that site. An item whose service order item names several sites or none is
  stored without a site, and no site is inferred or invented. Requirement:
  *Every plan item records the site its work is for*.
- **An amendment applies the same rule to the items it adds**, and an item that
  already exists keeps the site recorded at its creation — an amendment neither
  sets nor clears it. Requirement: *An amendment-added item records its site by
  the same rule*.
- **The recorded site is then reported and used wherever the item is**: job
  reads by id and in collections, the `siteId` job filter, the plan-item events
  that declare `siteId` (`PlanItemStateChangeEvent`,
  `PlanItemDateChangeEvent`, `PlanItemAtRiskRaisedEvent`,
  `PlanItemAtRiskClearedEvent`), the manual task created for a manual-adapter
  item, and the request handed to the integration hub for a call step — so the
  work request Cosmos and OSO receive names the work's site as `siteRef` and
  both accept the work. An item without a recorded site carries no `siteId`
  anywhere. Requirement: *Reads, events, manual tasks and outbound work
  requests carry the recorded site*.
- **No stored plan is rewritten and the dry-run preview does not change**: plan
  items already stored keep their values through reads, duplicate triggers and
  amendments (no back-fill), and a pattern dry run still previews `siteId` null
  on items outside a fan-out group even when the sample names one site.
  Requirement: *Stored plans are not rewritten and the dry-run preview does not
  change*.
- **A plan read reports only what the plan carries**: the contract-optional
  `processFlowSpecification` is omitted by the service, so
  `scripts/demo-walking-skeleton.py` stops expecting it — the Act 3 plan check
  asserts the plan state, its 12 items with their sites, their pattern version
  and their states. The demo guide's PASS list and the demo tests that mirror
  the script are corrected with it. Requirement: *A plan read reports the
  attributes the plan carries and omits the optional processFlowSpecification*.
- **Release the simulator settings fix already on main** (commit `6c858055`: a
  settings update can clear the callback address, and the demo registers
  `getWorkStatus` with its path parameter). No code is written for it here; the
  deploy of this change releases it so the live run works against it.
- **Tests and documentation**: contract, integration and security tests for
  plan-item sites (build, amendment, reads, events, manual task, outbound work
  request, no-site refusal, no rewrite), the orchestration contract tests, the
  walking-skeleton demo contract/integration/security tests,
  `docs/demo/bind-plan-items-to-their-site.md`, and the updated
  `docs/demo/wire-walking-skeleton-demo.md` and
  `docs/runbooks/walking-skeleton-demo.md`. Release notes for the `CHANGELOG.md`
  owner are supplied in the handoff.

## Capabilities

### New Capabilities

None — the behavior extends the existing `orchestration` capability.

### Modified Capabilities

- `orchestration`: ADDED requirements only — a plan item records the site its
  work is for (its fan-out branch site, else the single site of its service
  order item; several sites or none leave it without one), an amendment-added
  item follows the same rule, reads/events/manual tasks/outbound work requests
  carry the site, stored plans are not rewritten and the dry-run preview is
  unchanged, and a plan read omits the optional `processFlowSpecification`.

## Impact

- **Components:** `orchestration` is the only component changed — plan
  building, the amendment diff's item additions, the outbound payload a call
  step hands to the integration hub, and the job reads. Consumed unchanged:
  `service-ordering` (a per-site decomposition item names its site through
  `service.place`), `integration-hub` (the `cosmos` and `oso` request mappings
  the demo script registers already render the payload's `siteId` into the work
  request's `siteRef`; no mapping change), `simulators` (Cosmos and OSO already
  require a non-empty `siteRef` and answer 400 without it), `product-ordering`,
  `product-catalog`, `service-catalog` (the pattern dry run is untouched),
  `project-management` (consumes the plan-item events), `event-hub`,
  `identity-access` (the orchestration read and command authorization is
  unchanged). `apps/studio` and `apps/project-portal` are not changed.
- **TMF APIs:** TMF701 (process-flow and job retrieval, the `siteId` job
  filter), TMF641 (a service order item's `service.place` is the site source),
  TMF622 and TMF688 (order context and events), TMF633 (pattern dry run,
  unchanged), TMF652 / TMF640 southbound where the registered system supports
  them (the work request's `siteRef`).
- **Contracts:** description-only edits. `contracts/openapi/orchestration.yaml`
  — the `siteId` descriptions of `Job` and `ManualTask` widen from "the site
  for per-site fan-out items" to the site the item's work is for;
  `contracts/asyncapi/orchestration.yaml` — the same description on
  `PlanItemStateChangeEventBody`, `PlanItemDateChangeEventBody` and
  `PlanItemAtRiskEventBody`. No schema change, no new attribute, no new
  operation, no event renamed. The generated client
  `packages/api-clients/src/generated/orchestration.ts` repeats those
  descriptions as comments and is not in row 10's reserved writes
  (Assumption A7).
- **Events:** no event produced, removed or renamed. The item events that
  already declare `siteId` now carry a value when the item has a site, on the
  platform CloudEvents envelope and type `galaxy.orchestration.<EventType>`:
  `PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`,
  `PlanItemAtRiskRaisedEvent`, `PlanItemAtRiskClearedEvent`. `PlanItemFalloutEvent`,
  `PlanJeopardyRaisedEvent`, `PlanJeopardyClearedEvent`,
  `PlanMilestoneReachedEvent`, `OrchestrationPlanCreateEvent` and
  `OrchestrationPlanStateChangeEvent` are unchanged (Assumption A5).
- **Data tables:** none new or changed. `orchestration_plan_item.site_id`
  already exists as a typed column; there is no DDL change, no migration, no
  new index and no back-fill of stored rows. `orchestration_manual_task.site_id`
  already exists and reads the item's value.
- **UIs:** none changed. The Studio plan graph and the Project Portal screens
  read the same resources and simply receive `siteId` where the API returns it.
- **Agents / MCP tools:** none.
- **Simulators:** unchanged. Their contract already requires the work site; the
  change is what makes the request carry it. The simulator settings fix already
  on main is released, not re-implemented (Assumption A6).
- **Deployment / infrastructure:** no new AWS resource and no infrastructure
  file. The deploy stage releases the simulator settings fix and the demo
  registration fix that are already on main.
- **Tests and docs:** `tests/contract/test_plan_item_sites.py`,
  `tests/integration/test_plan_item_sites.py`,
  `tests/security/test_plan_item_sites.py`,
  `tests/contract/test_orchestration_contract.py`,
  `tests/contract/test_walking_skeleton_demo.py`,
  `tests/integration/test_walking_skeleton_demo.py`,
  `tests/security/test_walking_skeleton_demo.py`,
  `scripts/demo-walking-skeleton.py`, `docs/demo/bind-plan-items-to-their-site.md`,
  `docs/demo/wire-walking-skeleton-demo.md`,
  `docs/runbooks/walking-skeleton-demo.md`.

### Out of scope

- **Making the service return `processFlowSpecification`** — the attribute is
  optional in TMF701 v4 and in the contract, and the plan does not carry it;
  the demo script is corrected instead (Assumption A4).
- **Back-filling or rewriting plans already stored** — the plan rows of the
  first live run stay as they are; the demo builds fresh run-suffixed
  artifacts.
- **A site for items whose service order item names several sites or none** —
  they stay without a site; choosing or splitting one is not part of this row.
- **Adding `siteId` to events that do not declare it** — the fallout, jeopardy,
  milestone and plan-level payloads are unchanged (Assumption A5).
- **Decomposition, the service order item's site, and the per-site fan-out
  expander** — service ordering already names one site per per-site item and
  the expander already gives fan-out members their branch site.
- **UI, agent and MCP work** — the Studio and Project Portal screens, the
  orchestration agent and its MCP tools are not changed.
- **`docs/architecture/**` and `CHANGELOG.md`** — owned by full-platform row 24
  `refresh-architecture-brief`; release notes are supplied in the handoff.

### Assumptions

- **A1 — Intent source.** Roadmap row 10 of
  `docs/roadmap/order-walking-skeleton.md` (delivery intent) together with the
  confirmed baseline `docs/requirements/order-manager-requirements.md`
  (OM-ORC-01, OM-ORC-03, OM-ORC-04, OM-ORC-05, OM-DEC-01, OM-DEC-04, OM-ORD-05,
  OM-FUL-09, OM-HUB-03, OM-PAT-01, OM-PAT-03, OM-PM-70).
- **A2 — The gap, verified in the repository.** The plan-preview expander gives
  a site only to the instances of a step that belongs to a per-site fan-out
  group; any other step is expanded with no site. Plan building and the
  amendment path insert the item's `site_id` straight from that expansion, so
  every ordinary item of a single-site service order item is stored without a
  site. `site_of` and `sites_of` read the service order item's `service.place`
  entries, taking `id` or `code`, and the delivered service ordering emits
  exactly one place per per-site decomposition item.
- **A3 — Only the value was missing, verified in the repository.** Job reads
  already emit `siteId` when the item row has one and the job collection is
  already filterable by `siteId`; the plan-item events that declare `siteId`
  emit it when the item row has one; a manual task is created with the item's
  site; the call step's payload already hands the item's site to the
  integration hub as `siteId`, and the demo's `cosmos` and `oso` request
  mappings render it as the work request's `siteRef`. Cosmos and OSO require a
  non-empty `siteRef` and refuse a request without it with 400.
- **A4 — `processFlowSpecification` stays absent.** The contract marks it
  optional (TMF701 v4, optional since v4.1) and the plan read does not produce
  it; the service does not fabricate a value. The demo script, its docs and the
  demo tests that mirror it are corrected. Returning the field is a different
  change and is not in row 10.
- **A5 — Events.** Only the plan-item events that already declare `siteId` in
  the asyncapi contract carry the site; an item without one publishes them
  without the attribute. The fallout, jeopardy, milestone and plan-level
  payloads are unchanged — adding the site to them would be a separate
  contract change.
- **A6 — Simulator settings fix is released, not rebuilt.** Commit `6c858055`
  is on main and in the base revision of this branch; the deploy of this
  change releases it. No code is written for it.
- **A7 — Description-only contract edit and the generated client.** The
  contract edit changes text, not schema, so the generated TypeScript types do
  not change; the generated file repeats the descriptions as comments and is
  outside row 10's reserved writes. Regenerating it for comment parity is a
  write-scope decision for the director; no behavior depends on it.
- **A8 — Release notes go to the row 24 owner.** `CHANGELOG.md` and
  `docs/architecture/**` are not written by this change.
- **A9 — Existing plans are left alone.** The plan rows created by the first
  live run keep their null sites; the demo reads no such plan because it
  creates fresh run-suffixed artifacts each run.

### Demo story

One command runs the walking-skeleton demo against dev and this time reaches the
end: the three-site order's plan shows all 12 items carrying `site-a`, `site-b`
or `site-c`, Cosmos and OSO accept the work because every request names its
site, and the one scripted site failure is recovered from the Studio fallout
queue before the order completes. The Project Portal shows the same sites and
milestone advancing in the same run. The demo's own plan check passes without
expecting a plan field the service does not return, and the pattern dry-run
preview still shows no site on its items.

## Traceability to the requirements baseline

| Baseline requirement | Covered by |
|---|---|
| OM-ORC-01 — plan of plan items built from decomposition and patterns, stored | *Every plan item records the site its work is for*; integration test |
| OM-ORC-03 — PONR governs amendment; pre-PONR items amended, follow-on items past PONR | *An amendment-added item records its site by the same rule* |
| OM-ORC-04 — failed items become fallout with human actions | *Reads, events, manual tasks and outbound work requests carry the recorded site* (no-site refusal leg) |
| OM-ORC-05 — status from event-fed projections, never by querying executions | Same requirement: the site on reads and on the item events |
| OM-DEC-01 / OM-DEC-04 — decomposition per site; revisions propagate to service orders | *Every plan item records the site its work is for* (single-site service order item) and the amendment rule |
| OM-ORD-05 — revisions amend an in-flight order before PONR | *An amendment-added item records its site by the same rule* |
| OM-FUL-09 — an asynchronous call is acknowledged by callback or polled result, never fire-and-forget | *Reads, events, manual tasks and outbound work requests carry the recorded site* (work accepted by the system) |
| OM-HUB-03 — mappings translate between the TMF model and system payloads | Assumption A3: the delivered `siteId` → `siteRef` mapping of `cosmos` and `oso` |
| OM-PAT-01 / OM-PAT-03 — pattern steps incl. per-site fan-out; dry-run gate | *Every plan item records the site its work is for* (fan-out precedence) and *Stored plans are not rewritten and the dry-run preview does not change* |
| OM-PM-70 — drill-down Customer → Project → Site → Service | The site on every plan item and on job reads, which the site views consume |
| Roadmap row 10 (`bind-plan-items-to-their-site`) | All five requirements of the `orchestration` delta |
