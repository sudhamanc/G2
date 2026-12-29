# Spec Delta

## MODIFIED Requirements

### Requirement: ProductOrder state machine follows TMF622

Each ProductOrder MUST follow the TMF622 state machine — acknowledged → inProgress → completed | failed | partial | cancelled, plus `pending`, `held`, `rejected`, assessingCancellation and pendingCancellation — rejecting any other transition with a TMF-shaped 409. The umbrella roll-up MAY only additionally move acknowledged → failed and inProgress → cancelled (internal transitions). An order MUST NOT be force-closed or aged out: an order open over 12 months stays valid and trackable.

#### Scenario: Progression to inProgress on fulfillment start

- **GIVEN** an order in state acknowledged whose fulfillment has begun
- **WHEN** the first fulfillment activity is reported
- **THEN** the order state becomes inProgress and a state-change event is published

#### Scenario: Transition from a final state is rejected

- **GIVEN** an order in state completed
- **WHEN** a client requests a transition back to inProgress
- **THEN** the response has status 409 with a TMF-shaped error body, and the state is unchanged

#### Scenario: An order open for over 12 months stays valid

- **GIVEN** an order created more than 12 months ago that is still inProgress
- **WHEN** the order is read
- **THEN** it is returned with its current state and no expiry, closure or error is reported

#### Scenario: A held order is frozen until resumed

- **GIVEN** an order in state inProgress
- **WHEN** a hold is requested
- **THEN** the order state becomes held and a state-change event is published
- **AND WHEN** a fulfillment completion report arrives while the order is held
- **THEN** the report is rejected with status 409 and the state remains held
- **AND WHEN** the hold is released
- **THEN** the order state returns to inProgress; for an umbrella order the roll-up is then re-evaluated

#### Scenario: Umbrella roll-up transition from acknowledged to failed is allowed

- **GIVEN** umbrella order `po-u` in `acknowledged` with its only child order `po-c` in `acknowledged`
- **WHEN** the rejection of `po-c` leaves every child order final with none completed or partial
- **THEN** `po-u` moves from `acknowledged` to `failed` without a 409 rejection and reports state `failed`

#### Scenario: Umbrella roll-up transition from inProgress to cancelled is allowed

- **GIVEN** umbrella order `po-u` in `inProgress` with child orders `po-c1` and `po-c2` in progress
- **WHEN** both child orders reach `cancelled`
- **THEN** `po-u` moves from `inProgress` to `cancelled` without a 409 rejection and reports state `cancelled`

## ADDED Requirements

### Requirement: Umbrella orders expose a rolled-up status derived from their child orders

An umbrella order is an agreement-path order with neither a parent-order nor a project reference and not a revision; a transactional-path order is never one. It SHALL expose a state rolled up from its child orders (orders referencing it as parent, not revisions). Its own TMF622 flow states (`pending`, `held`, the cancellation states, `cancelled`, `rejected`) MUST NOT be overwritten by the roll-up; the roll-up state MUST NOT be settable through an update.

#### Scenario: Accepted umbrella order stays acknowledged until a child starts

- **GIVEN** umbrella order `po-u` has just been accepted in state `acknowledged`
- **WHEN** child order `po-c` referencing `po-u` is accepted and has not started fulfillment
- **THEN** `po-u` reports state `acknowledged`

#### Scenario: First child fulfillment activity moves the umbrella to inProgress

- **GIVEN** umbrella order `po-u` in state `acknowledged` with child order `po-c` in state `acknowledged`
- **WHEN** the first fulfillment activity on `po-c` moves `po-c` to `inProgress`
- **THEN** `po-u` reports state `inProgress`

#### Scenario: A held or pending child moves the umbrella to inProgress

- **GIVEN** umbrella order `po-u` in state `acknowledged` with child order `po-c`
- **WHEN** `po-c` is in state `held` (or `pending`)
- **THEN** `po-u` reports state `inProgress`

