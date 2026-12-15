# Order Manager — Consolidated Requirements Baseline

| Field | Value |
|---|---|
| Status | Baseline (consolidated) |
| Scope | All lines of business; complex managed enterprise orders (multi-site, long-running, amended mid-flight) |
| Last updated | 2026-12-12 |
| Sources | (1) Stakeholder requirements draft, 2026-12-09; (2) delivered platform behavior as specified in the platform's capability specs |

> Note: TMF/MEF resource and field names reflect TMF622 v4/v5 and MEF LSO Sonata as understood at drafting time. Validate against current specifications before finalizing API contracts.

---

## 0. How to read this baseline

This document is the **single requirements baseline** for the Order Manager (the platform). It merges the stakeholder requirements draft with everything the platform already delivers, so that one document describes the complete target behavior.

- **Requirement IDs** from the stakeholder draft are preserved unchanged. New IDs were added for delivered behavior the draft did not state, so the baseline is complete. ID families are listed in Appendix A.
- Every requirement carries a **status**:
  - **Delivered** — the behavior exists in the platform today and is covered by a capability spec.
  - **Partial** — some of the behavior exists; the remainder is stated and roadmapped.
  - **Planned** — not yet built; covered by a roadmap change.
  - **Open** — a deliberate divergence or undecided question; see §12.
- **External systems and simulators.** The platform integrates with external backend systems: pricing/quoting (CPQ), fulfillment systems, billing, product/service/resource inventory, customer/site/contact masters, and scheduling/field-service tools. The platform never builds those systems. For demonstration purposes these external systems are represented by **simulators** exposing vendor-like APIs; simulators are a demonstration mechanism, **not a requirement**. The requirements below describe only the platform's integration behavior with those systems (registry, connectors, mappings, callbacks, polling, live onboarding).
- **Non-functional targets** (§10) are **proposed** and must be validated with business, operations and architecture. NFRs are not turned into build changes on their own; functional NFR-adjacent items (for example bulk-operation performance) belong to their functional changes.

---

## 1. Vision & Scope

A greenfield, catalog-driven, TMF-compliant order manager for all lines of business. It supports transactional and project-based (multi-site) orders, standardizes fulfillment through product archetypes, and onboards vendors and fulfillment systems through API adapters rather than new workflows.

### 1.1 Guiding Principles

1. **Standards first.** TM Forum Open APIs for all external contracts; industry best practice overrides legacy requirements where they conflict.
2. **Configuration over code.** Products, decomposition, workflows, milestones, lead times, and routing are catalog/configuration driven.
3. **Archetypes, not bespoke flows.** Every product maps to an archetype; behavior varies through modifiers and adapters.
4. **Automate by default.** Manual work is the exception, inserted through fallout handling.
5. **One engine.** Transactional orders are projects with a single auto-release.
6. **The OM does not price and does not own inventory or billing.** It orchestrates them through abstract TMF APIs.
7. **Generic platform, not legacy parity.** This is a greenfield platform. Legacy requirements are inputs, not specifications; each is restated as a generic need before admission.

### 1.1.1 Requirement Admission Rule

Every proposed requirement MUST be tested in this order before it enters this document:

1. **Standard:** Does a standard (TMF, MEF, ISO, IETF) already cover it? If yes, reference the standard.
2. **Existing pattern:** Can existing configuration, an archetype, a modifier, a capability, or another existing requirement express it? If yes, it is configuration or a test case, not a new requirement.
3. **New generic capability:** Only if neither applies, add it as a generic, product-agnostic capability.

Requirements MUST NOT name specific products, vendors, or downstream systems except as examples, and MUST state behavior rather than implementation technology.

### 1.2 Core Functions

1. Order entry and capture
2. Order submission (captured → fulfillment)
3. Fulfillment — native workflows or delegated to external fulfillment systems
4. Order status and notifications
5. Project management (PM) — visibility and control, transactional or project-based

### 1.3 Out of Scope

| Item | Owner |
|---|---|
| Pricing and quoting | Pricing/CPQ system |
| Agreement management | Agreement system (TMF651) |
| Product inventory (system of record) | External inventory via TMF637 |
| Billing, rating, mediation | Biller via abstract billing API |
| Procurement, supply chain, capacity planning | ERP / procurement systems (integrated via adapters) |
| Project financials (budget, planned vs. actual cost, lessons learned, satisfaction surveys) | PPM / finance tools |
| Predictive / AI-driven site grouping | Future phase |
| Special billing terms (payment terms, subsidies, tax exemption, promotions) | CPQ / biller; the OM only applies billing holds and start dates |
| Customer communication authoring (drafts, preview, content checks, delivery) | Enterprise messaging platform (TMF681); the OM emits events |
| Day-2 assurance work (break/fix dispatch, spares replenishment, NOC work orders) | Assurance / field-service platforms; they submit TMF622 orders only when a product changes |
| Vendor payments, per diem, vendor cost reconciliation, finance reports | Finance / procurement / BI, fed by OM events |
| Master data rules (site naming, duplicate address and person detection, ID formats) | Customer, site, and contact master |

---

## 2. Order Model & Intake

### 2.1 Order Hierarchy

| Layer | Description | TMF Anchor | Status |
|---|---|---|---|
| Commercial umbrella | Agreement: terms, pricing, total scope | TMF651 Agreement, TMF648 Quote | Planned |
| Project | Internal rollout container: sites, rollout groups, releases, PM | OM-native | Partial — order-derived projects delivered; release-driven hierarchy planned |
| Rollout group (sub-project) | Planning and ownership grouping of sites; may have its own PM | OM-native | Planned |
| Release | Execution batch of sites from a rollout group | OM-native | Planned |
| Child product order | One per site (or per release), short-lived | TMF622 ProductOrder | Planned |
| Technical orders | Service and resource orders from CFS decomposition | TMF641, TMF652 | Delivered (TMF641); TMF652 southbound Partial |
| Installed base | What is live and billed | TMF637 (external) | Partial — write-back delivered; read for lifecycle actions planned |

> **Delivered today:** the project model is order-derived — one accepted order produces a customer project aggregating its sites, fed by order events. The release-driven hierarchy (umbrella order → rollout groups → releases → per-site child orders) is a model-level change and is roadmapped.

### 2.2 Intake Paths

| ID | Requirement | Status |
|---|---|---|
| OM-INT-01 | **Transactional path:** sales or another channel submits a complete TMF622 order. The OM creates a project with auto-release. | Partial — project creation from orders delivered; auto-release Planned |
| OM-INT-02 | **Agreement path:** complex orders originate from an agreement read via TMF651. The OM creates a project, decomposes scope into site records, and releases sites as child TMF622 orders. | Planned |
| OM-INT-03 | **Routing is complexity-first.** An order takes the agreement path if any of the following apply: custom product, custom SOW, Dedicated Connectivity requiring build, staggered or customer-driven site dates. Site count is a secondary rule: orders exceeding a configurable threshold (default **10**) take the agreement path. | Planned |
| OM-INT-03a | Routing rules MUST be configurable by product ops. | Planned |
| OM-INT-03b | The path is selected upstream (CPQ / sales). The OM MUST validate a submitted TMF622 against the routing rules and reject transactional orders that require the agreement path, with a reason. | Planned |
| OM-INT-04 | Every order results in a project. There is no site minimum for project creation. | Delivered (order-derived projects) |
| OM-INT-05 | Supported channels: sales/CPQ, other internal channels, and API-direct, all via TMF622. | Delivered |
| OM-INT-06 | The parent/umbrella order MUST expose a rolled-up status, and the OM MUST emit TMF event notifications for parent and child orders. | Planned |
| OM-INT-07 | Child orders MUST reference the agreement, parent order, and project. | Planned |
| OM-INT-08 | **Adopt existing service:** bulk-load existing services into the installed base (TMF637) as a lifecycle action that creates inventory without fulfillment work, for migrations and platform transitions. | Planned |
| OM-INT-09 | Agreement term, pricing, and contracted values are read from the agreement (TMF651). Ordered values are validated against contracted values by configurable rules; fulfilled values are read from inventory (TMF637). | Planned |

