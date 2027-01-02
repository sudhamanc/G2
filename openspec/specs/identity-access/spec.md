# identity-access Specification

## Purpose

Defines how callers of the Galaxy platform authenticate and are authorized: user sign-in through the managed user directory, machine-to-machine tokens, platform-wide token enforcement, policy-service authorization decisions that fail closed, TMF672-shaped administration of users, roles and PM-to-customer assignments, and the audit trail. This capability emits no events; security-relevant outcomes are recorded as audit entries instead.

## Requirements

### Requirement: Users sign in through the authorization-code and PKCE flow

Users SHALL authenticate against the managed user directory using the authorization-code flow with proof key for code exchange (PKCE), and the directory SHALL issue a short-lived access token and a refresh token on success. Access tokens MUST identify the user and carry the user's assigned roles.

#### Scenario: Successful sign-in issues tokens

- **GIVEN** a registered user with valid credentials and a registered client configured for the authorization-code flow
- **WHEN** the user completes the authorization-code + PKCE flow
- **THEN** the directory issues an access token and a refresh token, and the access token identifies the user and lists the user's assigned roles

#### Scenario: Refresh token yields a new access token

- **GIVEN** a user holds a valid refresh token and an expired access token
- **WHEN** the refresh token is exchanged at the token endpoint
- **THEN** a new access token identifying the same user is issued, and the expired access token remains rejected by protected APIs

#### Scenario: Unregistered client is rejected

- **WHEN** an authorization request is made by a client that is not registered with the directory
- **THEN** the directory rejects the request with an authentication error and issues no tokens

#### Scenario: Deactivated user cannot sign in

- **GIVEN** a user has been deactivated by an administrator
- **WHEN** the user attempts the sign-in flow
- **THEN** the directory rejects the attempt and issues no tokens

### Requirement: Systems obtain machine-to-machine tokens via client credentials

Registered systems SHALL be able to obtain an access token through the client-credentials grant using a client identifier and secret. Client secrets MUST be stored only in the managed secret store, and their values MUST NOT appear in any response body, log record or error message.

#### Scenario: Valid client credentials issue a token

- **GIVEN** a system registered with the directory with a known client identifier and secret
- **WHEN** the system requests a token with the client-credentials grant
- **THEN** the directory issues an access token that identifies the client, and the system can call protected APIs with it

#### Scenario: Invalid secret is rejected without leaking it

- **GIVEN** a registered client whose secret is wrong
- **WHEN** the client requests a token with the client-credentials grant
- **THEN** the request is rejected with an authentication error (status 401), and the response body and log records contain no credential values

#### Scenario: Client secret is retrievable only from the secret store

- **WHEN** the deployed identity-access inventory is inspected
- **THEN** no client secret value exists in the domain data store, in code, or in configuration files; secrets exist only as managed secret-store entries referenced by the directory

### Requirement: Every platform API requires a valid access token

Every platform API endpoint MUST require a valid access token, except the bounded health probe, which SHALL remain answerable without a token. Requests with a missing, expired, malformed or tampered token MUST be rejected with a TMF-shaped 401 error whose `code` and `reason` fields are non-empty.

#### Scenario: Missing token is rejected with a TMF error

- **WHEN** a client calls a protected platform API endpoint without an access token
- **THEN** the response has status 401 and a JSON body with non-empty `code` and `reason`, and no protected data is returned

#### Scenario: Tampered token is rejected

- **GIVEN** a client holds an access token whose signature has been altered
- **WHEN** the client calls a protected endpoint with the tampered token
- **THEN** the response has status 401 with a TMF-shaped body, and no protected data is returned

#### Scenario: Expired token is rejected

- **GIVEN** a client's access token has passed its expiry time
- **WHEN** the client calls a protected endpoint with it
- **THEN** the response has status 401 with a TMF-shaped body

#### Scenario: Health probe stays reachable without a token

- **WHEN** a client sends `GET` to the health endpoint without any token
- **THEN** the endpoint answers per the platform-baseline health requirement (status 200 with `status` and `version`), and its `version` value is an opaque build identifier that reveals no source-control detail

### Requirement: Authorization decisions are made by the policy service and fail closed

Every request to a protected endpoint MUST be decided by the policy service evaluating the caller's identity and roles against the applicable policies. When the policy service is unavailable, times out, or cannot produce a decision, the request MUST be denied with a TMF-shaped 503 error; access MUST NEVER be granted without an explicit allow decision.

#### Scenario: Allowed decision proceeds

- **GIVEN** a caller whose policy evaluation is an explicit allow
- **WHEN** the caller invokes the protected endpoint
- **THEN** the request is processed and the authorized data is returned

#### Scenario: Denied decision yields a TMF 403

