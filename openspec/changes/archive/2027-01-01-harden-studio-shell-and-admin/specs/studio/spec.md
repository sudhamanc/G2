# Spec Delta

## ADDED Requirements

### Requirement: Studio shell groups navigation by area and shows admin entries only to permitted roles

The Studio shell SHALL group its primary navigation into an Operations area and an Admin area, every entry opening its screen from its own address. Role definitions, Model registry and Audit trail SHALL appear only to callers holding the platform admin role; Orders, Umbrella orders and Fallout only to order-operations or admin callers; Dead letter only to event-operator or admin callers; Reference data and Users and groups to every signed-in caller.

#### Scenario: An administrator sees every area and the Admin entries

- **GIVEN** `galaxy-admin` holds the `admin` role
- **WHEN** `galaxy-admin` opens any Studio screen
- **THEN** the primary navigation shows Reference data (`/operations/reference-data`), Users and groups (`/admin/users-and-groups`), Orders (`/operations/orders`), Umbrella orders (`/operations/umbrella-orders`), Fallout (`/operations/fallout`), Dead letter (`/operations/dead-letter`), Role definitions (`/admin/roles`), Model registry (`/admin/model-registry`) and Audit trail (`/admin/audit`), with the Admin area listing Users and groups, Role definitions, Model registry and Audit trail

#### Scenario: A catalog manager sees no admin-only entry

- **GIVEN** `cat-1` holds only the `catalogManager` role
- **WHEN** `cat-1` opens any Studio screen
- **THEN** the primary navigation shows Reference data and Users and groups, and shows no link to Role definitions, Model registry, Audit trail, Orders, Umbrella orders, Fallout or Dead letter

#### Scenario: An order-operations user sees the operations entries and no admin-only entry

- **GIVEN** `ops-1` holds only the `orderOperations` role
- **WHEN** `ops-1` opens any Studio screen
- **THEN** the primary navigation shows Reference data, Users and groups, Orders, Umbrella orders and Fallout, and shows no link to Role definitions, Model registry, Audit trail or Dead letter

#### Scenario: An event operator sees the Dead letter entry and no admin-only entry

- **GIVEN** `ev-1` holds only the `eventOperator` role
- **WHEN** `ev-1` opens any Studio screen
- **THEN** the primary navigation shows Reference data, Users and groups and Dead letter, and shows no link to Role definitions, Model registry, Audit trail, Orders, Umbrella orders or Fallout

#### Scenario: Every admin screen opens from its own address

- **GIVEN** `galaxy-admin` holds the `admin` role
- **WHEN** `galaxy-admin` opens `/admin/roles`, `/admin/model-registry` and `/admin/audit` directly
- **THEN** the Role definitions, Model registry and Audit trail screens load respectively

### Requirement: Admin screens are usable only by platform admins

The Role definitions, Model registry and Audit trail screens SHALL be usable only by callers holding the platform admin role. Any other authenticated caller SHALL see an access-refused message naming that role and no role, profile, binding or audit data, and the screen MUST issue no request for it. A platform 403 SHALL render as access refused with the reason and correlation id, and an access change MUST take effect for a caller holding a new access token.

#### Scenario: A non-admin is refused with no admin reads

- **GIVEN** `cat-1` holds only the `catalogManager` role
- **WHEN** `cat-1` opens `/admin/roles`, `/admin/model-registry` and `/admin/audit`
- **THEN** each screen shows an access-refused message naming the platform admin role, displays no role, model profile, binding or audit entry, and issues no request to the role, model-registry or audit interface

#### Scenario: A platform refusal renders as access refused with reason and correlation id

- **GIVEN** `galaxy-admin` opens the Audit trail screen
- **WHEN** the platform audit read is refused with status 403, reason `Forbidden` and correlation id `corr-3`
- **THEN** the screen shows an access-refused message with reason `Forbidden` and `corr-3` and displays no audit entry

#### Scenario: An access change takes effect with a new access token