#### Scenario: A held umbrella is not overwritten by the roll-up

- **GIVEN** umbrella order `po-u` in state `held` with child order `po-c` in progress
- **WHEN** `po-c` completes
- **THEN** `po-u` remains `held` and the completed child does not change its state

#### Scenario: A pending umbrella is not overwritten by the roll-up

- **GIVEN** umbrella order `po-u` in state `pending` with child order `po-c` in progress
- **WHEN** `po-c` completes
- **THEN** `po-u` remains `pending`, the completed child does not change its state, and no `ProductOrderStateChangeEvent` is published with subject `po-u`

#### Scenario: A revision of a child order is not a roll-up child

- **GIVEN** umbrella order `po-u` in state `inProgress` with child order `po-c` in `inProgress`
- **WHEN** a revision supplementing `po-c` is accepted and completes its own lifecycle
- **THEN** `po-u` remains `inProgress` — the revision order does not count as a child in the roll-up — and no `ProductOrderStateChangeEvent` is published for `po-u` because of the revision

#### Scenario: Umbrella state cannot be set through an update

- **WHEN** a merge-patch on umbrella order `po-u` attempts to set its `state`
- **THEN** the response is 400 with a TMF-shaped error naming the field, and the roll-up state is unchanged

### Requirement: Umbrella roll-up maps every final child order state

While a child order is non-final the umbrella SHALL report `inProgress`, except that an umbrella still in `acknowledged` reports `acknowledged` while it has no child or every child is `acknowledged`. Once at least one child exists and every child is final the umbrella SHALL report `completed` when every child is `completed`; `cancelled` when every child is `cancelled`; `failed` when no child is `completed` or `partial` and at least one is `failed` or `rejected`; and `partial` otherwise.

#### Scenario: All children complete and the umbrella completes

- **GIVEN** umbrella order `po-u` with child orders `po-c1` and `po-c2` both in `inProgress`
- **WHEN** `po-c1` completes and then `po-c2` completes
- **THEN** after `po-c1` completes `po-u` reports `inProgress`, and after `po-c2` completes `po-u` reports `completed`

#### Scenario: A completed and a failed child yield partial

- **GIVEN** umbrella order `po-u` with child order `po-c1` in state `completed` and child order `po-c2` in state `inProgress`
- **WHEN** `po-c2` reaches `failed`
- **THEN** `po-u` reports state `partial`

#### Scenario: All children failed yield failed

- **GIVEN** umbrella order `po-u` with child orders `po-c1` and `po-c2`, neither completed
- **WHEN** both reach `failed`
- **THEN** `po-u` reports state `failed`

#### Scenario: All children cancelled yields cancelled

- **GIVEN** umbrella order `po-u` with child orders `po-c1` and `po-c2` in progress
- **WHEN** both are cancelled through the delivered cancellation flow
- **THEN** `po-u` reports state `cancelled`

#### Scenario: A single partially completed child yields partial

- **GIVEN** umbrella order `po-u` with child order `po-c` in `inProgress`
- **WHEN** `po-c` reaches `partial`
- **THEN** `po-u` reports state `partial`

#### Scenario: A completed and a partially completed child yield partial

- **GIVEN** umbrella order `po-u` with child order `po-c1` in state `completed` and child order `po-c2` in state `inProgress`
- **WHEN** `po-c2` reaches `partial`
- **THEN** `po-u` reports state `partial`

#### Scenario: A completed and a rejected child yield partial

- **GIVEN** umbrella order `po-u` with child order `po-c1` in state `completed` and child order `po-c2` in state `inProgress`
- **WHEN** `po-c2` reaches `rejected`
- **THEN** `po-u` reports state `partial`

#### Scenario: All children rejected yield failed

- **GIVEN** umbrella order `po-u` with child orders `po-c1` and `po-c2`, neither completed
- **WHEN** both reach `rejected`
- **THEN** `po-u` reports state `failed`

