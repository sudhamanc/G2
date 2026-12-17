import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The service-ordering stack (add-service-ordering task 7.2; design › §8 —
 * `Galaxy-dev-ServiceOrdering`): the TMF641 service-order decomposition edge.
 * The HTTP API (authorizer seam **unset** — handler-side auth, D1), the router
 * Lambda, the SQS delivery queue + DLQ + consumer Lambda (the async entry runs
 * the SAME decomposition module — one idempotent handler, D2/D3), the
 * DSQL-migration custom resource, the deploy-time hub listener registration
 * custom resource, and the three additive Cedar policies in the **existing**
 * Verified Permissions store (`serviceOrderingCommand` granting the dedicated
 * M2M client `manageServiceOrder`, `serviceOrderingRegisterHub` granting it
 * `registerHub` for the deploy-time registration, and
 * `serviceOrderingPublishBinding` pinning the publisher client to
 * `sourceComponent == "service-ordering"` — CDK `CfnPolicy` constructs
 * interpolating the **consumed** client-id tokens at deploy, the delivered
 * publish-binding precedent).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * ProductCatalog → ProductOrdering → ServiceCatalog → **ServiceOrdering**.
 *
 * **ADR-0004:** the dedicated M2M publisher client is **consumed, not
 * provisioned** here — its client id comes from the `ComponentIdentities`
 * registry stack (`m2mClientId` prop). The client SECRET stays in Secrets
 * Manager (`galaxy/dev/service-ordering/m2m-client-secret`), written by the
 * ComponentIdentities provisioner, read at run time by `m2m.py` from BOTH the
 * API and the consumer function, each with `GetSecretValue` scoped to the
 * secret path (design › §8/§9).
 *
 * **Consumer env split (design › §8):** the consumer function's env drops
 * ONLY the JWT/Cedar/idempotency vars (`GALAXY_AUTH_ISSUER`,
 * `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`, `GALAXY_VP_POLICY_STORE_ID`,
 * `IDEMPOTENCY_TABLE_NAME`) and RETAINS `GALAXY_M2M_CLIENT_ID`,
 * `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL`,
 * `GALAXY_PRODUCT_ORDERING_API_URL` and `GALAXY_SERVICE_CATALOG_API_URL`,
 * gaining `GALAXY_DEDUPE_TABLE` — the shared decomposition module reads the
 * M2M secret for order/catalog reads and post-commit hub publish on the queue
 * path too. No JWT/Cedar step on the queue path (the queue policy is the
 * authorization boundary, T-17/AR-1).
 *
 * **T-17/AR-1 (async queue trust):** the queue is IAM-only — `SendMessage` is
 * granted ONLY to EventBridge (the hub's bus rule target; scoped queue policy
 * with `aws:SourceAccount` + SSL-only enforcement + an explicit non-TLS Deny,
 * the demo-consumer pattern). Messages carry no caller token, so the **bus
 * registration is the authorization boundary** (the hub registration query
 * `component=product-ordering` decides what reaches the queue); accepted for
 * the showcase with the queue policy + the hub registration as the controls
 * (design › §9 trust note; threat model T-17/AR-1 — forward obligation for
 * changes 6/7 recorded in the service README).
 *
 * **T-21 (throttling):** the stage throttle is set EXPLICITLY (rateLimit 100 /
 * burstLimit 50) — the same values every delivered API shipped.
 */