- **GIVEN** a caller whose policy evaluation is an explicit deny
- **WHEN** the caller invokes the protected endpoint
- **THEN** the response has status 403 with non-empty `code` and `reason`, and no protected data is returned

#### Scenario: Policy-service timeout fails closed with a TMF 503

- **GIVEN** the policy service is made to time out or become unavailable
- **WHEN** a caller invokes the protected endpoint
- **THEN** the response has status 503 with a TMF-shaped body, no protected data is returned, and the failure is logged with the request's correlation id

### Requirement: A customer project manager sees only assigned customers' data

A caller holding the `customerProjectManager` role SHALL be authorized only for the customers assigned to that user directly or through a user group the user is a member of. Queries against a customer-scoped collection MUST return only items belonging to those customers, and a direct request for an item outside that coverage MUST be rejected with a TMF-shaped 403. A caller holding the `admin` role SHALL see all customers' data. The shared unassigned queue read is the sole exception.

#### Scenario: PM collection query returns only assigned customers

- **GIVEN** a PM user assigned to customer A but not customer B, and a customer-scoped collection containing items of both customers
- **WHEN** the PM queries the collection with a valid access token
- **THEN** the response contains only customer A's items, and no item of customer B appears in the body

#### Scenario: PM direct request for an unassigned customer is forbidden

- **GIVEN** a PM user not assigned to customer B
- **WHEN** the PM requests the item of customer B by its identifier
- **THEN** the response has status 403 with non-empty `code` and `reason`, and the item's data is not present in the response

#### Scenario: Admin sees all customers

- **GIVEN** an admin user and a customer-scoped collection containing items of customers A and B
- **WHEN** the admin queries the collection
- **THEN** the response contains items of both customers

#### Scenario: Unassigned queue is the sole cross-customer read exception

- **GIVEN** a user holding `customerProjectManager` assigned to customer A only, and customer B has an unassigned project
- **WHEN** the user reads the unassigned queue
- **THEN** the queue lists the unassigned project's id, name, customer reference B and creation timestamp, while every other customer-scoped collection and direct item request for customer B remains forbidden

### Requirement: Admins manage roles and role assignments in TMF672 shape

Platform admins SHALL be able to list, create and update roles and to assign roles to users, using TMF672-shaped resources that follow the TMF630 conventions (`id`, `href`, `@type`, `offset`/`limit` paging with `X-Total-Count` and `X-Result-Count` headers). Role changes MUST be reflected in subsequent policy decisions without any redeployment. Non-admin callers MUST be rejected with a TMF-shaped 403, and invalid payloads with a TMF-shaped 400.

#### Scenario: Admin creates a role

- **GIVEN** an authenticated admin caller
- **WHEN** the admin creates a role with a valid payload
- **THEN** the response has status 201 with a `Location` header and a TMF resource body carrying non-empty `id`, `href` and `@type`

#### Scenario: Role assignment takes effect for later decisions

- **GIVEN** a user without the admin role
- **WHEN** an admin assigns the admin role to that user and the user then calls an admin-only endpoint with a fresh token
- **THEN** the call is authorized (the policy decision reflects the new role)

#### Scenario: Non-admin cannot manage roles

- **GIVEN** an authenticated caller without the admin role
- **WHEN** the caller attempts to create a role
- **THEN** the response has status 403 with a TMF-shaped body, and no role is created

#### Scenario: Invalid role payload is rejected

- **GIVEN** an authenticated admin caller
- **WHEN** the admin creates a role with a payload that fails validation (for example a missing required name)
- **THEN** the response has status 400 with non-empty `code` and `reason`, and no role is created

#### Scenario: Duplicate role creation is idempotent

- **GIVEN** an admin has created a role with `Idempotency-Key: key-1`
- **WHEN** the same creation request is submitted again with the same key
- **THEN** the second submission receives the same status and body as the first, and exactly one role exists

### Requirement: Admins manage PM-to-customer assignments with immediate effect

Platform admins SHALL be able to assign and unassign customer-project-manager users to customers through a TMF630-conformant assignment resource. An assignment change MUST take effect for subsequent policy decisions without any redeployment. Commands MUST accept an `Idempotency-Key` header, and a duplicate submission MUST return the original result without repeating the side effect.

#### Scenario: Assignment grants access

- **GIVEN** a PM user not assigned to customer B
- **WHEN** an admin assigns the PM to customer B, and the PM then queries the customer-scoped collection
- **THEN** the PM's response now includes customer B's items

#### Scenario: Unassignment revokes access

- **GIVEN** a PM user assigned to customer A
- **WHEN** an admin unassigns the PM from customer A, and the PM then requests an item of customer A
- **THEN** the response has status 403 with a TMF-shaped body, and the item's data is not returned