#### Scenario: A single child rejected from acknowledged yields failed

- **GIVEN** umbrella order `po-u` in `acknowledged` with its only child order `po-c` in `acknowledged`
- **WHEN** a fulfillment status report with signal `orderRejected` moves `po-c` from `acknowledged` to `rejected`
- **THEN** `po-c` reports `rejected`, `po-u` reports `failed` — the roll-up applies the acknowledged → failed transition without a 409 — and exactly one `ProductOrderStateChangeEvent` is published with subject `po-u`

### Requirement: Umbrella roll-up is re-evaluated on child changes and on leaving an own-flow state

The umbrella roll-up SHALL be re-evaluated on each child order state change or acceptance and on leaving an own-flow state to `inProgress` (hold released, `informationProvided`). Leaving applies the delivered transition first; if the mapped state differs it moves to it and publishes one `ProductOrderStateChangeEvent`. Roll-up transitions MUST obey the ProductOrder transition set as modified by this delta (with its two umbrella exceptions), and MUST NOT move `inProgress` back to `acknowledged`.

#### Scenario: A resumed held umbrella completes when its children are already final

- **GIVEN** umbrella order `po-u` in `held` with child order `po-c` in `completed`
- **WHEN** the hold on `po-u` is released
- **THEN** the delivered hold release moves `po-u` to `inProgress` and the roll-up immediately moves it to `completed`; `po-u` reports state `completed` and two `ProductOrderStateChangeEvent`s are published with subject `po-u`, one reporting `inProgress` and one reporting `completed`

#### Scenario: A resumed pending umbrella completes when its children are already final

- **GIVEN** umbrella order `po-u` in `pending` with child order `po-c` in `completed`
- **WHEN** a fulfillment status report with signal `informationProvided` moves `po-u` from `pending` to `inProgress`
- **THEN** the roll-up immediately moves `po-u` to `completed`, `po-u` reports state `completed`, and two `ProductOrderStateChangeEvent`s are published with subject `po-u`, one reporting `inProgress` and one reporting `completed`

#### Scenario: A resumed umbrella with children in progress stays inProgress

- **GIVEN** umbrella order `po-u` in `held` with child order `po-c` in progress
- **WHEN** the hold on `po-u` is released
- **THEN** `po-u` returns to `inProgress`, the roll-up maps to `inProgress`, and no `ProductOrderStateChangeEvent` is published for `po-u` beyond the delivered hold-release event

#### Scenario: Accepting a child order while the umbrella is inProgress does not return it to acknowledged

- **GIVEN** umbrella order `po-u` in `inProgress` with no child order
- **WHEN** child order `po-c` referencing `po-u` is accepted in state `acknowledged`
- **THEN** `po-u` remains `inProgress` — the roll-up does not move it back to `acknowledged` — and no `ProductOrderStateChangeEvent` is published with subject `po-u`

### Requirement: Child orders cannot extend an umbrella whose roll-up is final

Child-order intake MUST reject a child order naming an umbrella order whose roll-up state is final — `completed`, `failed` or `partial` — with a TMF-shaped 409 naming the parent order and its state, on both entries; no order is created. The roll-up mapping applies only while an umbrella is `acknowledged` or `inProgress`; a completed, failed or partial roll-up state is final and no child order can reference the umbrella.

#### Scenario: A child order naming a completed umbrella is rejected

- **GIVEN** umbrella order `po-u` (agreement `agr-1`, customer `c-1`) rolled up to `completed` by its completed child order `po-c1`, and active project `proj-1` of `c-1` with released site `site-b`
- **WHEN** CPQ submits a child order carrying parent `po-u`, agreement `agr-1`, project `proj-1` and place `site-b`
- **THEN** the response is 409 with a TMF-shaped error body naming `po-u` and its state `completed`, no order is created, and `po-u` remains `completed` with no `ProductOrderStateChangeEvent` published for it

