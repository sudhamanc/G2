# Spec Delta: fulfillment-patterns

## ADDED Requirements

### Requirement: Archetypes are expressed by published fulfillment patterns

An archetype definition MUST reference a `published` fulfillment pattern version as its base pattern, and every pattern variant referenced by an archetype MUST reference a `published` pattern version. A reference to an unknown, `draft`, `test` or `retired` pattern MUST be rejected with a TMF-shaped 400 naming the pattern and its state, storing nothing.

#### Scenario: A draft base pattern is rejected

- **GIVEN** a fulfillment pattern version in state `draft`
- **WHEN** a service designer creates an archetype whose base `pattern` is that version
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern id and state `draft`, and no archetype is created

#### Scenario: A retired variant pattern is rejected

- **GIVEN** an existing archetype
- **WHEN** a merge-patch adds a `patternVariants` rule whose `pattern` reference is a `retired` version
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern id and state `retired`, and the archetype is unchanged

#### Scenario: Published patterns are accepted

- **GIVEN** a published pattern version whose single PONR-flagged step is named `Activation complete`
- **WHEN** a service designer creates an archetype with code `internet-backup`, name `Internet Backup`, `applicableModifiers` `["billingModel"]`, that base pattern and `ponrMilestone` `Activation complete`
- **THEN** the response has status 201 and reading the archetype returns the base pattern reference and status `active`

### Requirement: A fulfillment pattern is reserved by one active archetype

New archetypes MUST be expressed by a distinct published fulfillment pattern: a pattern version referenced by an active archetype, as base or variant, MUST NOT be referenced by any other active archetype, and the attempt MUST be rejected with a TMF-shaped 400 naming the pattern and the other archetype. Variations MUST be expressed through the archetype's modifiers and pattern variants, not by reusing a pattern for another archetype.

#### Scenario: Reusing another active archetype's base pattern is rejected

- **GIVEN** active archetype `pure-service` referencing published pattern `fp-pure-1`
- **WHEN** a service designer creates another archetype whose base pattern is `fp-pure-1`
- **THEN** the response has status 400 with a TMF-shaped error naming `fp-pure-1` and `pure-service`, and no archetype is created

#### Scenario: Reusing a pattern as another archetype's variant is rejected

- **GIVEN** active archetype `shared-connectivity` referencing published pattern `fp-shared-1`
- **WHEN** a service designer adds to archetype `pure-service` a variant rule with condition `[{"modifier": "billingModel", "value": "flatRecurring"}]` referencing `fp-shared-1`
- **THEN** the response has status 400 with a TMF-shaped error naming `fp-shared-1` and `shared-connectivity`

#### Scenario: A distinct published pattern version is accepted

- **GIVEN** active archetype `pure-service` referencing published pattern `fp-pure-1`
- **WHEN** a service designer creates a new published pattern version from `fp-pure-1` and creates archetype `ship-and-bill` referencing it with `ponrMilestone` equal to the new pattern's PONR-flagged milestone step name
- **THEN** the response has status 201 and both archetypes are active

### Requirement: Patterns referenced by archetypes are not retired

A `published` fulfillment pattern version referenced as the base pattern or a pattern variant of any archetype MUST NOT be retired: requesting its retirement MUST be rejected with a TMF-shaped 409 naming the archetype, leaving the pattern `published` and publishing no event. Archetypes and patterns carry no environment, so this guard is global and applies to every archetype, active or retired, and to base and variant references alike.

#### Scenario: Retiring an archetype's base pattern is refused

- **GIVEN** an active archetype `managed-hardware-service` whose base `pattern` is published version `fp-mhw-1`
- **WHEN** a service designer requests the transition of `fp-mhw-1` to `retired`
- **THEN** the response has status 409 with a TMF-shaped error naming `managed-hardware-service`, `fp-mhw-1` remains `published`, and no `FulfillmentPatternStateChangeEvent` is published

#### Scenario: Retiring an archetype variant pattern is refused

