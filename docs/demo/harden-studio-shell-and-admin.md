# Demo: harden-studio-shell-and-admin — the grouped Studio shell, the admin screens and the Act 5 profile swap

**Change `harden-studio-shell-and-admin`** (roadmap row 15). Galaxy Studio's
primary navigation is grouped into an **Operations** area and an **Admin** area,
and three new admin screens read and write the delivered `identity-access` and
`model-registry` APIs: **Role definitions** (`/admin/roles`), **Model registry**
(`/admin/model-registry`) and **Audit trail** (`/admin/audit`). A platform
administrator (`galaxy-admin`) sees all nine entries, creates a role, swaps the
`order-intake` agent's model profile from `reasoning` to `fast` with no
deployment, runs a connectivity test and sees the rebind recorded in the Audit
trail with its old and new profile. A non-admin caller signing in beside them
sees only Reference data and Users and groups and is refused at the three admin
addresses with zero admin API requests.

~5 minutes of beats, plus the setup below done once beforehand. Every beat names
the exact screen step or request and the expected observable result. Runbook:
[`docs/runbooks/studio-shell-and-admin.md`](../runbooks/studio-shell-and-admin.md).
Design: [`openspec/changes/harden-studio-shell-and-admin/design.md`](../../openspec/changes/harden-studio-shell-and-admin/design.md).
Spec delta: [`specs/studio/spec.md`](../../openspec/changes/harden-studio-shell-and-admin/specs/studio/spec.md).
Threat model: [`factory/threat-model.md`](../../openspec/changes/harden-studio-shell-and-admin/factory/threat-model.md).
Studio README: [`apps/studio/README.md`](../../apps/studio/README.md).

## Setup (before the demo)

