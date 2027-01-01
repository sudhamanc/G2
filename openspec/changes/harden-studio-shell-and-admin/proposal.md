# Proposal

## Why

Galaxy Studio carries the operations screens, the reference-data registry, the dead-letter view and the Users and groups screen (delivered by `add-user-groups`), but no admin screens for role definitions, model profiles and bindings, or the audit trail, and its navigation does not yet separate admin-only screens from the screens every signed-in user may open. The showcase's Act 5 promises that an admin swaps the model profile behind an agent in the model registry with no deploy: the `model-registry` API and its generated client exist, yet nothing in Studio reaches them. This is roadmap row 15 (`harden-studio-shell-and-admin`), the prerequisite for the remaining Studio feature areas (rows 16–19).

## What Changes

- **Hardened Studio shell navigation.** The primary navigation is grouped into an Operations area and an Admin area, and every screen opens directly from its own address. The Admin area carries Users and groups (delivered; shown to every signed-in caller because its authority is resolved on the screen), Role definitions, Model registry and Audit trail. Role definitions, Model registry and Audit trail entries appear only to callers holding the platform admin role; Orders, Umbrella orders and Fallout stay with order-operations or admin callers and Dead letter with event-operator or admin callers.
- **Admin-screen access.** The Role definitions, Model registry and Audit trail screens are usable only by platform admins. Any other authenticated caller sees an access-refused message naming the required role and no role, profile, binding or audit data, and the screen issues no request for it. A platform 403 renders as access refused with the reason and correlation id, and an access change takes effect once the caller holds a new access token.
- **Role definitions screen.** Lists every role with its name, description and system flag; creates a role; updates a role's description and a non-system role's name. A system role's name is not editable. Saved changes persist and reappear on re-opening; refusals and failures render with the reason and correlation id and leave the list unchanged.
- **Model registry screen.** Lists model profiles (name, provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens, fallback, state) and agent-to-profile bindings; creates and edits profiles; activates and deactivates a profile after a keyboard-operable confirmation; runs a connectivity test and shows `healthy`, or `unhealthy` with the platform's reason; binds an unbound agent and rebinds an agent to another profile chosen from the active profiles (the swap, effective with no deploy). It shows the secret reference only — no credential value is displayed and the screen offers no field for entering one.
- **Audit trail screen.** Lists platform audit entries newest first (actor, action, target, outcome, timestamp, correlation id), filters them by actor, action, outcome and creation-time window, and inspects one entry; also shows the model-registry audit entries with each changed field's old and new value.
- **Idempotent admin commands.** Every admin command carries an `Idempotency-Key` created once per submission or confirmation and re-used when the same submission is retried; a repeated submission returns the original result and applies the change once. The connectivity test is a read-only probe and sends no key.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `studio`: ADDED requirements only — shell navigation grouped by area and gated by role; admin-only screens with refusal rendering and loading/empty/failure states; idempotent admin commands; the Role definitions, Model registry and Audit trail screens. The planned-baseline "Administration of users, roles, assignments and models" and "Role-based access across Studio" requirements remain the target for the full admin area and are extended by this delta, not replaced.

## Impact

- **Components:** `studio` (Galaxy Studio app — navigation, routes and new admin screens). Consumed unchanged: `identity-access` (TMF672 `role` and `auditEntry` resources), `model-registry` (`modelProfile`, `agentModelBinding`, the connectivity test, activate/deactivate and `registryAuditEntry`), and the orchestration, product-catalog, service-catalog and event-hub clients already wired in the app. `packages/ui-kit` and `packages/api-clients` are used without change; new components live in `apps/studio`.
- **TMF APIs:** read and write use of the **TMF672**-shaped `role` and `auditEntry` resources of `identity-access`, and of the `model-registry` profile, binding, connectivity-test, activation and registry-audit operations. No resource, field, operation, error code or event changes.
- **Contracts:** none changed. Consumed unchanged: `contracts/openapi/identity-access.yaml` and `contracts/openapi/model-registry.yaml`.
- **Events:** Studio emits none. Profile and binding changes submitted from the Model registry screen publish the delivered model-registry events through the component's outbox: `ModelProfileStateChangeEvent` and `AgentModelBindingChangeEvent`.
- **Data tables:** none new or changed.
- **UIs:** `apps/studio` — grouped navigation, the `/admin/roles`, `/admin/model-registry` and `/admin/audit` routes and screens beside the delivered `/admin/users-and-groups`, and a model-registry API address read the same way as the other Studio API addresses (build environment, overridden by runtime config, empty meaning same-origin; a local dev proxy path for `/tmf-api/modelRegistryManagement`).
- **Agents/MCP tools:** none. **Simulators:** none.
- **AGENTS.md mapping:** §2.1 `studio` component (Galaxy Studio) and its consumers `identity-access` and `model-registry`; §2.6 Galaxy Studio UI; §8.1 TMF630 collection conventions consumed unchanged through the delivered contracts; §8.2 `Idempotency-Key` on every admin command; §8.7 component tests plus the listed contract, integration, security and end-to-end suites. **Personas:** the platform admin uses the Role definitions, Model registry and Audit trail screens and the delivered Users and groups screen; catalog managers, service designers, integration engineers, order operations and event operators see only the entries their roles grant.
- **Deployment / infrastructure:** the hosted Studio does not yet forward `/tmf-api/modelRegistryManagement/*`. The few lines that add that forwarding and the hosted Studio's model-registry address (the web hosting stack and `infra/bin/galaxy.ts`) are planned as this change's last infrastructure task; those files are held by other in-flight features until they merge, so the exact files are requested from the supervisor at plan time. No new AWS resource and no always-on cost. Until that task releases, the hosted Studio cannot reach the model-registry API and the model-registry screen is shown from a locally run Studio through the dev proxy.
- **Tests:** Studio component tests beside the screens (`apps/studio/src/test`); `tests/e2e/studio-shell-and-admin.spec.ts`; `tests/contract/test_studio_shell_and_admin.py`; `tests/integration/test_studio_shell_and_admin.py`; `tests/security/test_studio_shell_and_admin.py`.
- **Docs:** `docs/demo/harden-studio-shell-and-admin.md`, `docs/runbooks/studio-shell-and-admin.md`. Release notes are supplied in the handoff for the release-notes owner; `CHANGELOG.md` is held by another change.

