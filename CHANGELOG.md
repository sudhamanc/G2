# Changelog

One entry per change, newest first. Capability names follow the OpenSpec
spec folders (AGENTS.md §2.1).

## add-inventory-sync (2026-12-07)

### Added

- **inventory-sync** (§2.1 capability — refined from its planned baseline
  into delivered behavior): the inventory-update lifecycle that closes the
  order-to-activate loop (`services/inventory-sync`,
  `Galaxy-dev-InventorySync`: HTTP API `galaxy-dev-inventory-sync`, base path
  `/tmf-api/inventorySyncManagement/v5`, contracts
  `contracts/openapi/inventory-sync.yaml` +
  `contracts/asyncapi/inventory-sync.yaml`).
  - **13-operation API surface** under TMF630 conventions: `inventoryUpdate`
    (list with paging/totals/`fields=`/filters, create, get, cancel, retry —
    the last two marked Galaxy extensions), `inventoryProjection` (list/get
    by order, order item, site and inventory type), `inventoryAssignment`
    (list/get + a marked Galaxy-extension `PUT` replace), `inventoryFallout`
    (list/get) and the internal HMAC-authenticated callback receiver
    (`POST /callbacks/inventory-sync`). Closed create/PUT payloads
    (mass-assignment guard, T-5/T-6); TMF `Error` bodies on every failure.
  - **Dual entry, one idempotent handler**: sync REST create and an async SQS
    channel (standard queue + DLQ, `maxReceiveCount` 5) share one accept
    module; dedupe on the principal-scoped `Idempotency-Key` gateway **and**
    the global `UNIQUE(idempotency_key)` constraint — cross-entry,
    cross-principal duplicates return the original result, never a second
    instruction; failed commands do not consume their key.
  - **Instruction lifecycle** `accepted → sent → confirmed | failed`,
    `cancelled` before dispatch (**PONR = dispatch** — cancel past it is a 409
    `PastPointOfNoReturn`, the update never recalled; a post-confirmation
    cancellation sends a new `terminate` instruction), operator retry from
    `failed` with the **same idempotency key**; every mutation a guarded
    atomic transition; the cancel-vs-dispatch divergence is recorded (log +
    `InventorySyncDivergence` metric + fallout), never dropped silently.
  - **Dispatch through the integration-hub seam** (`hub_adapter.py` — the
    only code that touches the hub): invoke with the caller's idempotency key,
    signed HMAC callback receiver (5-minute replay window, constant-time
    compare), status poll; outbound **TMF637 v4 `Product` / TMF638 v4
    `Service` / TMF639 v4 `Resource`** bodies built from the instruction
    (order item via `galaxyOrderItemRef`). Test-scoped hub stub until
    skeleton change 7; retirement = `GALAXY_HUB_SEAM=http` + `GALAXY_HUB_URL`.
  - **Per-type source-of-truth assignment** (product/service/resource): one
    `inventoryAssignment` entry per type naming a registered hub system id
    (never a URL or credential); resolution at submission (unassigned → 400
    `NoSourceOfTruthAssigned`, no instruction created); switching redirects
    subsequent updates with **no code change**; system clients excluded from
    assignment changes by design.
  - **Confirmed-state projection**: updated only after the source of truth
    confirms (same transaction), grain order item × type × site, `pending` →
    `active`/`terminated` with the confirmation timestamp; failed/cancelled/
    unconfirmed updates never touch it.
  - **Failure handling**: bounded retries with the same key (configured
    policy: 3 attempts, jittered exponential backoff, 30 s confirmation
    deadline), permanent rejections exhausted at attempt 1, exhausted policy →
    `failed` + a visible `inventoryFallout` item naming the order item, system
    and reason; operator retry resolves the fallout on confirmation.
  - **Reconciliation sweeper** (ADR-0010 — **no durable executions**): plain
    Lambda on `rate(1 minute)`, bounded-page scan of past-deadline
    `accepted`/`sent` instructions, poll-first confirmation fallback,
    same-key re-dispatch, guarded transitions only (no locks).
  - **Events**: exactly one `InventoryUpdateStateChangeEvent` per committed
    transition (including the initial `accepted`) plus
    `ProductStateChangeEvent`/`ServiceStateChangeEvent`/
    `ResourceStateChangeEvent` on confirmation — all order-scoped
    (`orderid` + `correlationid` extensions), written through the
    transactional outbox (`inventory_sync_outbox`, additive sweeper-registry
    entry) and published via the hub boundary with the dedicated M2M
    publisher client (ADR-0003/4).
  - **Auth**: handler-side Cognito JWT; fail-closed Cedar per command —
    `submitInventoryUpdate` (order-operations + pinned system clients) and
    `manageInventoryAssignment` (admin/order-operations **only**); reads
    auth-only; the async entry's boundary is the queue's IAM policy
    (SendMessage only from the submitter role — AR-1).
  - **Data**: five DSQL tables (`inventory_update`, `inventory_projection`,
    `inventory_assignment`, `inventory_fallout`, `inventory_sync_outbox`) +
    nine async indexes; no TTL/expiry on the instruction table
    (audit-relevant); the migration seeds the three assignments.
  - Infrastructure: `Galaxy-dev-InventorySync` stack (HTTP API + router +
    consumer + sweeper Lambdas, intake queue/DLQ, submitter role, migration
    custom resource, three additive Cedar policies, receiver callback secret
    scoped to the API role — TM-IS-01/TM-IS-04 split) plus three **additive**
    entries (ComponentIdentities `PUBLISHER_REGISTRY`, Identity Cedar-schema
    actions, EventHub outbox registry). No VPC, no hourly-charged service;
    idle cost ≈ $0 (+ four Secrets Manager secrets ≈ $1.60/month).
