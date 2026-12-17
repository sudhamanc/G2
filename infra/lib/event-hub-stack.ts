import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as events from 'aws-cdk-lib/aws-events';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import { USER_POOL_DOMAIN } from './identity-stack';
import type { Construct } from 'constructs';

/**
 * The event-hub stack (add-event-hub tasks 6.1–6.3; design › CDK construct
 * design — `Galaxy-dev-EventHub`): the EventBridge custom bus that is the
 * TMF688 hub, the consumer dedupe + demo-fault DynamoDB tables, the hub HTTP
 * API (authorizer seam **unset** — handler-side auth; stage throttle set
 * explicitly, TM-04), the outbox sweeper (EventBridge Scheduler rate(1 minute)),
 * the additive Cedar policies in the **existing** Verified Permissions store
 * (D8 operator actions + the D10 demo publish binding), the `eventOperator`
 * role seed + Cognito group, the DSQL-migration + seed custom resources, and
 * the demo consumer's pre-provisioned delivery queue + DLQ + event source
 * mapping (the chicken-and-egg resolution, design › Provisioning and
 * retirement), and the shared activation probe queue `galaxy-eventhub-_probe`
 * (fix-event-hub-followups task 5.1 — the registration canary lands here
 * before the consumer target is attached). Deploy order: Foundation →
 * Identity → EventHub.
 *
 * The three internal Lambdas (`event-hub-sweeper`, `demo-publisher`,
 * `demo-consumer`) have **no function URL and no API Gateway route** (TM-02):
 * the sweeper is invoked by EventBridge Scheduler, the demo publisher by
 * IAM-authenticated `aws lambda invoke` (the demo script), the demo consumer by
 * the SQS event source mapping. A stack test asserts this (task 6.3).
 */
export interface EventHubStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME`. */
  readonly idempotencyTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity) — the hub's
   * Cedar policies are added to it, additively (design › Security and IAM). */
  readonly policyStoreId: string;
  /**
   * The policy store's ARN (Identity) — the hub API role's
   * `verifiedpermissions:IsAuthorized` grant targets THIS ARN (the same source
   * of truth as the identity stack's own grant). Hand-building the ARN string
   * risks a region/format mismatch with the VP IAM check (the deploy smoke
   * found exactly that: a 503 PolicyServiceUnavailable from a fail-closed
   * AccessDenied), so the real `attrArn` is passed instead.
   */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER` + the
   * `eventOperator` group. */
  readonly userPoolId: string;
  /** The Cognito user pool ARN (Identity) — IAM scope for the group. */
  readonly userPoolArn: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The confidential M2M client id (Identity) — the D10 binding pins
   * `Client::<this id>` to `sourceComponent == "demo"`; also part of
   * `GALAXY_AUTH_AUDIENCE` and the demo publisher's `GALAXY_M2M_CLIENT_ID`. */
  readonly m2mClientId: string;
  /**
   * The comma-joined component M2M publisher client ids (ComponentIdentities,
   * ADR-0004 — the m-0076 fix): folded into the hub API's
   * `GALAXY_AUTH_AUDIENCE` so each component publisher's dedicated M2M token
   * passes `tmf_handler` audience validation BEFORE the Cedar `publishEvent`
   * binding is evaluated. Additive: the Cedar `publishEvent` action and the
   * D10 per-client binding logic are unchanged.
   */
  readonly componentM2mClientIds: string;
}

/** The EventBridge custom bus that is the TMF688 hub (design › Contracts). */
const BUS_NAME = 'galaxy-events';
/** Queue/DLQ/rule naming prefix (design › Provisioning and retirement). */
const QUEUE_PREFIX = 'galaxy-eventhub';
/** The consumer dedupe table (design › Data model — DynamoDB). */
const DEDUPE_TABLE = 'galaxy-event-dedupe';
/** The demo consumer's fault-flag table (design › Data model — DynamoDB). */
const FAULTS_TABLE = 'galaxy-event-demo-faults';
/** The deployed API base path (contract › servers; TMF688 v4). */
const API_BASE = '/tmf-api/event/v4';
/** The demo consumer's identity (queue name + dedupe key prefix + fault flag). */
const DEMO_CONSUMER_ID = 'demo-consumer';
/** The delivered M2M client secret path (least-privilege scope for the
 * demo publisher's `GetSecretValue`). */
const M2M_SECRET_NAME = 'galaxy/dev/identity/m2m-client-secret';

/** The seven operator actions of the eventOperator policy (design › Security
 * and IAM — D8; the `GalaxyIdentity::Action` namespace). */
const OPERATOR_ACTIONS = [
  'registerHub',
  'listHub',
  'retrieveHub',
  'unregisterHub',
  'listDeadLetter',
  'retrieveDeadLetter',
  'redriveDeadLetter',
] as const;

