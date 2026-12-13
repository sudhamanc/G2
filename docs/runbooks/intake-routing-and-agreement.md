# Runbook: intake routing rules and the agreement system

Operates the two product-ops configuration surfaces delivered by
`add-intake-routing-and-agreement`:

1. **Intake routing rules + contracted-value validation rules**
   (product-ordering) — create / disable / re-threshold / reorder the rule
   set that decides the intake path of a submitted TMF622 order and the
   contracted-value checks an agreement-path order must pass. Changes take
   effect for **subsequent submissions with no redeployment** and never alter
   accepted orders.
2. **The agreement-system registry entry** (integration-hub) — register the
   agreement system (the CPQ simulator stands in) and **repoint it to a live
   URL with no deploy**.

All commands run against the **dev** environment (profile `aws-toolkit`,
region `us-east-2`) with an admin operator token. Rule commands authorize
with the `manageIntakeRules` Cedar action (granted to `catalogManager` +
admin, fail closed); rule **reads** are auth-only.

## 0. Prerequisites

- Stacks deployed in the change's order (`docs/runbooks/deploy-dev.md`):
  `Galaxy-dev-IntegrationHub`, `Galaxy-dev-ComponentIdentities`,
  `Galaxy-dev-ProductOrdering`, `Galaxy-dev-CpqSimulator` — and the
  registration script run once (idempotent):

  ```bash
  AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/register-agreement-simulator.py
  # → [create] agreement-system: registered (HTTP 201)
  # → [verify] agreement-system: present in the kind=agreement filter
  ```

  (`uv run --with boto3` — the script imports boto3 lazily for the
  CloudFormation/Secrets Manager/Cognito steps; a bare `python3` fails
  without it on a machine where boto3 is not installed globally.)

- Endpoints and a token from `infra/cdk-outputs.dev.json`:

  ```bash
  PO_URL=<Galaxy-dev-ProductOrdering ApiEndpoint output>
  HUB_URL=<Galaxy-dev-IntegrationHub ApiUrl output>
  SIM_URL=<Galaxy-dev-CpqSimulator ApiEndpoint output>
  PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
  HUB_BASE="$HUB_URL/tmf-api/integrationHubManagement/v5"

  WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")
  ADMIN_PASSWORD=$(aws secretsmanager get-secret-value \
    --secret-id galaxy/dev/identity/admin-user-password \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  ADMIN_TOKEN=$(aws cognito-idp initiate-auth \
    --auth-flow USER_PASSWORD_AUTH --client-id "$WEB_CLIENT_ID" \
    --auth-parameters USERNAME=galaxy-admin,PASSWORD="$ADMIN_PASSWORD" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2)
  ```

## 1. Read the rule set

The shipped default rule set is seeded and identifiable by `seeded: true`
(five routing rules — custom product, custom SOW, build-required
connectivity, staggered site dates, and **site count** `siteCount gt 10`;
two validation rules — ordered quantity within contracted quantity, requested
completion within the agreement period). Re-seeding never clobbers an edit.

```bash
curl -s "$PO_BASE/intakeRoutingRule?limit=50" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '.[] | {id, name, targetPath, enabled, priority, seeded}'
curl -s "$PO_BASE/contractedValueValidationRule?limit=50" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '.[] | {id, name, comparison, enabled, priority}'
```

The collections return rules in **evaluation order** (`priority` ASC, ties by
`creationDate`) with `X-Total-Count`/`X-Result-Count` headers. Find the
site-count rule's id once:

```bash
SITE_RULE_ID=$(curl -s "$PO_BASE/intakeRoutingRule?limit=50" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.name | contains("ten sites")) | .id')
```

## 2. Routing-rule operations

All rule commands require `Idempotency-Key` on **create** (a duplicate
returns the original result); PATCH is state-idempotent (the key is
optional). Payloads are **closed**: a server-managed key (`id`, `href`,
`seeded`, `conditionVersion`, timestamps) → `400 InvalidInput` naming the
key. Save-time validation rejects an unknown condition field, an `op` outside
`{eq, in, between, gt, gte, lt, lte}`, a value type mismatched to
field/operator, or a `targetPath` outside `{transactional, agreement}` —
`400` naming the field, rule set unchanged.

### 2a. Create a rule

```bash
curl -s -X POST "$PO_BASE/intakeRoutingRule" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: rule-$(uuidgen)" \
  -d '{
    "@type": "IntakeRoutingRule",
    "name": "Priority orders stay transactional",
    "description": "Override: items flagged priority-order bypass the agreement path.",
    "condition": [{"field": "itemCharacteristic.priority-order", "op": "eq", "value": true}],
    "targetPath": "transactional",
    "enabled": true,
    "priority": 0
  }'
# → 201 + Location; seeded: false
```

`priority` is optional (omitted → appended after the current maximum).
Evaluation is **first-match-wins** over the stored order — a rule stored
above the default set (lower `priority`) overrides it.

### 2b. Disable a rule (the removal — there is no delete)

