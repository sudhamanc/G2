# Spec Delta

## ADDED Requirements

### Requirement: Order reads are decided by the policy service and fail closed

Every read of a product order or service order — collection, single order and sub-resource — MUST be authorized by a policy-service decision. A caller without an explicit allow MUST be refused with a TMF-shaped 403, and when the policy service cannot produce a decision the request MUST be refused with a TMF-shaped 503 and no order data. Assignment and role changes MUST take effect for subsequent decisions without redeployment.

#### Scenario: An allowed order read proceeds

- **GIVEN** `galaxy-pm` holds the `customerProjectManager` role, is assigned only to `customer-a`, and product order `po-a` and service order `so-a` belong to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-a` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a`
- **THEN** both responses are 200 with the order data

#### Scenario: A denied order read is refused with 403

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`, product order `po-b` belongs to `customer-b`, and service order `so-b` belongs to `customer-b`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-b`
- **THEN** both responses are 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no order data is returned

#### Scenario: Policy-service outage fails closed on product-order reads

- **GIVEN** the policy service cannot produce a decision, and `admin-1` holds the `admin` role
- **WHEN** `admin-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder?limit=1`
- **THEN** the response is 503 with a TMF `Error` body, no order data is returned, and the failure is logged with the request's correlation id

#### Scenario: Policy-service outage fails closed on service-order reads

- **GIVEN** the policy service cannot produce a decision, and `admin-1` holds the `admin` role
- **WHEN** `admin-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=1`
- **THEN** the response is 503 with a TMF `Error` body, no service order data is returned, and the failure is logged with the request's correlation id

#### Scenario: Assignment change takes effect on the next order read

- **GIVEN** `galaxy-pm` holds `customerProjectManager`, is assigned only to `customer-a`, and product order `po-b` belongs to `customer-b`
- **WHEN** an administrator assigns `galaxy-pm` to `customer-b` and `galaxy-pm` then requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the response is 200 with the order data
- **AND WHEN** an administrator unassigns `galaxy-pm` from `customer-b` and `galaxy-pm` then requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned

#### Scenario: Role change takes effect on the next order read

- **GIVEN** `galaxy-pm` holds `customerProjectManager` and is assigned only to `customer-a`, and product order `po-b` belongs to `customer-b`
- **WHEN** an administrator assigns the `admin` role to `galaxy-pm` and `galaxy-pm` then requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b` with a fresh token
- **THEN** the response is 200 with the order data

### Requirement: Customer project managers read only orders of assigned customers

A user caller is customer-scoped for order reads when the caller holds `customerProjectManager` or `programManager` and does not hold `admin`, `orderOperations`, `integrationEngineer` or `internalReadOnly`; product-ordering and service-ordering use this definition. A customer-scoped caller SHALL read only product orders and service orders whose customer is assigned to that caller (for a program manager, the supervised union); orders with no customer reference MUST NOT be readable.

#### Scenario: A project manager's order list contains only assigned customers' orders

- **GIVEN** 384 product orders exist (60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 with no customer reference) and 100 service orders exist (30 `customer-a`, 20 `customer-b`, 10 `cust-1`, 40 from product orders with no customer reference), and `galaxy-pm` holds `customerProjectManager` and is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder?limit=50` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=50`
- **THEN** the product-order collection returns 200 with 50 orders all belonging to `customer-a`, `X-Total-Count` 60 and `X-Result-Count` 50; the service-order collection returns 200 with 30 orders all belonging to `customer-a`, `X-Total-Count` 30 and `X-Result-Count` 30; no order of another customer or with no customer reference appears in either response

#### Scenario: A program manager reads the union of supervised customers

- **GIVEN** `pgm-1` holds only the `programManager` role and oversees `pm-1` (assigned to `customer-a`) and `pm-2` (assigned to `customer-b`); the 384 product orders exist with product order `po-b` belonging to `customer-b` and product order `po-c1` belonging to `cust-1`
- **WHEN** `pgm-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder?limit=100`
- **THEN** the response is 200 with `X-Total-Count` 77 (the 60 `customer-a` and 17 `customer-b` orders), including `customer-a` and `customer-b` orders and excluding `cust-1`, `party-acme` and orders with no customer reference
- **AND WHEN** `pgm-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-c1`
- **THEN** `po-b` returns 200 and `po-c1` returns 403 with a TMF `Error` body and no order data

#### Scenario: A direct read of an unassigned customer's order is forbidden

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`, and product order `po-b` and service order `so-b` belong to `customer-b`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-b`
- **THEN** both responses are 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no order data is returned

#### Scenario: An order with no customer is not readable by a project manager

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`, product order `po-n` has no customer reference, and service order `so-n` belongs to a product order with no customer reference
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** both responses are 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no order data is returned

