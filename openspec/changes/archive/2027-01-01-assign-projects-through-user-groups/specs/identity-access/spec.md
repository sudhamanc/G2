# Spec Delta

## ADDED Requirements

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