- **simulators** (§2.1 capability — second delivered instance): the inventory
  simulator (`simulators/inventory`, `Galaxy-dev-InventorySimulator`) — the
  product/service/resource inventory **sources of truth** stand-in:
  - TMF637/638/639 v4 conformant endpoints (`POST` apply keyed on the order
    item reference, **idempotent on `Idempotency-Key`** — a duplicate returns
    the original result and applies nothing; `GET /{id}` the polling target;
    `PATCH /{id}` for conformance); deterministic item ids
    (`inv-<sha256(seed|type|orderId|orderItemId|siteId)[:12]>`).
  - **Four scripted, deterministic scenarios** (`happy-path`, `reject`,
    `timeout`, `late-confirm`); seeded RNG from `(seed, scenario, counter,
    attempt)` — same seed + scenario replays the same outcome pattern.
  - **Configurable without redeployment**: scenario, seed, latency, failure
    rate, callback delay, completion mode and callback URL through the
    admin-protected `/_sim/inventory` control API (config, scenario
    selection, update history, items, reset); invalid config → 400 with the
    previous config kept.
  - **Split callback-secret topology** (TM-IS-01): the simulator signs its
    callback to the hub receiver with the **registry entry's** secret
    (`galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac`,
    hub-managed namespace — created by this stack until change 7's hub adopts
    it) and **never** holds the receiver secret; `X-Api-Key` registry auth
    with constant-time comparison (TM-IS-05); SSRF-guarded `callbackUrl`
    (TM-IS-03, the CPQ `url_guard` pattern at config-write and every send).
  - Publishes **no** hub events (CPQ precedent); no M2M client (a target, not
    a client); DynamoDB run-state table with TTL.
  - Infrastructure: `Galaxy-dev-InventorySimulator` stack (HTTP API + router
    Lambda, state table, two scoped secrets). Independent of InventorySync.
  - Docs: `services/inventory-sync/README.md`,
    `simulators/inventory/README.md`,
    `docs/demo/add-inventory-sync.md`,
    `docs/runbooks/deploy-dev.md` (§3j deploy + smoke + operations knobs, §5
    teardown incl. the explicit M2M client/secret removal and the change-7
    handover note).

