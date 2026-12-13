# Demo: add-intake-routing-and-agreement — complexity-first intake, configured live

**~5 minutes.** A CPQ-style submission of a **12-site order with no agreement
reference is rejected at intake** with a TMF-shaped 400 naming the
site-count routing rule that fired — nothing is created, and the CPQ
simulator records the rejection. Product ops then **lowers the barrier live**
(disables the rule — no redeployment) and an **agreement-path order**
submitted with a TMF651 agreement reference is **accepted**: the platform
reads the agreement from the (simulated) agreement system through the
integration hub, validates ordered quantities against the contracted
quantities, and records the agreement reference + validation results on the
order. A second submission ordering **more than the contracted quantity** is
rejected with **both values enumerated** — and finally the viewer switches
the hub registry entry from the simulator to a **live agreement URL with no
deploy**, proving the boundary is configuration.

Everything runs against the deployed dev environment; every step is one
command with its expected result.

## Setup (before the demo)

- Stacks deployed in the change's order (`docs/runbooks/deploy-dev.md`):
  `Galaxy-dev-IntegrationHub`, `Galaxy-dev-ComponentIdentities`,
  `Galaxy-dev-ProductOrdering`, `Galaxy-dev-CpqSimulator`, and the
  agreement-system registry entry registered (idempotent):

  ```bash
  AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/register-agreement-simulator.py
  # → [create|skip] agreement-system … [verify] present in the kind=agreement filter
  ```

- Endpoints + admin token (full snippet:
  [`docs/runbooks/intake-routing-and-agreement.md`](../runbooks/intake-routing-and-agreement.md) §0):

  ```bash
  PO_URL=<Galaxy-dev-ProductOrdering ApiEndpoint output>
  HUB_URL=<Galaxy-dev-IntegrationHub ApiUrl output>
  SIM_URL=<Galaxy-dev-CpqSimulator ApiEndpoint output>
  PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
  SIM_BASE="$SIM_URL/_sim/cpq"
  ADMIN_TOKEN=<galaxy-admin access token>
  ```

- **Seed an active catalog version** the agreement templates can reference
  (the act-4 pattern — a unique family name per run keeps the demo
  re-runnable): create a `productSpecification` with the template's
  characteristics (`bandwidthMbps` integer 10–1000, `ottSecurity` boolean),
  promote it `draft → test → active`, and keep `SPEC_ID` from the response.

- **Align the demo data to the seeded version** (templates and agreements are
  data — re-pointing them is configuration, no redeploy):

  ```bash
  # 1. Seed a demo agreement for SPEC_ID through the control API
  #    (seedable without redeployment; duplicate id → 409):
  curl -s -X POST "$SIM_BASE/agreements" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: agr-demo-$(uuidgen)" \
    -d "{
      \"id\": \"agr-demo\", \"@type\": \"Agreement\",
      \"name\": \"Acme enterprise agreement (demo)\",
      \"agreementType\": \"commercial\", \"status\": \"active\",
      \"agreementPeriod\": {\"startDateTime\": \"2026-01-01T00:00:00Z\",
                           \"endDateTime\": \"2027-06-30T00:00:00Z\"},
      \"engagedParty\": [{\"id\": \"cust-1\", \"name\": \"Acme Enterprises\",
                          \"role\": \"buyer\", \"@type\": \"RelatedParty\",
                          \"@referredType\": \"Organization\"}],
      \"agreementItem\": [{\"id\": \"ai-1\", \"name\": \"OTT Security + DIA\",
        \"productSpecification\": {\"id\": \"$SPEC_ID\", \"version\": \"1\",
                                   \"@type\": \"ProductSpecificationRef\"},
        \"quantity\": 5,
        \"productCharacteristic\": [{\"name\": \"bandwidthMbps\", \"valueType\": \"integer\", \"value\": 1000}],
        \"price\": {\"amount\": 1200.0, \"currency\": \"USD\"}}]
    }"
  # → 201 (agreement names cust-1, contracted quantity 5, term to 2027-06-30)

  # 2. Point the three demo templates at SPEC_ID / agr-demo (DynamoDB —
  #    the templates are data rows in cpq-simulator-state):
  for T in tpl-misrouted-12site tpl-agreement-5site tpl-agreement-overqty; do
    aws dynamodb update-item --table-name cpq-simulator-state \
      --key "{\"pk\": {\"S\": \"TEMPLATE#$T\"}, \"sk\": {\"S\": \"TEMPLATE\"}}" \
      --update-expression 'SET productOrder.productOrderItem[0].product.productSpecification.id = :spec' \
      --expression-attribute-values "{\":spec\": {\"S\": \"$SPEC_ID\"}}" \
      --profile aws-toolkit --region us-east-2 > /dev/null
  done
  for T in tpl-agreement-5site tpl-agreement-overqty; do
    aws dynamodb update-item --table-name cpq-simulator-state \
      --key "{\"pk\": {\"S\": \"TEMPLATE#$T\"}, \"sk\": {\"S\": \"TEMPLATE\"}}" \
      --update-expression 'SET productOrder.agreementReference.id = :agr, productOrder.agreementReference.href = :href' \
      --expression-attribute-values "{\":agr\": {\"S\": \"agr-demo\"}, \":href\": {\"S\": \"/tmf-api/agreementManagement/v5/agreement/agr-demo\"}}" \
      --profile aws-toolkit --region us-east-2 > /dev/null
  done

  # 3. Point the simulator's target at the real product-ordering endpoint
  #    (the fail-safe default is null; configuration only):
  curl -s -X PUT "$SIM_BASE/config" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d "{\"targetUrl\": \"$PO_URL\"}"
  # → 200 (targetUrl set, scenario happy, sync channel)
  ```

