# Spec Delta

## ADDED Requirements

### Requirement: Customer-scoped service-order reads return only orders of assigned customers

A customer-scoped caller (identity-access definition: `customerProjectManager` or `programManager`, not `admin`, `orderOperations`, `integrationEngineer` or `internalReadOnly`) SHALL read only service orders whose product order carries an assigned customer reference at read time. A collection MUST list only those orders and count only them in `X-Total-Count` and `X-Result-Count`. A direct read outside scope MUST return a TMF-shaped 403 with no data; an unknown id MUST return a TMF-shaped 404.

#### Scenario: A project manager lists only assigned customers' service orders

- **GIVEN** 100 service orders exist: 30 belong to product orders whose customer is `customer-a`, 20 to `customer-b`, 10 to `cust-1`, and 40 to product orders with no customer reference; and user `galaxy-pm` holds the `customerProjectManager` role and is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder` with `offset=0` and `limit=50`
- **THEN** the response is 200 with 30 orders, every returned order belongs to `customer-a`, `X-Total-Count` is 30 and `X-Result-Count` is 30, and no service order of `customer-b`, `cust-1` or a product order with no customer reference appears

#### Scenario: Service-order paging totals count only visible orders

- **GIVEN** the same 100 service orders and `galaxy-pm` assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder` with `offset=20` and `limit=10`
- **THEN** the response is 200 with 10 orders, `X-Total-Count` is 30 and `X-Result-Count` is 10, and every returned order belongs to `customer-a`

#### Scenario: The state filter counts only visible orders

- **GIVEN** 4 `customer-a` service orders are in state `inProgress`, 6 `customer-b` service orders are in state `inProgress`, and 8 service orders of product orders with no customer reference are in state `inProgress`; and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?state=inProgress`
- **THEN** the response is 200 with 4 orders, every returned order belongs to `customer-a` and reports state `inProgress`, and `X-Total-Count` is 4

#### Scenario: A service order belongs to the customer of its originating product order

- **GIVEN** service order `so-a` was decomposed from product order `po-a` of `customer-a`, `so-b` from `po-b` of `customer-b`, and `so-n` from a product order with no customer reference; and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a`
- **THEN** the response is 200 with the service order and its items
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-b` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** each response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no service order data is returned

#### Scenario: Service orders of a child order follow the same customer rule

- **GIVEN** child product order `po-c` of `customer-a` has service order `so-c`, child product order `po-c2` of `customer-b` has service order `so-c2`, and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-c` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-c2`
- **THEN** `so-c` returns 200 with its data and `so-c2` returns 403 with a TMF `Error` body and no data

#### Scenario: A project manager filtering by another customer's product order is refused

- **GIVEN** product order `po-b` of `customer-b` has service orders, and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?productOrderId=po-b`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no service order or count is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?productOrderId=7f0c0f0e-0000-4000-8000-000000000000` (a valid identifier that matches no product order)
- **THEN** the response is 403 with a TMF `Error` body and no service order or count is returned

#### Scenario: A project manager reading an unknown service order id receives 404

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/7f0c0f0e-0000-4000-8000-000000000000` which matches no service order
- **THEN** the response is 404 with a TMF `Error` body

#### Scenario: A program manager reads the union of supervised customers

- **GIVEN** `pgm-1` holds only the `programManager` role and oversees `pm-1` (assigned to `customer-a`) and `pm-2` (assigned to `customer-b`); and the 100 service orders exist (30 `customer-a`, 20 `customer-b`, 10 `cust-1`, 40 from product orders with no customer reference)
- **WHEN** `pgm-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100`
- **THEN** the response is 200 with `X-Total-Count` 50 (the 30 `customer-a` and 20 `customer-b` orders), and no `cust-1` or no-customer service order appears

#### Scenario: A caller holding a scoped role and an unrestricted role reads all service orders

- **GIVEN** `pm-ops` holds both `customerProjectManager` (assigned to `customer-a`) and `orderOperations`; `so-n` belongs to a product order with no customer reference; and the 100 service orders exist
- **WHEN** `pm-ops` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100`
- **THEN** the response is 200 with `X-Total-Count` 100
- **AND WHEN** `pm-ops` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** the response is 200 with the service order data

#### Scenario: A product order customer change moves its service orders with it

- **GIVEN** product order `po-a` references `customer-a` and is in state `inProgress`; service order `so-a` was decomposed from `po-a` and its stored `relatedParty` snapshot still references `customer-a`; `galaxy-pm` is assigned only to `customer-a`; `pm-b` is assigned only to `customer-b`
- **WHEN** an authorized caller sends `PATCH /tmf-api/productOrderingManagement/v5/productOrder/po-a` with `application/merge-patch+json` setting `relatedParty` to reference `customer-b`
- **THEN** `pm-b` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a` and receives 200 with the service order data, and `pm-b` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-a` and receives 200
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** the single read is 403 with a TMF `Error` body and no data, and `so-a` is absent from the collection

#### Scenario: A service order's own relatedParty change does not change its scope

- **GIVEN** product order `po-a` references `customer-a` and is in state `inProgress`; service order `so-a` was decomposed from `po-a` and is in state `inProgress`; `galaxy-pm` is assigned only to `customer-a`; `pm-b` is assigned only to `customer-b`
- **WHEN** an authorized caller sends `PATCH /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a` with `application/merge-patch+json` setting `relatedParty` to reference `customer-b`
- **THEN** `pm-b` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a` and receives 403 with a TMF `Error` body and no data
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a`
- **THEN** the response is 200 with the service order data

### Requirement: Service-order sub-resource reads follow the order's customer scoping

Cancellation reads and decomposition-status reads MUST apply the same customer scoping as the service order or product order they concern. A customer-scoped caller MUST receive a TMF-shaped 403 with no data for a cancellation or decomposition run outside the caller's scope, and a TMF-shaped 404 when no such order or run exists.

#### Scenario: A project manager reads the cancellation of their service order

- **GIVEN** cancellation `c-a` belongs to service order `so-a` of `customer-a`; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/cancelServiceOrder/c-a`
- **THEN** the response is 200 with the cancellation resource