- **GIVEN** `pm-4` holds no admin role and `/admin/roles` shows access refused
- **WHEN** an administrator assigns the `admin` role to `pm-4`, and `pm-4` signs in again (obtaining a new access token) and reopens `/admin/roles`
- **THEN** the screen lists the roles
- **AND WHEN** an administrator removes the `admin` role from `pm-4`, and `pm-4` signs in again (obtaining a new access token) and reloads `/admin/roles`
- **THEN** the screen shows access refused and no role data

### Requirement: Admin screens show loading, empty and retryable failure states

Each admin screen SHALL show a loading state while it reads, an empty state when the list it shows has no entries, and MUST NOT show an empty list in place of a failed read. A failed read SHALL render an error state displaying the failure's correlation id with a retry action that re-reads the failed interface.

#### Scenario: A screen shows a loading state while its read is pending

- **GIVEN** the role collection read has not answered yet
- **WHEN** `galaxy-admin` opens `/admin/roles`
- **THEN** the screen shows a loading state and no role row

#### Scenario: An empty role collection shows the empty state

- **GIVEN** the platform reports no roles
- **WHEN** `galaxy-admin` opens `/admin/roles`
- **THEN** the screen shows an empty state and no role row

#### Scenario: A read failure renders a retryable error with its correlation id

- **GIVEN** the model-profile read fails with status 503 and correlation id `corr-9`
- **WHEN** `galaxy-admin` opens `/admin/model-registry`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, shows no empty-list state and no model profile
- **AND WHEN** `galaxy-admin` confirms retry and the read now returns profiles `reasoning` and `fast`
- **THEN** the screen lists `reasoning` and `fast`

### Requirement: Role definitions screen lists, creates and updates roles

The Role definitions screen SHALL list every role with its name, description and whether it is a system role, and SHALL let a platform admin create a role with a name and description and update a role's description and, for a non-system role, its name. Saving MUST persist the change and the screen MUST show the saved state. A system role's name MUST NOT be offered for editing.

#### Scenario: Admin sees every role

- **GIVEN** roles `admin` (system, description "Platform administrator — sees all customers and all admin APIs."), `customerProjectManager` (system, description "Customer project manager — sees only assigned customers' data.") and `billingClerk` (not a system role) exist
- **WHEN** `galaxy-admin` opens `/admin/roles`
- **THEN** the roles list shows all three with their names and descriptions, marking `admin` and `customerProjectManager` as system roles and `billingClerk` as not a system role

#### Scenario: Admin creates a role

- **GIVEN** `galaxy-admin` holds the `admin` role and no role named `billingClerk` exists
- **WHEN** `galaxy-admin` opens `/admin/roles`, starts a new role, enters the name `billingClerk` and the description "Can read billing-bridge records.", and saves
- **THEN** the roles list shows `billingClerk` with that description and as not a system role, and re-opening the screen still shows it

#### Scenario: Admin updates a non-system role's name and description

- **GIVEN** role `billingClerk` exists with description "Can read billing-bridge records."
- **WHEN** `galaxy-admin` changes its name to `billingOfficer` and its description to "Can read billing-bridge and inventory records.", and saves
- **THEN** the roles list shows `billingOfficer` with the new description, and re-opening the screen shows the same

#### Scenario: A system role's description changes but its name is not editable

- **GIVEN** role `admin` is a system role with description "Platform administrator — sees all customers and all admin APIs."
- **WHEN** `galaxy-admin` opens the edit for `admin` and changes its description to "Platform administrator."
- **THEN** the name `admin` is shown read-only with no control to change it, and saving persists the new description, which re-opening the screen shows with the name unchanged

#### Scenario: A refused save shows the reason and leaves the change unapplied

- **GIVEN** roles `billingClerk` and `billingOfficer` exist
- **WHEN** `galaxy-admin` renames `billingClerk` to `billingOfficer` and saves, and the platform responds with status 409, reason `Conflict` and correlation id `corr-2`
- **THEN** the screen shows `Conflict` and `corr-2`, the roles list still shows `billingClerk`, and exactly one role named `billingOfficer` exists

