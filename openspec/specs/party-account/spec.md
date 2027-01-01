# party-account Specification

> Status: delivered — baseline refined on delivery by add-party-account.

## Purpose

Defines the observable behavior of the party-account component: Galaxy holds references to the customer's parties, customer records and billing accounts (TMF629, TMF632, TMF666) without owning them, resolves the parties behind an order, and exposes them so ordering, billing and project views can attribute work to the right customer, site contact and billing account. Until the real party systems are onboarded, simulators stand in for them.

## Requirements

### Requirement: Party and customer references are resolvable

The component SHALL expose `Customer` (TMF629), `PartyRole` (TMF632) and `Account` (TMF666) references from registered systems of truth as TMF630-conformant resources; every reference MUST identify its system of record. Lookup by platform id and by external identifier MUST be supported; collections MUST support `offset`/`limit` paging with totals headers, `fields=` selection and filtering. An unknown external id MUST return a TMF-shaped 404 naming the id; no reference is ever invented.

#### Scenario: Resolve a customer by external id

- **GIVEN** a customer exists in the registered party system of record with external id `ext-cust-9`
- **WHEN** the component is asked to resolve customer `ext-cust-9`
- **THEN** it returns the customer reference including its id, name and the identifier of the system of record

#### Scenario: Resolve a billing account by external id

- **GIVEN** a billing account exists in the registered system of record with external id `ba-77`
- **WHEN** the component is asked to resolve billing account `ba-77`
- **THEN** it returns the account reference including its id, registered name and the identifier of the system of record

#### Scenario: Resolve a party role by external id

- **GIVEN** a party role exists in the registered system of record with external id `ext-party-3`
- **WHEN** the component is asked to resolve party role `ext-party-3`
- **THEN** it returns the party role reference including its id, role name and the identifier of the system of record

#### Scenario: Unknown reference is reported, not guessed

- **WHEN** the component is asked to resolve an external id that exists in no registered system
- **THEN** it returns a TMF-shaped 404 error naming the id, and no reference is invented

#### Scenario: Ambiguous external id is reported, not guessed

- **GIVEN** the same external id `r-a` is projected under more than one registered system of record
- **WHEN** the component is asked to resolve the reference with external id `r-a` directly
- **THEN** it returns a TMF-shaped 409 error with reason `StateConflict` reporting the reference as ambiguous across systems of record, and no row is picked arbitrarily

#### Scenario: Collection retrieval reports totals and honors field selection

- **GIVEN** more customer references exist than the requested page size
- **WHEN** a client requests the customer collection with `offset=0`, `limit=10` and `fields=name`
- **THEN** at most 10 references are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query, and each returned reference carries only the selected attributes

#### Scenario: Unauthenticated lookup is rejected

- **WHEN** a client without an access token requests any party-account reference
- **THEN** the response has status 401 with a TMF-shaped error body, and no reference data is returned

### Requirement: Party interactions are recorded

Party interactions relevant to order handling SHALL be recordable against a party, linkable to a related order, over sync REST and an async channel. Commands MUST accept a principal-scoped `Idempotency-Key`; a duplicate on the same path with the same key MUST return the original result, and keys MUST NOT collide across paths. Each interaction MUST carry type, timestamp and content, be retrievable per party and per order, and recording MUST be restricted to admin or order-operations callers.

#### Scenario: Interaction is linked to an order

- **WHEN** an interaction of type `query` is recorded for party `p-3` in connection with order `po-5`
- **THEN** the interaction is retrievable by party `p-3` and by order `po-5`, and carries its type, timestamp and content

#### Scenario: Duplicate interaction submission is idempotent

- **GIVEN** an interaction was recorded with `Idempotency-Key: key-3`
- **WHEN** the same recording request is submitted again with `key-3`
- **THEN** the second submission receives the same status and body as the first, and exactly one interaction exists

#### Scenario: Invalid interaction payload is rejected

- **WHEN** a recording request fails validation (for example a missing party reference or an unknown interaction type)
- **THEN** the response has status 400 with a TMF-shaped error body, and no interaction is recorded

#### Scenario: Caller without recording permission is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller records an interaction
- **THEN** the response has status 403 with a TMF-shaped error body, and no interaction is recorded

#### Scenario: Duplicate async recording with the same key produces one interaction

- **GIVEN** an interaction recording was processed over the async channel with `Idempotency-Key: key-4`
- **WHEN** the same recording arrives again over the async channel with `key-4`
- **THEN** the second recording receives the original result, and exactly one interaction exists

#### Scenario: Sync and async idempotency keys are scoped per entry path