## add-product-ordering (2026-12-06)

### Added

- **product-ordering** (§2.1 capability — refined from its planned baseline
  into delivered behavior): the TMF622 v5 order-intake edge
  (`services/product-ordering`, `Galaxy-dev-ProductOrdering`: HTTP API
  `galaxy-dev-product-ordering`, base path
  `/tmf-api/productOrderingManagement/v5`, contracts
  `contracts/openapi/product-ordering.yaml` +
  `contracts/asyncapi/product-ordering.yaml`).
  - **11-operation API surface** under TMF630 conventions: `productOrder`
    (list with paging/totals/`fields=`/`state` filter, create, get,
    merge-patch on a closed patchable allowlist), `cancelProductOrder`
    (create + get incl. the `pastPonrReport`), `productOrderItemRelationship`
    (Galaxy-extension sub-resource), and three marked Galaxy extensions
    (fulfillment status report, hold/unhold). Closed create/cancel payloads
    (mass-assignment guard, T-5/T-6); TMF `Error` bodies on every failure.
  - **Dual entry, one idempotent handler**: sync REST create and an async SQS
    channel (standard queue + DLQ, `maxReceiveCount` 5) share one accept
    module; dedupe on the principal-scoped `Idempotency-Key` gateway **and**
    the DSQL `UNIQUE(external_id)` natural key — cross-entry,
    cross-principal duplicates return the original result, never a second
    order; failed commands do not consume their key.
  - **Catalog validation at acceptance** (design › D4/ADR-0009): every item's
    referenced product-specification version must exist and be `active` and
    characteristics must satisfy the version's typed constraints —
    all-or-nothing, 400 naming the item; catalog outage → 503
    `CatalogUnavailable`, nothing stored. Reads use the component's own M2M
    identity (additive ProductCatalog audience entry).
  - **TMF622 state machine** over the full 11-state set (409 on any
    disallowed transition, no event); **the 12-month rule is structural** —
    no TTL/aging/expiry anywhere. Progression driven by fulfillment status
    reports (Galaxy extension, signal → state mapping, idempotent);
    `pastPONR` is a reported fact attached to the cancellation record, never
    a silent `cancelled` (the decision belongs to orchestration, change 6).
  - **Cancellation** (TMF622 `cancelProductOrder`): `acknowledged` →
    `cancelled` immediately; `inProgress` → `pendingCancellation` (or
    `assessingCancellation` via `workMustStop`) → `cancelled` on the
    `cancellationConfirmed` report; final-state/active-cancellation → 409.
  - **Revisions** (supplements): a new `ProductOrder` referencing the
    original via `orderRelationship[].relationshipType: "supplements"` —
    validated like a new order, relationship retrievable from both orders;
    final-state original → 409. **Item relationships**: TMF622
    `productOrderItemRelationship` (same-order constraint; duplicate pair +
    type → 409).
  - **Events**: exactly one `ProductOrderStateChangeEvent` per state change,
    `ProductOrderCreateEvent` per acceptance (full resource),
    `CancelProductOrderCreateEvent` + `CancelProductOrderStateChangeEvent` —
    all order-scoped (`subject` = order id, `orderid` + `correlationid`
    extensions), written through the transactional outbox
    (`product_ordering_outbox`, additive sweeper-registry entry) and published
    via the hub boundary with the dedicated M2M publisher client (ADR-0003/4).
  - **Auth**: handler-side Cognito JWT; one fail-closed Cedar action
    (`manageProductOrder`, new schema registration) gates every command — the
    CPQ simulator's M2M client is granted it by a client-id-pinned policy;
    reads auth-only. Async entry: the intake queue's IAM policy (SendMessage
    only from the CPQ simulator role) is the authorization boundary.
  - **Data**: six DSQL tables (`product_order`, `product_order_item`,
    `product_order_item_relationship`, `product_order_revision`,
    `product_order_cancellation`, `product_ordering_outbox`) + seven async
    indexes; writer of the `product_spec_usage` seam (D10/ADR-0009 — direct
    insert in the acceptance transaction, seam columns only).
  - Infrastructure: `Galaxy-dev-ProductOrdering` stack (HTTP API + router
    Lambda + SQS intake queue/DLQ + consumer Lambda, migration custom
    resource, two additive Cedar policies) plus four **additive** entries
    (ComponentIdentities `PUBLISHER_REGISTRY`, Identity Cedar-schema action,
    EventHub outbox registry, ProductCatalog audience). No VPC, no
    hourly-charged service; idle cost ≈ $0 (+ one secret ~$0.40/month).
  - Docs: `services/product-ordering/README.md`,
    `docs/demo/add-product-ordering.md`,
    `docs/runbooks/deploy-dev.md` (§3i deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal and the change-6 status-report seam
    note).

