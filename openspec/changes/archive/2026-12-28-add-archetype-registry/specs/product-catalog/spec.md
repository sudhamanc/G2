# Spec Delta: product-catalog

## MODIFIED Requirements

### Requirement: Product specification management follows TMF620 and TMF630 conventions

The catalog SHALL expose product specifications as TMF620 v5 resources supporting create, read by id, update and collection retrieval, each resource carrying `id`, `href` and `@type`. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, `fields=` selection, and filtering by `lifecycleStatus` and `name`. Updates MUST accept `application/merge-patch+json`. Unknown ids MUST return a TMF-shaped 404; invalid payloads a TMF-shaped 400.

#### Scenario: Create and retrieve a product specification

- **WHEN** a catalog manager submits a valid product specification creation request with a name, an active archetype and a declaration for each of its applicable modifiers
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href` and `@type`, and a subsequent read by that id returns the same resource including its archetype and modifier declaration

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more product specifications exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items and headers `X-Total-Count` and `X-Result-Count` whose values are consistent with the query

#### Scenario: Partial update via merge-patch

- **GIVEN** an existing product specification with a name and a description
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` changing only the description
- **THEN** the response has status 200, the description is updated, and the name and every other field are unchanged

#### Scenario: Reading an unknown specification returns a TMF 404

