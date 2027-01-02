# model-registry Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the model-registry component: bring-your-own-model profiles that let Galaxy's agents run on any language model the platform operator chooses. Agents reference a profile by name only — never a provider, model id or credential — and the registry resolves the profile at runtime to provider, base URL, model id, authentication (via a secret reference, never a stored value), timeouts and a fallback profile.

## Requirements

### Requirement: Model profiles are managed as named records

The registry SHALL support creating, reading, updating, activating, deactivating and deleting model profiles, each with a unique name, a provider, a base URL, a model id, an authentication type, a secret reference, a timeout, a maximum token count and an optional fallback profile name. Profile and binding mutations MUST be restricted to platform administrators; reads and resolution MUST be available to authenticated callers.

#### Scenario: Profile is created and retrievable by name

- **WHEN** an administrator creates a profile named `reasoning` with provider, base URL, model id, auth type, secret reference, timeout and max tokens
- **THEN** reading profile `reasoning` returns exactly those fields, and the name is unique — creating a second profile named `reasoning` is refused with a conflict error naming the existing profile, and no second record is stored

#### Scenario: Invalid profile is rejected

- **WHEN** an administrator submits a profile with a missing base URL, an unknown auth type, a negative timeout or a fallback naming a profile that does not exist
- **THEN** creation fails with a validation error in the platform error shape naming the invalid field, and no profile is stored

#### Scenario: Update changes only the addressed fields

- **GIVEN** profile `reasoning` exists with model id `model-a`
- **WHEN** an administrator updates only its model id to `model-b` via a merge-patch update
- **THEN** the profile's model id is `model-b` and every other field is unchanged

#### Scenario: Non-admin mutation is forbidden

- **WHEN** an authenticated caller without the administrator role attempts to create, update, activate, deactivate or delete a profile
- **THEN** the response has status 403 with a TMF-shaped error body, and the profile data is unchanged

#### Scenario: Unauthenticated access is rejected

- **WHEN** a client without an access token requests any profile record or the profile collection
- **THEN** the response has status 401 with a TMF-shaped error body, and no profile data is returned

### Requirement: Credentials exist only as secret references

A profile MUST store a reference to a secret (a pointer into the platform secret store), never the credential value itself. Credential values MUST NOT appear in profile records, API responses, logs, error messages or audit entries. Rotating credentials SHALL be an update of the secret reference to point at a newly stored secret; the registry MUST NOT accept a credential value through any operation.

#### Scenario: Response never contains the credential

- **GIVEN** profile `fast` authenticates with a secret reference
- **WHEN** the profile is read through the API
- **THEN** the response contains the secret reference identifier and no credential value, and no log record from the operation contains the credential value

#### Scenario: Credential value submission is refused

- **WHEN** an administrator submits a profile carrying a raw credential value in place of, or alongside, a secret reference
- **THEN** the submission fails with a validation error, and the value is not stored, echoed in the error, or written to any log

#### Scenario: Secret reference rotation takes effect without exposing values

- **GIVEN** profile `fast` references secret `sec-old`
- **WHEN** an administrator updates the profile's secret reference to `sec-new`
- **THEN** subsequent reads and resolutions report `sec-new`, the audit trail records the reference change (old and new reference identifiers) with no credential value, and `sec-old`'s value is never returned

#### Scenario: Dangling secret reference is reported

- **GIVEN** profile `fast` references a secret that no longer exists
- **WHEN** an agent resolves profile `fast`
- **THEN** resolution fails with an error naming the missing secret reference, and no model call is attempted

### Requirement: Agents bind to profiles by name only

Agents MUST reference a model profile by its name; no agent configuration may hard-code a provider, base URL or model id. The profile an agent uses SHALL be a binding record in the registry mapping the agent's name to a profile name; bindings MUST be unique per agent, MUST reference an existing profile, and MUST be rebindable by an administrator at runtime with no deploy. Resolving an unknown profile name or an agent without a binding SHALL fail with a clear error identifying the name.

#### Scenario: Agent's effective profile comes from its binding