#### Scenario: A child order naming a failed or partial umbrella is rejected

- **GIVEN** umbrella order `po-u` whose roll-up state is `failed` (or `partial`), and active project `proj-1` of `c-1` with released site `site-b`
- **WHEN** CPQ submits a child order carrying parent `po-u`, the parent's agreement, project `proj-1` and place `site-b`
- **THEN** the response is 409 with a TMF-shaped error body naming `po-u` and its roll-up state, and no order is created

#### Scenario: The async entry applies the final-roll-up rejection

- **GIVEN** umbrella order `po-u` rolled up to `completed`
- **WHEN** a child order naming `po-u` arrives over the asynchronous channel
- **THEN** no order is created and the asynchronous entry receives the rejection naming `po-u` and its state `completed`

### Requirement: An umbrella with no child order never maps to a completion outcome

An umbrella order with no child order SHALL report `acknowledged` while it is `acknowledged` and `inProgress` once it is `inProgress` or leaves `held` or `pending` for `inProgress`; zero children MUST NEVER map to a completion outcome (`completed`, `failed`, `partial` or `cancelled`).

#### Scenario: A resumed held umbrella with no child order stays inProgress

- **GIVEN** umbrella order `po-u` in `held` with no child order
- **WHEN** the hold on `po-u` is released
- **THEN** `po-u` returns to `inProgress`, the roll-up maps zero children to `inProgress` — not `completed` — and no `ProductOrderStateChangeEvent` is published for `po-u` beyond the delivered hold-release event

#### Scenario: A resumed pending umbrella with no child order stays inProgress

- **GIVEN** umbrella order `po-u` in `pending` with no child order
- **WHEN** a fulfillment status report with signal `informationProvided` moves `po-u` from `pending` to `inProgress`
- **THEN** `po-u` reports `inProgress` — zero children do not map to a completion outcome — and no further `ProductOrderStateChangeEvent` is published for `po-u` beyond the delivered transition event

### Requirement: Umbrella orders are fulfilled only through their child orders

An umbrella order MUST NOT itself be fulfilled: accepting it SHALL NOT create service orders for its items and SHALL NOT produce an orchestration plan for its own items. Its scope is fulfilled only through its child orders, and each child order (and each transactional-path order) follows the delivered decomposition and orchestration chain.

#### Scenario: An agreement-path order produces no service orders and no plan

- **GIVEN** a valid agreement-path order `po-u` with items and places
- **WHEN** `po-u` is accepted and its acceptance event is consumed
- **THEN** the response is 201 with `po-u` in state `acknowledged`, no service order is created for `po-u`, and no orchestration plan exists for `po-u`

#### Scenario: A revision of an umbrella order produces no service orders and no plan

- **GIVEN** accepted umbrella order `po-u`
- **WHEN** a revision supplementing `po-u` is accepted and its acceptance event is consumed
- **THEN** no service order is created for the revision and no orchestration plan exists for it

#### Scenario: A transactional-path order is fulfilled as delivered

- **GIVEN** a valid transactional-path order `po-t` with items
- **WHEN** `po-t` is accepted and its acceptance event is consumed
- **THEN** service orders are created for `po-t` by the delivered decomposition

#### Scenario: A child order is fulfilled as delivered

- **GIVEN** child order `po-c` referencing umbrella `po-u` has been accepted
- **WHEN** the acceptance event of `po-c` is consumed
- **THEN** service orders are created for `po-c` and `po-c` walks the delivered fulfillment chain

### Requirement: Child orders reference the agreement, parent order and project

A non-revision submission carrying a parent-order or project reference is a child order; it MUST carry a parent order that exists and is an umbrella order (not a child order or revision), the parent's agreement, and an `active` project of the order's customer. Without either reference, an agreement-path submission is an umbrella order. A missing or invalid reference MUST reject the order with a TMF-shaped 400 naming it and the reason on both entries; references are retrievable on the order.

