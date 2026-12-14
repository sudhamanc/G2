# Spec Delta

## MODIFIED Requirements

### Requirement: Orders are validated against the published catalog version they reference

An incoming order MUST be validated against the published catalog version its items reference: the referenced version MUST exist and item characteristics MUST satisfy the version's typed constraints. The version MUST be `active`, except that an item whose `action` is `modify` or `delete` MAY reference a version in state `retired`. A validation failure MUST reject the order with a TMF-shaped 400 naming the offending item and reason, and MUST NOT create a partially accepted order.

#### Scenario: Order citing an unknown catalog version is rejected

- **WHEN** CPQ submits an order whose item references product specification `ps-1` at a version that does not exist in the published catalog
- **THEN** the response has status 400 with a TMF-shaped error body naming the item and the missing version, and no order is created

#### Scenario: Invalid characteristic rejects the whole order

- **GIVEN** an order with two items, the second carrying a characteristic value outside its specification's constraints
- **WHEN** the order is submitted
- **THEN** the response has status 400 identifying the failing item and characteristic, and no order is created

#### Scenario: Order citing a non-active version is rejected

- **GIVEN** a product specification version in state `draft`
- **WHEN** CPQ submits an order whose item cites that version
- **THEN** the response has status 400 with a TMF-shaped error body naming the item and the version's state, and no order is created

#### Scenario: A disconnect order citing a retired version is accepted

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a disconnect order whose single item carries `action` `delete` and references that retired version with characteristics satisfying the version's constraints
- **THEN** the response has status 201 with a ProductOrder in state `acknowledged`, and exactly one `ProductOrderCreateEvent` is published for the order

#### Scenario: A change order citing a retired version is accepted

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a change order whose single item carries `action` `modify` and references that retired version with characteristics satisfying the version's constraints
- **THEN** the response has status 201 with a ProductOrder in state `acknowledged`, and the item's retired reference is retrievable from the accepted order

#### Scenario: A new-sales order citing a retired version is rejected with a reason

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a new-sales order whose item carries `action` `add` and references that retired version
- **THEN** the response has status 400 with a TMF-shaped error body naming the item, the version, its state `retired` and the reason that retired versions are not available for new sales, and no order is created

#### Scenario: A no-change item citing a retired version is rejected

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits an order whose item carries `action` `noChange` and references that retired version
- **THEN** the response has status 400 with a TMF-shaped error body naming the item and the reason, and no order is created

#### Scenario: One offending item rejects the whole order

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits an order with two items — one with `action` `modify` citing the retired version and one with `action` `add` citing the same retired version
- **THEN** the response has status 400 identifying the offending item, and no order is created — the valid lifecycle item does not produce a partially accepted order

#### Scenario: Characteristics of a retired version are still validated

- **GIVEN** a product specification version of `ps-1` in state `retired` whose integer characteristic `bandwidthMbps` is constrained to a minimum of 10 and a maximum of 1000
- **WHEN** CPQ submits a change order whose `modify` item cites that retired version with `bandwidthMbps` set to 5000
- **THEN** the response has status 400 naming the item and the characteristic, and no order is created

#### Scenario: A revision modifying an item onto a retired version is accepted

- **GIVEN** an order in state inProgress and a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a revision referencing that order whose `modify` item cites the retired version
- **THEN** the revision is accepted with status 201, references the original order, and the original order is unchanged apart from the revision relationship

#### Scenario: A revision adding a new-sale item onto a retired version is rejected

- **GIVEN** an order in state inProgress and a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a revision referencing that order whose new item carries `action` `add` and cites the retired version
- **THEN** the revision is rejected with status 400 naming the offending item and the version's state, and the original order is unchanged

#### Scenario: Asynchronous intake applies the same rule

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** the same new-sales order citing that retired version arrives over the asynchronous channel instead of REST
- **THEN** the order is not created and the asynchronous entry receives the same rejection result naming the item, the version's state and the reason
- **AND WHEN** the identical submission is re-sent with the same idempotency key or `externalId`
- **THEN** the original rejection result is returned again and no order is created