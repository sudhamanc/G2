# Spec Delta

## ADDED Requirements

### Requirement: Customer-scoped product-order reads return only orders of assigned customers

A customer-scoped caller (identity-access definition: `customerProjectManager` or `programManager`, not `admin`, `orderOperations`, `integrationEngineer` or `internalReadOnly`) SHALL read only product orders whose customer references include an assigned customer. A collection MUST list only those orders and count only them in `X-Total-Count` and `X-Result-Count`. A direct read outside the scope MUST return a TMF-shaped 403 with no order data; an unknown id MUST return a TMF-shaped 404.

#### Scenario: A project manager lists only assigned customers' orders

- **GIVEN** 384 product orders exist: 60 reference `customer-a` as their customer, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`, and 263 carry no customer reference; and user `galaxy-pm` holds the `customerProjectManager` role and is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` with `offset=0` and `limit=50`
- **THEN** the response is 200 with 50 orders, every returned order references `customer-a` as its customer, `X-Total-Count` is 60 and `X-Result-Count` is 50, and no order of `cust-1`, `customer-b`, `party-acme` or with no customer reference appears

#### Scenario: Paging totals count only visible orders

- **GIVEN** the same 384 orders and `galaxy-pm` assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` with `offset=50` and `limit=50`
- **THEN** the response is 200 with 10 orders, `X-Total-Count` is 60 and `X-Result-Count` is 10, and no order outside `customer-a` appears

#### Scenario: The state filter counts only visible orders

- **GIVEN** 5 `customer-a` orders are in state `inProgress`, 7 `customer-b` orders are in state `inProgress`, and 9 orders with no customer reference are in state `inProgress`; and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder?state=inProgress`
- **THEN** the response is 200 with 5 orders, every returned order references `customer-a` and reports state `inProgress`, and `X-Total-Count` is 5

#### Scenario: A project manager reads an assigned customer's order by id

- **GIVEN** product order `po-a` references `customer-a` as its customer and has 2 items; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-a`
- **THEN** the response is 200 with the order and its 2 items

#### Scenario: A project manager cannot read another customer's order by id

- **GIVEN** product order `po-b` references `customer-b` as its customer and has 2 items; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and the response body contains no order fields, items, external id or customer reference

#### Scenario: A project manager cannot read an order with no customer reference

- **GIVEN** product order `po-n` carries no `relatedParty` entry with role `customer`; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no order data is returned

#### Scenario: A project manager reading an unknown order id receives 404

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/7f0c0f0e-0000-4000-8000-000000000000` which matches no order
- **THEN** the response is 404 with a TMF `Error` body

#### Scenario: A program manager reads the union of supervised customers

- **GIVEN** `pgm-1` holds only the `programManager` role and oversees `pm-1` (assigned to `customer-a`) and `pm-2` (assigned to `customer-b`); 384 product orders exist: 60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme` and 263 with no customer reference
- **WHEN** `pgm-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` with `limit=100`
- **THEN** the response is 200 with `X-Total-Count` 77 (the 60 `customer-a` and 17 `customer-b` orders), and no `cust-1`, `party-acme` or no-customer order appears

#### Scenario: A caller holding a scoped role and an unrestricted role reads all orders

- **GIVEN** `pm-ops` holds both `customerProjectManager` (assigned to `customer-a`) and `orderOperations`, product order `po-a` references `customer-a`, product order `po-n` carries no customer reference, and the 384 orders exist
- **WHEN** `pm-ops` requests `GET /tmf-api/productOrderingManagement/v5/productOrder`
- **THEN** the response is 200 with `X-Total-Count` 384
- **AND WHEN** `pm-ops` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n`
- **THEN** the response is 200 with the order data

#### Scenario: Umbrella, child and revision orders follow the same customer rule

- **GIVEN** product order `po-u` is an umbrella order for `customer-a`, `po-c` is a child order referencing `po-u` whose customer reference is `customer-a`, `po-r` is a revision supplementing `po-u` whose customer reference is `customer-a`, and `po-u2` is an umbrella order for `customer-b`; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests each of `GET /tmf-api/productOrderingManagement/v5/productOrder/po-u`, `.../po-c`, `.../po-r` and `.../po-u2`
- **THEN** `po-u`, `po-c` and `po-r` return 200 with the order data, and `po-u2` returns 403 with a TMF `Error` body and no order data

#### Scenario: The Project Portal hierarchy still reads a project's umbrella and child orders

- **GIVEN** a customer project of `customer-a` has umbrella order `po-u` and child order `po-c`, both carrying `customer-a` as their customer, and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` (the caller the Project Portal hierarchy panel uses) requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-u` and `GET /productOrder/po-c`
- **THEN** both responses are 200 with the order data, so the portal renders the umbrella roll-up and its child orders unchanged