#### Scenario: Duplicate assignment submission is idempotent

- **GIVEN** an admin has assigned a PM to customer B with `Idempotency-Key: key-2`
- **WHEN** the same assignment request is submitted again with the same key
- **THEN** the second submission receives the same status and body as the first, and exactly one assignment record exists

#### Scenario: Assignment to an unknown customer is rejected

- **GIVEN** an authenticated admin caller
- **WHEN** the admin creates an assignment referencing a customer identifier that does not exist
- **THEN** the response has status 400 with non-empty `code` and `reason`, and no assignment is created

#### Scenario: Non-admin cannot change assignments

- **GIVEN** an authenticated caller without the admin role
- **WHEN** the caller attempts to create or delete an assignment
- **THEN** the response has status 403 with a TMF-shaped body, and no assignment changes

### Requirement: Security-relevant operations are audited and readable by admins only

The platform MUST record an audit entry for every security-relevant operation: role and role-assignment changes, user deactivation, assignment changes, and every request denied by the policy service. Each entry MUST carry the actor, the action, the target, the outcome, a timestamp and the request's correlation id. Audit entries MUST be queryable by admins only; other callers MUST be rejected with a TMF-shaped 403.

#### Scenario: Assignment change produces an audit entry

- **GIVEN** an admin assigns a PM to a customer
- **WHEN** an admin queries the audit collection afterwards
- **THEN** an entry exists whose actor is the admin, whose action identifies the assignment change, whose target names the assignment, whose outcome is success, and whose timestamp and correlation id are non-empty

#### Scenario: Denied request produces an audit entry

- **GIVEN** a PM requests an item of an unassigned customer
- **WHEN** an admin queries the audit collection afterwards
- **THEN** an entry exists recording the denied request with its outcome, actor and correlation id

#### Scenario: Non-admin cannot read the audit trail

- **GIVEN** an authenticated caller without the admin role
- **WHEN** the caller queries the audit collection
- **THEN** the response has status 403 with a TMF-shaped body, and no audit entries are returned

### Requirement: Program managers oversee the projects of assigned project managers

The platform SHALL provide a `programManager` role. Admins SHALL assign and unassign `customerProjectManager` users to a program manager through a TMF630-conformant, idempotent assignment resource; changes take effect for subsequent policy decisions without redeployment. A program manager SHALL read, assign and transfer the projects of their overseen project managers; other projects SHALL be refused with 403, and non-admin supervision changes MUST be refused with 403.

#### Scenario: Admin assigns a project manager to a program manager

- **GIVEN** an authenticated `admin` caller and a user `pm-1` holding `customerProjectManager`
- **WHEN** the admin assigns `pm-1` to program manager `pgm-1`
- **THEN** the response is 201 with a TMF resource body, and `pgm-1`'s subsequent policy decisions include `pm-1`'s projects

#### Scenario: Program manager reads and assigns an overseen PM's project

- **GIVEN** `pgm-1` oversees `pm-1`, who owns project `proj-1`
- **WHEN** `pgm-1` requests `proj-1` and assigns it to `pm-2`
- **THEN** both requests are authorized and the assignment succeeds

#### Scenario: Project outside the oversight scope is forbidden

- **GIVEN** `pgm-1` does not oversee `pm-2`, who owns project `proj-9`
- **WHEN** `pgm-1` requests `proj-9`
- **THEN** the response is 403 with non-empty `code` and `reason`, and no project data is returned

#### Scenario: Unassignment revokes oversight access

- **GIVEN** `pgm-1` oversees `pm-1`, who owns `proj-1`
- **WHEN** an admin unassigns `pm-1` from `pgm-1` and `pgm-1` then requests `proj-1`
- **THEN** the response is 403 with a TMF-shaped body and no project data is returned

#### Scenario: Non-admin cannot change supervision assignments

- **WHEN** an authenticated caller without the `admin` role attempts to create or delete a program-manager supervision assignment
- **THEN** the response is 403 with a TMF-shaped body and no assignment changes

#### Scenario: Duplicate supervision assignment is idempotent

- **GIVEN** an admin has assigned `pm-1` to `pgm-1` with `Idempotency-Key: key-pm-1`
- **WHEN** the same request is submitted again with the same key
- **THEN** the second submission receives the same status and body, and exactly one supervision assignment exists

### Requirement: Internal users have read-only visibility across all customers

A caller holding the `internalReadOnly` role SHALL read project data — projects, sites, milestones, RAID items, tasks, appointments, checklists and reports — for any customer without a customer assignment; the unassigned queue SHALL NOT be readable with this role. Every mutating command, including assignment, transfer, task actions and checklist completion, MUST be refused for that role with a TMF-shaped 403 and no data SHALL change.