- **Release status.** The app change, the additive dev seed and the deferred
  hosting lines release only through the deploy-stage operator gate
  (`node scripts/release.mjs apply --target=dev`; its record is
  [`factory/deploy-report.md`](../../openspec/changes/harden-studio-shell-and-admin/factory/deploy-report.md)).
  Until the release that carries the deferred hosting lines is deployed, the
  hosted Studio does not forward `/tmf-api/modelRegistryManagement/*`, so the
  Model registry screen (and the Audit trail's registry list) are shown from a
  **locally run Studio through the dev proxy** — the beats below use that
  locally run Studio. After that release, the hosted Studio shows the same
  screens same-origin.
- **Shell setup** (from the repository root; passwords are read from Secrets
  Manager at run time into variables and never echoed — secret names only):

  ```bash
  ID_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
  ID_BASE="$ID_URL/tmf-api/identityAccessManagement/v1"
  MR_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ModelRegistry']['ApiEndpoint'])")
  MR_BASE="$MR_URL/tmf-api/modelRegistryManagement/v1"
  STUDIO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-WebHosting']['StudioUrl'])")
  WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")

  sign_in() { # sign_in <username> <secret-id>
    local pw
    pw=$(aws secretsmanager get-secret-value --secret-id "$2" \
      --query SecretString --output text --profile aws-toolkit --region us-east-2)
    aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH \
      --client-id "$WEB_CLIENT_ID" \
      --auth-parameters USERNAME="$1",PASSWORD="$pw" \
      --query AuthenticationResult.AccessToken --output text \
      --profile aws-toolkit --region us-east-2
  }

  ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)
  PM_TOKEN=$(sign_in galaxy-pm galaxy/dev/identity/pm-user-password)
  ```

- **Precondition 1 — the `admin` role record is a seeded system role.** It is
  created by the additive dev-seed task (the `Galaxy-dev-Identity` seed custom
  resource) with `is_system = true` and description
  `Platform administrator — sees all customers and all admin APIs.`. It is
  **never created from the Role definitions screen**: the delivered `POST /role`
  cannot set `is_system` (the column defaults to `false`), so a screen-created
  `admin` row would be non-system, its name editable, and renaming it renames
  the backing `admin` Cognito group and locks out every administrator. The same
  caution applies to platform/Cedar role names (`programManager`,
  `internalReadOnly`, `integrationEngineer`). Verify:

  ```bash
  curl -s "$ID_BASE/role?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
    | jq -r '.[] | select(.name == "admin") | "\(.name) isSystem=\(.isSystem) description=\(.description)"'
  ```

  **Expected:** `admin isSystem=true description=Platform administrator — sees
  all customers and all admin APIs.`. If the row is missing or not a system
  role, the seed has not re-run — never create `admin` from the screen; see the
  runbook section 3.
- **Precondition 2 — profiles `reasoning` / `fast` and the `order-intake`
  binding exist.** The model-registry stack has no seed resource, so create them
  before the swap — through the Model registry screen (`New profile`, then
  `Bind agent`) or with the API (one `Idempotency-Key` per command):

  ```bash
  # Create `fast` first (the fallback target), then `reasoning` with fallback fast:
  curl -s -X POST "$MR_BASE/modelProfile" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" -H "X-Correlation-Id: $(uuidgen)" -d '{
      "name": "fast", "provider": "anthropic", "baseUrl": "https://api.anthropic.com",
      "modelId": "claude-3-5-haiku-20241022", "authType": "apiKey",
      "secretReference": "galaxy-model-anthropic-fast", "timeoutSeconds": 30, "maxTokens": 2048
    }'
  curl -s -X POST "$MR_BASE/modelProfile" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" -H "X-Correlation-Id: $(uuidgen)" -d '{
      "name": "reasoning", "provider": "openai", "baseUrl": "https://api.openai.com/v1",
      "modelId": "gpt-4o", "authType": "apiKey",
      "secretReference": "galaxy-model-openai-primary", "timeoutSeconds": 60, "maxTokens": 4096,
      "fallbackProfileName": "fast"
    }'
  curl -s -X POST "$MR_BASE/agentModelBinding" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" -H "X-Correlation-Id: $(uuidgen)" \
    -d '{"agent":"order-intake","profileName":"reasoning"}'
  ```

  **Expected:** two `201` created profiles with `state: "active"` and one `201`
  binding `order-intake` → `reasoning` (a re-run returns the original result —
  `Idempotency-Key`). Secret references are `galaxy-model-` references only —
  never credential values; Studio shows and accepts references only. If a
  connectivity test is shown with a real provider endpoint and a demo secret,
  expect `unhealthy` with a fixed platform reason (for example
  `authenticationFailed` for a placeholder secret); any healthy demo secret and
  reachable endpoint gives `healthy`. The seed model-registry pet demo's dummy
  secrets (`galaxy-model-*`, names only) are described in
  [`add-model-registry.md`](add-model-registry.md) › Setup.
- **Precondition 3 — locally run Studio through the dev proxy.** From the
  repository root (dev values come from the outputs file; values are
  placeholders here):

  ```bash
  VITE_COGNITO_DOMAIN=https://<cognito-hosted-ui-domain> \
  VITE_COGNITO_CLIENT_ID=$WEB_CLIENT_ID \
  VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ \
  VITE_IDENTITY_ACCESS_API_BASE_URL=$ID_URL \
  VITE_MODEL_REGISTRY_API_BASE_URL=/ \
  GALAXY_MODEL_REGISTRY_PROXY_TARGET=$MR_URL \
  npm run dev -w apps/studio
  ```

  The dev server binds loopback at `127.0.0.1:5174`; open `http://localhost:5174/`
  (the delivered Studio local convention). The proxy target guard
  accepts only `https://` hosts under `execute-api.us-east-2.amazonaws.com` —
  always the dev API endpoint from the outputs file; an invalid value stops the
  dev server.
- **Precondition 4 — access changes take effect with a new access token.**
  Granting or removing the `admin` role (Users and groups → the user's Roles
  picker, which also writes the Cognito group membership) shows up only on the
  caller's next access token: **sign in again** (and reload) to see it.
- **Browser.** Use two separate browser profiles (one for `galaxy-admin`, one
  for the non-admin caller) so each sign-in flow starts clean. Tokens stay in
  memory — nothing is written to `localStorage`/`sessionStorage`.
- All `curl` and `jq` commands below are operator commands against the deployed
  dev environment.

## Beat 1 — The administrator signs in: the grouped shell and the Admin area (0:45)

**Demo-story beat:** *an administrator signs in to Galaxy Studio and sees the
Admin area with Role definitions, Model registry and Audit trail beside Users
and groups and the Operations entries.*

1. Open `http://localhost:5174/` in the admin browser profile and sign in as
   `galaxy-admin`. The index redirects to `/operations/reference-data`.
2. Look at the primary navigation: an **Operations** group
   (`nav-operations`, label `nav-area-operations` = `Operations`) with
   Reference data, Orders, Umbrella orders, Fallout and Dead letter; an **Admin**
   group (`nav-admin`, label `nav-area-admin` = `Admin`) with Users and groups,
   Role definitions, Model registry and Audit trail.
3. Open each admin address directly: `/admin/roles`, `/admin/model-registry`,
   `/admin/audit`.

**Expected:**

- All nine entries are visible to `galaxy-admin`, with the four Admin entries in
  the Admin group. Each direct address loads its screen from its own URL
  (`role-definitions-screen`, `model-registry-screen`, `audit-trail-screen`),
  showing `route-loading` (skeleton, `aria-label="Loading screen"`) while the
  lazy chunk downloads and then the first read.
- Role definitions lists the seeded roles, with `admin` and
  `customerProjectManager` marked `System role` and `admin`'s description as
  `Platform administrator — sees all customers and all admin APIs.`.
- Model registry lists the two active profiles with all their columns (Base
  URL as text, the secret reference text only, State badge) and the binding
  `order-intake` → `reasoning`.
- Audit trail lists platform audit entries newest first and the model-registry
  registry entries (the setup's two profile creates are there with
  `secretReference` **references**, never a value).

## Beat 2 — The non-admin caller beside them (0:45)

**Demo-story beat:** *a catalog manager signing in beside them sees only
Reference data and Users and groups and is refused at the three addresses with
zero admin API requests.*

In the second browser profile sign in as `galaxy-pm` (group
`customerProjectManager`: it carries no `admin`, `orderOperations` or
`eventOperator` claim, so its navigation footprint is exactly a catalog
manager's — the browser/component suites use the `catalogManager` fixture
`cat-1` for the same walk).

1. Look at the navigation: only **Reference data** and **Users and groups**. No
   Role definitions, Model registry, Audit trail, Orders, Umbrella orders,
   Fallout or Dead letter link.
2. Open `/admin/roles`, `/admin/model-registry` and `/admin/audit` directly, with
   the browser network panel open.
3. From the CLI, call the API directly as the non-admin:

   ```bash
   curl -si "$ID_BASE/role?limit=50" -H "Authorization: Bearer $PM_TOKEN" \
     | sed -n '1p;/^x-correlation-id:/Ip'
   ```

**Expected:**

- Each admin address renders the delivered `AccessRefused` (`access-refused`)
  with the message `This screen requires one of these roles: admin.` and no
  role row, profile, binding or audit entry.
- The network panel shows **zero** requests to `/role`, `/modelProfile`,
  `/agentModelBinding`, `/auditEntry` or `/registryAuditEntry` — the gated child
  never mounts.
- The direct API call returns `HTTP/2 403` with a TMF `Error` (`reason`
  `Forbidden`, no data, no count headers) and an echoed `X-Correlation-Id`:
  Cedar in Verified Permissions decides every request and fails closed — the UI
  gate is only an affordance.

## Beat 3 — Create a role from the Role definitions screen (0:45)

**Demo-story beat:** *the administrator creates a role from the Role definitions
screen.*

1. As `galaxy-admin`, open `/admin/roles` and click **New role**
   (`role-definitions-new-role`). The dialog `role-form-dialog` is titled "New
   role".
2. Type `billingClerk` in **Role name** (`role-form-name`) and
   `Can read billing-bridge records.` in **Description**
   (`role-form-description`).
3. Click **Create role** (`role-form-save`).
4. Optionally open the edit dialog for `admin` (`role-edit-<admin-id>`).

**Expected:**

- One `POST /role` request with an `Idempotency-Key` and `X-Correlation-Id`
  returns `201`; the dialog closes and the `onSettled` invalidation re-reads
  `GET /role?limit=200`: `billingClerk` appears with its description and
  `Not a system role`. Re-opening the screen (or reloading) still shows it.
- In the `admin` edit dialog (titled `Edit role — admin`), the name is shown
  read-only as `role-form-name-readonly` under the label `Role name (system role
  — not editable)` with **no input control**; the description is editable.
  Pressing Escape or Cancel closes it with no request and returns focus to the
  Edit button (`useDialogFocusReturn`). Leave `admin` unchanged.
- Clicking **Create role** with a blank name shows `Role name is required.` on
  the name field (`aria-invalid`, focus on the input) and sends no request.
- CLI confirmation:

  ```bash
  curl -s "$ID_BASE/role?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
    | jq -r '.[] | "\(.name) isSystem=\(.isSystem)"'
  ```

  **Expected:** includes `billingClerk isSystem=false` and
  `admin isSystem=true`.

## Beat 4 — The Act 5 swap: rebind `order-intake` to `fast` with no deploy (1:00)

**Demo-story beat:** *the administrator swaps the `order-intake` agent's model
profile from `reasoning` to `fast` in the Model registry screen — one request
with an `Idempotency-Key`, the bindings list shows `order-intake` → `fast`, no
deployment.*

1. On `/admin/model-registry`, find the `order-intake` row in the **Agent model
   bindings** table (`agent-binding-row-<binding-id>`) and click **Rebind**
   (`agent-binding-rebind-<binding-id>`).
2. In the dialog `agent-binding-form-dialog`, **Agent** is read-only
   (`agent-binding-form-agent-readonly` = `order-intake`). The **Profile**
   select (`agent-binding-form-profile`) lists only the **active** profiles plus
   the placeholder `Select an active profile` — choose `fast`.
3. Click **Save binding** (`agent-binding-form-save`).

**Expected:**

- Exactly one `PATCH /agentModelBinding/<binding-id>` request: body
  `{"profileName":"fast"}`, `Content-Type: application/merge-patch+json`, an
  `Idempotency-Key` and `X-Correlation-Id`; response `200` with
  `profileName: "fast"`.
- The dialog closes and the bindings list re-reads `GET /agentModelBinding`:
  `order-intake` now shows `fast`. Reloading `/admin/model-registry` shows the
  same. **No deployment occurred.**
- A dismissed dialog (Cancel or Escape) would send nothing and leave the binding
  on `reasoning`.
- The binding read and the profile resolution the agent runtime performs:

  ```bash
  curl -s "$MR_BASE/agentModelBinding?agent=order-intake&limit=10" \
    -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.[] | "\(.agent) -> \(.profileName)"'
  curl -s "$MR_BASE/modelProfileResolution/fast" \
    -H "Authorization: Bearer $ADMIN_TOKEN" | jq '{name, provider, modelId, secretReference}'
  ```

  **Expected:** `order-intake -> fast`; the resolution returns `name: "fast"`
  with the `fast` profile's provider, model identifier and secret **reference**
  (never a credential value) — the configuration the next agent run resolves,
  with no deploy.

## Beat 5 — Connectivity test (0:30)

**Demo-story beat:** *the administrator runs a connectivity test for a profile
and sees `healthy` (no key, no credential value).*

1. On `/admin/model-registry`, in the `fast` row click **Test**
   (`model-profile-test-<fast-id>`).

**Expected:**

- One `POST /modelProfile/<fast-id>/test` request with **no `Idempotency-Key`
  header and no body** (the read-only probe). While it runs the Test button for
  that profile is disabled.
- The connectivity result region (`model-registry-connectivity`,
  `aria-live="polite"`) shows the tested profile `fast`, a status badge
  `healthy` or `unhealthy` with the platform's `reason` (for example
  `authenticationFailed` for a demo secret), and the test time (`testedAt`
  verbatim). No credential value appears anywhere; the profiles list is
  unchanged (the probe changes no stored configuration).