#### Scenario: Cancellation reads of out-of-scope service orders are forbidden

- **GIVEN** cancellation `c-b` belongs to service order `so-b` of `customer-b`, and cancellation `c-n` belongs to a service order of a product order with no customer reference; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/cancelServiceOrder/c-b`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no cancellation data is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/cancelServiceOrder/c-n`
- **THEN** the response is 403 with a TMF `Error` body and no cancellation data is returned

#### Scenario: Decomposition status reads follow the product order's customer

- **GIVEN** decomposition runs exist for product order `po-a` of `customer-a`, for `po-b` of `customer-b` and for product order `po-n` with no customer reference; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/decomposition/po-a`
- **THEN** the response is 200 with the run record or failure report
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/decomposition/po-b` and `GET /tmf-api/serviceOrderingManagement/v5/decomposition/po-n`
- **THEN** each response is 403 with a TMF `Error` body and no run record or failure report is returned

#### Scenario: An unknown cancellation or decomposition id returns 404

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/cancelServiceOrder/7f0c0f0e-0000-4000-8000-000000000000` and `GET /tmf-api/serviceOrderingManagement/v5/decomposition/7f0c0f0e-0000-4000-8000-000000000000` (no run exists)
- **THEN** each response is 404 with a TMF `Error` body

### Requirement: Non-manager service-order readers keep full access

Callers who are not customer-scoped — administrators, order operations, integration engineering, internal read-only users, users holding none of the scoped roles and machine callers authenticated with a client-credentials token — SHALL read every service order regardless of customer, including orders whose product order has no customer reference, with collection totals counting all orders. Service-order commands and their authorization are unchanged.

#### Scenario: An administrator reads all service orders including orders with no customer

- **GIVEN** the 100 service orders exist (30 `customer-a`, 20 `customer-b`, 10 `cust-1`, 40 from product orders with no customer reference) and `admin-1` holds the `admin` role
- **WHEN** `admin-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n` (a service order of a product order with no customer reference)
- **THEN** the collection returns 200 with 100 orders, `X-Total-Count` 100 and `X-Result-Count` 100, no order is excluded by customer, and `so-n` returns 200 with its data

#### Scenario: Order operations reads all service orders

- **GIVEN** `ops-1` holds the `orderOperations` role and the 100 service orders exist
- **WHEN** `ops-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-b`
- **THEN** the collection returns 200 with `X-Total-Count` 100, and `so-b` returns 200 with its data

#### Scenario: A machine caller reads all service orders

- **GIVEN** a client-credentials token for a registered system and the 100 service orders exist
- **WHEN** the system requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** the collection returns 200 with `X-Total-Count` 100, and `so-n` returns 200 with its data

#### Scenario: An internal read-only user reads all service orders

- **GIVEN** `ro-1` holds only the `internalReadOnly` role and the 100 service orders exist
- **WHEN** `ro-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-b`
- **THEN** the collection returns 200 with `X-Total-Count` 100, and `so-b` returns 200 with its data

#### Scenario: A user holding none of the scoped roles reads all service orders

- **GIVEN** `cat-1` holds only the `catalogManager` role and the 100 service orders exist
- **WHEN** `cat-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100`
- **THEN** the response is 200 with `X-Total-Count` 100

### Requirement: Service-order commands and reads require authorization

Submitting decomposition triggers, requesting service-order cancellation, placing and releasing holds and submitting fulfillment status reports MUST require an authenticated caller authorized for service ordering. A request with a missing or invalid access token MUST be rejected with status 401 and an authenticated caller without the service-ordering authorization with status 403, each with a TMF-shaped error body and no state change. Reading service orders requires a token and a policy allow.

#### Scenario: Unauthenticated trigger is rejected

- **WHEN** a client without a token submits a decomposition command
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no service orders are created

#### Scenario: Caller without service-ordering authorization is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller submits a valid decomposition command
- **THEN** the response has status 403 with a TMF-shaped error body, and no service orders are created

#### Scenario: Authorized machine caller is accepted

- **GIVEN** an authenticated caller authorized for service ordering
- **WHEN** the caller submits a valid decomposition command for an accepted product order
- **THEN** the command succeeds and the service orders are created

#### Scenario: A policy-allowed project manager reads only assigned customers' service orders

- **GIVEN** service orders exist for `customer-a` and `customer-b`, and `galaxy-pm` holds `customerProjectManager` and is assigned only to `customer-a`
- **WHEN** `galaxy-pm` reads the service order collection with a valid access token and a policy allow
- **THEN** the response is 200 and contains only `customer-a` service orders

#### Scenario: A policy-denied caller cannot read service orders

- **GIVEN** an authenticated caller whose policy decision on a service-order read is deny
- **WHEN** the caller requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** the response is 403 with a TMF `Error` body and no service order data is returned

## REMOVED Requirements

### Requirement: Service-order commands require service-ordering authorization

**Reason**: Service-order reads are no longer authentication-only; this change replaces the read rule with a policy-service allow and customer scoping, and restates the requirement as "Service-order commands and reads require authorization".

**Migration**: Callers that read service orders with an authenticated token only must hold a policy allow; customer-scoped callers read only assigned customers' service orders. Tests asserting 200 under a policy deny are updated to expect 403 on deny and 200 on allow.
