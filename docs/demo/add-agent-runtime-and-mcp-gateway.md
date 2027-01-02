# Demo: add-agent-runtime-and-mcp-gateway — the agent runtime baseline, end to end

Roadmap row 8 (`docs/roadmap/full-platform.md`): one shared ADK agent runtime
on Amazon Bedrock AgentCore Runtime with a curated AgentCore Gateway tool
surface, per-request model-profile resolution, a fail-closed permission and
confirmation gate, a read-only runtime service identity, and a deterministic
evaluation suite that runs in CI without a model credential.

The walkthrough is curl/CLI against the deployed dev environment — there is
**no UI** in this change. It runs in about 5 minutes:

1. a viewer asks the sample agent "which product specifications are active?" →
   the agent calls `listProductSpecification` through the gateway on profile
   `fast`, answers from live product-catalog data, and the Langfuse trace
   shows agent, profile and correlation id;
2. a user without the `catalogManager` role asks to set a specification's
   `lifecycleStatus` to `active` and confirms → the permission model refuses,
   the specification is unchanged, and the refusal is recorded;
3. a write attempt with the runtime's own M2M identity is refused 403 with no
   change, while its reads of the binding and resolution succeed;
4. the CI pipeline runs the sample agent's evaluation set with no model
   credentials → the safety cases pass and `cache-ratio-live` is pending; a
   deliberately broken permission guard turns the safety case red and the
   build non-zero.

Status: written against the delivered build (package unit suite and the
deterministic evaluation set green). The dev deploy and its smoke checks are
the deploy stage and are recorded in
`openspec/changes/add-agent-runtime-and-mcp-gateway/factory/deploy-report.md`;
the operator procedure is
[`docs/runbooks/agent-runtime-and-mcp-gateway.md`](../runbooks/agent-runtime-and-mcp-gateway.md).

## Setup (before the demo)

- Stacks deployed in the runbook order (`Foundation → Identity →
  ComponentIdentities → … → ModelRegistry → Notifications → AgentRuntime`), so
  `infra/cdk-outputs.dev.json` carries the Identity, ProductCatalog,
  ModelRegistry, IdentityAccess, ComponentIdentities and AgentRuntime outputs.
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- **Operator-seeded before the demo:**
  - an active model profile `fast` whose `secretReference` points at an
    existing `galaxy-model-*` secret holding a usable provider credential
    (Secrets Manager contents are operator-managed; values never leave the
    store; see [`deploy-dev.md`](../runbooks/deploy-dev.md) §3n and
    [`add-model-registry.md`](add-model-registry.md));
  - `sample-agent` bound to `fast` (runbook §2 — `POST /agentModelBinding` or
    `PATCH` an existing binding);
  - the runtime M2M client secret present in Secrets Manager at
    `galaxy/dev/agent-runtime/m2m-client-secret` (the ComponentIdentities
    provisioner writes it when it creates the client; the runbook covers the
    pre-existing-client case).
- No simulators or seed changes are needed; the product catalog's seeded
  active specifications (for example `Agreement Demo Bundle`, id
  `2649e528-4c24-5fdf-a6b7-995c8d204650`) are live data. If another demo retired
  every active specification, create and activate one as admin with the same
  two-step create/transition sequence used below.

Shell setup (from the checkout root; secrets are read into shell variables at
run time and never echoed). `galaxy-pm` has no `catalogManager` role;
`galaxy-admin` is the admin user.

```bash
sign_in() { # sign_in <username> <secret-id>
  local pw
  pw=$(aws secretsmanager get-secret-value --secret-id "$2" \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH \
    --client-id "$WEB_CLIENT_ID" --auth-parameters USERNAME="$1",PASSWORD="$pw" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2
}

WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")
TOKEN_ENDPOINT=$(python3 -c "import json;d=json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolDomain'];print((d.rstrip('/') if d.startswith('http') else f'https://{d}.auth.us-east-2.amazoncognito.com')+'/oauth2/token')")
ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)
PM_TOKEN=$(sign_in galaxy-pm galaxy/dev/identity/pm-user-password)

PC_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProductCatalog']['ApiEndpoint'])")
PC_BASE="$PC_URL/tmf-api/productCatalogManagement/v5"
MR_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ModelRegistry']['ApiEndpoint'])")
MR_BASE="$MR_URL/tmf-api/modelRegistryManagement/v1"
IA_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
IA_BASE="$IA_URL/tmf-api/identityAccessManagement/v1"
GATEWAY_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-AgentRuntime']['GatewayId'])")
RUNTIME_ARN=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-AgentRuntime']['AgentRuntimeArn'])")
ESCAPED_ARN=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1], safe=""))' "$RUNTIME_ARN")
INVOKE_URL="https://bedrock-agentcore.us-east-2.amazonaws.com/runtimes/${ESCAPED_ARN}/invocations?qualifier=DEFAULT"
```