- CLI equivalent: `curl -s -X POST "$MR_BASE/modelProfile/<fast-id>/test" -H
  "Authorization: Bearer $ADMIN_TOKEN"` returns `200` with `status`, `testedAt`
  and `profile` — no `Idempotency-Key` needed.

## Beat 6 — Audit trail: the rebind recorded with old → new (0:45)

**Demo-story beat:** *the administrator opens the Audit trail and sees the
rebind recorded with `profileName` old → new.*

1. As `galaxy-admin`, open `/admin/audit` (`audit-trail-screen`). Look at the
   **model-registry audit** section (`audit-trail-registry`).
2. Optionally filter the platform section (`audit-trail-platform`): choose
   **Outcome** `success` (`audit-filter-outcome`) and click **Apply**
   (`audit-filters-apply`); then **Clear** (`audit-filters-clear`).
3. Optionally click **Inspect** (`audit-inspect-<entry-id>`) on a platform
   entry.

**Expected:**

- The registry audit list (newest first) shows the rebind row
  (`registry-audit-row-<id>`) with action `binding.rebind`, target type
  `agentModelBinding`, target name `order-intake`, the changed field
  `profileName: reasoning → fast` (`registry-audit-change-<rowId>-<index>`), the
  actor, correlation id and timestamp. No credential value appears.