#### Scenario: A blank role name is rejected before any request

- **GIVEN** `galaxy-admin` starts a new role
- **WHEN** `galaxy-admin` leaves the name blank and saves
- **THEN** the screen shows a validation message naming the name field and submits no create request

#### Scenario: A forbidden role save shows the refusal and leaves the list unchanged

- **GIVEN** `galaxy-admin` has the Role definitions screen open with new role `billingClerk`
- **WHEN** `galaxy-admin` saves and the platform refuses with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5` and the roles list is unchanged

#### Scenario: A failed save shows an error state with its correlation id and a retry

- **GIVEN** `galaxy-admin` has entered the name `billingClerk` and the description "Can read billing-bridge records." for a new role
- **WHEN** `galaxy-admin` saves and the platform fails with status 503 and correlation id `corr-9`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, and the entered name and description remain in the form
- **AND WHEN** `galaxy-admin` confirms retry and the platform now accepts the save
- **THEN** the role is created and appears in the roles list

### Requirement: Admin commands carry an idempotency key and apply once

Every command an admin screen submits — creating or updating a role, creating or updating a model profile, activating or deactivating a profile, binding or rebinding an agent — SHALL carry an `Idempotency-Key` created once per submission or confirmation and re-used when the same submission is retried. A repeated submission SHALL return the original result and MUST apply the change once. The connectivity test SHALL send no idempotency key.

#### Scenario: A retried save sends the same idempotency key

- **GIVEN** `galaxy-admin` saves a new role and the platform fails with status 503 and correlation id `corr-9`
- **WHEN** `galaxy-admin` confirms the retry and the platform accepts the save
- **THEN** the accepted request carried the same `Idempotency-Key` header as the failed attempt

#### Scenario: A duplicate submission with the same key applies once

- **GIVEN** a rebind of agent `order-intake` from profile `reasoning` to profile `fast` was accepted with `Idempotency-Key` `key-1`
- **WHEN** the same submission is sent again with `key-1`
- **THEN** the platform returns the original result and the binding shows `order-intake` bound to `fast` with no further change

#### Scenario: The connectivity test sends no idempotency key

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `fast`
- **WHEN** the test request is submitted
- **THEN** the request carries no `Idempotency-Key` header

### Requirement: Model registry screen lists profiles and agent bindings without credentials

The Model registry screen SHALL list every model profile — name, provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens, fallback profile name and state — and every agent-to-profile binding with its agent name and profile name. It SHALL show the secret reference only: no credential value SHALL be displayed, and the screen SHALL offer no field for entering a credential value.

#### Scenario: Admin sees the profiles and their bindings

- **GIVEN** profiles `reasoning` (provider `openai`, model identifier `gpt-4o`, base URL `https://api.openai.com/v1`, auth type `apiKey`, secret reference `galaxy-model-openai-primary`, timeout 60, maximum tokens 4096, fallback `fast`, state `active`) and `fast` (provider `anthropic`, model identifier `claude-3-5-haiku-20241022`, base URL `https://api.anthropic.com`, auth type `apiKey`, secret reference `galaxy-model-anthropic-fast`, timeout 30, maximum tokens 2048, no fallback, state `active`) exist, and binding `order-intake` to `reasoning` exists
- **WHEN** `galaxy-admin` opens `/admin/model-registry`
- **THEN** the screen lists both profiles with their name, provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens, fallback and state, and lists binding `order-intake` bound to profile `reasoning`

#### Scenario: The screen shows the secret reference and never a credential value

- **GIVEN** the profile read for `fast` returns secret reference `galaxy-model-anthropic-fast`
- **WHEN** `galaxy-admin` opens `/admin/model-registry` and the profile form for `fast`
- **THEN** the secret reference is shown as text, no credential value appears on the screen, and the screen offers no field for entering a credential value

