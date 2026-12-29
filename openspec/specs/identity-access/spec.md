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

A caller holding the `customerProjectManager` role SHALL be authorized only for the customers assigned to that user. Queries against a customer-scoped collection MUST return only items belonging to assigned customers, and a direct request for an item of an unassigned customer MUST be rejected with a TMF-shaped 403. A caller holding the `admin` role SHALL see all customers' data. The shared unassigned queue read is the sole exception.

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