- Typing in the filters issues no read; **Apply** sends `GET /auditEntry` with
  the chosen filter values (empty fields omitted; the `datetime-local` window
  converted to UTC ISO 8601); **Clear** resets the filters so the next read
  carries no filter params. The two lists fail and retry independently.
- **Inspect** issues `GET /auditEntry/<id>` and opens `audit-detail-dialog` with
  the full record as text; Escape closes it and returns focus to the Inspect
  button.
- CLI confirmation:

  ```bash
  curl -s "$MR_BASE/registryAuditEntry?limit=200" -H "Authorization: Bearer $ADMIN_TOKEN" \
    | jq -r '.[] | select(.action == "binding.rebind") | "\(.actor) \(.action) \(.targetName): \(.changedFields[] | "\(.field) \(.oldValue) -> \(.newValue)") \(.correlationId)"'
  ```

  **Expected:** one line naming the admin's `sub`, `binding.rebind`,
  `order-intake`, `profileName reasoning -> fast` and the correlation id of the
  rebind request.

## Beat 7 — The delivered screens keep working (0:30)

**Demo-story beat:** *the order-operations, dead-letter, reference-data and
Users and groups screens the viewer saw before keep working exactly as
delivered.*

Open `/operations/reference-data`, `/operations/orders`,
`/operations/dead-letter` and `/admin/users-and-groups` as `galaxy-admin`.

