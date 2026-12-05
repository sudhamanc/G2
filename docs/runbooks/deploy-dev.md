# Runbook: deploy the dev environment

Deploys the Galaxy dev environment (us-east-2, profile `aws-toolkit`) through
the CDK app in `infra/`. Written for the `add-platform-baseline` change and
matches its design's Migration Plan one-for-one; later changes extend the same
procedure (more stacks, same gates).

**Hard rules:** every `cdk` command runs from `infra/` (that is where
`cdk.json` lives). Deploy and destroy are human-approval points
(AGENTS.md §4.4) — never route around the approval prompt with scripts.

## 1. Preflight

Confirm credentials and region:

```bash
aws sts get-caller-identity --profile aws-toolkit
```

If this fails with expired credentials, the human runs
`aws login --profile aws-toolkit` and the deploy is blocked until then.

Confirm the CDK toolkit is bootstrapped in us-east-2:

```bash
aws cloudformation describe-stacks --stack-name CDKToolkit \
  --profile aws-toolkit --region us-east-2
```

If the stack does not exist, bootstrap it — **this requires human approval**:

```bash
cd infra
npx cdk bootstrap aws://<account-id>/us-east-2 --profile aws-toolkit
```

(`<account-id>` is the `Account` from the `sts get-caller-identity` call.)

## 2. Compliance gate

From the repo root:

```bash
npm run infra:check
```

This runs the root tooling (lint, typecheck, test across all workspaces) and
then `cdk synth`, which enforces the region-confinement and required-tags
aspects and cdk-nag. **It must pass with zero findings** — a failing gate
means no resources are created, by construction. Fix any finding before
proceeding.

## 3. Diff, then deploy

From `infra/`, review what will change:

```bash
npx cdk diff --profile aws-toolkit
```

Report replacements and deletions, and stop if any resource carries an hourly
or idle cost (there should be none).

Then deploy — the approval prompt is the human gate:

```bash
npx cdk deploy Galaxy-dev-Baseline --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

On success the stack prints its outputs, including `HealthEndpointUrl`, and
writes `infra/cdk-outputs.dev.json` (git-ignored; contains no secrets).

## 3b. Identity stack — migrations before seed (add-identity-access, ICA-02)

`Galaxy-dev-Identity` consumes the Foundation outputs (DSQL cluster endpoint,
cluster ARN, idempotency table), so deploy it **after** `Galaxy-dev-Foundation`:

```bash
npx cdk deploy Galaxy-dev-Foundation Galaxy-dev-Identity --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**There is no manual migration step.** The stack applies the `identity_*` DSQL
migrations itself, in order, during the deploy:

1. The `Custom::GalaxyMigrations` custom resource (`infra/lambda/migrations/`)
   runs the bundled migrations — byte-identical copies of
   `services/identity-access/migrations/`, with the parity enforced by a unit
   test — against the shared DSQL cluster. Each migration is applied once and
   recorded in the `schema_migrations` ledger table; re-runs are no-ops. The
   runner mirrors `galaxy_common.db.migrate`'s semantics (one DDL per
   transaction, `CREATE INDEX ASYNC` jobs waited on via `sys.wait_for_job`)
   without importing py-common.
2. The `Custom::GalaxySeed` custom resource carries an explicit CloudFormation
   dependency on the migration resource: CFN does not start seeding until the
   tables exist (the seed inserts `identity_*` rows but creates no tables).

**Proving the ordering (task 9.2).** On a fresh cluster — or after dropping the
`identity_*` tables and the `schema_migrations` ledger:

1. `npx cdk deploy Galaxy-dev-Identity --profile aws-toolkit` — must succeed;
2. the migration Lambda's log group (`MigrationFunction`) shows
   `migrations applied: 12` (or fewer on a re-run, 0 when up to date);
3. the seed completes and the stack outputs include `IdentityApiUrl`;
4. re-run the same deploy — it must report **no changes** (the migration
   resource is not re-invoked without property changes; the seed is idempotent).

If the migration resource fails, CloudFormation rolls back the stack
automatically. Diagnose with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-Identity \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped. Never drop tables to "fix" a failed migration without
human approval.

## 3c. Web client OAuth config — do not wipe (defect test-cld-2 / board m-0017)