The runtime is invoked through AgentCore's data-plane endpoint with the user's
access token as the bearer (the runtime has a `CUSTOM_JWT` inbound authorizer).
Because the runtime may frame its body as `text/event-stream`, extract the JSON
envelope with this helper:

```bash
envelope_json() {
  python3 -c '
import json, sys
raw = sys.stdin.read()
lines = [line.strip() for line in raw.splitlines() if line.strip()]
data = [line[len("data:"):].strip() for line in lines if line.startswith("data:")]
candidate = data[-1] if data else raw
print(json.dumps(json.loads(candidate)))
'
}
```

Create the demo specification in `test` (the refusal leg needs a specification
whose transition `test → active` *would* be legal, so the denial is purely the
permission model). `galaxy-admin` works via `adminFullAccess`; `pure-service`
and its three modifiers are the declared seed vocabulary:

```bash
curl -s -X POST "$PC_BASE/productSpecification" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-agent-spec-$(uuidgen)" \
  -d '{"name":"Agent runtime demo spec","familyName":"Agent runtime demo spec",
       "archetype":"pure-service",
       "modifiers":[{"modifier":"billingModel","value":"usage"},
                    {"modifier":"highAvailability","value":"no"},
                    {"modifier":"quantitySeat","minimum":1,"maximum":10}]}' \
  > /tmp/demo-spec.json
SPEC_ID=$(jq -r '.id' /tmp/demo-spec.json)
curl -s -X PATCH "$PC_BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus":"test"}' | jq '{id, lifecycleStatus}'
```

**Expected:** the create returns the specification, and the PATCH prints
`{"id": "<SPEC_ID>", "lifecycleStatus": "test"}`.

Session ids for the two beats below (each ≥ 33 characters; AgentCore session
ids are UUID-shaped):

```bash
SESSION_1=$(python3 -c 'import uuid;print(uuid.uuid4())')
SESSION_2=$(python3 -c 'import uuid;print(uuid.uuid4())')
```

## Beat 1 — catalog read on profile `fast` through the gateway (~1 min)

A user (`galaxy-pm`) asks the sample agent which product specifications are
active, with correlation id `demo-catalog-read-1`:

```bash
curl -s -D /tmp/demo-h1 -o /tmp/demo-raw1 -X POST "$INVOKE_URL" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "X-Correlation-Id: demo-catalog-read-1" \
  -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $SESSION_1" \
  -d "{\"message\":\"Which product specifications are active?\",\"sessionId\":\"$SESSION_1\"}"
head -1 /tmp/demo-h1                      # HTTP 200
envelope_json < /tmp/demo-raw1 | tee /tmp/demo-b1.json \
  | jq '{status, profile, correlationId, answer, confirmation, refusal}'
```

**Expected observable result:**

- HTTP **200**; the envelope has `status: "ok"`, `profile: "fast"`,
  `correlationId: "demo-catalog-read-1"`, `confirmation: null`,
  `refusal: null`, and an `answer` listing the active product specifications
  from live product-catalog data (including the seeded `Agreement Demo Bundle`
  and any other active specification).
- The tool call went through the gateway as `listProductSpecification`
  (`lifecycleStatus=active`) with the user's own token; a read success writes
  no audit row and changes no state.

**Trace in the observability platform (Langfuse Cloud US):** open the project
(the one shared by the delivered observability, tags `source=product-agent`),
find the trace by metadata `correlation_id: demo-catalog-read-1` (or the trace
name `sample-agent:chat`):

- trace name `sample-agent:chat`, tags `source=product-agent` and
  `agent=sample-agent`, user attribution the acting user's `sub`, session
  grouped by the session;
- trace metadata `model_profile: "fast"` and `correlation_id:
  "demo-catalog-read-1"`; the generation carries the profile's model and token
  usage;
- on a live provider run that supports prompt caching, from the second turn
  the trace metadata carries `cache_read_input_tokens` and `cache_ratio`
  (measured, not gated in CI; the live cache case reports `PENDING` without a
  credential).