#### Scenario: A child order with three valid references is accepted

- **GIVEN** umbrella order `po-u` for customer `c-1` carrying agreement `agr-1`, and active project `proj-1` belonging to `c-1` with released site `site-a`
- **WHEN** CPQ submits a child order carrying parent `po-u`, agreement `agr-1`, project `proj-1` and place `site-a`
- **THEN** the response is 201 with the child order in state `acknowledged`, the parent, agreement and project references are retrievable from the child order, its `ProductOrderCreateEvent` carries them, and the order is linked to `site-a`

#### Scenario: A missing project reference is rejected

- **WHEN** a submission carries parent `po-u` and agreement `agr-1` but no project reference
- **THEN** the response is 400 with a TMF-shaped error body naming the missing project reference, and no order is created

#### Scenario: A missing agreement reference is rejected

- **WHEN** a submission carries parent `po-u` and project `proj-1` but no agreement reference
- **THEN** the response is 400 with a TMF-shaped error body naming the missing agreement reference, and no order is created

#### Scenario: A project reference without a parent-order reference is rejected

- **GIVEN** umbrella order `po-u` carrying agreement `agr-1` and active project `proj-1` belonging to the order's customer
- **WHEN** a submission carries agreement `agr-1` and project `proj-1` but no parent-order reference
- **THEN** the response is 400 with a TMF-shaped error body naming the missing parent-order reference — it is evaluated as an incomplete child order, not an umbrella order — and no order is created

#### Scenario: An unknown parent order is rejected

- **WHEN** a child order's parent reference names an order that does not exist
- **THEN** the response is 400 with a TMF-shaped error body naming the parent reference, and no order is created

#### Scenario: A child order cannot be a parent

- **GIVEN** child order `po-c` references `po-u`
- **WHEN** a submission names `po-c` as its parent order
- **THEN** the response is 400 with a TMF-shaped error body naming the reason, and no order is created

#### Scenario: A revision cannot be a parent order

- **GIVEN** revision `po-r` supplements umbrella order `po-u`
- **WHEN** a submission names `po-r` as its parent order
- **THEN** the response is 400 with a TMF-shaped error body naming the reason, and no order is created

#### Scenario: An agreement mismatch is rejected

- **GIVEN** umbrella order `po-u` carries agreement `agr-1`
- **WHEN** a child order references `po-u` and carries agreement `agr-2`
- **THEN** the response is 400 with a TMF-shaped error body naming the mismatch, and no order is created

#### Scenario: A project of another customer is rejected

- **GIVEN** project `proj-2` belongs to customer `c-2`
- **WHEN** a child order for customer `c-1` references `proj-2`
- **THEN** the response is 400 with a TMF-shaped error body naming the reason, and no order is created

#### Scenario: A closed project is rejected

- **GIVEN** project `proj-1` is in state `closed`
- **WHEN** a child order references `proj-1`
- **THEN** the response is 400 with a TMF-shaped error body naming the reason, and no order is created

#### Scenario: Reference lookup unavailable fails intake cleanly

- **GIVEN** the project-management service cannot be read
- **WHEN** a child order is submitted with `Idempotency-Key` `key-1`
- **THEN** the response is 503 with a TMF-shaped error body and no order is stored
- **AND WHEN** the same submission is retried with `key-1` once the service is readable again
- **THEN** exactly one order is created and returned

#### Scenario: The async entry applies the same validation

- **WHEN** a child order missing its project reference arrives over the asynchronous channel
- **THEN** no order is created and the asynchronous entry receives the rejection naming the missing reference
- **AND WHEN** the same submission is re-sent with the same idempotency key or `externalId`
- **THEN** the original rejection result is returned and no order is created

#### Scenario: Duplicate child order submission is idempotent

- **GIVEN** a child order accepted with `Idempotency-Key` `key-2` returned 201
- **WHEN** the same request is submitted again with `key-2`
- **THEN** the original status and body are returned and exactly one child order exists