- **GIVEN** an active archetype whose `patternVariants` rule references published version `fp-construction-1`
- **WHEN** a service designer requests the transition of `fp-construction-1` to `retired`
- **THEN** the response has status 409 with a TMF-shaped error naming the archetype, `fp-construction-1` remains `published`, and no `FulfillmentPatternStateChangeEvent` is published

#### Scenario: A retired archetype's pattern is also protected

- **GIVEN** a retired archetype whose base `pattern` is published version `fp-legacy-1`
- **WHEN** a service designer requests the transition of `fp-legacy-1` to `retired`
- **THEN** the response has status 409 with a TMF-shaped error naming the retired archetype, `fp-legacy-1` remains `published`, and no `FulfillmentPatternStateChangeEvent` is published

### Requirement: The registry is seeded with the six fulfillment archetypes

The registry MUST be seeded active with the six baseline fulfillment archetypes: `shared-connectivity`, `dedicated-connectivity`, `managed-hardware-service`, `unified-communications`, `pure-service` and `professional-services`. Each MUST carry its baseline display name, reference a published pattern expressing its fulfillment chain, and declare non-empty applicable modifiers and a default soft-PONR milestone.

#### Scenario: The six archetypes are listed

- **WHEN** an authenticated client lists archetypes filtered by `status=active`
- **THEN** exactly six are returned: `shared-connectivity` Shared Connectivity, `dedicated-connectivity` Dedicated Connectivity, `managed-hardware-service` Managed Hardware + Service, `unified-communications` Unified Communications, `pure-service` Pure Service and `professional-services` Professional Services, each reporting a published pattern reference, a non-empty `applicableModifiers` list and a non-empty `ponrMilestone`

#### Scenario: Managed Hardware + Service applies every modifier

- **GIVEN** archetype `managed-hardware-service`
- **WHEN** the archetype and its base pattern are read
- **THEN** `applicableModifiers` contains all eight modifier codes, the base pattern is `published`, and its single PONR-flagged named milestone step is named `Service activated`, equal to the archetype's `ponrMilestone`

#### Scenario: Managed Hardware + Service seeds a construction variant

- **GIVEN** archetype `managed-hardware-service`
- **WHEN** the archetype is read
- **THEN** `patternVariants` contains a rule with condition `[{"modifier": "buildRequired", "value": "yes"}]` referencing a published pattern other than the base whose single PONR-flagged named milestone step is named `Construction complete`, with the variant's `ponrMilestone` override `Construction complete`

### Requirement: The registry is seeded with the eight modifier definitions

Modifier definitions MUST be seeded active for the eight baseline modifiers: `siteBound` yes|no; `equipmentOwnership` rental|byo|purchase; `delivery` onNet|offNet|partner|external; `buildRequired` yes|no; `billingModel` flatRecurring|tiered|perSeat|usage|oneTime|milestone; `install` self|pro|takeover|none; `highAvailability` yes|no; `quantitySeat` integer minimum 1 maximum 10000. Each MUST carry a display name and a non-empty `effect`.

#### Scenario: The eight modifiers are listed

- **WHEN** an authenticated client lists modifier definitions filtered by `status=active`
- **THEN** exactly eight are returned with the codes above, each active with a non-empty `name` and `effect`

#### Scenario: An enumerated modifier lists its allowed values

- **WHEN** modifier `delivery` is read
- **THEN** its `valueType` is `enumerated` and `allowedValues` is `onNet`, `offNet`, `partner`, `external`

#### Scenario: The quantity modifier is integer-typed

- **WHEN** modifier `quantitySeat` is read
- **THEN** its `valueType` is `integer`, `minimum` is 1, `maximum` is 10000, and no `allowedValues` is present

### Requirement: Pattern variants bind modifier conditions

An archetype's `patternVariants` MUST each declare a non-empty `condition` of `modifier`/`value` pairs and a published `pattern` reference, with an optional `ponrMilestone` override. Every condition modifier MUST be applicable and `enumerated`, and its `value` allowed by the definition; an empty condition, a non-applicable or integer modifier, or a disallowed value MUST be rejected with a TMF-shaped 400 naming the modifier and value.

#### Scenario: A valid variant is stored and readable

