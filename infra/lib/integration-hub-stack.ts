import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import * as cr from 'aws-cdk-lib/custom-resources';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The integration-hub stack (add-integration-hub task 7.2; design › §8.1/§8.2/
 * §8.4/§8.5): the system registry + generic connector hub. One HTTP API
 * (authorizer seam **unset** — handler-side auth, the delivered pattern) fronts
 * three surfaces — the TMF652/TMF640-shaped management API
 * (`/tmf-api/integrationHubManagement/v5`), the seam (`/invoke`, `/poll`) and
 * the callback receiver (`/callbacks/{systemId}`) — all wired to one router
 * Lambda. Per-route API Gateway throttling (F-07, design › §8.5) bounds the
 * unauthenticated cost of the lookup-before-auth callback ordering. Two
 * EventBridge Scheduler rules (1-minute cadence) drive the health sweeper and
 * the delivery sweeper. The DSQL migration custom resource applies the five
 * `hub_*` tables + async indexes; the DynamoDB correlation + rate-limit tables
 * and the OpenAPI S3 bucket complete the data plane.
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub → … →
 * IntegrationHub → IntegrationHubStub.
 *
 * **The `hub_caller` seed (D16 coordination point — wired after the
 * `change/add-inventory-sync` merge):** the seed custom resource registers
 * inventory-sync as an http-mode caller (its M2M client id from
 * ComponentIdentities, its callback URL + receiver-secret ARN as cross-stack
 * references from the InventorySync stack — design › §8.1/§8.2, D12). The
 * matching runtime wiring — the router/delivery-sweeper receiver-secret ARN
 * grants and `GALAXY_HUB_AUDIENCE_CLIENT_IDS` — is threaded through
 * {@link IntegrationHubStackProps.hubAudienceClientIds} /
 * `.receiverSecretArns} and wired in `bin/galaxy.ts`.
 */
export interface IntegrationHubStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME`. */
  readonly idempotencyTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — target of `IsAuthorized` (never a hand-built ARN). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/JWKS. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /**
   * The comma-joined caller M2M client ids (ComponentIdentities) —
   * `GALAXY_HUB_AUDIENCE_CLIENT_IDS`, the seam's M2M audience gate (design ›
   * D11: the hub API's audience includes the caller components' M2M client
   * ids). The first caller is inventory-sync (wired in `bin/galaxy.ts` after
   * the `change/add-inventory-sync` merge); further callers append theirs as
   * they onboard.
   */
  readonly hubAudienceClientIds: string;
  /**
   * The explicitly registered receiver-secret ARNs (design › D12/§8.2) — the
   * hub's `GetSecretValue` grant covers these in addition to the registry
   * namespace. The router (fast-path completion delivery, design › §4.4) and
   * the delivery sweeper (retry delivery) both sign with the caller's receiver
   * secret. The first entry is inventory-sync's receiver secret (the
   * `hub_caller` seed registers it); further callers append theirs.
   */
  readonly receiverSecretArns?: string[];
  /**
   * The first caller's M2M client id (ComponentIdentities — inventory-sync) —
   * the `hub_caller` seed's `client_id` (the seam's audience gate + the
   * `hub_caller` gate read this column; design › §3.1/§3.2 step 2).
   */
  readonly hubCallerClientId: string;
  /**
   * The first caller's receiver callback URL (the InventorySync API endpoint +
   * its `callbacks/inventory-sync` route) — the `hub_caller` seed's
   * `callback_url`: the hub's completion delivery POSTs the signed result
   * here (design › §4.4). A cross-stack reference from the InventorySync
   * stack (D12).
   */
  readonly hubCallerCallbackUrl: string;
  /**
   * The first caller's receiver-secret ARN (the InventorySync stack's
   * `galaxy/dev/inventory-sync/callback-hmac`) — the `hub_caller` seed's
   * `receiver_secret_arn` (design › §4.4/D12). The same ARN is passed in
   * {@link IntegrationHubStackProps.receiverSecretArns} for the
   * router/delivery-sweeper `GetSecretValue` grants.
   */
  readonly hubCallerReceiverSecretArn: string;
}