#### Scenario: A caller holding a scoped role and an unrestricted role is not scoped

- **GIVEN** `pm-ops` holds both `customerProjectManager` (assigned to `customer-a`) and `orderOperations`, product order `po-n` has no customer reference, and the 384 product orders and 100 service orders exist
- **WHEN** `pm-ops` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** the product-order collection returns 200 with `X-Total-Count` 384 and the service-order collection returns 200 with `X-Total-Count` 100
- **AND WHEN** `pm-ops` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n`
- **THEN** the response is 200 with the order data

#### Scenario: A customer project manager with no assignments reads an empty list

- **GIVEN** `pm-empty` holds `customerProjectManager` and has no customer assignments, and the 384 product orders and 100 service orders exist
- **WHEN** `pm-empty` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** both responses are 200 with zero items, `X-Total-Count` 0 and `X-Result-Count` 0

### Requirement: Unrestricted order readers keep access to all orders

Administrators, order operations, integration engineering, internal read-only users, users holding none of the scoped roles and machine callers authenticated with a client-credentials token SHALL read all product orders and service orders, including orders with no customer reference, with collection totals counting all orders; their order commands are unchanged. The scoped order read adds no new role.

#### Scenario: An administrator reads all orders including orders with no customer

- **GIVEN** `admin-1` holds the `admin` role, the 384 product orders and 100 service orders exist, product order `po-n` and service order `so-n` have no customer reference
- **WHEN** `admin-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** the product-order collection returns 200 with `X-Total-Count` 384 and the service-order collection returns 200 with `X-Total-Count` 100, with no order excluded by customer
- **AND WHEN** `admin-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** both responses are 200 with the order data

#### Scenario: Order operations reads all orders

- **GIVEN** `ops-1` holds the `orderOperations` role, the 384 product orders and 100 service orders exist, and product order `po-b` belongs to `customer-b`
- **WHEN** `ops-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** the product-order collection returns 200 with `X-Total-Count` 384 and the service-order collection returns 200 with `X-Total-Count` 100
- **AND WHEN** `ops-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the response is 200 with the order data

#### Scenario: A machine caller reads all orders

- **GIVEN** a client-credentials token for a registered system, the 384 product orders and 100 service orders exist, and product order `po-n` and service order `so-n` have no customer reference
- **WHEN** the system requests `GET /tmf-api/productOrderingManagement/v5/productOrder`, `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`, `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** the collections return 200 with `X-Total-Count` 384 and 100, and the single reads return 200 with the order data

#### Scenario: An internal read-only user reads all orders

- **GIVEN** `ro-1` holds only the `internalReadOnly` role, the 384 product orders and 100 service orders exist, and product order `po-b` belongs to `customer-b`
- **WHEN** `ro-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder`, `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the collections return 200 with `X-Total-Count` 384 and 100, and `po-b` returns 200 with the order data

#### Scenario: A user holding none of the scoped roles reads all orders

- **GIVEN** `cat-1` holds only the `catalogManager` role, and the 384 product orders and 100 service orders exist
- **WHEN** `cat-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** the product-order collection returns 200 with `X-Total-Count` 384 and the service-order collection returns 200 with `X-Total-Count` 100
