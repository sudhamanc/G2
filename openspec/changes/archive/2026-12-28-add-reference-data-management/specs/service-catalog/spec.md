# Spec Delta: service-catalog

## ADDED Requirements

### Requirement: Reference data entries follow TMF630 conventions

The component SHALL expose operational reference data entries of the types `milestoneCode` and `jeopardyCode` as TMF630-style resources supporting create, read by id, merge-patch update and collection retrieval. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, `fields=` selection, and filtering by `type` and `status`. Unknown ids MUST return a TMF-shaped 404; invalid payloads a TMF-shaped 400.

#### Scenario: Create and retrieve a jeopardy code

- **WHEN** an order operations user creates a reference data entry with type `jeopardyCode`, code `UNDERLAY_SLIP` and name `Underlay connectivity slipping past committed date`
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href`, `@type`, the submitted `type` and `code`, and `status` `active`, and a subsequent read by that id returns the same entry

#### Scenario: Collection is filterable by type and status

- **GIVEN** entries exist with types `milestoneCode` (active) and `jeopardyCode` (retired)
- **WHEN** a client requests the collection filtered by `type=jeopardyCode`
- **THEN** every returned item reports `type` `jeopardyCode` and no entry of another type is returned

#### Scenario: Unknown reference data id returns a TMF 404

- **WHEN** a client reads reference data entry id `rd-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Reference data entry shape and patchable fields

Every entry MUST carry `id`, `href`, `@type`, its `type`, a non-empty `code`, a non-empty `name`, a `status` of `active` or `retired`, and an optional `description` and typed key-value `attributes`. Patches MUST accept `application/merge-patch+json` and MUST allow changing `name`, `description` and `attributes` but never `type` or `code`.

#### Scenario: Attributes are stored and readable

- **WHEN** an entry is created with attributes `severity` = `high` (string) and `autoNotify` = `true` (boolean)
- **THEN** reading the entry returns those attributes with their values and value shapes preserved

#### Scenario: Patching code or type is refused