export class EventHubStack extends cdk.Stack {
  /**
   * The hub HTTP API endpoint (add-product-catalog: the product-catalog stack
   * derives `GALAXY_HUB_PUBLISH_URL` from it — `${apiEndpoint}/tmf-api/event/v4/publish`,
   * ADR-0001). A code-level exposure only: it adds no resource to the template.
   */
  public readonly apiEndpoint: string;
  /**
   * The shared dedupe table name (add-service-ordering task 7.2: the
   * ServiceOrdering consumer's `GALAXY_DEDUPE_TABLE` — the claim/release
   * dedupe on `galaxy-event-dedupe`). A code-level exposure only: it adds no
   * resource to the template.
   */
  public readonly dedupeTableName: string;

  constructor(scope: Construct, id: string, props: EventHubStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'event-hub');

    const region = this.region;
    const account = this.account;
    this.dedupeTableName = DEDUPE_TABLE;

    // ------------------------------------------------------------------ bus
    // The EventBridge custom bus that IS the TMF688 hub (design › Contracts;
    // D3 — the hub emits no events of its own in this change).
    const bus = new events.EventBus(this, 'EventBus', {
      eventBusName: BUS_NAME,
    });

    // --------------------------------------------------------------- tables
    // Consumer dedupe state (D5): PK `consumer_event_id`
    // (`<consumerId>#<eventId>`), TTL `expires_at` (7-day claims). On-demand.
    const dedupeTable = new dynamodb.Table(this, 'DedupeTable', {
      tableName: DEDUPE_TABLE,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'consumer_event_id', type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: 'expires_at',
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // The demo consumer's fault flag (data, not a feature flag — design › Q6):
    // the demo deletes the item to "fix the consumer" before redriving.
    const faultsTable = new dynamodb.Table(this, 'DemoFaultsTable', {
      tableName: FAULTS_TABLE,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'fault_key', type: dynamodb.AttributeType.STRING },
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › Security and
    // IAM; D8 action namespace `GalaxyIdentity::Action`; `name/`-prefixed VP
    // names per the delivered ICA fix). The store itself lives in the Identity
    // stack; these CfnPolicy resources reference it by id.
    //
    // BUILD-STAGE CEDAR SYNTAX VERIFICATION (design › Security and IAM):
    //  - `action in [...]` (a list of action entity uids) is valid Cedar; the
    //    FALLBACK recorded for the deploy smoke (9.3) is per-action `permit`
    //    statements (mechanical) if the Verified Permissions API rejects the
    //    `in` form.
    //  - The D10 binding pins the demo M2M client to `sourceComponent ==
    //    "demo"`; the blanket `permit(principal is Client, …)` is deliberately
    //    NOT used (threat-model T-3). The client id is the Identity stack's
    //    custom-resource output (a token, resolved at deploy).
    const operatorStatement =
      'permit(principal, action in [\n' +
      OPERATOR_ACTIONS.map((a) => `    GalaxyIdentity::Action::"${a}"`).join(',\n') +
      '\n  ], resource)\n' +
      '  when { principal is User && principal.roles.contains("eventOperator") };';

    const demoPublishStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "demo" };';

    new verifiedpermissions.CfnPolicy(this, 'EventOperatorHubAccess', {
      policyStoreId: props.policyStoreId,
      name: 'name/eventOperatorHubAccess',
      definition: { static: { statement: operatorStatement } },
    });
    new verifiedpermissions.CfnPolicy(this, 'DemoPublishBinding', {
      policyStoreId: props.policyStoreId,
      name: 'name/demoPublishBinding',
      definition: { static: { statement: demoPublishStatement } },
    });

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled event-hub migrations (event_subscription,
    // event_redrive_audit, event_sweep_state + async indexes, and the
    // demo_outbox table) — byte-identical copies of
    // `services/event-hub/migrations/` + `services/event-hub/outbox/`, proven
    // by the lambda's parity test. Idempotent (`schema_migrations` ledger).
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'event-hub',
      entry: path.join(__dirname, '..', 'lambda', 'event-hub-migrations'),
      handler: 'galaxy_migrations.handler.lambda_handler',
      description: 'Galaxy event-hub DSQL migration custom resource (add-event-hub)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern;
        // a custom role would need a CREATE ROLE bootstrap no stack performs).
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
    const migrationResource = new cdk.CustomResource(this, 'Migrations', {
      serviceToken: migrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyEventHubMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // ------------------------------------------------------------ seed (CR)
    // Idempotent seed of the `eventOperator` system role row
    // (`identity_role`, `is_system = true`). The Cognito group is created
    // declaratively below; this custom resource only seeds the DSQL row (DML —
    // the migration custom resource runs DDL only). Depends on the migrations
    // (the ledger + the hub tables exist before any row is inserted; the
    // `identity_role` table itself comes from the Identity stack's migrations,
    // which deploy earlier — the stack dependency orders them).
    const seedFunction = new GalaxyPythonFunction(this, 'SeedFunction', {
      component: 'event-hub',
      entry: path.join(__dirname, '..', 'lambda', 'event-hub-seed'),
      handler: 'galaxy_event_hub_seed.handler.lambda_handler',
      description: 'Galaxy event-hub seed custom resource (add-event-hub)',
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
    const seedProvider = new cr.Provider(this, 'SeedProvider', {
      onEventHandler: seedFunction,
    });
    const seedResource = new cdk.CustomResource(this, 'Seed', {
      serviceToken: seedProvider.serviceToken,
      resourceType: 'Custom::GalaxyEventHubSeed',
      // Content trigger (board m-2078): re-invokes the idempotent seed when the
      // bundled seed set changes (see the Migrations CR above).
      properties: { contentHash: bundledContentHash(seedFunction.entry) },
    });
    seedResource.node.addDependency(migrationResource);

    // ------------------------------------------------------ eventOperator group
    // The `eventOperator` Cognito group (additive; the identity stack's groups
    // are untouched). Created against the Identity stack's user pool (imported
    // by id). The TMF672 `role` resource maps 1:1 to these groups.
    const importedUserPool = cognito.UserPool.fromUserPoolId(
      this,
      'ImportedUserPool',
      props.userPoolId,
    );
    new cognito.UserPoolGroup(this, 'EventOperatorGroup', {
      userPool: importedUserPool,
      groupName: 'eventOperator',
      description:
        'Galaxy event-hub operator role (TMF688 hub registration + dead-letter operations)',
    });

    // --------------------------------------------------------- hub HTTP API
    // The authorizer seam is deliberately UNSET (design › Security and IAM:
    // handler-side RS256/JWKS auth via `tmf_handler(auth=AuthConfig(...))`, so
    // the 401 log carries the request's correlation id). The stage throttle is
    // set EXPLICITLY (TM-04: rateLimit 100 / burstLimit 50) — the same values
    // identity-access shipped.
    const hubApi = new GalaxyHttpApi(this, 'EventHubApi', {
      component: 'event-hub',
      apiName: 'galaxy-dev-event-hub',
      description: 'Galaxy event-hub API (TMF688 hub, publish, dead-letter)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });
    this.apiEndpoint = hubApi.api.apiEndpoint;

    // The hub API Lambda (design › Handlers — `event_hub.router.handler`
    // dispatches by path to the per-resource tmf_handler handlers).
    const apiFunction = new GalaxyPythonFunction(this, 'EventHubApiFunction', {
      component: 'event-hub',
      entry: path.join(__dirname, '..', '..', 'services', 'event-hub'),
      handler: 'event_hub.router.handler',
      description: 'Galaxy event-hub handlers (add-event-hub)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE client id + the M2M client id (the
        // delivered identity-access pattern) + the component M2M publisher
        // client ids (ADR-0004, the m-0076 fix — so each component publisher's
        // dedicated token passes audience validation before the Cedar
        // publishEvent binding is evaluated).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.m2mClientId},${props.componentM2mClientIds}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        GALAXY_EVENT_BUS_NAME: BUS_NAME,
        GALAXY_QUEUE_PREFIX: QUEUE_PREFIX,
        // fix-event-hub-followups (design › Configuration): the registration
        // activation window (seconds; the handler parses it with the delivered
        // int-guard style, invalid → default 20) and the shared probe queue
        // name the activation canary is delivered to before the target swap.
        GALAXY_EVENTHUB_ACTIVATION_BUDGET_S: '20',
        GALAXY_EVENTHUB_PROBE_QUEUE: `${QUEUE_PREFIX}-_probe`,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle, TM-20).
      },
      policyStatements: [
        // DSQL (design › Security and IAM). ICA-12: the `admin` role requires
        // DbConnectAdmin; DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per operation. The resource is the
        // policy store's ACTUAL ARN (passed from the identity stack), not a
        // hand-built string — the VP IAM check uses the store's real ARN.
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — a
        // missing verb 500s with AccessDenied at deploy smoke, add-identity-
        // access; GetItem read, PutItem in-progress, UpdateItem success/
        // failure, ConditionCheckItem conditional writes, DeleteItem cleanup).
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
        // Publish: PutEvents on the hub bus.
        new iam.PolicyStatement({
          actions: ['events:PutEvents'],
          resources: [bus.eventBusArn],
        }),
        // Provisioning/retirement: the rule lifecycle, scoped to the hub's own
        // rule namespace (least privilege). Deploy-smoke corrections: the API is
        // PutRule (there is no events:CreateRule action); PutRule with Tags needs
        // events:TagResource; the target is attached with events:PutTargets
        // (put_rule does not accept Targets). fix-event-hub-followups D2:
        // unregister and the registration compensation DELETE the hub-owned
        // rule (DeleteRule replaces DisableRule), and the target swap detaches
        // the probe target with RemoveTargets; DisableRule is REMOVED — no code
        // path calls it after D2 (least privilege, threat-model T-13).
        // UntagResource stays removed — the owner tag is never removed.
        new iam.PolicyStatement({
          actions: [
            // The EventBridge API is PutRule (upsert) — there is no
            // events:CreateRule action; the deploy smoke caught the typo.
            'events:PutRule',
            // PutRule carries Tags (owner=event-hub); EventBridge checks the
            // tagging permission for create-with-tags exactly as SQS does for
            // CreateQueue (the sqs:TagQueue deploy-smoke catch). Scoped to the
            // hub's own rules.
            'events:TagResource',
            // put_rule does not accept Targets — the delivery target is
            // attached with PutTargets (the adapter's create_rule does both);
            // the probe→consumer swap detaches the probe target with
            // RemoveTargets (fix-event-hub-followups D1).
            'events:PutTargets',
            // m-0346: the delete path removes a rule's targets BEFORE
            // DeleteRule (EventBridge rejects DeleteRule while any target
            // remains): ListTargetsByRule → RemoveTargets → DeleteRule. The
            // unregister and compensation paths call it; the resource forms
            // below already cover it (rule/<name> and rule/<bus>/<name>).
            'events:ListTargetsByRule',
            'events:RemoveTargets',
            'events:DescribeRule',
            // D2: unregister and the compensation path delete the rule
            // (ResourceNotFoundException = success); DisableRule is no longer
            // granted — nothing calls it (fix-event-hub-followups, T-13).
            'events:DeleteRule',
          ],
          resources: [
            // EventBridge references a rule on a custom bus by two ARN forms
            // depending on the action: `rule/<rule-name>` (PutRule/DescribeRule/
            // DeleteRule/RemoveTargets) and `rule/<bus-name>/<rule-name>`
            // (TagResource — the deploy-smoke catch). Cover both, scoped to
            // the hub's own deterministic-name rules on the hub's bus.
            `arn:aws:events:${region}:${account}:rule/${QUEUE_PREFIX}-*`,
            `arn:aws:events:${region}:${account}:rule/${BUS_NAME}/${QUEUE_PREFIX}-*`,
          ],
        }),
        // Provisioning + dead-letter operations, scoped to the hub's own
        // queue namespace (delivery queues, DLQs, redrive).
        // rc-5: only the actions the code actually calls. TagQueue and
        // ChangeMessageVisibility were removed (no code path calls them — tags
        // are set at CreateQueue, and the ESM/hub never change visibility).
        // ListQueueTags is GRANTED: provisioning.py's ownership check reads the
        // queue tags (the m-0015 lesson — a missing grant 500s at deploy smoke).
        new iam.PolicyStatement({
          actions: [
            'sqs:CreateQueue',
            'sqs:TagQueue',
            'sqs:GetQueueUrl',
            'sqs:GetQueueAttributes',
            'sqs:SetQueueAttributes',
            'sqs:DeleteQueue',
            'sqs:ListQueueTags',
            'sqs:ReceiveMessage',
            'sqs:SendMessage',
            'sqs:DeleteMessage',
          ],
          resources: [
            `arn:aws:sqs:${region}:${account}:${QUEUE_PREFIX}-*`,
          ],
        }),
      ],
    });

    // Wire every contract route (contracts/openapi/event-hub.yaml, base path
    // /tmf-api/event/v4) to the hub Lambda.
    const integration = new HttpLambdaIntegration('EventHubIntegration', apiFunction);
    const routes: Array<{ path: string; methods: HttpMethod[] }> = [
      { path: `${API_BASE}/hub`, methods: [HttpMethod.GET, HttpMethod.POST] },
      { path: `${API_BASE}/hub/{id}`, methods: [HttpMethod.GET, HttpMethod.DELETE] },
      { path: `${API_BASE}/publish`, methods: [HttpMethod.POST] },
      { path: `${API_BASE}/deadLetter`, methods: [HttpMethod.GET] },
      { path: `${API_BASE}/deadLetter/{id}`, methods: [HttpMethod.GET] },
      { path: `${API_BASE}/deadLetter/{id}/redrive`, methods: [HttpMethod.POST] },
    ];
    for (const route of routes) {
      hubApi.api.addRoutes({
        path: route.path,
        methods: route.methods,
        integration,
      });
    }

    // ------------------------------------------------------ outbox sweeper
    // The scheduled recovery path (design › Outbox sweeper): a plain Lambda
    // (no tmf_handler, no HTTP surface), invoked by EventBridge Scheduler
    // rate(1 minute). Iterates GALAXY_OUTBOX_TABLES (regex-validated names).
    const sweeperFunction = new GalaxyPythonFunction(this, 'EventHubSweeperFunction', {
      component: 'event-hub',
      entry: path.join(__dirname, '..', '..', 'services', 'event-hub'),
      handler: 'event_hub.sweeper.handler',
      description: 'Galaxy event-hub outbox sweeper (add-event-hub)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_EVENT_BUS_NAME: BUS_NAME,
        // The registered outbox tables (D9: component-prefixed; each name is
        // regex-validated by the sweeper before interpolation). Additive
        // (add-product-catalog task 6.2; add-service-catalog task 6.1;
        // add-product-ordering task 7.1; add-service-ordering task 7.1;
        // add-party-account task 8.1; add-inventory-sync task 8.1;
        // add-model-registry task 6.1; add-nrm-simulator-and-billing-bridge
        // task 8.1; add-orchestration task 7.1; add-appointment-flowback
        // task 8.2):
        // product_catalog_outbox, service_catalog_outbox,
        // product_ordering_outbox, service_ordering_outbox,
        // party_account_outbox, inventory_sync_outbox,
        // model_registry_outbox, billing_bridge_outbox,
        // orchestration_outbox and hub_outbox join the registry; nothing else
        // in EventHub changes. service_ordering_outbox
        // (add-service-ordering): the registry entry rode the stacked branch;
        // the table now EXISTS — Galaxy-dev-ServiceOrdering deployed and its
        // migration created it (m-0367 resolution option (a)), so the entry
        // stays (dropping it would leave service-ordering outbox rows unswept).
        // hub_outbox (add-appointment-flowback task 8.2): the IntegrationHub
        // stack's migration CR creates the table (migration 0019) — the
        // sweeper's per-table fault containment tolerates the table
        // pre-deploy (a sweep failure is logged + metriced TableSweepFailures
        // and the remaining tables still sweep), so the deploy order is safe
        // in either direction. The party-account, inventory-sync,
        // model-registry, billing-bridge, orchestration and integration-hub
        // M2M client ids join GALAXY_AUTH_AUDIENCE automatically (the audience
        // folds in the whole ComponentIdentities PUBLISHER_REGISTRY list —
        // ADR-0004).
        // notification_outbox is deliberately NOT here (board m-2028 — the
        // Notifications stack owns a dedicated DSQL cluster this sweeper
        // cannot reach; recovery is the component-local outbox-recovery mode
        // on notifications-sweep, design › Workflows 5).
        GALAXY_OUTBOX_TABLES:
          'demo_outbox,product_catalog_outbox,service_catalog_outbox,product_ordering_outbox,service_ordering_outbox,party_account_outbox,inventory_sync_outbox,model_registry_outbox,billing_bridge_outbox,project_outbox,orchestration_outbox,hub_outbox',
        GALAXY_OUTBOX_SWEEP_DELAY_SECONDS: '60',
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The sweeper republishes through the shared publish path (PutEvents).
        // NO VP / idempotency grants (design › Security and IAM); the SQS
        // grants below are the m-0372 queue-reclaim pair only.
        new iam.PolicyStatement({
          actions: ['events:PutEvents'],
          resources: [bus.eventBusArn],
        }),
        // fix-event-hub-followups D3 (reconciliation): the sweeper lists the
        // hub's rules, checks each rule's ownership tag (ListTagsForResource —
        // the `rule/<bus>/<name>` tag-check ARN form) and deletes orphaned
        // hub-owned rules. The orphan deletion removes a rule's targets before
        // DeleteRule (m-0346: EventBridge rejects DeleteRule while any target
        // remains) — ListTargetsByRule → RemoveTargets → DeleteRule, both rule
        // ARN forms, hub namespace. No DisableRule (D2 deletes, never
        // disables; threat-model T-13). The DSQL grant above is unchanged —
        // the reconciliation reads `event_subscription` through it.
        // DEF-6.2-3 (board m-0364): EventBridge evaluates events:ListRules
        // against `rule/<bus-name>/*` — NOT the bus ARN. The real-AWS run
        // AccessDenied on `rule/galaxy-events/*` every minute (the bus ARN
        // grant never matched). ListRules gets its own statement scoped to
        // exactly the form the service evaluates — as narrow as it requires.
        new iam.PolicyStatement({
          actions: ['events:ListRules'],
          resources: [
            `arn:aws:events:${region}:${account}:rule/${BUS_NAME}/*`,
          ],
        }),
        new iam.PolicyStatement({
          actions: [
            'events:ListTagsForResource',
            // m-0346: the orphan deletion removes a rule's targets before
            // DeleteRule (ListTargetsByRule → RemoveTargets → DeleteRule).
            'events:ListTargetsByRule',
            'events:RemoveTargets',
            'events:DeleteRule',
          ],
          resources: [
            bus.eventBusArn,
            // ListTagsForResource uses the `rule/<bus-name>/<rule-name>` form;
            // DeleteRule uses both forms (as the API function's rule grant).
            `arn:aws:events:${region}:${account}:rule/${BUS_NAME}/${QUEUE_PREFIX}-*`,
            `arn:aws:events:${region}:${account}:rule/${QUEUE_PREFIX}-*`,
          ],
        }),
        // m-0372 (DEF-6.2-1 queue reclaim): the sweeper's deferred queue
        // deletion (sweeper._reclaim_retired_queues → provisioning.
        // delete_hub_queues) calls sqs.get_queue_url + sqs.delete_queue on
        // hub-owned queues. Grant exactly those two actions on the hub's own
        // queue namespace — the same `galaxy-eventhub-*` prefix the API
        // function's SQS grant uses (least privilege: no send/receive, no
        // attribute or tag writes).
        new iam.PolicyStatement({
          actions: ['sqs:GetQueueUrl', 'sqs:DeleteQueue'],
          resources: [
            `arn:aws:sqs:${region}:${account}:${QUEUE_PREFIX}-*`,
          ],
        }),
      ],
    });
    const sweeperTarget = new LambdaInvoke(sweeperFunction);
    new scheduler.Schedule(this, 'SweeperSchedule', {
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(1)),
      target: sweeperTarget,
    });
    // The LambdaInvoke target creates a schedule-invocation role on the stack
    // (`SchedulerRoleForTarget-<hash>`) granting `lambda:InvokeFunction` on the
    // function ARN with a version/alias suffix (`:<name>:*`). The trailing
    // `:*` is how EventBridge Scheduler targets a function version/alias — it
    // is not an over-broad grant — so acknowledge the IAM5 wildcard here. The
    // role is a stack child (created during the Schedule constructor's target
    // bind), located by its path leaf; this stack has exactly one scheduler
    // target. cdk-nag's acknowledgment walks up ancestors, so acknowledging on
    // the role also suppresses its DefaultPolicy finding.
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

    // ------------------------------------------------- TM-06 publish-failure alarm
    // RS-01 / threat-model TM-06: the sweeper emits a `PublishFailures` metric
    // (Powertools `Metrics`, namespace `Galaxy` — the POWERTOOLS_METRICS_NAMESPACE
    // default GalaxyPythonFunction sets) on every outbox republish failure. The
    // quarantine (the security-critical half) stops the retry loop after 5
    // attempts, but a persistently failing row must not be silent: alarm on
    // Sum >= 1 over 5 min so a human investigates the malformed row. The metric
    // is emitted ONLY on failure (no dimensions — POWERTOOLS_SERVICE_NAME is
    // unset, so Powertools adds no `service` dimension), so
    // `treatMissingData: notBreaching` is correct: absence is the healthy state.
    // Standalone/informational (no SNS endpoint for the showcase); tagged
    // project=galaxy/env/component via the stack + app tags.
    //
    // tm-4 (add-appointment-flowback task 8.5): the alarm is DIMENSIONLESS —
    // the sweeper's per-row failure path (`sweeper._sweep_table`) emits
    // `PublishFailures` for EVERY registered outbox table, including
    // `hub_outbox` (in GALAXY_OUTBOX_TABLES since task 8.2). A `hub_outbox`
    // row that fails 5 consecutive sweeps is quarantined (the sweeper also
    // emits `QuarantinedRows` + an ERROR log with the table + row id) and the
    // alarm is already in ALARM state from the first failure — the quarantine
    // residual (an accepted notification left unpublished while re-deliveries
    // ack `200 duplicate`) is surfaced, never silent. The redrive operator path
    // (deadLetter/{id}/redrive for the bus side; the sweeper republishes the
    // outbox row once the defect is fixed) is documented in the runbook
    // (tech-writer task 10.2).
    new cloudwatch.Alarm(this, 'SweeperPublishFailuresAlarm', {
      alarmName: 'galaxy-dev-eventhub-sweeper-publish-failures',
      alarmDescription:
        'TM-06/tm-4: event-hub outbox sweeper PublishFailures — a persistent publish ' +
        'failure in ANY registered outbox table (demo_outbox … hub_outbox); investigate ' +
        'the quarantined row (5 failed attempts) via the sweeper logs (table + row id)',
      metric: new cloudwatch.Metric({
        namespace: 'Galaxy',
        metricName: 'PublishFailures',
        statistic: 'Sum',
        period: Duration.minutes(5),
      }),
      evaluationPeriods: 1,
      threshold: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // ------------------------------------------------------- demo publisher
    // IAM-authenticated `aws lambda invoke` ONLY — no function URL, no HTTP
    // route (TM-02). Writes demo_outbox rows and publishes via the hub
    // boundary as `urn:galaxy:demo` (D10) with an M2M token from Secrets
    // Manager. Publishing is an HTTPS call — no IAM needed for it.
    const tokenEndpoint = `https://${USER_POOL_DOMAIN}.auth.${region}.amazoncognito.com/oauth2/token`;
    const demoPublisherFunction = new GalaxyPythonFunction(this, 'DemoPublisherFunction', {
      component: 'event-hub',
      entry: path.join(__dirname, '..', '..', 'services', 'event-hub'),
      handler: 'event_hub.demo.publisher.handler',
      description: 'Galaxy demo publisher (add-event-hub)',
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // The hub API's POST /publish URL (this stack's output).
        GALAXY_HUB_PUBLISH_URL: `${hubApi.api.apiEndpoint}${API_BASE}/publish`,
        // The M2M token exchange (Identity stack outputs): the Cognito token
        // endpoint + the confidential M2M client id. The client SECRET stays
        // in Secrets Manager (read at run time, never an env var).
        GALAXY_AUTH_TOKEN_ENDPOINT: tokenEndpoint,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The M2M client secret for the hub publish call (the delivered
        // secret; the wildcard is confined to the galaxy secret path — the
        // Secrets Manager ARN carries a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });

    // -------------------------------------------------------- demo consumer
    // SQS event-source-mapping handler (batchSize: 1) — no function URL
    // (TM-02). Dedupe claim + fault check + process (design › Q6).
    const demoConsumerFunction = new GalaxyPythonFunction(this, 'DemoConsumerFunction', {
      component: 'event-hub',
      entry: path.join(__dirname, '..', '..', 'services', 'event-hub'),
      handler: 'event_hub.demo.consumer.handler',
      description: 'Galaxy demo consumer (add-event-hub)',
      timeout: Duration.seconds(60),
      environment: {
        GALAXY_DEDUPE_TABLE: DEDUPE_TABLE,
        GALAXY_DEMO_FAULTS_TABLE: FAULTS_TABLE,
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:DeleteItem',
          ],
          resources: [dedupeTable.tableArn, faultsTable.tableArn],
        }),
      ],
    });

    // ------------------------------------------- demo consumer queue + DLQ + ESM
    // The pre-provisioned delivery pipeline (design › Provisioning and
    // retirement — the chicken-and-egg resolution): the consumer's stack owns
    // its queue + DLQ + ESM at deploy time; the hub's registration is
    // ensure-idempotent and verifies the dead-letter policy. The queue carries
    // NO `owner=event-hub` tag, so the hub never deletes it on unregister.
    const demoDlq = new sqs.Queue(this, 'DemoDeliveryDlq', {
      queueName: `${QUEUE_PREFIX}-${DEMO_CONSUMER_ID}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const demoQueue = new sqs.Queue(this, 'DemoDeliveryQueue', {
      queueName: `${QUEUE_PREFIX}-${DEMO_CONSUMER_ID}`,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout (design: 60 s; the function timeout is
      // also 60 s).
      visibilityTimeout: Duration.seconds(60),
      deadLetterQueue: { queue: demoDlq, maxReceiveCount: 5 },
    });

    // Queue policy: the bus rule's delivery permission (EventBridge → SQS in
    // the same account; the hub creates the rule at registration time) + the
    // SSL-only enforcement (AwsSolutions-SQS4: an explicit Deny of non-TLS
    // requests). Restricted to EventBridge from this account over TLS — no
    // public queue URLs (design › Security and IAM).
    demoQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        principals: [new iam.ServicePrincipal('events.amazonaws.com')],
        actions: ['sqs:SendMessage'],
        resources: [demoQueue.queueArn],
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          Bool: { 'aws:SecureTransport': 'true' },
        },
      }),
    );
    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // EventBridge delivery and the ESM both use HTTPS, so this never blocks a
    // legitimate caller.
    demoQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [demoQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The consumer's ESM role: consume the delivery queue (the grant lands on
    // the consumer's execution role).
    demoQueue.grantConsumeMessages(demoConsumerFunction);

    // The event source mapping (design: batchSize 1, function timeout 60 s).
    new lambda.EventSourceMapping(this, 'DemoConsumerEsm', {
      eventSourceArn: demoQueue.queueArn,
      target: demoConsumerFunction,
      batchSize: 1,
      reportBatchItemFailures: true,
    });

    // ------------------------------------------- shared activation probe queue
    // fix-event-hub-followups (design › Security and IAM — CDK changes): the
    // registration activation canary (D1) is delivered to this shared,
    // hub-owned queue BEFORE the consumer target is attached; `verify_activation`
    // long-polls it for the canary marker, then `swap_targets` moves delivery
    // to the consumer queue. The name `galaxy-eventhub-_probe` is
    // collision-proof by grammar: the underscore is invalid in the consumer-id
    // grammar (`^[a-z][a-z0-9-]{1,39}$`), so no consumer registration can ever
    // produce it, while the name still matches the delivered `galaxy-eventhub-*`
    // SQS IAM namespace (no new resource-ARN grant needed for
    // ReceiveMessage/DeleteMessage/GetQueueUrl — threat-model T-14). 300 s
    // retention, 5 s visibility timeout, NO DLQ (an internal probe has nothing
    // to redrive), and the `owner=event-hub` tag (an ownership marker only:
    // the queue is CDK-managed and stack-owned — the hub code never deletes
    // it, and registration compensation deletes only the provisioning
    // record's delivery queue and DLQ; unlike the demo queue, which
    // deliberately carries no owner tag).
    const probeQueue = new sqs.Queue(this, 'ProbeQueue', {
      queueName: `${QUEUE_PREFIX}-_probe`,
      retentionPeriod: Duration.seconds(300),
      visibilityTimeout: Duration.seconds(5),
    });
    Tags.of(probeQueue).add('owner', 'event-hub');

    // Same EventBridge delivery resource policy as the delivered demo queue
    // (Allow events.amazonaws.com → sqs:SendMessage from this account over
    // TLS) plus the SSL-only deny (AwsSolutions-SQS4). The hub creates the
    // probe-targeted rule at registration time; this policy is what lets the
    // bus deliver the canary.
    probeQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        principals: [new iam.ServicePrincipal('events.amazonaws.com')],
        actions: ['sqs:SendMessage'],
        resources: [probeQueue.queueArn],
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          Bool: { 'aws:SecureTransport': 'true' },
        },
      }),
    );
    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request.
    // The EventBridge delivery and the hub's long-poll both use HTTPS, so
    // this never blocks a legitimate caller.
    probeQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [probeQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'EventHubApiUrl', {
      value: hubApi.api.apiEndpoint,
      description: 'Event-hub HTTP API endpoint',
    });
    new CfnOutput(this, 'EventBusName', { value: BUS_NAME });
    new CfnOutput(this, 'DedupeTableName', { value: dedupeTable.tableName });
    new CfnOutput(this, 'DemoFaultsTableName', { value: faultsTable.tableName });
    // The internal Lambdas' names (the demo script invokes the publisher via
    // `aws lambda invoke`; the names are not secrets).
    new CfnOutput(this, 'DemoPublisherFunctionName', {
      value: demoPublisherFunction.functionName,
    });
    new CfnOutput(this, 'DemoConsumerFunctionName', {
      value: demoConsumerFunction.functionName,
    });
    new CfnOutput(this, 'EventHubSweeperFunctionName', {
      value: sweeperFunction.functionName,
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons). Every finding here is
    // either a by-design choice for this showcase change (recorded in the
    // design / threat model) or a CDK custom-resources framework internal that
    // Galaxy does not control.

    // APIG4 — the hub API authenticates in the handler (tmf_handler with
    // auth=AuthConfig(...)), not at the gateway (design › Security and IAM).
    // The authorizer seam is deliberately unset; unauthenticated requests
    // reach the Lambda (stage-throttled 100 rps / 50 burst, TM-04) and are
    // rejected with a TMF 401.
    Validations.of(hubApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (tmf_handler auth=AuthConfig) is the decided mechanism ' +
        '(design › Security and IAM); the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50, ' +
        'TM-04) and rejected with a TMF 401 in application code.',
    });

    // DDB3 — PITR off in dev (galaxy-aws-deploy skill). The dedupe table holds
    // ephemeral 7-day-TTL claims; the faults table holds one demo flag.
    const ddb3Reason =
      'Point-in-time Recovery is off in dev (galaxy-aws-deploy skill); the table holds ' +
      'ephemeral demo/dedupe data (7-day TTL claims / a single demo fault flag), not ' +
      'durable records.';
    Validations.of(dedupeTable).acknowledge({ id: 'AwsSolutions-DDB3', reason: ddb3Reason });
    Validations.of(faultsTable).acknowledge({ id: 'AwsSolutions-DDB3', reason: ddb3Reason });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the hub API (receive-without-delete) and the consumer's ESM read from it;
    // there is no external principal. SSL-only enforcement is applied to the
    // delivery queue (the surface EventBridge writes to).
    Validations.of(demoDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the delivery ' +
        'queue, the surface EventBridge writes to (design › Security and IAM).',
    });

    // SQS3 — the probe queue deliberately has NO DLQ: it is an internal
    // activation probe (synthetic canary markers only, consumed and deleted
    // during registration verification); an internal probe has nothing to
    // redrive (design › Security and IAM, fix-event-hub-followups).
    Validations.of(probeQueue).acknowledge({
      id: 'AwsSolutions-SQS3',
      reason:
        'The probe queue is an internal registration-activation probe (synthetic canary ' +
        'markers only, consumed and deleted during verification); an internal probe has ' +
        'nothing to redrive, so it carries no DLQ by design (design › Security and IAM, ' +
        'fix-event-hub-followups).',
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
    // statements (design › Security and IAM).
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › Security and IAM).';
    // IAM5 — the hub API role's rule/queue grants use the `galaxy-eventhub-*`
    // namespace wildcard (the hub provisions per-registration queues/rules at
    // runtime; the wildcard IS the least-privilege namespace), the sweeper's
    // reconciliation grants use the same rule-namespace wildcard plus the
    // `rule/<bus>/*` form EventBridge evaluates ListRules against (DEF-6.2-3),
    // the sweeper's queue-reclaim grant uses the `galaxy-eventhub-*` queue
    // namespace (m-0372), and the demo publisher's secret grant uses a
    // trailing wildcard (Secrets Manager ARNs carry a random suffix, confined
    // to the galaxy secret path).
    const iam5Reason =
      'The wildcard is the least-privilege namespace: the hub API role is scoped to the ' +
      'galaxy-eventhub-* rule/queue namespace (per-registration resources are provisioned ' +
      'at runtime, design › Provisioning and retirement); the sweeper reconciliation ' +
      'grants (fix-event-hub-followups D3) use the same galaxy-eventhub-* rule namespace ' +
      'plus rule/galaxy-events/* (the resource form EventBridge evaluates ' +
      'events:ListRules against, DEF-6.2-3); the sweeper queue-reclaim grant ' +
      '(m-0372) uses the galaxy-eventhub-* queue namespace; the demo publisher ' +
      'secret grant uses a trailing wildcard confined to the ' +
      'galaxy/dev/identity secret path (Secrets Manager ARNs carry a random suffix).';

    for (const fn of [
      migrationFunction,
      seedFunction,
      apiFunction,
      sweeperFunction,
      demoPublisherFunction,
      demoConsumerFunction,
    ]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (api + sweeper + demo publisher
    // roles; the sweeper gained the galaxy-eventhub-* rule namespace in
    // fix-event-hub-followups).
    for (const fn of [apiFunction, sweeperFunction, demoPublisherFunction]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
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
    for (const provider of [migrationProvider, seedProvider]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}