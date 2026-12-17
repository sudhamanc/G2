import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import { CfnOutput, Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The billing-bridge stack (add-nrm-simulator-and-billing-bridge task 8.2;
 * design › §10 — `Galaxy-dev-BillingBridge`): the NRM billing edge. The HTTP
 * API (authorizer seam **unset** — handler-side auth, D1), the router Lambda,
 * the SQS intake queue + DLQ + consumer Lambda (the async entry runs the SAME
 * accept module — one idempotent handler, D2/D3), the reconciliation sweeper
 * Lambda (EventBridge Scheduler rate(1 minute) — a PLAIN Lambda per D6), the
 * DSQL-migration custom resource, the `hub_caller` seed custom resource (the
 * HubSeedStack pattern — HubSeedStack itself stays the inventory-sync
 * instance), and the four additive Cedar policies in the **existing** Verified
 * Permissions store.
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * IntegrationHub → … → **BillingBridge**. The stack depends on IntegrationHub
 * (GALAXY_HUB_URL from its ApiUrl output; the `hub_caller` table is created by
 * its migrations CR — the HubSeedStack ordering precedent, wired as a
 * stack-level dependency in `bin/galaxy.ts`). The NrmSimulator stack is
 * independent of this one.
 *
 * **ADR-0004:** the dedicated M2M publisher client is **consumed, not
 * provisioned** here — its client id comes from the `ComponentIdentities`
 * registry stack (`m2mClientId` prop). The client SECRET stays in Secrets
 * Manager (`galaxy/dev/billing-bridge/m2m-client-secret`), written by the
 * ComponentIdentities provisioner, read at run time by `m2m.py` from the API,
 * consumer and sweeper functions, each with `GetSecretValue` scoped to the
 * secret path. The client wears three hats (D4: publisher, hub caller,
 * registry reader) bounded by the additive Cedar bindings below.
 *
 * **TM-IS-04 (the callback-secret split):** ONLY the API function carries
 * `GALAXY_CALLBACK_HMAC_SECRET_ARN` and the `callback-hmac` secret scope — the
 * consumer and sweeper never verify a callback (only the API function's
 * callback route does), so their env and grants drop it (they retain the
 * `m2m-client-secret` scope, which the shared accept module needs for dispatch
 * + publish on every path).
 *
 * **TM-IS-01 (the receiver secret):** the `CallbackHmacSecret`
 * (`galaxy/dev/billing-bridge/callback-hmac`) is the RECEIVER callback secret —
 * read ONLY by the API function's role. The NRM simulator signs its callback
 * to the hub with the REGISTRY entry's callback secret (a different secret,
 * created by the NrmSimulator stack in the hub-managed namespace); no external
 * system holds this receiver secret.
 *
 * **m-0329 (async queue trust):** the queue is IAM-only — `SendMessage` is
 * granted ONLY to the dedicated submitter execution role created by this stack
 * (trust = account root, scoped to the queue ARN — never a wildcard). Messages
 * carry no caller token, so a principal with `sqs:SendMessage` could submit
 * instructions as any idempotency key; accepted for the showcase with the
 * queue policy as the control (design › §11 trust note). The submitter role
 * ARN is output (`SubmitterRoleArn`) for the cross-stack grant.
 */