#### Scenario: Read-only user reads an unassigned customer's project

- **GIVEN** a user holding the `internalReadOnly` role with no customer assignments
- **WHEN** the user requests project `proj-1` of customer `c-1`
- **THEN** the response is 200 with the project's data

#### Scenario: Read-only user cannot read the unassigned queue

- **GIVEN** a user holding only the `internalReadOnly` role
- **WHEN** the user requests the unassigned queue
- **THEN** the response is 403 with a TMF-shaped body and no queue entries are disclosed

#### Scenario: Read-only user cannot mutate project data

- **GIVEN** a user holding the `internalReadOnly` role
- **WHEN** the user attempts to complete a checklist item, reassign a task, or assign a project
- **THEN** each attempt is refused with 403 and a TMF-shaped body, and the target data is unchanged

#### Scenario: Read-only role does not extend to command endpoints by inheritance

- **GIVEN** a user holding only the `internalReadOnly` role
- **WHEN** the user invokes any project-management command endpoint
- **THEN** the response is 403 with a TMF-shaped body; read access never implies write access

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

A user caller is customer-scoped for order reads when the caller holds `customerProjectManager` or `programManager` and does not hold `admin`, `orderOperations`, `integrationEngineer` or `internalReadOnly`; product-ordering and service-ordering use this definition. A customer-scoped caller SHALL read only product orders and service orders whose customer the caller covers (for a program manager, its supervised union); orders with no customer reference MUST NOT be readable.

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

### Requirement: Platform admins configure user groups

Platform admins SHALL create, rename and delete user groups and set each group's admins and covered customers through TMF630-conformant resources. A group MUST have a non-empty unique name and at least one admin, covers zero or more customers, and holds only existing users and existing customers. Commands MUST accept an `Idempotency-Key` and a repeat MUST return the original result. Invalid payloads MUST be refused with a TMF-shaped 400 or 409 and non-admin callers with 403, with no change.

#### Scenario: Admin creates a user group

- **GIVEN** `galaxy-admin` holds the `admin` role
- **WHEN** `galaxy-admin` creates a user group named "Connectivity PMs" with admins `pm-1` and covered customers `customer-b` using an `Idempotency-Key`
- **THEN** the response is 201 with a `Location` header and a TMF resource body with non-empty `id`, `href` and `@type`
- **AND WHEN** `galaxy-admin` reads the created group
- **THEN** the group shows name "Connectivity PMs", admins `pm-1`, zero members and covered customers `customer-b`

#### Scenario: Admin renames a group and changes its admins and customers

- **GIVEN** user group `g-1` has admins `pm-1` and covered customers `customer-a`
- **WHEN** `galaxy-admin` updates `g-1` to name "Connectivity PMs EU", admins `pm-1` and `pm-2`, and covered customers `customer-a` and `customer-b`
- **THEN** the response is 200 and reading `g-1` shows the new name, both admins and both covered customers

#### Scenario: Admin deletes a user group

- **GIVEN** user group `g-1` covers `customer-b` and has member `pm-2`
- **WHEN** `galaxy-admin` deletes `g-1` with an `Idempotency-Key`
- **THEN** the response is 204, the group no longer appears in the group list, and `pm-2` no longer covers `customer-b` on its next request

#### Scenario: Group collection pages with TMF630 headers

- **GIVEN** three user groups exist
- **WHEN** `galaxy-admin` requests `GET` on the group collection with `limit=2`
- **THEN** the response is 200 with `X-Total-Count` 3 and `X-Result-Count` 2

#### Scenario: Duplicate group creation is idempotent

- **GIVEN** `galaxy-admin` has created group `g-1` with `Idempotency-Key: key-group-1`
- **WHEN** the same creation request is submitted again with `key-group-1`
- **THEN** the second submission receives the same status and body as the first, and exactly one group named `g-1` exists

#### Scenario: Invalid group payload is refused

- **GIVEN** `galaxy-admin` holds the `admin` role
- **WHEN** `galaxy-admin` attempts to create a group with no admin, with an empty name, with an unknown user as admin, or with an unknown customer as covered customer
- **THEN** each submission is refused with status 400 and a TMF `Error` body with non-empty `code` and `reason`, and no group is created
- **AND WHEN** `galaxy-admin` attempts to create a second group with an existing group name
- **THEN** the response is 409 with a TMF `Error` body, and no second group is created

#### Scenario: Non-admin cannot manage groups

- **GIVEN** an authenticated caller without the `admin` role
- **WHEN** the caller attempts to create, rename or delete a user group or change its admins or customers
- **THEN** each attempt is refused with status 403 and a TMF `Error` body, and no group changes

### Requirement: Group admins manage membership of the groups they administer