#### Scenario: An unauthorized child order submission is rejected

- **WHEN** a caller without order-intake authorization submits a valid child order
- **THEN** the response is 403 with a TMF-shaped error body and no order is created
- **AND WHEN** a request arrives without a valid access token
- **THEN** the response is 401 with a TMF-shaped error body

### Requirement: Child orders target released sites of their project

A child order MUST name at least one site, and every place MUST be a site of the referenced project and in release state `released`. A place that is not a site of the referenced project MUST reject the order with a TMF-shaped 400 naming the site; a site that is not `released` MUST reject the order with a TMF-shaped 409 naming the site and its release state, on both entries. A rejected submission creates no order.

#### Scenario: A child order for a released site of its project is accepted

- **GIVEN** active project `proj-1` of customer `c-1` with released site `site-a`, and umbrella order `po-u` carrying agreement `agr-1`
- **WHEN** CPQ submits a child order carrying parent `po-u`, agreement `agr-1`, project `proj-1` and place `site-a`
- **THEN** the response is 201, the child order is linked to `proj-1` and `site-a`, and no new site is created

#### Scenario: A child order for an unreleased site is rejected

- **GIVEN** umbrella order `po-u` for customer `c-1` carrying agreement `agr-1`, and active project `proj-1` of `c-1` with unreleased site `site-a`
- **WHEN** CPQ submits a child order carrying parent `po-u`, agreement `agr-1`, project `proj-1` and place `site-a`
- **THEN** the response is 409 with a TMF-shaped error body naming `site-a` and its release state `unreleased`, and no order is created

#### Scenario: A child order naming a place that is not a site of the project is rejected

- **GIVEN** active project `proj-1` of `c-1` with site `site-a`, and site `site-x` that is not a site of `proj-1`
- **WHEN** a child order with valid parent and agreement references for `proj-1` carries place `site-x`
- **THEN** the response is 400 with a TMF-shaped error body naming `site-x` and that it is not a site of `proj-1`, and no order is created

#### Scenario: A child order with no place is rejected

- **WHEN** a child order referencing a valid parent order, agreement and project carries no place
- **THEN** the response is 400 with a TMF-shaped error body naming the missing site, and no order is created

#### Scenario: The async entry applies the site gate

- **GIVEN** umbrella order `po-u`, agreement `agr-1` and active project `proj-1` of `c-1` with unreleased site `site-a`
- **WHEN** a child order carrying place `site-a` arrives over the asynchronous channel
- **THEN** no order is created and the asynchronous entry receives the rejection naming `site-a` and its release state `unreleased`

### Requirement: Revisions keep the classification of the order they supplement

A revision — a submission carrying a `supplements` relationship — is classified by the order it supplements and is never a new umbrella: a revision of an umbrella order is an umbrella revision, of a child order a child-order revision, of a transactional-path order a transactional revision. A child-order revision inherits the original child's parent-order, agreement and project references; a different parent, agreement or project MUST be rejected with a TMF-shaped 400 naming the reference.

#### Scenario: A revision of a child order is a child-order revision, not an umbrella

- **GIVEN** released site `site-a` with its in-flight child order `po-c` referencing umbrella `po-u` and project `proj-1`
- **WHEN** CPQ submits a revision supplementing `po-c` that changes a product characteristic
- **THEN** the response is 201, the revision references `po-c`, carries the parent `po-u`, agreement and project `proj-1` references, and is not an umbrella order — it exposes no roll-up of its own and no new project is created

#### Scenario: A revision of an umbrella order remains an umbrella revision

- **GIVEN** umbrella order `po-u` carrying agreement `agr-1` with unreleased site `site-a` and no child orders
- **WHEN** CPQ submits a revision supplementing `po-u` that changes a product characteristic of `site-a`'s ordered scope
- **THEN** the response is 201, the revision references `po-u` and carries agreement `agr-1`, `site-a` remains `unreleased` in the project, and the revision is not a new umbrella order — it exposes no roll-up and cannot be referenced as a parent