The PKCE public client `galaxy-dev-web` must keep its **live OAuth config**:
`AllowedOAuthFlows=[code]`, `AllowedOAuthScopes=[openid,email,profile]`,
`CallbackURLs=[https://galaxy-dev.example.com/oauth2/idpresponse]`,
`AllowedOAuthFlowsUserPoolClient=true`. The hosted-UI authorization-code + PKCE
sign-in (and the Playwright e2e, task 7.3) cannot start without it.

**Root cause of the drift:** a runtime
`aws cognito-idp update-user-pool-client` call made to enable
`ALLOW_USER_PASSWORD_AUTH` for the demo reset the OAuth fields to null (Cognito
drops the OAuth config when the update does not carry `AllowedOAuthFlowsUserPoolClient`
and the flows/scopes/callbacks). CloudFormation only re-applies a resource when
the resource's properties change **between template versions**, so a later
deploy that touched other resources (e.g. an IAM grant) left the drifted client
untouched.

**Durable fix (applied):**
1. The full OAuth config is re-applied to the live client via the CLI (keeps the
   existing `ClientId` — a force-replace would mint a new id and break the
   deployed SPA config, the e2e, and `cdk-outputs.dev.json`).
2. `ALLOW_USER_PASSWORD_AUTH` is now codified in the CDK template
   (`infra/lib/identity-stack.ts`, `authFlows: { userPassword: true,
   userSrp: true }`), so the template — not an ad-hoc CLI call — is the single
   source of truth for `ExplicitAuthFlows` and a future `cdk deploy` cannot wipe
   it.

**Verify after any change to the client:**

```bash
USER_POOL_ID=<UserPoolId output>; CLIENT_ID=<UserPoolClientId output>
aws cognito-idp describe-user-pool-client \
  --user-pool-id "$USER_POOL_ID" --client-id "$CLIENT_ID" \
  --profile aws-toolkit --region us-east-2 \
  --query 'UserPoolClient.{Flows:AllowedOAuthFlows,Scopes:AllowedOAuthScopes,Callbacks:CallbackURLs,OAuthOn:AllowedOAuthFlowsUserPoolClient,AuthFlows:ExplicitAuthFlows}'
```

Expect `Flows=[code]`, `Scopes=[openid,email,profile]`, `Callbacks` non-empty,
`OAuthOn=true`, and `AuthFlows` containing all three `ALLOW_*` flows. If the
OAuth fields are ever null again, re-apply with:

```bash
aws cognito-idp update-user-pool-client \
  --user-pool-id "$USER_POOL_ID" --client-id "$CLIENT_ID" \
  --allowed-o-auth-flows code \
  --allowed-o-auth-scopes openid email profile \
  --callback-urls https://galaxy-dev.example.com/oauth2/idpresponse \
  --allowed-o-auth-flows-user-pool-client \
  --explicit-auth-flows ALLOW_USER_PASSWORD_AUTH ALLOW_USER_SRP_AUTH ALLOW_REFRESH_TOKEN_AUTH \
  --profile aws-toolkit --region us-east-2
```

## 4. Smoke test, then idempotency re-run

From the repo root, run the smoke test (it reads the URL from
`infra/cdk-outputs.dev.json`):

```bash
npm run smoke
```

Exit 0 means the endpoint answered HTTP 200 with `status: "ok"` and a
non-empty `version`. Exit 1 means it did not become healthy within the
timeout (tune with `SMOKE_TIMEOUT_S` / `SMOKE_POLL_INTERVAL_S`); diagnose via
the Lambda and API Gateway logs in CloudWatch.

Then confirm the baseline is stable — re-run the deploy from `infra/`:

```bash
npx cdk deploy Galaxy-dev-Baseline --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

It must report **no changes** (idempotent re-deployment).

## 5. Rollback and teardown

- **Failed deploy:** CloudFormation rolls back automatically. Diagnose with:

  ```bash
  aws cloudformation describe-stack-events --stack-name Galaxy-dev-Baseline \
    --profile aws-toolkit --region us-east-2
  ```

  Fix infrastructure issues in `infra/`; hand app defects to the owning
  developer. Never delete stacks to work around a failure without human
  approval.

- **Full teardown** — only on human decision:

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-Baseline --profile aws-toolkit
  ```

  Then confirm no retained resources remain (the baseline uses
  `RemovalPolicy.DESTROY` throughout, so nothing should be left).

