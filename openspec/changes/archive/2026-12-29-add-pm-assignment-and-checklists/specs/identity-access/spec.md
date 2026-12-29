# Spec Delta

## ADDED Requirements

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

## MODIFIED Requirements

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