A user listed as an admin of a user group SHALL be able to add and remove existing users as members of that group, without any additional role assignment. A group admin MUST NOT change the group's name, admins or covered customers, and MUST NOT add or remove members of a group they do not administer; each attempt MUST be refused with a TMF-shaped 403 and no change. Commands MUST accept an `Idempotency-Key` and a repeat MUST return the original result.

#### Scenario: Group admin adds an existing user as a member

- **GIVEN** user group `g-1` covers `customer-b` and has admin `pm-1` and no members, and user `pm-2` exists
- **WHEN** `pm-1` adds `pm-2` as a member of `g-1` with an `Idempotency-Key`
- **THEN** the response is 201 with a `Location` header and a TMF resource body, and reading `g-1` lists `pm-2` among its members

#### Scenario: Group admin removes a member

- **GIVEN** user group `g-1` has admin `pm-1` and member `pm-2`
- **WHEN** `pm-1` removes `pm-2` from `g-1` with an `Idempotency-Key`
- **THEN** the response is 204, and reading `g-1` no longer lists `pm-2` among its members

#### Scenario: Group admin cannot change covered customers

- **GIVEN** user group `g-1` has admin `pm-1` and covers `customer-b` only
- **WHEN** `pm-1` submits an update to `g-1` that adds `customer-a` as a covered customer
- **THEN** the response is 403 with a TMF `Error` body, and `g-1` still covers `customer-b` only

#### Scenario: Group admin cannot change admins or the name

- **GIVEN** user group `g-1` has admin `pm-1` and name "Connectivity PMs"
- **WHEN** `pm-1` attempts to make `pm-2` an admin of `g-1` or to rename `g-1`
- **THEN** each attempt is refused with status 403 and a TMF `Error` body, and `g-1`'s admins and name are unchanged

#### Scenario: Group admin cannot manage another group

- **GIVEN** user group `g-1` has admin `pm-1`, user group `g-2` has admin `pm-3`, and user `pm-2` exists
- **WHEN** `pm-1` attempts to add `pm-2` to `g-2`
- **THEN** the response is 403 with a TMF `Error` body, and `g-2`'s members are unchanged

#### Scenario: A caller with neither admin nor group-admin authority is refused

- **GIVEN** user `pm-4` holds no admin role and is not an admin of user group `g-1`
- **WHEN** `pm-4` attempts to add `pm-2` to `g-1`
- **THEN** the response is 403 with a TMF `Error` body, and `g-1`'s members are unchanged

#### Scenario: Group admin adds an unknown user or an existing member

- **GIVEN** user group `g-1` has admin `pm-1` and member `pm-2`
- **WHEN** `pm-1` attempts to add user `ghost`, who does not exist
- **THEN** the response is 400 with a TMF `Error` body, and `g-1`'s members are unchanged
- **AND WHEN** `pm-1` attempts to add `pm-2` again with a new `Idempotency-Key`
- **THEN** the response is 409 with a TMF `Error` body, and only one membership for `pm-2` exists

#### Scenario: Duplicate member addition is idempotent

- **GIVEN** `pm-1` has added `pm-2` to group `g-1` with `Idempotency-Key: key-member-1`
- **WHEN** the same request is submitted again with `key-member-1`
- **THEN** the second submission receives the same status and body as the first, and exactly one membership exists

#### Scenario: Policy-service outage fails closed on a membership change

- **GIVEN** the policy service cannot produce a decision
- **WHEN** `pm-1` attempts to add `pm-2` to group `g-1`
- **THEN** the response is 503 with a TMF `Error` body, `g-1`'s members are unchanged, and the failure is logged with the request's correlation id

### Requirement: Group admins read only their administered groups

A group admin SHALL read the groups they administer — name, admins, members and covered customers. Groups they do not administer MUST NOT appear in their group list, and a direct read of them MUST be refused with a TMF-shaped 403. A caller who is neither a platform admin nor a group admin of any group MUST NOT read groups (403). Platform admins SHALL read every group.

#### Scenario: Group admin lists only administered groups

- **GIVEN** user group `g-1` has admin `pm-1`, user group `g-2` has admin `pm-3`, and `pm-1` is not an admin of `g-2`
- **WHEN** `pm-1` lists user groups
- **THEN** the response is 200 with `X-Total-Count` 1 naming only `g-1` with its admins, members and covered customers; `g-2` does not appear

#### Scenario: Group admin direct read of another group is refused

- **GIVEN** user group `g-2` has admin `pm-3` and `pm-1` is not an admin of `g-2`
- **WHEN** `pm-1` requests `g-2` by its identifier
- **THEN** the response is 403 with a TMF `Error` body and no group data is returned

#### Scenario: A caller with neither admin nor group-admin authority cannot read groups

