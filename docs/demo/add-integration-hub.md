# Demo: add-integration-hub — live onboarding with no deploy, scripted

**Change 7 of the order-walking-skeleton roadmap**
(`docs/roadmap/order-walking-skeleton.md`). The integration hub is Galaxy's
single edge to every external system. This demo registers a fulfillment
system through the hub's API — endpoint, auth with a **secret reference**,
two operations with their mappings — uploads its OpenAPI description, accepts
**proposed** mappings, runs a test call, routes a plan-item-style invoke to
the registered target, watches the target's **signed callback** correlate and
complete the wait (a replay is acked without side effects, an unsigned one is
rejected), and finally **flips the entry from `simulator` to `live` and
re-points its base URL — the next call goes to the new endpoint with no
deployment**. That last PATCH is the showcase's headline promise, proven end
to end.

The demo is a curl walkthrough against the deployed dev environment (~5–6
minutes). Every step below is one command with its expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3j):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`, …,
  `Galaxy-dev-IntegrationHub` and `Galaxy-dev-IntegrationHubStub`.
  `infra/cdk-outputs.dev.json` then carries `ApiUrl` (IntegrationHub),
  `ApiEndpoint` / `CallbackSecretArn` / `StubSystemId` (IntegrationHubStub)
  and `UserPoolDomain` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`),
  plus `curl`, `jq`, `openssl`, `uuidgen`.
- Two access tokens: `ADMIN_TOKEN` (the `galaxy-admin` user — the `admin`
  role carries the blanket Cedar permit on all four hub actions) and
  `PM_TOKEN` (the `galaxy-pm` user, for the 403 leg).
- The registered system **is** the test-scoped stub target: its registry id
  must be `integration-hub-stub` so the hub's callback verification finds the
  stub's callback secret in the hub-managed namespace
  (`galaxy/dev/integration-hub/registry/integration-hub-stub/callback-hmac`,
  created by the stub stack). The stub stands in for the change-8 Cosmos/OSO
  simulators and is retired when they land.
- **Create the demo auth secret** (the hub-managed namespace; a dummy value —
  the stub ignores the header it produces; on a re-run, reuse the existing
  secret):

  ```bash
  HUB_URL=<IntegrationHub ApiUrl output>
  STUB_URL=<IntegrationHubStub ApiEndpoint output>
  CALLBACK_SECRET_ARN=<IntegrationHubStub CallbackSecretArn output>
  MGMT="$HUB_URL/tmf-api/integrationHubManagement/v5"

  aws secretsmanager create-secret \
    --name galaxy/dev/integration-hub/registry/integration-hub-stub/api-key \
    --secret-string demo-api-key-value \
    --profile aws-toolkit --region us-east-2   # ignore "already exists" on re-runs
  ```

  **Expected:** the secret exists at
  `arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy/dev/integration-hub/registry/integration-hub-stub/api-key`
  (note the ARN — the registration references it).

