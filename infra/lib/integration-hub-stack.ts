import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as apigwv2 from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The integration-hub stack (add-integration-hub task 7.2; design › §8.1/§8.2/
 * §8.4/§8.5): the system registry + generic connector hub. One HTTP API
 * (authorizer seam **unset** — handler-side auth, the delivered pattern) fronts
 * four surfaces — the TMF652/TMF640-shaped management API
 * (`/tmf-api/integrationHubManagement/v5`), the seam (`/invoke`, `/poll`), the
 * callback receiver (`/callbacks/{systemId}`) and — add-appointment-flowback
 * task 8.3 — the inbound notification ingress (`/notifications/{systemId}`) —
 * all wired to one router Lambda. Per-route API Gateway throttling (F-07,
 * design › §8.5) bounds the unauthenticated cost of the lookup-before-auth
 * callback ordering. Two EventBridge Scheduler rules (1-minute cadence) drive
 * the health sweeper and the delivery sweeper. The DSQL migration custom
 * resource applies the `hub_*` tables + async indexes; the DynamoDB
 * correlation + rate-limit tables and the OpenAPI S3 bucket complete the data
 * plane.
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub → … →
 * InventorySync → IntegrationHub → HubSeed → IntegrationHubStub.
 *
 * **The `hub_caller` seed (D16 coordination point) lives in the standalone
 * {@link HubSeedStack} (`Galaxy-dev-HubSeed`), NOT here** (board m-0744
 * red-flag → m-0745 factory arbitration): the seed references the
 * InventorySync stack's callback URL + receiver-secret ARN, and task 10.3's
 * seam flip references this stack's API output from InventorySync — keeping
 * the seed here would form a CFN stack cycle. This stack keeps the seed's
 * runtime wiring: the router/delivery-sweeper receiver-secret grants and
 * `GALAXY_HUB_AUDIENCE_CLIENT_IDS` ({@link
 * IntegrationHubStackProps.hubAudienceClientIds}). The receiver-secret
 * grants are DETERMINISTIC ARN strings built from this stack's
 * account/region + the secret-name constant — NOT cross-stack references
 * (board m-0749 RR-01 → m-0751 re-arbitration): a reference here would be
 * an IntegrationHub → InventorySync edge, and task 10.3's seam flip adds
 * the reverse InventorySync → IntegrationHub edge — a cycle CFN rejects.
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
   * The orchestration M2M client id (ComponentIdentities PUBLISHER_REGISTRY,
   * add-orchestration task 7.1; design › Migration Plan 5). When set, this
   * stack adds THREE additive entries:
   *  1. the `hub_caller` seed row for orchestration with `mode='durable'`
   *     (the delivered ADR-0017 registry; the hub then honors `callbackId`
   *     and completes durable waits) — `function_arn` is the orchestration
   *     plan-item function ARN ({@link
   *     ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}, deterministic string);
   *  2. the TM-ORCH-03 cross-stack grant: the router (hub) execution role
   *     gains `lambda:SendDurableExecutionCallbackSuccess` +
   *     `lambda:SendDurableExecutionCallbackFailure` on the orchestration
   *     plan-item function ARN ONLY — no wildcard, no other function, no
   *     `lambda:InvokeFunction`. A deterministic ARN string, NOT a
   *     cross-stack token reference (board m-0751 precedent): Orchestration
   *     consumes this stack's API endpoint as its `GALAXY_HUB_URL`, so a
   *     token reference here would close a CFN cycle;
   *  3. add-capability-registry task 1.8: the named-`Client` Cedar policy
   *     `name/orchestrationCapabilityResolution` permitting only this M2M
   *     client the `resolveCapability` action (design › §10.2).
   * The orchestration client id must ALSO be included in
   * {@link hubAudienceClientIds} (wired in `bin/galaxy.ts`) or its /invoke
   * tokens fail the audience gate.
   */
  readonly orchestrationM2mClientId?: string;
  /**
   * The integration-hub publisher M2M client id (ComponentIdentities
   * PUBLISHER_REGISTRY, add-appointment-flowback task 8.1; design › Security
   * and IAM › item 2). Interpolated into the `name/integrationHubPublishBinding`
   * Cedar policy — the hub can publish ONLY as its own source
   * (`context.sourceComponent == "integration-hub"`, TM-01). Placed in THIS
   * stack (it already depends on ComponentIdentities — no cycle; the m-1333
   * lesson).
   */
  readonly integrationHubPublisherClientId: string;
  /**
   * The event-hub publish-boundary URL (EventHub output, add-appointment-
   * flowback task 8.1/8.3; design › Configuration) — the router's
   * `GALAXY_HUB_PUBLISH_URL` (the HubPublisher's target; ADR-0001: the hub
   * publish boundary is the only write path to the bus).
   */
  readonly hubPublishUrl: string;
  /**
   * The client-credentials token endpoint (Identity, add-appointment-flowback
   * task 8.3; design › Configuration) — the router's
   * `GALAXY_AUTH_TOKEN_ENDPOINT` (the `integration_hub.m2m` token exchange).
   */
  readonly authTokenEndpoint: string;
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
/**
 * The caller receiver-secret namespace (design › D12/§8.2; board m-0749
 * RR-01 → m-0751): inventory-sync's receiver secret
 * `galaxy/dev/inventory-sync/callback-hmac` (created by the InventorySync
 * stack, `CALLBACK_HMAC_SECRET_NAME` there). The router/delivery-sweeper
 * `GetSecretValue` grant for the completion delivery is a DETERMINISTIC ARN
 * built from this stack's account/region + this constant — NOT a cross-stack
 * reference to the InventorySync secret export: that edge plus task 10.3's
 * flip edge (InventorySync GALAXY_HUB_URL from this stack's apiUrl output)
 * would form a CFN stack cycle. The trailing wildcard covers the random
 * suffix Secrets Manager appends (same pattern as the `galaxy-*` queue
 * grants). Future callers append their own deterministic namespace pattern
 * here — never a cross-stack reference.
 */
