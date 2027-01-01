# model-registry — Spec Delta

## MODIFIED Requirements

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

## ADDED Requirements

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