> **Prerequisite for step 6 (the seam invoke leg):** the hub's `hub_caller`
> registry is CDK-seeded with inventory-sync (http mode) — deployed by task
> 10.1 **after** the factory merges `change/add-inventory-sync` (D16). Until
> that seed lands, steps 1–5 and 7–8 run in full (the test call exercises the
> identical invoke pipeline with the engineer's principal) and step 6 is
> skipped.

## Steps and expected results

### 1. Guard rails — no token 401, wrong role 403 (0:30)

```bash
curl -si "$MGMT/integrationSystem" | head -1                          # no token
curl -si -H "Authorization: Bearer $PM_TOKEN" \
  "$MGMT/integrationSystem" | head -1                                 # galaxy-pm
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body — there are no
anonymous endpoints; then `403` `Forbidden`. Talking point: **reads are
Cedar-gated too** (F-01) — the registry exposes internal system topology
(endpoints, auth config, secret ARNs, operation paths), so
`viewIntegrationSystem` is granted to integrationEngineer + admin only, never
to `customerProjectManager`.

### 2. Proposed mappings — the agent's write path (0:45)

Create the two mappings for the activation operation **as `proposed`** —
exactly how the future integration-onboarding agent writes them (its only
write path; a human activates):

```bash
curl -si -X POST "$MGMT/mapping" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{
    "id": "demo-activate-req", "systemId": "integration-hub-stub",
    "direction": "request", "status": "proposed",
    "description": "Proposed from the uploaded OpenAPI",
    "expression": "{\"serviceType\": productType, \"site\": siteId, \"requestedDate\": expectedDate}"
  }' | head -3

curl -si -X POST "$MGMT/mapping" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{
    "id": "demo-activate-resp", "systemId": "integration-hub-stub",
    "direction": "response", "status": "proposed",
    "expression": "{\"activationId\": activationId, \"state\": state}"
  }' | head -3
```

**Expected:** `201` + `Location` for each, `status: "proposed"`,
`version: 1`. Talking point: expressions are **compile-validated at save**
(an unparseable expression → `400 InvalidMappingExpression`, nothing stored);
proposed mappings are **not used by calls** until a human activates them.

### 3. Register the system — endpoint, secret reference, two operations (1:00)

```bash
curl -si -X POST "$MGMT/integrationSystem" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d "{
    \"id\": \"integration-hub-stub\", \"name\": \"Stub Fulfillment (demo)\",
    \"kind\": \"fulfillment\", \"mode\": \"simulator\", \"baseUrl\": \"$STUB_URL\",
    \"auth\": {\"type\": \"api-key\", \"headerName\": \"X-Api-Key\",
               \"secretArn\": \"arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy/dev/integration-hub/registry/integration-hub-stub/api-key\"},
    \"callback\": {\"mode\": \"webhook\", \"verification\": \"hmac-sha256\",
                   \"secretArn\": \"$CALLBACK_SECRET_ARN\"},
    \"timeouts\": {\"connectMs\": 3000, \"readMs\": 15000},
    \"retry\": {\"maxAttempts\": 5, \"initialInterval\": \"PT2S\", \"backoffCoefficient\": 2.0, \"maxInterval\": \"PT5M\"},
    \"rateLimit\": {\"requestsPerSecond\": 10, \"burst\": 20},
    \"operations\": [
      {\"name\": \"activateService\", \"method\": \"POST\", \"path\": \"/services/activations\",
       \"completion\": \"callback\", \"requestMapping\": \"demo-activate-req\",
       \"responseMapping\": \"demo-activate-resp\", \"externalRefPath\": \"\$.activationId\"},
      {\"name\": \"checkHealth\", \"method\": \"GET\", \"path\": \"/health\", \"completion\": \"sync\"}
    ],
    \"health\": {\"path\": \"/health\", \"intervalMinutes\": 5}
  }" | head -3
```

**Expected:** `201` + `Location`; the stored entry shows **ARNs only — no
secret value anywhere**. Confirm the read-back:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$MGMT/integrationSystem/integration-hub-stub" | jq '{mode, baseUrl, auth: .auth.type, version, healthStatus}'
```

**Expected:** `mode: "simulator"`, the stub URL, `auth.type: "api-key"`,
`version: 1`, `healthStatus: "unknown"`. Two guard-rail extras if time
allows:

```bash
# Inline secret value → 400 InlineSecretValue (nothing stored):
curl -si -X POST "$MGMT/integrationSystem" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"id": "demo-bad", "name": "x", "kind": "fulfillment", "mode": "simulator",
       "baseUrl": "https://example.com",
       "auth": {"type": "api-key", "headerName": "X-Api-Key", "secret": "raw-value"},
       "callback": {"mode": "webhook", "verification": "hmac-sha256"},
       "timeouts": {"connectMs": 3000, "readMs": 15000},
       "retry": {"maxAttempts": 5, "initialInterval": "PT2S", "backoffCoefficient": 2.0, "maxInterval": "PT5M"},
       "rateLimit": {"requestsPerSecond": 10, "burst": 20},
       "operations": [], "health": {"path": "/health", "intervalMinutes": 5}}' | head -1

# A secret ARN outside the hub-managed namespace → 400:
# (same body, secretArn pointing at galaxy/dev/other/... → 400 InvalidInput)
```

Talking point: the `baseUrl` passed **save-time SSRF validation** (https
only, resolved addresses must be public — no network request beyond the
resolution check); the auth secret is fetched from Secrets Manager **inside
the call** and never logged. (The proposal's OAuth2 shape —
`oauth2-client-credentials` with `tokenUrl` + secret reference — is fully
supported but needs a token endpoint; the stub target has none, so the demo
uses `api-key` against it. The change-8 simulators exercise OAuth2.)

### 4. Upload the system's OpenAPI description (0:30)

```bash
curl -si -X POST "$MGMT/openApiDescription" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{
    "systemId": "integration-hub-stub", "format": "yaml",
    "content": "openapi: 3.1.0\ninfo:\n  title: Stub Fulfillment API\n  version: 1.0.0\npaths:\n  /services/activations:\n    post:\n      summary: Activate a service\n      responses:\n        \"202\":\n          description: Accepted\n  /health:\n    get:\n      summary: Health\n      responses:\n        \"200\":\n          description: UP\n"
  }' | head -3
```

**Expected:** `201` with the upload metadata (`version: 1`, `checksum`,
`sizeBytes`) — the document is stored in the hub's encrypted S3 bucket
(retrievable via `GET …/{id}/content`, served with an explicit content type +
`nosniff`, never `text/html`). Guard-rail extra: content that is not a
parsable OpenAPI 3.x document → `400 InvalidOpenApiDescription` (oversize
>1 MiB and alias-bomb YAML are rejected before parsing — F-05). Talking
point: this upload is what the future onboarding **agent** reads to propose
mappings — the proposal endpoint is the same `POST /mapping` used in step 2.

### 5. Test call — proposed mappings are not used; activate; call again (1:15)

The test call runs the **identical invoke pipeline** (SSRF guard, rate limit,
mappings, forwarded idempotency key) with the engineer's principal:

```bash
# 5a. Before activation — the referenced mappings are only `proposed`:
curl -s -X POST "$MGMT/testCall" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"systemId": "integration-hub-stub", "operation": "activateService",
       "payload": {"productType": "ott-security", "siteId": "site-1", "expectedDate": "2026-12-20"}}' | jq .
```

**Expected:** `200 {status: "failed", error: {retryable: false, code:
"mapping-not-active", …}}` — proposed mappings are **not** used by calls.

```bash
# 5b. Activate both mappings (the human acceptance step):
curl -si -X POST "$MGMT/mapping/demo-activate-req/activate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" | head -1
curl -si -X POST "$MGMT/mapping/demo-activate-resp/activate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" | head -1

# 5c. The same test call again — activation takes effect on the NEXT call, no deploy:
curl -s -X POST "$MGMT/testCall" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"systemId": "integration-hub-stub", "operation": "activateService",
       "payload": {"productType": "ott-security", "siteId": "site-1", "expectedDate": "2026-12-20"}}' | jq .

# 5d. The sync operation — a health-style call through the same pipeline:
curl -s -X POST "$MGMT/testCall" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"systemId": "integration-hub-stub", "operation": "checkHealth", "payload": {}}' | jq .
```

**Expected:** 5b → `200` for each activation. 5c → `200 {status:
"accepted", externalRef: "act-…"}` — the target accepted the activation (the
request mapping transformed the payload; the stub dedupes on the forwarded
`Idempotency-Key`). 5d → `200 {status: "completed", data: {status: "UP"}}`.
Idempotency leg: **resubmit 5d with the same `Idempotency-Key`** → the
original result, the target is **not** called a second time. Talking point:
every test call is audited (actor, systemId, operation, outcome — structured
log + `HubTestCall` metric, F-08).

### 6. Plan-item-style invoke through the seam (0:45) *(requires the `hub_caller` seed — see the prerequisite)*

The seam is how orchestration plan items (change 6) and inventory-sync call
external systems: an M2M bearer, gated by the `hub_caller` registry. Get
inventory-sync's client-credentials token (client id from the
ComponentIdentities registry; secret read at run time, never printed):