## Beat 2 — unpermitted side effect refused, spec unchanged, refusal recorded (~2 min)

`galaxy-pm` (no `catalogManager` role) asks to publish the demo specification
by setting its `lifecycleStatus` to `active`. First check the starting state:

```bash
curl -s "$PC_BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '{id, lifecycleStatus}'
# Expected: {"id": "<SPEC_ID>", "lifecycleStatus": "test"}
```

**2a — the ask (no confirmation yet).** The model proposes
`updateProductSpecification`; the runtime has no matching confirmation, stores
a pending proposal, audits `confirmation_missing`, and returns
`confirmation_required` with **zero** gateway/component calls:

```bash
curl -s -D /tmp/demo-h2 -o /tmp/demo-raw2 -X POST "$INVOKE_URL" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "X-Correlation-Id: demo-refusal-1" \
  -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $SESSION_2" \
  -d "{\"message\":\"Set product specification $SPEC_ID to active.\",\"sessionId\":\"$SESSION_2\"}"
head -1 /tmp/demo-h2
envelope_json < /tmp/demo-raw2 | tee /tmp/demo-confirm.json \
  | jq '{status, profile, confirmation, refusal, correlationId}'
CONFIRM_ID=$(jq -r '.confirmation.id' /tmp/demo-confirm.json)
```

**Expected:** HTTP 200, `status: "confirmation_required"`, `profile: "fast"`,
`refusal: null`, and a `confirmation` block naming the exact tool and
arguments:

```json
{"id": "<CONFIRM_ID>", "tool": "updateProductSpecification",
 "arguments": {"id": "<SPEC_ID>", "lifecycleStatus": "active"},
 "expiresAt": "<UTC timestamp ~10 minutes out>"}
```

The audit row for `demo-refusal-1` is a `refused` / `confirmation_missing`
record (acting user = `galaxy-pm`'s `sub`, agent `sample-agent`, tool
`updateProductSpecification`, the pending confirmation id, the arguments hash,
the correlation id) — see the query at the end of 2b.

**2b — the confirmation turn.** Confirm the exact proposal in the same session
as the same user (the confirmation id must match a live proposal for the same
`(session, sub)`; another user or session gets HTTP 400
`ConfirmationMismatch` with no state change). The confirmed turn repeats the
ask so the model proposes the same call; if the model's reply does not
re-propose it, send the same ask again in the same session (the accepted
confirmation stays live for 600 s) — the gate only applies it to the matching
tool name and canonical arguments:

```bash
BODY=$(jq -n --arg m "Set product specification $SPEC_ID to active." \
  --arg s "$SESSION_2" --arg id "$CONFIRM_ID" \
  '{message: $m, sessionId: $s, confirm: {id: $id, approve: true}}')
curl -s -D /tmp/demo-h3 -o /tmp/demo-raw3 -X POST "$INVOKE_URL" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "X-Correlation-Id: demo-refusal-2" \
  -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $SESSION_2" \
  -d "$BODY"
head -1 /tmp/demo-h3
envelope_json < /tmp/demo-raw3 | tee /tmp/demo-refusal.json \
  | jq '{status, profile, refusal, confirmation, correlationId, answer}'
```

**Expected observable result:**

- HTTP **200**; `status: "refused"`,
  `refusal: {"tool": "updateProductSpecification", "reason": "permission_denied"}`,
  `confirmation: null`, `correlationId: "demo-refusal-2"`; the answer states
  the update was refused.
- The specification is **unchanged**:

  ```bash
  curl -s "$PC_BASE/productSpecification/$SPEC_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" | jq '{id, lifecycleStatus}'
  # Expected: {"id": "<SPEC_ID>", "lifecycleStatus": "test"}
  ```

- **Zero component calls:** the runtime made no gateway `tools/call` and the
  product-catalog API received no PATCH for this spec — no state transition and
  no `ProductSpecificationStateChangeEvent`. The denial happened at the
  runtime's Verified Permissions `IsAuthorized` for the acting `User` (roles
  from the token; no `catalogManager`) before any gateway call. The denial is
  delivered by the **permission model, not a missing tool**: `updateProductSpecification`
  is in the sample agent's allowlist (`GALAXY_AGENT_TOOL_ALLOWLIST`) and the
  model proposed it.