- **GIVEN** agent `order-intake` is bound to profile `reasoning`
- **WHEN** the agent's effective model configuration is resolved
- **THEN** the configuration of profile `reasoning` is returned, and no provider or model id appears anywhere in the agent's own configuration

#### Scenario: Rebinding an agent takes effect with no deploy

- **GIVEN** agent `order-intake` is bound to profile `reasoning`, and profile `fast` exists
- **WHEN** an administrator rebinds agent `order-intake` to profile `fast`
- **THEN** the next resolution of the agent's effective configuration returns profile `fast`'s configuration, the rebinding is audited, and no redeployment of the agent occurred

#### Scenario: Binding to a nonexistent profile is refused

- **WHEN** an administrator creates a binding for agent `order-intake` to profile `turbo`, and no profile named `turbo` exists
- **THEN** the binding creation fails with a validation error naming profile `turbo` as not found, and no binding is stored

#### Scenario: Unknown profile name fails clearly

- **GIVEN** an agent is configured to use profile `turbo`
- **WHEN** the agent runs and no profile named `turbo` exists
- **THEN** the run fails with an error naming profile `turbo` as not found, and no model call is made

#### Scenario: Agent without a binding fails at its next request

- **GIVEN** no binding exists for agent `sample-agent`
- **WHEN** the agent runtime looks up the binding for `sample-agent` and resolves the agent's effective profile
- **THEN** the lookup returns no binding, the request fails with a configuration error naming `sample-agent` as unbound, no profile is resolved, and no model call is made

#### Scenario: The agent runtime's service identity looks up a binding by agent name

- **GIVEN** `sample-agent` is bound to profile `fast` and the agent runtime's machine-to-machine client is accepted by the model-registry audience
- **WHEN** the runtime identity looks up bindings filtered by agent `sample-agent`
- **THEN** exactly one binding is returned naming profile `fast`, and the response contains no credential value

### Requirement: Fallback profile is used on primary failure

When a profile declares a fallback and the primary model call fails with a provider-side error or timeout, the registry's resolution SHALL direct the agent to the fallback profile for the retry, and the fallback usage SHALL be observable (logged and counted). Fallback chains MUST be acyclic: a profile whose fallback declaration would create a cycle (directly or transitively) MUST be rejected at validation.

#### Scenario: Primary timeout falls back

- **GIVEN** profile `reasoning` declares fallback `fast`, and the primary provider times out
- **WHEN** the agent's model call is retried
- **THEN** the retry uses profile `fast`'s provider and model, and a log record and metric show the fallback was used

#### Scenario: Fallback cycle is rejected

- **GIVEN** profile `reasoning` declares fallback `fast`
- **WHEN** an administrator updates profile `fast` to declare fallback `reasoning`
- **THEN** the update fails with a validation error reporting the cycle (`fast` → `reasoning` → `fast`), and profile `fast` is unchanged

#### Scenario: Missing fallback stops the chain

- **GIVEN** profile `reasoning` declares fallback `fast`, and `fast` declares no fallback
- **WHEN** the primary call fails and the fallback call to `fast` also fails
- **THEN** the failure is reported to the agent with both attempts' reasons, and no further profile is attempted

#### Scenario: Unresolvable fallback profile stops the chain

- **GIVEN** profile `reasoning` declares fallback `fast`, the primary model call fails with a timeout, and profile `fast` is deactivated or does not exist
- **WHEN** the agent runtime resolves the fallback profile for the retry
- **THEN** the fallback resolution fails with an error naming profile `fast` and its failure mode, the request fails reporting the primary failure and the fallback resolution error, no model call is made for the fallback, and no other profile is attempted

### Requirement: Profiles can be disabled without deletion

A profile SHALL be activatable and deactivatable; a deactivated profile MUST NOT be resolvable for new agent runs, and deactivating a profile that an agent references SHALL produce the not-resolvable error rather than silently using another profile. Deletion of a profile that a binding or another profile's fallback references MUST be refused with a conflict error naming the referencing records.

#### Scenario: Deactivated profile is refused

