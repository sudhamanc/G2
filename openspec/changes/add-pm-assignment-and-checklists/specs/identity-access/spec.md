# Spec Delta

## ADDED Requirements

### Requirement: Program managers oversee the projects of assigned project managers

The platform SHALL provide a program-manager role. Admins SHALL assign and unassign project managers to a program manager through a TMF630-conformant, idempotent assignment resource whose changes take effect for subsequent policy decisions without redeployment. A program manager SHALL be authorized to read, assign and transfer the projects of their overseen PMs; projects outside that scope SHALL be refused with 403, and non-admin callers SHALL be refused supervision-assignment changes with 403.

#### Scenario: Admin assigns a project manager to a program manager

- **GIVEN** an authenticated admin caller and project manager `pm-1`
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

- **WHEN** an authenticated caller without the admin role attempts to create or delete a program-manager supervision assignment
- **THEN** the response is 403 with a TMF-shaped body and no assignment changes

#### Scenario: Duplicate supervision assignment is idempotent

- **GIVEN** an admin has assigned `pm-1` to `pgm-1` with `Idempotency-Key: key-pm-1`
- **WHEN** the same request is submitted again with the same key
- **THEN** the second submission receives the same status and body, and exactly one supervision assignment exists

### Requirement: Internal users have read-only visibility across all customers

A caller holding the internal-read-only role SHALL be able to read project data — projects, sites, milestones, RAID items, tasks, appointments, checklists and reports — for any customer, without a customer assignment. Every mutating command, including assignment, transfer, task actions and checklist completion, SHALL be refused for that role with a TMF-shaped 403, and no data SHALL change.

#### Scenario: Read-only user reads an unassigned customer's project

- **GIVEN** a user holding the internal-read-only role with no customer assignments
- **WHEN** the user requests project `proj-1` of customer `c-1`
- **THEN** the response is 200 with the project's data

#### Scenario: Read-only user cannot mutate project data

- **GIVEN** a user holding the internal-read-only role
- **WHEN** the user attempts to complete a checklist item, reassign a task, or assign a project
- **THEN** each attempt is refused with 403 and a TMF-shaped body, and the target data is unchanged

#### Scenario: Read-only role does not extend to command endpoints by inheritance

- **GIVEN** a user holding only the internal-read-only role
- **WHEN** the user invokes any project-management command endpoint
- **THEN** the response is 403 with a TMF-shaped body; read access never implies write access