- **GIVEN** an interaction was recorded synchronously with `Idempotency-Key: key-4`
- **WHEN** the same recording arrives over the async channel with `key-4`
- **THEN** the async recording is processed under its own key scope and is not deduplicated by the synchronous recording's key, and the synchronous recording remains unchanged — keys never collide across entry paths, and this isolation is the intended security behavior

### Requirement: Reference data stays current with the sources of truth

The component SHALL refresh its projected party, customer and account references from the registered systems of truth on a schedule and on demand; every reference MUST carry a last-synced timestamp so staleness is detectable. On-demand refresh MUST be triggerable over sync and async entries sharing one idempotent handler, restricted to admin callers. A failed sync MUST keep last-known-good references intact, record the failed sync run with its reason, and retry on the next schedule.

#### Scenario: On-demand refresh picks up a renamed customer

- **GIVEN** customer `c-1` was renamed in the system of record after the last sync
- **WHEN** an on-demand refresh is triggered for customer `c-1`
- **THEN** subsequent lookups return the new name, and the reference reports the refresh timestamp

#### Scenario: Scheduled sync picks up a new customer

- **GIVEN** a new customer exists in the system of record that the projection does not yet hold
- **WHEN** the scheduled sync runs
- **THEN** the new customer becomes resolvable through the component, and its reference carries the sync timestamp

#### Scenario: Source-of-truth failure keeps last-known-good and records the failure

- **GIVEN** customer `c-1` is projected with a known name
- **WHEN** a sync runs while the system of record is unavailable or times out
- **THEN** the projection still resolves `c-1` with its last-known-good name and last-synced timestamp, a sync-run record exists reporting the failure with its reason, and the next scheduled sync retries

#### Scenario: Staleness is detectable

- **GIVEN** a reference has not been refreshed within the expected interval
- **WHEN** the reference is read
- **THEN** it reports its last-synced timestamp, which shows the age of the data

#### Scenario: Duplicate refresh trigger is idempotent

- **GIVEN** an on-demand refresh was triggered with `Idempotency-Key: key-5`
- **WHEN** the same trigger is submitted again with `key-5`
- **THEN** the second submission receives the original result and exactly one sync run is performed for that trigger

#### Scenario: Non-admin cannot trigger a refresh

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller triggers an on-demand refresh
- **THEN** the response has status 403 with a TMF-shaped error body, and no sync run is started

### Requirement: Order party references are resolved with explicit reporting

The component SHALL resolve an order's party context: given the order's `relatedParty` entries and `billingAccount` reference, it returns the resolved references plus an explicit list of unresolvable references with reasons, and MUST NOT invent a reference. Resolution MUST be available over sync REST and an async channel. A duplicate submission on the same path with the same principal-scoped `Idempotency-Key` MUST return the original result, and keys MUST NOT collide across paths.

#### Scenario: Order intake resolves billing account

- **GIVEN** an incoming order references billing account `ba-77`
- **WHEN** the order's party context is resolved
- **THEN** the resolved context contains billing account `ba-77` with its registered name and system of record, and downstream consumers can retrieve it

#### Scenario: Unresolvable references are reported, not guessed

- **GIVEN** an incoming order references a billing account that cannot be resolved and a related party that cannot be resolved
- **WHEN** the order's party context is resolved
- **THEN** the result lists both references as unresolvable with a reason each, resolves nothing for them, and leaves no partial context behind

#### Scenario: Duplicate async resolution with the same key returns the original result

- **GIVEN** an order's party context was resolved over the async channel with `Idempotency-Key: key-1`
- **WHEN** the same resolution request arrives again over the async channel with `key-1`
- **THEN** the second request receives the original resolution result, and no second resolution is performed

#### Scenario: Sync and async resolution keys are scoped per entry path

- **GIVEN** an order's party context was resolved synchronously with `Idempotency-Key: key-1`
- **WHEN** the same resolution request arrives over the async channel with `key-1`
- **THEN** the async request is processed under its own key scope and is not deduplicated by the synchronous resolution's key — keys never collide across entry paths, and this isolation is the intended security behavior

#### Scenario: Invalid resolution request is rejected

- **WHEN** a client submits a resolution request whose party references fail validation (for example a malformed party reference)
- **THEN** the response has status 400 with a TMF-shaped error body naming the offending reference, and no resolution result is produced

#### Scenario: Unauthenticated resolution is rejected

- **WHEN** a client without an access token requests party-context resolution
- **THEN** the response has status 401 with a TMF-shaped error body, and no resolution is performed

### Requirement: Customer project managers see only assigned customers' party data