export interface BillingBridgeStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME` (API function only). */
  readonly idempotencyTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — the
   * stack's Cedar policies are added to it, additively (design › §10). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the API role's
   * `verifiedpermissions:IsAuthorized` grant targets THIS ARN (never a
   * hand-built ARN string — the delivered deploy-smoke lesson). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The Cognito user pool ARN (Identity) — reserved per design › §10 (no
   * current consumer in this stack; kept for props-list fidelity). */
  readonly userPoolArn: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL`
   * (ADR-0001: the only write path to the bus). */
  readonly hubPublishUrl: string;
  /**
   * The IntegrationHub stack's `ApiUrl` output — the fixed base URL of the
   * hub for `GALAXY_HUB_URL` (the `/invoke` + `/poll` + management base; the
   * dispatch adapter's only outbound target — no caller-supplied URL is ever
   * fetched, no SSRF surface). A one-way cross-stack reference
   * (BillingBridge → IntegrationHub): the hub's receiver-secret grants are
   * deterministic ARNs (board m-0751), so this edge cannot close a CFN cycle.
   */
  readonly hubUrl: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
  /**
   * The dedicated billing-bridge M2M publisher client id — **consumed** from
   * the `ComponentIdentities` registry stack (ADR-0004), not provisioned here.
   * A deploy-time token; `GALAXY_M2M_CLIENT_ID` + the
   * `billingBridgePublishBinding` / `billingViewRegistry` interpolations.
   */
  readonly m2mClientId: string;
  /**
   * The ProductCatalog API endpoint (ProductCatalog output) —
   * `GALAXY_PRODUCT_CATALOG_URL`: the billability read base (the bridge reads
   * the product specification's `billable` characteristic, D12). Fixed — no
   * SSRF surface.
   */
  readonly productCatalogUrl: string;
  /**
   * The submitter system client id — the future orchestration M2M client, or
   * (for this change) the ComponentIdentities `billing-bridge` entry (the only
   * deploy-time client token; it doubles as the sync leg's submitter client
   * until change 6 supplies the orchestration client — the inventory-sync
   * m-0329 precedent). Part of `GALAXY_AUTH_AUDIENCE` and pinned by the
   * `billingSubmitInstruction` / `billingManageInstruction` Cedar policies.
   */
  readonly submitterClientId: string;
}

/** The dedicated M2M client secret path (least-privilege `GetSecretValue` scope).
 * The client itself is provisioned by the ComponentIdentities registry (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/billing-bridge/m2m-client-secret';
/** The RECEIVER callback HMAC secret path (TM-IS-01): read ONLY by the API
 * function's role (the hub signs with it, the API function verifies). */
const CALLBACK_HMAC_SECRET_NAME = 'galaxy/dev/billing-bridge/callback-hmac';
/** The async intake queue + DLQ naming (design › §6). */
const INTAKE_QUEUE_NAME = 'galaxy-dev-billing-bridge-intake';
/** The dedicated submitter execution role (the async channel's sender
 * identity; m-0329 — the queue policy grants it `sqs:SendMessage` only). */
const SUBMITTER_ROLE_NAME = 'galaxy-dev-billing-bridge-submitter';

export class BillingBridgeStack extends cdk.Stack {
  /**
   * The deployed API endpoint — consumed by the `hub_caller` seed below (the
   * caller's callback URL base) and by the registry-registration deploy step.
   */
  public readonly apiEndpoint: string;
  /**
   * The receiver callback HMAC secret's ARN (`galaxy/dev/billing-bridge/
   * callback-hmac`, TM-IS-01) — seeded into the `hub_caller` row's
   * `receiver_secret_arn` (design › §5.4). A reference only — the seed never
   * reads the secret's value.
   */
  public readonly callbackHmacSecretArn: string;

  constructor(scope: Construct, id: string, props: BillingBridgeStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'billing-bridge');