- **WHEN** a client reads product specification id `ps-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

#### Scenario: Invalid creation payload is rejected

- **WHEN** a catalog manager submits a creation request with no name
- **THEN** the response has status 400 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no specification is created

#### Scenario: Collection is filterable by lifecycle state

- **GIVEN** specifications exist in states `draft`, `test` and `active`
- **WHEN** a client requests the collection filtered by `lifecycleStatus=test`
- **THEN** every returned item reports `lifecycleStatus` `test`, and no item in another state is returned

## ADDED Requirements

### Requirement: Product specifications declare an archetype and modifiers

A product specification version MUST declare an active archetype by code and a declaration for every modifier that archetype applies. A creation omitting the archetype or an applicable modifier, declaring a non-applicable or duplicate modifier, naming an unknown or retired archetype or modifier, giving a disallowed value or invalid quantity bounds MUST be rejected with a TMF-shaped 400 naming the offending item, storing nothing.

#### Scenario: A valid declaration is stored and readable

- **WHEN** a catalog manager creates a product specification version with name `Managed SD-WAN`, archetype `managed-hardware-service` and the eight declarations `siteBound` `yes`, `equipmentOwnership` `rental`, `delivery` `onNet`, `buildRequired` `no`, `billingModel` `flatRecurring`, `install` `self`, `highAvailability` `no`, and `quantitySeat` minimum 1 maximum 50
- **THEN** the response has status 201 and reading the version returns archetype `managed-hardware-service` and each modifier declaration with its value or bounds

#### Scenario: Missing archetype is rejected

- **WHEN** a catalog manager submits a creation request with a name, characteristics and a full modifier declaration but no archetype
- **THEN** the response has status 400 with a TMF-shaped error naming `archetype`, and no specification is created

#### Scenario: Missing applicable modifier is rejected

- **GIVEN** archetype `managed-hardware-service` applies all eight modifier definitions
- **WHEN** a creation request declares seven of them and omits `install`
- **THEN** the response has status 400 with a TMF-shaped error naming `install`, and no specification is created

#### Scenario: Unknown archetype is rejected

- **WHEN** a catalog manager creates a specification naming archetype `smart-toaster`
- **THEN** the response has status 400 with a TMF-shaped error naming `smart-toaster`, and no specification is created

#### Scenario: Retired archetype is rejected

- **GIVEN** an archetype with status `retired`
- **WHEN** a catalog manager creates a specification naming that archetype's code
- **THEN** the response has status 400 with a TMF-shaped error naming the code and state `retired`, and no specification is created

#### Scenario: A modifier not applicable to the archetype is rejected

- **GIVEN** an archetype whose applicable modifiers do not include `equipmentOwnership`
- **WHEN** a creation for that archetype declares `equipmentOwnership` `rental`
- **THEN** the response has status 400 with a TMF-shaped error naming `equipmentOwnership` and the archetype, and no specification is created

#### Scenario: A disallowed modifier value is rejected

- **WHEN** a creation for `managed-hardware-service` declares `install` with value `sneaky`
- **THEN** the response has status 400 with a TMF-shaped error naming `install` and `sneaky`, and no specification is created

#### Scenario: An invalid quantity range is rejected

- **WHEN** a creation for `managed-hardware-service` declares all eight modifiers, with `quantitySeat` minimum 100 maximum 10, and separately with `quantitySeat` minimum 0 maximum 50
- **THEN** each request returns status 400 with a TMF-shaped error naming `quantitySeat`, and no specification is created

#### Scenario: Registry unavailability fails cleanly

- **GIVEN** the archetype and modifier registry cannot be reached
- **WHEN** a catalog manager submits an otherwise valid creation request
- **THEN** the response has status 503 with a TMF-shaped error naming the registry, and no specification is created

### Requirement: The numeric quantity modifier carries bounds

A numeric modifier declaration MUST give a `minimum` and a `maximum` integer cardinality within the modifier definition's own bounds, with the minimum not greater than the maximum. A declaration missing either bound, or giving a bound outside the definition's range, MUST be rejected with a TMF-shaped 400 naming the modifier. An enumerated modifier declaration MUST give exactly one `value` from the definition's allowed values.

#### Scenario: Bounds outside the modifier definition are rejected

- **GIVEN** modifier `quantitySeat` is defined with minimum 1 and maximum 10000
- **WHEN** a declaration gives `quantitySeat` minimum 1 maximum 10001
- **THEN** the response has status 400 with a TMF-shaped error naming `quantitySeat`, and no specification is created

#### Scenario: Missing quantity bound is rejected

- **WHEN** a declaration gives `quantitySeat` only a `minimum` of 1 and no `maximum`
- **THEN** the response has status 400 with a TMF-shaped error naming `quantitySeat`, and no specification is created

### Requirement: The declaration is editable while draft and immutable once active

A product specification's `archetype` and `modifiers` MUST be content fields: patchable with `application/merge-patch+json` only while `draft` or `test`, revalidated against the registry on every change, and immutable once `active` or `retired` (a change returns a TMF-shaped 409, leaving them unchanged). Reads and `fields=` selection MUST expose them, and the collection MUST be filterable by `archetype` code.

#### Scenario: Patch while draft is revalidated and stored

- **GIVEN** a draft specification for `managed-hardware-service` with `install` `self`
- **WHEN** a catalog manager patches `install` to `pro`
- **THEN** the response has status 200, and reading the version returns `install` `pro` with all other declarations unchanged

#### Scenario: Patch with an invalid declaration is rejected

- **GIVEN** a draft specification for `managed-hardware-service`
- **WHEN** a catalog manager patches `install` to `sneaky`
- **THEN** the response has status 400 with a TMF-shaped error naming `install` and `sneaky`, and the stored declaration is unchanged

#### Scenario: An active version's declaration cannot change

- **GIVEN** an active product specification version with an archetype and modifier declaration
- **WHEN** a client sends a merge-patch changing its modifiers
- **THEN** the response has status 409 with a TMF-shaped error, and the stored declaration is unchanged

#### Scenario: Patch fails closed when the registry is unavailable

- **GIVEN** a draft product specification version with a valid archetype and modifier declaration and the archetype and modifier registry cannot be reached
- **WHEN** a catalog manager patches the `install` declaration
- **THEN** the response has status 503 with a TMF-shaped error naming the registry, and the stored declaration is unchanged

#### Scenario: Collection is filterable by archetype

- **GIVEN** specifications exist for archetypes `managed-hardware-service` and `pure-service`
- **WHEN** a client requests the collection filtered by `archetype=pure-service`
- **THEN** every returned item reports archetype `pure-service` and no specification of another archetype is returned

#### Scenario: Fields selection exposes the declaration

- **WHEN** a client reads a product specification with `fields=name,archetype,modifiers`
- **THEN** the body contains `id`, `href`, `name`, `archetype` and `modifiers` and omits other attributes

### Requirement: Lifecycle transitions revalidate the archetype and modifier declaration

Moving a product specification version to `test` or `active` MUST revalidate its declaration against the current registry. A stale declaration — retired or unknown archetype or modifier, missing applicable modifier, or disallowed value or bounds — MUST be rejected with a TMF-shaped 409 naming it, state unchanged, no event. An unreachable registry MUST fail closed with a TMF-shaped 503 naming it, state unchanged, no event.

#### Scenario: Activation refuses a declaration whose archetype was retired

- **GIVEN** a `test` product specification version declaring an archetype that was active when the version was created, and that archetype was later retired while no active product specification referenced it
- **WHEN** a catalog manager requests the transition to `active`
- **THEN** the response has status 409 with a TMF-shaped error naming the retired archetype and its state, the version remains `test`, and no `ProductSpecificationStateChangeEvent` is published

#### Scenario: Activation refuses a declaration whose modifier value was removed

- **GIVEN** a `test` product specification version declaring a modifier value that its archetype no longer allows, because the value was removed from the modifier definition while no active product specification used it
- **WHEN** a catalog manager requests the transition to `active`
- **THEN** the response has status 409 with a TMF-shaped error naming the modifier and the disallowed value, the version remains `test`, and no `ProductSpecificationStateChangeEvent` is published

#### Scenario: A stale draft version cannot move to test

- **GIVEN** a `draft` product specification version declaring a modifier that its archetype no longer applies, because the archetype's applicable modifiers were edited while no active product specification referenced it
- **WHEN** a catalog manager requests the transition to `test`
- **THEN** the response has status 409 with a TMF-shaped error naming the modifier, the version remains `draft`, and no `ProductSpecificationStateChangeEvent` is published

#### Scenario: Activation succeeds once the declaration is fixed

- **GIVEN** a `test` product specification version whose declared modifier value is no longer allowed
- **WHEN** the catalog manager patches that modifier to an allowed value and then requests the transition to `active`
- **THEN** the patch returns status 200, the transition returns status 200, the version reports `active`, and exactly one `ProductSpecificationStateChangeEvent` is published

#### Scenario: Activation fails closed when the registry is unavailable

- **GIVEN** a `test` product specification version with a valid declaration and the archetype and modifier registry cannot be reached
- **WHEN** a catalog manager requests the transition to `active`
- **THEN** the response has status 503 with a TMF-shaped error naming the registry, the version remains `test`, and no `ProductSpecificationStateChangeEvent` is published

### Requirement: Promotions carry the archetype and modifier declaration

An approved promotion MUST copy the source version's archetype and modifier declaration verbatim into the new version in the target environment, and the promoted version MUST continue to report the same archetype and modifier values. Rolling a promotion back MUST leave the restored version's declaration unchanged.

#### Scenario: Approval copies the declaration into the target environment

- **GIVEN** an active `dev` specification version with archetype `managed-hardware-service` and eight modifier values
- **WHEN** a promotion of that version to `test` is approved
- **THEN** the resulting `active` version in `test` reports archetype `managed-hardware-service` and the same eight modifier values

#### Scenario: Rollback restores the predecessor's declaration

- **GIVEN** a promoted version in `test` and a retired predecessor version carrying its own archetype and modifier declaration
- **WHEN** the promotion is rolled back
- **THEN** the restored predecessor reports its original archetype and modifier declaration

### Requirement: Promotion rollback revalidates the restored declaration

Rolling back a promotion MUST revalidate the rollback point's declaration against the current registry before restoring it to `active`. A stale declaration — retired or unknown archetype or modifier, missing applicable modifier, or disallowed value or bounds — MUST be refused with a TMF-shaped 409 naming it, leaving the promotion `promoted` and versions unchanged, no event or audit record. An unreachable registry MUST fail closed with a TMF-shaped 503 naming it, unchanged, no event.

#### Scenario: Rollback refuses a stale rollback point

- **GIVEN** a `promoted` promotion whose `retired` rollback point declares `install` `self`, and `self` was later removed from the allowed values of `install` while no active product specification declaration used it
- **WHEN** a catalog manager rolls the promotion back with the reason `restore previous`
- **THEN** the response has status 409 with a TMF-shaped error naming `install` and `self`, the promotion remains `promoted`, the rollback point remains `retired`, the promoted version remains `active`, and no `PromotionStateChangeEvent` is published

#### Scenario: Rollback fails closed when the registry is unavailable

- **GIVEN** a `promoted` promotion whose rollback point declaration is valid and the archetype and modifier registry cannot be reached
- **WHEN** a catalog manager rolls the promotion back with the reason `restore previous`
- **THEN** the response has status 503 with a TMF-shaped error naming the registry, the promotion remains `promoted`, the rollback point remains `retired`, the promoted version remains `active`, and no `PromotionStateChangeEvent` is published

#### Scenario: Rollback succeeds when the rollback point declaration is valid

- **GIVEN** a `promoted` promotion whose rollback point declaration matches the current registry
- **WHEN** a catalog manager rolls the promotion back with the reason `wrong characteristic default`
- **THEN** the response has status 200, the rollback point reports `active`, the promoted version reports `retired`, the promotion reports `rolledBack`, and exactly one `PromotionStateChangeEvent` is published

### Requirement: Product specification declaration changes are audited

Every successful creation or update that sets or changes a product specification version's archetype or modifier declaration MUST be recorded by the configuration audit trail, with prior and new declaration values on updates; a rejected declaration MUST write no audit record.

#### Scenario: A modifier change is audited with prior and new values

- **GIVEN** a draft specification for `managed-hardware-service` with `install` `self`
- **WHEN** a catalog manager patches `install` to `pro` with correlation id `corr-9`
- **THEN** exactly one audit record exists for the version whose `correlationid` is `corr-9` and which records prior value `self` and new value `pro` for `install`

#### Scenario: A rejected declaration writes no audit record

- **WHEN** a creation is rejected for a disallowed modifier value
- **THEN** no audit record is written for that specification