#### Scenario: The profile form offers the existing profiles as fallback choices

- **GIVEN** profiles `reasoning` and `fast` exist
- **WHEN** `galaxy-admin` opens the form for a new profile and the fallback choice
- **THEN** the fallback choice lists `reasoning`, `fast` and an option for no fallback, and selecting `fast` sets the fallback to `fast` with no profile name typed

### Requirement: Model registry screen creates and edits model profiles

The Model registry screen SHALL let a platform admin create a model profile with name, provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens and optional fallback, and edit a profile's provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens and fallback. Saving MUST persist the change and re-opening MUST show it; a profile's name and state are not editable in the form.

#### Scenario: Admin creates a model profile

- **GIVEN** no profile named `slowpoke` exists
- **WHEN** `galaxy-admin` creates a profile named `slowpoke` with provider `vllm`, base URL `https://vllm.example.test/v1`, model identifier `llama-3`, auth type `apiKey`, secret reference `galaxy-model-slowpoke`, timeout 90, maximum tokens 2048 and no fallback, and saves
- **THEN** the profiles list shows `slowpoke` with those values and state `active`, and re-opening the screen shows the same

#### Scenario: Admin edits a profile's model identifier and secret reference

- **GIVEN** profile `fast` has model identifier `claude-3-5-haiku-20241022` and secret reference `galaxy-model-sec-old`
- **WHEN** `galaxy-admin` changes its model identifier to `claude-3-5-sonnet-20241022` and its secret reference to `galaxy-model-sec-new`, and saves
- **THEN** the profiles list shows `claude-3-5-sonnet-20241022` and `galaxy-model-sec-new`, every other field of `fast` is unchanged, and re-opening the screen shows the same

#### Scenario: A profile's name and state are not editable in the profile form

- **GIVEN** profile `fast` exists and is active
- **WHEN** `galaxy-admin` opens the edit form for `fast`
- **THEN** the name is shown read-only with no control to change it, and no field in the form sets the state

#### Scenario: A profile with a missing base URL is refused naming the field

- **GIVEN** `galaxy-admin` has the profile form open for a new profile
- **WHEN** `galaxy-admin` saves and the platform responds with status 400, reason `InvalidInput`, message `baseUrl is required` and correlation id `corr-3`
- **THEN** the screen shows `InvalidInput`, `baseUrl is required` and `corr-3`, and the profiles list is unchanged

#### Scenario: A duplicate profile name is refused and leaves the list unchanged

- **GIVEN** profile `reasoning` exists
- **WHEN** `galaxy-admin` creates a profile named `reasoning` and saves, and the platform responds with status 409, reason `Conflict`, message `Model profile 'reasoning' already exists` and correlation id `corr-2`
- **THEN** the screen shows `Conflict` and `corr-2`, and the profiles list holds exactly one profile named `reasoning`

#### Scenario: A fallback cycle is refused with the reason the platform reports

- **GIVEN** profile `reasoning` declares fallback `fast`, and profile `fast` declares no fallback
- **WHEN** `galaxy-admin` edits `fast` to declare fallback `reasoning` and saves, and the platform responds with status 400, reason `InvalidInput`, message `fallbackProfileName would create a cycle: fast → reasoning → fast` and correlation id `corr-4`
- **THEN** the screen shows `InvalidInput`, the message and `corr-4`, and `fast` still declares no fallback

#### Scenario: A failed profile save keeps the entered values and retries

- **GIVEN** `galaxy-admin` has entered the values for a new profile named `slowpoke`
- **WHEN** `galaxy-admin` saves and the platform fails with status 503 and correlation id `corr-9`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, and the entered values remain in the form
- **AND WHEN** `galaxy-admin` confirms retry and the platform now accepts the save
- **THEN** `slowpoke` appears in the profiles list

### Requirement: Model registry screen activates and deactivates profiles with confirmation