The component SHALL scope its customer, party-role and account collections, item reads and party-context resolution by the caller's coverage: customers assigned directly or covered by a user group the caller belongs to (for a program manager, its supervised union). A caller holding `customerProjectManager` MUST read only references of covered customers, and a direct request outside that coverage MUST be rejected with a TMF-shaped 403 carrying no item data. An admin SHALL see all customer data.

#### Scenario: PM collection query returns only assigned customers

- **GIVEN** a PM user assigned to customer A but not customer B, and the customer collection containing references of both customers
- **WHEN** the PM queries the customer collection with a valid access token
- **THEN** the response contains only customer A's references, and no reference of customer B appears in the body

#### Scenario: PM direct request for an unassigned customer is forbidden

- **GIVEN** a PM user not assigned to customer B
- **WHEN** the PM requests the reference of customer B by its identifier
- **THEN** the response has status 403 with non-empty `code` and `reason`, and the reference's data is not present in the response

#### Scenario: Admin sees all customers

- **GIVEN** an admin user and the customer collection containing references of customers A and B
- **WHEN** the admin queries the collection
- **THEN** the response contains references of both customers

#### Scenario: Group membership grants customer and party data on the next request

- **GIVEN** `pm-2` holds `customerProjectManager`, has no direct customer assignment, is member of user group `g-1` covering `customer-b`, and the customer, party-role and account collections hold references of `customer-a` and `customer-b`
- **WHEN** `pm-2` queries the customer, party-role and account collections
- **THEN** each response contains only `customer-b`'s references, and no `customer-a` reference appears in any of them

#### Scenario: Direct party read outside group coverage is forbidden

- **GIVEN** `pm-2` is member of group `g-1` covering `customer-b` with no direct assignment, and a customer reference of `customer-c` exists
- **WHEN** `pm-2` requests the reference of `customer-c` by its identifier
- **THEN** the response has status 403 with non-empty `code` and `reason`, and the reference's data is not present in the response

#### Scenario: Leaving a group revokes party data on the next request

- **GIVEN** `pm-2` is member of group `g-1` covering `customer-b` with no direct assignment
- **WHEN** an administrator removes `pm-2` from `g-1` and `pm-2` queries the customer collection and requests a `customer-b` reference
- **THEN** the collection returns no `customer-b` reference, and the direct request responds 403 with a TMF-shaped body and no item data

#### Scenario: Group coverage extends a program manager's supervised union for party data

- **GIVEN** `pgm-1` holds only the `programManager` role, oversees `pm-2` who has no direct assignment and is member of group `g-1` covering `customer-b`, and the customer collection holds references of `customer-b`
- **WHEN** `pgm-1` queries the customer collection
- **THEN** the response returns `customer-b`'s references

#### Scenario: Order party-context resolution follows group coverage

- **GIVEN** `pm-2` is member of group `g-1` covering `customer-b` with no direct assignment, party role reference `ext-pr-b` belongs to `customer-b`, and party role reference `ext-pr-c` belongs to `customer-c`
- **WHEN** `pm-2` resolves an order party context referencing `ext-pr-b` and `ext-pr-c`
- **THEN** the resolved context contains the party role of `ext-pr-b`, and the unresolvable list names `ext-pr-c`

### Requirement: Party role projection changes are published as events

When a sync introduces a new party role, the component SHALL publish a `PartyRoleCreateEvent`; when a sync changes an existing party role's attributes, it SHALL publish a `PartyRoleAttributeValueChangeEvent` (TMF632 event names). Each event MUST follow the platform event convention with the party role id as subject and the `correlationid` extension populated, committed in the same transaction as the projection change.

#### Scenario: New party role publishes a create event

- **GIVEN** a party role exists in the system of record that the projection does not yet hold
- **WHEN** a sync introduces it into the projection
- **THEN** exactly one `PartyRoleCreateEvent` is published with subject equal to the party role id and the `correlationid` extension populated

#### Scenario: Changed party role attributes publish an attribute-change event

- **GIVEN** party role `p-3` is projected with known attributes
- **WHEN** a sync detects changed attributes for `p-3` in the system of record
- **THEN** exactly one `PartyRoleAttributeValueChangeEvent` is published for `p-3` carrying the changed attributes

### Requirement: Customer and account changes publish no hub event

Customer and account reference changes SHALL NOT publish a hub event; they MUST be observable through the reference's last-synced timestamp and the sync-run record.

#### Scenario: Customer rename publishes no hub event

- **GIVEN** a listener registered on the platform event hub
- **WHEN** customer `c-1` is renamed in the system of record and a sync refreshes the projection
- **THEN** the listener receives no party-account event for the customer change, and the customer reference reports its updated last-synced timestamp