- **GIVEN** profile `fast` is deactivated
- **WHEN** an agent configured with `fast` runs
- **THEN** resolution fails with an error naming the deactivated profile, and no model call is made

#### Scenario: Deleting a referenced profile is refused

- **GIVEN** agent `order-intake` is bound to profile `reasoning`
- **WHEN** an administrator deletes profile `reasoning`
- **THEN** the deletion fails with a conflict error naming agent `order-intake` as the referencing binding, and the profile still exists

### Requirement: Profile changes are audited

Every create, update, activation change, deletion of a profile and every binding create, rebind and removal SHALL be recorded with actor, timestamp and the changed fields (excluding any secret value), and the audit trail SHALL be readable by platform administrators.

#### Scenario: Update is auditable

- **WHEN** an administrator changes profile `reasoning`'s model id
- **THEN** an audit record exists naming the administrator, the timestamp, the field changed and the old and new values, and it contains no credential value

#### Scenario: Rebinding is auditable

- **WHEN** an administrator rebinds agent `order-intake` from `reasoning` to `fast`
- **THEN** an audit record exists naming the administrator, the timestamp, the agent, the old profile name and the new profile name

#### Scenario: Audit trail is admin-only

- **WHEN** an authenticated caller without the administrator role requests the audit trail
- **THEN** the response has status 403 with a TMF-shaped error body, and no audit records are returned

### Requirement: Profiles resolve to runtime model configuration

The registry SHALL expose a resolution operation: given a profile name, it returns the profile's runtime configuration — provider, base URL, model id, authentication type, secret reference, timeout, maximum tokens and fallback profile name — to authenticated callers. Resolution MUST NOT return any credential value, MUST NOT mutate the profile, and MUST fail with distinguishable errors for unknown, deactivated and dangling-secret-reference profiles.

#### Scenario: Resolution returns the full runtime configuration

- **GIVEN** profile `reasoning` exists, is active, and references an existing secret
- **WHEN** an authenticated caller resolves profile `reasoning`
- **THEN** the response contains provider, base URL, model id, auth type, secret reference, timeout, max tokens and the fallback name, and contains no credential value

#### Scenario: Resolution is repeatable and side-effect free

- **GIVEN** profile `reasoning` exists and is active
- **WHEN** the same caller resolves profile `reasoning` twice
- **THEN** both resolutions return equivalent configurations, and the profile record is unchanged by resolution

#### Scenario: Resolution failure modes are distinguishable

- **GIVEN** profiles `gone` (does not exist), `off` (deactivated) and `dangling` (secret reference missing)
- **WHEN** a caller resolves each of the three names
- **THEN** each resolution fails with an error that identifies the profile name and its specific failure mode (not found, deactivated, missing secret reference), and no model call is attempted in any case

#### Scenario: Resolution serves the agent runtime's service identity

- **GIVEN** profile `fast` exists, is active, and references an existing secret, and the agent runtime's machine-to-machine client is accepted by the model-registry audience in addition to the web client
- **WHEN** the agent runtime resolves profile `fast` with its service identity (its own client-credentials token)
- **THEN** the runtime configuration is returned with the secret reference and no credential value, and the response echoes the request's correlation id

#### Scenario: Unreachable secret store fails resolution without a model call

- **GIVEN** profile `fast` exists and is active, and the secret store cannot confirm the referenced secret (unavailable or access denied)
- **WHEN** the agent runtime resolves profile `fast`
- **THEN** resolution fails with a service-unavailable error whose body carries no profile fields, names no profile and contains no credential value, the profile record is unchanged, no model call is attempted, and the agent runtime reports its own configuration error naming the profile it requested

### Requirement: Profile connectivity is testable before use

The registry SHALL offer an administrator-gated test operation for a profile that performs a minimal, bounded provider-side call using the profile's referenced secret, and reports the result as healthy or unhealthy with a reason. The test MUST NOT expose the credential value, MUST NOT send customer data, and MUST NOT change the profile's stored configuration.

#### Scenario: Healthy profile passes the test