## add-cpq-simulator (2026-12-06)

### Added

- **simulators** (§2.1 capability — first delivered instance): the CPQ
  simulator (`simulators/cpq`) — a deployable stand-in for the sales CPQ
  system (`Galaxy-dev-CpqSimulator`: HTTP API `galaxy-dev-cpq-simulator`,
  control API base path `/_sim/cpq`, contract
  `contracts/openapi/simulators/cpq.yaml`; no AsyncAPI — the simulator emits
  no events, HLD D10).
  - TMF622 v5 **as a client**: multi-site enterprise `ProductOrder`
    submissions built from seeded, data-defined order templates (the
    walking-skeleton "OTT Security + DIA bundle"), over sync REST and an
    async channel (SQS default, EventBridge by config) carrying the same
    body and identity.
  - **Idempotent submission**: stable target-facing `externalId` +
    `Idempotency-Key`; retries reuse the pair; re-submission returns the
    target's original result (two-layer idempotency — the control command's
    own required `Idempotency-Key` is distinct).
  - **Seven scripted, deterministic scenarios** (`happy`,
    `invalid-payload`, `duplicate-submission`, `revision`, `cancellation`,
    `slow`, `downstream-error`); seeded RNG derived from
    `(seed, scenario, counter, attempt)` — same seed + scenario replays the
    same outcome pattern; injected failures are synthetic (replayable).
  - **Configurable without redeployment**: scenario, seed, latency, failure
    rate, retry policy (bounded, 270 s budget guard + the API Gateway 30 s
    caveat), read timeout and the **target endpoint** (SSRF-guarded,
    https-only) change through the admin-protected control API; invalid
    config → 400 with the previous config kept.
  - **Submission history**: every submission recorded (request, response,
    order id, attempt log, timestamps; written before the first attempt so
    history survives a timeout), paginated collection with TMF630 totals
    headers, reset and seed controls.
  - Auth: handler-side Cognito JWT + the delivered `admin` role gate (no new
    role, no new Cedar policy — HLD D7); 401/403 TMF-shaped, no state
    change. Outbound identity: dedicated M2M client
    `galaxy-dev-cpq-simulator-m2m` (ComponentIdentities `SIMULATOR_REGISTRY`,
    kept out of the hub audience), secret only in Secrets Manager, never
    logged or recorded.
  - Test-scoped stub receiver (`tests/stubs/order-intake`,
    `Galaxy-dev-OrderIntakeStub`): contract-conformant stand-in for the
    product-ordering edge (idempotent accept on key + `externalId`, TMF 400
    validation naming the item, 201 `acknowledged`, SQS async recorder);
    retired when change 4 lands.
  - Infrastructure: `Galaxy-dev-CpqSimulator` + `Galaxy-dev-OrderIntakeStub`
    stacks (Lambda + HTTP API, DynamoDB run-state tables with TTL, seed
    custom resource, cross-stack SQS grant); additive ComponentIdentities
    `SIMULATOR_REGISTRY` entry. No DSQL, no VPC, idle cost ≈ $0.
  - Docs: `simulators/cpq/README.md`,
    `tests/stubs/order-intake/README.md`,
    `docs/demo/add-cpq-simulator.md`,
    `docs/runbooks/deploy-dev.md` (§3h deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal and the change-9 repoint seam).