- **Identity-stack teardown** (`Galaxy-dev-Identity`, added by
  `add-identity-access`; TM-06 / design › Teardown runbook). Two caveats make
  this stack different from the baseline:

  1. **Non-CFN resources survive `cdk destroy`.** The M2M client
     `galaxy-dev-m2m` and every secret under `galaxy/dev/identity/`
     (`m2m-client-secret`, `admin-user-password`, `pm-user-password`) are
     created by the custom-resource Lambdas, not by CloudFormation. After
     destroy they remain — the M2M secret is **valid credentials** (~$0.40/month
     for the secret alone), so delete them explicitly.
  2. **Non-empty user pool.** `cdk destroy` can fail to delete a user pool that
     still contains users. Delete the seeded users (`galaxy-admin`,
     `galaxy-pm`) before destroying the stack.

  Run these steps **before** `cdk destroy Galaxy-dev-Identity`, in order.
  Capture the user pool id first (the `M2MClientId` output is also only
  available while the stack exists):

  ```bash
  USER_POOL_ID=$(aws cloudformation describe-stacks \
    --stack-name Galaxy-dev-Identity --profile aws-toolkit --region us-east-2 \
    --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text)

  # 1. Delete the seeded users (required before the user pool can be deleted).
  aws cognito-idp admin-delete-user --user-pool-id "$USER_POOL_ID" \
    --username galaxy-admin --profile aws-toolkit --region us-east-2
  aws cognito-idp admin-delete-user --user-pool-id "$USER_POOL_ID" \
    --username galaxy-pm --profile aws-toolkit --region us-east-2

  # 2. Delete the orphaned M2M client (not CFN-managed).
  M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
    --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
    --query "UserPoolClients[?ClientName=='galaxy-dev-m2m'].ClientId" --output text)
  aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
    --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2

  # 3. Delete the galaxy secret paths (M2M secret + seeded user passwords).
  #    Irreversible in dev — no recovery window.
  for SECRET in m2m-client-secret admin-user-password pm-user-password; do
    aws secretsmanager delete-secret \
      --secret-id "galaxy/dev/identity/$SECRET" \
      --force-delete-without-recovery \
      --profile aws-toolkit --region us-east-2
  done
  ```

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-Identity --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/identity \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws cloudformation describe-stacks --stack-name Galaxy-dev-Identity \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  ```

  If the stack was already destroyed before this cleanup ran, the same
  `cognito-idp` and `secretsmanager` commands still apply — look up the user
  pool id in the Cognito console (or `aws cognito-idp list-user-pools`) since
  the stack outputs are gone.

- **Foundation stack teardown** (`Galaxy-dev-Foundation`, added by
  `add-identity-access`). The DSQL cluster (created with
  `deletionProtectionEnabled: false`) and the `galaxy-idempotency` DynamoDB
  table are CFN-managed, so `cdk destroy` removes them with the stack — no
  manual cleanup. Destroy it **after** `Galaxy-dev-Identity` (the identity
  stack consumes the Foundation outputs):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-Identity --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-Foundation --profile aws-toolkit
  ```

  ⚠️ Destroying Foundation deletes the shared DSQL cluster — **every
  component's `identity_*` and future domain tables go with it**. Only do this
  on an explicit human decision (AGENTS.md §4.4).

- **Demo state after Act 3.** The Act-3 demo flips the PM's assignment from
  customer-a to customer-b, and the seed is get-or-create — a re-deploy does
  **not** restore it, so a second demo run fails at its first assertion (the
  PM would see customer-b). Restore the seed state before re-demoing, with an
  admin access token (sign in as `galaxy-admin` at the hosted UI and copy the
  token) and the `IdentityApiUrl` output:

  ```bash
  API_URL=<IdentityApiUrl output>
  ADMIN_TOKEN=<admin access token>
  BASE="$API_URL/tmf-api/identityAccessManagement/v1"

  # Find the PM's current assignment (user id = the PM token's `sub` claim).
  curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
    "$BASE/customerAssignment?user=<pm-sub>"
  # Delete the PM→customer-b assignment, then re-create PM→customer-a:
  curl -s -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" \
    "$BASE/customerAssignment/<assignment-id>"
  curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
    -d '{"user": {"id": "<pm-sub>"}, "customer": {"id": "customer-a"}}' \
    "$BASE/customerAssignment"
  ```

  (Both commands are audited like any admin change; the flip takes effect for
  the very next policy decision — no redeploy.)

## Record

Write the results to `openspec/changes/<change-id>/factory/deploy-report.md`:
stacks, outputs (URL), smoke results, idempotency re-run, tag and idle-cost
checks, rollback notes, and the cleanup command.