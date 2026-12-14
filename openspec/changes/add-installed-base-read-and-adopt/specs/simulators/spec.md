# Spec Delta

## ADDED Requirements

### Requirement: The inventory simulator serves installed-base reads

The inventory simulator SHALL expose a TMF637/638/639-conformant read surface over the inventory items it holds: by id, and as collections filterable by customer, site, product-specification reference and state, with `offset`/`limit` paging and totals headers. Reads MUST be side-effect-free and idempotent. The simulator SHALL be seedable with pre-existing entries, and its scripted scenarios SHALL cover read behavior: `happy-path`, `reject` and `timeout`.

#### Scenario: Seeded entries are returned by filter

- **GIVEN** the simulator is seeded with an `active` entry for customer `cust-1` at site `site-1`
- **WHEN** a client reads the inventory collection filtered by customer `cust-1` and site `site-1`
- **THEN** the seeded entry is returned in the TMF637 shape with state `active` and totals headers consistent with the query

#### Scenario: Reads confirm adopted entries

- **GIVEN** an adoption write for an existing-service entry has been confirmed by the simulator
- **WHEN** a client reads the inventory collection filtered by that entry's site
- **THEN** the adopted entry is returned with its confirmed state and adoption reference

#### Scenario: Timeout scenario fails platform reads

- **GIVEN** scenario `timeout` is selected for read behavior
- **WHEN** the platform reads the installed base
- **THEN** the simulator does not respond within the read timeout, and the platform's read-failure behavior applies

#### Scenario: Repeated reads change nothing

- **GIVEN** the simulator holds seeded and confirmed entries
- **WHEN** the same read is issued twice
- **THEN** both responses are identical and the simulator's inventory state is unchanged