#### Scenario: A revision inherits the original child's references when it names none

- **GIVEN** child order `po-c` of umbrella `po-u` (agreement `agr-1`) and project `proj-1`
- **WHEN** CPQ submits a revision supplementing `po-c` that carries no parent-order, agreement or project reference
- **THEN** the response is 201 and the revision carries the parent `po-u`, agreement `agr-1` and project `proj-1` references of `po-c`

#### Scenario: A revision naming a different parent, agreement or project is rejected

- **GIVEN** child order `po-c` of umbrella `po-u` (agreement `agr-1`) and project `proj-1`
- **WHEN** CPQ submits a revision supplementing `po-c` naming project `proj-2` of the same customer
- **THEN** the response is 400 with a TMF-shaped error body naming the project reference, and no revision is created
- **AND WHEN** a revision supplementing `po-c` names another umbrella order `po-u2` as its parent
- **THEN** the response is 400 with a TMF-shaped error body naming the parent reference, and no revision is created
- **AND WHEN** a revision supplementing `po-c` carries agreement `agr-2` instead of `agr-1`
- **THEN** the response is 400 with a TMF-shaped error body naming the agreement reference, and no revision is created

#### Scenario: A revision of a transactional-path order stays a transactional revision

- **GIVEN** transactional-path order `po-t` accepted
- **WHEN** CPQ submits a revision supplementing `po-t`
- **THEN** the response is 201 under the delivered revision rules, the revision references `po-t`, requires no parent-order, agreement or project reference, and is not an umbrella order

### Requirement: Revisions follow the site release lifecycle path

On revision intake the platform MUST determine the sites whose ordered scope — products, quantities, characteristics or places — the revision changes. Revisions of a child order or a transactional-path order follow the delivered revision rules. A revision of an umbrella order changing a `released` site's scope MUST be rejected with a TMF-shaped 409 naming the required path — `inFlightChange`, or `changeOrder` for a live site — while a change confined to `unreleased` sites is accepted in place.

#### Scenario: A revision of an umbrella order changing a released site's scope is rejected with the in-flight path

- **GIVEN** umbrella order `po-u` with released site `site-a` whose child order `po-c` is in flight
- **WHEN** CPQ submits a revision of `po-u` changing a product characteristic of the ordered scope covering `site-a`
- **THEN** the response is 409 with a TMF-shaped error body naming `site-a`, its release state `released` and the required path `inFlightChange`, and `po-u` is unchanged

#### Scenario: A revision of an umbrella order covering a freshly released site names the in-flight path

- **GIVEN** umbrella order `po-u` with site `site-a` released by a release command and no child order or active service created for it yet
- **WHEN** CPQ submits a revision of `po-u` changing a product characteristic of the ordered scope covering `site-a`
- **THEN** the response is 409 with a TMF-shaped error body naming `site-a`, its release state `released` and the required path `inFlightChange`, and `po-u` is unchanged

#### Scenario: A revision of an umbrella order changing a live site's scope is rejected with the change-order path

- **GIVEN** umbrella order `po-u` with live site `site-a` — released, and every active item of its released child order in state `completed`
- **WHEN** CPQ submits a revision of `po-u` changing a product characteristic of the ordered scope covering `site-a`
- **THEN** the response is 409 with a TMF-shaped error body naming `site-a` and the required path `changeOrder`, and `po-u` is unchanged

#### Scenario: A revision of an umbrella order changing an unreleased site's scope is applied in place

- **GIVEN** umbrella order `po-u` with unreleased site `site-a` and no child orders
- **WHEN** CPQ submits a revision of `po-u` changing a product characteristic of the ordered scope covering `site-a`
- **THEN** the response is 201 and the revision references `po-u`, `site-a` remains `unreleased` in the project, and no child order is created or amended