    const region = this.region;
    const account = this.account;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › §10; the
    // `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
    // delivered ICA fix). All interpolate the CONSUMED ComponentIdentities
    // client-id tokens (deploy-time tokens; CloudFormation resolves them at
    // deploy — the delivered inventory-sync precedent).
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson): at deploy smoke the
    // order-operations role is ACCEPTED on submit/cancel, a user without the
    // action is denied 403, a machine is denied on retry (the handler-side
    // user-principal check), and the publisher client claiming another source
    // component is rejected at the hub boundary.

    // name/billingSubmitInstruction — the order-operations role AND the pinned
    // submitter system client are granted instruction creation (design › D10).
    // <ClientId> is interpolated by CDK from the ComponentIdentities output
    // (deploy-time token), never a literal.
    const submitInstructionStatement =
      `permit(principal, action == GalaxyIdentity::Action::"submitBillingInstruction", resource) ` +
      'when { (principal is User && principal.roles.contains("order-operations")) ' +
      `|| principal == Client::"${props.submitterClientId}" };`;

    // name/billingManageInstruction — the same set (cancellation is gated
    // here; the order-cancellation flow is a system caller, design › D10).
    // The RETRY user-only restriction is a handler-side `cognito:groups`
    // check, not a policy gate (design › D10).
    const manageInstructionStatement =
      `permit(principal, action == GalaxyIdentity::Action::"manageBillingInstruction", resource) ` +
      'when { (principal is User && principal.roles.contains("order-operations")) ' +
      `|| principal == Client::"${props.submitterClientId}" };`;

    // name/billingViewRegistry — the D4 registry read: the bridge's M2M
    // client is granted the EXISTING `viewIntegrationSystem` action (named-
    // Client permit — never a blanket `principal is Client` grant). Read-only
    // on the registry (design › §11).
    const viewRegistryStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"viewIntegrationSystem", resource);';

    // name/billingBridgePublishBinding — pins the dedicated publisher client
    // to sourceComponent == "billing-bridge" (ADR-0003; the delivered
    // publish-binding precedent). Without it the hub denies `publishEvent`
    // for this component and the event leg fails.
    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "billing-bridge" };';

    new verifiedpermissions.CfnPolicy(this, 'BillingSubmitInstruction', {
      policyStoreId: props.policyStoreId,
      name: 'name/billingSubmitInstruction',
      definition: { static: { statement: submitInstructionStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'BillingManageInstruction', {
      policyStoreId: props.policyStoreId,
      name: 'name/billingManageInstruction',
      definition: { static: { statement: manageInstructionStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'BillingViewRegistry', {
      policyStoreId: props.policyStoreId,
      name: 'name/billingViewRegistry',
      definition: { static: { statement: viewRegistryStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'BillingBridgePublishBinding', {
      policyStoreId: props.policyStoreId,
      name: 'name/billingBridgePublishBinding',
      definition: { static: { statement: publishBindingStatement } },
    });

    // ------------------------------------------------- receiver callback secret
    // TM-IS-01: the RECEIVER callback HMAC secret — read ONLY by the API
    // function's role (the hub signs the completion delivery with it, the API
    // function's callback route verifies). Created with a generated placeholder
    // value (galaxy-aws-deploy skill: secrets are created empty/placeholder; a
    // human sets the real value through Studio or the console — the hub + API
    // function read whatever value is present, so the generated value is
    // immediately functional).
    const callbackHmacSecret = new secretsmanager.Secret(this, 'CallbackHmacSecret', {
      secretName: CALLBACK_HMAC_SECRET_NAME,
      description:
        'Galaxy billing-bridge RECEIVER callback HMAC secret (TM-IS-01) — hub signs, ' +
        'API function verifies; placeholder value, set the real one via Studio/console',
      generateSecretString: {
        excludePunctuation: true,
        passwordLength: 64,
      },
    });
    this.callbackHmacSecretArn = callbackHmacSecret.secretArn;

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled billing-bridge migrations (billing_instruction,
    // billing_state, billing_fallout + their async indexes, and the
    // billing_bridge_outbox table derived from py-common's OUTBOX_DDL) —
    // byte-identical copies of `services/billing-bridge/migrations/` +
    // `services/billing-bridge/outbox/`, proven by the lambda's parity test.
    // Idempotent (`schema_migrations` ledger).
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'billing-bridge',
      entry: path.join(__dirname, '..', 'lambda', 'billing-bridge-migrations'),
      handler: 'galaxy_billing_bridge_migrations.handler.lambda_handler',
      description: 'Galaxy billing-bridge DSQL migration custom resource (add-nrm-simulator-and-billing-bridge)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › §10 — no SQS, no VP,
        // no DynamoDB, no Secrets Manager).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const migrationProvider = new cr.Provider(this, 'MigrationProvider', {
      onEventHandler: migrationFunction,
    });
    new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyBillingBridgeMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // --------------------------------------------------------- billing API (D1)
    // The authorizer seam is deliberately UNSET (design › D1: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is the
    // GalaxyHttpApi default (rate 100 / burst 50).
    const billingBridgeApi = new GalaxyHttpApi(this, 'BillingBridgeApi', {
      component: 'billing-bridge',
      apiName: 'galaxy-dev-billing-bridge',
      description: 'Galaxy billing-bridge API (TMF666/678 shapes — billing instructions, state, fallout)',
    });
    this.apiEndpoint = billingBridgeApi.api.apiEndpoint;

    // The retry-policy env vars (design › §3.3 defaults) — set on every
    // function that dispatches (the API inline dispatch, the consumer inline
    // dispatch, the sweeper re-dispatch).
    const retryPolicyEnv = {
      GALAXY_BILLING_MAX_ATTEMPTS: '5',
      GALAXY_BILLING_BACKOFF_INITIAL: 'PT2S',
      GALAXY_BILLING_BACKOFF_COEFFICIENT: '2.0',
      GALAXY_BILLING_BACKOFF_MAX: 'PT5M',
      GALAXY_BILLING_CONFIRMATION_TIMEOUT: 'PT2M',
      GALAXY_BILLING_DISPATCH_GRACE: 'PT30S',
    };

    // The router Lambda (design › §5.1 — `billing_bridge.router.handler`
    // dispatches by path to the per-route tmf_handler handlers; every command
    // traverses `submitBillingInstruction` / `manageBillingInstruction` fail
    // closed; retry additionally requires a user principal — handler-side).
    const apiFunction = new GalaxyPythonFunction(this, 'BillingBridgeApiFunction', {
      component: 'billing-bridge',
      entry: path.join(__dirname, '..', '..', 'services', 'billing-bridge'),
      handler: 'billing_bridge.router.handler',
      description: 'Galaxy billing-bridge handlers (add-nrm-simulator-and-billing-bridge)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id (human users) + the
        // submitter system client id (the two accepted caller kinds, design ›
        // §5.1/D10; both are Identity/ComponentIdentities tokens resolved at
        // deploy).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.submitterClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The hub seam: the fixed hub base URL (the /invoke + /poll +
        // management base — the dispatch adapter's only outbound target; no
        // caller-supplied URL is ever fetched, no SSRF surface).
        GALAXY_HUB_URL: props.hubUrl,
        // The product-catalog API base (the billability read, D12 — fixed, no
        // SSRF surface).
        GALAXY_PRODUCT_CATALOG_URL: props.productCatalogUrl,
        // The dedicated M2M publisher client (ADR-0003/0004 — consumed from
        // ComponentIdentities; the three hats of D4). The client SECRET stays
        // in Secrets Manager (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // TM-IS-04: the RECEIVER callback HMAC secret ARN — API function ONLY
        // (the consumer and sweeper never verify a callback).
        GALAXY_CALLBACK_HMAC_SECRET_ARN: callbackHmacSecret.secretArn,
        ...retryPolicyEnv,
        // The billability characteristic (D12 default) + the registry-
        // resolution cache window (D4 default 30 s).
        GALAXY_BILLABLE_CHARACTERISTIC: 'billable',
        GALAXY_BILLING_SYSTEM_CACHE_SECONDS: '30',
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §10). ICA-12: the `admin` role requires DbConnectAdmin;
        // DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The two fail-closed Cedar decisions (`submitBillingInstruction`,
        // `manageBillingInstruction`). The resource is the policy store's
        // ACTUAL ARN (passed from the identity stack), not a hand-built string.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — a missing
        // verb 500s with AccessDenied at deploy smoke). GetItem read, PutItem
        // in-progress, UpdateItem success/failure, ConditionCheckItem
        // conditional writes, DeleteItem cleanup.
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:ConditionCheckItem',
            'dynamodb:DeleteItem',
          ],
          resources: [
            `arn:aws:dynamodb:${region}:${account}:table/${props.idempotencyTableName}`,
          ],
        }),
        // The dedicated M2M client secret + the RECEIVER callback HMAC secret
        // (TM-IS-01/04 — the API function is the ONLY role that reads the
        // receiver secret). The wildcards are confined to the billing-bridge
        // secret paths (Secrets Manager ARNs carry a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
            `arn:aws:secretsmanager:${region}:${account}:secret:${CALLBACK_HMAC_SECRET_NAME}*`,
          ],
        }),
        // NO SQS grant (design › §10 — the API function never touches the
        // queue) and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/billing-bridge.yaml, base
    // path /tmf-api/billingBridgeManagement/v5) to the router Lambda: ONE
    // ROOT proxy route covering every method + sub-resource (design › §10:
    // route `ANY /<proxy+>` — it matches the base-path API routes AND the
    // root-level `/callbacks/billing-bridge` receiver route, which sits
    // OUTSIDE the base path; the router dispatches).
    const integration = new HttpLambdaIntegration('BillingBridgeIntegration', apiFunction);
    billingBridgeApi.api.addRoutes({
      path: '/{proxy+}',
      methods: [HttpMethod.ANY],
      integration,
    });

    // --------------------------------------------- intake queue + DLQ + ESM (§6)
    // The async entry: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and the consumer Lambda (SQS event source) running the
    // SAME accept module as the sync endpoint (one idempotent handler; the
    // required `Idempotency-Key` message attribute makes redelivery safety
    // universal — the DSQL UNIQUE(idempotency_key) guard is the dedupe).
    const intakeDlq = new sqs.Queue(this, 'IntakeDlq', {
      queueName: `${INTAKE_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const intakeQueue = new sqs.Queue(this, 'IntakeQueue', {
      queueName: INTAKE_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case and a redelivered in-flight message is
      // safe — UNIQUE(idempotency_key) is the complete redelivery guard.
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: intakeDlq, maxReceiveCount: 5 },
    });

    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // submitter's SendMessage and the ESM both use HTTPS, so this never blocks
    // a legitimate caller.
    intakeQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [intakeQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // ------------------------------------------- submitter role + scoped grant
    // m-0329: the async channel's sender identity. This stack CREATES the
    // dedicated submitter execution role (trust = account root, so the dev
    // test harness and the future orchestration can assume it — change 6
    // revisits the trust scope); the queue policy STILL restricts
    // `sqs:SendMessage` to this role only, scoped to the queue ARN (never a
    // wildcard). The role ARN is output (`SubmitterRoleArn`) for the
    // cross-stack grant.
    const submitterRole = new iam.Role(this, 'SubmitterRole', {
      roleName: SUBMITTER_ROLE_NAME,
      description:
        'Galaxy billing-bridge async submitter (the queue policy grants it sqs:SendMessage only - m-0329)',
      assumedBy: new iam.AccountPrincipal(account),
    });
    // The scoped cross-stack grant: `sqs:SendMessage` on the intake queue ONLY
    // (grantSendMessages scopes the policy to the queue ARN — never a wildcard).
    intakeQueue.grantSendMessages(submitterRole);

    // The consumer Lambda (design › §5.2 — `billing_bridge.consumer.handler`,
    // the SQS event-source entry). Env: the API function's env MINUS ONLY the
    // JWT/Cedar/idempotency vars AND minus `GALAXY_CALLBACK_HMAC_SECRET_ARN`
    // (TM-IS-04 — the consumer never verifies a callback) — it RETAINS
    // GALAXY_M2M_CLIENT_ID, GALAXY_AUTH_TOKEN_ENDPOINT, GALAXY_HUB_PUBLISH_URL,
    // GALAXY_HUB_URL and GALAXY_PRODUCT_CATALOG_URL, because the shared accept
    // module reads the M2M secret and dispatches on the queue path too. No
    // JWT/Cedar step on the queue path — the queue policy is the authorization
    // boundary (m-0329).
    const consumerFunction = new GalaxyPythonFunction(this, 'BillingBridgeConsumerFunction', {
      component: 'billing-bridge',
      entry: path.join(__dirname, '..', '..', 'services', 'billing-bridge'),
      handler: 'billing_bridge.consumer.handler',
      description: 'Galaxy billing-bridge async consumer (add-nrm-simulator-and-billing-bridge)',
      // Batch 10 × per-message work (DSQL transactions + inline dispatch):
      // 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // RETAINED (the shared accept module's dispatch + post-commit publish
        // need the M2M identity on the queue path too).
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_HUB_URL: props.hubUrl,
        GALAXY_PRODUCT_CATALOG_URL: props.productCatalogUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        ...retryPolicyEnv,
        GALAXY_BILLABLE_CHARACTERISTIC: 'billable',
        GALAXY_BILLING_SYSTEM_CACHE_SECONDS: '30',
        // DROPPED (the queue path has no JWT/Cedar/idempotency step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID, IDEMPOTENCY_TABLE_NAME.
        // DROPPED (TM-IS-04 — the consumer never verifies a callback):
        // GALAXY_CALLBACK_HMAC_SECRET_ARN.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (the consumer runs
        // the same accept module — design › §10).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — scoped to the m2m path ONLY
        // (TM-IS-04: NO callback-secret scope; the consumer never verifies a
        // callback).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO VP, NO DynamoDB (no gateway on the queue path — the DSQL
        // UNIQUE(idempotency_key) guard is the dedupe), NO JWT verification
        // (design › §10). SQS consume is granted below via
        // grantConsumeMessages (queue + DLQ).
      ],
    });

    // The consumer's ESM grants: ReceiveMessage/DeleteMessage on the intake
    // queue + DLQ ONLY (design › §10). grantConsumeMessages grants exactly
    // those two verbs per queue.
    intakeQueue.grantConsumeMessages(consumerFunction);
    intakeDlq.grantConsumeMessages(consumerFunction);

    // The event source mapping (design › §6: batch size 10,
    // ReportBatchItemFailures — one bad message must not redeliver the whole
    // batch).
    new lambda.EventSourceMapping(this, 'BillingBridgeConsumerEsm', {
      eventSourceArn: intakeQueue.queueArn,
      target: consumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // --------------------------------------------- reconciliation sweeper (§7)
    // The lifecycle driver: a PLAIN Lambda (not a durable execution — D6),
    // invoked by EventBridge Scheduler rate(1 minute). Env: the consumer's env
    // (the sweeper has no SQS-specific vars to drop — the queue comes from the
    // ESM, not env) and MINUS `GALAXY_CALLBACK_HMAC_SECRET_ARN` (TM-IS-04 —
    // the sweeper never verifies a callback either). NO SQS, NO VP, NO
    // DynamoDB (the sweeper acts on committed state, no Cedar, no gateway).
    const sweeperFunction = new GalaxyPythonFunction(this, 'BillingBridgeSweeperFunction', {
      component: 'billing-bridge',
      entry: path.join(__dirname, '..', '..', 'services', 'billing-bridge'),
      handler: 'billing_bridge.sweeper.handler',
      description: 'Galaxy billing-bridge reconciliation sweeper (add-nrm-simulator-and-billing-bridge)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_HUB_URL: props.hubUrl,
        GALAXY_PRODUCT_CATALOG_URL: props.productCatalogUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        ...retryPolicyEnv,
        GALAXY_BILLABLE_CHARACTERISTIC: 'billable',
        GALAXY_BILLING_SYSTEM_CACHE_SECONDS: '30',
        // DROPPED (TM-IS-04 — the sweeper never verifies a callback):
        // GALAXY_CALLBACK_HMAC_SECRET_ARN.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL connect only (design › §10 — the sweeper scans + re-dispatches
        // against committed state).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — scoped to the m2m path ONLY
        // (TM-IS-04: NO callback-secret scope). NO SQS, NO VP, NO DynamoDB.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });

    // The Scheduler rule (rate(1 minute) — design › §5.3) targeting the
    // sweeper function. The event-hub outbox sweeper is the identical
    // delivered pattern: `LambdaInvoke` targets the function ARN directly (no
    // alias — the sweeper is a PLAIN Lambda, D6; the `live` alias is a
    // durable-functions convention that does not apply here; m-0330).
    const sweeperTarget = new LambdaInvoke(sweeperFunction);
    new scheduler.Schedule(this, 'SweeperSchedule', {
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(1)),
      target: sweeperTarget,
    });
    // The LambdaInvoke target creates a schedule-invocation role on the stack
    // (`SchedulerRoleForTarget-<hash>`) granting `lambda:InvokeFunction` on the
    // function ARN with a version/alias suffix (`:<name>:*`). The trailing `:*`
    // is how EventBridge Scheduler targets a function version — it is not an
    // over-broad grant — so acknowledge the IAM5 wildcard here (the event-hub
    // precedent).
    for (const child of this.node.children) {
      const leaf = child.node.path.split('/').pop() ?? '';
      if (leaf.startsWith('SchedulerRoleForTarget')) {
        Validations.of(child).acknowledge({
          id: 'AwsSolutions-IAM5',
          reason:
            'EventBridge Scheduler invokes the sweeper via lambda:InvokeFunction on the ' +
            'function ARN with the version/alias suffix (:<name>:*); the trailing wildcard ' +
            'is how Scheduler targets a function version, not an over-broad grant ' +
            '(aws-cdk-lib aws-scheduler-targets LambdaInvoke internal role).',
        });
      }
    }

    // ------------------------------------------------- hub_caller seed (CR)
    // The `hub_caller` row for billing-bridge (design › §10 additive entry;
    // the HubSeedStack pattern — HubSeedStack itself stays the inventory-sync
    // instance): { component: 'billing-bridge', client_id: <its M2M client
    // id>, mode: 'http', callback_url: <this stack's API endpoint +
    // /callbacks/billing-bridge>, receiver_secret_arn: <the receiver secret
    // above>, enabled: true }. The seed reuses the delivered
    // integration-hub-seed asset (env-driven UPSERT — a re-deploy keeps the
    // row in sync with the stack outputs). The seed Lambda never handles a
    // secret VALUE: `receiver_secret_arn` is a reference only (the hub's
    // delivery code reads the secret at run time), so its execution role is
    // DSQL-connect-only (design › §10 — no Secrets Manager, no DynamoDB).
    //
    // Ordering: the `hub_caller` table is created by the IntegrationHub
    // stack's migrations custom resource; `bin/galaxy.ts` carries a
    // stack-level dependency on IntegrationHub (the HubSeedStack ordering
    // precedent), so the migrations CR completes before this stack deploys.
    const hubCallerSeedFunction = new GalaxyPythonFunction(this, 'HubCallerSeedFunction', {
      component: 'billing-bridge',
      entry: path.join(__dirname, '..', 'lambda', 'integration-hub-seed'),
      handler: 'galaxy_integration_hub_seed.handler.lambda_handler',
      description: 'Galaxy billing-bridge hub_caller seed custom resource (add-nrm-simulator-and-billing-bridge)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_HUB_CALLER_COMPONENT: 'billing-bridge',
        GALAXY_HUB_CALLER_CLIENT_ID: props.m2mClientId,
        GALAXY_HUB_CALLER_MODE: 'http',
        // The hub's completion delivery POSTs the signed result here (design ›
        // §5.4; the router dispatches the `callbacks` family robustly).
        GALAXY_HUB_CALLER_CALLBACK_URL: `${this.apiEndpoint}/callbacks/billing-bridge`,
        GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN: callbackHmacSecret.secretArn,
      },
      policyStatements: [
        // DSQL write on the shared cluster ONLY (the seed inserts/updates one
        // `hub_caller` row — design › §10: no Secrets Manager, no DynamoDB,
        // no VP, no queues; the receiver-secret ARN is a reference, never a
        // secret value). ICA-12: the `admin` role requires DbConnectAdmin.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const hubCallerSeedProvider = new cr.Provider(this, 'HubCallerSeedProvider', {
      onEventHandler: hubCallerSeedFunction,
    });
    new cdk.CustomResource(this, 'HubCallerSeed', {
      serviceToken: hubCallerSeedProvider.serviceToken,
      resourceType: 'Custom::GalaxyBillingBridgeHubCallerSeed',
      // Content trigger (board m-2078): re-invokes the idempotent hub_caller
      // seed when the bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(hubCallerSeedFunction.entry) },
    });

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: billingBridgeApi.api.apiEndpoint,
      description: 'Billing-bridge HTTP API endpoint (TMF666/678 shapes)',
    });
    new CfnOutput(this, 'IntakeQueueUrl', {
      value: intakeQueue.queueUrl,
      description: 'Billing-bridge async intake queue URL (the submitter sends here)',
    });
    new CfnOutput(this, 'IntakeQueueArn', {
      value: intakeQueue.queueArn,
      description: 'Billing-bridge async intake queue ARN',
    });
    new CfnOutput(this, 'SubmitterRoleArn', {
      value: submitterRole.roleArn,
      description:
        'Billing-bridge async submitter role ARN (the queue policy grants it sqs:SendMessage only — m-0329; ' +
        'the dev test harness assumes it, change 6 imports it)',
    });
    new CfnOutput(this, 'ApiFunctionRoleArn', {
      value: apiFunction.role!.roleArn,
      description: 'Billing-bridge API function execution role (the hub_caller seed references its secrets)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // inventory-sync / product-ordering / event-hub stacks.

    // APIG4 — the API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › D1). The authorizer
    // seam is deliberately unset; unauthenticated requests reach the Lambda
    // (stage-throttled 100 rps / 50 burst) and are rejected with a TMF 401.
    Validations.of(billingBridgeApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › D1); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50) ' +
        'and rejected with a TMF 401 in application code.',
    });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the consumer's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to the intake queue (the surface the
    // submitter writes to).
    Validations.of(intakeDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the intake ' +
        'queue, the surface the submitter writes to (design › §6/§10).',
    });

    // SMG4 — the receiver callback HMAC secret is a static placeholder (no
    // rotation target: it is not a rotatable RDS/Aurora secret, and the hub +
    // API function read the value as-is). Automatic rotation is out of scope
    // for the showcase; a human sets/rotates the value via Studio or the
    // console (galaxy-aws-deploy skill).
    Validations.of(callbackHmacSecret).acknowledge({
      id: 'AwsSolutions-SMG4',
      reason:
        'The receiver callback HMAC secret is a static placeholder secret (no rotation ' +
        'target - not a rotatable RDS/Aurora secret); the hub signs and the API ' +
        'function verifies the value as-is. Automatic rotation is out of scope for the ' +
        'showcase; a human sets/rotates it via Studio or the console (galaxy-aws-deploy ' +
        'skill; TM-IS-01).',
    });

    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    // IAM4 — the execution roles carry the standard AWS-managed CloudWatch Logs
    // policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege inline
    // statements (design › §10).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §10).';
    // IAM5 — the secret grants use a trailing wildcard (Secrets Manager ARNs
    // carry a random suffix), confined to the billing-bridge secret paths.
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/billing-bridge ' +
      'secret path (design › §10; TM-IS-01/04).';

    for (const fn of [migrationFunction, apiFunction, consumerFunction, sweeperFunction, hubCallerSeedFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API + consumer + sweeper
    // secret grants).
    for (const fn of [apiFunction, consumerFunction, sweeperFunction]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The CDK custom-resources Provider framework Lambdas + ServiceRoles are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    for (const provider of [migrationProvider, hubCallerSeedProvider]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}