- **GIVEN** an archetype applicable to enumerated modifiers `buildRequired` and `delivery`
- **WHEN** a merge-patch adds a variant rule with condition `[{"modifier": "buildRequired", "value": "yes"}]` and a published pattern reference whose PONR-flagged milestone step matches the archetype's `ponrMilestone`
- **THEN** the response has status 200 and reading the archetype returns the variant with that condition and pattern reference

#### Scenario: A condition on a non-applicable modifier is rejected

- **GIVEN** an archetype whose applicable modifiers do not include `delivery`
- **WHEN** a variant rule declares condition `[{"modifier": "delivery", "value": "onNet"}]`
- **THEN** the response has status 400 with a TMF-shaped error naming `delivery` and the archetype, and nothing is stored

#### Scenario: A condition on the integer modifier is rejected

- **GIVEN** an archetype applicable to `quantitySeat`
- **WHEN** a variant rule declares condition `[{"modifier": "quantitySeat", "value": "5"}]`
- **THEN** the response has status 400 with a TMF-shaped error naming `quantitySeat`, and nothing is stored

#### Scenario: A condition value not allowed by the definition is rejected

- **GIVEN** an archetype applicable to `install`
- **WHEN** a variant rule declares condition `[{"modifier": "install", "value": "sneaky"}]`
- **THEN** the response has status 400 with a TMF-shaped error naming `install` and `sneaky`, and nothing is stored

#### Scenario: An empty condition is rejected

- **WHEN** a variant rule declares no condition pairs
- **THEN** the response has status 400 with a TMF-shaped error naming the variant condition, and nothing is stored

### Requirement: Variant conditions within an archetype are disjoint

Variant conditions within one archetype MUST be pairwise disjoint: no modifier combination may satisfy two variant rules. Saving an archetype whose variant conditions overlap MUST be rejected with a TMF-shaped 400 naming both conditions and the shared modifier; conditions that assign different values to a shared modifier are disjoint and accepted.

#### Scenario: Conditions that can both match are rejected

- **GIVEN** an archetype with variant condition `[{"modifier": "buildRequired", "value": "yes"}]`
- **WHEN** a variant rule with condition `[{"modifier": "delivery", "value": "offNet"}]` is added
- **THEN** the response has status 400 with a TMF-shaped error naming both conditions and stating they can both match, and the archetype is unchanged

#### Scenario: A narrower overlapping condition is rejected

- **GIVEN** an archetype with variant condition `[{"modifier": "buildRequired", "value": "yes"}]`
- **WHEN** a variant rule with condition `[{"modifier": "buildRequired", "value": "yes"}, {"modifier": "delivery", "value": "offNet"}]` is added
- **THEN** the response has status 400 with a TMF-shaped error naming both conditions

#### Scenario: Disjoint conditions are accepted

- **GIVEN** an archetype with variant condition `[{"modifier": "buildRequired", "value": "yes"}]`
- **WHEN** a variant rule with condition `[{"modifier": "buildRequired", "value": "no"}]` is added
- **THEN** the response has status 200 and both variant rules are stored

### Requirement: Resolution selects the variant matching the modifier combination

Resolving a product specification version id MUST evaluate that version's archetype variant conditions against its declared modifiers and return the variant whose condition is satisfied, or the base pattern when none matches. The result MUST be deterministic for the same declaration and registry state, reporting the resolved pattern version, the matched variant or none, and the effective soft-PONR milestone name and step id.

#### Scenario: A matching variant is selected

- **GIVEN** archetype `managed-hardware-service` with a variant rule for `buildRequired` `yes` referencing the construction pattern, and a product specification declaring `buildRequired` `yes`
- **WHEN** the product specification version id is resolved
- **THEN** the response has status 200 and reports the construction pattern with its version number, the matched variant, and `ponrMilestone` name `Construction complete` with the step id of that step in the construction pattern

#### Scenario: No variant matches falls back to the base pattern

- **GIVEN** the same archetype and a product specification declaring `buildRequired` `no`
- **WHEN** the product specification version id is resolved
- **THEN** the response reports the base pattern with its version number, no matched variant, and `ponrMilestone` name `Service activated` with the step id of that step in the base pattern