export interface ServiceOrderingStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME` (API function only). */
  readonly idempotencyTableName: string;
  /** The shared dedupe table name (EventHub) — `GALAXY_DEDUPE_TABLE` (consumer function only). */
  readonly dedupeTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the API role's
   * `verifiedpermissions:IsAuthorized` grant targets THIS ARN (never a
   * hand-built ARN string — the delivered deploy-smoke lesson). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL`
   * (ADR-0001: the only write path to the bus). */
  readonly hubPublishUrl: string;
  /** The hub HTTP API endpoint (EventHub) — the deploy-time listener
   * registration POSTs `{hubApiUrl}/tmf-api/event/v4/hub` (design › §6). */
  readonly hubApiUrl: string;
  /** The ProductOrdering API endpoint (no trailing path) —
   * `GALAXY_PRODUCT_ORDERING_API_URL` is the endpoint + the product-ordering
   * base path (D3/ADR-0015 — the order-read client appends
   * `/productOrder/{id}`; auth-only reads with the component's own M2M token). */
  readonly productOrderingApiUrl: string;
  /** The ServiceCatalog API endpoint (no trailing path) —
   * `GALAXY_SERVICE_CATALOG_API_URL` is the endpoint + the service-catalog
   * base path (D4/ADR-0015 — the catalog client appends
   * `/decompositionEvaluation` and `/serviceSpecification/{id}`). */
  readonly serviceCatalogApiUrl: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
  /**
   * The dedicated service-ordering M2M publisher client id — **consumed** from
   * the `ComponentIdentities` registry stack (ADR-0004), not provisioned here.
   * A deploy-time token; `GALAXY_M2M_CLIENT_ID` + the three Cedar policy
   * interpolations (`serviceOrderingCommand`, `serviceOrderingRegisterHub`,
   * `serviceOrderingPublishBinding`).
   */
  readonly m2mClientId: string;

  /**
   * The orchestration M2M client id (add-orchestration; ADR-0004 registry) —
   * part of `GALAXY_AUTH_AUDIENCE` so orchestration's cross-component READ
   * tokens (the plan-build trigger re-reads the service order; ADR-0015) and its
   * fulfillment-status reports pass authentication. The same cross-component
   * read pattern as the other caller client ids here.
   */
  readonly orchestrationM2mClientId: string;
}

/** The deployed API base path (contract › servers; TMF641 v5). */
const API_BASE = '/tmf-api/serviceOrderingManagement/v5';
/** The product-ordering API base path (the order-read client's base —
 * `GALAXY_PRODUCT_ORDERING_API_URL` = endpoint + this path; D3/ADR-0015). */
const PRODUCT_ORDERING_API_BASE = '/tmf-api/productOrderingManagement/v5';
/** The service-catalog API base path (the catalog read/evaluation client's
 * base — `GALAXY_SERVICE_CATALOG_API_URL` = endpoint + this path;
 * D4/ADR-0015). */
const SERVICE_CATALOG_API_BASE = '/tmf-api/serviceCatalogManagement/v5';
/** The dedicated M2M client secret path (Secrets Manager only; the
 * least-privilege scope for BOTH functions' `GetSecretValue` — design › §8).
 * The client itself is provisioned by the ComponentIdentities registry
 * (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/service-ordering/m2m-client-secret';
/** The async delivery queue + DLQ naming (design › §6/§8 — the hub derives the
 * bus-rule queue name `galaxy-eventhub-<consumerId>` from the registration
 * callback `sqs:service-ordering`; the queue carries NO `owner=event-hub` tag
 * so the hub never deletes it on unregister). */
const DELIVERY_QUEUE_NAME = 'galaxy-eventhub-service-ordering';
/** The deploy-time hub listener registration (design › §6, D2): the consumer
 * receives ALL product-ordering events (the hub's pinned `component=` filter —
 * the m-0082 caveat); the consumer branches on `detail.type`. */
const HUB_CALLBACK = 'sqs:service-ordering';
const HUB_QUERY = 'component=product-ordering';