### Out of scope

- The Users and groups screen and user, group and customer-assignment management — delivered by `add-user-groups` and unchanged here, only reached from the hardened Admin navigation.
- Deleting model profiles and removing agent-to-profile bindings (the delivered API supports both; no screen control in this change).
- Creating, deactivating or deleting user accounts, password management, and assigning or removing roles on users (delivered by `add-user-groups`).
- Catalog, decomposition and pattern designers, integration wizard, order-operations cockpit, order audit trail and galaxy-copilot chat (roadmap rows 16–19).
- Live updates for admin screens (no live channel subscription; screens read on open and after changes), and the Studio AppSync live channels.
- Any change to contracts, events, data models, services, simulators, agents or shared packages (`packages/ui-kit`, `packages/api-clients`, `package.json`, lockfiles).
- `CHANGELOG.md` and `docs/architecture/**`.

### Assumptions

- **Role definitions are records only.** The Role definitions screen manages `role` records (name, description, system flag): list, create, update. Assigning or removing roles on users stays with the delivered Users and groups screen.
- **UI gate by the platform admin role, API as enforcement.** Like the delivered order-operations and dead-letter screens, the navigation entries and route guard follow the session's `admin` role, while the API's policy decision remains the enforcement (403 fails closed). The role claim refreshes only with a new access token, so an access change takes effect when the caller signs in again. The Users and groups screen keeps its delivered server-side authority probe, because group-admin authority is data, not a token claim.
- **The whole Model registry screen is admin-gated in Studio**, although the API allows authenticated profile reads, because the roadmap demo states non-admins cannot see admin screens.
- **Secret references only.** Profile forms accept a secret reference (an ARN or name) and offer no credential-value field; no credential value is ever displayed. The platform accepts only a reference under its model-secret prefix `galaxy-model-` — a secret ARN or a secret name whose name starts with `galaxy-model-` (for example `galaxy-model-openai-primary`); any other value, including a credential value submitted in place of a reference, is refused with a validation error the screen renders.
- **Profile deletion and binding removal are not offered** in this change (the delivered API supports both; kept out).
- **Addresses and configuration follow the delivered Studio pattern.** The model-registry address is read like the other API addresses (build environment, overridden by runtime config, empty meaning same-origin), with a local dev proxy path for `/tmf-api/modelRegistryManagement` so a locally run Studio reaches the dev model-registry API without a CORS change (ADR-0048).
- **No new dependency.** The generated model-registry client and the shared components already exist; no `package.json` or lockfile change is expected (rows 16+ hold them).
- **Hosting constraint.** The hosted Studio's forwarding of `/tmf-api/modelRegistryManagement/*` and its model-registry address are this change's last infrastructure task, once `infra/lib/web-hosting-stack.ts` and `infra/bin/galaxy.ts` are free of other features' writes; the exact files are requested from the supervisor at plan time. Until then the hosted Studio reaches no model-registry data, and the demo and runbook state that the model-registry screen is shown from a locally run Studio.
- **Errors follow the delivered Studio pattern.** A 403 renders as access refused with the platform reason and correlation id and clears the screen's data; a 409 or 400 refusal renders the reason, message and correlation id in a refusal banner and refreshes the affected list; a 503 read failure renders an error state with the correlation id and a retry; a network failure shows an error with no correlation id.
- **Route addresses** are fixed for this change beside the delivered `/admin/users-and-groups`: `/admin/roles`, `/admin/model-registry` and `/admin/audit`, as the navigation entries and scenarios use them.

### Demo story

An administrator signs in to Galaxy Studio and sees the Admin area in the navigation; a catalog manager signing in beside them sees no admin-only entries and is refused when opening an admin address directly. The administrator creates a role from the Role definitions screen, swaps the `order-intake` agent's model profile from `reasoning` to `fast` in the Model registry screen with no deployment, checks a profile's connectivity, and opens the Audit trail to see the rebind recorded with its old and new profile. The order-operations, dead-letter, reference-data and Users and groups screens the viewer saw before keep working exactly as delivered.
