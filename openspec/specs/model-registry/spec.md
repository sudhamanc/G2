# model-registry Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the model-registry component: bring-your-own-model profiles that let Galaxy's agents run on any language model the platform operator chooses. Agents reference a profile by name only — never a provider, model id or credential — and the registry resolves the profile at runtime to provider, base URL, model id, authentication (via a secret reference, never a stored value), timeouts and a fallback profile.

## Requirements

### Requirement: Model profiles are managed as named records

The registry SHALL support creating, reading, updating and listing model profiles, each with a unique name, a provider, a base URL, a model id, an authentication type, a timeout, and an optional fallback profile name.

#### Scenario: Profile is created and retrievable by name

- **WHEN** a profile named `reasoning` is created with provider, base URL, model id, auth type and timeout
- **THEN** reading profile `reasoning` returns exactly those fields, and the name is unique — creating a second profile named `reasoning` is refused with a conflict error

#### Scenario: Invalid profile is rejected

- **WHEN** a profile is submitted with a missing base URL or an unknown auth type
- **THEN** creation fails with a validation error in the platform error shape naming the invalid field, and no profile is stored

### Requirement: Credentials exist only as secret references

A profile MUST store a reference to a secret (a pointer into the platform's secret store), never the credential value itself. Credential values MUST NOT appear in profile records, API responses, logs or error messages.

#### Scenario: Response never contains the credential

- **GIVEN** profile `fast` authenticates with a secret reference
- **WHEN** the profile is read through the API
- **THEN** the response contains the secret reference identifier and no credential value, and no log record from the operation contains the credential value

#### Scenario: Dangling secret reference is reported

- **GIVEN** profile `fast` references a secret that no longer exists
- **WHEN** an agent resolves profile `fast`
- **THEN** resolution fails with an error naming the missing secret reference, and no model call is attempted

### Requirement: Agents bind to profiles by name only

Agents MUST reference a model profile by its name; no agent configuration may hard-code a provider, base URL or model id. Resolving an unknown profile name SHALL fail with a clear error identifying the profile name.

#### Scenario: Unknown profile name fails clearly

- **GIVEN** an agent is configured to use profile `turbo`
- **WHEN** the agent runs and no profile named `turbo` exists
- **THEN** the run fails with an error naming profile `turbo` as not found, and no model call is made

### Requirement: Fallback profile is used on primary failure

When a profile declares a fallback and the primary model call fails with a provider-side error or timeout, the registry's resolution SHALL direct the agent to the fallback profile for the retry, and the fallback usage SHALL be observable (logged and counted).

#### Scenario: Primary timeout falls back

- **GIVEN** profile `reasoning` declares fallback `fast`, and the primary provider times out
- **WHEN** the agent's model call is retried
- **THEN** the retry uses profile `fast`'s provider and model, and a log record and metric show the fallback was used

### Requirement: Profiles can be disabled without deletion

A profile SHALL be activatable and deactivatable; a deactivated profile MUST NOT be resolvable for new agent runs, and deactivating a profile that an agent references SHALL produce the not-resolvable error rather than silently using another profile.

#### Scenario: Deactivated profile is refused

- **GIVEN** profile `fast` is deactivated
- **WHEN** an agent configured with `fast` runs
- **THEN** resolution fails with an error naming the deactivated profile, and no model call is made

### Requirement: Profile changes are audited

Every create, update, activation change and deletion of a profile SHALL be recorded with actor, timestamp and the changed fields (excluding any secret value), and the audit trail SHALL be readable by platform administrators.

#### Scenario: Update is auditable

- **WHEN** an administrator changes profile `reasoning`'s model id
- **THEN** an audit record exists naming the administrator, the timestamp, the field changed and the old and new values, and it contains no credential value