**Expected:** each opens from its own address and behaves as delivered — the
reference-data registry loads, the Orders screen lists the plan projection,
the dead-letter view shows its list (or its delivered "not configured" notice
when no event-hub proxy target is set), and Users and groups loads through its
unchanged server-side authority probe. Their route guards, role sets and copy
are unchanged (only the navigation grouping around them is new).

## Reset (after the demo)

1. **Restore the rebind to `reasoning`.** On `/admin/model-registry` click
   **Rebind** on `order-intake`, choose `reasoning`, **Save binding**; or from
   the CLI:

   ```bash
   BINDING_ID=$(curl -s "$MR_BASE/agentModelBinding?agent=order-intake&limit=10" \
     -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.[0].id')
   curl -s -X PATCH "$MR_BASE/agentModelBinding/$BINDING_ID" \
     -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/merge-patch+json" \
     -H "Idempotency-Key: $(uuidgen)" -d '{"profileName":"reasoning"}' \
     | jq '{agent, profileName}'
   ```

   **Expected:** `order-intake` → `reasoning` in the bindings list (one request
   with an `Idempotency-Key`). The registry audit keeps both rows — the audit
   trails are append-only by convention.
2. **The created role `billingClerk`.** Leave it in place (this change offers no
   role delete and no role state); it is shown as `Not a system role`. Do not
   touch the seeded `admin` and `customerProjectManager` rows.
3. **No seed data deleted.** Nothing was created or deleted for users, groups,
   customers or the seeded roles; the profiles `reasoning` and `fast` and the
   `order-intake` binding remain as demo data for the next run (keep them for
   the precondition). No reset to `localStorage`/`sessionStorage` is needed —
   tokens and the query cache live in memory only, and signing out clears the
   cache.

## Accepted limitations

- **Non-admin model-registry reads (TM-3 / R1, owner `solution-architect`).**
  The delivered `readModelRegistry` Cedar permit allows any authenticated caller
  to read profiles and bindings directly from the API; this change narrows only
  the Studio UI. No credential value is exposed (secret references only), and a
  later policy decision is out of scope.
- **Token lag (R2, owner `solution-architect`).** Granting or removing the
  `admin` Cognito group takes effect only on the caller's next access token
  (sign in again); Cedar stays the fail-closed enforcement in the interim.
