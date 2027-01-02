import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as appsync from 'aws-cdk-lib/aws-appsync';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { CfnOutput, Duration, Expiration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The portal events stack (add-pm-assignment-and-checklists task 11.4;
 * design › UI › Live updates + Integration › AppSync Events bridge;
 * threat-model TM-1/B4; absorbs the former task 7.2):
 * `Galaxy-dev-PortalEvents`.
 *
 * - **AppSync Events API** (`galaxy-dev-portal-events`) with the two channel
 *   namespaces backing the pinned channel families:
 *   `projects` → `/projects/{projectId}` (delivered project events + the three
 *   new PM-workspace event types + the recall/bypass
 *   `ProjectTaskStateChangeEvent`) and `users` → `/users/{userId}/followups`
 *   (assignment and task-assignment events where the user is the new or
 *   previous owner only — no checklist-item routing).
 * - **Publish-side API key held by the bridge Lambda ONLY (TM-1):** the
 *   Events API API key is an `AWS::AppSync::ApiKey` whose value is written to
 *   the Secrets Manager secret `galaxy/dev/appsync/events-api-key` (the
 *   delivered notifications convention) via `Fn::GetAtt` — never a literal,
 *   never a stack output, never in any client bundle. The bridge Lambda reads
 *   the secret at runtime (`GALAXY_APPSYNC_EVENTS_API_KEY_SECRET`); its role
 *   holds the scoped `GetSecretValue` grant. Browser subscriptions use the
 *   AppSync Events **Lambda authorizer** (task 11.5, TM-1): a dedicated Python
 *   Lambda (`infra/lambda/portal-events-authorizer/`, bundled with py-common)
 *   wired on the API as the `AWS_LAMBDA` auth provider for connection and
 *   subscribe, while publish stays API key-only (the bridge). The authorizer
 *   requires a valid Cognito user JWT, enforces token `sub` == path `{userId}`
 *   on `/users/{userId}/*` and assigned-customer coverage on
 *   `/projects/{projectId}` (PGM supervised union; admins pass) through the
 *   decision-time DSQL reads; its role holds scoped DSQL connect grants only.
 *   Authorizer result caching is disabled (TTL 0) so coverage re-evaluates on
 *   every connect/subscribe.
 * - **Bridge consumer queue + handler:** `galaxy-eventhub-portal-events` +
 *   DLQ (maxReceiveCount 5) + ESM (batch 10, ReportBatchItemFailures) on the
 *   handler `galaxy_portal_events_bridge.handler.lambda_handler`
 *   (`infra/lambda/portal-events-bridge/src/...` — a stdlib-only handler
 *   bundled as the source asset; no third-party dependencies, boto3 is
 *   runtime-provided). The queue is registered with the hub via the delivered
 *   `project-management-hub-registration` asset with a SINGLE component-scoped
 *   listener (`sqs:portal-events`, `component=project-management`) — the hub
 *   query grammar is single-valued per key, so the one component queue covers
 *   every project-management event type (the 11 delivered + the 3 new); no
 *   per-event-type registration, listener or queue is created.
 *
 * **Hub acceptance (formerly task 7.2):** the project-management publisher's
 * delivered Cedar binding (`ProjectManagementPublishBinding` in
 * `project-management-stack.ts`) pins `Client::<project-management>` to
 * `context.sourceComponent == "project-management"` with NO event-type
 * condition, so every event the component emits — including the three new
 * types and the recall/bypass state event — is accepted by the hub with no
 * new registration, listener or queue on the publisher side. The delivered
 * project-management stack is not modified.
 *
 * **Deploy order:** Foundation → Identity → ComponentIdentities → EventHub →
 * ProjectManagement → **PortalEvents** (consumes EventHub's apiEndpoint and
 * the ComponentIdentities project-management M2M client id for the hub
 * registration; the stack-level dependency on ProjectManagement follows the
 * operator runbook order — the bridge consumes project-management events;
 * one-way edges, no CFN cycle).
 *
 * **Idle cost:** usage-based only (AppSync Events, Lambda, SQS, Secrets
 * Manager) — no hourly-charged resource; deletion protection off; all
 * resources `RemovalPolicy.DESTROY` (dev).
 */
export interface PortalEventsStackProps extends cdk.StackProps {
  /** The hub HTTP API endpoint (EventHub output) — the deploy-time listener
   * registration's target (`GALAXY_HUB_API_URL`). */
  readonly hubApiUrl: string;
  /** The Cognito client-credentials token endpoint (Identity) — the
   * registration CR's M2M token exchange (`GALAXY_AUTH_TOKEN_ENDPOINT`). */
  readonly authTokenEndpoint: string;
  /**
   * The dedicated project-management M2M client id (ComponentIdentities,
   * ADR-0004) — reused for the deploy-time listener registration only; its
   * delivered `projectManagementRegisterHub` Cedar permit grants `registerHub`
   * for this client (no new Cedar policy). The client's SECRET stays in
   * Secrets Manager (`galaxy/dev/project-management/m2m-client-secret`).
   */
  readonly m2mClientId: string;
  /**
   * The shared Foundation Aurora DSQL cluster endpoint — the task 11.5
   * authorizer's `GALAXY_DSQL_HOST` for its decision-time identity-directory
   * and project-customer reads.
   */
  readonly dsqlClusterEndpoint: string;
  /**
   * The shared Foundation Aurora DSQL cluster ARN — the authorizer execution
   * role's scoped `dsql:DbConnect` / `dsql:DbConnectAdmin` grant.
   */
  readonly dsqlClusterArn: string;
  /**
   * The Cognito user pool id (Identity) — the authorizer's
   * `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` (the pool JWKS).
   */
  readonly userPoolId: string;
  /**
   * The PKCE web client id (Identity) — the authorizer's
   * `GALAXY_AUTH_AUDIENCE` (browser user tokens only; no M2M client).
   */
  readonly webClientClientId: string;
}

/** The Events API name (CfnApi Name pattern, ≤50 chars). */
const EVENTS_API_NAME = 'galaxy-dev-portal-events';
/** The publish-side API key's Secrets Manager secret name (the delivered
 * notifications convention: `galaxy/dev/appsync/events-api-key`). */
const EVENTS_API_KEY_SECRET_NAME = 'galaxy/dev/appsync/events-api-key';
/** The hub-derived consumer queue name for `sqs:portal-events`
 * (`galaxy-eventhub-<consumerId>`); no `owner=event-hub` tag, so the hub never
 * deletes a pre-provisioned queue. */
const BRIDGE_QUEUE_NAME = 'galaxy-eventhub-portal-events';
/** The TMF688 listener callback + the component-scoped query (all
 * project-management events; single-valued query grammar). */
const BRIDGE_CALLBACK = 'sqs:portal-events';
const BRIDGE_QUERY = 'component=project-management';
/** The bridge handler entry (stdlib-only source asset). */
const BRIDGE_HANDLER = 'galaxy_portal_events_bridge.handler.lambda_handler';
/** The TM-1 subscription authorizer handler entry (uv project bundled with
 * py-common: Cognito JWT verification + decision-time DSQL coverage reads). */
const AUTHORIZER_HANDLER = 'galaxy_portal_events_authorizer.handler.lambda_handler';
/** The delivered project-management M2M client secret path (the registration
 * CR's scoped read; the delivered hub-registration asset reads it at run time). */
const PM_M2M_SECRET_NAME = 'galaxy/dev/project-management/m2m-client-secret';

export class PortalEventsStack extends cdk.Stack {
  /** The AppSync Events HTTP publish endpoint (`https://<httpDns>/event`) — the
   * bridge Lambda's fixed publish target. */
  public readonly eventsHttpEndpoint: string;
  /**
   * The AppSync Events realtime endpoint — the portal's subscription URL
   * (`wss://<host>/event/realtime`, always matching `^wss://[^/]+/event/realtime$`).
   *
   * Documented contract (task 6.4; design › D11 and Hosting; threat-model
   * RR-7, I-12): this address is a **public identifier**. It carries no key, secret or token
   * — no query, fragment or userinfo — and is safe to publish in the portal's
   * public runtime config (`VITE_APPSYNC_EVENTS_URL`) and to derive the single
   * `wss://<host>` `connect-src` entry from (`Fn.select(2, Fn.split('/', url))`,
   * task 6.5). The publish-side API key stays in Secrets Manager for the bridge
   * Lambda only; every connect and subscribe is authorized per request by the
   * Lambda authorizer (task 11.5, result caching disabled).
   */
  public readonly eventsRealtimeEndpoint: string;

  constructor(scope: Construct, id: string, props: PortalEventsStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'portal-events');

    const region = this.region;
    const account = this.account;

    // ----------------------------------- TM-1 subscription Lambda authorizer
    // The load-bearing subscription-side control (task 11.5; design › UI ›
    // Live updates › Subscription-side authentication; threat-model TM-1/S13):
    // a Python 3.13 Lambda bundled with galaxy-common (uv local bundling copies
    // the workspace library), with scoped DSQL connect grants only — the
    // decision-time identity-directory and project-customer reads run on the
    // shared Foundation cluster. Its env carries the Cognito issuer/JWKS and
    // the PKCE web client as the only audience (browser user tokens); never the
    // publish-side API key or the M2M secret.
    const authorizerFunction = new GalaxyPythonFunction(
      this,
      'PortalEventsAuthorizerFunction',
      {
        component: 'portal-events',
        entry: path.join(__dirname, '..', 'lambda', 'portal-events-authorizer'),
        handler: AUTHORIZER_HANDLER,
        description:
          'Galaxy portal events AppSync Lambda authorizer - Cognito JWT + per-user / project-customer channel scope (TM-1, add-pm-assignment-and-checklists 11.5)',
        // AppSync Lambda authorizers have a 10 s platform timeout; keep the
        // function at the same bound (its decision reads are two small DSQL
        // queries).
        timeout: Duration.seconds(10),
        memorySize: 256,
        environment: {
          GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
          GALAXY_DSQL_REGION: region,
          // ICA-12: connects as the shared-cluster `admin` DSQL role (the
          // delivered project-management pattern — no per-component DSQL role
          // exists on the shared Foundation cluster).
          GALAXY_DSQL_USER: 'admin',
          GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
          GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
          // Browser user tokens only: the PKCE web client id. No M2M client
          // id — an M2M token is not a subscription principal (TM-1).
          GALAXY_AUTH_AUDIENCE: props.webClientClientId,
        },
        policyStatements: [
          // DSQL connect only (design › Security and IAM): no VP, no DynamoDB,
          // no SQS, no Secrets Manager.
          new iam.PolicyStatement({
            actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
            resources: [props.dsqlClusterArn],
          }),
        ],
      },
    );

    // ------------------------------------------------------ AppSync Events API
    // Auth (TM-1): the shared API key is publish-side only (the bridge Lambda
    // holds it); browser connections and subscriptions are authorized by the
    // task 11.5 Lambda authorizer (`AWS_LAMBDA`), and publish stays `API_KEY`.
    // The API key is a NAMED key so its CfnApiKey is addressable for the secret
    // below. Authorizer result caching is disabled (TTL 0): the decision reads
    // coverage at decision time, so an unassignment revokes the next subscribe.
    const eventsApi = new appsync.EventApi(this, 'PortalEventsApi', {
      apiName: EVENTS_API_NAME,
      authorizationConfig: {
        authProviders: [
          {
            authorizationType: appsync.AppSyncAuthorizationType.API_KEY,
            apiKeyConfig: {
              name: 'PortalBridgePublishKey',
              description: 'Publish-side AppSync Events key held by the portal bridge Lambda only',
              // Maximum 1 year; refreshed on redeploy.
              expires: Expiration.after(Duration.days(364)),
            },
          },
          {
            authorizationType: appsync.AppSyncAuthorizationType.LAMBDA,
            lambdaAuthorizerConfig: {
              handler: authorizerFunction,
              // Decision-time re-evaluation (the handler also returns
              // ttlOverride 0): never cache a coverage decision.
              resultsCacheTtl: Duration.seconds(0),
            },
          },
        ],
        connectionAuthModeTypes: [appsync.AppSyncAuthorizationType.LAMBDA],
        defaultPublishAuthModeTypes: [appsync.AppSyncAuthorizationType.API_KEY],
        defaultSubscribeAuthModeTypes: [appsync.AppSyncAuthorizationType.LAMBDA],
      },
    });

    // The two channel namespaces (the first path segment of the pinned channel
    // families): `projects` → /projects/{projectId}; `users` →
    // /users/{userId}/followups /users/{userId}/notifications.
    eventsApi.addChannelNamespace('ProjectsNamespace', {
      channelNamespaceName: 'projects',
    });
    eventsApi.addChannelNamespace('UsersNamespace', {
      channelNamespaceName: 'users',
    });

    // ---------------------------------------------------- publish API key secret
    // The generated AppSync API key is written to Secrets Manager via
    // Fn::GetAtt (never a literal, never an output, never a client bundle).
    // The secret is the sole channel holding the key value; the bridge
    // Lambda's env names the secret (GALAXY_APPSYNC_EVENTS_API_KEY_SECRET) and
    // reads it at runtime with the scoped GetSecretValue grant below.
    const publishKey = eventsApi.apiKeys['PortalBridgePublishKey'];
    const eventsApiKeySecret = new secretsmanager.Secret(this, 'EventsApiKeySecret', {
      secretName: EVENTS_API_KEY_SECRET_NAME,
      description:
        'Publish-side AppSync Events API key held by the portal events bridge Lambda only (never a client bundle)',
      secretStringValue: cdk.SecretValue.resourceAttribute(publishKey.attrApiKey),
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // --------------------------------------------------------- bridge Lambda
    // Stdlib-only Python handler (urllib + lazy boto3): bundled as the source
    // asset, no uv dependency graph. Python 3.13 / arm64 / 14-day log group;
    // its role is auto-created minimal (CloudWatch Logs) plus the scoped grants
    // below. The publish env carries the secret NAME, never the key value.
    const bridgeLogGroup = new logs.LogGroup(this, 'PortalEventsBridgeLogGroup', {
      retention: logs.RetentionDays.TWO_WEEKS,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const bridgeFunction = new lambda.Function(this, 'PortalEventsBridgeFunction', {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: BRIDGE_HANDLER,
      memorySize: 256,
      // Batch 10 × up to 5 s publish timeout: 60 s covers a batch invocation;
      // a redelivered record is safe (AppSync publish is idempotent per event id).
      timeout: Duration.seconds(60),
      description:
        'Galaxy portal events bridge — project-management events → AppSync Events (add-pm-assignment-and-checklists 11.4)',
      code: lambda.Code.fromAsset(
        path.join(__dirname, '..', 'lambda', 'portal-events-bridge', 'src'),
      ),
      environment: {
        // The AppSync Events HTTP publish endpoint (POST https://<httpDns>/event).
        GALAXY_APPSYNC_EVENTS_ENDPOINT: `https://${eventsApi.httpDns}/event`,
        // The Secrets Manager secret reference (name), read at runtime — the
        // API key value is never an env value.
        GALAXY_APPSYNC_EVENTS_API_KEY_SECRET: EVENTS_API_KEY_SECRET_NAME,
      },
      logGroup: bridgeLogGroup,
    });
    bridgeFunction.applyRemovalPolicy(RemovalPolicy.DESTROY);
    // The bridge Lambda is the ONLY holder of the publish-side API key grant.
    eventsApiKeySecret.grantRead(bridgeFunction);

    // ------------------------------------------- bridge consumer queue + DLQ
    // The hub-derived delivery queue (`galaxy-eventhub-<consumerId>`) plus a
    // DLQ (maxReceiveCount 5 — AGENTS.md §2.4). No `owner=event-hub` tag: the
    // queue is owned by this stack and never mutated/deleted by the hub.
    const bridgeDlq = new sqs.Queue(this, 'PortalBridgeDlq', {
      queueName: `${BRIDGE_QUEUE_NAME}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const bridgeQueue = new sqs.Queue(this, 'PortalBridgeQueue', {
      queueName: BRIDGE_QUEUE_NAME,
      retentionPeriod: Duration.days(4),
      // 300 s covers a 60 s batch invocation plus redelivery headroom; a
      // redelivered record is safe (publish is idempotent per event id).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: bridgeDlq, maxReceiveCount: 5 },
    });

    // Queue policy (the delivered delivery-queue pattern): SendMessage ONLY
    // from EventBridge (the hub bus rule target) from this account over TLS —
    // plus the explicit non-TLS deny (AwsSolutions-SQS4). The queue policy is
    // the authorization boundary for the async entry (no Cedar step).
    bridgeQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        principals: [new iam.ServicePrincipal('events.amazonaws.com')],
        actions: ['sqs:SendMessage'],
        resources: [bridgeQueue.queueArn],
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          Bool: { 'aws:SecureTransport': 'true' },
        },
      }),
    );
    bridgeQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [bridgeQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The bridge's consume grants: ReceiveMessage/DeleteMessage/
    // GetQueueAttributes/ChangeMessageVisibility on the queue + DLQ ONLY.
    bridgeQueue.grantConsumeMessages(bridgeFunction);
    bridgeDlq.grantConsumeMessages(bridgeFunction);

    // The event source mapping: batch 10, ReportBatchItemFailures — one bad
    // record must not redeliver the whole batch; transient failures raise per
    // record → redelivery → DLQ after 5.
    new lambda.EventSourceMapping(this, 'PortalBridgeEsm', {
      eventSourceArn: bridgeQueue.queueArn,
      target: bridgeFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // ----------------------------- hub listener registration (delivered asset)
    // One component-scoped TMF688 listener registration: `sqs:portal-events`
    // with query `component=project-management` (single-valued query grammar)
    // — the ONE queue/listener carries all 14 project-management event types.
    // Reuses the delivered `project-management-hub-registration` asset
    // (ensure-idempotent: 201 created / 409 AlreadyRegistered → success; the
    // per-callback Idempotency-Key `...#sqs:portal-events` prevents collision
    // with the component's own registration). It authenticates with the
    // delivered project-management M2M client (its `registerHub` Cedar permit
    // already covers this call — no new Cedar policy) whose secret is read at
    // runtime from Secrets Manager.
    const registrationFunction = new GalaxyPythonFunction(this, 'PortalHubRegistrationFunction', {
      component: 'portal-events',
      entry: path.join(__dirname, '..', 'lambda', 'project-management-hub-registration'),
      handler: 'galaxy_project_management_hub_registration.handler.lambda_handler',
      description:
        'Galaxy portal-events deploy-time hub listener registration custom resource (add-pm-assignment-and-checklists 11.4)',
      timeout: Duration.minutes(2),
      environment: {
        GALAXY_HUB_API_URL: props.hubApiUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: PM_M2M_SECRET_NAME,
      },
      policyStatements: [
        // Registration function: the project-management M2M secret read ONLY
        // (it calls the hub's HTTPS endpoint; no DSQL, no SQS, no VP, no
        // AppSync). The wildcard is confined to the PM secret path (Secrets
        // Manager ARNs carry a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${PM_M2M_SECRET_NAME}*`,
          ],
        }),
      ],
    });
    const registrationProvider = new cr.Provider(this, 'PortalHubRegistrationProvider', {
      onEventHandler: registrationFunction,
    });
    const registrationResource = new cdk.CustomResource(this, 'PortalHubRegistration', {
      serviceToken: registrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyPortalEventsHubRegistration',
      // Deploy-time visibility in CFN events; the handler prefers them over
      // its env defaults.
      properties: {
        Callback: BRIDGE_CALLBACK,
        Query: BRIDGE_QUERY,
      },
    });
    // The hub verifies the pre-provisioned queue's dead-letter policy at
    // registration time, so the CR must run after the queue exists.
    registrationResource.node.addDependency(bridgeQueue);

    // ---------------------------------------------------------------- outputs
    this.eventsHttpEndpoint = `https://${eventsApi.httpDns}/event`;
    // Public identifier contract (task 6.4; design › D11 and Hosting; RR-7):
    // fixed `wss://` + the Events API realtime DNS host + `/event/realtime`;
    // no key, secret, token, query or fragment ever enters this value.
    this.eventsRealtimeEndpoint = `wss://${eventsApi.realtimeDns}/event/realtime`;
    new CfnOutput(this, 'EventsApiHttpEndpoint', {
      value: this.eventsHttpEndpoint,
      description: 'AppSync Events HTTP publish endpoint (bridge Lambda only)',
    });
    new CfnOutput(this, 'EventsApiRealtimeEndpoint', {
      value: this.eventsRealtimeEndpoint,
      description: 'AppSync Events real-time (WebSocket) endpoint for the Project Portal',
    });
    new CfnOutput(this, 'BridgeQueueUrl', {
      value: bridgeQueue.queueUrl,
      description: 'Portal events bridge consumer queue URL (the hub bus-rule target)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the delivered
    // component stacks.

    // SMG4 — the publish-side AppSync Events API key is generated at deploy and
    // expires within a year; rotation is a redeploy (a new AppSync key + new
    // secret value), not an automatic Secrets Manager rotation Lambda. The key
    // is publish-side only and scoped to the bridge Lambda (TM-1).
    Validations.of(eventsApiKeySecret).acknowledge({
      id: 'AwsSolutions-SMG4',
      reason:
        'The AppSync Events publish-side API key is generated by AppSync at deploy and stored in ' +
        'Secrets Manager via Fn::GetAtt; it expires within 364 days and is refreshed by redeploying ' +
        'this stack (a new ApiKey + secret value). Automatic periodic rotation would need a custom ' +
        'rotation Lambda, which is out of scope for the dev showcase; the key is publish-side only ' +
        'and read only by the bridge Lambda (TM-1).',
    });

    // SQS4 — the DLQ is internal: only SQS redrive writes to it and only the
    // bridge ESM reads from it; no external principal. SSL-only enforcement is
    // applied to the bridge queue (the surface EventBridge writes to).
    Validations.of(bridgeDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The bridge DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the bridge consumer ' +
        'queue, the surface EventBridge writes to.',
    });

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    // IAM4 — the Lambda execution roles carry the standard AWS-managed CloudWatch
    // Logs policy (AWSLambdaBasicExecutionRole) plus scoped least-privilege
    // inline statements.
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements.';
    // IAM5 — the hub-registration role's M2M secret grant uses a trailing
    // wildcard (Secrets Manager ARNs carry a random suffix), confined to the
    // project-management secret path, never account-wide.
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the hub-registration role\'s ' +
      'M2M-secret grant uses a trailing wildcard confined to the galaxy/dev/project-management ' +
      'secret path; it is never account-wide. The bridge role\'s API-key secret grant uses the ' +
      'exact secret ARN.';
    for (const fn of [bridgeFunction, registrationFunction, authorizerFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only on the registration function's scoped M2M secret wildcard; the
    // bridge role's API-key grant is the exact secret ARN and needs no IAM5.
    if (registrationFunction.role) {
      Validations.of(registrationFunction.role).acknowledge({
        id: 'AwsSolutions-IAM5',
        reason: iam5Reason,
      });
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    Validations.of(registrationProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(registrationProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(registrationProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}