## add-service-catalog (2026-12-06)

### Added

- **service-catalog** + **fulfillment-patterns** (§2.1 capabilities): the
  service-catalog component — one HTTP API (`galaxy-dev-service-catalog`,
  TMF633 v5 base path `/tmf-api/serviceCatalogManagement/v5`), contracts
  `contracts/openapi/service-catalog.yaml` + event contract
  `contracts/asyncapi/service-catalog.yaml`.
  - TMF633 v5 `serviceSpecification` (CFS/RFS): version-as-row
    (`UNIQUE(family_key, version_number)`), enforced lifecycle
    `draft → test → active → retired`, typed characteristics, derived
    `fulfillable` flag, attach/detach of a published pattern
    (`/fulfillmentPatternRef`), delete/retire guards.
  - Versioned **decomposition rules** keyed on a product specification
    version: restricted typed conditions (`eq`/`in`/`between`, AND —
    ADR-0007), ordered targets with per-item/per-site multiplicity and
    characteristic mappings, exactly one active version per product spec
    version (guard row, D9), deterministic `POST /decompositionEvaluation`
    (`MATCHED` / `NO_APPLICABLE_RULE` / `NO_ACTIVE_RULE`).
  - Versioned **fulfillment patterns** (DSL 1.0, ADR-0006): seven step
    kinds, retry/timeout/jeopardy/PONR policies, six-phase validator with
    `errors[]` (`stepId`/`field`/`code`, secret-shaped-value scan TM-SC-1),
    side-effect-free **dry run** (plan preview with per-site fan-out
    expansion) and content-hash-gated publication (`409 DryRunRequired`).
  - Shared pure library `packages/fulfillment-dsl`
    (`galaxy_fulfillment_dsl`: models, durations, canonical hash, validator,
    expander, evaluator) — the data contract service-ordering (5) and
    orchestration (6) import unchanged (design D3).
  - Three state-change events (`ServiceSpecificationStateChangeEvent`,
    `DecompositionRuleStateChangeEvent`,
    `FulfillmentPatternStateChangeEvent`) via the transactional outbox
    (`service_catalog_outbox`) and the hub boundary with the component's
    dedicated M2M client bound to `sourceComponent == "service-catalog"`
    (ADR-0003/0004).
  - Auth: handler-side Cognito JWT on every route; fail-closed Cedar per
    mutation and per dry run (`manageServiceCatalog`, new `serviceDesigner`
    role + group seeded additively — `catalogManager` alone is not
    sufficient); reads and evaluate auth-only. Idempotent creation
    (`Idempotency-Key` required on all three creates).
  - Cross-component read: rule save/activate reads the product catalog with
    the **caller's token** (ADR-0005); known-systems seam
    (`GALAXY_KNOWN_SYSTEMS`, config-backed until the integration-hub
    registry, change 7).
  - Infrastructure: `Galaxy-dev-ServiceCatalog` stack (Lambda + HTTP API,
    DSQL migrations + role/content seed custom resources, two additive Cedar
    policies); additive `ComponentIdentities` registry entry and
    `GALAXY_OUTBOX_TABLES` entry.
  - Docs: `services/service-catalog/README.md`,
    `packages/fulfillment-dsl/README.md` (DSL reference),
    `docs/demo/add-service-catalog.md` (Act 2),
    `docs/runbooks/deploy-dev.md` (§3g deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal).

## add-product-catalog (2026-12-05)

### Added