export class ServiceOrderingStack extends cdk.Stack {
  /**
   * The deployed API endpoint (add-orchestration task 7.2: the Orchestration
   * stack consumes it as `GALAXY_SERVICE_ORDERING_API_URL` — the
   * fulfillmentStatusReport receiver + service-order reads). A code-level
   * exposure; the template is unchanged (the CfnOutput already renders it).
   */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: ServiceOrderingStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'service-ordering');

    const region = this.region;
    const account = this.account;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › §8; the
    // `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
    // delivered ICA fix). All three interpolate the CONSUMED
    // ComponentIdentities client-id token (deploy-time tokens; CloudFormation
    // resolves them at deploy — the delivered `ProductOrderingPublishBinding`
    // precedent). Cross-kind confusion is default-denied: each policy names
    // exactly one client principal; the publish binding pins the publisher
    // client to one source component.
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson — moto cannot prove
    // this): at deploy smoke the service-ordering M2M client is ACCEPTED on
    // commands, a user without the action is denied 403, and the publisher
    // client claiming another source component is rejected at the hub boundary.
    const commandStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"manageServiceOrder", resource);';

    const registerHubStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"registerHub", resource);';

    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "service-ordering" };';

    new verifiedpermissions.CfnPolicy(this, 'ServiceOrderingCommand', {
      policyStoreId: props.policyStoreId,
      name: 'name/serviceOrderingCommand',
      definition: { static: { statement: commandStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'ServiceOrderingRegisterHub', {
      policyStoreId: props.policyStoreId,
      name: 'name/serviceOrderingRegisterHub',
      definition: { static: { statement: registerHubStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'ServiceOrderingPublishBinding', {
      policyStoreId: props.policyStoreId,
      name: 'name/serviceOrderingPublishBinding',
      definition: { static: { statement: publishBindingStatement } },
    });

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled service-ordering migrations (service_order,
    // service_order_item, decomposition_run, service_order_cancellation,
    // service_order_revision + seven async indexes, and the
    // service_ordering_outbox table derived from py-common's OUTBOX_DDL) —
    // byte-identical copies of `services/service-ordering/migrations/` +
    // `services/service-ordering/outbox/`, proven by the lambda's parity test.
    // Idempotent (`schema_migrations` ledger). No seed custom resource: this
    // stack inserts no role rows.
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'service-ordering',
      entry: path.join(__dirname, '..', 'lambda', 'service-ordering-migrations'),
      handler: 'galaxy_service_ordering_migrations.handler.lambda_handler',
      description: 'Galaxy service-ordering DSQL migration custom resource (add-service-ordering)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › §8 — no SQS, no VP,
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
      resourceType: 'Custom::GalaxyServiceOrderingMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // -------------------------------------------- hub listener registration (CR)
    // The deploy-time TMF688 listener registration (design › §6, D2): a small
    // Lambda calling `POST {hubApiUrl}/tmf-api/event/v4/hub` with
    // `{callback: "sqs:service-ordering", query: "component=product-ordering"}`
    // using the component's OWN M2M token (granted `registerHub` by the
    // additive Cedar policy above). Ensure-idempotent: 201 → done;
    // 409 AlreadyRegistered → done (log + success); any other error → fail the
    // deploy. The hub verifies the pre-provisioned queue's dead-letter policy
    // (maxReceiveCount 5, T-17) and never mutates a queue it does not own (the
    // queue carries no `owner=event-hub` tag).
    const hubRegistrationFunction = new GalaxyPythonFunction(this, 'HubRegistrationFunction', {
      component: 'service-ordering',
      entry: path.join(__dirname, '..', 'lambda', 'service-ordering-hub-registration'),
      handler: 'galaxy_service_ordering_hub_registration.handler.lambda_handler',
      description:
        'Galaxy service-ordering deploy-time hub listener registration custom resource (add-service-ordering)',
      timeout: Duration.minutes(2),
      environment: {
        GALAXY_HUB_API_URL: props.hubApiUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
      },
      policyStatements: [
        // Hub-registration function: the M2M secret read ONLY (design › §8 —
        // it calls the hub's HTTPS endpoint; no DSQL, no SQS, no VP, no
        // DynamoDB). The wildcard is confined to the service-ordering secret
        // path (Secrets Manager ARNs carry a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });
    const hubRegistrationProvider = new cr.Provider(this, 'HubRegistrationProvider', {
      onEventHandler: hubRegistrationFunction,
    });
    new cdk.CustomResource(this, 'HubRegistration', {
      serviceToken: hubRegistrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyServiceOrderingHubRegistration',
      // The registration parameters ride as resource properties (deploy-time
      // visibility in CFN events; the handler prefers them over env defaults).
      properties: {
        Callback: HUB_CALLBACK,
        Query: HUB_QUERY,
      },
    });

    // --------------------------------------------------------- service API (D1)
    // The authorizer seam is deliberately UNSET (design › D1: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is set
    // EXPLICITLY (T-21: rateLimit 100 / burstLimit 50) — the same values every
    // delivered API shipped.
    const orderingApi = new GalaxyHttpApi(this, 'ServiceOrderingApi', {
      component: 'service-ordering',
      apiName: 'galaxy-dev-service-ordering',
      description: 'Galaxy service-ordering API (TMF641 service orders)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });
    this.apiEndpoint = orderingApi.api.apiEndpoint;

    // The router Lambda (design › §5 — `service_ordering.router.handler`
    // dispatches by path to the per-route tmf_handler handlers; every command
    // traverses `manageServiceOrder` fail closed).
    const apiFunction = new GalaxyPythonFunction(this, 'ServiceOrderingApiFunction', {
      component: 'service-ordering',
      entry: path.join(__dirname, '..', '..', 'services', 'service-ordering'),
      handler: 'service_ordering.router.handler',
      description: 'Galaxy service-ordering handlers (add-service-ordering)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id + the service-ordering
        // M2M client id (design › §9 — the two accepted caller kinds; both are
        // ComponentIdentities/Identity tokens resolved at deploy).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.m2mClientId},${props.orchestrationM2mClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The product-order read base URL (fixed — no SSRF surface; the
        // order-read client appends `/productOrder/{id}`). D3/ADR-0015: reads
        // carry the component's OWN M2M token (auth-only reads).
        GALAXY_PRODUCT_ORDERING_API_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        // The service-catalog read/evaluation base URL (fixed — no SSRF
        // surface; the catalog client appends `/decompositionEvaluation` and
        // `/serviceSpecification/{id}`). D4/ADR-0015.
        GALAXY_SERVICE_CATALOG_API_URL: `${props.serviceCatalogApiUrl}${SERVICE_CATALOG_API_BASE}`,
        // The dedicated M2M publisher/order/catalog client (ADR-0003/0004 —
        // consumed from ComponentIdentities). The client SECRET stays in
        // Secrets Manager (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §8). ICA-12: the `admin` role requires DbConnectAdmin;
        // DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per command (`manageServiceOrder`).
        // The resource is the policy store's ACTUAL ARN (passed from the
        // identity stack), not a hand-built string — the VP IAM check uses the
        // store's real ARN.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — a
        // missing verb 500s with AccessDenied at deploy smoke,
        // add-identity-access; GetItem read, PutItem in-progress, UpdateItem
        // success/failure, ConditionCheckItem conditional writes, DeleteItem
        // cleanup). Copied verbatim from the product-ordering stack's grant.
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
        // The dedicated M2M client secret (read at run time by m2m.py from
        // BOTH functions — design › §8). The wildcard is confined to the
        // service-ordering secret path (Secrets Manager ARNs carry a random
        // suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO SQS grant (design › §8 — the API function never touches the
        // queue) and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/service-ordering.yaml, base
    // path /tmf-api/serviceOrderingManagement/v5) to the router Lambda: one
    // proxy route covering every method + sub-resource (the router dispatches).
    const integration = new HttpLambdaIntegration('ServiceOrderingIntegration', apiFunction);
    orderingApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    // --------------------------------------------- delivery queue + DLQ + ESM (§6)
    // The async entry: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and the consumer Lambda (SQS event source) running the
    // SAME decomposition module as the sync endpoint (one idempotent handler;
    // the `decomposition_run UNIQUE(product_order_id)` guard makes redelivery
    // safety universal). The queue name is the hub's derived delivery-queue
    // name for the `sqs:service-ordering` registration callback
    // (`galaxy-eventhub-<consumerId>`); it carries NO `owner=event-hub` tag,
    // so the hub never deletes it on unregister.
    const deliveryDlq = new sqs.Queue(this, 'DeliveryDlq', {
      queueName: `${DELIVERY_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const deliveryQueue = new sqs.Queue(this, 'DeliveryQueue', {
      queueName: DELIVERY_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case (order/catalog reads bounded at 2 s
      // connect + 5 s read per message) and a redelivered in-flight message is
      // safe — the dedupe claim + `decomposition_run UNIQUE(product_order_id)`
      // are the complete redelivery guard (design › §3.4/§6).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: deliveryDlq, maxReceiveCount: 5 },
    });

    // Queue policy (the demo-consumer pattern, design › §8): `SendMessage`
    // ONLY from EventBridge (the hub's bus rule target; the hub creates the
    // rule at registration time) from this account over TLS — plus the
    // SSL-only enforcement (AwsSolutions-SQS4: an explicit Deny of non-TLS
    // requests). No public queue URLs; the queue policy is the authorization
    // boundary for the async entry (T-17/AR-1 trust note).
    deliveryQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        principals: [new iam.ServicePrincipal('events.amazonaws.com')],
        actions: ['sqs:SendMessage'],
        resources: [deliveryQueue.queueArn],
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          Bool: { 'aws:SecureTransport': 'true' },
        },
      }),
    );
    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // EventBridge delivery and the ESM both use HTTPS, so this never blocks a
    // legitimate caller.
    deliveryQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [deliveryQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The consumer Lambda (design › §6/§8 — `service_ordering.consumer.handler`,
    // the SQS event-source entry). Env: the API function's env MINUS ONLY the
    // JWT/Cedar/idempotency vars, PLUS `GALAXY_DEDUPE_TABLE` — it RETAINS
    // GALAXY_M2M_CLIENT_ID, GALAXY_AUTH_TOKEN_ENDPOINT, GALAXY_HUB_PUBLISH_URL,
    // GALAXY_PRODUCT_ORDERING_API_URL and GALAXY_SERVICE_CATALOG_API_URL,
    // because the shared decomposition module reads the M2M secret for
    // order/catalog reads and post-commit hub publish on the queue path too.
    // No JWT/Cedar step on the queue path — the queue policy is the
    // authorization boundary (T-17/AR-1).
    const consumerFunction = new GalaxyPythonFunction(this, 'ServiceOrderingConsumerFunction', {
      component: 'service-ordering',
      entry: path.join(__dirname, '..', '..', 'services', 'service-ordering'),
      handler: 'service_ordering.consumer.handler',
      description: 'Galaxy service-ordering async consumer (add-service-ordering)',
      // Batch 10 × per-message work (order/catalog reads bounded 2 s + 5 s,
      // DSQL transactions): 60 s gives the batch headroom inside one
      // invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // RETAINED (design › §8): the shared decomposition module's
        // order/catalog reads + post-commit hub publish need the M2M identity
        // on the queue path too.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        GALAXY_PRODUCT_ORDERING_API_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        GALAXY_SERVICE_CATALOG_API_URL: `${props.serviceCatalogApiUrl}${SERVICE_CATALOG_API_BASE}`,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // The shared dedupe table (claim + release; design › §6).
        GALAXY_DEDUPE_TABLE: props.dedupeTableName,
        // DROPPED (the queue path has no JWT/Cedar/idempotency step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID, IDEMPOTENCY_TABLE_NAME.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (the consumer runs
        // the same decomposition module — design › §8).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The dedicated M2M client secret — the SAME scoped grant as the API
        // function (design › §8): the shared decomposition module reads the
        // M2M secret for order/catalog reads and hub publish on the queue path
        // too.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // The shared dedupe table: claim (PutItem) + duplicate check
        // (GetItem) + release (DeleteItem) — the three verbs the consumer's
        // dedupe uses (design › §6; the demo-consumer pattern). NO VP, NO
        // idempotency table (no gateway on the queue path). SQS consume is
        // granted below via grantConsumeMessages (queue + DLQ).
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:DeleteItem'],
          resources: [`arn:aws:dynamodb:${region}:${account}:table/${props.dedupeTableName}`],
        }),
      ],
    });

    // The consumer's ESM grants: ReceiveMessage/DeleteMessage on the delivery
    // queue + DLQ ONLY (design › §8). grantConsumeMessages grants exactly
    // those two verbs per queue.
    deliveryQueue.grantConsumeMessages(consumerFunction);
    deliveryDlq.grantConsumeMessages(consumerFunction);

    // The event source mapping (design › §6: batch size 10,
    // ReportBatchItemFailures — one bad message must not redeliver the whole
    // batch).
    new lambda.EventSourceMapping(this, 'ServiceOrderingConsumerEsm', {
      eventSourceArn: deliveryQueue.queueArn,
      target: consumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: orderingApi.api.apiEndpoint,
      description: 'Service-ordering HTTP API endpoint',
    });
    new CfnOutput(this, 'DeliveryQueueUrl', {
      value: deliveryQueue.queueUrl,
      description: 'Service-ordering delivery queue URL (the hub bus-rule target)',
    });
    new CfnOutput(this, 'DeliveryQueueArn', {
      value: deliveryQueue.queueArn,
      description: 'Service-ordering delivery queue ARN',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // product-ordering / service-catalog stacks.

    // APIG4 — the API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › D1). The authorizer
    // seam is deliberately unset; unauthenticated requests reach the Lambda
    // (stage-throttled 100 rps / 50 burst, T-21) and are rejected with a TMF
    // 401.
    Validations.of(orderingApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › D1); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50, ' +
        'T-21) and rejected with a TMF 401 in application code.',
    });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the consumer's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to the delivery queue (the surface
    // EventBridge writes to).
    Validations.of(deliveryDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the delivery ' +
        'queue, the surface EventBridge writes to (design › §6/§8).',
    });

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    // IAM4 — the execution roles carry the standard AWS-managed CloudWatch Logs
    // policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege inline
    // statements (design › §8).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §8).';
    // IAM5 — the API + consumer + hub-registration roles' secret grants use a
    // trailing wildcard (Secrets Manager ARNs carry a random suffix), confined
    // to the service-ordering secret path (design › §8).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/service-ordering ' +
      'secret path (design › §8).';

    for (const fn of [migrationFunction, hubRegistrationFunction, apiFunction, consumerFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API + consumer +
    // hub-registration secret grants).
    for (const fn of [apiFunction, consumerFunction, hubRegistrationFunction]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    for (const provider of [migrationProvider, hubRegistrationProvider]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}