```bash
TOKEN_ENDPOINT="https://<UserPoolDomain output>/oauth2/token"
CLIENT_ID=<inventory-sync M2M client id>
CLIENT_SECRET=$(aws secretsmanager get-secret-value \
  --secret-id galaxy/dev/inventory-sync/m2m-client-secret \
  --query SecretString --output text --profile aws-toolkit --region us-east-2)
M2M_TOKEN=$(curl -s -X POST "$TOKEN_ENDPOINT" \
  -d "grant_type=client_credentials&client_id=$CLIENT_ID&client_secret=$CLIENT_SECRET" | jq -r .access_token)

# Invoke — accepted, with the external ref:
curl -s -X POST "$HUB_URL/invoke" \
  -H "Authorization: Bearer $M2M_TOKEN" -H "Content-Type: application/json" \
  -d '{
    "systemId": "integration-hub-stub", "operation": "activateService",
    "payload": {"productType": "ott-security", "siteId": "site-2", "expectedDate": "2026-12-21"},
    "idempotencyKey": "demo-item-42-a1", "correlationId": "corr-demo-1"
  }' | jq .
```

**Expected:** `200 {status: "accepted", externalRef: "act-…"}` — note the
`200` for a business outcome (the seam never surfaces a permanent failure as
an HTTP error). The stub's **signed callback** arrives at
`POST /callbacks/integration-hub-stub` moments later and completes the wait.
Confirm through the poll path (the caller's reconciliation):

```bash
curl -s -X POST "$HUB_URL/poll" \
  -H "Authorization: Bearer $M2M_TOKEN" -H "Content-Type: application/json" \
  -d '{"systemId": "integration-hub-stub", "operation": "activateService",
       "externalRef": "<externalRef from the invoke>", "correlationId": "corr-demo-1"}' | jq .
```

**Expected:** `200 {status: "confirmed", data: {activationId, state:
"completed"}, confirmedAt}` — read **from the completion store, no target
call**. Talking point: the http-mode caller (inventory-sync) also receives
the completion as a **signed POST** to its registered callback URL (fast
path + a delivery sweeper that retries undelivered completions with bounded
backoff); a durable caller (change 6) passes `callbackId` and gets its
Durable Functions wait completed instead.

### 7. Callback guard rails — replay, unsigned, stale, unknown ref (1:00)

The receiver authenticates systems by HMAC — never user tokens. The operator
signs a callback with the registry callback secret (read into a shell
variable, never printed) for the external ref from step 6:

```bash
EXT_REF=<externalRef from step 6>
BODY="{\"activationId\": \"$EXT_REF\", \"state\": \"completed\"}"
SECRET=$(aws secretsmanager get-secret-value --secret-id "$CALLBACK_SECRET_ARN" \
  --query SecretString --output text --profile aws-toolkit --region us-east-2)
TS=$(date +%s)
SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -hex | awk '{print $2}')

# 7a. Replay — the SAME signed callback again:
curl -si -X POST "$HUB_URL/callbacks/integration-hub-stub" \
  -H "Content-Type: application/json" -H "X-Galaxy-Timestamp: $TS" \
  -H "X-Galaxy-Signature: $SIG" -d "$BODY" | head -1
curl -s -X POST "$HUB_URL/callbacks/integration-hub-stub" \
  -H "Content-Type: application/json" -H "X-Galaxy-Timestamp: $TS" \
  -H "X-Galaxy-Signature: $SIG" -d "$BODY" | jq .

# 7b. Unsigned:
curl -si -X POST "$HUB_URL/callbacks/integration-hub-stub" \
  -H "Content-Type: application/json" -d "$BODY" | head -1

# 7c. Stale timestamp (older than the 5-minute replay window):
curl -si -X POST "$HUB_URL/callbacks/integration-hub-stub" \
  -H "Content-Type: application/json" -H "X-Galaxy-Timestamp: $((TS - 600))" \
  -H "X-Galaxy-Signature: $(printf '%s.%s' "$((TS - 600))" "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -hex | awk '{print $2}')" \
  -d "$BODY" | head -1

# 7d. Unknown external ref (no correlation row):
curl -si -X POST "$HUB_URL/callbacks/integration-hub-stub" \
  -H "Content-Type: application/json" -H "X-Galaxy-Timestamp: $(date +%s)" \
  -H "X-Galaxy-Signature: $(printf '%s.%s' "$(date +%s)" '{"activationId": "act-unknown-1", "state": "completed"}' | openssl dgst -sha256 -hmac "$SECRET" -hex | awk '{print $2}')" \
  -d '{"activationId": "act-unknown-1", "state": "completed"}' | head -1
```

**Expected:** 7a → `200 {result: "duplicate"}` — the first delivery (the
stub's own signed callback in step 6) already completed the wait; the replay
is acked **without side effects** (exactly-once). 7b → `401
InvalidSignature`, nothing resolved. 7c → `401` (stale timestamp). 7d →
`202 {result: "stored-for-audit"}` — an unknown/late ref is stored for audit
(a late correlation registration would complete it immediately). Talking
point: the signature is HMAC-SHA256 over `"<timestamp>.<raw body>"`,
constant-time compared; the wait was completed by the **stub's own signed
callback** — the hub verified it against the registry secret, correlated by
`systemId#externalRef` and routed the completion exactly once.

### 8. The demo moment — simulator → live, no deploy (1:00)

```bash
# 8a. Flip the mode:
curl -si -X PATCH "$MGMT/integrationSystem/integration-hub-stub" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"mode": "live"}' | head -1

# 8b. Re-point the base URL (the CPQ simulator's endpoint stands in for the
#     live vendor URL — a deployed Galaxy resource; the hub's next call goes
#     THERE, not to the stub):
CPQ_URL=<CpqSimulator ApiEndpoint output from cdk-outputs.dev.json>
curl -si -X PATCH "$MGMT/integrationSystem/integration-hub-stub" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d "{\"mode\": \"live\", \"baseUrl\": \"$CPQ_URL\"}" | head -1

# 8c. The next call goes to the NEW endpoint — no deploy, no cache:
curl -s -X POST "$MGMT/testCall" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"systemId": "integration-hub-stub", "operation": "checkHealth", "payload": {}}' | jq .

# 8d. The audit trail — every change, with actor and changed fields:
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$MGMT/integrationSystem/integration-hub-stub/versions" | jq '[.versions[] | {version, action, changedFields}]'
```

**Expected:** 8a/8b → `200` (new versions; the new `baseUrl` is SSRF-validated
at save). 8c → `200 {status: "failed", error: {retryable: false, code:
"target-4xx", …}}` — the call went to the **new host** (the CPQ simulator has
no `/health` route → 404), proving the registry is re-read on **every** call
(no invoke-path cache): the entry is now `live` and pointed at the new
endpoint with **no deployment**. 8d → three version rows: `created` (v1), the
`mode` change (v2), the `baseUrl` change (v3) — each with the actor and the
changed fields. Talking point: this is the live-onboarding promise — a real
vendor's URL replaces the simulator with one audited PATCH; switching back is
equally trivial.

## Talking points

- **TMF standards:** the management API follows TMF630 conventions
  (`id`/`href`/`@type`, paging with totals headers, `fields=`, merge-patch on
  a closed allow-list, TMF `Error` bodies, `Idempotency-Key` on commands);
  TMF640/TMF652 apply **southbound** only where a registered system exposes
  them — such systems are called through the same generic transports with
  mappings; there is no TMF-specific connector. One contract
  (`contracts/openapi/integration-hub.yaml`), Schemathesis-verified, kept
  strictly conformant so it doubles as the future MCP tool surface.
- **Configuration, not code:** endpoint, auth (secret **reference** only),
  operations, mappings, timeouts, retry policy, rate limit and health check
  are all registry data; the four transports are selected by data
  (`rest-sync`, `rest-callback`, `rest-poll`, `queue`) — a new system needs
  **no code**, and the simulator→live switch is one PATCH.
- **Sync + async on every edge:** the same registry entry serves a sync test
  call, an async callback-completed invoke and the poll reconciliation path;
  every business outcome is a `200` envelope with a classified,
  retryable/non-retryable error — durable steps own the retries.
- **Exactly-once callbacks:** HMAC-verified (5-minute replay window),
  correlated by `systemId#externalRef`, completed once (duplicates acked,
  unknown/late refs stored for audit), completions routed to http-mode
  callers as signed POSTs (fast path + delivery sweeper) or to durable
  callers as Durable Functions wait completions.
- **Security:** SSRF pinning transport on every outbound call (https only,
  registered hosts, blocked ranges rejected **before** any network request,
  re-checked per DNS resolution), fail-closed Cedar on management reads
  **and** commands, secrets only in Secrets Manager (two namespaces, ARN
  references only, inline values rejected), API Gateway throttling on the
  unauthenticated callback receiver.
- **AI agents (forward):** the contract is the future integration-onboarding
  agent's MCP tool surface; uploaded OpenAPI descriptions and tool outputs
  are untrusted content; the agent's only write path is
  `POST /mapping {status: proposed}` — human-activated.

## Cleanup (after the demo)

```bash
# Remove the demo registry entry (soft delete; the version history stays):
curl -si -X DELETE "$MGMT/integrationSystem/integration-hub-stub" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | head -1

# Remove the demo auth secret (the stub stack's callback secret is
# CFN-managed and goes with its stack):
aws secretsmanager delete-secret \
  --secret-id galaxy/dev/integration-hub/registry/integration-hub-stub/api-key \
  --force-delete-without-recovery --profile aws-toolkit --region us-east-2
```

The demo is re-runnable after cleanup (the entry id is reused; the stub's
activation counter continues — ids differ per run). Full environment
teardown: `docs/runbooks/deploy-dev.md` §5 (integration-hub teardown).

---

*Status note: the steps above match the delivered API behaviour as specified
by `contracts/openapi/integration-hub.yaml` and the design (LLD §1–§9); the
local suites (contract, security, integration vs the stub target) pass — see
`factory/test-report.md`. **The dry-run against dev happens in deploy task
10.2** (the stacks deploy in the deploy stage, group 10 — not yet run at the
time of writing); 10.2 records the smoke results in
`factory/deploy-report.md`. Step 6 additionally requires the `hub_caller`
seed (task 10.1, after the `change/add-inventory-sync` merge — D16).*