- **GIVEN** an authenticated caller without the `admin` role who administers no user group
- **WHEN** the caller lists user groups
- **THEN** the response is 403 with a TMF `Error` body, and no group data is returned

#### Scenario: Admin reads every group

- **GIVEN** user groups `g-1` and `g-2` exist and `galaxy-admin` holds the `admin` role
- **WHEN** `galaxy-admin` lists user groups
- **THEN** both `g-1` and `g-2` are returned with their names, admins, members and covered customers

### Requirement: Group admins search users to add members

A group admin SHALL search the user directory for existing users to add as members and SHALL see each matching active user's email. The search MUST NOT disclose other users' roles or direct customer assignments. A caller who is neither a platform admin nor a group admin of any group MUST NOT search users (403); platform admins SHALL search every user.

#### Scenario: Group admin searches users to pick members

- **GIVEN** users `pm-1`, `pm-2` and `pm-3` are active with email addresses, and `pm-1` administers `g-1`
- **WHEN** `pm-1` searches the user directory for "pm-"
- **THEN** the response lists the matching active users with their email addresses, and carries no role assignments or direct customer assignments for those users

#### Scenario: A caller with neither admin nor group-admin authority cannot search users

- **GIVEN** an authenticated caller without the `admin` role who administers no user group
- **WHEN** the caller searches the user directory
- **THEN** the response is 403 with a TMF `Error` body, and no user data is returned

#### Scenario: Admin searches every user

- **GIVEN** `galaxy-admin` holds the `admin` role and users `galaxy-pm`, `pm-1`, `pm-2` and `pm-3` exist
- **WHEN** `galaxy-admin` searches the user directory
- **THEN** the response lists all four users with their email addresses

### Requirement: User group membership expands customer coverage

A user SHALL cover a customer assigned directly to the user or covered by any user group the user belongs to; membership in several groups gives the union. A membership or group-customer change MUST take effect on the next request without redeployment, and removal MUST revoke the group's customers on the next request. Being a group admin MUST NOT by itself give the group's customers. Coverage SHALL govern every customer-scoped authorization decision and target-coverage validation.

#### Scenario: Joining a group grants the group's customers on the next request

- **GIVEN** `pm-2` holds `customerProjectManager` with no direct customer assignment, and product order `po-b` belongs to `customer-b`
- **WHEN** `pm-2` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the response is 403 with a TMF `Error` body and no order data
- **AND WHEN** an administrator adds `pm-2` as a member of user group `g-1` that covers `customer-b` and `pm-2` requests the same order again
- **THEN** the response is 200 with the order data

#### Scenario: Leaving a group revokes the group's customers on the next request

- **GIVEN** `pm-2` is member of group `g-1` covering `customer-b`, is assigned directly to `customer-a`, and product orders `po-a` and `po-b` belong to `customer-a` and `customer-b`
- **WHEN** an administrator removes `pm-2` from `g-1` with an `Idempotency-Key` and `pm-2` requests `po-b` and `po-a`
- **THEN** the request for `po-b` returns 403 with a TMF `Error` body and no order data, and the request for `po-a` returns 200 with the order data

#### Scenario: Changing a group's customers changes member coverage on the next request

- **GIVEN** `pm-2` is member of group `g-1` covering `customer-b` only, with no direct assignment, product order `po-b` belongs to `customer-b`, and product order `po-c` belongs to `customer-c`
- **WHEN** an administrator adds `customer-c` as a covered customer of `g-1` and `pm-2` requests `po-c`
- **THEN** the response is 200 with the order data
- **AND WHEN** the same administrator updates `g-1` to cover `customer-c` only and `pm-2` requests `po-b`
- **THEN** the response for `po-b` is 403 with a TMF `Error` body and no order data

#### Scenario: A member of several groups covers the union

- **GIVEN** `pm-2` has no direct assignment, is member of group `g-1` covering `customer-a` and of group `g-2` covering `customer-b`, and product orders `po-a` and `po-b` belong to those customers
- **WHEN** `pm-2` requests `po-a` and `po-b`
- **THEN** both responses are 200 with the order data, and `pm-2`'s order collection includes both customers' orders

#### Scenario: A group admin who is not a member does not cover the group's customers

- **GIVEN** `pm-1` holds `customerProjectManager`, is admin of group `g-1` covering `customer-b`, is not a member of `g-1` and has no direct assignment, and product order `po-b` belongs to `customer-b`
- **WHEN** `pm-1` requests `po-b`
- **THEN** the response is 403 with a TMF `Error` body and no order data
- **AND WHEN** an administrator adds `pm-1` as a member of `g-1` and `pm-1` requests `po-b`
- **THEN** the response is 200 with the order data

#### Scenario: Group coverage applies to the customer-scoped demonstration collection

