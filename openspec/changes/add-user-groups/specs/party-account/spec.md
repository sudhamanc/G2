# Spec Delta

## MODIFIED Requirements

### Requirement: Customer project managers see only assigned customers' party data

The component SHALL scope its customer, party-role and account collections, item reads and party-context resolution by the caller's coverage: customers assigned directly or covered by a user group the caller belongs to (for a program manager, its supervised union). A caller holding `customerProjectManager` MUST read only references of covered customers, and a direct request outside that coverage MUST be rejected with a TMF-shaped 403 carrying no item data. An admin SHALL see all customer data.

#### Scenario: PM collection query returns only assigned customers

- **GIVEN** a PM user assigned to customer A but not customer B, and the customer collection containing references of both customers
- **WHEN** the PM queries the customer collection with a valid access token
- **THEN** the response contains only customer A's references, and no reference of customer B appears in the body

#### Scenario: PM direct request for an unassigned customer is forbidden

- **GIVEN** a PM user not assigned to customer B
- **WHEN** the PM requests the reference of customer B by its identifier
- **THEN** the response has status 403 with non-empty `code` and `reason`, and the reference's data is not present in the response

#### Scenario: Admin sees all customers

- **GIVEN** an admin user and the customer collection containing references of customers A and B
- **WHEN** the admin queries the collection
- **THEN** the response contains references of both customers

#### Scenario: Group membership grants customer and party data on the next request

- **GIVEN** `pm-2` holds `customerProjectManager`, has no direct customer assignment, is member of user group `g-1` covering `customer-b`, and the customer, party-role and account collections hold references of `customer-a` and `customer-b`
- **WHEN** `pm-2` queries the customer, party-role and account collections
- **THEN** each response contains only `customer-b`'s references, and no `customer-a` reference appears in any of them

#### Scenario: Direct party read outside group coverage is forbidden

- **GIVEN** `pm-2` is member of group `g-1` covering `customer-b` with no direct assignment, and a customer reference of `customer-c` exists
- **WHEN** `pm-2` requests the reference of `customer-c` by its identifier
- **THEN** the response has status 403 with non-empty `code` and `reason`, and the reference's data is not present in the response

#### Scenario: Leaving a group revokes party data on the next request

- **GIVEN** `pm-2` is member of group `g-1` covering `customer-b` with no direct assignment
- **WHEN** an administrator removes `pm-2` from `g-1` and `pm-2` queries the customer collection and requests a `customer-b` reference
- **THEN** the collection returns no `customer-b` reference, and the direct request responds 403 with a TMF-shaped body and no item data

#### Scenario: Group coverage extends a program manager's supervised union for party data

- **GIVEN** `pgm-1` holds only the `programManager` role, oversees `pm-2` who has no direct assignment and is member of group `g-1` covering `customer-b`, and the customer collection holds references of `customer-b`
- **WHEN** `pgm-1` queries the customer collection
- **THEN** the response returns `customer-b`'s references

#### Scenario: Order party-context resolution follows group coverage

- **GIVEN** `pm-2` is member of group `g-1` covering `customer-b` with no direct assignment, party role reference `ext-pr-b` belongs to `customer-b`, and party role reference `ext-pr-c` belongs to `customer-c`
- **WHEN** `pm-2` resolves an order party context referencing `ext-pr-b` and `ext-pr-c`
- **THEN** the resolved context contains the party role of `ext-pr-b`, and the unresolvable list names `ext-pr-c`