Shell shorthand for the steps below:

```bash
submit() { # submit <templateId> → prints the submission record
  curl -s -X POST "$SIM_BASE/submissions" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-$(uuidgen)" \
    -d "{\"templateId\": \"$1\", \"channel\": \"sync\"}"
}
site_rule_id() {
  curl -s "$PO_BASE/intakeRoutingRule?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \
    | jq -r '.[] | select(.name | contains("ten sites")) | .id'
}
```

## Steps and expected results

### 1. Mis-routed 12-site order is rejected at intake (1:00)

```bash
submit tpl-misrouted-12site | jq '{status, responseStatus, attempts, reason: .responseBody.reason, message: .responseBody.message}'
```

**Expected:** the submission is recorded `status: rejected`,
`responseStatus: 400`, `attempts: 1` (a 4xx is never retried), with
`reason: IntakeRoutingRejected` and a message **naming the fired rule** —
*"routing rule 'More than ten sites requires the agreement path' fired
(siteCount 12 > 10) but the order carries no agreementReference"*. **No
order is created** — routing is a pure evaluation that runs before any
catalog or agreement read. Re-submitting with the **same** control
`Idempotency-Key` replays the original rejection.

### 2. Product ops changes the rule live — no redeploy (1:30)

```bash
RULE_ID=$(site_rule_id)
curl -s -X PATCH "$PO_BASE/intakeRoutingRule/$RULE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -d '{"enabled": false}' \
  | jq '{name, enabled}'                      # → enabled: false
ORDER_ID=$(submit tpl-misrouted-12site | jq -r '.orderId')
# → the submission is status: completed, responseStatus: 201
curl -s "$PO_BASE/productOrder/$ORDER_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '{state, intakePath}'
# → state: acknowledged, intakePath: "transactional"
```

**Expected:** the PATCH takes effect for the **next** submission — the same
12-site order is now accepted `201` with `intakePath: "transactional"` (no
rule fires → the default path). Accepted orders keep their recorded path;
rule changes never alter them. Restore the rule set afterwards:

```bash
curl -s -X PATCH "$PO_BASE/intakeRoutingRule/$RULE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -d '{"enabled": true}' > /dev/null
```

*(Re-thresholding instead of disabling — `PATCH {"condition": [{"field":
"siteCount", "op": "gt", "value": 20}]}` — and reordering / override rules
are the same seam; see the runbook §2.)*

### 3. Agreement-path order accepted — reference + validation recorded (1:30)

```bash
submit tpl-agreement-5site | jq '{status, responseStatus, orderId}'
# → status: completed, responseStatus: 201, orderId: <id>
curl -s "$PO_BASE/productOrder/<orderId>" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{state, intakePath, agreementReference, contractedValueValidation}'
```