The Model registry screen SHALL let a platform admin deactivate an active profile and activate an inactive profile only after a keyboard-operable confirmation. A dismissed confirmation MUST send no request; on success the profile SHALL show its new state and keep it on re-opening; a refusal SHALL show the reason and correlation id and refresh the profile's state.

#### Scenario: A confirmed deactivation shows the inactive state

- **GIVEN** profile `fast` is active and `galaxy-admin` opens its deactivate confirmation
- **WHEN** `galaxy-admin` confirms and the platform accepts the deactivation, announcing a `ModelProfileStateChangeEvent` naming profile `fast` with state `inactive`
- **THEN** the profiles list shows `fast` as `inactive`, offers activation for `fast` and no deactivation, and re-opening the screen shows `fast` as `inactive`

#### Scenario: Dismissing the confirmation sends no state change

- **GIVEN** profile `fast` is active
- **WHEN** `galaxy-admin` opens the deactivate confirmation for `fast` and dismisses it
- **THEN** no activation or deactivation request is submitted and `fast` stays active

#### Scenario: A profile already inactive is reported and its state refreshes

- **GIVEN** the profiles list shows `fast` as active and another administrator has deactivated it in the meantime
- **WHEN** `galaxy-admin` confirms deactivate for `fast` and the platform responds with status 409, reason `Conflict` and correlation id `corr-4`
- **THEN** the screen shows `Conflict` and `corr-4` and the profiles list refreshes so `fast` is shown as `inactive`

#### Scenario: A forbidden state change is reported and leaves the state unchanged

- **GIVEN** the profiles list shows `fast` as active
- **WHEN** `galaxy-admin` confirms deactivate for `fast` and the platform refuses with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5` and `fast` remains shown as `active`

### Requirement: Model registry screen tests a profile's connectivity

The Model registry screen SHALL let a platform admin run a connectivity test for a profile and show the result: `healthy`, or `unhealthy` with the reason the platform states. The result SHALL name the tested profile and MUST NOT display a credential value; a test MUST NOT change the profile's stored configuration.

#### Scenario: A healthy profile reports healthy

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `fast`
- **WHEN** the platform returns status `healthy` with test time `2026-12-08T10:05:00Z`
- **THEN** the screen shows profile `fast` as `healthy` with that test time and no credential value

#### Scenario: An unhealthy profile reports the platform's reason

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `slowpoke`
- **WHEN** the platform returns status `unhealthy` with reason `timeout`
- **THEN** the screen shows profile `slowpoke` as `unhealthy` with reason `timeout`, and the listed configuration of `slowpoke` is unchanged

#### Scenario: A refused test shows the reason and correlation id

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `fast`
- **WHEN** the platform refuses with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5` and shows no result status for that test

#### Scenario: A failed test renders a retryable error with its correlation id

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `fast`
- **WHEN** the platform fails with status 503 and correlation id `corr-8`
- **THEN** the screen shows an error state displaying `corr-8` and a retry action
- **AND WHEN** `galaxy-admin` confirms retry and the platform now returns status `healthy`
- **THEN** the screen shows profile `fast` as `healthy`

### Requirement: Model registry screen binds and rebinds agents to profiles

The Model registry screen SHALL let a platform admin bind an unbound agent to a profile and rebind a bound agent to another profile, each chosen from the active profiles. Saving MUST persist the change and the binding list SHALL show the new profile after re-opening; closing the form without saving MUST send no change; a refusal SHALL show the reason and correlation id and keep the binding as it was.

#### Scenario: Admin rebinds an agent to another profile

- **GIVEN** binding `order-intake` to profile `reasoning` exists and profiles `reasoning` and `fast` are active
- **WHEN** `galaxy-admin` opens the rebind for `order-intake`, chooses `fast` from the profile choices, saves, and the platform accepts
- **THEN** exactly one binding-change request was submitted carrying an `Idempotency-Key` header, the bindings list shows `order-intake` bound to `fast`, and re-opening the screen shows the same