- **GIVEN** `pm-2` holds `customerProjectManager` with no direct assignment, is member of group `g-1` covering `customer-b`, and the customer-scoped demonstration collection holds records of `customer-a` and `customer-b`
- **WHEN** `pm-2` queries the customer-scoped demonstration collection
- **THEN** the response contains only `customer-b`'s records

#### Scenario: Group coverage satisfies the claim and assignment target check

- **GIVEN** `pm-2` holds `customerProjectManager` with no direct assignment, is member of group `g-1` covering `customer-b`, and unassigned project `proj-b` belongs to `customer-b`
- **WHEN** `pm-2` claims `proj-b` with an `Idempotency-Key`
- **THEN** the claim succeeds and `proj-b` shows `pm-2` as its owner

#### Scenario: Group coverage extends a program manager's supervised union

- **GIVEN** `pgm-1` holds only the `programManager` role, oversees `pm-2` who has no direct assignment and is member of group `g-1` covering `customer-b`, and product order `po-b` belongs to `customer-b`
- **WHEN** `pgm-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the response is 200 with the order data

#### Scenario: Live project channel subscription follows group coverage

- **GIVEN** `pm-2` holds `customerProjectManager` with no direct assignment, is member of group `g-1` covering `customer-b`, and project `proj-b` of `customer-b` exists
- **WHEN** `pm-2` requests a live subscription to the Project Portal project channel for `proj-b`
- **THEN** the subscription is authorized
- **AND WHEN** an administrator removes `pm-2` from `g-1` and `pm-2` requests the same subscription again
- **THEN** the subscription is refused

#### Scenario: Group coverage extends a program manager's live channel access

- **GIVEN** `pgm-1` holds only the `programManager` role, oversees `pm-2` who has no direct assignment and is member of group `g-1` covering `customer-b`, and project `proj-b` of `customer-b` exists
- **WHEN** `pgm-1` requests a live subscription to the Project Portal project channel for `proj-b`
- **THEN** the subscription is authorized

### Requirement: User group changes are audited

Every user group creation, rename, deletion, admin change, covered-customer change and membership change MUST record an audit entry carrying the actor, the action, the target group, the outcome, a timestamp and the request's correlation id. Refused group administration MUST be recorded as denied. Group changes emit no event. Audit entries MUST be readable by platform admins only; other callers MUST be refused with a TMF-shaped 403.

#### Scenario: Admin group creation produces an audit entry

- **GIVEN** `galaxy-admin` holds the `admin` role and creates user group `g-1` with correlation id `corr-1`
- **WHEN** `galaxy-admin` queries the audit collection afterwards
- **THEN** an entry exists whose actor is `galaxy-admin`, whose action identifies a group creation, whose target is `g-1`, whose outcome is success, and whose timestamp is non-empty and correlation id is `corr-1`

#### Scenario: Group admin membership change produces an audit entry

- **GIVEN** `pm-1` administers user group `g-1` and adds `pm-2` as a member with correlation id `corr-2`
- **WHEN** `galaxy-admin` queries the audit collection afterwards
- **THEN** an entry exists whose actor is `pm-1`, whose action identifies a membership addition, whose target is `g-1`, whose outcome is success, and whose correlation id is `corr-2`

#### Scenario: Refused group change produces a denied audit entry

- **GIVEN** `pm-1` administers user group `g-1` and attempts to add a covered customer with correlation id `corr-3`
- **WHEN** an administrator queries the audit collection afterwards
- **THEN** the attempt is refused with 403, and an entry exists recording the denied request with actor `pm-1`, target `g-1`, outcome denied and correlation id `corr-3`

#### Scenario: Non-admin cannot read group audit entries

- **GIVEN** an authenticated caller without the `admin` role
- **WHEN** the caller queries the audit collection
- **THEN** the response is 403 with a TMF `Error` body, and no audit entries are returned

### Requirement: The seeded project manager holds the project-manager role record

The deployed seed SHALL give the seeded user `galaxy-pm` the `customerProjectManager` role record, idempotently, so the platform treats it as an active holder of the project-manager role. Re-running the seed MUST NOT duplicate the role record or the membership. Without the record `galaxy-pm` cannot claim or own a project; with it, `galaxy-pm` is listed with the role and is a valid claim and assignment target.

#### Scenario: Seeded project manager holds the project-manager role

- **GIVEN** the deployed seed has run
- **WHEN** an administrator lists the role assignments of `galaxy-pm` or opens the Users and groups screen
- **THEN** `galaxy-pm` holds the `customerProjectManager` role

#### Scenario: Seeding the role record is idempotent

- **GIVEN** the deployed seed has run
- **WHEN** the seed runs again
- **THEN** exactly one `customerProjectManager` role record exists for `galaxy-pm`, and no duplicate role or role assignment is created

#### Scenario: Seeded project manager claims a project it covers

- **GIVEN** the deployed seed has run, `galaxy-pm` covers `customer-a`, and project `proj-a` of `customer-a` is unassigned
- **WHEN** `galaxy-pm` claims `proj-a` with an `Idempotency-Key`
- **THEN** the claim succeeds and `proj-a` shows `galaxy-pm` as its owner

### Requirement: The user directory provides a display name and group memberships

The identity directory SHALL provide a display name for each user: the name recorded for the user when one is recorded, otherwise the user's email address, otherwise the user identifier. User reads and searches SHALL return the display name and the names of the user groups the user belongs to, and a group read SHALL show its members by display name. A directory search MUST still disclose no role assignments and no direct customer assignments, and unauthenticated requests MUST get 401.

#### Scenario: A directory search returns display names and group names

- **GIVEN** users `pm-1` (`pm-1@example.internal`, no group) and `pm-2` (`pm-2@example.internal`, member of group "Connectivity PMs") are active
- **WHEN** a caller who may search the directory searches for "pm-"
- **THEN** the response lists `pm-1` with display name `pm-1@example.internal` and no group names, and `pm-2` with display name `pm-2@example.internal` and group name "Connectivity PMs", and carries no role assignments and no direct customer assignments for either user

#### Scenario: A user with an email address and no recorded name is displayed by email

- **GIVEN** user `pm-1` has the directory email `pm-1@example.internal` and no other recorded name
- **WHEN** `pm-1` is read from the identity directory
- **THEN** the response reports the display name `pm-1@example.internal`

#### Scenario: A user with neither a recorded name nor an email address is displayed by identifier

- **GIVEN** user `pm-noemail` has no recorded name and no directory email address
- **WHEN** `pm-noemail` is read from the identity directory
- **THEN** the response reports the user identifier as its display name and no email address is fabricated

#### Scenario: A user read reports the groups the user belongs to

- **GIVEN** user `pm-2` is a member of the user groups "Connectivity PMs" and "Field Services"
- **WHEN** `pm-2` is read from the identity directory
- **THEN** the response lists both group names with their identifiers

#### Scenario: A user group read shows its members by display name

- **GIVEN** user group `g-1` named "Connectivity PMs" has member `pm-2`, whose display name is `pm-2@example.internal` and whose identifier is `sub-pm-2`
- **WHEN** an administrator reads `g-1`
- **THEN** the response lists its member with display name `pm-2@example.internal` and identifier `sub-pm-2`

#### Scenario: The group admin member search still discloses no roles or assignments

- **GIVEN** `pm-1` administers user group `g-1` and `pm-2` holds the `customerProjectManager` role with a direct assignment to customer `c-1`
- **WHEN** `pm-1` searches the user directory for "pm-2"
- **THEN** the response lists `pm-2` with its display name and group names, and carries no role assignments and no direct customer assignments

#### Scenario: Unauthenticated directory request is refused

- **WHEN** a request for a user read or a directory search arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no user data is disclosed

### Requirement: A user group that owns projects cannot be deleted

A user group that owns a project SHALL NOT be deleted while any project is owned by it: the deletion MUST be refused with a TMF-shaped 409 naming the owned projects; a group that owns no project MUST delete as delivered. A platform admin SHALL delete the group after reassigning its projects to another user group or an eligible person.

#### Scenario: Deleting a group that owns a project is refused

- **GIVEN** user group `g-1` named "Connectivity PMs" owns project `proj-1`, has admin `pm-1`, member `pm-2` and covers `customer-b`, and `galaxy-admin` holds the `admin` role
- **WHEN** `galaxy-admin` deletes `g-1` with an `Idempotency-Key`
- **THEN** the response is 409 with a TMF `Error` body whose message names `proj-1` as owned by the group, `g-1` still exists with its admins, members and covered customers, and `proj-1` still waits in `g-1`'s queue

#### Scenario: Deleting the group after its projects are reassigned succeeds

- **GIVEN** user group `g-1` owned `proj-1` and `galaxy-admin` has reassigned `proj-1` to the eligible project manager `pm-3`
- **WHEN** `galaxy-admin` deletes `g-1` with an `Idempotency-Key`
- **THEN** the response is 204, `g-1` no longer appears in the group list, and `proj-1` still shows `pm-3` as its owner

#### Scenario: A group that owns no project still deletes as delivered

- **GIVEN** user group `g-1` covers `customer-b`, has member `pm-2`, and owns no project
- **WHEN** `galaxy-admin` deletes `g-1` with an `Idempotency-Key`
- **THEN** the response is 204, the group no longer appears in the group list, and `pm-2` no longer covers `customer-b` on its next request