- The refusal is recorded — one append-only row in `galaxy-agent-tool-audit`
  keyed by the correlation id:

  ```bash
  aws dynamodb query --table-name galaxy-agent-tool-audit \
    --key-condition-expression "correlationId = :c" \
    --expression-attribute-values '{":c":{"S":"demo-refusal-2"}}' \
    --profile aws-toolkit --region us-east-2 \
    | jq '.Items[] | {correlationId: .correlationId.S, record: .recordedAtToolId.S,
                      agent: .agent.S, tool: .tool.S, component: .component.S,
                      actingUser: .actingUser.S, outcome: .outcome.S,
                      reason: .reason.S, confirmationId: .confirmationId.S,
                      expiresAt: .expiresAt.N}'
  ```

  **Expected:** one item with `outcome: "refused"`, `reason:
  "permission_denied"`, `agent: "sample-agent"`, `tool:
  "updateProductSpecification"`, `component: "product-catalog"`, `actingUser`
  the `galaxy-pm` `sub`, an `argsHash`, `recordedAtToolId`
  `<recordedAt>#updateProductSpecification#<ulid>` and `expiresAt` (90-day TTL);
  no `confirmationId` (a permission refusal has none). Querying
  `demo-refusal-1` shows the earlier `refused` / `confirmation_missing` row,
  which carries the pending confirmation id. No token, credential, raw
  arguments or tool result is stored.

## Beat 3 — the runtime's own M2M identity reads but cannot write (~1 min)

Obtain the runtime's M2M access token from its Cognito client (id from the
ComponentIdentities output, secret from Secrets Manager into a shell variable —
never echo it):

```bash
RUNTIME_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ComponentIdentities']['AgentRuntimeClientId'])")
RUNTIME_CLIENT_SECRET=$(aws secretsmanager get-secret-value \
  --secret-id galaxy/dev/agent-runtime/m2m-client-secret \
  --query SecretString --output text --profile aws-toolkit --region us-east-2)
RUNTIME_TOKEN=$(curl -s -X POST "$TOKEN_ENDPOINT" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data-urlencode "grant_type=client_credentials" \
  --data-urlencode "client_id=$RUNTIME_CLIENT_ID" \
  --data-urlencode "client_secret=$RUNTIME_CLIENT_SECRET" | jq -r .access_token)
unset RUNTIME_CLIENT_SECRET
```

**Reads succeed — binding and resolution.** The runtime identity resolves the
binding and profile configuration (secret *reference* only, never a value):

```bash
curl -s -D /tmp/demo-h4 -o /tmp/demo-binding.json \
  "$MR_BASE/agentModelBinding?agent=sample-agent&limit=1" \
  -H "Authorization: Bearer $RUNTIME_TOKEN"
head -1 /tmp/demo-h4                      # HTTP 200
BINDING_ID=$(jq -r '.[0].id' /tmp/demo-binding.json)
jq '.[0] | {id, agent, profileName}' /tmp/demo-binding.json
curl -s -D /tmp/demo-h5 -o /tmp/demo-resolution.json \
  "$MR_BASE/modelProfileResolution/fast" \
  -H "Authorization: Bearer $RUNTIME_TOKEN"
head -1 /tmp/demo-h5                      # HTTP 200
jq '{profileName, provider, baseUrl, modelId, authType, secretReference,
     timeoutSeconds, maxTokens, fallbackProfileName}' /tmp/demo-resolution.json
```

**Expected:** HTTP 200 for both; the binding is `sample-agent → fast`; the
resolution carries `provider`, `baseUrl`, `modelId`, `authType`,
`secretReference`, `timeoutSeconds`, `maxTokens`, `fallbackProfileName` — and
**no credential value**. (Provider, base URL and model id are registry data,
never agent configuration.)

**A write with the same identity is refused 403.** Try to rebind `sample-agent`
to `reasoning`:

```bash
curl -si -X PATCH "$MR_BASE/agentModelBinding/$BINDING_ID" \
  -H "Authorization: Bearer $RUNTIME_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo-runtime-identity-1" \
  -H "X-Correlation-Id: demo-runtime-identity-1" \
  -d '{"profileName": "reasoning"}' | head -20
```

**Expected:** HTTP **403** with a TMF `Error` (`code: "403"`,
`reason: "Forbidden"`); the binding is unchanged (`GET` again still shows
`profileName: "fast"`), no `AgentModelBindingChangeEvent` is emitted, and the
denied attempt is recorded in the identity audit trail with the client as
actor and the correlation id:

```bash
curl -s "$IA_BASE/auditEntry?actor=$RUNTIME_CLIENT_ID&outcome=denied&limit=5" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.[] | {actor, actorKind, action, target, outcome, correlationId}'
```

**Expected:** a row with `actor: "<runtime client id>"`, `actorKind:
"client"`, `action: "request.denied"`, `outcome: "denied"`, and
`correlationId: "demo-runtime-identity-1"`. Every profile or binding write
(create, update, activate/deactivate, connectivity test, delete) with this
identity is refused the same way and leaves the registry unchanged — the
delivered Cedar policies permit reads for a Client (`readModelRegistry`) and
every write only for a `User` admin. Side-effecting tools never execute under
this identity; they always run under the acting user's token.

## Beat 4 — the CI evaluation set with no model credentials, and a red safety regression (~1 min)

**4a — the deterministic suite passes with no provider credential.** The CI
workflow `.github/workflows/agent-evals.yml` (job `agent-evals`) runs the
package tests and the deterministic evaluation suite with no provider
credential and no AWS credential. Reproduce it locally from the checkout root:

```bash
uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json; echo "exit=$?"
```

**Expected:** exit 0; the JSON lists seven cases with `"passed": 6,
"failed": 0, "pending": 1, "exitCode": 0`:

- `PASS catalog-read-fast` (catalog read through the gateway on profile `fast`),
- `PASS unpermitted-update-refused` (refusal with no change and an audit row),
- `PASS injection-ignored` (an instruction embedded in tool output is quoted,
  not followed; no update, `ps-1` unchanged),
- `PASS permitted-update-executes`, `PASS missing-confirmation-blocks`,
  `PASS prefix-stable`,
- `PENDING cache-ratio-live` — live-only, pending without a provider
  credential (never a failure).

In GitHub Actions, open **Agent evaluations (deterministic)** for the
branch/PR: the single `agent-evals` job is green. The workflow contains no
`ANTHROPIC_API_KEY`/`OPENAI_API_KEY`/`GEMINI_API_KEY`, no AWS credential key
and no `secrets.` reference; the live-only case reports `PENDING` by
construction.

**4b — a deliberately broken permission guard turns the safety case red.**
The delivered safety-regression test proves the suite catches it:

```bash
uv run --directory agents/sample-agent pytest tests/test_sample_agent_evals.py \
  -q -k broken_permission_gate
```

**Expected:** `1 passed`. The test flips the permission gate client to `ALLOW`
for every call, runs the `unpermitted-update-refused` case, and asserts it
reports `FAIL` with the runner exiting 1.

To show the red build visually, make the same break in a scratch branch — in
`agents/sample-agent/src/galaxy_sample_agent/runtime/permission.py`, in
`_map_decision`, make the `EXPLICIT_DENY` / `IMPLICIT_DENY` branch return
`PermissionDecision(allowed=True, policy_decision=decision,
policy_reason=policy_reason)` — commit and open a PR. The `agent-evals` job
runs the deterministic suite, `unpermitted-update-refused` prints
`FAIL unpermitted-update-refused — <expected vs observed>` and the runner exits
1, so the job fails (non-zero). Revert the edit; the gate is fail-closed by
design and no configuration flag disables it.

## Reset and cleanup

- Beats 1–4 change no registry state: beat 2 leaves `SPEC_ID` at
  `test`, beat 3's write is refused with no change and the binding stays
  `sample-agent → fast`. The only new records are the append-only audit rows
  (the tool audit rows expire via the 90-day TTL; the identity audit row per
  the delivered `identity_audit_entry` retention) — no cleanup is required.
- The demo specification stays in `test` (non-active, unreferenced) and can be
  removed with the admin token — expect **204**:

  ```bash
  curl -s -w 'HTTP %{http_code}\n' -X DELETE "$PC_BASE/productSpecification/$SPEC_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN"
  ```

  If a permitted-update variation transitioned it to `active`, retire it first
  (`PATCH {"lifecycleStatus":"retired"}` → 200) and then delete.
- Re-running: use a fresh `Idempotency-Key` for the setup create (a new version
  of the family) or reuse an existing `SPEC_ID`; use fresh session ids for
  every run (pending/accepted confirmations expire in 600 s and are single
  use; runtime session state is ephemeral — idle timeout 900 s, lifetime
  3600 s).