#### Scenario: The profile choice lists only active profiles

- **GIVEN** profiles `reasoning` and `fast` are active and profile `slowpoke` is inactive
- **WHEN** `galaxy-admin` opens the rebind for `order-intake`
- **THEN** the profile choice lists `reasoning` and `fast` and not `slowpoke`, and selecting `fast` sets it with no profile name typed

#### Scenario: Closing the rebind form without saving sends no change

- **GIVEN** binding `order-intake` to profile `reasoning` exists and profile `fast` is active
- **WHEN** `galaxy-admin` opens the rebind for `order-intake`, chooses `fast` and closes the form without saving
- **THEN** no binding-change request is submitted and the bindings list still shows `order-intake` bound to `reasoning`

#### Scenario: Rebinding to a profile the platform reports missing is refused

- **GIVEN** binding `order-intake` to profile `reasoning` exists, the profile choices list the active profile `fast`, and `fast` has since been removed
- **WHEN** `galaxy-admin` rebinds `order-intake` to `fast` and the platform responds with status 400, reason `InvalidInput`, message `profile 'fast' was not found` and correlation id `corr-6`
- **THEN** the screen shows `InvalidInput`, the message and `corr-6`, and the bindings list still shows `order-intake` bound to `reasoning`

#### Scenario: Admin binds an unbound agent

- **GIVEN** agent `catalog-design` has no binding and profiles `reasoning` and `fast` are active
- **WHEN** `galaxy-admin` binds agent `catalog-design` to profile `reasoning` and saves
- **THEN** the bindings list shows `catalog-design` bound to `reasoning`, and re-opening the screen shows the same

#### Scenario: A binding for an already-bound agent is refused

- **GIVEN** binding `order-intake` to profile `reasoning` exists
- **WHEN** `galaxy-admin` creates a binding for agent `order-intake` and the platform responds with status 409, reason `Conflict` and correlation id `corr-7`
- **THEN** the screen shows `Conflict` and `corr-7`, and `order-intake` has one binding

#### Scenario: A forbidden rebind leaves the binding unchanged