const RECEIVER_SECRET_NAMESPACES = [
  'galaxy/dev/inventory-sync/callback-hmac',
  'galaxy/dev/billing-bridge/callback-hmac',
] as const;

/**
 * The hub's dedicated M2M publisher client secret (add-appointment-flowback
 * task 8.1; design › Security and IAM — the hub becomes an event producer).
 * Provisioned by the ComponentIdentities registry (ADR-0004; the client is
 * bound to `sourceComponent == "integration-hub"` only via the
 * `integrationHubPublishBinding` Cedar policy). The router role's
 * `GetSecretValue` scope is confined to this path (the trailing wildcard
 * covers the random suffix Secrets Manager appends — the delivered
 * billing-bridge-scoping pattern).
 */
const HUB_M2M_SECRET_NAME = 'galaxy/dev/integration-hub/m2m-client-secret';

/**
 * The orchestration plan-item durable function's explicit Lambda name
 * (add-orchestration task 7.1; design › Security and IAM, TM-ORCH-03).
 * Galaxy-dev-Orchestration pins the SAME name on its plan-item function
 * (`functionName`), so this stack can build the hub's
 * `lambda:SendDurableExecutionCallbackSuccess/Failure` grant resource as the
 * DETERMINISTIC ARN `arn:aws:lambda:<region>:<account>:function:<this name>`
 * — the board m-0751 precedent (deterministic ARN strings, never
 * cross-stack references): a token reference to the Orchestration stack
 * would close a CFN cycle, because Orchestration consumes this stack's API
 * endpoint as the plan-item's `GALAXY_HUB_URL` (design › Configuration).
 * The grant is ARN-only — no wildcard, no other function, and NO
 * `lambda:InvokeFunction` (TM-ORCH-03).
 */
