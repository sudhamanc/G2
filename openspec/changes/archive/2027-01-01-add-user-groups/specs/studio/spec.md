# Spec Delta

## ADDED Requirements

### Requirement: Users and groups screen configures groups, memberships and user access

Galaxy Studio SHALL provide a separate Users and groups screen listing user groups and users. A platform admin SHALL see every group's name, admins, members and covered customers and every user's email, roles, direct customers and group memberships, and SHALL create, rename and delete groups, set admins, members and covered customers, and assign and remove roles and direct customers. Saving MUST persist the change and the screen MUST show the saved state.

#### Scenario: Admin creates a group from the Users and groups screen

- **GIVEN** `galaxy-admin` holds the `admin` role and no group named "Connectivity PMs" exists
- **WHEN** `galaxy-admin` opens the Users and groups screen, starts a new group, enters the name "Connectivity PMs", selects covered customer Customer B and admin `pm-1` from the pickers, and saves
- **THEN** the groups list shows "Connectivity PMs" with admin `pm-1`, no members and covered customer Customer B, and re-opening the screen still shows the saved group

#### Scenario: Admin sets a user's roles and direct customers

- **GIVEN** user `pm-3` holds no roles and has no direct customer assignment
- **WHEN** `galaxy-admin` selects the `customerProjectManager` role and Customer A as a direct customer for `pm-3` in the users list and saves
- **THEN** `pm-3`'s row shows the `customerProjectManager` role and direct customer Customer A, and re-opening the screen shows the same roles and direct customer

#### Scenario: Admin sees a user's group memberships

- **GIVEN** user `pm-2` is a member of group `g-1` named "Connectivity PMs"
- **WHEN** `galaxy-admin` opens the users list on the Users and groups screen
- **THEN** `pm-2`'s row lists group "Connectivity PMs"

#### Scenario: Admin deletes a group

- **GIVEN** user group `g-1` named "Connectivity PMs" exists
- **WHEN** `galaxy-admin` chooses delete for `g-1`, confirms, and the platform accepts the action
- **THEN** "Connectivity PMs" no longer appears in the groups list, and re-opening the screen shows it absent

#### Scenario: A refused save shows the reason and leaves the change unapplied

- **GIVEN** user group `g-1` is named "Connectivity PMs" and another group is already named "Field Services"
- **WHEN** `galaxy-admin` renames `g-1` to "Field Services" and saves, and the platform responds with status 409, reason `Conflict` and correlation id `corr-2`
- **THEN** the screen shows the reason `Conflict` and `corr-2`, the groups list still shows `g-1` as "Connectivity PMs", and no group carries the name "Field Services" twice

#### Scenario: A failed save shows an error state with its correlation id and a retry

- **GIVEN** `galaxy-admin` has entered a new group name, covered customer Customer B and admin `pm-1`
- **WHEN** `galaxy-admin` saves and the platform fails with status 503 and correlation id `corr-9`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, and the entered name, covered customer and admin remain in the form
- **AND WHEN** `galaxy-admin` confirms retry and the platform now accepts the save
- **THEN** the group is created and appears in the groups list

### Requirement: Users and groups screen uses searchable pickers with no typed identifiers

Every choice in the Users and groups screen — group admins, members, covered customers, roles and direct customers — MUST be made through a searchable picker that lists selectable entries by name and filters as the person types. A picker MUST offer only selectable entries, and the screen MUST NOT include any field where the identifier of a user, customer, role or group is typed, or accept an identifier as a selection.

#### Scenario: Covered-customers picker filters as the person types

- **GIVEN** customers Customer A (`customer-a`) and Customer B (`customer-b`) exist
- **WHEN** `galaxy-admin` opens the covered-customers picker on a group and types "B"
- **THEN** the picker lists Customer B and not Customer A, selecting Customer B adds it to the group's covered customers, and no field on the screen accepts a customer identifier typed by hand

#### Scenario: Member picker filters users by email

- **GIVEN** users `pm-1@example.internal`, `pm-2@example.internal` and `pm-3@example.internal` exist and `pm-1` administers group `g-1`
- **WHEN** `pm-1` opens the member picker for `g-1` and types "pm-2@"
- **THEN** the picker lists only `pm-2@example.internal` among matches, and selecting that entry adds `pm-2@example.internal` as a member of `g-1`

#### Scenario: Role picker lists roles by name

- **GIVEN** roles `customerProjectManager`, `programManager`, `internalReadOnly` and `orderOperations` exist
- **WHEN** `galaxy-admin` opens the role picker for user `pm-3`
- **THEN** the picker lists the roles by name, and selecting `customerProjectManager` assigns that role to `pm-3` with no role identifier typed anywhere

#### Scenario: A picker with no match offers nothing to select

- **GIVEN** no customer is named "Zzz"
- **WHEN** `galaxy-admin` types "Zzz" in the covered-customers picker
- **THEN** the picker lists no entries and no customer can be added to the group's covered customers from that search

#### Scenario: No text field on the screen accepts a typed identifier