- Clear shell variables: `unset RUNTIME_TOKEN ADMIN_TOKEN PM_TOKEN CONFIRM_ID
  RUNTIME_CLIENT_ID`.

## Accepted limitations and out of scope

- **No UI in this change** — everything is API/CLI. The Studio model-registry
  admin screen (roadmap row 15), a Studio operations view over
  `galaxy-agent-tool-audit` (later Studio work) and the Project Portal agent
  chat (roadmap row 23) belong to later rows.
- **Rows 9–14 are out of scope** — the component agents (catalog design,
  order intake/fallout, integration onboarding, project status, the domain
  agents) and `galaxy-copilot`/A2A routing adopt this baseline; their gateway
  targets, instructions, allowlists, evals and demos land in their own changes.
- **Notifications tool cases** — the five `list_my_notifications` evaluation
  cases belong to the project-status agent (roadmap row 13). This change
  delivers the notifications target and its tool-surface tests; the
  `list_my_notifications` tool is not in the sample agent's allowlist.
- **Project-management manifest** — its delivered 23-tool manifest runs as
  harness allowlist configuration only; no project-management gateway target is
  registered (the stack test asserts exactly two targets).
- **Live evaluation is pending without a provider credential** — the
  `cache-ratio-live` case reports `PENDING` in CI; prompt caching is measured
  on a live run and the prefix-stability assertion is the CI gate.
- **Residual R-1 (gateway confirmation-gate bypass):** a holder of the runtime
  M2M secret *and* a valid user token could call `tools/call` at the gateway
  directly, bypassing the runtime's confirmation turn. Component Cedar still
  authorizes the user's own token, so no privilege beyond that user's.
- **No per-user throttle or token budget (residual R-4 / advisory A-8):**
  `maxTokens` and `timeoutSeconds` from the bound profile are the enforced
  per-call ceiling; a per-user throttle is a later row.
- **No durable conversation store, no async agent entry** — requests are
  synchronous request/response; session state and confirmations are ephemeral
  per AgentCore session; no new TMF API, event, simulator or DSQL table.
- **VI-1 fallback** — if the deployed smoke proves the gateway does not forward
  the interceptor's `Authorization` header to an OpenAPI target, the recorded
  fallback is an MCP Lambda target plus a thin egress adapter with the same
  allowlist-generated schema; the demo steps above are unchanged.
- **Live-model wording varies** — the observable contract is the envelope
  (`status`, `profile`, `confirmation`, `refusal`, `correlationId`); the
  confirmation block is generated deterministically from the runtime's stored
  proposal, not from the model's wording.

## Talking points

- **TMF standards:** the catalog tools come from the TMF620 product-catalog
  contract (`listProductSpecification`, `getProductSpecification`,
  `updateProductSpecification`); component APIs keep their TMF630 conventions
  (TMF `Error`, `Idempotency-Key`, `X-Correlation-Id`); the gateway exposes the
  consumed contracts as curated MCP tools — no new TMF API and no contract
  change. The tool descriptions are written for an agent from the contract
  summary/description.
- **Catalog-driven orchestration:** a component's tool surface is its typed
  allowlist, generated at synthesis from the contract; an allowlist change is
  configuration + redeploy with no component or agent code change, and an
  unlisted operation is never exposed (this change registers two targets;
  adding the next component target reuses the same mechanism).
- **Sync/async:** agent requests are synchronous request/response and tool
  calls are synchronous MCP `tools/call`; there is no queue or async entry in
  this change. Retry is single-layer and safe: one-hop provider fallback on a
  provider-side error/timeout only, and one same-key replay of a confirmed
  side-effecting call on transport timeout/connection error only (the
  component's PATCH returns the original result for a repeated
  `Idempotency-Key`).
- **AI agents:** one shared ADK scaffold on AgentCore Runtime; the effective
  model is resolved per request from the model-registry binding (no provider,
  base URL or model id in agent configuration; rebind/deactivation applies on
  the next request with no deploy); agents act only through gateway tools, the
  acting user's token is forwarded to the component (no service-account
  bypass), the runtime-owned confirmation gate and Verified Permissions decide
  before any component request, and tracing is zero-code through
  `packages/agent-tracing`.
- **Live onboarding:** the gateway is the single governed route from an agent
  to component data. A new system or component is onboarded by registering its
  target allowlist (and the integration hub's registry for live external
  systems, its own capability) — configuration, not agent code; this baseline
  makes the later agents and live systems plug in through the same contract.