- **Dev-proxy host guard (R3, owner `technical-designer`).** The guard accepts
  any `execute-api.us-east-2.amazonaws.com` subdomain — always point
  `GALAXY_MODEL_REGISTRY_PROXY_TARGET` at the dev model-registry endpoint.
- **No live updates on admin screens.** The screens read on open and after
  their own accepted commands; a change made by another admin appears on the
  next open or reload. Studio subscribes to no live channel for admin data.
- **Profile deletion and binding removal are not offered** on the screen (the
  delivered API supports both; kept out of this change).
- **Role assignment stays in Users and groups.** The Role definitions screen
  manages role records only; it does not assign roles to users.
- **The deferred hosting task owns the hosted swap verification.** Until the
  release carrying its lines is deployed, the model-registry beats run against
  the locally run Studio through the dev proxy; after it, verify the hosted
  Studio at its CloudFront address (same-origin `/admin/model-registry`, the
  rebind in the Audit trail, no deploy) per the runbook section 6.
- **A connectivity result is not a liveness guarantee.** It names the tested
  profile and test time, is read-only and changes no stored configuration.
- **Other accepted residuals** — direct API calls bypass CloudFront/WAF (R5),
  and platform/Cedar role names without a seeded `identity_role` row are
  exposed to the same rename class (R6, owner `solution-architect` follow-up):
  never create or rename `programManager`, `internalReadOnly` or
  `integrationEngineer` from the screen.

## Talking points

- **TMF standards:** the screens consume the delivered contracts unchanged —
  TMF672 `role` and `auditEntry` from `identity-access` (list, create, item,
  merge-patch, filtered newest-first audit read, audit detail) and the
  `model-registry` resources `modelProfile`, `agentModelBinding`,
  `registryAuditEntry` in TMF630 style (`id`/`href`/`@type`, `limit` with
  `X-Total-Count`, `application/merge-patch+json` PATCH, the TMF `Error` schema).
  Every command carries an `Idempotency-Key` minted once per submission and
  re-used on retry (a duplicate returns the original result and applies the
  change once); the read-only connectivity test sends no key. Server `reason`,
  `message` and correlation id are rendered verbatim; nothing is hard-coded.
- **Catalog-driven orchestration and BYO model:** an agent references a
  **profile name** (`order-intake` → `reasoning`), never a provider or model id;
  the Model registry screen edits the profile configuration and the binding as
  data, so the swap from `reasoning` to `fast` takes effect on the next
  resolution with no code change and no deployment. Profiles hold a **secret
  reference** only (an ARN or a name under `galaxy-model-`); the credential
  stays in Secrets Manager and is fetched only by the runtime that calls the
  model.
- **Sync and async:** Studio's admin commands are synchronous REST over the
  same-origin CloudFront path (and the guarded dev proxy locally) — no CORS.
  The model-registry component writes change + audit row + outbox row in one
  transaction and publishes `ModelProfileStateChangeEvent` /
  `AgentModelBindingChangeEvent` after commit through the event hub (the
  outbox sweeper recovers unpublished rows). Studio emits no events and
  subscribes to none for the admin screens.
- **Security by construction:** the UI gate (`cognito:groups` claim, zero
  requests on a miss) is an affordance; Verified Permissions Cedar decides every
  request and fails closed (403 deny, 503 outage). A 403 renders access refused
  with the reason and correlation id and clears cached admin data; signing out
  clears the whole in-memory query cache (`SessionCacheReset`). The `admin` role
  is a seeded system role whose name the screen shows read-only (never created
  from the screen), the secret-reference field is a plain text input with no
  credential-value field anywhere, and every server string is rendered as text.
- **Accessibility:** keyboard-operable dialogs and confirmations, focus
  returns to the trigger on close (`useDialogFocusReturn` + local
  `ConfirmDialog`), `role="alert"` refusals, `aria-live="polite"` connectivity
  results, status never conveyed by colour alone — axe runs on every state and
  open dialog (WCAG 2.2 AA).
- **Live onboarding is untouched:** no connector, mapping, simulator, MCP tool,
  agent, model profile default or AWS resource changes; idle cost stays ≈ $0.