```bash
curl -s -X PATCH "$PO_BASE/intakeRoutingRule/$SITE_RULE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"enabled": false}'
# → 200, enabled: false
```

The next submission no longer matches the rule (default path
`transactional` unless another rule fires). **Re-enable** with the same
PATCH and `{"enabled": true}`. Rollback posture: disabling **all** rules
restores accept-all (the design's rollback path — no deploy-time flag).

### 2c. Re-threshold the site-count rule

```bash
curl -s -X PATCH "$PO_BASE/intakeRoutingRule/$SITE_RULE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"condition": [{"field": "siteCount", "op": "gt", "value": 20}]}'
# → 200; the rule now fires only above 20 sites
```

### 2d. Reorder (first-match-wins precedence)

```bash
curl -s -X PATCH "$PO_BASE/intakeRoutingRule/<id>" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"priority": 0}'
# → 200; the rule is evaluated first among enabled rules
```

### 2e. Validation-rule operations

Same shape on `/contractedValueValidationRule`. Selector pairings (contract
`createContractedValueValidationRule`): `itemQuantity` ↔
`agreementItemQuantity`, `itemCharacteristic` ↔
`agreementItemCharacteristic` (`characteristicName` required on both and
equal), `requestedStartDate` ↔ `agreementPeriodStart`,
`requestedCompletionDate` ↔ `agreementPeriodEnd`; `comparison` ∈
`{lte, gte, eq, between, in}`. Any other pairing → `400`, rule set unchanged.
Example — tighten the quantity check:

```bash
curl -s -X POST "$PO_BASE/contractedValueValidationRule" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: cvr-$(uuidgen)" \
  -d '{
    "@type": "ContractedValueValidationRule",
    "name": "Ordered bandwidth within contracted bandwidth",
    "orderedValue": {"kind": "itemCharacteristic", "characteristicName": "bandwidthMbps"},
    "contractedValue": {"kind": "agreementItemCharacteristic", "characteristicName": "bandwidthMbps"},
    "comparison": "lte",
    "enabled": true
  }'
# → 201; disable/reorder exactly as §2b/§2d
```

### Effective-without-redeploy, verified

```bash
# Submit a 12-site order (no agreement reference) — after §2b/§2c it is
# accepted (intakePath transactional); with the rule at gt 10 it is
# rejected 400 IntakeRoutingRejected naming the site-count rule.
```

The observable check is a submission (see
`docs/demo/add-intake-routing-and-agreement.md`): a mis-routed order is
recorded `rejected` with `reason: IntakeRoutingRejected`; a sync re-submission
with the **same** `Idempotency-Key` replays the original rejection (D11).

## 3. The agreement-system registry entry

The entry `agreement-system` (kind `agreement`, mode `simulator`,
`X-Api-Key` auth, one operation `getAgreement` with
`pathParams: {id: agreementId}`) is registered by
`scripts/register-agreement-simulator.py` (idempotent — re-running is a
no-op; it also mirrors the simulator's API-key secret into the hub-managed
namespace `galaxy/dev/integration-hub/registry/agreement-system/api-key`;
no secret value is ever printed). Verify:

```bash
curl -s "$HUB_BASE/integrationSystem/agreement-system" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '{id, kind, mode, baseUrl}'
curl -s "$HUB_BASE/integrationSystem?kind=agreement&limit=10" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '.integrationSystem[].id'
# → agreement-system
```

### 3a. Repoint to a live agreement system — no deploy

The registry entry is runtime configuration: the new version determines call
behavior on subsequent invokes with **no deploy**. Three patches (one
transaction each, each writing an immutable audit version):

1. **Put the live credential in the hub-managed namespace** (the hub's
   `GetSecretValue` grant is prefix-scoped to
   `galaxy/dev/integration-hub/registry/agreement-system/`):

   ```bash
   aws secretsmanager create-secret \
     --name galaxy/dev/integration-hub/registry/agreement-system/api-key-live \
     --description "Live agreement-system API key" \
     --secret-string "<LIVE_KEY>" \
     --profile aws-toolkit --region us-east-2
   ```

2. **PATCH the entry** — `baseUrl` + `mode` + `auth.secretArn` (closed
   allow-list; `id` is immutable; an inline secret value → `400
   InlineSecretValue`; an ARN outside the hub-managed namespace → `400`):

   ```bash
   curl -s -X PATCH "$HUB_BASE/integrationSystem/agreement-system" \
     -H "Authorization: Bearer $ADMIN_TOKEN" \
     -H "Content-Type: application/merge-patch+json" \
     -d '{
       "mode": "live",
       "baseUrl": "https://example.com",
       "auth": {"type": "api-key", "headerName": "X-Api-Key",
                "secretArn": "arn:aws:secretsmanager:us-east-2:<account>:secret:galaxy/dev/integration-hub/registry/agreement-system/api-key-live-XXXXXX"}
     }'
   # → 200, new version
   ```

   `https://example.com` is the documentation placeholder (the same
   resolvable example host the hub docs use — `docs/demo/add-integration-hub.md`);
   a real repoint uses the live system's public https endpoint. **The host
   must resolve**: the SSRF guard validates the `baseUrl` at save time and
   every call (https only, registered-host pinning, no private/link-local/
   metadata ranges, fresh DNS resolution) — an unresolvable or private host
   is rejected `400 SsrfBlocked` at save time (e.g. *"hostname does not
   resolve"*) and never receives a request. If the live system's Agreement
   dialect differs from TMF651, add a **response mapping** to the
   `getAgreement` operation (registry configuration, no deploy).
3. **Verify** the version history records the switch:

   ```bash
   curl -s "$HUB_BASE/integrationSystem/agreement-system/versions" \
     -H "Authorization: Bearer $ADMIN_TOKEN" \
     | jq '.integrationSystemVersion[0] | {version, action, changedFields, actor}'
   # → the newest version (newest first): the mode/baseUrl/auth switch
   ```

**Rollback:** PATCH `baseUrl` + `mode: simulator` back (and the original
`auth.secretArn`) — the same no-deploy seam in reverse.

### 3b. Agreement state control (simulator)

While the entry points at the simulator, agreement state is admin-controlled
without redeployment:

```bash
# Suspend / re-activate agr-1 (subsequent reads report the new state;
# agreement-path orders referencing a suspended agreement are rejected 400):
curl -s -X PUT "$SIM_URL/_sim/cpq/agreements/agr-1/state" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"status": "suspended"}'
# → 200; re-activate with {"status": "active"}

# Seed an ad-hoc agreement (duplicate id → 409):
curl -s -X POST "$SIM_URL/_sim/cpq/agreements" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: agr-$(uuidgen)" \
  -d '{ "id": "agr-9", "@type": "Agreement", "name": "Test agreement",
        "agreementType": "commercial", "status": "active",
        "agreementPeriod": {"startDateTime": "2026-01-01T00:00:00Z", "endDateTime": "2027-06-30T00:00:00Z"},
        "engagedParty": [{"id": "cust-1", "name": "Acme Enterprises", "role": "buyer",
                          "@type": "RelatedParty", "@referredType": "Organization"}],
        "agreementItem": [{"id": "ai-1",
                           "productSpecification": {"id": "ps-1", "version": "1", "@type": "ProductSpecificationRef"},
                           "quantity": 5}] }'
# → 201
```

Failure injection for testing the platform's clean-failure path:
`PUT /_sim/cpq/config {"agreementReads": {"mode": "fail"}}` (or `"timeout"`,
optional `latencyMs`) — agreement reads then fail, and agreement-path intake
returns `503 AgreementSystemUnavailable` with **nothing stored** (the
idempotency key is not consumed; a retry creates exactly one order). Set
`{"agreementReads": {"mode": "ok"}}` to restore.

## 4. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `400 IntakeRoutingRejected` on a submission the business considers simple | A matching rule requires the agreement path | §1 find the fired rule (named in the message); §2b disable or §2c re-threshold it — no deploy |
| `400 AgreementVerificationFailed` | Unknown / suspended agreement, or the order's customer is not an `engagedParty` | Inspect the agreement on the read surface (`GET $SIM_URL/tmf-api/agreementManagement/v5/agreement/<id>` with the `X-Api-Key` from `galaxy/dev/cpq-simulator/api-key`); fix the agreement (§3b) or the order |
| `400 ContractedValueViolation` | An ordered value violates a validation rule (message enumerates item, ordered, contracted) | Amend the order, or §2e adjust/disable the validation rule |
| `503 AgreementSystemUnavailable` on every agreement-path order | Agreement system unreachable/timeout/5xx, `agreementReads` injection still on, malformed agreement payload, or a registry fault (unknown-system, ssrf-blocked, `missing-path-param`) | §3b check `agreementReads.mode`; §3 verify the entry + `getAgreement` operation; hub logs carry the target's HTTP status distinctly |
| `400 InvalidInput` on a rule create/PATCH naming a field | Save-time validation (unknown field, bad operator, type mismatch, bad targetPath/pairing/comparison, server-managed key) | The message names the offending key; correct the payload — the rule set is unchanged |
| `403` on a rule command | Caller lacks `manageIntakeRules` (fail-closed Cedar) | Use a `catalogManager` or admin principal |
| Registry PATCH rejected `400` | Closed allow-list (unknown key), inline secret value, an ARN outside the hub-managed namespace, or an unresolvable/private `baseUrl` (`SsrfBlocked` — the save-time SSRF guard resolves the host) | Patch only `{name, description, mode, baseUrl, auth, callback, timeouts, retry, rateLimit, operations, health, queue}`; secrets by ARN reference only; the `baseUrl` must be a public, resolvable https host |
| Repoint had no effect | Checked a cached/stale entry | The new version governs subsequent invokes immediately (no cache on the registry read); re-read the entry and its versions |