- **WHEN** the Users and groups screen is opened by a platform admin and by a group admin
- **THEN** every user, customer, role, admin and member choice is a picker listing entries by label, and no text input on the screen accepts a user, customer, role or group identifier as a value

### Requirement: Users and groups screen gates access by platform admin and group administration

The Users and groups screen SHALL be usable only by platform admins and by users who administer at least one user group. Any other authenticated user MUST see an access-refused message, no group or user data, and the screen MUST NOT request group or user data. A platform 403 MUST render as access refused with the reason and correlation id. An access change MUST take effect on the next load: a newly appointed group admin sees their group; a removed group admin sees access refused.

#### Scenario: User without admin role and no group administration is refused

- **GIVEN** `cat-1` holds only the catalog-manager role and administers no user group
- **WHEN** `cat-1` opens the Users and groups screen
- **THEN** the screen shows an access-refused message, displays no group or user data, and issues no request for group or user data

#### Scenario: Group admin access follows an appointment or removal on the next load

- **GIVEN** `pm-1` administers no user group and opening the Users and groups screen is refused
- **WHEN** an administrator appoints `pm-1` as an admin of group `g-1` and `pm-1` reloads the screen
- **THEN** the screen shows `g-1`
- **AND WHEN** an administrator removes `pm-1` as an admin of `g-1` and `pm-1` reloads the screen
- **THEN** the screen shows access refused and no group or user data

#### Scenario: Platform 403 renders as access refused with reason and correlation id

- **GIVEN** `pm-1` was removed as an admin of group `g-1` while the screen was open
- **WHEN** a group or user read is refused with status 403, reason `Forbidden` and correlation id `corr-3`
- **THEN** the screen shows an access-refused message with reason `Forbidden` and `corr-3`, and displays no group or user data

#### Scenario: Admin sees every group and user

- **GIVEN** group `g-1` has admin `pm-1`, group `g-2` has admin `pm-3`, and users `galaxy-pm`, `pm-1`, `pm-2` and `pm-3` exist
- **WHEN** `galaxy-admin` opens the Users and groups screen
- **THEN** the groups list shows both `g-1` and `g-2`, and the users list shows `galaxy-pm`, `pm-1`, `pm-2` and `pm-3`

### Requirement: Group admin view is limited to members of administered groups

The group admin view SHALL list only the groups the caller administers, with each group's name, admins, members and covered customers. It SHALL allow adding and removing members and MUST NOT offer changing the group's name, admins or covered customers, which SHALL be read-only or absent. User roles and direct customers MUST NOT be shown or editable; the view has no role or direct-customer field or control. A refused change MUST show its reason and correlation id and remain unapplied.

#### Scenario: Group admin sees only administered groups

- **GIVEN** group `g-1` has admin `pm-1` and group `g-2` has admin `pm-3`
- **WHEN** `pm-1` opens the Users and groups screen
- **THEN** the groups list shows `g-1` only, with its name, admins, members and covered customers; `g-2` does not appear

#### Scenario: Group admin opens the address of a group they do not administer

- **GIVEN** group `g-2` has admin `pm-3` and `pm-1` administers `g-1` only
- **WHEN** `pm-1` opens the address of `g-2`
- **THEN** the screen shows access refused and no data of `g-2`

#### Scenario: Group admin adds a member from the screen

- **GIVEN** `pm-1` administers group `g-1` and user `pm-2` exists and is not a member of `g-1`
- **WHEN** `pm-1` opens `g-1`, picks `pm-2` in the member picker and saves
- **THEN** the change is saved and `g-1` shows `pm-2` as a member

#### Scenario: Group admin removes a member from the screen

- **GIVEN** `pm-1` administers group `g-1` and `pm-2` is a member of `g-1`
- **WHEN** `pm-1` removes `pm-2` in `g-1` and saves
- **THEN** the change is saved and `g-1` no longer lists `pm-2` as a member

#### Scenario: Group admin has no user roles or direct customers and no controls for them

- **GIVEN** `pm-1` administers group `g-1`, user `pm-3` holds `customerProjectManager`, and `pm-3` is assigned directly to `customer-a`
- **WHEN** `pm-1` opens the Users and groups screen
- **THEN** no role or direct-customer value is shown for any user (those fields are absent, not read-only), and the screen offers no control to assign or remove roles or to change direct customers

#### Scenario: Group admin controls for group admins, customers and name are absent or read-only

- **GIVEN** `pm-1` administers group `g-1`
- **WHEN** `pm-1` views `g-1` on the Users and groups screen
- **THEN** `g-1`'s admins and covered customers are shown read-only or not at all, and the screen offers no control to rename `g-1` or to change its admins or covered customers

#### Scenario: A stale group admin change is refused and left unapplied

- **GIVEN** `pm-1` opened group `g-1` as its admin, and an administrator then removed `pm-1` as an admin of `g-1`
- **WHEN** `pm-1` picks `pm-3` in the member picker and saves, and the platform responds with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5`, refreshes the view, and `g-1` does not list `pm-3` as a member
