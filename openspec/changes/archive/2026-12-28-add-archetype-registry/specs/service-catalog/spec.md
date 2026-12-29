# Spec Delta: service-catalog

## ADDED Requirements

### Requirement: Archetype registry resources follow TMF630 conventions

The service catalog SHALL expose archetype definitions as TMF630-style resources supporting create, read by id, merge-patch update and collection retrieval. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, `fields=` selection and filtering by `status`. Unknown ids MUST return a TMF-shaped 404, invalid payloads a TMF-shaped 400, and no DELETE operation MAY exist.

#### Scenario: Create and retrieve an archetype

- **GIVEN** a published pattern version whose single PONR-flagged milestone step is named `Delivery confirmed`
- **WHEN** a service designer creates an archetype with code `ship-and-bill`, name `Ship & Bill`, that pattern as base `pattern`, `ponrMilestone` `Delivery confirmed`, `applicableModifiers` `["billingModel"]` and no variants
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href`, `@type` `Archetype`, code `ship-and-bill` and `status` `active`, and a subsequent read by that id returns the same definition

#### Scenario: Collection is filterable by status and paged

- **GIVEN** active and retired archetypes exist
- **WHEN** a client requests the collection with `status=retired`, `offset=0` and `limit=2`
- **THEN** every returned item reports `status` `retired`, at most two items are returned, and `X-Total-Count` and `X-Result-Count` are consistent with the query

#### Scenario: Unknown archetype id returns a TMF 404

- **WHEN** a client reads archetype id `ar-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

#### Scenario: An invalid archetype payload is rejected

- **WHEN** a service designer submits an archetype creation request with no `code`
- **THEN** the response has status 400 with a TMF-shaped error naming `code`, and no archetype is created

#### Scenario: Merge-patch edits the description

- **GIVEN** an existing archetype with a name and a description
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` changing only the description
- **THEN** the response has status 200, the description is updated, and the name and every other field are unchanged

### Requirement: Archetype definition shape and immutable identity

Every archetype MUST carry a unique non-empty `code` (immutable after creation), a non-empty `name`, optional `description`, a `status` of `active` or `retired`, a required `pattern` reference, a required `ponrMilestone`, non-empty `applicableModifiers` codes and optional `patternVariants`. A duplicate `code` MUST return a TMF-shaped 409 naming the existing archetype; a patch changing `code` MUST return a TMF-shaped 400, leaving it unchanged.

#### Scenario: A duplicate code is a conflict

- **GIVEN** an archetype with code `pure-service`
- **WHEN** a service designer creates another archetype with code `pure-service`
- **THEN** the response has status 409 with a TMF-shaped error naming the existing archetype, and no second archetype is created

#### Scenario: Patching the code is refused

- **GIVEN** an archetype with code `pure-service`
- **WHEN** a client sends a merge-patch setting `code` to `pure`
- **THEN** the response has status 400 with a TMF-shaped error, and the stored code remains `pure-service`

#### Scenario: A missing applicable modifier list is rejected

- **WHEN** a service designer creates an archetype without `applicableModifiers`
- **THEN** the response has status 400 with a TMF-shaped error naming `applicableModifiers`, and no archetype is created

### Requirement: Archetype applicable modifiers are active modifier definitions

A code listed in an archetype's `applicableModifiers` MUST reference an active modifier definition: an unknown code, or one whose modifier definition is `retired`, MUST be rejected with a TMF-shaped 400 naming the code, storing nothing. The same rule applies when an edit adds a code to `applicableModifiers`.

#### Scenario: An unknown applicable modifier code is rejected

- **WHEN** a service designer creates an archetype with `applicableModifiers` `["billingModel", "magic"]`
- **THEN** the response has status 400 with a TMF-shaped error naming `magic`, and no archetype is created

#### Scenario: A retired applicable modifier code is rejected

- **GIVEN** a modifier definition with code `surgeProtection` is `retired` and an active archetype that no active product specification references
- **WHEN** a service designer patches that archetype to add `surgeProtection` to its `applicableModifiers`
- **THEN** the response has status 400 with a TMF-shaped error naming `surgeProtection` and state `retired`, and the archetype is unchanged

### Requirement: Modifier definition resources follow TMF630 conventions

The service catalog SHALL expose modifier definitions as TMF630-style resources supporting create, read by id, merge-patch update and collection retrieval, with `offset`/`limit` and `X-Total-Count`/`X-Result-Count` headers, `fields=` selection and `status` filtering, each carrying `id`, `href` and `@type` `Modifier`. Unknown ids MUST return a TMF-shaped 404, invalid payloads a TMF-shaped 400, and no DELETE operation MAY exist.

#### Scenario: Create and retrieve a modifier definition

- **WHEN** a service designer creates a modifier definition with code `warrantyCoverage`, name `Warranty coverage`, effect `Adds warranty coverage`, `valueType` `enumerated` and `allowedValues` `["none", "standard", "extended"]`
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href`, `@type` `Modifier`, the submitted code and `status` `active`, and a read by that id returns the same definition

