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
import type { Construct } from 'constructs';

/**
 * The project-management stack (add-project-management-core task 7.2; design ›
 * Deployment view + §7/§8): the customer-project core — `Galaxy-dev-
 * ProjectManagement`. Two `GalaxyPythonFunction`s — the API router (handler-
 * side auth, design › §4) and the SQS event-fed consumer (the projection,
 * design › §3) — behind one HTTP API (authorizer seam **unset**, route
 * `ANY /tmf-api/projectManagement/v5/{proxy+}`), the delivery queue + DLQ,
 * the DSQL-migration and deploy-time hub-listener-registration custom
 * resources, and the additive Cedar policies in the **existing** Verified
 * Permissions store (design › §5 — the four named policies PLUS the
 * `registerHub` grant the deploy-time registration needs, the
 * serviceOrderingRegisterHub precedent).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * **ProjectManagement**. The M2M publisher client is CONSUMED from
 * ComponentIdentities (ADR-0004), never provisioned here; the
 * product-ordering API endpoint feeds PRODUCT_ORDERING_BASE_URL (fixed — no
 * SSRF surface, design › §6/§7).
 *
 * **T11 (per-function least-privilege IAM, design › §7):** the router role
 * carries DSQL connect + `verifiedpermissions:IsAuthorized` + the five
 * idempotency verbs + the scoped M2M-secret read; the consumer role carries
 * DSQL connect + the event-dedupe GetItem/PutItem + the scoped secret read +
 * the queue/DLQ consume verbs and NO `IsAuthorized` (the queue policy is the
 * authorization boundary — the delivered AR-1 pattern).
 *
 * **T8 (publish spoofing):** the `name/projectManagementPublishBinding`
 * policy pins the project-management M2M client to
 * `sourceComponent == "project-management"`; the delivered
 * `adminFullAccess` blanket requires `principal is User` and never covers
 * M2M, so no other Client principal can publish as this component.
 *
 * **Consumer env split (design › §8):** the consumer env is the API env
 * MINUS the JWT/Cedar/idempotency vars, PLUS `EVENT_DEDUPE_TABLE_NAME` (the
 * dedupe-before-any-side-effect step, design › §3); it RETAINS the hub
 * publish URL, the order base URL and the M2M vars (the projection reads the
 * current order with the component's own M2M token and publishes post-
 * commit).
 */
export interface ProjectManagementStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME` (API function only). */
  readonly idempotencyTableName: string;
  /** The shared event-dedupe table name (EventHub) — `EVENT_DEDUPE_TABLE_NAME` (consumer function only). */
  readonly dedupeTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — the stack's Cedar policies are added to it, additively (design › §5). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — the API role's `verifiedpermissions:IsAuthorized` grant targets THIS ARN (never a hand-built ARN string). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL` (ADR-0001: the only write path to the bus). */
  readonly hubPublishUrl: string;
  /** The hub HTTP API endpoint (EventHub) — the deploy-time listener registration's target. */
  readonly hubApiUrl: string;
  /**
   * The product-ordering API endpoint (ProductOrdering output) —
   * `PRODUCT_ORDERING_BASE_URL` (the order-context read base URL, design ›
   * §6/§8: fixed — no SSRF surface; the order-read client appends
   * `/productOrder/{id}`).
   */
  readonly productOrderingApiUrl: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
  /**
   * The party-account API endpoint (PartyAccount output) —
   * `PARTY_ACCOUNT_BASE_URL` (design › §8, D12: the customer-reference
   * resolution base URL for `resolveReferenceByExternalId` — the client
   * appends `/galaxy/party-account/v1/reference/Customer/{externalId}`;
   * fixed — no SSRF surface; **consumer only**).
   */
  readonly partyAccountApiUrl: string;
  /**
   * The dedicated project-management M2M publisher client id — **consumed**
   * from the `ComponentIdentities` registry stack (ADR-0004), not provisioned
   * here. `GALAXY_M2M_CLIENT_ID` + the `projectManagementPublishBinding` /
   * `projectManagementRegisterHub` interpolations (T8).
   */
  readonly m2mClientId: string;
}