- **product-catalog** (§2.1 capability): the TMF620 product-catalog anchor —
  one HTTP API (`galaxy-dev-product-catalog`, TMF620 v5 base path
  `/tmf-api/productCatalogManagement/v5`), contract
  `contracts/openapi/product-catalog.yaml` + event contract
  `contracts/asyncapi/product-catalog.yaml`.
  - Versioned `productSpecification` resources (version-as-row,
    `UNIQUE(family_key, version_number)`, server-derived family slug):
    create/read/merge-patch/delete with TMF630 conventions (paging + totals
    headers, `fields=` selection, `lifecycleStatus`/`name` filters, TMF
    `Error` bodies); creating a version never mutates prior versions.
  - Enforced lifecycle `draft → test → active → retired` (the only allowed
    transitions; anything else → 409 `StateConflict`, state unchanged, no
    event); active versions immutable in place (content edit → 409 "create a
    new draft version"); closed merge-patch allowlist
    `{name, description, characteristics, serviceLinks, lifecycleStatus}` —
    any other key → 400 naming the key in every state (TM-01).
  - Typed characteristic definitions (`valueType`, `required`, cardinality,
    allowed values, numeric ranges) validated at authoring time (every 400
    names the offending characteristic); TMF633 service-spec links with a
    `CFS`/`RFS` role (shape validation; existence checking arrives with the
    service catalog, change 2).
  - Delete guard: 204 only for an unreferenced, non-active version
    (`product_spec_usage` — the change-4 seam — and `active` are the two 409
    guards, checked in the same transaction as the delete).
  - One `ProductSpecificationStateChangeEvent` per successful transition via
    the transactional outbox (`product_catalog_outbox`, written in the same
    DSQL transaction; published after commit through the hub boundary with a
    **dedicated M2M client** bound to `sourceComponent == "product-catalog"`,
    ADR-0003); at-least-once — the hub sweeper recovers via the additive
    `GALAXY_OUTBOX_TABLES` registry entry.
  - Auth from day one: handler-side Cognito JWT on every route; fail-closed
    Cedar per mutation (`manageProductSpecification`, new `catalogManager`
    system role + group seeded additively); reads auth-only (no scoping
    dimension). Idempotent creation (`Idempotency-Key` required on create and
    serviceLink; a duplicate returns the original result).
  - Infrastructure: `Galaxy-dev-ProductCatalog` stack (Lambda + HTTP API with
    stage throttle, DSQL migrations + seed custom resources, M2M provisioner,
    two additive Cedar policies); additive event-hub sweeper-registry entry.
  - Docs: `services/product-catalog/README.md`,
    `docs/architecture/product-catalog.md`,
    `docs/demo/add-product-catalog.md` (Act 1),
    `docs/runbooks/deploy-dev.md` (§3e deploy + smoke, §5 teardown incl. the
    explicit M2M client/secret removal — the provisioner delete is a no-op by
    design, TM-06/T-21).

## add-event-hub (2026-12-05)

### Added

- **event-hub** (§2.1 capability): the platform's event backbone — one HTTP
  API (`galaxy-dev-event-hub`, TMF688 v4 base path), contract
  `contracts/openapi/event-hub.yaml` + the platform envelope contract
  `contracts/asyncapi/event-hub.yaml`.
  - TMF688 hub/listener registration (`POST /hub`, list/get, `DELETE
    /hub/{id}`): pinned query grammar (5 keys, exact match, value ≤256 /
    query ≤2048) and callback pin (`sqs:<consumerId>`; `https:` rejected —
    no SSRF surface); idempotent (`Idempotency-Key`), one-active-per-
    consumer (race-safe DB guard), `409 AlreadyRegistered` on duplicates.
  - Hub-boundary publish (ADR-0001, `POST /publish`): the only write path to
    the `galaxy-events` bus — CloudEvents 1.0 envelope validation (size
    bounds, naming, required `correlationid`, order-scoped `orderid`,
    consistency, boundary secrets guard) with the missing field named in
    every rejection; publishing M2M clients bound to their source component
    (D10 — unbound source → fail-closed 403).
  - Per-registration delivery provisioning (ADR-0002): SQS queue (4-day
    retention) + DLQ (14-day, `maxReceiveCount` 5) + bus rule with the
    deterministic per-consumer name; `owner=event-hub` ownership tags gate
    queue deletion on unregister (pre-provisioned queues left to their
    owning stack; dead-letter policy verified, `ConsumerQueueMissingDeadLetter`).
  - Dead-letter list/inspect/redrive (the operations-cockpit surface): live
    DLQ view, SQS `MessageId` redrive key, append-only audit
    (`event_redrive_audit` — operator, time, message id, outcome); unknown
    message → 404; operational rule: redrive within 7 days (TM-07 dedupe TTL).
  - Outbox sweeper: scheduled (`rate(1 minute)`) recovery of unpublished
    outbox rows across the `GALAXY_OUTBOX_TABLES` registry (D9), 60 s bounded
    delay, quarantine after 5 failed attempts (`event_sweep_state`) with the
    `galaxy-dev-eventhub-sweeper-publish-failures` alarm.
  - Auth from day one: handler-side Cognito JWT + fail-closed Cedar (seven
    operator actions under `GalaxyIdentity::Action`, `eventOperator` role);
    internal Lambdas (demo pair, sweeper) have no public surface (TM-02).
  - Infrastructure: `Galaxy-dev-EventHub` (custom bus, `galaxy-event-dedupe`
    + `galaxy-event-demo-faults` tables, hub API with explicit stage
    throttle, sweeper + schedule, demo publisher/consumer pair with the
    pre-provisioned queue + DLQ + ESM, DSQL migrations + seed custom
    resources, additive Cedar policies).
  - `galaxy_common.events.HubPublisher` (additive py-common surface)
    implementing the `Publisher` protocol — the outbox → publish → sweep
    contract; `assert_no_secrets` gains the `skip_bare_token_for` controlled-
    identifier exemption (board m-0030/m-0031).
  - Act-4 demo script `scripts/demo-event-hub.py` (register → publish →
    deliver → poison → dead-letter → fix → redrive → dedupe skip → sweeper
    recovery → 401/403 proofs); `scripts/smoke-test.mjs` gains the
    unauthenticated-hub 401 probe.
  - Docs: `services/event-hub/README.md`,
    `packages/py-common/README.md` (HubPublisher + outbox → publish → sweep),
    `docs/demo/add-event-hub.md`, `docs/runbooks/deploy-dev.md` (§3d deploy,
    §5 event-hub teardown).

## add-identity-access (2026-12-04)

### Added

- **identity-access** (§2.1 capability): the platform's single identity and
  authorization service — one HTTP API (`galaxy-dev-identity`), TMF630-
  conformant, contract `contracts/openapi/identity-access.yaml`.
  - User sign-in through the authorization-code + PKCE flow (Cognito hosted
    UI, S256); machine-to-machine tokens via the client-credentials grant,
    with the client secret living only in Secrets Manager.
  - Platform-wide authentication, enforced handler-side so rejections keep
    the TMF `Error` body (401 reasons `MissingToken`/`InvalidToken`/
    `ExpiredToken`/`InvalidTokenType`/`InvalidAudience`); the health probe
    stays an unauthenticated bounded liveness probe, now reporting an opaque
    build identifier instead of a git SHA.
  - Fail-closed authorization through Verified Permissions (Cedar): deny →
    TMF 403, policy-service unavailable → TMF 503, both audited; even an
    audit-write failure keeps the request denied.
  - TMF672-shaped admin management (admin-only): `role`, `userRole`,
    `user` (list/get/deactivate) and the Galaxy-extended
    `customerAssignment` (PM-to-customer scoping, effective for the very next
    policy decision — no redeploy); idempotent commands (`Idempotency-Key`).
  - Customer-scoped demonstration collection (`demoCustomer`,
    `demoCustomerRecord`) with PM row filtering by assignment before
    serialization.
  - Audit trail (`auditEntry`, admin-only, append-only by convention):
    same-transaction entries for role/assignment/user changes plus
    `denied`/`failed` entries from the decision helper.
  - Infrastructure: `Galaxy-dev-Foundation` (shared DSQL cluster,
    `galaxy-idempotency` table) and `Galaxy-dev-Identity` (user pool, PKCE +
    M2M clients, Cedar policy store, HTTP API, migration and seed custom
    resources — migrations apply before seed at deploy).
  - `galaxy_common.auth` and `galaxy_common.policy` (additive py-common
    surface); `tmf_handler` authentication is now required-by-default
    (`auth=AuthConfig(...)` or `exempt=True`, else construction fails).
  - Act-3 demo script `scripts/demo-identity-access.py` (PKCE sign-in,
    scoped collection, 403, live assignment flip, M2M call).
  - Docs: `services/identity-access/README.md`,
    `packages/py-common/README.md` (auth/policy surface + auth contract),
    `docs/demo/add-identity-access.md`, `docs/runbooks/deploy-dev.md`
    (identity migrations-before-seed, identity/Foundation teardown, demo
    state reset).

## add-py-common-library (2026-12-04)

### Added

- **py-common** (shared platform library, not a §2.1 capability):
  - `galaxy_common` (`packages/py-common`): correlation-aware structured
    logging (correlation inherited/generated/validated, propagated across
    asynchronous boundaries), TMF630 base resource and error models with the
    standard status mapping and a contained TMF-shaped 500, Aurora DSQL access
    with bounded jittered OCC retry and a migration runner, transactional
    outbox with the CloudEvents 1.0 / TMF688 envelope
    (`galaxy.<component>.<TmfEventType>`, `correlationid`/`orderid`
    extensions), idempotent command handling (`Idempotency-Key` or natural
    key, principal-scoped, at-most-once side effects including concurrent
    duplicates), and secret hygiene (redaction filter + fail-closed payload
    guard).
  - `tmf_handler` factory: one decorator wires correlation, idempotency, TMF
    error mapping and contained 500 into every component handler.
  - `galaxy_common.testing`: test-only fakes (TM-05) — `FakeExecutor`,
    `InMemoryPublisher`, `make_api_event`, log-capture helpers and
    idempotency-table fixtures.
  - Sample handler (`services/sample-handler`): executable documentation of
    the conventions end to end (test-only scaffolding, not deployed).
  - Docs: `packages/py-common/README.md`,
    `services/sample-handler/README.md`,
    `docs/demo/add-py-common-library.md`.

## add-platform-baseline (2026-12-04)

### Added

- **Platform baseline** (shared platform infrastructure, no §2.1 capability):
  - CDK app (`infra/`) deploying to the dev environment in us-east-2:
    `Galaxy-dev-Baseline` stack with a health workload (API Gateway HTTP API
    → Python 3.13 arm64 Lambda), synth-time region-confinement and
    required-tags aspects, cdk-nag compliance gate, mandatory
    `project`/`env`/`component` tagging.
  - Health endpoint (`services/health`, `GET /health`, contract
    `contracts/openapi/health.yaml`): liveness probe returning
    `{"status":"ok","version":<git-sha>}`; the smoke-test target.
  - One-command repository tooling: uv workspace (Python) + npm workspaces
    (TypeScript) with glob auto-discovery; root `lint` / `typecheck` /
    `test` / `check` / `infra:check` / `smoke` scripts.
  - Post-deploy smoke test (`scripts/smoke-test.mjs`): polls the health
    endpoint until the contract is satisfied; the deploy gate.
  - Docs: `infra/README.md`, `services/health/README.md`, root `README.md`
    tooling section, `docs/runbooks/deploy-dev.md`,
    `docs/demo/add-platform-baseline.md`.