**Expected:** `201`; the order carries `intakePath: "agreement"`,
`agreementReference.id: "agr-demo"`, and `contractedValueValidation` with
**passing checks recorded** — ordered quantity 3 ≤ contracted 5, requested
completion 2027-06-15 ≤ agreement period end 2027-06-30. The platform read
the agreement through the hub (`getAgreement`, path-param `{id}` ←
`agreementId`, ADR-0018) and verified it exists, is `active`, and names the
order's customer (`cust-1`) as a party. The `ProductOrderCreateEvent`
payload carries the same reference + results — no new event type.

*(Optional, 15 s — show what the platform read, straight from the agreement
surface: read `galaxy/dev/cpq-simulator/api-key` from Secrets Manager, then
`curl -H "X-Api-Key: $KEY" $SIM_URL/tmf-api/agreementManagement/v5/agreement/agr-demo`
→ `200` with the contracted quantity 5. The read surface's `X-Api-Key` auth
is independently enforced from the control API's admin JWT.)*

### 4. Over-quantity rejected — both values enumerated (1:00)

```bash
submit tpl-agreement-overqty | jq '{status, responseStatus, attempts, reason: .responseBody.reason, message: .responseBody.message}'
```

**Expected:** recorded `rejected`, `responseStatus: 400`, `attempts: 1`,
`reason: ContractedValueViolation`, message **enumerating each violation** —
item, **ordered 8**, **contracted 5**. Nothing is stored for the rejected
order (no event is emitted either).

### 5. Repoint the agreement system to a live URL — no deploy (0:30)

```bash
curl -s -X PATCH "$HUB_URL/tmf-api/integrationHubManagement/v5/integrationSystem/agreement-system" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"mode": "live", "baseUrl": "https://example.com"}' \
  | jq '{id, kind, mode, baseUrl}'
# → mode: "live", baseUrl: "https://example.com"
curl -s "$HUB_URL/tmf-api/integrationHubManagement/v5/integrationSystem/agreement-system/versions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.integrationSystemVersion[0] | {version, action, changedFields}'
# → the newest audit version names mode/baseUrl (actor + timestamp included)
```

**Expected:** the registry entry flips `simulator → live` with **one PATCH —
no deploy, no cache**; the new version governs subsequent invokes, and the
immutable version history is the audit trail. (A live credential would swap
the entry's `auth.secretArn` to a secret in the hub-managed namespace —
runbook §3a; the SSRF guard validates the new host at save time and every
call.) Restore for the next run:

```bash
curl -s -X PATCH "$HUB_URL/tmf-api/integrationHubManagement/v5/integrationSystem/agreement-system" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d "{\"mode\": \"simulator\", \"baseUrl\": \"$SIM_URL\"}" > /dev/null
```

## Talking points

- **TMF standards, extended honestly:** TMF622 has no agreement field, so
  the agreement reference is a **declared extension** (`agreementReference`,
  `@schemaLocation`); the agreement itself is read over **TMF651**; rule
  configuration is TMF630-style (closed payloads, paging, merge-patch, the
  TMF `Error` model with new reasons `IntakeRoutingRejected`,
  `AgreementVerificationFailed`, `ContractedValueViolation`,
  `AgreementSystemUnavailable`).
- **Catalog-driven, configuration-first:** the routing rule set is **data**
  (seeded, editable, re-thresholdable, reorderable) — complexity-first
  routing changes with a PATCH, never a deploy. New products need catalog
  data and patterns, not code.
- **First-match-wins with a pure evaluator:** rules are restricted typed
  predicates (no expressions, no code — ADR-0019) evaluated over the payload
  alone, so a mis-routed order is rejected before any read, and a catalog or
  agreement outage cannot affect routing.
- **Sync and async, one handler:** the same idempotent accept module serves
  REST and the queue; a routing rejection is persisted and replayed on the
  same key, while an agreement-system `503` does **not** consume the key —
  a retry creates exactly one order.
- **The live-onboarding promise, again:** the agreement system is an ordinary
  hub registry entry — the CPQ simulator stands in today, and switching to a
  live agreement URL is a `baseUrl` + `mode` PATCH with an audited version
  trail. Simulated-vs-live is a registry field, not an architectural
  commitment.
- **Fail closed everywhere:** malformed agreement payloads, mixed datetime
  awareness, type mismatches and missing agreement items are all
  **violations / 503s — never silent passes**; error messages never leak the
  target's response body.