#### Scenario: Unknown modifier id returns a TMF 404

- **WHEN** a client reads modifier definition id `md-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Modifier definition shape and immutable identity

Every modifier definition MUST carry a unique non-empty `code` (immutable after creation), a non-empty `name`, optional `description`, a non-empty `effect`, a `valueType` of `enumerated` or `integer` (immutable after creation), and a `status` of `active` or `retired`. A duplicate `code` MUST return a TMF-shaped 409 naming the existing definition; a patch changing `code` or `valueType` MUST return a TMF-shaped 400, leaving them unchanged.

#### Scenario: An enumerated modifier is stored and readable

- **WHEN** a service designer creates a modifier with code `supportTier`, `valueType` `enumerated` and `allowedValues` `["standard", "premium", "platinum"]`
- **THEN** the response has status 201 and reading the definition returns `valueType` `enumerated` and those three allowed values

#### Scenario: An integer modifier is stored and readable

- **WHEN** a service designer creates a modifier with code `seatCount`, `valueType` `integer`, `minimum` 1 and `maximum` 500
- **THEN** the response has status 201 and reading the definition returns `valueType` `integer`, minimum 1 and maximum 500

#### Scenario: A duplicate modifier code is a conflict

- **GIVEN** a modifier definition with code `install`
- **WHEN** another modifier definition with code `install` is created
- **THEN** the response has status 409 with a TMF-shaped error naming the existing definition, and no second definition is created

#### Scenario: Patching code or value type is refused

- **GIVEN** a modifier definition with code `install` and `valueType` `enumerated`
- **WHEN** a client sends a merge-patch changing `valueType` to `integer`
- **THEN** the response has status 400 with a TMF-shaped error, and the value type remains `enumerated`

#### Scenario: Editing a modifier's name and effect is allowed

- **GIVEN** an active modifier definition
- **WHEN** a client sends a merge-patch changing its `name` and `effect`
- **THEN** the response has status 200 and reading the definition returns the new name and effect with `code` and `valueType` unchanged

### Requirement: Modifier value domains are validated

A modifier definition's value domain MUST be valid: an `enumerated` modifier MUST declare a non-empty list of unique `allowedValues`, and an `integer` modifier MUST declare a `minimum` and `maximum` with minimum not above maximum. An invalid domain on creation or edit MUST be rejected with a TMF-shaped 400 naming the offending domain, storing nothing.

#### Scenario: An empty or duplicate allowed-value list is rejected

- **WHEN** a create declares `valueType` `enumerated` with an empty `allowedValues` list, and separately with `["self", "self"]`
- **THEN** each request returns status 400 with a TMF-shaped error naming `allowedValues`, and no modifier is created

#### Scenario: An integer domain with minimum above maximum is rejected

- **WHEN** a create declares `valueType` `integer` with `minimum` 10 and `maximum` 5
- **THEN** the response has status 400 with a TMF-shaped error naming the domain, and no modifier is created

### Requirement: Archetype and modifier definitions are retired, never deleted

Archetype and modifier definitions move only from `active` to `retired`; they are never deleted and a retired definition MUST NOT be reactivated (409). Retirement MUST return 200 reporting `retired` and keep the definition readable. Retiring an archetype referenced by an active product specification, or a modifier referenced by an active archetype, MUST be rejected with a TMF-shaped 409 naming the referrer, status unchanged.

#### Scenario: Retirement succeeds and the definition stays readable

- **GIVEN** an active modifier definition
- **WHEN** a service designer retires it
- **THEN** the response has status 200, a subsequent read reports `status` `retired`, and the unfiltered collection still returns it

#### Scenario: Reactivating a retired definition is refused

- **GIVEN** a retired archetype definition
- **WHEN** a client requests a transition back to `active`
- **THEN** the response has status 409 with a TMF-shaped error, and the status remains `retired`

#### Scenario: Retiring an archetype referenced by an active product specification is refused

- **GIVEN** an active archetype referenced by an active product specification version `ps-1`
- **WHEN** a service designer retires the archetype
- **THEN** the response has status 409 with a TMF-shaped error naming `ps-1`, and the archetype remains `active`

#### Scenario: Retiring a modifier referenced by an active archetype is refused

- **GIVEN** an active modifier listed in the `applicableModifiers` of an active archetype
- **WHEN** a service designer retires the modifier
- **THEN** the response has status 409 with a TMF-shaped error naming the archetype, and the modifier remains `active`

### Requirement: Registry edits that would invalidate active product specifications are refused

An edit to an archetype's `applicableModifiers`, `ponrMilestone`, `pattern` or `patternVariants`, or to a modifier's value domain, MUST be rejected with a TMF-shaped 409 naming an active product specification version whose declaration would become invalid, storing nothing. Edits that keep every active declaration valid MUST succeed and apply to later resolutions immediately.

#### Scenario: Removing an applicable modifier used by an active specification is refused

- **GIVEN** an active archetype that lists `billingModel` among its applicable modifiers and an active product specification version declaring that archetype with `billingModel` `flatRecurring`
- **WHEN** a service designer patches the archetype to remove `billingModel` from `applicableModifiers`
- **THEN** the response has status 409 with a TMF-shaped error naming the specification version, and the archetype is unchanged

#### Scenario: Removing an allowed value used by an active specification is refused

- **GIVEN** an active product specification version declaring `install` `pro` under `managed-hardware-service`
- **WHEN** a service designer edits modifier `install` so `pro` is no longer an allowed value
- **THEN** the response has status 409 with a TMF-shaped error naming the specification version, and the modifier domain is unchanged

#### Scenario: An edit that keeps declarations valid succeeds

- **GIVEN** active product specifications declaring `install` `self` and `install` `pro`
- **WHEN** a service designer removes the unused value `none` from the allowed values of modifier `install`
- **THEN** the response has status 200 and reading the modifier returns allowed values `self`, `pro`, `takeover`

### Requirement: Registry reference guards span all environments and fail closed

The retirement and edit guards MUST consider active product specification versions in every environment (`dev`, `test` and `prod`). Those guards, and the archetype resolution read, MUST fail closed when the product catalog cannot be reached: the operation MUST be rejected with a TMF-shaped 503 naming the unavailable product catalog, nothing MUST be changed and no event MUST be published.

#### Scenario: An active specification in another environment blocks retirement

- **GIVEN** an active archetype referenced by an active product specification version in environment `prod`
- **WHEN** a service designer retires the archetype
- **THEN** the response has status 409 with a TMF-shaped error naming the specification version, and the archetype remains `active`

#### Scenario: An active specification in another environment blocks an invalidating edit

- **GIVEN** an active product specification version in environment `prod` declaring `install` `pro` under `managed-hardware-service`
- **WHEN** a service designer removes `pro` from the allowed values of modifier `install`
- **THEN** the response has status 409 with a TMF-shaped error naming the specification version, and the modifier domain is unchanged

#### Scenario: Retirement fails closed when the product catalog is unavailable

- **GIVEN** the product catalog cannot be reached
- **WHEN** a service designer retires an active archetype
- **THEN** the response has status 503 with a TMF-shaped error naming the product catalog, the archetype remains `active`, and no `ArchetypeStateChangeEvent` is published

#### Scenario: An invalidating edit fails closed when the product catalog is unavailable

- **GIVEN** the product catalog cannot be reached
- **WHEN** a service designer changes the allowed values of an active modifier
- **THEN** the response has status 503 with a TMF-shaped error naming the product catalog, the modifier is unchanged, and no audit record is written

#### Scenario: Resolution fails closed when the product catalog is unavailable

- **GIVEN** the product catalog cannot be reached
- **WHEN** the resolution operation is called with a specification version id
- **THEN** the response has status 503 with a TMF-shaped error naming the product catalog, and no event is published

### Requirement: Registry changes are published as events

Every successful archetype create or retirement MUST publish exactly one `galaxy.service-catalog.ArchetypeStateChangeEvent`, and every successful modifier create or retirement one `galaxy.service-catalog.ModifierStateChangeEvent`, in the CloudEvents convention: subject the resource id, `correlationid` extension, no `orderid`, in the same transaction. The payload MUST name the code and new status; content edits and rejected changes MUST publish nothing.

#### Scenario: Archetype creation publishes an event

- **WHEN** a service designer creates an archetype with code `ship-and-bill` and correlation id `corr-1`
- **THEN** exactly one `ArchetypeStateChangeEvent` is published with the archetype id as subject, payload naming code `ship-and-bill` and status `active`, and `correlationid` `corr-1`

#### Scenario: Modifier retirement publishes an event

- **GIVEN** an active modifier definition with code `surgeProtection` that no active archetype lists
- **WHEN** a service designer retires it
- **THEN** exactly one `ModifierStateChangeEvent` is published whose subject is the modifier id and whose payload names code `surgeProtection` and status `retired`

#### Scenario: A content edit publishes nothing

- **GIVEN** an existing archetype definition
- **WHEN** a service designer patches its description
- **THEN** no `ArchetypeStateChangeEvent` is published

#### Scenario: A rejected create publishes nothing

- **WHEN** an archetype create is rejected because its code duplicates an existing archetype
- **THEN** no `ArchetypeStateChangeEvent` is published

#### Scenario: A registered listener receives the event

- **GIVEN** a listener registered on the platform event hub for `ArchetypeStateChangeEvent`
- **WHEN** an archetype is created
- **THEN** the listener receives the event with the archetype id as subject and its code and status in the payload

### Requirement: Archetype and modifier mutations require the service-designer role

Creating, updating and retiring archetype and modifier definitions MUST require the service-designer role. Any other authenticated caller MUST be rejected with status 403 and a TMF-shaped error, and a missing or invalid token with status 401, each with nothing changed. Reading archetypes, modifier definitions and resolution results requires a valid access token.

#### Scenario: A caller without the role is forbidden

- **GIVEN** an authenticated caller holding only the catalog-manager role
- **WHEN** the caller creates an archetype
- **THEN** the response has status 403 with a TMF-shaped error, and no archetype is created

#### Scenario: An unauthenticated caller is unauthorized

- **WHEN** an unauthenticated client creates a modifier definition
- **THEN** the response has status 401 with a TMF-shaped error whose `code` and `reason` are non-empty

#### Scenario: A service designer is authorized

- **GIVEN** an authenticated caller holding the service-designer role
- **WHEN** the caller creates a valid modifier definition
- **THEN** the response has status 201

#### Scenario: Any authenticated caller can read

- **GIVEN** a caller holding only the customer-project-manager role
- **WHEN** the caller reads the archetype collection
- **THEN** the response has status 200

### Requirement: Archetype and modifier creation are idempotent

Creating an archetype or modifier definition MUST accept an `Idempotency-Key` header. Re-submitting a creation with the same key MUST return the original status and resource id and MUST NOT create a second definition; a different key with the same code MUST return a TMF-shaped 409.

#### Scenario: Re-submission with the same key returns the original result

- **GIVEN** a creation request with `Idempotency-Key` `key-1` returned status 201 for archetype id `ar-1`
- **WHEN** the same creation request is submitted again with `key-1`
- **THEN** the response carries the original result with id `ar-1`, and exactly one archetype exists

#### Scenario: A different key with the same code conflicts

- **GIVEN** a creation with `Idempotency-Key` `key-1` created modifier `md-1` with code `powerRedundancy`
- **WHEN** a second creation with `Idempotency-Key` `key-2` and code `powerRedundancy` is submitted
- **THEN** the response has status 409 with a TMF-shaped error, and no second definition is created

### Requirement: Archetype and modifier configuration changes are audited

Every successful creation, content edit and retirement of an archetype or modifier definition MUST write one immutable audit record through the existing audit trail — actor, timestamp, action, target resource and code, correlation id, and prior and new values on edits. The audit collection MUST accept the new entity types as filters. Rejected operations MUST write nothing.

#### Scenario: An edit is audited with prior and new values

- **GIVEN** an archetype definition with name `Ship & Bill`
- **WHEN** a service designer patches its name to `Ship and Bill` with correlation id `corr-7`
- **THEN** exactly one audit record exists for that archetype whose actor is the service designer, whose `correlationid` is `corr-7`, and which records prior value `Ship & Bill` and new value `Ship and Bill`

#### Scenario: The audit trail filters by entity type

- **GIVEN** audit records exist for archetypes and for modifiers
- **WHEN** a client requests the audit collection filtered by entity type `archetype`
- **THEN** only archetype audit records are returned

#### Scenario: A rejected create writes no audit record

- **WHEN** a modifier create is rejected for an invalid value domain
- **THEN** no audit record is written for that request

### Requirement: Archetype resolution is a read-only query

The service catalog SHALL expose a read-only archetype resolution operation accepting a product specification version id and returning the archetype, modifier declaration, matched variant or none, resolved pattern version and effective soft-PONR milestone name and step id. It MUST not change configuration or publish events. An unknown version id MUST return 404; a retired archetype or stale declaration MUST return 409 naming the archetype or modifier.

#### Scenario: A valid specification resolves

- **GIVEN** a product specification version declaring archetype `managed-hardware-service` and modifiers matching its applicable modifiers
- **WHEN** a client submits that version id to the resolution operation
- **THEN** the response has status 200 and reports the archetype, the modifier declaration, the matched variant or none, the resolved pattern version and the effective PONR milestone name and step id

#### Scenario: An unknown specification version id returns 404

- **WHEN** the resolution operation is called with version id `ps-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body, and no event is published

#### Scenario: Resolving against a retired archetype is a conflict

- **GIVEN** a product specification version whose archetype has since been retired
- **WHEN** the version is resolved
- **THEN** the response has status 409 with a TMF-shaped error naming the retired archetype

#### Scenario: A stale draft declaration is reported as a conflict

- **GIVEN** a draft product specification version declaring `billingModel` for an active archetype that no active product specification references, and `billingModel` has been removed from that archetype's applicable modifiers
- **WHEN** the draft version is resolved
- **THEN** the response has status 409 with a TMF-shaped error naming `billingModel`, and no event is published