#### Scenario: A multi-modifier condition requires every pair

- **GIVEN** an archetype whose only variant rule requires `buildRequired` `yes` and `delivery` `offNet`, and two product specifications of that archetype
- **WHEN** the specifications declaring `buildRequired` `yes` `delivery` `offNet` and `buildRequired` `yes` `delivery` `onNet` are resolved
- **THEN** the first resolves to the variant pattern and the second to the base pattern

#### Scenario: Resolution is deterministic

- **GIVEN** a product specification version and an unchanged registry
- **WHEN** the version id is resolved twice
- **THEN** both responses are identical in resolved pattern, matched variant and PONR milestone

#### Scenario: Resolution has no side effects

- **WHEN** a product specification version id is resolved
- **THEN** no event is published and the archetype, modifier definitions and product specification are unchanged

### Requirement: A pattern referenced by an archetype carries one named PONR milestone

A pattern version referenced by an archetype as base or variant MUST carry exactly one step flagged PONR, and that step MUST be a named milestone step (a non-empty `name`). An archetype whose referenced pattern has no PONR-flagged step, more than one, or an unnamed PONR-flagged step MUST be rejected with a TMF-shaped 400 naming the pattern and the offending step.

#### Scenario: A pattern without a PONR-flagged step is rejected

- **GIVEN** a published pattern version whose steps are all `ponr` false
- **WHEN** a service designer creates an archetype referencing it as base
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern, and no archetype is created

#### Scenario: A pattern with two PONR-flagged steps is rejected

- **GIVEN** a published pattern version with two PONR-flagged named steps
- **WHEN** an archetype references it as a variant pattern
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern and both steps, and nothing is stored

#### Scenario: A pattern with an unnamed PONR-flagged step is rejected

- **GIVEN** a published pattern version whose single PONR-flagged step carries no name
- **WHEN** an archetype references it as base
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern and the step, and no archetype is created

### Requirement: The soft PONR milestone is configurable per archetype and modifier

Each archetype MUST declare a default `ponrMilestone` equal to the name of its base pattern's PONR-flagged milestone step. A variant MAY override it; the effective milestone for that combination is the override if present, else the archetype default, and MUST equal the PONR-flagged milestone step name of the variant's pattern. A mismatch MUST be rejected with a TMF-shaped 400 naming the milestone, pattern and variant.

#### Scenario: A default milestone not naming the base PONR step is rejected

- **GIVEN** a published base pattern whose PONR-flagged milestone step is named `Service activated`
- **WHEN** a service designer creates an archetype with base pattern that version and `ponrMilestone` `Install scheduled`
- **THEN** the response has status 400 with a TMF-shaped error naming `Install scheduled`, the pattern and its PONR step, and no archetype is created

#### Scenario: A variant pattern with a different PONR milestone needs an override

- **GIVEN** archetype `managed-hardware-service` with default `ponrMilestone` `Service activated`
- **WHEN** a variant rule for condition `buildRequired` `yes` references a published pattern whose PONR-flagged milestone step is named `Construction complete`, without a `ponrMilestone` override
- **THEN** the response has status 400 naming `Service activated`, the variant pattern and the variant, and nothing is stored

#### Scenario: A matching variant override is accepted

- **GIVEN** archetype `managed-hardware-service` with default `ponrMilestone` `Service activated`
- **WHEN** a variant rule for condition `buildRequired` `yes` references that pattern and declares `ponrMilestone` override `Construction complete`
- **THEN** the response has status 200 and reading the archetype returns the variant with override `Construction complete`

#### Scenario: Changing the configured milestone changes resolution

- **GIVEN** the seeded archetype `managed-hardware-service` whose `buildRequired` `yes` variant references the construction pattern with PONR milestone `Construction complete`
- **WHEN** a service designer patches that variant to reference another published pattern whose PONR-flagged milestone step is named `Build approved` and sets the override to `Build approved`
- **THEN** resolving a product specification with `buildRequired` `yes` returns that pattern and `ponrMilestone` name `Build approved` with its step id
