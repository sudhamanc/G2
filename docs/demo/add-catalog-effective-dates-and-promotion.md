# Demo: add-catalog-effective-dates-and-promotion — governed catalog configuration

**The governance story:** a catalog manager authors a product specification
version in `dev` with a future `validFrom` — walking it to `active` early is
**refused with a TMF 409 naming the date**. They raise a promotion request
`dev → test`; **the requester cannot approve their own request** (409), a
non-admin cannot approve at all (403), but a second platform admin can — and
the configuration lands **`active` in `test`** while a registered listener
receives the `PromotionStateChangeEvent`. Promoted to `prod`, the manager
discovers a **wrong characteristic default** and rolls the promotion back —
the previous version is `active` again **in one call**. Finally the auditor
queries the **read-only audit trail** and sees, field by field, who promoted
what, when, and the prior values. An order started before a version's
`validTo` passed still validates against the exact version content it started
with — retirement never alters content.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

> **Status note (docs stage):** this script is written against the delivered
> contracts and API behaviour (contract + unit + concurrency + event suites
> green — `factory/test-report.md`, 82/82 scenarios). It is exercised at the
> **deploy stage** (task 12.2's smoke runs the same matrix); the listener
> leg (step 4) and the second-admin setup are **deploy-gated** — they need
> the deployed EventHub listener and the Cognito pool respectively.

## Setup (before the demo)

- Stacks deployed (`docs/runbooks/deploy-dev.md`): `Galaxy-dev-ProductCatalog`
  carries migrations `0011`–`0029` (environment/effective-date columns, the
  promotion and audit tables) and the expiry-sweep schedule; **no new stack,
  API or secret**.
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Tokens (the pattern from `docs/runbooks/deploy-dev.md`):
  - `ADMIN_TOKEN` — the `galaxy-admin` user (platform admin; also the demo's
    requester — admins may raise promotions via the `adminFullAccess`
    blanket);
  - `ADMIN2_TOKEN` — a **second platform admin**. The pool seeds only
    `galaxy-admin` and `galaxy-pm`, so create one once (deploy-gated):

    ```bash
    POOL=$(aws cloudformation describe-stacks --stack-name Galaxy-dev-Identity \
      --query 'Stacks[0].Outputs[?OutputKey==`UserPoolId`].OutputValue' \
      --output text --profile aws-toolkit --region us-east-2)
    aws cognito-idp admin-create-user --user-pool-id "$POOL" \
      --username galaxy-admin2 --user-attributes Name=email,Value=galaxy-admin2@example.com \
      --message-action SUPPRESS --profile aws-toolkit --region us-east-2
    aws cognito-idp admin-add-user-to-group --user-pool-id "$POOL" \
      --username galaxy-admin2 --group-name admin --profile aws-toolkit --region us-east-2
    # set a generated password (never written to disk) and obtain ADMIN2_TOKEN
    # with the same token pattern used for ADMIN_TOKEN
    ```

  - `PM_TOKEN` — the `galaxy-pm` user (the 403 leg).
- **Baseline in `prod`** (so the rollback leg restores a real predecessor).
  Run once before the demo — the helper below does create + approve in two
  calls:

  ```bash
  PC_URL=<Galaxy-dev-ProductCatalog ApiEndpoint output>
  BASE="$PC_URL/tmf-api/productCatalogManagement/v5"

  promote() { # promote <sourceVersionId> <targetEnvironment> <approverToken>
    local rid=$(curl -s -X POST "$BASE/promotionRequest" \
      -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
      -H "Idempotency-Key: demo-baseline-$(uuidgen)" \
      -d "{\"sourceVersionId\": \"$1\", \"targetEnvironment\": \"$2\", \"reason\": \"baseline\"}" \
      | jq -r .id)
    curl -s -X POST "$BASE/promotionRequest/$rid/approve" \
      -H "Authorization: Bearer $3"
  }

  # v1: create in dev, walk to active, promote dev→test, test→prod
  V1=$(curl -s -X POST "$BASE/productSpecification" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-v1-$(uuidgen)" \
    -d '{"name": "Promo Demo Bundle", "familyName": "Promo Demo Bundle",
         "characteristics": [{"name": "bandwidthMbps", "valueType": "integer", "required": true}]} \
        ' | jq -r .id)
  curl -s -X PATCH "$BASE/productSpecification/$V1" -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/merge-patch+json" -d '{"lifecycleStatus": "test"}' > /dev/null
  curl -s -X PATCH "$BASE/productSpecification/$V1" -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/merge-patch+json" -d '{"lifecycleStatus": "active"}' > /dev/null
  V1T=$(promote "$V1" test "$ADMIN2_TOKEN" | jq -r .appliedVersionId)  # test: v1t active
  promote "$V1T" prod "$ADMIN2_TOKEN" | jq '{state, rollbackPointVersionId}'  # prod: v1p active
  ```

  (`V1T` is the `appliedVersionId` of the first promotion; the second gives
  `prod` its active baseline — the rollback predecessor.) Re-runs are safe:
  each run creates a new version of the family (version numbers are per
  `(family, environment)`).

## Steps and expected results

### 1. Author a version with a future `validFrom` — early activation refused (1:00)

```bash
FROM=$(date -u -v+1w +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '+1 week' +%Y-%m-%dT%H:%M:%SZ)
V2=$(curl -s -X POST "$BASE/productSpecification" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-v2-$(uuidgen)" \
  -d "{\"name\": \"Promo Demo Bundle\", \"familyName\": \"Promo Demo Bundle\",
       \"validFrom\": \"$FROM\",
       \"characteristics\": [{\"name\": \"bandwidthMbps\", \"valueType\": \"integer\", \"required\": true}]} \
      ' | jq -r .id)

curl -s -X PATCH "$BASE/productSpecification/$V2" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -d '{"lifecycleStatus": "test"}' > /dev/null
curl -si -X PATCH "$BASE/productSpecification/$V2" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -d '{"lifecycleStatus": "active"}' | head -1
```

**Expected:** `HTTP/2 409` with `reason: "NotYetEffective"` and a message
naming the `validFrom` date; the version stays `test`, **no event**. Talking
point: effective dates are catalog data (TMF620 attributes), not code — the
gate is enforced by the lifecycle transition itself.

### 2. Direct authoring in `test`/`prod` is refused — promotion is the only path (0:30)

```bash
curl -si -X POST "$BASE/productSpecification" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-nondev-$(uuidgen)" \
  -d '{"name": "sneaky", "familyName": "sneaky", "environment": "prod"}' | head -1
```

**Expected:** `403 Forbidden` — "test and prod accept configuration only
through promotion". The Cedar forbid is `has`-guarded fail-closed: even a
missing context key denies (TM-01). Talking point: governance rests on the
policy, not on call-site discipline.

### 3. Raise the promotion — the requester cannot self-approve (1:00)

First make `V2` promotable (patch `validFrom` into the past — allowed while
`draft`/`test` — then activate):

```bash
curl -s -X PATCH "$BASE/productSpecification/$V2" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -d "{\"validFrom\": \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"}" > /dev/null
curl -s -X PATCH "$BASE/productSpecification/$V2" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -d '{"lifecycleStatus": "active"}' > /dev/null

RID=$(curl -s -X POST "$BASE/promotionRequest" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-promo-$(uuidgen)" \
  -d "{\"sourceVersionId\": \"$V2\", \"targetEnvironment\": \"test\", \"reason\": \"demo\"}" \
  | jq -r .id)

# self-approval:
curl -si -X POST "$BASE/promotionRequest/$RID/approve" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | head -1
# a non-admin tries:
curl -si -X POST "$BASE/promotionRequest/$RID/approve" \
  -H "Authorization: Bearer $PM_TOKEN" | head -1
```

**Expected:** creation → `201` `pendingApproval` (`Idempotency-Key`
required). Self-approval → `409` `SelfApprovalDisallowed` (the approver must
not be the requester — an application check, because Cedar cannot see the
row). `PM_TOKEN` → `403 Forbidden` (approval is admin-only; there is
deliberately **no permit policy** — admins ride the `adminFullAccess`
blanket). The request stays `pendingApproval` throughout.

### 4. A second admin approves — the configuration lands `active` in `test` (1:00)

```bash
RESP=$(curl -s -X POST "$BASE/promotionRequest/$RID/approve" \
  -H "Authorization: Bearer $ADMIN2_TOKEN")
echo "$RESP" | jq '{state, appliedVersionId, rollbackPointVersionId}'
V2t=$(echo "$RESP" | jq -r .appliedVersionId)
```

**Expected:** `200` `state: "promoted"` with `appliedVersionId` (the new
`test` version, **directly `active`** — children copied verbatim) and
`rollbackPointVersionId` (the target's predecessor, retired in the same
transaction). **Deploy-gated leg:** a hub-registered listener receives
exactly one `galaxy.product-catalog.PromotionStateChangeEvent` (`promoted`,
subject = the request id, `correlationid` present, no `orderid`) plus the
applied version's `active` and the predecessor's `retired` state-change
events — all written to the outbox in the same transaction as the apply.
Talking point: approval applies **atomically** — any failure aborts
everything, the request stays pending, the target is unchanged.

### 5. Promote to `prod`, then roll back a wrong default (1:30)

```bash
# promote the test version to prod (requester ADMIN_TOKEN, approver ADMIN2_TOKEN):
RID2=$(curl -s -X POST "$BASE/promotionRequest" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-promo-prod-$(uuidgen)" \
  -d "{\"sourceVersionId\": \"$V2t\", \"targetEnvironment\": \"prod\", \"reason\": \"demo\"}" \
  | jq -r .id)   # V2t = appliedVersionId from step 4
curl -s -X POST "$BASE/promotionRequest/$RID2/approve" \
  -H "Authorization: Bearer $ADMIN2_TOKEN" | jq '{state, rollbackPointVersionId}'

# discover a wrong characteristic default — roll it back in ONE call:
curl -s -X POST "$BASE/promotionRequest/$RID2/rollback" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"reason": "wrong characteristic default"}' | jq '{state, rolledBackAt}'
```

**Expected:** the prod promotion → `200` `promoted` (the prod version
`active`, the baseline `v1p` retired and recorded as the rollback point).
The rollback → `200` `state: "rolledBack"`: **the baseline version is
`active` in `prod` again and the promoted version `retired` — in one call**,
one atomic transaction, audited. Guards worth naming: rollback is
**most-recent-only** per family/target (an older one → `409
NotMostRecentPromotion`), **once per promotion** (`409 AlreadyRolledBack`),
reason required (`400` without it). Talking point: `retired` is terminal for
clients, yet rollback re-activates internally — a state-guarded promotion
operation, never a client PATCH.

### 6. The auditor reads the trail — field by field (0:45)

```bash
curl -s "$BASE/auditRecord?entityId=$RID2" -H "Authorization: Bearer $PM_TOKEN" \
  | jq '.[] | {action, actorId, environment, oldValues, newValues, recordedAt}'

# and the trail is read-only:
curl -si -X DELETE "$BASE/auditRecord/$(curl -s "$BASE/auditRecord?limit=1" \
  -H "Authorization: Bearer $PM_TOKEN" | jq -r '.[0].id')" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | head -1
```

**Expected:** the trail for the promotion shows `promotionCreated`,
`promotionApproved`, `promotionApplied`, the predecessor's
`lifecycleTransition` (`{lifecycleStatus: {old: "active", new: "retired"}}`)
and `promotionRolledBack` — each with actor, timestamp, environment and the
correlation id. The `DELETE` → `405 MethodNotAllowed`: **every write method
on an audit path is refused**, and no DML path against the audit table
exists. Talking point: rejected operations write **nothing** — the audit
mirrors the event rule; immutability is structural, not a policy.

### 7. Closing talking points (0:30)

- **In-flight orders are safe:** versions are immutable and referenced
  versions are never deleted — an order started before a version's `validTo`
  passed still validates against the exact version content it started with;
  the expiry sweep retires without altering content.
- **TMF standards:** TMF620 resources carry the new `validFrom`/`validTo`/
  `environment` attributes; the promotion and audit families are Galaxy
  extensions in TMF630 style (paging, `fields=`, merge-patch, TMF `Error`).
- **Catalog-driven governance:** environments are catalog data; the whole
  flow — gate, promotion, approval separation, rollback, audit — is
  configuration and policy, not code.

## Cleanup

```bash
# retire nothing — versions are immutable; the demo family simply stays.
# Optional: remove the second admin user if the demo run is one-off:
# aws cognito-idp admin-disable-user --user-pool-id "$POOL" --username galaxy-admin2 --profile aws-toolkit --region us-east-2
```