#### Delivered order-intake behavior (not stated in the stakeholder draft)

| ID | Requirement | Status |
|---|---|---|
| OM-ORD-01 | Orders are accepted over **sync (REST) and async (queue) entry through one idempotent handler**; a duplicate submission (idempotency key or natural key) returns the original result. | Delivered |
| OM-ORD-02 | Orders are validated against the **published catalog version** they reference; a reference to a draft or unknown spec is rejected with a TMF-shaped error. | Delivered |
| OM-ORD-03 | The ProductOrder state machine follows TMF622 (acknowledged → inProgress → completed \| failed \| partial \| cancelled, with assessingCancellation/pendingCancellation and held/pending states). | Delivered |
| OM-ORD-04 | Cancellation follows the TMF622 cancellation flow (cancelProductOrder), with the state machine above. | Delivered |
| OM-ORD-05 | Revisions amend an in-flight order and propagate to service orders before PONR. | Delivered |
| OM-ORD-06 | Every order state change is published as a TMF event on the hub. | Delivered |
| OM-ORD-07 | Order retrieval follows TMF630 conventions (offset/limit, X-Total-Count/X-Result-Count, `fields=`, PATCH with merge-patch). | Delivered |
| OM-ORD-08 | Order updates are limited to patchable fields. | Delivered |
| OM-ORD-09 | Order item relationships are exposed per TMF622 (`productOrderItemRelationship`). | Delivered |
| OM-ORD-10 | Order commands require order-intake authorization; unauthorized calls are rejected with the TMF error model. | Delivered |
| OM-ORD-11 | Catalog unavailability fails order intake cleanly (no partial acceptance, TMF-shaped error). | Delivered |
| OM-ORD-12 | Fulfillment status reports advance order state. | Delivered |

### 2.3 Customer, Site & Contact Data

The OM does not master customer, site, or contact data. Creation happens upstream in a dedicated customer, site, and contact master that exposes TMF APIs. The OM accesses it, and serviceability, only through abstract TMF APIs.

| Data | Abstract TMF API | Arrives In | OM May Create/Update |
|---|---|---|---|
| Customer / organization | TMF632 Party, TMF629 Customer | `relatedParty` (role = customer) | No — reference only |
| Billing account | TMF666 Account | `billingAccount` | No — reference only |
| Site / address | TMF674 Geographic Site, TMF673 Geographic Address | `place` on each order item | Update enrichment attributes only (access, ROE, permits) |
| Contacts | TMF632 Party (individual) + role | `relatedParty` (site, technical, billing, ordering) | Yes — during enrichment |
| Serviceability | TMF645 Service Qualification | Referenced per site | Refresh only |

#### Persistence Model

| Layer | Content | Mutability | Used For |
|---|---|---|---|
| Reference | Master ID, `href`, role | Immutable | Keys; OM never generates its own customer/site IDs |
| Order snapshot | Fields needed for fulfillment (legal name, service address, geocode, contact roles) captured at intake, per order version | Immutable | Audit, disputes, service address for fulfillment and billing |
| Local projection | Read-only cache of customers, sites, contacts | Event-synchronized | PM search, filters, dashboards; current contact details for dispatch and notifications |

| ID | Requirement | Status |
|---|---|---|
| OM-PTY-01 | The OM MUST NOT master or create customers, billing accounts, or sites. These are referenced by master ID. | Delivered |
| OM-PTY-02 | Orders referencing a missing or invalid customer, billing account, or site are rejected at intake. | Partial — reference resolution with explicit reporting delivered; intake rejection Planned |
| OM-PTY-03 | At intake, the OM resolves each reference and stores an immutable order snapshot. | Partial — resolution delivered; immutable per-version snapshot Planned |
| OM-PTY-04 | The OM maintains a read-only local projection synchronized via master TMF event subscriptions, with scheduled reconciliation and drift alerting. | Partial — pull sync delivered; event subscription, reconciliation and drift alerting Planned |
| OM-PTY-05 | Service address changes after capture do not alter the snapshot; differences are flagged to the PM for action. | Planned |
| OM-PTY-06 | Contacts MAY be created and updated during enrichment, and site enrichment attributes MAY be updated, always through the abstract APIs; the projection updates from the resulting events. | Planned |
| OM-PTY-07 | New sites required by in-flight changes (e.g., move, add site) are created through the abstract API with a serviceability check before the order proceeds. | Planned |
| OM-PTY-08 | Serviceability checks and refreshes use the abstract TMF645 API. | Planned |
| OM-PTY-09 | Master merges and deactivations MUST update references on open orders. | Planned |
| OM-PTY-10 | Contact PII: store minimum fields required, encrypt, apply retention rules, exclude from logs. | Planned |
| OM-PTY-11 | Writes MUST be idempotent with duplicate detection. | Delivered (platform-wide command idempotency) |
| OM-PTY-12 | **Internationalization:** country codes per ISO 3166-1, site time zones per the IANA time zone database (used for scheduling and SLA dates), phone numbers per E.164, and country-specific address formats. Fulfillment and billing routing by country uses capability routing (OM-FUL-02). | Planned |
| OM-PTY-13 | Party roles (bill-to, ship-to, service site, contact roles) use TMF `relatedParty` / `place` roles from a governed list. | Partial — role projection delivered; governed list Planned |

#### Data Hygiene Principles

| ID | Requirement | Status |
|---|---|---|
| OM-DAT-01 | OM-generated identifiers are opaque, immutable, and globally unique. No embedded meaning or source prefixes. | Delivered (UUID primary keys) |
| OM-DAT-02 | The OM maintains a cross-reference of external identifiers per entity and per system (TMF `externalIdentifier`). | Planned |
| OM-DAT-03 | Each field has one meaning. Identifiers and display labels are separate fields. | Delivered (convention) |
| OM-DAT-04 | No sentinel values (e.g., placeholder dates). Unknown or pending states are explicit statuses. | Delivered (convention) |

### 2.4 Installed Base

| ID | Requirement | Status |
|---|---|---|
| OM-INV-01 | The OM MUST NOT own product inventory. It calls an abstract TMF637 service. | Delivered |
| OM-INV-02 | **Write** the installed base on site activation. | Delivered |
| OM-INV-03 | **Read** the installed base for change, move, suspend/resume, and disconnect orders. | Planned |
| OM-INV-04 | All changes to live services are new orders against inventory (`modify` / `delete`), never edits to the original order. | Planned |
| OM-INV-05 | Inventory writes MUST be idempotent, with fallout handling and reconciliation. | Delivered |
| OM-INV-06 | Resource characteristics declared in the catalog (e.g., serial numbers, device identifiers, IP addresses, telephone numbers) are captured from fulfillment and written to inventory (TMF637 / TMF639). | Partial — resource updates delivered; catalog-declared capture Planned |
| OM-INV-07 | Resource updates arriving after activation are accepted with source and audit; the latest accepted value is current. | Planned |

#### Delivered inventory-sync behavior (not stated in the stakeholder draft)

| ID | Requirement | Status |
|---|---|---|
| OM-INV-10 | Inventory updates are applied to the source of truth; the local projection reflects confirmed inventory state only. | Delivered |
| OM-INV-11 | Update instructions are TMF630-style resources with a defined state machine, accepted over sync and async entry with one idempotent handler. | Delivered |
| OM-INV-12 | The source of truth is assigned per inventory type and switchable without a deploy. | Delivered |
| OM-INV-13 | Cancellation before dispatch cancels the update; after the point of no return, termination is instructed. | Delivered |
| OM-INV-14 | Inventory state is visible to order and project views; state changes are announced as events. | Delivered |

---

## 3. Catalog & Decomposition

### 3.1 Catalog Ownership

> **Design divergence (see §12):** the stakeholder draft assumes the OM synchronizes its catalog from an enterprise catalog. The delivered platform's catalog **is** the system of record: product and service specifications, decomposition rules and fulfillment patterns are authored and governed in the platform, with no enterprise-catalog sync. OM-CAT-10/11 are recorded as divergent, not silently dropped.