#### Scenario: A revision of a released site's child order is accepted as the in-flight change

- **GIVEN** released site `site-a` and its in-flight child order `po-c`
- **WHEN** CPQ submits a revision referencing `po-c` that changes a product characteristic
- **THEN** the response is 201 under the delivered revision rules and no site path rejection is returned

#### Scenario: A date-only revision of an umbrella order is accepted

- **GIVEN** umbrella order `po-u` with released site `site-a`
- **WHEN** CPQ submits a revision of `po-u` that changes only its requested completion date
- **THEN** the response is 201 under the delivered revision rules

#### Scenario: Release-state lookup unavailable fails intake cleanly

- **GIVEN** the project-management service cannot be read
- **WHEN** a revision of umbrella order `po-u` changing a product characteristic is submitted with `Idempotency-Key` `key-1`
- **THEN** the response is 503 with a TMF-shaped error body and no revision is stored
- **AND WHEN** the same submission is retried with `key-1` once the service is readable again
- **THEN** exactly one revision is created

#### Scenario: Re-submission returns the original rejection

- **GIVEN** a revision of `po-u` was rejected with 409 naming `site-a` under `Idempotency-Key` `key-3`
- **WHEN** the same submission is re-sent with `key-3`
- **THEN** the original rejection result is returned and neither order changes

#### Scenario: The async entry applies the same path rule

- **WHEN** a revision of `po-u` changing a released site's scope arrives over the asynchronous channel
- **THEN** no revision is created and the asynchronous entry receives the rejection naming the site and the required path

#### Scenario: An unauthorized revision is refused

- **WHEN** a caller without order-intake authorization submits a revision of `po-u`
- **THEN** the response is 403 with a TMF-shaped error body and no revision is created

### Requirement: Umbrella and child order changes are announced as TMF event notifications

Every roll-up change of an umbrella order MUST publish exactly one `ProductOrderStateChangeEvent` for the umbrella order, alongside the child's own events, with the order id as subject and `orderid`, a populated `correlationid`, and committed with the change. A roll-up that does not change the state, a redelivered child change and a rejected command MUST publish nothing.

#### Scenario: A child state change publishes for the child and a roll-up change publishes for the parent

- **GIVEN** umbrella order `po-u` in state `acknowledged` with child order `po-c` in state `acknowledged`
- **WHEN** `po-c` moves to `inProgress`
- **THEN** exactly one `ProductOrderStateChangeEvent` is published with subject `po-c` and `orderid` `po-c` reporting `inProgress`, and exactly one with subject `po-u` and `orderid` `po-u` reporting `inProgress`, both with a populated `correlationid`

#### Scenario: Child completion publishes for both orders

- **GIVEN** `po-u` in `inProgress` with child `po-c` in `inProgress`
- **WHEN** `po-c` completes
- **THEN** one `ProductOrderStateChangeEvent` with subject `po-c` reports `completed` and one with subject `po-u` reports `completed`

#### Scenario: A roll-up that does not change the state publishes no parent event

- **GIVEN** `po-u` in `inProgress` with children `po-c1` in `acknowledged` and `po-c2` in `inProgress`
- **WHEN** `po-c1` moves to `inProgress`
- **THEN** no `ProductOrderStateChangeEvent` is published with subject `po-u`

#### Scenario: A redelivered child change publishes nothing

- **GIVEN** `po-c`'s completion has been applied
- **WHEN** the same event is delivered again
- **THEN** no further event is published for either order

#### Scenario: A rejected child transition publishes nothing

- **WHEN** a child order state transition that the state machine forbids is rejected with 409
- **THEN** no event is published for the child or the parent

#### Scenario: A listener receives the parent and child events

- **GIVEN** a listener is registered on the platform event hub for `ProductOrderStateChangeEvent`
- **WHEN** a child order moves to `inProgress` and changes the umbrella's roll-up
- **THEN** the listener receives one event for the child and one event for the parent