- **GIVEN** an existing entry with type `milestoneCode` and code `DESIGN_APPROVED`
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` attempting to change `code` to `DESIGN_OK`
- **THEN** the response has status 400 with a TMF-shaped error body, and the stored code remains `DESIGN_APPROVED`

### Requirement: Reference data types are fixed and validated

The set of reference data types in this component is exactly `milestoneCode` and `jeopardyCode`. A create request with a `type` outside this set, or with no `type`, MUST be rejected with status 400 and a TMF-shaped error body naming the offending value, storing nothing. Adding a new type is a code change and is out of scope for operations maintenance; entries within the fixed types are pure data.

#### Scenario: Unknown type is rejected

- **WHEN** an order operations user submits a create request with type `reasonCode`
- **THEN** the response has status 400 with a TMF-shaped error body naming `reasonCode`, and no entry is created

#### Scenario: Missing type is rejected

- **WHEN** a create request carries a code and name but no `type`
- **THEN** the response has status 400 with a TMF-shaped error body, and no entry is created

### Requirement: Catch-all reference values are not permitted

An entry MUST NOT be stored whose `code` or `name` is a reserved catch-all placeholder: case-insensitively `Generic`, `Unknown`, `N/A`, `None`, `Other`, `Misc`, `TBD`, `Various`, `Multiple`, `All`, `Default`. A create matching a reserved token MUST be rejected with status 400 and a TMF-shaped error body naming the offending value, storing nothing; a patch turning `name` into a reserved token MUST be rejected the same way, leaving the entry unchanged.

#### Scenario: A generic jeopardy code is rejected

- **WHEN** an order operations user submits a create request with type `jeopardyCode`, code `UNKNOWN` and name `Unknown delay`
- **THEN** the response has status 400 with a TMF-shaped error body naming `UNKNOWN`, and no entry is created

#### Scenario: A catch-all milestone name is rejected

- **WHEN** a create request carries type `milestoneCode`, code `M-42` and name `Other`
- **THEN** the response has status 400 with a TMF-shaped error body naming `Other`, and no entry is created

#### Scenario: A patch introducing a catch-all name is refused

- **GIVEN** an existing entry with name `Underlay Slip`
- **WHEN** a client sends a merge-patch changing the name to `Various`
- **THEN** the response has status 400 with a TMF-shaped error body, and the stored name remains `Underlay Slip`

### Requirement: Reference data codes are unique within a type

Within one type, no two entries MAY carry the same `code`, irrespective of status. A create whose `(type, code)` pair already exists MUST be rejected with status 409 and a TMF-shaped error body naming the existing entry, storing nothing. The same `code` under a different type MUST be accepted.

#### Scenario: Duplicate code within a type is a conflict

- **GIVEN** an active entry with type `milestoneCode` and code `CONSTRUCTION_START`
- **WHEN** a create request with type `milestoneCode` and code `CONSTRUCTION_START` is submitted
- **THEN** the response has status 409 with a TMF-shaped error body naming the existing entry, and no second entry is created

#### Scenario: The same code under another type is accepted

- **GIVEN** an entry with type `milestoneCode` and code `CONSTRUCTION_START`
- **WHEN** a create request with type `jeopardyCode` and code `CONSTRUCTION_START` is submitted
- **THEN** the response has status 201 and both entries exist under their respective types

### Requirement: Reference data entries are retired, never deleted

Entries move from `active` to `retired`; retirement is the only deactivation and entries are never hard-deleted, so history stays readable. A retirement MUST return status 200 and the entry MUST subsequently report `status` `retired` while remaining readable. A reactivation (retired → active) MUST be rejected with status 409 and a TMF-shaped error body, leaving the state unchanged. The exposed `status` is what consumers rely on to enforce active-only references.

#### Scenario: Retirement succeeds and the entry stays readable

- **GIVEN** an active entry with type `jeopardyCode` and code `UNDERLAY_SLIP`
- **WHEN** an order operations user retires it
- **THEN** the response has status 200, a subsequent read returns the entry with `status` `retired`, and the entry still appears in unfiltered collection retrieval

#### Scenario: Reactivating a retired entry is refused

- **GIVEN** a retired entry
- **WHEN** a client requests a transition back to `active`
- **THEN** the response has status 409 with a TMF-shaped error body, and the state remains `retired`

### Requirement: Reference data changes are published as events

Every successful create and every successful retirement MUST publish exactly one `ReferenceDataStateChangeEvent` on the platform event hub: CloudEvents 1.0 envelope, type `galaxy.service-catalog.ReferenceDataStateChangeEvent`, subject the entry id, `correlationid` extension, no `orderid`. The payload MUST identify the entry's `type`, `code` and new `status`; the outbox record MUST be written in the same transaction as the change. A rejected create or retirement MUST publish nothing.

#### Scenario: Creation publishes an event

- **WHEN** an entry with type `jeopardyCode` and code `PERMIT_DELAY` is created with correlation id `corr-1`
- **THEN** exactly one `ReferenceDataStateChangeEvent` is published whose subject is the entry id, whose payload reports type `jeopardyCode`, code `PERMIT_DELAY` and status `active`, and whose `correlationid` extension is `corr-1`

#### Scenario: Retirement publishes an event

- **GIVEN** an active entry
- **WHEN** it is retired with correlation id `corr-2`
- **THEN** exactly one `ReferenceDataStateChangeEvent` is published whose payload reports the entry's type, code and status `retired`

#### Scenario: A rejected create publishes no event

- **WHEN** a create is rejected because its code duplicates an existing entry
- **THEN** no `ReferenceDataStateChangeEvent` is published for that request

#### Scenario: A registered listener receives the event

- **GIVEN** a listener registered on the platform event hub for `ReferenceDataStateChangeEvent`
- **WHEN** an entry is created
- **THEN** the listener receives the event with the entry id as subject and the entry's type, code and status in the payload

### Requirement: Reference data mutations require the order-operations or admin role

Creating, updating and retiring reference data entries MUST require a caller holding the `order-operations` or `admin` role. Any other authenticated caller MUST be rejected with status 403 and a TMF-shaped error body, and nothing MUST be changed. A request with a missing or invalid access token MUST be rejected with status 401 and a TMF-shaped error body. Reading reference data requires a valid access token.

#### Scenario: A caller without the role is forbidden

- **GIVEN** an authenticated caller holding only the service-designer role
- **WHEN** the caller submits a valid reference data creation request
- **THEN** the response has status 403 with a TMF-shaped error body, and no entry is created

#### Scenario: An unauthenticated caller is unauthorized

- **WHEN** an unauthenticated client submits a reference data creation request
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no entry is created

#### Scenario: Order operations is authorized

- **GIVEN** an authenticated caller holding the order-operations role
- **WHEN** the caller submits a valid reference data creation request
- **THEN** the response has status 201 and the entry is created

#### Scenario: Any authenticated caller can read

- **GIVEN** a caller holding only the customer-project-manager role
- **WHEN** the caller reads the reference data collection
- **THEN** the response has status 200

### Requirement: Reference data creation is idempotent

Reference data creation MUST accept an `Idempotency-Key` header. Re-submitting a creation request with the same key MUST return the original result — the same status and the same resource id — and MUST NOT create a second entry.

#### Scenario: Re-submission with the same key returns the original result

- **GIVEN** a creation request with `Idempotency-Key` `key-1` returned status 201 for entry id `rd-1`
- **WHEN** the same creation request is submitted again with `Idempotency-Key` `key-1`
- **THEN** the response carries the original result with entry id `rd-1`, and exactly one entry exists for that request

#### Scenario: Different keys with conflicting codes conflict

- **GIVEN** a creation with `Idempotency-Key` `key-1` created entry `rd-1` with type `milestoneCode` and code `DESIGN_APPROVED`
- **WHEN** a second creation with `Idempotency-Key` `key-2` and the same type and code is submitted
- **THEN** the response has status 409, and no second entry is created

### Requirement: New reference data values take effect immediately without a code release

A successfully created or retired entry MUST be visible to every reader — API consumers and the Galaxy Studio reference-data screen — immediately, with no deployment or restart, and MUST be usable as a reference value by any consumer reading the registry. The Studio screen MUST let an order operations user create entries with validation feedback, list them filtered by type and status, edit name/description/attributes, and retire entries, via the same role-gated operations the API exposes.

#### Scenario: Operations adds a jeopardy code from the UI with no code release

- **GIVEN** an order operations user is signed in to Galaxy Studio with the order-operations role
- **WHEN** the user creates jeopardy code `UNDERLAY_SLIP` with name `Underlay connectivity slipping past committed date` on the reference-data screen
- **THEN** the entry appears in the screen's list immediately and is returned by the reference data collection filtered by `type=jeopardyCode`, with no deployment performed at any point

#### Scenario: The UI surfaces the catch-all rejection

- **GIVEN** an order operations user is on the reference-data screen
- **WHEN** the user submits a new entry whose code is `Generic`
- **THEN** the screen shows the validation error reported by the service (TMF-shaped 400 naming the reserved value) and no entry is created

#### Scenario: A retired code is immediately excluded from the active view

- **GIVEN** an active entry with type `milestoneCode`
- **WHEN** it is retired through the UI
- **THEN** the collection filtered by `status=active` no longer returns it, and the unfiltered collection still returns it with status `retired`