| Data | Mastered In | OM Treatment |
|---|---|---|
| Product offering, product specification, commercial characteristics | Platform catalog (delivered) / enterprise catalog (draft assumption) | Authored in the platform; versioned |
| CFS, RFS, resource specifications | Platform catalog | Authored by service designers |
| Archetype, modifiers, characteristic mappings, capability routing, dependencies, milestones, lead times, enrichment checklist, in-flight change matrix, PONR, inventory mapping | OM | Authored by product ops in the UI (mostly Planned) |
| Billing identifiers | Biller / catalog | Referenced or synchronized (Planned) |

| ID | Requirement | Status |
|---|---|---|
| OM-CAT-10 | Synchronize from the enterprise catalog via TMF620 / TMF633 / TMF634 events, with scheduled pull as fallback. | **Open — divergence D1** (§12): the platform catalog is the system of record; no enterprise-catalog sync is delivered or planned |
| OM-CAT-11 | Mastered fields MUST NOT be editable in the OM. | **Open — divergence D1** |
| OM-CAT-12 | Product ops configure all OM-mastered data through a UI; no code changes required. | Partial — catalog APIs delivered; full configuration UI Planned |
| OM-CAT-13 | Catalog entries are versioned with effective dates. In-flight orders remain on the version they started with. | Partial — versioning delivered; effective dates Planned |
| OM-CAT-14 | Configuration is validated before publish (e.g., missing mapping, capability with no adapter, missing billing ID, circular dependency). | Partial — pattern dry-run gate delivered; full validation Planned |
| OM-CAT-15 | Configuration is promoted across environments (dev → test → prod) with approval and rollback. | Planned |
| OM-CAT-16 | Product ops can dry-run a new product end to end in a sandbox with simulated adapters before publishing. | Partial — pattern dry-run gate delivered; end-to-end sandbox Planned |
| OM-CAT-17 | All configuration changes are audited (who, what, when, prior value). | Partial — registry changes audited; catalog audit Planned |
| OM-CAT-18 | Retired catalog versions remain valid for installed base and change/disconnect orders but are blocked for new sales. | **Resolved — divergence D2** (§12): decided by the human 2026-12-12 in favor of this requirement. Retired citations are accepted for order-item actions `modify`/`delete` and rejected with a TMF 400 for `add`/`noChange`. In delivery via change `allow-retired-versions-for-lifecycle-orders` (roadmap #28); decision record: board thread m-1467 |
| OM-CAT-19 | Operational reference data (vendors, access providers, reason codes, milestone and jeopardy codes) is maintained by operations without a code release. Catch-all values (e.g., "Generic", "Unknown") are not permitted. | Planned |

#### Delivered catalog behavior (not stated in the stakeholder draft)

| ID | Requirement | Status |
|---|---|---|
| OM-CAT-30 | Product specifications follow TMF620/TMF630 conventions, are versioned, and lifecycle transitions (draft → test → active → retired) are enforced; lifecycle changes are published as events. | Delivered |
| OM-CAT-31 | Characteristic definitions are typed and validated. | Delivered |
| OM-CAT-32 | Product specifications link to service specifications; service specifications reference fulfillment patterns; decomposition rules map product specs to service specs, are versioned, deterministically selected, and support per-site multiplicity. | Delivered |
| OM-CAT-33 | Catalog mutations require the catalog-manager / service-designer roles; duplicate creation requests return the original result. | Delivered |

### 3.2 Decomposition

| ID | Requirement | Status |
|---|---|---|
| OM-CAT-01 | Map product offering / product specification → customer-facing services (CFS) → fulfillment flow → billing identifiers, driven by catalog configuration. | Partial — product→service→pattern delivered; billing identifier mapping Planned |
| OM-CAT-02 | Each product specification MUST declare its archetype and modifiers. | Planned |
| OM-CAT-03 | The catalog MUST declare cross-product dependencies (e.g., a managed service requires an underlay connectivity product) so orchestration sequences them automatically. | Planned |
| OM-CAT-04 | The catalog MUST define, per archetype and modifier combination: milestones, task lead times, point-of-no-return milestone, permissible in-flight changes, and lifecycle-action behavior. | Planned |
| OM-CAT-05 | Lead times MUST support conditional rules over modifiers (example: on-net + construction = 30 days; off-net + construction = 50; off-net no construction = 15; on-net no construction = 10). | Planned |
| OM-CAT-06 | Billing start dates across dependent products MUST be alignable (e.g., no managed-service billing before underlay is live). | Planned |
| OM-CAT-07 | Characteristic mappings (offer → CFS/RFS → adapter payload → billing payload → inventory) are configuration, not code. | Partial — hub mappings delivered; full chain Planned |
| OM-CAT-08 | Characteristics are flagged in the catalog as price-impacting or not. Non-price-impacting characteristics MAY be edited during enrichment without requote. Default value precedence: order input, then catalog default. | Planned |
| OM-CAT-09 | Automated contract tests MUST verify every mapped characteristic reaches each target payload; unmapped characteristics are reported before publish. | Planned |
| OM-CAT-20 | Order items MAY declare dependency gates: an item waits until a related item reaches a configured milestone, and configured data (e.g., dates, addresses) passes across. Modeled via TMF622 `productOrderItemRelationship`. | Partial — relationships exposed; gates Planned |
| OM-CAT-21 | Default characteristic values MAY be set at rollout group level and inherited by its sites (e.g., kit, cutover responsibility, monitoring enrollment). | Planned |

#### Delivered decomposition behavior (TMF641)

| ID | Requirement | Status |
|---|---|---|
| OM-DEC-01 | Product orders are decomposed into service orders (TMF641) using the decomposition rules, per site. | Delivered |
| OM-DEC-02 | Decomposition is idempotent under redelivery. | Delivered |
| OM-DEC-03 | Decomposition failures are reported, not silent; catalog unavailability fails decomposition cleanly. | Delivered |
| OM-DEC-04 | Product order revisions propagate to service orders before PONR; cancellation propagates to service orders. | Delivered |
| OM-DEC-05 | Service order state machine follows TMF641 and publishes events; retrieval follows TMF630; commands require service-ordering authorization. | Delivered |

### 3.3 Canonical Data Model

Workflows, manual tasks, inventory, and billing operate only on canonical, vendor-neutral schemas. Adapters translate between canonical and vendor schemas. This is what allows a manual task and an automated adapter to be interchangeable (Section 10.1, Scenario B0).

| ID | Requirement | Status |
|---|---|---|
| OM-CDM-01 | Canonical schemas for product, service, resource, inventory, billing, party, site, and appointment entities are based on TMF Open API schemas and the TMF Information Framework (SID). | Planned |
| OM-CDM-02 | Each archetype defines a canonical characteristic set per capability: required inputs and required outputs (e.g., Managed Hardware + Service activation outputs: device serial, device model, management network ID, activation date). | Planned |
| OM-CDM-03 | Vendor-specific data is carried only as declared extensions (TMF `@type` / `@schemaLocation`), never in canonical fields, and never required by workflows. | Planned |
| OM-CDM-04 | Adapters MUST map canonical inputs to vendor requests and vendor responses to canonical outputs. Contract tests (OM-TTM-05) verify every required output is produced. | Planned |
| OM-CDM-05 | Manual adapter task forms are generated from the capability's canonical schema. Required outputs MUST be entered and validated before the task can be closed. | Planned |
| OM-CDM-06 | Inventory writes and billing events are built only from canonical data, so they are identical whether a capability ran manually or automatically. | Planned |
| OM-CDM-07 | Canonical schemas are versioned and governed; changes are backward compatible within a major version, and archetype owners approve changes. | Planned |

### 3.4 Fulfillment Patterns (delivered)

| ID | Requirement | Status |
|---|---|---|
| OM-PAT-01 | Fulfillment patterns are **data-defined workflow templates** attached to service specifications: steps can call a system, wait for an event/callback, fan out per site, run a manual task, require approval, wait on a timer, or compensate. | Delivered |
| OM-PAT-02 | Every step carries retry, timeout and **PONR** policies; jeopardy is raised on timers. | Delivered |
| OM-PAT-03 | Pattern lifecycle with a **dry-run gate**: a pattern must dry-run (preview the plan without side effects) before publication; only published patterns may be referenced. | Delivered |
| OM-PAT-04 | Patterns are versioned and immutable once referenced; pattern changes are published as events. | Delivered |
| OM-PAT-05 | Step kinds carry the fields their kind requires; compensation steps undo earlier steps. | Delivered |
| OM-PAT-06 | Pattern mutations require the service-designer role; duplicate pattern creation returns the original result. | Delivered |

### 3.5 Orchestration (in pipeline)

| ID | Requirement | Status |
|---|---|---|
| OM-ORC-01 | An orchestration plan (dependency graph of plan items) is built from decomposition + patterns and stored; each plan item runs as its own durable execution coordinated by events — no execution lives at order level, so orders can stay open longer than one year. | Planned (in pipeline) |
| OM-ORC-02 | Waits use callbacks with polling fallback and a one-year guardrail (state persisted, execution restarted). | Planned (in pipeline) |
| OM-ORC-03 | PONR governs cancellation and amendment of plan items: items before PONR get a control callback (cancel/amend); items past PONR get follow-on items or the amendment is rejected. | Planned (in pipeline) |
| OM-ORC-04 | Jeopardy is raised on timers and visible; failed items become fallout with human actions (retry, skip, compensate). | Planned (in pipeline) |
| OM-ORC-05 | Status for UIs comes from event-fed projections, never from querying executions. | Planned (in pipeline) |

---

## 4. Archetypes & Modifiers

An archetype is defined by its **fulfillment pattern**, not its commercial components. All of §4 is **Planned**; the platform's fulfillment-pattern DSL (§3.4) is the mechanism through which archetypes are expressed.

### 4.1 Archetypes

| Archetype | Fulfillment Pattern | Examples |
|---|---|---|
| **Shared Connectivity** | Serviceability → equipment ship/install → activate → test | Business Internet, satellite backup, cellular backup, managed broadband |
| **Dedicated Connectivity** | Site survey → design → cost approval → build/construction → off-net partner order → turn-up/test → handoff | Ethernet (EDI, E-Line, E-LAN), dark fiber, wavelength |
| **Managed Hardware + Service** | Model selection → staging/config → ship → install → vendor cloud onboarding → license activation | SD-WAN, WLAN, UTM, security cameras, managed switches |
| **Unified Communications** | Number reservation → porting (LNP) → E911 registration → directory/CNAM → user/device provisioning → device ship → port activation | Business voice, SIP trunking, UC with numbers |
| **Pure Service** | Provision tenant/license → configure → activate | Cloud security, DDoS protection, managed DNS, cloud licenses, collaboration seats, OTT |
| **Professional Services** | SOW milestones → resource assignment → delivery → acceptance | Custom SOW work, migrations, project services |

### 4.2 Modifiers

| Modifier | Values | Effect |
|---|---|---|
| Site-bound | Yes / No | Enables address validation, site enrichment, tech scheduling |
| Equipment ownership | Rental / BYO / Purchase | Toggles ship, return, and equipment inventory steps |
| Delivery | On-net / Off-net / Partner / External (customer-provided) | Inserts partner ordering steps; External records the third-party circuit and documents with no ordering step; affects lead time |
| Build required | Yes / No | Inserts ROE, construction, cost approval; affects lead time |
| Billing model | Flat recurring / Tiered / Per-seat / Usage / One-time / Milestone | Determines billing payload and trigger timing |
| Install | Self / Pro / Takeover (existing device) / None | Toggles tech dispatch |
| High availability | Yes / No | Duplicates equipment and service steps |
| Quantity / seat | Quantity, min/max cardinality | Per-unit provisioning and billing |

### 4.3 Governance

| ID | Requirement | Status |
|---|---|---|
| OM-ARC-01 | New archetypes require a distinct fulfillment pattern. Variations MUST be expressed as modifiers, optional steps, or extension points. | Planned |
| OM-ARC-02 | Custom flows MUST be composed from existing archetype steps, not authored free-form. | **Open — divergence D3** (§12): the delivered pattern designer allows free-form composition; archetype-step composition is a governance constraint to decide |
| OM-ARC-03 | Bundles spanning multiple archetypes MUST be orchestrated with declared dependencies. | Planned |

---

## 5. Fulfillment & Adapters

### 5.1 Capability Model

| ID | Requirement | Status |
|---|---|---|
| OM-FUL-01 | Archetype workflows invoke abstract **capabilities** (e.g., `provisionDevice`, `activateService`, `assignLicense`, `portNumbers`), never vendor APIs directly. | Planned |
| OM-FUL-02 | A **capability registry** resolves each capability call to an adapter using order context (vendor, product spec, region, customer, etc.). Routing is configuration, deterministic, and auditable. | Planned |
| OM-FUL-03 | Onboarding a new vendor for an existing archetype MUST require only a new adapter and routing configuration — no new workflow. | Partial — live system onboarding without deploy delivered; capability-level routing Planned |
| OM-FUL-04 | Adapter contracts MUST support multi-step, asynchronous, long-running, callback, and polling interactions. | Partial — hub transports delivered (REST sync, REST+webhook callback, async queue, polling); capability contract Planned |
| OM-FUL-05 | Adapter generation from OpenAPI specs (including AI-assisted) MAY be used as an onboarding accelerator, with human approval of semantic mappings. It is not a runtime behavior. | Planned |
| OM-FUL-06 | Every capability MUST define a compensating (undo) action or an explicit manual-cleanup fallback. | Partial — compensation steps in the pattern DSL delivered; capability-level Planned |
| OM-FUL-07 | **Throttling:** rate, burst, and queue limits are configurable per adapter. Requests over the limit queue durably; workflows pause and resume rather than block. Queue depth is alerted. | Partial — rate limiting delivered; durable queueing, pause/resume and queue-depth alerting Planned |
| OM-FUL-08 | **Partial success:** capabilities handling multiple items record per-item results and retry only failed items, keeping attempt history. | Planned |
| OM-FUL-09 | **Mandatory acknowledgment:** every asynchronous call MUST receive a callback or polled result within a configured timeout, or it raises fallout. No fire-and-forget. | Partial — callback+polling fallback in the pattern model; enforcement Planned |
| OM-FUL-10 | Appointment scheduling, rescheduling, and cancellation use a scheduling capability based on TMF646 Appointment. Every date change is retained with a reason code from reference data; reschedule windows are adapter-specific. | Planned |

### 5.2 Delegated Fulfillment

| ID | Requirement | Status |
|---|---|---|
| OM-DEL-01 | Fulfillment MAY be delegated to external systems via TMF622 / TMF641 / TMF652. | Partial — delegation through registered systems delivered; TMF652 southbound Planned |
| OM-DEL-02 | Delegated systems MUST send TMF state-change events, or the adapter MUST poll as a fallback. | Partial — callback+poll transports delivered; TMF event mapping Planned |
| OM-DEL-03 | External states MUST be mapped to canonical OM states and archetype milestones. | Planned |
| OM-DEL-04 | Delegated systems MUST support TMF cancel requests, or the OM inserts a manual task. | Planned |

### 5.3 Fallout & Jeopardy

| ID | Requirement | Status |
|---|---|---|
| OM-FAL-01 | Support automated retries, compensation, manual-task insertion, and resume-after-fix. | Partial — retry/timeout/compensation policy in the pattern DSL delivered; runtime execution Planned |
| OM-FAL-02 | Dedicated fallout queues for billing and inventory write-back failures. | Delivered (billing-bridge and inventory-sync fallout) |
| OM-FAL-03 | Jeopardy is raised when a forecast date exceeds the committed date or an item is held/rejected. | Partial — timer-based jeopardy in the pattern model; forecast-vs-committed derivation Planned |

### 5.4 Integration Hub (delivered)

| ID | Requirement | Status |
|---|---|---|
| OM-HUB-01 | A system registry (TMF630-style) holds, per external system: endpoint, auth type (API key, OAuth2 client credentials, basic), secret reference, timeouts, retry policy, rate limit and health check. | Delivered |
| OM-HUB-02 | Generic connector transports: REST sync, REST + webhook callback, async queue, and polling. New transports are plug-ins. | Delivered |
| OM-HUB-03 | Mappings translate between TMF models and system payloads (JSONata templates), editable in the UI. | Delivered |
| OM-HUB-04 | **Live onboarding without a code deploy:** register a system → upload its OpenAPI → propose mappings → test call → bind to a workflow step → run an order. Switching a registry entry from a simulator to a live URL works with no deploy. | Delivered |
| OM-HUB-05 | SSRF guard: outbound calls only to registered, validated hosts; no private, link-local or metadata IP ranges. | Delivered |
| OM-HUB-06 | Callbacks are authenticated (HMAC signature or OAuth token) and correlated. | Delivered |
| OM-HUB-07 | Registry entries declare endpoint, authentication, operations and policies; registry changes are versioned and audited; health checks monitor registered systems. | Delivered |
| OM-HUB-08 | Simulators mimic vendor systems with configurable latency, failure rate, callback delay and scripted scenarios; scenario and configuration changes need no deployment. (Demonstration mechanism, not a requirement — see §0.) | Delivered |

---

## 6. Billing

| ID | Requirement | Status |
|---|---|---|
| OM-BIL-01 | Billing is the final fulfillment step, triggered **per site** on child order completion (event-driven, not daily batch). | Partial — charge start on activation delivered; per-site child-order trigger Planned |
| OM-BIL-02 | The OM calls a single abstract TMF billing API; biller routing is determined behind that abstraction. | Partial — **divergence D4** (§12): a single biller is delivered behind the abstraction; multi-biller routing is not |
| OM-BIL-03 | Billing identifiers returned MUST be written back to the order. | Planned |
| OM-BIL-04 | Billing calls MUST be idempotent with reconciliation. | Delivered |
| OM-BIL-05 | An optional **billing hold** MAY be configured per product or customer, released manually by a PM. Auto-billing is the default. | Planned |
| OM-BIL-06 | "Fulfilled but not billed" MUST be a tracked KPI. | Planned |
| OM-BIL-07 | The milestone that starts billing is configured per archetype and modifiers (e.g., activation, customer sign-off). | Planned |
| OM-BIL-08 | Billing events carry explicit start and stop dates. Stop dates are never inferred from request dates. Backdating requires authorization and is audited. | Planned |
| OM-BIL-09 | Billing holds (OM-BIL-05) MAY apply to one site, all services at a site, or a named group of sites; all such cases use the same hold mechanism. | Planned |
| OM-BIL-10 | One-time charges (e.g., field work, closeout) are one-time product order items priced upstream. The OM does not calculate them. | Planned |

#### Delivered billing-bridge behavior (not stated in the stakeholder draft)

| ID | Requirement | Status |
|---|---|---|
| OM-BIL-20 | Charge start is instructed on activation; charge stop on cancellation or termination. | Delivered |
| OM-BIL-21 | Billing state is tracked per order item. | Delivered |
| OM-BIL-22 | Duplicate billing instructions are idempotent. | Delivered |
| OM-BIL-23 | Billing failures raise fallout with bounded retries. | Delivered |
| OM-BIL-24 | Billing state changes are announced as events. | Delivered |

---

## 7. Order Lifecycle

### 7.1 Lifecycle Actions

Each archetype MUST define behavior for:

| Action | TMF Representation | Status |
|---|---|---|
| Add | `add` | Delivered |
| Change | `modify` against inventory | Planned |
| Move | Coordinated `delete` (old site) + `add` (new site) | Planned |
| Suspend / Resume | `modify` with product status change (e.g., non-pay, seasonal) | Planned |
| Soft disconnect | Disconnect with grace period before equipment recovery and final billing | Planned |
| Disconnect | `delete` against inventory | Planned |
| Cancel | `CancelProductOrder` (pre-activation only) | Delivered |

### 7.2 In-Flight Changes & Point of No Return

| ID | Requirement | Status |
|---|---|---|
| OM-LIF-01 | **Soft PONR:** a configurable milestone per archetype + modifiers (e.g., install scheduled). Changes after it require approval and may incur a charge. | Planned |
| OM-LIF-02 | **Hard PONR:** site activation. After it, only change or disconnect orders against inventory are permitted. | Planned |
| OM-LIF-03 | PONR state per order item MUST be exposed to ordering channels. | Planned |
| OM-LIF-04 | Each archetype MUST define a matrix of permissible in-flight changes per characteristic, with per-component actions (`add` / `modify` / `noChange` / `delete`). | Planned |
| OM-LIF-05 | Cancellation before activation MUST execute compensation: deprovision, release reserved resources, cancel appointments, cancel delegated orders. | Partial — cancellation flow and compensation steps in the pattern model delivered; full compensation Planned |
| OM-LIF-06 | **The OM does not price.** Price-impacting changes route to the pricing system for requote (TMF648) and return as a revised TMF622 order. The OM may initiate the request. | Planned |
| OM-LIF-07 | Non-price-impacting changes (contacts, dates, site details) may be edited directly by PMs. | Planned |
| OM-LIF-08 | Changes pre-priced in the agreement price list MAY bypass requote but MUST record authorization. | Planned |
| OM-LIF-09 | Unreleased sites are revised in place; released sites use in-flight change; live sites use change orders. | Planned |
| OM-LIF-10 | PONR is evaluated per order item, so components of one order (e.g., connectivity and managed service) may differ. | Partial — per-step PONR in the pattern model delivered; per-item exposure Planned |
| OM-LIF-11 | The allowed actions (modify, cancel, reschedule) per order item MUST be exposed to channels and the UI, not only the PONR flag. | Planned |
| OM-LIF-12 | Changes that produce no service-level difference (e.g., term or price renewal) generate no technical orders; only billing and inventory are updated. | Planned |

---

## 8. Project Management Module

Users: internal Project Managers and Program Managers.

### 8.1 Roles & Assignment

| ID | Requirement | Status |
|---|---|---|
| OM-PM-01 | Personas: Project Manager, Program Manager (oversees multiple PMs), Admin (unrestricted reassignment). | Partial — PM and Admin delivered; Program Manager Planned |
| OM-PM-02 | New projects land in an unassigned queue for the default PM group. | Planned |
| OM-PM-03 | Project assignment modes: self-assign, manual (by Program Manager), automatic (rules, e.g., by customer), transfer. | Planned |
| OM-PM-04 | Tasks default to the project's PM and are reassignable by authorized users. | Planned |
| OM-PM-05 | Read-only project visibility for other internal users. | Planned |
| OM-PM-06 | Project attributes: scope, priority (Low/Medium/High), description, dates, status. | Partial — core attributes delivered |

### 8.2 Sales-to-Operations Handoff

| ID | Requirement | Status |
|---|---|---|
| OM-PM-10 | Configurable handoff checklist gating execution. | Planned |
| OM-PM-11 | Document attachment at project and site level (SOW, BoM, MSA, handoff form) via TMF667 Document: typed, versioned, with file-type and size restrictions. | Planned |
| OM-PM-12 | Required document types per archetype are configuration and gate the handoff checklist. | Planned |
| OM-PM-13 | Notes on order, site, and project use an enterprise notes service if available; otherwise a single generic notes entity. | Planned |

### 8.3 Site Enrichment & Readiness

| ID | Requirement | Status |
|---|---|---|
| OM-PM-20 | Each site stores a **readiness state** (e.g., Awaiting Enrichment, Ready, Released). Fulfillment status is **derived** from child order items. | Planned |
| OM-PM-21 | Enrichment is a configurable checklist per archetype that gates release: address validation, serviceability, survey, contacts, access windows, ROE, permits, site agreements, product parameters. | Planned |
| OM-PM-22 | Serviceability and survey results carry a validity period (default 90 days, configurable); expired results block release. | Planned |
| OM-PM-23 | Serviceability refresh, single and bulk; PM selects a new option with the customer. | Planned |
| OM-PM-24 | Multiple product orders per site, linked by dependencies (no single-service-group restriction). | Planned |

### 8.4 Rollout Groups & Releases

| ID | Requirement | Status |
|---|---|---|
| OM-PM-30 | Rollout groups are planning/ownership groupings that become sub-projects; each may have its own PM. | Planned |
| OM-PM-31 | Grouping is rules-based (access type, build type, city/state, priority, due date, serviceability) or manual. | Planned |
| OM-PM-32 | Releases are execution batches within a rollout group; one group may have many releases. | Planned |
| OM-PM-33 | Each released site produces a child TMF622 order. | Planned |
| OM-PM-34 | Each site rollout plan derives from an archetype template and may be customized per site (added tasks, dates, dependencies). | Planned |

### 8.5 Tasks

| ID | Requirement | Status |
|---|---|---|
| OM-PM-40 | Ad hoc tasks. | Delivered (RAID and tasks manageable) |
| OM-PM-41 | Recall, bypass, and transfer tasks. | Planned |
| OM-PM-42 | "My follow-ups" view at project, task, and ad hoc task level. | Planned |
| OM-PM-43 | Overdue-task reporting. | Planned |

### 8.6 Scheduling

| ID | Requirement | Status |
|---|---|---|
| OM-PM-50 | Tech scheduling occurs natively in the PM module or in the external fulfillment tool. | Partial — appointments (TMF646) in pipeline |
| OM-PM-51 | Externally scheduled appointment status MUST flow back as events for a single PM view. | Planned |

### 8.7 Dates, Milestones & SLA

| Date | TMF Field | Owner | Use |
|---|---|---|---|
| Requested | `requestedCompletionDate` | Customer | Informational; customer-experience KPIs |
| Committed (FOC) | `expectedCompletionDate` | OM operator | **SLA basis** |
| Planned / Forecast | OM-internal | Computed; PM override | At Risk = forecast > committed |
| Actual | `completionDate` | System | Performance reporting |

| ID | Requirement | Status |
|---|---|---|
| OM-PM-60 | Lead time is the SLA fallback until a committed date is set. | Planned |
| OM-PM-61 | Site lead time = maximum lead time of its products (respecting dependencies). | Planned |
| OM-PM-62 | Task schedules are **dependency-driven**; slippage recomputes downstream forecasts. | Planned |
| OM-PM-63 | Each archetype declares its milestone set with modifier conditions (e.g., Cost Approval, ROE, Construction apply only to build-required / off-net). | Planned |
| OM-PM-64 | Every milestone tracks planned and actual start/end dates. | Partial — milestones carry dates; planned/actual pairs Planned |
| OM-PM-65 | Derived statuses: At Risk (configurable window, default 10 days), Overdue, Jeopardy (held), Rejected. | Partial — jeopardy roll-up in pipeline; full derivation Planned |
| OM-PM-66 | Construction cost approval is a configurable gate that blocks fulfillment until approved. | Planned |

### 8.8 Dashboards & Reporting

| ID | Requirement | Status |
|---|---|---|
| OM-PM-70 | Drill-down hierarchy: **Customer → Project → Site → Service**. | Planned |
| OM-PM-71 | Every metric MUST drill down to the underlying sites and services. | Planned |
| OM-PM-72 | Site view separates underlay delivery status from managed service status. | Planned |
| OM-PM-73 | KPIs: jeopardy, pending install, overdue, rejected, pending ROE, pending construction, fulfilled-not-billed, PM performance, customer SLA performance. | Planned |
| OM-PM-74 | Process-friction analytics: aggregate milestone durations across projects (e.g., ROE, shipping delays). | Planned |
| OM-PM-75 | Filtering, CSV/PDF export. | Partial — status report export in pipeline |
| OM-PM-76 | Tables, filters, and drill-down first. Charts (Gantt, calendar, heatmaps) are later-phase and must scale to 10,000 sites. | Partial — Gantt in pipeline |

### 8.9 Notifications

| ID | Requirement | Status |
|---|---|---|
| OM-PM-80 | A shared, event-driven notification service (in-app and email). | Planned |
| OM-PM-81 | Events include: jeopardy, at risk, overdue, task due, PO sent, milestone reached. | Planned |
| OM-PM-82 | Customer-facing communications are sent by an enterprise messaging platform (TMF681) triggered by OM events. | Planned — **aligned** with the platform's event model (§12, D5) |

### 8.10 Project Closure

| ID | Requirement | Status |
|---|---|---|
| OM-PM-90 | Configurable closure checklist (customer acceptance, supplier invoice clearance, final drawings, delivery report). | Planned |
| OM-PM-91 | Customer acceptance capture and archiving. | Planned |

### 8.11 Audit

| ID | Requirement | Status |
|---|---|---|
| OM-PM-95 | Full audit trail and history at order, item, site, and task level. | Planned (security-relevant operations audited today) |

### 8.12 Delivered project-management core (not stated in the stakeholder draft)

| ID | Requirement | Status |
|---|---|---|
| OM-PM-96 | Customer projects aggregate orders per site and are created and fed from accepted orders; the API follows TMF630 conventions. | Delivered |
| OM-PM-97 | Milestones carry dates and roll up jeopardy; project state changes are announced as events. | Delivered (jeopardy roll-up extended in pipeline) |
| OM-PM-98 | Project data is scoped to assigned customers (a PM sees only their assigned customers' projects). | Delivered |
| OM-PM-99 | RAID and tasks are manageable. | Delivered |
| OM-PM-100 | Status reports are generated from live data. | Delivered (extended in pipeline) |

---

## 9. Bulk Operations

| ID | Requirement | Status |
|---|---|---|
| OM-BLK-01 | Bulk operations are first-class asynchronous jobs: import, enrich, group, release, reschedule, cancel, serviceability refresh. | Planned |
| OM-BLK-02 | Available via UI (file import/export) and API, backed by the same job engine. | Planned |
| OM-BLK-03 | Per-row validation, partial success, and downloadable error reports. | Planned |

---

## 10. Non-Functional

> Numeric targets are **proposed** and must be validated with business, operations, and architecture. NFRs are not standalone build changes; functional NFR-adjacent items belong to their functional changes.

### 10.1 Time to Market

| Scenario | Example | Change Type | Target |
|---|---|---|---|
| **A. New product, existing vendor** | New SD-WAN tier | Configuration only, no deployment | ≤ 5 business days |
| **B. New vendor, existing archetype** | Second vendor for the same archetype | Configuration + one adapter | ≤ 6 weeks |
| **B0. New vendor, adapter not yet built** | Same as B, before the adapter ships | Configuration only; vendor-specific steps run as manual tasks | ≤ 5 business days |
| **C. New archetype** | New fulfillment pattern | Design + build | Rare; governed by OM-ARC-01 |

| ID | Requirement | Status |
|---|---|---|
| OM-TTM-01 | Scenario A MUST require no code and no deployment. New products appear automatically in order capture, workflow, PM module, order status, and billing integration. | Partial — catalog-driven ordering delivered; full chain Planned |
| OM-TTM-02 | Scenario B MUST require only an adapter implementing the archetype's capability contract plus routing configuration. No workflow changes. | Partial — live onboarding without deploy delivered; capability contract Planned |
| OM-TTM-03 | Adapters MUST implement every capability the archetype uses across all lifecycle actions (add, change, suspend/resume, cancel/compensate, disconnect), not activation only. | Planned |
| OM-TTM-04 | Provide an adapter SDK: capability contracts, reference adapter, contract test suite, and simulator. | Planned |
| OM-TTM-05 | Adapters MUST pass the archetype contract test suite before being routable in production. | Planned |
| OM-TTM-06 | Product onboarding checklist in the UI tracks completion of all required configuration (OM-CAT-14). | Planned |
| OM-TTM-07 | Measure and report lead time from catalog sync to first order in production. | Planned |
| OM-TTM-08 | **Order-to-bill with identifiers only.** A product mapped to an existing archetype MUST be orderable end to end (capture → fulfillment → inventory → billing) using only catalog configuration: product offering/spec IDs, service spec IDs, and billing IDs, provided those IDs already exist in the inventory and billing systems. No code, no deployment, no new workflow. | Partial — the delivered chain is catalog-driven; end-to-end identifier-only ordering Planned |
| OM-TTM-09 | **Manual adapter fallback.** Every capability MUST have a generic manual adapter. When routing finds no automated adapter for a product or vendor, the capability is executed as a manual task carrying the order's characteristics; completion data (e.g., serial numbers, circuit IDs) is captured through the task and the workflow continues unchanged. | Planned |
| OM-TTM-10 | Inventory write (TMF637) and billing (abstract billing API) steps MUST remain automated in Scenario B0, driven by the mapped IDs and generic characteristic pass-through. | Planned |
| OM-TTM-11 | Switching a product from the manual adapter to an automated adapter is a routing configuration change with an effective date. In-flight orders keep their routing; no workflow or catalog rework is required. | Planned |
| OM-TTM-12 | Products running on manual adapters are reported (volume, task aging, manual effort) so adapter build priority is data-driven. | Planned |
| OM-TTM-13 | Manual vs. automated routing is resolved **per capability**, not per product. Only capabilities lacking an automated adapter for the vendor fall back to manual; shared capabilities (shipping, scheduling, inventory, billing) stay automated. | Planned |

Onboarding configuration checklist (Scenario A/B):

1. Product offering, product spec
2. CFS / RFS / resource specs
3. Billing identifiers (must exist in the biller)
4. Archetype and modifiers
5. Characteristic mappings
6. Capability routing rule
7. Dependencies (e.g., underlay)
8. Equipment models and staging profiles
9. Milestones and lead-time rules
10. Enrichment checklist
11. In-flight change matrix and PONR
12. Inventory mapping
13. Adapter (Scenario B only)

> External dependency: time to market is bounded by the pricing system (offer and price) and biller (billing ID setup) lead times, which the OM does not control.

### 10.2 Scale

| ID | Requirement | Target (proposed) |
|---|---|---|
| OM-NFR-01 | Sites per customer / project | 25,000 (design); 10,000 typical large |
| OM-NFR-02 | Product orders per site | Up to 20 |
| OM-NFR-03 | Concurrent active projects | 10,000 |
| OM-NFR-04 | Active sites in fulfillment (platform-wide) | 1,000,000 |
| OM-NFR-05 | Order submissions | 50,000 / day sustained; 5× peak |
| OM-NFR-06 | Workflow task instances | 100 million active |
| OM-NFR-07 | Catalog size | 5,000 product specifications; 50 adapters |
| OM-NFR-08 | Horizontal scalability with no single-tenant bottleneck; one large customer MUST NOT degrade others. | — |

### 10.3 Performance

| ID | Requirement | Target (proposed) |
|---|---|---|
| OM-NFR-10 | TMF622 order acceptance (synchronous) | p95 ≤ 1 s |
| OM-NFR-11 | Order status query | p95 ≤ 500 ms |
| OM-NFR-12 | PM dashboard / list views (up to 25,000 sites) | p95 ≤ 3 s |
| OM-NFR-13 | Drill-down navigation | p95 ≤ 2 s |
| OM-NFR-14 | Event propagation to PM read model and notifications | p95 ≤ 30 s |
| OM-NFR-15 | Bulk import / bulk action of 10,000 rows | Validated ≤ 2 min; processed ≤ 15 min; progress visible |
| OM-NFR-16 | Catalog sync from enterprise catalog | ≤ 15 min (moot under divergence D1) |
| OM-NFR-17 | PM views served from a purpose-built read model, not live workflow-engine queries. | — |

### 10.4 Availability & Resilience

| ID | Requirement | Target (proposed) |
|---|---|---|
| OM-NFR-20 | Order capture and status APIs | 99.95% |
| OM-NFR-21 | PM module and fulfillment orchestration | 99.9% |
| OM-NFR-22 | Recovery point objective (RPO) | ≤ 5 min |
| OM-NFR-23 | Recovery time objective (RTO) | ≤ 1 hr |
| OM-NFR-24 | Multi-zone deployment; regional DR | — |
| OM-NFR-25 | Downstream outages MUST NOT lose orders: queue, retry with backoff, circuit-break, resume. | — |
| OM-NFR-26 | All external integrations idempotent and reconcilable. | — |
| OM-NFR-27 | Zero-downtime deployments and configuration publishes. | — |

### 10.5 Integration & Standards

| ID | Requirement | Status |
|---|---|---|
| OM-NFR-30 | TMF Open APIs for all external contracts; conformance-tested. | Delivered (contract-first OpenAPI/AsyncAPI, conformance-tested) |
| OM-NFR-31 | TMF event notifications (hub/listener) for all order state changes. | Delivered |
| OM-NFR-32 | API versioning with backward compatibility and a deprecation policy. | Planned |
| OM-NFR-33 | All entity changes (orders, projects, sites, tasks, milestones, billing events) are published as event streams (TMF688) with published schemas, so BI and reporting consume events instead of OM databases. | Partial — order/billing/inventory events delivered; full coverage Planned |

### 10.6 Security & Compliance

| ID | Requirement | Status |
|---|---|---|
| OM-NFR-40 | Enterprise SSO; role-based access control down to project and action level. Policies are role + resource + action + scope, enforced by a standard policy engine; group-to-role mapping comes from the IdP. Roles are configuration, and technical and business administration are separate. | Delivered (SSO, policy-based RBAC, PM-to-customer scoping) |
| OM-NFR-41 | Service-to-service authentication (OAuth2 / mTLS). | Delivered (machine-to-machine client credentials) |
| OM-NFR-42 | No secrets in code; managed secret store. | Delivered |
| OM-NFR-43 | No credentials, PII, or CPNI in logs. | Delivered (secrets excluded from logs/errors/events) |
| OM-NFR-44 | Encryption in transit and at rest. | Delivered |
| OM-NFR-45 | Input validation on all APIs and imports. | Partial — APIs validated; imports Planned |
| OM-NFR-46 | Regulatory support for voice: E911 and number porting data handling. | Planned |

### 10.7 Observability & Audit

| ID | Requirement | Target (proposed) |
|---|---|---|
| OM-NFR-50 | Distributed tracing across order → workflow → adapter → external system | — |
| OM-NFR-51 | Metrics and alerts per adapter (latency, error rate, fallout rate) | — |
| OM-NFR-52 | Audit trail for orders, tasks, configuration, and user actions | — |
| OM-NFR-53 | Audit and order data retention | 7 years (validate with legal) |

### 10.8 Usability

| ID | Requirement | Status |
|---|---|---|
| OM-NFR-60 | Configuration UI usable by product ops without engineering support. | Planned |
| OM-NFR-61 | Accessibility: WCAG 2.1 AA. | Planned (platform standard) |

### 10.9 Delivered platform behavior (not stated in the stakeholder draft)

| ID | Requirement | Status |
|---|---|---|
| OM-EVT-01 | TMF688 hub/listener registration; every consumer has an isolated delivery queue with a dead-letter; the outbox sweeper republishes unpublished events; consumers are idempotent on event id; operators can redrive dead-lettered messages. | Delivered |
| OM-EVT-02 | Event envelope follows the platform convention (CloudEvents 1.0, component-scoped type, resource subject, `correlationid`/`orderid` extensions); correlation survives the whole event path. | Delivered |
| OM-SEC-01 | Users sign in through the authorization-code and PKCE flow; systems obtain machine-to-machine tokens via client credentials; every platform API requires a valid access token. | Delivered |
| OM-SEC-02 | Authorization decisions are made by a policy engine and fail closed; a customer project manager sees only assigned customers' data; admins manage roles (TMF672 shape) and PM-to-customer assignments with immediate effect; security-relevant operations are audited and readable by admins only. | Delivered |
| OM-MDL-01 | Bring-your-own-model profiles are managed as named records; credentials exist only as secret references; agents bind to profiles by name only; a fallback profile is used on primary failure; profile changes are audited and announced. | Delivered |

---

## 11. Open Questions

| # | Question |
|---|---|
| 1 | Validate proposed NFR targets (Section 10) with business, operations, and architecture. |
| 2 | Full catalog of in-flight change matrices and PONR milestones per archetype. |
| 3 | Truck-roll KPIs: confirm field services as the data source. |
| 4 | Is a hardware-only sale a variant of Managed Hardware + Service or a separate "Ship & Bill" archetype? |
| 5 | Customer-facing visibility (portal) for project status — future phase? |
| 6 | Validate TMF/MEF field names and versions against current specifications. |
| 7 | Is a renewal always a new agreement version from the pricing system (TMF651)? Does a renewal with no service change create a TMF622 order or only an agreement-to-billing update? |
| 8 | Who masters SIM/eSIM and telephone-number pools, and vendor/access-provider reference data? |
| 9 | Who approves one-time charges, billing overrides, and backdated billing starts, and at what thresholds? |
| 10 | Is a platform-transition migration a launch-scope driver for "adopt existing service" (OM-INT-08)? |
| 11 | Is there an enterprise notes service and an enterprise document service (TMF667) the OM should use? |
| 12 | Which international countries are in scope at launch, and which system validates international addresses? |
| 13 | Does the biller accept future-dated billing events, and how is the bill-cycle blackout exposed to the billing adapter? |
| 14 | Should jeopardy be a separate flag alongside order state rather than a "Held" state? |
| 15 | Scenario B0: should manual-adapter products have a volume cap or require approval to remain manual beyond a set period? |
| 16 | Does an enterprise canonical data model already exist (e.g., an enterprise SID adoption) that the OM must align with, and who governs it? |
| 17 | **Retired catalog versions (divergence D2):** should retired versions remain valid for change/disconnect orders (stakeholder draft) or stay blocked (delivered behavior)? — **Resolved 2026-12-12 (human decision):** the stakeholder-draft position stands; retired versions remain valid for change/disconnect orders and are blocked only for new sales. See §12 D2 and change `allow-retired-versions-for-lifecycle-orders` (in delivery); decision record: board thread m-1467 |
| 18 | **Free-form vs archetype-step composition (divergence D3):** should the pattern designer be constrained to compose flows from archetype steps? |

---

## 12. Design Divergences

Deliberate differences between the stakeholder draft and the delivered platform. Each is recorded so downstream agents do not silently pick a side.

| # | Divergence | Stakeholder draft | Delivered platform | Disposition |
|---|---|---|---|---|
| **D1** | Catalog system of record | OM-CAT-10/11: synchronize the catalog from an enterprise catalog (TMF620/633/634 events, scheduled pull); mastered fields not editable in the OM. | The platform catalog **is** the system of record: product/service specs, decomposition rules and fulfillment patterns are authored and governed in the platform; no enterprise-catalog sync. | **Divergence — recorded, not resolved.** If enterprise-catalog sync is required, it is a new change; until then OM-CAT-10/11 are marked Open. |
| **D2** | Retired catalog versions | OM-CAT-18: retired versions remain valid for installed base and change/disconnect orders, blocked only for new sales. | Retired catalog versions are **blocked** from change/disconnect orders. | **Resolved — human decision 2026-12-12** (decision record: board thread m-1467): the stakeholder-draft behavior is adopted. Per order-item TMF622 `action`, retired citations are accepted for `modify`/`delete` and rejected with a TMF 400 (naming item, version, state, reason) for `add`/`noChange`; `draft`/`test` remain rejected for all actions; all-or-nothing acceptance and event semantics unchanged; no new events, resources, fields or UI. Delivered by change `allow-retired-versions-for-lifecycle-orders` (roadmap #28, in delivery); Open Question 17 closed. |
| **D3** | Pattern composition | OM-ARC-02: custom flows MUST be composed from existing archetype steps, not authored free-form. | The fulfillment-pattern designer allows **free-form** composition of steps. | **Divergence — recorded.** Whether to constrain composition to archetype steps is an open governance decision (Open Question 18); archetypes (§4) are roadmapped on top of the existing DSL. |
| **D4** | Biller count | OM-BIL-02: biller routing is determined behind the abstract billing API (implying multiple billers). | A **single biller** sits behind the billing abstraction. | **Divergence — simplification.** Multi-biller routing is not delivered; if required it is a new change. |
| **D5** | Customer communications | OM-PM-82: customer-facing communications are sent by an enterprise messaging platform (TMF681) triggered by OM events. | The platform emits events on the hub; an external messaging platform can consume them. | **Aligned — not a divergence.** The platform's event model already matches the draft's intent; only the consuming messaging platform is external. |

---

## 13. Legacy Requirements Review (Approved SRDs)

Approximately 210 legacy SRD and SDD pages were reviewed against the admission rule (Section 1.1.1). Most map to existing archetypes, modifiers, capabilities, or configuration. The following legacy patterns are explicitly **not** carried forward:

| Legacy Pattern | Replacement |
|---|---|
| Order system creating customers, billing accounts, sites, or site names | Upstream masters (TMF632/666/674) |
| Point-to-point syncs and mirror order layers between systems | Adapters plus publish/subscribe from masters |
| Email, spreadsheet, and file handoffs used as integration | Capability calls with manual-task fallback inside the adapter |
| Hardcoded mappings and product-specific milestones, dashboards, or UI fields | Catalog rules, filters, and reference data |
| Pricing, cost, or financial calculations in the OM | Pricing system, biller, finance, and BI |
| Sentinel and multi-meaning fields | OM-DAT-01..04 |
| Bespoke analytics and AI reporting | BI on OM event streams (OM-NFR-33) |
| Implementation technologies written into requirements | Behavioral requirements only |
| One legacy SRD becoming one feature | Admission rule (Section 1.1.1) |

---

## Appendix A: Requirement ID Families

| Family | Subject | Origin |
|---|---|---|
| OM-INT | Intake paths | Stakeholder draft |
| OM-ORD | Order intake & lifecycle behavior (TMF622) | Added — delivered behavior |
| OM-PTY | Customer, site & contact data | Stakeholder draft |
| OM-DAT | Data hygiene | Stakeholder draft |
| OM-INV | Installed base (incl. OM-INV-10..14 delivered inventory-sync) | Stakeholder draft + added |
| OM-CAT | Catalog & decomposition (incl. OM-CAT-30..33 delivered) | Stakeholder draft + added |
| OM-DEC | Decomposition (TMF641) | Added — delivered behavior |
| OM-CDM | Canonical data model | Stakeholder draft |
| OM-PAT | Fulfillment patterns | Added — delivered behavior |
| OM-ORC | Orchestration | Added — in-pipeline behavior |
| OM-ARC | Archetypes & modifiers | Stakeholder draft |
| OM-FUL | Capability model & adapters | Stakeholder draft |
| OM-DEL | Delegated fulfillment | Stakeholder draft |
| OM-FAL | Fallout & jeopardy | Stakeholder draft |
| OM-HUB | Integration hub | Added — delivered behavior |
| OM-BIL | Billing (incl. OM-BIL-20..24 delivered billing bridge) | Stakeholder draft + added |
| OM-LIF | Order lifecycle | Stakeholder draft |
| OM-PM | Project management (incl. OM-PM-96..100 delivered core) | Stakeholder draft + added |
| OM-BLK | Bulk operations | Stakeholder draft |
| OM-TTM | Time to market | Stakeholder draft |
| OM-NFR | Non-functional | Stakeholder draft |
| OM-EVT | Event hub | Added — delivered behavior |
| OM-SEC | Identity & access | Added — delivered behavior |
| OM-MDL | Model registry | Added — delivered behavior |