/** The contract base path (contracts/openapi/project-management.yaml). */
const API_BASE = '/tmf-api/projectManagement/v5';
/** The product-ordering API base path (the order-read client appends `/productOrder/{id}`). */
const PRODUCT_ORDERING_API_BASE = '/tmf-api/productOrderingManagement/v5';
/** The dedicated M2M client secret path (Secrets Manager only; the
 * least-privilege scope for BOTH functions' `GetSecretValue` — design › §7).
 * The client itself is provisioned by the ComponentIdentities registry
 * (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/project-management/m2m-client-secret';
/** The delivery queue + DLQ naming: the hub's derived delivery-queue name for
 * the `sqs:project-management` registration callback (`galaxy-eventhub-
 * <consumerId>`); the queue carries NO `owner=event-hub` tag so the hub never
 * deletes it on unregister. */
const DELIVERY_QUEUE_NAME = 'galaxy-eventhub-project-management';
/** The deploy-time hub listener registration (design › §3, Migration Plan 4):
 * the consumer receives ALL product-ordering events (the hub's pinned
 * `component=` filter — the m-0082 caveat); the consumer branches on
 * `detail.type`. */
const HUB_CALLBACK = 'sqs:project-management';
const HUB_QUERY = 'component=product-ordering';

export class ProjectManagementStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: ProjectManagementStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'project-management');

    const region = this.region;
    const account = this.account;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › §5; the
    // `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
    // delivered ICA fix). The four named policies of design › §5 PLUS the
    // `projectManagementRegisterHub` grant the deploy-time hub registration
    // needs (Migration Plan 4 — the serviceOrderingRegisterHub precedent).
    // All interpolate the CONSUMED ComponentIdentities client-id token
    // (deploy-time tokens; CloudFormation resolves them at deploy — the
    // delivered serviceOrderingPublishBinding precedent).
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson — task 8.2, real
    // Cedar): an assigned PM is allowed to read/write the customer's
    // projects; an unassigned PM is denied 403 with NO item data; a non-
    // order-operations caller writing is denied; the project-management M2M
    // client is allowed to publish; ANY OTHER Client principal is denied
    // (T8 — the named-Client permit, never a blanket `principal is Client`).
    // Cedar syntax (the 017cdd3 lesson, party-account): a bare type name is
    // NOT valid in the resource slot — the type constraint lives in the when
    // clause (`resource is <Type>`). VP matches the request entityType string
    // literally and py-common authorize() sends BARE entityTypes
    // (ProjectCollection / ProjectRecord — the shared convention), so the
    // is-checks use the bare type names.
    const readCollectionStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { principal is User && resource is ProjectCollection ' +
      '&& principal.roles.contains("customerProjectManager") };';

    const readAssignedRecordStatement =
      'permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource) ' +
      'when { principal is User && resource is ProjectRecord ' +
      '&& principal.roles.contains("customerProjectManager") ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) };';

    const manageRecordStatement =
      'permit(principal, action == GalaxyIdentity::Action::"manageProjectData", resource) ' +
      'when { principal is User && resource is ProjectRecord ' +
      '&& (principal.roles.contains("customerProjectManager") ' +
      '|| principal.roles.contains("orderOperations")) ' +
      '&& context.assignedCustomers.contains(context.targetCustomer) };';

    // Migration Plan 4: the deploy-time hub registration runs with the
    // component's OWN M2M client, granted the already-registered
    // `registerHub` action (the serviceOrderingRegisterHub precedent).
    const registerHubStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"registerHub", resource);';

    // T8: the publish binding — pins the project-management publisher client
    // to `sourceComponent == "project-management"` (the delivered
    // serviceOrderingPublishBinding pattern). Without it the hub denies
    // `publishEvent` for this component and the event leg fails; with it, no
    // OTHER Client principal can publish as this component (the delivered
    // `adminFullAccess` blanket requires `principal is User` and never
    // covers M2M).
    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "project-management" };';

    const cedarPolicies: Record<string, string> = {
      ProjectManagementReadCollection: readCollectionStatement,
      ProjectManagementReadAssignedRecord: readAssignedRecordStatement,
      ProjectManagementManageRecord: manageRecordStatement,
      ProjectManagementRegisterHub: registerHubStatement,
      ProjectManagementPublishBinding: publishBindingStatement,
    };
    for (const [name, statement] of Object.entries(cedarPolicies)) {
      new verifiedpermissions.CfnPolicy(this, name, {
        policyStoreId: props.policyStoreId,
        // The Verified Permissions API requires the `name/` prefix (ICA fix).
        name: `name/${name.charAt(0).toLowerCase()}${name.slice(1)}`,
        definition: { static: { statement } },
      });
    }

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled project-management migrations (project_customer_
    // project, project_site, project_order, project_order_site,
    // project_order_item, project_milestone, project_ra_item, project_task +
    // their async indexes, and the project_outbox table derived from py-
    // common's OUTBOX_DDL) — byte-identical copies of
    // `services/project-management/migrations/` +
    // `services/project-management/outbox/`, proven by the lambda's parity
    // test. Idempotent (`schema_migrations` ledger; async-index jobs waited
    // on). The stack has no seed custom resource (no role rows).
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', 'lambda', 'project-management-migrations'),
      handler: 'galaxy_project_management_migrations.handler.lambda_handler',
      description: 'Galaxy project-management DSQL migration custom resource (add-project-management-core)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › §7 — no SQS, no VP,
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
      resourceType: 'Custom::GalaxyProjectManagementMigrations',
      // No properties: the migration set is bundled in the asset, so CFN never
      // re-invokes this resource on a no-change re-deploy (idempotent).
      properties: {},
    });

    // -------------------------------------------- hub listener registration (CR)
    // The deploy-time TMF688 listener registration (design › §3, Migration
    // Plan 4): a small Lambda calling `POST {hubApiUrl}/tmf-api/event/v4/hub`
    // with `{callback: "sqs:project-management", query:
    // "component=product-ordering"}` using the component's OWN M2M token
    // (granted `registerHub` by the additive Cedar policy above). Ensure-
    // idempotent: 201 → done; 409 AlreadyRegistered → done (log + success);
    // any other error → fail the deploy. The hub verifies the pre-provisioned
    // queue's dead-letter policy (maxReceiveCount 5) and never mutates a
    // queue it does not own (the queue carries no `owner=event-hub` tag).
    const hubRegistrationFunction = new GalaxyPythonFunction(this, 'HubRegistrationFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', 'lambda', 'project-management-hub-registration'),
      handler: 'galaxy_project_management_hub_registration.handler.lambda_handler',
      description:
        'Galaxy project-management deploy-time hub listener registration custom resource (add-project-management-core)',
      timeout: Duration.minutes(2),
      environment: {
        GALAXY_HUB_API_URL: props.hubApiUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
      },
      policyStatements: [
        // Hub-registration function: the M2M secret read ONLY (design › §7 —
        // it calls the hub's HTTPS endpoint; no DSQL, no SQS, no VP, no
        // DynamoDB). The wildcard is confined to the project-management
        // secret path (Secrets Manager ARNs carry a random suffix).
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
      resourceType: 'Custom::GalaxyProjectManagementHubRegistration',
      // The registration parameters ride as resource properties (deploy-time
      // visibility in CFN events; the handler prefers them over env defaults).
      properties: {
        Callback: HUB_CALLBACK,
        Query: HUB_QUERY,
      },
    });

    // --------------------------------------------------------- project API (§4)
    // The authorizer seam is deliberately UNSET (design › §4: handler-side
    // RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so the 401 log
    // carries the request's correlation id). The stage throttle is the
    // GalaxyHttpApi default (rateLimit 100 / burstLimit 50).
    const projectApi = new GalaxyHttpApi(this, 'ProjectManagementApi', {
      component: 'project-management',
      apiName: 'galaxy-dev-project-management',
      description: 'Galaxy project-management API (custom customerProject core + RAID/tasks)',
    });

    // The router Lambda (design › §4 — `project_management.router.handler`
    // dispatches the 16 contracted operations by path to the per-route
    // tmf_handler handlers; every operation traverses the Cedar gate fail
    // closed — T1/T2).
    const apiFunction = new GalaxyPythonFunction(this, 'ProjectManagementApiFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', '..', 'services', 'project-management'),
      handler: 'project_management.router.handler',
      description: 'Galaxy project-management handlers (add-project-management-core)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id (human users) + the
        // project-management M2M client id (design › §8 — the two accepted
        // caller kinds; both are Identity/ComponentIdentities tokens resolved
        // at deploy).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.m2mClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The order-context read base URL (fixed — no SSRF surface, design ›
        // §6/§7; the order-read client appends `/productOrder/{id}`). Reads
        // carry the component's OWN M2M token (ADR-0015).
        PRODUCT_ORDERING_BASE_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        // The dedicated M2M publisher client (ADR-0003/0004 — consumed from
        // ComponentIdentities). The client SECRET stays in Secrets Manager
        // (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › §7 — T11). ICA-12: the `admin` role requires
        // DbConnectAdmin; DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per gated operation
        // (readProjectData / manageProjectData). The resource is the policy
        // store's ACTUAL ARN (passed from the identity stack), not a
        // hand-built string — the VP IAM check uses the store's real ARN.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — a
        // missing verb 500s with AccessDenied at deploy smoke; GetItem read,
        // PutItem in-progress, UpdateItem success/failure, ConditionCheckItem
        // conditional writes, DeleteItem cleanup). The six commands run the
        // delivered IdempotencyGateway (design › §4).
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
        // API AND consumer — design › §7). The wildcard is confined to the
        // project-management secret path (Secrets Manager ARNs carry a random
        // suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO SQS grant (design › §7 — the API function never touches the
        // queue) and NO events:PutEvents grant: publication goes through the
        // hub's HTTP publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/project-management.yaml —
    // base path /tmf-api/projectManagement/v5) to the router Lambda: one
    // proxy route covering every method + sub-resource (the router
    // dispatches).
    const integration = new HttpLambdaIntegration('ProjectManagementIntegration', apiFunction);
    projectApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    // --------------------------------------------- delivery queue + DLQ + ESM (§3)
    // The async entry: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and the consumer Lambda (SQS event source) running the
    // event-fed projection (design › §3). The queue name is the hub's derived
    // delivery-queue name for the `sqs:project-management` registration
    // callback (`galaxy-eventhub-<consumerId>`); it carries NO
    // `owner=event-hub` tag, so the hub never deletes it on unregister.
    const deliveryDlq = new sqs.Queue(this, 'ProjectDeliveryDlq', {
      queueName: `${DELIVERY_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const deliveryQueue = new sqs.Queue(this, 'ProjectDeliveryQueue', {
      queueName: DELIVERY_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the consumer's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case (order reads bounded, DSQL
      // transactions) and a redelivered in-flight message is safe — the
      // dedupe-on-eventId step is the complete redelivery guard (design › §3).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: deliveryDlq, maxReceiveCount: 5 },
    });

    // Queue policy (the delivered service-ordering delivery-queue pattern):
    // `SendMessage` ONLY from EventBridge (the hub's bus rule target; the hub
    // creates the rule at registration time) from this account over TLS —
    // plus the SSL-only enforcement (AwsSolutions-SQS4: an explicit Deny of
    // non-TLS requests). The queue policy is the authorization boundary for
    // the async entry (AR-1 — the consumer runs no Cedar step).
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

    // The consumer Lambda (design › §3/§8 — `project_management.consumer.
    // handler`, the SQS event-source entry). Env: the API function's env
    // MINUS ONLY the JWT/Cedar/idempotency vars, PLUS `EVENT_DEDUPE_TABLE_
    // NAME` — it RETAINS GALAXY_HUB_PUBLISH_URL, PRODUCT_ORDERING_BASE_URL,
    // GALAXY_M2M_CLIENT_ID and GALAXY_AUTH_TOKEN_ENDPOINT, because the
    // projection reads the current order with the component's own M2M token
    // and publishes post-commit on the queue path too. No JWT/Cedar step on
    // the queue path — the queue policy is the authorization boundary (AR-1).
    const consumerFunction = new GalaxyPythonFunction(this, 'ProjectManagementConsumerFunction', {
      component: 'project-management',
      entry: path.join(__dirname, '..', '..', 'services', 'project-management'),
      handler: 'project_management.consumer.handler',
      description: 'Galaxy project-management event-fed consumer (add-project-management-core)',
      // Batch 10 × per-message work (order reads bounded, DSQL
      // transactions): 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // RETAINED (design › §8): the projection's post-commit hub publish +
        // the order-context read need the M2M identity on the queue path too.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        PRODUCT_ORDERING_BASE_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // D12 (design › §6/§8): the customer-reference resolution base URL —
        // the consumer resolves the order's relatedParty customer through
        // party-account `resolveReferenceByExternalId` (the client appends
        // `/galaxy/party-account/v1/reference/Customer/{externalId}`). Fixed
        // — no SSRF surface; CONSUMER ONLY (the API function never resolves
        // customer references).
        PARTY_ACCOUNT_BASE_URL: props.partyAccountApiUrl,
        // The shared event-dedupe table (dedupe on detail.data.eventId
        // BEFORE any side effect — design › §3).
        EVENT_DEDUPE_TABLE_NAME: props.dedupeTableName,
        // DROPPED (the queue path has no JWT/Cedar/idempotency step):
        // GALAXY_AUTH_ISSUER, GALAXY_AUTH_JWKS_URL, GALAXY_AUTH_AUDIENCE,
        // GALAXY_VP_POLICY_STORE_ID, IDEMPOTENCY_TABLE_NAME.
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL: the same cluster grants as the API function (the consumer
        // runs the projection's transactions — design › §7).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The shared event-dedupe table: duplicate check (GetItem) + mark
        // (PutItem) — the two verbs the consumer's dedupe uses (design › §3;
        // TTL expires the marks). NO VP grant (AR-1 — the consumer makes no
        // Cedar call; the queue policy is the authorization boundary), NO
        // idempotency table (no gateway on the queue path). SQS consume is
        // granted below via grantConsumeMessages (queue + DLQ).
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
          resources: [`arn:aws:dynamodb:${region}:${account}:table/${props.dedupeTableName}`],
        }),
        // The dedicated M2M client secret — the SAME scoped grant as the API
        // function (design › §7): the projection reads the M2M secret for the
        // order read and hub publish on the queue path too.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });

    // The consumer's ESM grants: ReceiveMessage/DeleteMessage on the delivery
    // queue + DLQ ONLY (design › §7 — T11). grantConsumeMessages grants
    // exactly those two verbs per queue.
    deliveryQueue.grantConsumeMessages(consumerFunction);
    deliveryDlq.grantConsumeMessages(consumerFunction);

    // The event source mapping (design › §3: batch size 10,
    // ReportBatchItemFailures — one bad message must not redeliver the whole
    // batch).
    new lambda.EventSourceMapping(this, 'ProjectManagementConsumerEsm', {
      eventSourceArn: deliveryQueue.queueArn,
      target: consumerFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: projectApi.api.apiEndpoint,
      description: 'Project-management HTTP API endpoint',
    });
    new CfnOutput(this, 'DeliveryQueueUrl', {
      value: deliveryQueue.queueUrl,
      description: 'Project-management delivery queue URL (the hub bus-rule target)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // service-ordering / party-account stacks.

    // APIG4 — the API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › §4). The authorizer
    // seam is deliberately unset; unauthenticated requests reach the Lambda
    // (stage-throttled 100 rps / 50 burst) and are rejected with a TMF 401.
    Validations.of(projectApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › §4); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50) ' +
        'and rejected with a TMF 401 in application code.',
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
        'queue, the surface EventBridge writes to (design › §3/§7).',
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
    // statements (design › §7 — T11).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §7).';
    // IAM5 — the API + consumer + hub-registration roles' secret grants use a
    // trailing wildcard (Secrets Manager ARNs carry a random suffix), confined
    // to the project-management secret path (design › §7).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/project- ' +
      'management secret path (design › §7).';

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