/** The deployed management API base path (contract › servers; TMF652 v5). */
const API_BASE = '/tmf-api/integrationHubManagement/v5';
/** The correlation store table (design › §2.2; pk `<systemId>#<externalRef>`, TTL `ttl`). */
const CORRELATION_TABLE = 'galaxy-hub-callback-correlation';
/** The per-system rate-limit token-bucket table (design › §2.2; pk `<systemId>`). */
const RATE_LIMIT_TABLE = 'galaxy-hub-rate-limit';
/** The OpenAPI upload bucket (design › §2.3). */
const OPENAPI_BUCKET = 'galaxy-dev-integration-hub-openapi';
/**
 * The hub-managed registry secret namespace (design › D12/§8.3):
 * `galaxy/dev/integration-hub/registry/<systemId>/<field>`. The hub's
 * `GetSecretValue` grant is scoped to this pattern (an entry referencing an
 * ARN outside it is rejected 400 — this keeps the grant expressible in IAM).
 */
const REGISTRY_SECRET_NAMESPACE = 'galaxy/dev/integration-hub/registry/';

export class IntegrationHubStack extends cdk.Stack {
  /**
   * The hub HTTP API endpoint — the consumers' `GALAXY_HUB_URL` (design ›
   * §8.1 output). A code-level exposure; the IntegrationHubStub stack consumes
   * it for the callback receiver URL.
   */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: IntegrationHubStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'integration-hub');

    const region = this.region;
    const account = this.account;
    const receiverSecretArns = props.receiverSecretArns ?? [];

    // --------------------------------------------------------------- tables
    // The completion/correlation store (design › §2.2; D3/ADR-0017). One item
    // per `(systemId, externalRef)`: pk `<systemId>#<externalRef>`, TTL `ttl`
    // (epoch seconds, `now + GALAXY_CORRELATION_TTL_DAYS`). On-demand. No GSI
    // (the delivery sweeper's 1-minute scan is trivial at showcase volumes —
    // documented trade-off).
    const correlationTable = new dynamodb.Table(this, 'CorrelationTable', {
      tableName: CORRELATION_TABLE,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: 'ttl',
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // The per-system rate-limit token bucket (design › §2.2; D9). pk
    // `<systemId>`; no TTL (a stale bucket refills from `lastRefill`).
    const rateLimitTable = new dynamodb.Table(this, 'RateLimitTable', {
      tableName: RATE_LIMIT_TABLE,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // ----------------------------------------------------------- S3 (openapi)
    // The OpenAPI upload store (design › §2.3): SSE (AWS-managed key), public
    // access blocked, versioning OFF (object keys are immutable per upload).
    // The router Lambda's execution role is the only writer/reader.
    const openapiBucket = new s3.Bucket(this, 'OpenApiBucket', {
      bucketName: OPENAPI_BUCKET,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      versioned: false,
      removalPolicy: RemovalPolicy.DESTROY,
      // Dev: destroy on stack delete (galaxy-aws-deploy skill).
      autoDeleteObjects: true,
    });

    // SSL-only enforcement (AwsSolutions-S10 remediated, matching the SQS
    // pattern in the event-hub / product-ordering stacks): deny any non-TLS
    // request. The router Lambda reads/writes over HTTPS, so this never blocks
    // a legitimate caller.
    openapiBucket.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['s3:*'],
        resources: [openapiBucket.bucketArn, `${openapiBucket.bucketArn}/*`],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // -------------------------------------------------------- hub HTTP API
    // The authorizer seam is deliberately UNSET (design › D11: handler-side
    // RS256/JWKS auth, so 401s keep the TMF `Error` body). The stage default
    // throttle is 100 rps / 200 burst and the per-route throttles implement
    // F-07 (design › §8.5): the callback receiver performs a DSQL lookup
    // BEFORE authentication, so an unauthenticated flood converts directly
    // into DSQL cost — the tightest route limit. The L2 HttpStage does not
    // expose per-route settings, so GalaxyHttpApi builds an L1 CfnStage here.
    const hubApi = new GalaxyHttpApi(this, 'IntegrationHubApi', {
      component: 'integration-hub',
      apiName: 'galaxy-dev-integration-hub',
      description: 'Galaxy integration-hub API (registry, mappings, onboarding, seam, callbacks)',
      throttle: { rateLimit: 100, burstLimit: 200 },
      routeThrottles: {
        // F-07 (design › §8.5): the receiver looks up the system before auth.
        'POST /callbacks/{systemId}': { rateLimit: 20, burstLimit: 40 },
        'POST /invoke': { rateLimit: 50, burstLimit: 100 },
        'POST /poll': { rateLimit: 50, burstLimit: 100 },
        [`ANY ${API_BASE}/{proxy+}`]: { rateLimit: 50, burstLimit: 100 },
      },
    });
    this.apiEndpoint = hubApi.api.apiEndpoint;

    // ------------------------------------------------------- router Lambda
    // One router Lambda fronts all three surfaces (design › §3.1: first-segment
    // routing over the 19 contract operations; per-route auth — Cognito JWT +
    // fail-closed Cedar for management, M2M bearer + `hub_caller` gate for the
    // seam, per-entry HMAC/OAuth for the receiver).
    const routerFunction = new GalaxyPythonFunction(this, 'RouterFunction', {
      component: 'integration-hub',
      entry: path.join(__dirname, '..', '..', 'services', 'integration-hub'),
      handler: 'integration_hub.router.handler',
      description: 'Galaxy integration-hub router (add-integration-hub)',
      memorySize: 512,
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern).
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE client (management users) + the
        // caller M2M client ids (the seam's M2M audience gate, design › D11).
        // The first caller is inventory-sync (wired in `bin/galaxy.ts`).
        GALAXY_AUTH_AUDIENCE: [props.webClientClientId, props.hubAudienceClientIds]
          .filter(Boolean)
          .join(','),
        GALAXY_HUB_AUDIENCE_CLIENT_IDS: props.hubAudienceClientIds,
        GALAXY_HUB_CORRELATION_TABLE: CORRELATION_TABLE,
        GALAXY_HUB_RATE_LIMIT_TABLE: RATE_LIMIT_TABLE,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        GALAXY_OPENAPI_BUCKET: OPENAPI_BUCKET,
        // JSONata evaluation guardrail (design › §3.6) + correlation TTL (§2.2).
        GALAXY_MAPPING_TIMEOUT_MS: '2000',
        GALAXY_CORRELATION_TTL_DAYS: '7',
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §8.2). ICA-12: the `admin` role requires DbConnectAdmin.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per management operation, on the
        // store's ACTUAL ARN (passed from the identity stack).
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // The two hub tables (design › §8.2: Get/Put/Update/Scan/Query). The
        // exactly-once completion is a conditional UpdateItem (no separate
        // ConditionCheckItem); the delivery sweeper's scan is Query/Scan.
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:Scan',
            'dynamodb:Query',
          ],
          resources: [correlationTable.tableArn, rateLimitTable.tableArn],
        }),
        // Powertools idempotency on the shared table: ALL FIVE verbs (the
        // m-0015 lesson — a missing verb 500s with AccessDenied at deploy
        // smoke; GetItem read, PutItem in-progress, UpdateItem success/
        // failure, ConditionCheckItem conditional writes, DeleteItem cleanup).
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:ConditionCheckItem',
            'dynamodb:DeleteItem',
          ],
          resources: [`arn:aws:dynamodb:${region}:${account}:table/${props.idempotencyTableName}`],
        }),
        // The OpenAPI upload bucket (design › §2.3): PutObject + GetObject on
        // the bucket and its objects.
        new iam.PolicyStatement({
          actions: ['s3:PutObject', 's3:GetObject'],
          resources: [openapiBucket.bucketArn, `${openapiBucket.bucketArn}/*`],
        }),
        // Registry auth + inbound callback secrets (design › D12/§8.3): scoped
        // to the hub-managed registry namespace. The trailing wildcard covers
        // `<systemId>/<field>-<random suffix>` (Secrets Manager ARNs carry a
        // random suffix). An entry referencing an ARN outside this namespace is
        // rejected 400 at save time — this keeps the grant expressible in IAM.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${REGISTRY_SECRET_NAMESPACE}*`,
          ],
        }),
        // Queue transport ONLY (F-02, design › §8.2): sqs:SendMessage +
        // events:PutEvents bounded to the `galaxy-*` namespace in this
        // account/region — exactly the destinations save-time validation
        // accepts (SQS queue ARN / EventBridge bus name matching `galaxy-*`).
        new iam.PolicyStatement({
          actions: ['sqs:SendMessage'],
          resources: [`arn:aws:sqs:${region}:${account}:galaxy-*`],
        }),
        new iam.PolicyStatement({
          actions: ['events:PutEvents'],
          resources: [`arn:aws:events:${region}:${account}:event-bus/galaxy-*`],
        }),
        // Receiver secrets for the fast-path completion delivery (design ›
        // §4.4/§8.2): the explicitly registered ARNs (D12). The first entry is
        // inventory-sync's receiver secret (the `hub_caller` seed registers
        // it); further callers append theirs.
        ...(receiverSecretArns.length > 0
          ? [
              new iam.PolicyStatement({
                actions: ['secretsmanager:GetSecretValue'],
                resources: receiverSecretArns,
              }),
            ]
          : []),
      ],
    });

    // Wire every surface to the one router Lambda (design › §3.1).
    const integration = new HttpLambdaIntegration('IntegrationHubIntegration', routerFunction);
    hubApi.api.addRoutes({ path: '/invoke', methods: [HttpMethod.POST], integration });
    hubApi.api.addRoutes({ path: '/poll', methods: [HttpMethod.POST], integration });
    hubApi.api.addRoutes({
      path: '/callbacks/{systemId}',
      methods: [HttpMethod.POST],
      integration,
    });
    hubApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    // ------------------------------------------------------ health sweeper
    // The scheduled health checker (design › §6, D10): a plain Lambda invoked
    // by EventBridge Scheduler rate(1 minute). Lists live entries due for a
    // check, GETs each health path through the SSRF guard (rate-limit exempt),
    // and records healthy/unhealthy. An unhealthy system never blocks calls.
    const healthSweeperFunction = new GalaxyPythonFunction(this, 'HealthSweeperFunction', {
      component: 'integration-hub',
      entry: path.join(__dirname, '..', '..', 'services', 'integration-hub'),
      handler: 'integration_hub.health.handler',
      description: 'Galaxy integration-hub health sweeper (add-integration-hub)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // DSQL read + single-row update on `hub_system` (design › §8.2). DSQL
        // IAM is cluster-scoped; the connection uses the `admin` role (ICA-12).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // Registry namespace only — health checks use the entry's auth config
        // (design › §8.2). No receiver secrets, no VP, no DynamoDB.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${REGISTRY_SECRET_NAMESPACE}*`,
          ],
        }),
      ],
    });
    const healthTarget = new LambdaInvoke(healthSweeperFunction);
    new scheduler.Schedule(this, 'HealthSweeperSchedule', {
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(1)),
      target: healthTarget,
    });

    // ----------------------------------------------------- delivery sweeper
    // The scheduled completion redelivery (design › §4.4): a plain Lambda
    // invoked by EventBridge Scheduler rate(1 minute). Scans undelivered
    // completions (`state='completed' AND delivered=false AND
    // nextAttemptAt<=now`), retries the signed POST with bounded backoff
    // (initial 60 s, coefficient 2, cap 30 min, max 10 attempts), then emits
    // `HubDeliveryExhausted` and leaves the row for audit (TTL bounds it).
    //
    // Resolving the caller's `hub_caller` row (callback URL +
    // receiver-secret ARN) for each retry requires a DSQL read (design ›
    // §4.4) — the design now documents both the DSQL grant (§8.2) and the
    // `GALAXY_DSQL_HOST`/`GALAXY_DSQL_REGION`/`GALAXY_DSQL_USER` env below
    // (§8.4, commit cb4c075; board m-0343 item 1 fixed here). Without the
    // three env vars the default DSQL provider raises
    // 'GALAXY_DSQL_HOST is required for default DSQL access' and the
    // http-mode retry path fails.
    const deliverySweeperFunction = new GalaxyPythonFunction(this, 'DeliverySweeperFunction', {
      component: 'integration-hub',
      entry: path.join(__dirname, '..', '..', 'services', 'integration-hub'),
      handler: 'integration_hub.delivery.handler',
      description: 'Galaxy integration-hub delivery sweeper (add-integration-hub)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_HUB_CORRELATION_TABLE: CORRELATION_TABLE,
        // DSQL IAM-auth connection (design › §8.4; the delivered pattern —
        // user `admin`, ICA-12): the http-mode retry resolves the caller's
        // `hub_caller` row via the default provider (design › §4.4).
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // Delivery backoff bounds (design › §4.4).
        GALAXY_DELIVERY_BACKOFF_INITIAL_S: '60',
        GALAXY_DELIVERY_BACKOFF_MAX_S: '1800',
        GALAXY_DELIVERY_MAX_ATTEMPTS: '10',
      },
      policyStatements: [
        // The correlation table: scan undelivered + update the row (design ›
        // §8.2). GetItem for the point read, UpdateItem for the delivery
        // bookkeeping, Scan/Query for the sweeper's filter scan.
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:UpdateItem',
            'dynamodb:Scan',
            'dynamodb:Query',
          ],
          resources: [correlationTable.tableArn],
        }),
        // DSQL read to resolve the caller's `hub_caller` row (callback URL +
        // receiver-secret ARN) for each retry (design › §4.4; grant documented
        // in §8.2, env in §8.4 — board m-0343 item 1).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // Receiver secrets ONLY (design › §8.2): the explicitly registered
        // ARNs (D12) — the first is inventory-sync's receiver secret (the
        // `hub_caller` seed registers it).
        ...(receiverSecretArns.length > 0
          ? [
              new iam.PolicyStatement({
                actions: ['secretsmanager:GetSecretValue'],
                resources: receiverSecretArns,
              }),
            ]
          : []),
      ],
    });
    const deliveryTarget = new LambdaInvoke(deliverySweeperFunction);
    new scheduler.Schedule(this, 'DeliverySweeperSchedule', {
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(1)),
      target: deliveryTarget,
    });

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled integration-hub migrations (hub_system,
    // hub_system_version, hub_mapping, hub_openapi, hub_caller + their async
    // indexes) — byte-identical copies of `services/integration-hub/migrations/`
    // (parity-tested in the lambda package and in jest). Idempotent
    // (`schema_migrations` ledger). DSQL admin connect only.
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'integration-hub',
      entry: path.join(__dirname, '..', 'lambda', 'integration-hub-migrations'),
      handler: 'galaxy_integration_hub_migrations.handler.lambda_handler',
      description: 'Galaxy integration-hub DSQL migration custom resource (add-integration-hub)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const migrationProvider = new cr.Provider(this, 'MigrationProvider', {
      onEventHandler: migrationFunction,
    });
    // The migration custom resource applies the hub_* DDL + async indexes. The
    // `hub_caller` seed below carries an explicit CFN dependency on this
    // resource (the `hub_caller` table must exist before the seed inserts its
    // row), mirroring the identity/event-hub stacks.
    const migrationResource = new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyIntegrationHubMigrations',
      // No properties: the migration set is bundled in the asset, so CFN never
      // re-invokes this resource on a no-change re-deploy (idempotent).
      properties: {},
    });

    // ------------------------------------------------- hub_caller seed (CR)
    // The `hub_caller` seed registers inventory-sync as an http-mode caller
    // (D16 coordination point — wired after change/add-inventory-sync merged):
    //   { component: 'inventory-sync', client_id: <its M2M client id>,
    //     mode: 'http', callback_url: <InventorySync API endpoint + its
    //     callbacks/inventory-sync route>, receiver_secret_arn: <the
    //     InventorySync stack's galaxy/dev/inventory-sync/callback-hmac>,
    //     enabled: true }
    // The client id comes from ComponentIdentities; the callback URL and the
    // receiver-secret ARN are cross-stack references from the InventorySync
    // stack (design › §8.1/§8.2, D12 — the same ARN is threaded through
    // `receiverSecretArns` for the router/delivery-sweeper GetSecretValue
    // grants). The seed Lambda upserts the row (ON CONFLICT (component) DO
    // UPDATE), so a re-deploy keeps it in sync with the stack outputs; it
    // depends on the migrations CR (the `hub_caller` table must exist first).
    // Change 6 adds the orchestration durable row (additive seed + grant edit).
    const seedFunction = new GalaxyPythonFunction(this, 'HubCallerSeedFunction', {
      component: 'integration-hub',
      entry: path.join(__dirname, '..', 'lambda', 'integration-hub-seed'),
      handler: 'galaxy_integration_hub_seed.handler.lambda_handler',
      description: 'Galaxy integration-hub hub_caller seed custom resource (add-integration-hub)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_HUB_CALLER_COMPONENT: 'inventory-sync',
        GALAXY_HUB_CALLER_CLIENT_ID: props.hubCallerClientId,
        GALAXY_HUB_CALLER_MODE: 'http',
        GALAXY_HUB_CALLER_CALLBACK_URL: props.hubCallerCallbackUrl,
        GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN: props.hubCallerReceiverSecretArn,
      },
      policyStatements: [
        // DSQL write on the shared cluster ONLY (the seed inserts/updates one
        // `hub_caller` row — design › §8.2: no Secrets Manager, no DynamoDB,
        // no VP, no queues; the receiver-secret ARN is a reference, never a
        // secret value). ICA-12: the `admin` role requires DbConnectAdmin.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
      ],
    });
    const seedProvider = new cr.Provider(this, 'HubCallerSeedProvider', {
      onEventHandler: seedFunction,
    });
    const seedResource = new cdk.CustomResource(this, 'HubCallerSeed', {
      serviceToken: seedProvider.serviceToken,
      resourceType: 'Custom::GalaxyIntegrationHubCallerSeed',
      properties: {},
    });
    // The `hub_caller` table must exist before the seed inserts its row.
    seedResource.node.addDependency(migrationResource);

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiUrl', {
      value: hubApi.api.apiEndpoint,
      description: 'Integration-hub HTTP API endpoint (the consumers\' GALAXY_HUB_URL)',
    });
    new CfnOutput(this, 'OpenApiBucketName', {
      value: openapiBucket.bucketName,
      description: 'Integration-hub OpenAPI upload bucket',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons). Every finding here is
    // either a by-design choice for this showcase change (recorded in the
    // design / threat model) or a CDK custom-resources framework internal that
    // Galaxy does not control.

    // APIG4 — the hub API authenticates in the handler (handler-side JWT/M2M/
    // HMAC per route, design › D11), not at the gateway. The authorizer seam is
    // deliberately unset; unauthenticated requests are throttled at the stage +
    // per route (F-07) and rejected with a TMF 401 in application code.
    Validations.of(hubApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side auth (Cognito JWT + fail-closed Cedar for management, M2M bearer + ' +
        'hub_caller gate for the seam, per-entry HMAC/OAuth for the receiver; design › D11) is ' +
        'the decided mechanism; the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (100/200) and per route (F-07, ' +
        'design › §8.5) and rejected with a TMF 401 in application code.',
    });

    // DDB3 — PITR off in dev (galaxy-aws-deploy skill). The correlation table
    // holds TTL-bounded completion rows; the rate-limit table holds
    // configuration-shaped token buckets. Neither is a durable record.
    const ddb3Reason =
      'Point-in-time Recovery is off in dev (galaxy-aws-deploy skill); the correlation table ' +
      'holds TTL-bounded completion rows and the rate-limit table holds configuration-shaped ' +
      'token buckets — neither is a durable record.';
    Validations.of(correlationTable).acknowledge({ id: 'AwsSolutions-DDB3', reason: ddb3Reason });
    Validations.of(rateLimitTable).acknowledge({ id: 'AwsSolutions-DDB3', reason: ddb3Reason });

    // S1 — server access logs are off on the OpenAPI upload bucket. It holds
    // uploaded OpenAPI descriptions (not customer data) for a dev showcase; the
    // design (§2.3) does not require access logs, and S3 access logs must target
    // a SEPARATE bucket, which would itself trip S1 (a log bucket cannot log to
    // itself) — so a second bucket + a suppression would be needed for no
    // showcase value. SSL-only enforcement (S10) IS remediated above.
    Validations.of(openapiBucket).acknowledge({
      id: 'AwsSolutions-S1',
      reason:
        'The OpenAPI upload bucket holds uploaded OpenAPI descriptions (not customer data) for ' +
        'a dev showcase; design §2.3 does not require server access logs. S3 access logs must ' +
        'target a separate bucket, which would itself trip S1 (a log bucket cannot log to ' +
        'itself), so enabling them would add a second bucket + a suppression for no showcase ' +
        'value. SSL-only enforcement (AwsSolutions-S10) is remediated via a deny policy.',
    });

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy does ' +
      'not target.';
    // IAM4 — the execution roles carry the standard AWS-managed CloudWatch Logs
    // policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege inline
    // statements (design › §8.2).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §8.2).';
    // IAM5 — the router + health-sweeper roles carry the registry-secret
    // namespace wildcard (Secrets Manager ARNs carry a random suffix, confined
    // to the galaxy/dev/integration-hub/registry path) and the router role the
    // `galaxy-*` queue/bus namespace wildcards (the F-02-scoped queue-transport
    // destinations — the wildcard IS the least-privilege namespace, design ›
    // §8.2).
    const iam5Reason =
      'The wildcard is the least-privilege namespace: the registry-secret grant is confined to ' +
      'the galaxy/dev/integration-hub/registry path (Secrets Manager ARNs carry a random ' +
      'suffix); the queue-transport grants are bounded to the galaxy-* SQS/EventBridge ' +
      'namespace in this account/region — exactly the destinations save-time validation ' +
      'accepts (F-02, design › §8.2).';

    for (const fn of [
      routerFunction,
      healthSweeperFunction,
      deliverySweeperFunction,
      migrationFunction,
      seedFunction,
    ]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (router + health-sweeper roles).
    for (const fn of [routerFunction, healthSweeperFunction]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The EventBridge Scheduler target roles (SchedulerRoleForTarget-<hash>)
    // grant lambda:InvokeFunction on the function ARN with a version/alias
    // suffix (:<name>:*) — the trailing wildcard is how Scheduler targets a
    // function version, not an over-broad grant (aws-cdk-lib
    // aws-scheduler-targets LambdaInvoke internal role). This stack has two
    // scheduler targets (health + delivery); both roles are stack children.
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

    // The CDK custom-resources Provider framework Lambdas (framework-onEvent)
    // and their ServiceRoles are CDK internals Galaxy does not control: the
    // framework runtime (L1), its AWS-managed policy (IAM4), and its
    // invoke/response policy wildcards (IAM5) are all set by aws-cdk-lib's
    // custom-resources module.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}