#### Scenario: Unassignment removes order access on the next request

- **GIVEN** `galaxy-pm` is assigned to `customer-a` and reads `GET /productOrder/po-a` with 200, and an administrator then unassigns `galaxy-pm` from `customer-a`
- **WHEN** `galaxy-pm` next requests `GET /productOrder/po-a`
- **THEN** the response is 403 with a TMF `Error` body and no order data

### Requirement: Product-order customer attribution for scoping follows stored references and revision inheritance

A product order's customer for read scoping is the customer parties it references (`relatedParty` with role `customer`), as stored at the time of the read. A revision that carries no customer reference of its own MUST belong to the customer of the order it supplements; a revision that carries its own customer reference belongs to that customer.

#### Scenario: A transactional revision without relatedParty inherits the supplemented order's customer

- **GIVEN** transactional order `po-t` references `customer-a` and is in state `inProgress`; revision `po-r` supplements `po-t`, is in state `inProgress`, and carries no `relatedParty` entry with role `customer`; `galaxy-pm` holds `customerProjectManager` and is assigned only to `customer-a`; `pm-b` holds `customerProjectManager` and is assigned only to `customer-b`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-r`
- **THEN** the response is 200 with the revision data
- **AND WHEN** `pm-b` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-r`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no order data is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder?state=inProgress`
- **THEN** `po-r` is among the returned orders and `X-Total-Count` counts it

#### Scenario: A revision of an order with no customer stays hidden from scoped callers

- **GIVEN** transactional order `po-n` carries no customer reference; revision `po-rn` supplements `po-n` and carries no customer reference; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-rn`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder`
- **THEN** `po-rn` does not appear in the returned orders

#### Scenario: A revision carrying its own customer reference belongs to that customer

- **GIVEN** transactional order `po-t` references `customer-a`; revision `po-r2` supplements `po-t` and carries `customer-b` as its customer reference; `galaxy-pm` is assigned only to `customer-a`; `pm-b` is assigned only to `customer-b`
- **WHEN** `pm-b` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-r2`
- **THEN** the response is 200 with the revision data
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-r2`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned

#### Scenario: Changing an order's customer reference changes who can read it

- **GIVEN** product order `po-a` references `customer-a` and is in state `inProgress`; `galaxy-pm` is assigned only to `customer-a`; `pm-b` is assigned only to `customer-b`
- **WHEN** an authorized caller sends `PATCH /tmf-api/productOrderingManagement/v5/productOrder/po-a` with `application/merge-patch+json` setting `relatedParty` to reference `customer-b`
- **THEN** `pm-b` requests `GET /productOrder/po-a` and receives 200 with the order data, and `po-a` appears in `pm-b`'s collection
- **AND WHEN** `galaxy-pm` requests `GET /productOrder/po-a`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned, and `po-a` is absent from `galaxy-pm`'s collection

### Requirement: Product-order sub-resource reads follow the order's customer scoping

Item-relationship reads and cancellation reads of a product order MUST apply the same customer scoping as the order itself. A customer-scoped caller MUST receive a TMF-shaped 403 with no data for a sub-resource of an order outside the caller's scope, and a TMF-shaped 404 for an unknown order or cancellation id.

#### Scenario: A project manager reads their order's item relationships

- **GIVEN** product order `po-a` references `customer-a` and has 2 item relationships; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-a/productOrderItemRelationship`
- **THEN** the response is 200 with 2 relationship resources, `X-Total-Count` is 2 and `X-Result-Count` is 2

#### Scenario: Item-relationship reads of an out-of-scope order are forbidden

- **GIVEN** product order `po-b` references `customer-b` and has 2 item relationships, and product order `po-n` has no customer reference and has 2 item relationships; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b/productOrderItemRelationship`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no relationship resource or count is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n/productOrderItemRelationship`
- **THEN** the response is 403 with a TMF `Error` body and no relationship resource or count is returned

#### Scenario: Cancellation reads follow the order's customer

- **GIVEN** cancellation `c-a` belongs to product order `po-a` of `customer-a`, cancellation `c-b` belongs to product order `po-b` of `customer-b`, and cancellation `c-n` belongs to an order with no customer reference; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/cancelProductOrder/c-a`
- **THEN** the response is 200 with the cancellation resource
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/cancelProductOrder/c-b` and `.../c-n`
- **THEN** each response is 403 with a TMF `Error` body and no cancellation data