- **GIVEN** binding `order-intake` to profile `reasoning` exists and profile `fast` is active
- **WHEN** `galaxy-admin` rebinds `order-intake` to `fast` and the platform refuses with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5` and the bindings list still shows `order-intake` bound to `reasoning`

#### Scenario: A rebind from the screen takes effect with no deploy

- **GIVEN** agent `order-intake` is bound to profile `reasoning`, profile `fast` is active, and `galaxy-admin` has the Model registry screen open
- **WHEN** `galaxy-admin` rebinds `order-intake` to `fast` and the platform accepts
- **THEN** the next resolution of `order-intake`'s effective model configuration returns profile `fast`'s configuration, the platform announces an `AgentModelBindingChangeEvent` naming agent `order-intake`, old profile `reasoning` and new profile `fast`, and no deployment occurred

### Requirement: Audit trail screen lists and filters platform audit entries

The Audit trail screen SHALL list platform audit entries newest first, each with actor, action, target, outcome, timestamp and correlation id, and SHALL filter the list by actor, action, outcome and creation-time window passed to the audit read. An empty result SHALL show an empty state, and opening one entry SHALL show its full record.

#### Scenario: Admin sees the platform audit entries newest first

- **GIVEN** audit entry `e-2` (actor `admin-demo-sub`, action `assignment.create`, target `9c4e8a1b-0000-4000-8000-000000000002`, outcome `success`, correlation id `corr-b-2`, created at `2026-12-04T10:10:00Z`) and audit entry `e-1` (actor `pm-1`, action `request.denied`, target `customer-b`, outcome `denied`, correlation id `corr-a-1`, created at `2026-12-04T10:00:00Z`) exist
- **WHEN** `galaxy-admin` opens `/admin/audit`
- **THEN** the list shows `e-2` before `e-1`, and each entry shows its actor, action, target, outcome, timestamp and correlation id

#### Scenario: Filtering by outcome narrows the list and is passed to the read

- **GIVEN** entries `e-2` (outcome `success`) and `e-1` (outcome `denied`) exist
- **WHEN** `galaxy-admin` selects outcome `denied`
- **THEN** the audit list shows only `e-1`, the audit read carried outcome `denied`, and clearing the filter shows both entries again

#### Scenario: Filtering by actor, action and time window narrows the list

- **GIVEN** entries `e-2` (actor `admin-demo-sub`, action `assignment.create`, created at `2026-12-04T10:10:00Z`) and `e-1` (actor `pm-1`, action `request.denied`, created at `2026-12-04T10:00:00Z`) exist
- **WHEN** `galaxy-admin` enters actor `admin-demo-sub`, action `assignment.create`, and a time window from `2026-12-04T10:05:00Z` to `2026-12-04T10:15:00Z`
- **THEN** the audit read carried those filter values and the list shows only `e-2`

#### Scenario: No matching entry shows the empty state

- **GIVEN** no audit entry has outcome `failed`
- **WHEN** `galaxy-admin` selects outcome `failed`
- **THEN** the screen shows an empty state and no audit entry row

#### Scenario: Opening an entry shows its full record

- **GIVEN** entry `e-2` (actor `admin-demo-sub`, actor kind `user`, action `assignment.create`, target `9c4e8a1b-0000-4000-8000-000000000002`, outcome `success`, correlation id `corr-b-2`, created at `2026-12-04T10:10:00Z`) is listed
- **WHEN** `galaxy-admin` opens `e-2`
- **THEN** the screen shows actor `admin-demo-sub`, actor kind `user`, action `assignment.create`, target `9c4e8a1b-0000-4000-8000-000000000002`, outcome `success`, correlation id `corr-b-2` and the creation time

### Requirement: Audit trail screen shows model-registry audit entries with changed fields

The Audit trail screen SHALL show the model-registry audit entries newest first — actor, action, target type, target name, each changed field with its old and new value, correlation id and timestamp — and MUST NOT display a credential value. A failed read of one audit list SHALL show an error state with its correlation id and retry for that list alone, keeping the other list's entries.

#### Scenario: A registry audit entry shows the changed fields

- **GIVEN** registry audit entry `r-1` (actor `admin-user-sub`, action `binding.rebind`, target type `agentModelBinding`, target name `order-intake`, changed field `profileName` from `reasoning` to `fast`, correlation id `corr-rebind-123`, created at `2026-12-08T10:20:00Z`) exists
- **WHEN** `galaxy-admin` opens `/admin/audit`
- **THEN** the registry audit list shows `r-1` with actor `admin-user-sub`, action `binding.rebind`, target type `agentModelBinding`, target name `order-intake`, the change `profileName` from `reasoning` to `fast`, `corr-rebind-123` and its timestamp

#### Scenario: A profile update entry shows the changed model and no credential value

- **GIVEN** registry audit entry `r-2` (actor `admin-user-sub`, action `profile.update`, target type `modelProfile`, target name `reasoning`, changed field `modelId` from `model-a` to `model-b`, correlation id `corr-2`, created at `2026-12-08T10:30:00Z`) exists
- **WHEN** `galaxy-admin` opens `/admin/audit`
- **THEN** the registry audit list shows the change `modelId` from `model-a` to `model-b`, and no credential value appears in the entry

#### Scenario: A failed registry audit read shows a retryable error and keeps the platform entries

- **GIVEN** platform audit entries `e-2` and `e-1` are listed on `/admin/audit`
- **WHEN** the model-registry audit read fails with status 503 and correlation id `corr-9`
- **THEN** the registry audit list shows an error state displaying `corr-9` and a retry action, the platform audit entries `e-2` and `e-1` remain listed
- **AND WHEN** `galaxy-admin` confirms retry and the read now returns entry `r-1`
- **THEN** the registry audit list shows `r-1`