export const ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME = 'galaxy-dev-orchestration-plan-item';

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

    // The CDK custom-resources Provider framework Lambdas (framework-onEvent)
    // and their ServiceRoles are CDK internals Galaxy does not control: the
    // framework runtime (L1), its AWS-managed policy (IAM4), and its
    // invoke/response policy wildcards (IAM5) are all set by aws-cdk-lib's
    // custom-resources module. (Defined early — the orchestration hub_caller
    // seed block below acknowledges its provider with the same reason.)
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';

    // -------------------------------------------------------- Cedar policies
    // add-appointment-flowback task 8.1 (design › Security and IAM › item 2):
    // the additive `name/integrationHubPublishBinding` policy in the EXISTING
    // policy store — the billing-bridge precedent verbatim in shape. The hub
    // becomes an event producer for the first time (the notification ingress
    // publishes the two appointment event types); the permit pins the hub's
    // dedicated publisher client to `sourceComponent == "integration-hub"`, so
    // the hub can publish ONLY as its own source (the publish boundary's
    // caller↔component binding, TM-01 — no other Client principal can publish
    // as this component; the delivered `adminFullAccess` blanket requires
    // `principal is User` and never covers M2M). Placed in THIS stack: it
    // already depends on ComponentIdentities (the client-id token), so there
    // is no cycle (the m-1333 lesson — a policy referencing a client id from a
    // stack ComponentIdentities depends on would close one).
    const integrationHubPublishBindingStatement =
      `permit(principal == Client::"${props.integrationHubPublisherClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "integration-hub" };';

    new verifiedpermissions.CfnPolicy(this, 'IntegrationHubPublishBinding', {
      policyStoreId: props.policyStoreId,
      // The Verified Permissions API requires the `name/` prefix (ICA fix).
      name: 'name/integrationHubPublishBinding',
      definition: { static: { statement: integrationHubPublishBindingStatement } },
    });

    // add-capability-registry task 1.8 (design › §10.2; threat-model S-3/E-1/
    // V-2): the additive named-`Client` Cedar policy in the EXISTING policy
    // store, emitted ONLY when `props.orchestrationM2mClientId` is set — the
    // same pattern as the publish binding above. It permits ONLY orchestration's
    // M2M client to call the resolution query (`resolveCapability`);
    // orchestration cannot read or mutate routing configuration, and no other
    // M2M client or User is granted the action. It references the already-passed
    // stack prop verbatim (this stack already depends on ComponentIdentities —
    // no new stack edge, no CFN cycle; board m-1333). No other resource, IAM
    // grant or secret is added.
    if (props.orchestrationM2mClientId) {
      const orchestrationCapabilityResolutionStatement =
        `permit(principal == Client::"${props.orchestrationM2mClientId}", ` +
        'action == GalaxyIdentity::Action::"resolveCapability", resource);';

      new verifiedpermissions.CfnPolicy(this, 'OrchestrationCapabilityResolution', {
        policyStoreId: props.policyStoreId,
        // The Verified Permissions API requires the `name/` prefix (ICA fix).
        name: 'name/orchestrationCapabilityResolution',
        definition: { static: { statement: orchestrationCapabilityResolutionStatement } },
      });
    }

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
    //
    // TM-ORCH-03 (add-orchestration task 7.1; design › Security and IAM): when
    // the orchestration caller is configured, the router role gains
    // SendDurableExecutionCallbackSuccess/Failure on the orchestration
    // plan-item function's durable-execution resources ONLY — a DETERMINISTIC
    // ARN string (board m-0751 precedent; a cross-stack token reference would
    // close a CFN cycle because Orchestration consumes this stack's API
    // endpoint as its GALAXY_HUB_URL). No other function, no
    // lambda:InvokeFunction. Without it the hub's durable-completion path
    // (ADR-0017 `durable` mode) fails at runtime.
    //
    // This is the BARE function ARN — the hub_caller registry row's caller
    // function (seeded below). The IAM GRANT resource is the version/path-
    // wildcard form (`${...}:*`, applied at the grant site): the callback the
    // hub sends targets the VERSION-QUALIFIED durable execution
    // (`function:<name>:<version>/durable-execution/<execution>/<callback>` —
    // the execution is started via the plan-item's `live` alias, which resolves
    // to a version that changes on every deploy), so the bare ARN does NOT
    // match it — IAM exact-match fails (AccessDeniedException), the hub's
    // /invoke 500s, and the item falls out. Found in the 10.2 smoke after the
    // m-1269 fix (1101c73a) made the callback synchronous (before it, the
    // callback was never sent, so the grant was never exercised). The `:*`
    // wildcard is scoped to the plan-item function's NAME — it cannot reach any
    // other function — preserving the design's "plan-item function ONLY" intent.
    const orchestrationPlanItemFunctionArn = props.orchestrationM2mClientId
      ? `arn:aws:lambda:${region}:${account}:function:${ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}`
      : undefined;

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
        // add-appointment-flowback (design › Configuration): the hub's event-
        // producer identity — the notification ingress publishes through the
        // hub publish boundary (ADR-0001) with the dedicated M2M client
        // (ComponentIdentities registry; the client SECRET stays in Secrets
        // Manager — read at run time by integration_hub.m2m, never an env var).
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_M2M_CLIENT_ID: props.integrationHubPublisherClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: HUB_M2M_SECRET_NAME,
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
        // §4.4/§8.2): the caller receiver-secret namespace as a DETERMINISTIC
        // ARN (board m-0751) — NOT a cross-stack reference to the
        // InventorySync secret export (that edge + task 10.3's flip edge
        // would form a CFN stack cycle). The wildcard covers the random
        // suffix Secrets Manager appends.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: RECEIVER_SECRET_NAMESPACES.map(
            (ns) => `arn:aws:secretsmanager:${region}:${account}:secret:${ns}-*`,
          ),
        }),
        // The hub's dedicated M2M publisher secret (add-appointment-flowback
        // task 8.1; design › Security and IAM): the notification ingress's
        // HubPublisher reads it at run time for the token exchange. The
        // wildcard is confined to the integration-hub publisher-secret path
        // (Secrets Manager ARNs carry a random suffix — the delivered
        // billing-bridge-scoping pattern).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${HUB_M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });

    // TM-ORCH-03 (add-orchestration task 7.1; design › Security and IAM,
    // pinned): the hub's durable-completion path (ADR-0017 `durable` mode)
    // calls SendDurableExecutionCallbackSuccess/Failure on the orchestration
    // plan-item function, so the hub's (router's) execution role holds
    // EXACTLY those two actions on the orchestration plan-item function's
    // durable-execution resources ONLY — no other function, no
    // `lambda:InvokeFunction`. The resource is the function ARN with a
    // version/path wildcard (`:*`) because the callback targets the
    // version-qualified durable execution (see the ARN definition above).
    // The ARN is a DETERMINISTIC string (board m-0751 precedent): a
    // cross-stack token reference would close a CFN cycle, because
    // Orchestration consumes this stack's API endpoint as its GALAXY_HUB_URL.
    // Without this grant the durable-completion path fails at runtime;
    // without the ARN pin it is over-scoped.
    if (orchestrationPlanItemFunctionArn && routerFunction.role) {
      // The router carries explicit policyStatements, so GalaxyPythonFunction
      // created an explicit iam.Role (typed IRole on the Function base — the
      // cast is safe: the role is this stack's own construct).
      (routerFunction.role as iam.Role).addToPolicy(
        new iam.PolicyStatement({
          actions: [
            'lambda:SendDurableExecutionCallbackSuccess',
            'lambda:SendDurableExecutionCallbackFailure',
          ],
          // The version/path wildcard (`:*`) is REQUIRED: the callback targets
          // the version-qualified durable execution
          // (`function:<name>:<version>/durable-execution/<execution>/<callback>`),
          // and the version changes on every deploy (the `live` alias resolves
          // to a new version) — the bare ARN would not match it (IAM
          // exact-match → AccessDeniedException → the hub's /invoke 500s → the
          // item falls out; found in the 10.2 smoke after m-1269 made the
          // callback synchronous). Scoped to the plan-item function's NAME —
          // it cannot reach any other function.
          resources: [`${orchestrationPlanItemFunctionArn}:*`],
        }),
      );
    }

    // Wire every surface to the one router Lambda (design › §3.1).
    const integration = new HttpLambdaIntegration('IntegrationHubIntegration', routerFunction);
    hubApi.api.addRoutes({ path: '/invoke', methods: [HttpMethod.POST], integration });
    hubApi.api.addRoutes({ path: '/poll', methods: [HttpMethod.POST], integration });
    hubApi.api.addRoutes({
      path: '/callbacks/{systemId}',
      methods: [HttpMethod.POST],
      integration,
    });
    // add-appointment-flowback task 8.3 (design › LLD Entry 1): the inbound
    // notification ingress — `POST /notifications/{systemId}` on the SAME
    // router Lambda (the router dispatches on the first segment; the route
    // reuses the callback receiver's per-entry verification config through the
    // shared helper — no second auth implementation). Payload limit default;
    // NO per-route throttle (the 6.3 outcome chose the documented-posture:
    // parity with the delivered callback receiver, the stage default throttle
    // 100/200 is the backstop, floods observable via `hub_notification` —
    // services/integration-hub/README.md › tm-2 posture).
    hubApi.api.addRoutes({
      path: '/notifications/{systemId}',
      methods: [HttpMethod.POST],
      integration,
    });
    hubApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    // Order the L1 stage AFTER every route (F-07 deploy fix, 2026-12-08).
    // The routeThrottles path builds the $default stage as an L1 CfnStage
    // carrying RouteSettings; CreateStage VALIDATES its route keys against
    // the API's routes at creation time, and CFN creates the stage and the
    // routes in parallel — the first deploy raced and failed with
    // "Unable to find Route by key POST /invoke within the provided
    // RouteSettings". Depending on every CfnRoute guarantees the keys exist
    // when CreateStage runs (autoDeploy then redeploys cleanly).
    for (const child of hubApi.api.node.findAll()) {
      if (child instanceof apigwv2.CfnRoute) {
        (hubApi.stage as apigwv2.CfnStage).node.addDependency(child);
      }
    }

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
        // Receiver secrets ONLY (design › §8.2): the caller receiver-secret
        // namespace as a DETERMINISTIC ARN (board m-0751 — not a cross-stack
        // reference; see the router's grant for the cycle rationale).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: RECEIVER_SECRET_NAMESPACES.map(
            (ns) => `arn:aws:secretsmanager:${region}:${account}:secret:${ns}-*`,
          ),
        }),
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
    // The migration custom resource applies the hub_* DDL + async indexes.
    // The `hub_caller` seed lives in the standalone HubSeed stack (board
    // m-0744 → m-0745 arbitration); `bin/galaxy.ts` wires a stack-level
    // dependency HubSeed → IntegrationHub, so the migrations CR completes
    // before the seed runs (the `hub_caller` table must exist first).
    const migrationsResource = new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyIntegrationHubMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // ------------------------------------- orchestration hub_caller seed (CR)
    // add-orchestration task 7.1 (design › Migration Plan 5): the `hub_caller`
    // row for orchestration with `mode='durable'` (the delivered ADR-0017
    // registry; the hub then honors `callbackId` and completes durable waits):
    //   { component: 'orchestration', client_id: <its M2M client id>,
    //     mode: 'durable', function_arn: <the orchestration plan-item
    //     function ARN>, enabled: true }
    // The seed reuses the delivered integration-hub-seed asset (env-driven
    // UPSERT — a re-deploy keeps the row in sync). The durable mode requires
    // `function_arn` (the delivered seed asset validates it); it is the
    // DETERMINISTIC plan-item ARN (board m-0751 precedent — no cross-stack
    // token reference, which would close a CFN cycle). The seed Lambda never
    // handles a secret VALUE: its execution role is DSQL-connect-only.
    //
    // Ordering: the `hub_caller` table is created by the migrations CR above —
    // the explicit dependency below orders the seed after it (CFN creates
    // resources in parallel otherwise).
    if (props.orchestrationM2mClientId && orchestrationPlanItemFunctionArn) {
      const orchestrationSeedFunction = new GalaxyPythonFunction(
        this,
        'OrchestrationHubCallerSeedFunction',
        {
          component: 'integration-hub',
          entry: path.join(__dirname, '..', 'lambda', 'integration-hub-seed'),
          handler: 'galaxy_integration_hub_seed.handler.lambda_handler',
          description:
            'Galaxy orchestration hub_caller seed custom resource (add-orchestration task 7.1)',
          timeout: Duration.minutes(5),
          environment: {
            GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
            GALAXY_DSQL_REGION: region,
            GALAXY_DSQL_USER: 'admin',
            GALAXY_HUB_CALLER_COMPONENT: 'orchestration',
            GALAXY_HUB_CALLER_CLIENT_ID: props.orchestrationM2mClientId,
            GALAXY_HUB_CALLER_MODE: 'durable',
            GALAXY_HUB_CALLER_FUNCTION_ARN: orchestrationPlanItemFunctionArn,
          },
          policyStatements: [
            // DSQL write on the shared cluster ONLY (the seed inserts/updates
            // one `hub_caller` row — no Secrets Manager, no DynamoDB, no VP,
            // no queues). ICA-12: the `admin` role requires DbConnectAdmin.
            new iam.PolicyStatement({
              actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
              resources: [props.dsqlClusterArn],
            }),
          ],
        },
      );
      const orchestrationSeedProvider = new cr.Provider(this, 'OrchestrationHubCallerSeedProvider', {
        onEventHandler: orchestrationSeedFunction,
      });
      const orchestrationSeedResource = new cdk.CustomResource(this, 'OrchestrationHubCallerSeed', {
        serviceToken: orchestrationSeedProvider.serviceToken,
        resourceType: 'Custom::GalaxyOrchestrationHubCallerSeed',
        // Content trigger (board m-2078): re-invokes the idempotent hub_caller
        // seed when the bundled seed set changes (see the Migrations CR above).
        properties: { contentHash: bundledContentHash(orchestrationSeedFunction.entry) },
      });
      // The `hub_caller` table is created by the migrations CR above.
      orchestrationSeedResource.node.addDependency(migrationsResource);
      // cdk-nag acknowledgments for the seed function + provider (the same
      // written reasons the HubSeed stack carries for its seed).
      Validations.of(orchestrationSeedFunction).acknowledge({
        id: 'AwsSolutions-L1',
        reason:
          'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
          'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
          'does not target.',
      });
      if (orchestrationSeedFunction.role) {
        Validations.of(orchestrationSeedFunction.role).acknowledge({
          id: 'AwsSolutions-IAM4',
          reason:
            'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
            '(CloudWatch Logs write only), the standard minimal Lambda role, plus the scoped ' +
            'DSQL-connect inline statement (design › §8.2).',
        });
      }
      Validations.of(orchestrationSeedProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(orchestrationSeedProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(orchestrationSeedProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }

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
    // to the galaxy/dev/integration-hub/registry path), the router + delivery-
    // sweeper roles the caller receiver-secret namespace wildcard (board m-0751:
    // a deterministic ARN, not a cross-stack reference), the router role the
    // hub publisher-secret path wildcard (add-appointment-flowback task 8.1 —
    // confined to galaxy/dev/integration-hub/m2m-client-secret) and the `galaxy-*`
    // queue/bus namespace wildcards (the F-02-scoped queue-transport destinations
    // — the wildcard IS the least-privilege namespace, design › §8.2).
    const iam5Reason =
      'The wildcard is the least-privilege namespace: the registry-secret grant is confined to ' +
      'the galaxy/dev/integration-hub/registry path, the receiver-secret grant to the ' +
      'galaxy/dev/inventory-sync/callback-hmac path, and the publisher-secret grant to the ' +
      'galaxy/dev/integration-hub/m2m-client-secret path (Secrets Manager ARNs carry a random ' +
      'suffix; board m-0751 — deterministic ARNs, not cross-stack references); the ' +
      'queue-transport grants are bounded to the galaxy-* SQS/EventBridge namespace in this ' +
      'account/region — exactly the destinations save-time validation accepts (F-02, design › ' +
      '§8.2).';

    for (const fn of [
      routerFunction,
      healthSweeperFunction,
      deliverySweeperFunction,
      migrationFunction,
    ]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (router + health-sweeper +
    // delivery-sweeper roles).
    for (const fn of [routerFunction, healthSweeperFunction, deliverySweeperFunction]) {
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
    // and their ServiceRoles are CDK internals Galaxy does not control (the
    // shared `frameworkReason` is defined at the top of the constructor).
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(migrationProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}