#### Scenario: An unknown product-order or cancellation id returns 404

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/7f0c0f0e-0000-4000-8000-000000000000/productOrderItemRelationship` and `GET /tmf-api/productOrderingManagement/v5/cancelProductOrder/7f0c0f0e-0000-4000-8000-000000000000`
- **THEN** each response is 404 with a TMF `Error` body

### Requirement: Non-manager product-order readers keep full access

Callers who are not customer-scoped — administrators, order operations, integration engineering, internal read-only users, users holding none of the scoped roles and machine callers authenticated with a client-credentials token — SHALL read every product order regardless of customer, including orders with no customer reference, with collection totals counting all orders. Writes and their authorization are unchanged.

#### Scenario: An administrator reads all orders including orders with no customer

- **GIVEN** the 384 product orders exist (60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 with no customer) and `admin-1` holds the `admin` role
- **WHEN** `admin-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n` (the order with no customer reference)
- **THEN** the collection returns 200 with `X-Total-Count` 384 and `X-Result-Count` 50, no order is excluded by customer, and `po-n` returns 200 with its data

#### Scenario: Order operations reads all orders

- **GIVEN** `ops-1` holds the `orderOperations` role and the 384 orders exist
- **WHEN** `ops-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b` (an order of `customer-b`)
- **THEN** the collection returns 200 with `X-Total-Count` 384, and `po-b` returns 200 with its data

#### Scenario: A machine caller reads all orders

- **GIVEN** a client-credentials token for a registered system (for example the service-ordering client) and the 384 orders exist
- **WHEN** the system requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n` (the order with no customer reference)
- **THEN** the collection returns 200 with `X-Total-Count` 384, and `po-n` returns 200 with its data

#### Scenario: An internal read-only user reads all orders

- **GIVEN** `ro-1` holds only the `internalReadOnly` role and the 384 orders exist
- **WHEN** `ro-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the collection returns 200 with `X-Total-Count` 384, and `po-b` returns 200 with its data

#### Scenario: A user holding none of the scoped roles reads all orders

- **GIVEN** `cat-1` holds only the `catalogManager` role and the 384 orders exist
- **WHEN** `cat-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder`
- **THEN** the response is 200 with `X-Total-Count` 384

## MODIFIED Requirements

### Requirement: Order commands require order-intake authorization

Submitting orders, requesting cancellation, submitting revisions, placing and releasing holds and creating item relationships MUST require an authenticated caller authorized for order intake. A request with a missing or invalid access token MUST be rejected with status 401 and an authenticated caller without the order-intake authorization with status 403, each with a TMF-shaped error body and no state change. Reading orders requires a valid access token and a policy allow.

#### Scenario: Unauthenticated submission is rejected

- **WHEN** a client without a token submits a valid ProductOrder
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no order is created

#### Scenario: Caller without order-intake authorization is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller submits a valid ProductOrder
- **THEN** the response has status 403 with a TMF-shaped error body, and no order is created

#### Scenario: Authorized machine caller is accepted

- **GIVEN** an authenticated caller authorized for order intake
- **WHEN** the caller submits a valid ProductOrder
- **THEN** the response has status 201 and the order is created

#### Scenario: A policy-denied caller cannot read orders

- **GIVEN** an authenticated caller whose policy decision on an order read is deny
- **WHEN** the caller requests `GET /tmf-api/productOrderingManagement/v5/productOrder`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned

### Requirement: Order and item audit history is queryable following TMF630 conventions

The component SHALL expose read-only audit-history collections queryable by entity (order or order item), action, actor and time window, following TMF630 conventions: `offset`/`limit` paging with `X-Total-Count` and `X-Result-Count` headers, and `fields=` attribute selection. Entries SHALL be ordered by timestamp descending. Reads SHALL require audit-history read authorization; a customer project manager MUST be refused.

#### Scenario: An auditor retrieves an item's history

- **WHEN** an authorized caller requests the audit history of order item `po-1001-item-2` filtered to action `update`
- **THEN** the response is 200 with only `update` entries for that item, newest first, and `X-Total-Count` and `X-Result-Count` headers matching the result set

#### Scenario: History is filtered by time window

- **WHEN** a caller requests the history of order `po-1001` for the window `2027-01-01T00:00Z` to `2027-01-31T23:59Z`
- **THEN** only entries with timestamps inside that window are returned, and entries outside it are not

#### Scenario: An unauthorized caller is refused

- **WHEN** a caller without audit-history read authorization requests an audit history
- **THEN** the response is 403 with a TMF `Error` body and no entries are disclosed

#### Scenario: History of an unknown entity is not found

- **WHEN** a caller requests the audit history of order item `po-9999-item-9` that does not exist
- **THEN** the response is 404 with a TMF `Error` body

#### Scenario: A project manager cannot read audit history

- **GIVEN** `galaxy-pm` holds the `customerProjectManager` role and is assigned to `customer-a`, and order `po-a` of `customer-a` has audit entries
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/auditRecord?entityId=po-a`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no audit entries are disclosed