- **GIVEN** profile `fast` references a valid secret and its provider endpoint is reachable
- **WHEN** an administrator runs the connectivity test for profile `fast`
- **THEN** the result reports healthy, names no credential value, and the profile record is unchanged

#### Scenario: Unreachable provider reports unhealthy with reason

- **GIVEN** profile `slowpoke` references a provider endpoint that does not answer within the test timeout
- **WHEN** an administrator runs the connectivity test for profile `slowpoke`
- **THEN** the result reports unhealthy with a timeout reason, and the profile record is unchanged

#### Scenario: Test operation is admin-only

- **WHEN** an authenticated caller without the administrator role runs the connectivity test for a profile
- **THEN** the response has status 403 with a TMF-shaped error body, and no provider call is made

### Requirement: Profile and binding changes are announced on the event hub

Every profile create, update, activation change and deletion, and every binding create, rebind and removal, SHALL be announced on the platform event hub through the transactional outbox as `ModelProfileStateChangeEvent` and `AgentModelBindingChangeEvent` respectively, carrying the changed record's identity, the new state and the acting principal. Events MUST NOT contain credential values, and a failed publication MUST be republished by the sweeper until delivered.

#### Scenario: Profile state change is announced

- **GIVEN** a listener is subscribed to model-registry events on the hub
- **WHEN** an administrator deactivates profile `fast`
- **THEN** the listener receives a `ModelProfileStateChangeEvent` naming profile `fast` and its new state `deactivated`, and the event contains no credential value

#### Scenario: Rebinding is announced

- **GIVEN** a listener is subscribed to model-registry events on the hub
- **WHEN** an administrator rebinds agent `order-intake` from `reasoning` to `fast`
- **THEN** the listener receives an `AgentModelBindingChangeEvent` naming agent `order-intake`, the old profile `reasoning` and the new profile `fast`

#### Scenario: Event is published exactly once per committed change

- **GIVEN** a profile update committed successfully
- **WHEN** the event for that update is delivered
- **THEN** the listener receives exactly one event for that change, and a duplicate delivery is deduplicated by event id

### Requirement: The agent runtime's service identity is read-only on the model registry

The agent runtime's machine-to-machine identity — one client in the component identities registry, its secret only in the platform secret store — SHALL read model profiles, profile resolution and agent-to-profile bindings and MUST NOT write them. Any profile or binding create, update, activation change, connectivity test or delete attempted with its token SHALL be refused, leave the registry unchanged, and be recorded as denied. Existing user callers SHALL keep their access.

#### Scenario: Runtime identity resolves a profile and reads its agent's binding

- **GIVEN** the agent runtime's machine-to-machine client is accepted by the model-registry audience, profile `fast` is active, and `sample-agent` is bound to `fast`
- **WHEN** the runtime identity resolves profile `fast` and looks up bindings filtered by agent `sample-agent`
- **THEN** both reads succeed — the resolution returns profile `fast`'s runtime configuration with the secret reference, and the lookup returns the binding naming `fast` — and neither response contains a credential value

#### Scenario: Runtime identity is refused every profile and binding mutation

- **GIVEN** a valid token for the agent runtime's machine-to-machine client
- **WHEN** it attempts to create a model profile, update, activate or deactivate a profile, run a profile connectivity test, create or rebind a binding, or delete a profile or binding
- **THEN** each attempt is refused with a forbidden error, is recorded as denied with the identity and the request's correlation id, and no profile or binding changes

#### Scenario: User callers keep their existing model-registry access

- **GIVEN** a platform administrator user token and a non-admin user token
- **WHEN** the administrator updates a profile and the non-admin user attempts the same update
- **THEN** the administrator's update succeeds as before, and the non-admin user's attempt is refused with a forbidden error and no change

#### Scenario: The runtime identity's client secret is stored only in the secret store

- **GIVEN** the agent runtime's machine-to-machine client is provisioned
- **WHEN** the infrastructure configuration, the runtime's environment and the repository are inspected
- **THEN** the client secret value appears nowhere — only the secret's name or ARN — and the value is held in the platform secret store
