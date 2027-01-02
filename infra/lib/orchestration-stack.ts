import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as verifiedpermissions from 'aws-cdk-lib/aws-verifiedpermissions';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyDurableFunction } from './constructs/galaxy-durable-function';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME } from './integration-hub-stack';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The orchestration stack (add-orchestration task 7.2; design › Security and
 * IAM / Migration Plan 6 — `Galaxy-dev-Orchestration`): the TMF701
 * orchestration component — the HTTP API + router Lambda (handler-side auth,
 * the delivered pattern), the plan coordinator consumer Lambda (THREE SQS
 * ESMs — one per hub delivery queue, batch 10, ReportBatchItemFailures), the
 * **plan-item durable function** (the repository's FIRST Lambda Durable
 * Functions use — ADR-0020: durable execution enabled at creation, published
 * version + `live` alias, `AWSLambdaBasicDurableExecutionRolePolicy`,
 * self-invoke for the 1-year rollover, NO SendDurableExecutionCallback* — it
 * is the waiter), the jeopardy/reconciliation sweeper (EventBridge Scheduler
 * rate(5 min)), the THREE delivery queues + DLQs (the producer-trust
 * invariant m-0919/m-1119), the DSQL-migration custom resource and the
 * deploy-time hub listener registration custom resource (THREE TMF688
 * registrations with DISTINCT consumer_ids — design › Integration Q6, the
 * m-1253 decision m-1259).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub →
 * IntegrationHub → **Orchestration** (the last; it consumes every platform
 * stack's outputs).
 *
 * **ADR-0004:** the dedicated M2M publisher client is **consumed, not
 * provisioned** here — its client id comes from the `ComponentIdentities`
 * registry stack (`m2mClientId` prop). The client SECRET stays in Secrets
 * Manager (`galaxy/dev/orchestration/m2m-client-secret`), written by the
 * ComponentIdentities provisioner, read at run time from every function that
 * needs it, each with `GetSecretValue` scoped to the secret path.
 *
 * **Cedar (board m-1143):** the client-id-pinned policies live HERE, not in
 * the Identity stack — they interpolate the orchestration M2M client id,
 * which ComponentIdentities provisions AFTER Identity (an Identity reference
 * would close a CFN cycle); the delivered service-ordering precedent
 * (serviceOrderingCommand / serviceOrderingRegisterHub /
 * serviceOrderingPublishBinding in Galaxy-dev-ServiceOrdering). The
 * client-id-independent entries (the two schema actions + the role-keyed
 * grants — m-1129/TM-ORCH-01) live in the Identity stack.
 *
 * **TM-ORCH-03 (cross-stack grant):** the hub's durable-completion grant
 * (SendDurableExecutionCallbackSuccess/Failure on this stack's plan-item
 * function ARN) lives in the IntegrationHub stack as a DETERMINISTIC ARN
 * string (board m-0751 precedent — a cross-stack token reference would close
 * a CFN cycle: this stack consumes the hub's API endpoint as
 * GALAXY_HUB_URL). That is why the plan-item function pins an explicit
 * `functionName` ({@link ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}).
 */
export interface OrchestrationStackProps extends cdk.StackProps {
  /** DSQL cluster endpoint (Foundation) — `GALAXY_DSQL_HOST`. */
  readonly dsqlClusterEndpoint: string;
  /** DSQL cluster ARN (Foundation) — for the `dsql:DbConnect`/`DbConnectAdmin` grants. */
  readonly dsqlClusterArn: string;
  /** Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME`. */
  readonly idempotencyTableName: string;
  /** The shared dedupe table name (EventHub) — `GALAXY_DEDUPE_TABLE` (coordinator). */
  readonly dedupeTableName: string;
  /** The EXISTING Verified Permissions policy store id (Identity). */
  readonly policyStoreId: string;
  /** The policy store's ARN (Identity) — target of `IsAuthorized` (never a hand-built ARN). */
  readonly policyStoreArn: string;
  /** The Cognito user pool id (Identity) — `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`. */
  readonly userPoolId: string;
  /** The PKCE client id (Identity) — part of `GALAXY_AUTH_AUDIENCE`. */
  readonly webClientClientId: string;
  /** The hub publish-boundary URL (EventHub) — `GALAXY_HUB_PUBLISH_URL` (ADR-0001). */
  readonly hubPublishUrl: string;
  /** The hub HTTP API endpoint (EventHub) — the deploy-time listener registration POSTs `{hubApiUrl}/tmf-api/event/v4/hub`. */
  readonly hubApiUrl: string;
  /** The IntegrationHub API endpoint — `GALAXY_HUB_URL` (the plan-item's /invoke + /poll seam; ADR-0016/0017). */
  readonly hubUrl: string;
  /** The ServiceOrdering API endpoint (no trailing path) — `GALAXY_SERVICE_ORDERING_API_URL` (the upstream client appends the TMF641 base + paths). */
  readonly serviceOrderingApiUrl: string;
  /** The ProductOrdering API endpoint (no trailing path) — `GALAXY_PRODUCT_ORDERING_API_URL`. */
  readonly productOrderingApiUrl: string;
  /** The ServiceCatalog API endpoint (no trailing path) — `GALAXY_SERVICE_CATALOG_API_URL` (the published-pattern read). */
  readonly serviceCatalogApiUrl: string;
  /** The client-credentials token endpoint (Identity) — `GALAXY_AUTH_TOKEN_ENDPOINT`. */
  readonly authTokenEndpoint: string;
  /**
   * The dedicated orchestration M2M publisher client id — **consumed** from
   * the `ComponentIdentities` registry stack (ADR-0004), not provisioned here.
   * A deploy-time token; `GALAXY_M2M_CLIENT_ID` + the four Cedar policy
   * interpolations (registerHub, publish binding, the two named-Client report
   * grants — TM-ORCH-05).
   */
  readonly m2mClientId: string;
}

/** The deployed API base path (contract › servers; TMF701 v4). */
const API_BASE = '/tmf-api/processFlowManagement/v4';
/** The service-ordering API base path (the upstream client's base — reports + service-order reads). */
const SERVICE_ORDERING_API_BASE = '/tmf-api/serviceOrderingManagement/v5';
/** The product-ordering API base path (the upstream client's base — product-order reads + reports). */
const PRODUCT_ORDERING_API_BASE = '/tmf-api/productOrderingManagement/v5';
/** The platform scheduling-defaults SSM parameter (add-four-date-model 5.2;
 * ADR-0039, design › Configuration): one platform-level JSON parameter per
 * environment. Hard-coded env `dev` matches the project-management
 * document-policy parameter precedent. SSM parameter ARNs carry no random
 * suffix, so the grants are exact ARN strings — never a wildcard. */
const SCHEDULING_DEFAULTS_PARAMETER = '/galaxy/dev/platform/scheduling-defaults';
/** The shipped scheduling defaults seeded create-once (design › Configuration:
 * lead time 14 days, at-risk window 0 = disabled, strict forecast > basis). */
const DEFAULT_SCHEDULING_DEFAULTS = {
  defaultLeadTimeDays: 14,
  atRiskWindowDays: 0,
} as const;
/** The in-memory scheduling-defaults cache TTL env (ADR-0039: ≤ 30 s). */
const SCHEDULING_DEFAULTS_TTL_SECONDS = '30';
/** The service-catalog API base path (the published-pattern read base). */
const SERVICE_CATALOG_API_BASE = '/tmf-api/serviceCatalogManagement/v5';
/** The dedicated M2M client secret path (Secrets Manager only; the
 * least-privilege scope for every function's `GetSecretValue` — design ›
 * Security and IAM). The client itself is provisioned by the
 * ComponentIdentities registry (ADR-0004). */
const M2M_SECRET_NAME = 'galaxy/dev/orchestration/m2m-client-secret';
/** The THREE hub consumers (design › Integration Q6 — the m-1253 decision
 * m-1259): DISTINCT consumer_ids, one delivery queue each. The hub derives
 * BOTH the bus-rule name and the delivery-queue name from the consumer_id
 * (`galaxy-eventhub-<consumerId>`) and enforces ONE active registration per
 * consumer (migration-0008 `active_consumer_guard`), so each event family
 * needs its own consumer_id — one consumer cannot hold three queries (the
 * query grammar allows a single exact value per key). The ONE coordinator
 * Lambda consumes all three queues (three SQS ESMs on one function) and
 * branches on `detail.type`; TM-ORCH-04 validates each event's `source`
 * against the consuming queue's component. The queues carry NO
 * `owner=event-hub` tag so the hub never deletes them on unregister. */
const HUB_CONSUMERS = [
  { consumerId: 'orchestration-so', component: 'service-ordering' },
  { consumerId: 'orchestration-po', component: 'product-ordering' },
  { consumerId: 'orchestration-self', component: 'orchestration' },
] as const;
/** The legacy single-consumer registration (superseded by the three above —
 * board m-1253): the registration handler RETIRES it at deploy (list +
 * unregister, idempotent) so the stale bus rule and DB row do not dangle
 * after the old `galaxy-eventhub-orchestration` queue is replaced. */
const LEGACY_CONSUMER_IDS = ['orchestration'];
/** The durable execution timeout (design › Workflows: the rollover guard caps
 * every wait at `365d − elapsed − 7d margin`, so an execution never exceeds
 * 365 days; the CDK maximum is 366 days). Async invocation
 * (`InvocationType='Event'`) allows up to the 1-year durable limit;
 * sync/ESM/function-URL invocation would require ≤ 1800 s (AGENTS.md §8.3) —
 * plan items are started asynchronously only. */
const DURABLE_EXECUTION_TIMEOUT = Duration.days(365);
/** The durable execution history retention (CDK default 14 days; dev). */
const DURABLE_RETENTION_PERIOD = Duration.days(14);
/** The plan-item function's per-invocation timeout (Lambda's maximum, 900 s).
 * The durable execution horizon is `durableConfig.executionTimeout` (365
 * days); the Lambda Timeout bounds each invocation segment (the initial run
 * and every replay after a wait — replays skip completed steps, so the active
 * work is bounded; 900 s is the maximum headroom for a replay carrying many
 * steps + SDK step retries). */
const PLAN_ITEM_INVOCATION_TIMEOUT = Duration.minutes(15);

export class OrchestrationStack extends cdk.Stack {
  /** The orchestration HTTP API endpoint. */
  public readonly apiEndpoint: string;

  constructor(scope: Construct, id: string, props: OrchestrationStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'orchestration');

    const region = this.region;
    const account = this.account;

    // The deterministic scheduling-defaults parameter ARN (add-four-date-model
    // 5.2; ADR-0039). SSM parameter ARNs carry no random suffix, so every grant
    // below is an EXACT ARN string — never a wildcard (the RC-PD-1 precedent).
    // Only the seed CR role holds ssm:PutParameter on it (advisory A-2); the
    // coordinator and sweeper execution roles hold ssm:GetParameter only.
    const schedulingDefaultsParameterArn = `arn:aws:ssm:${region}:${account}:parameter${SCHEDULING_DEFAULTS_PARAMETER}`;

    // -------------------------------------------------------- Cedar policies
    // Additive policies in the EXISTING policy store (design › Security and
    // IAM; the `GalaxyIdentity::Action` namespace; `name/`-prefixed VP names
    // per the delivered ICA fix). All four interpolate the CONSUMED
    // ComponentIdentities client-id token (deploy-time tokens; CloudFormation
    // resolves them at deploy — the delivered service-ordering precedent).
    // They live HERE, not in the Identity stack (board m-1143): the client id
    // comes from ComponentIdentities, which deploys AFTER Identity — an
    // Identity reference would close a CFN cycle. The client-id-independent
    // entries (the two schema actions + the role-keyed grants —
    // m-1129/TM-ORCH-01) live in the Identity stack.
    //
    // BUILD-STAGE CEDAR VERIFICATION (the m-0015 lesson — moto cannot prove
    // this): at deploy smoke the orchestration M2M client is ACCEPTED on the
    // report actions, a user without the action is denied 403, and the
    // publisher client claiming another source component is rejected at the
    // hub boundary.
    const registerHubStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"registerHub", resource);';

    const publishBindingStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"publishEvent", resource) ' +
      'when { context.sourceComponent == "orchestration" };';

    // TM-ORCH-05 (pinned): the named-Client report grants — bound to the
    // orchestration M2M client id, NEVER a blanket `principal is Client` (the
    // project-management T14 precedent). Another component's M2M client
    // therefore cannot inherit the report path. Action breadth recorded:
    // manageServiceOrder/manageProductOrder are the narrowest DELIVERED
    // actions covering the report path (the delivered handlers gate
    // fulfillmentStatusReport under the same command action).
    const serviceOrderReportStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"manageServiceOrder", resource);';

    const productOrderReportStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action == GalaxyIdentity::Action::"manageProductOrder", resource);';

    // The legacy-consumer cleanup (board m-1253 decision m-1259): the
    // registration handler retires the superseded single-consumer
    // registration (`orchestration`) at deploy — it needs listHub (find the
    // subscription id) + unregisterHub (DELETE it). Additive, client-id-pinned
    // (the named-Client form, TM-ORCH-05); once retired the cleanup is a
    // no-op (the list finds nothing).
    const hubLegacyCleanupStatement =
      `permit(principal == Client::"${props.m2mClientId}", ` +
      'action in [GalaxyIdentity::Action::"listHub", ' +
      'GalaxyIdentity::Action::"unregisterHub"], resource);';

    const cedarPolicies: Record<string, string> = {
      OrchestrationRegisterHub: registerHubStatement,
      OrchestrationPublishBinding: publishBindingStatement,
      OrchestrationServiceOrderReport: serviceOrderReportStatement,
      OrchestrationProductOrderReport: productOrderReportStatement,
      OrchestrationHubLegacyCleanup: hubLegacyCleanupStatement,
    };
    for (const [name, statement] of Object.entries(cedarPolicies)) {
      new verifiedpermissions.CfnPolicy(this, name, {
        policyStoreId: props.policyStoreId,
        // The Verified Permissions API requires the `name/` prefix (ICA fix).
        name: `name/${name.charAt(0).toLowerCase()}${name.slice(1)}`,
        definition: { static: { statement } },
      });
    }

    // ------------------------------------------- plan-item durable function
    // The repository's FIRST Lambda Durable Functions use (ADR-0020; design ›
    // Workflows). Created WITH durable execution enabled (it cannot be added
    // later); published version + `live` alias (invocations use the QUALIFIED
    // alias ARN — unqualified fails); the execution role carries
    // AWSLambdaBasicDurableExecutionRolePolicy (via the construct) + the
    // scoped grants below + `lambda:InvokeFunction` on its OWN alias (the
    // 1-year rollover self-invoke) — and deliberately NO
    // SendDurableExecutionCallback* (it is the waiter; the hub and the
    // coordinator complete its waits).
    //
    // The explicit `functionName` makes the function ARN DETERMINISTIC so the
    // IntegrationHub stack can build the TM-ORCH-03 grant as an ARN string
    // (board m-0751 precedent — a cross-stack token reference would close a
    // CFN cycle). Safe here: the function is CREATED with its durable config
    // (the AWS docs' replacement caveat applies only to ADDING durability to
    // an existing function).
    const planItemFunction = new GalaxyDurableFunction(this, 'PlanItemFunction', {
      component: 'orchestration',
      entry: path.join(__dirname, '..', '..', 'services', 'orchestration'),
      handler: 'orchestration.item_execution.handler',
      description: 'Galaxy orchestration plan-item durable function (add-orchestration, ADR-0020)',
      functionName: ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME,
      memorySize: 512,
      timeout: PLAN_ITEM_INVOCATION_TIMEOUT,
      durableConfig: {
        executionTimeout: DURABLE_EXECUTION_TIMEOUT,
        retentionPeriod: DURABLE_RETENTION_PERIOD,
      },
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern).
        GALAXY_DSQL_USER: 'admin',
        // The hub seam (design › Integration): /invoke with callbackId
        // (durable mode, ADR-0017) + /poll (the polling fallback). Fixed
        // target — no SSRF surface.
        GALAXY_HUB_URL: props.hubUrl,
        // The hub publish boundary (ADR-0001): a step's events are published
        // right after its commit (AGENTS.md §2.4); the sweeper is the backstop.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The published-pattern read (load-context resolves the service
        // spec's published pattern version — immutable, cached per execution
        // environment).
        GALAXY_SERVICE_CATALOG_API_URL: `${props.serviceCatalogApiUrl}${SERVICE_CATALOG_API_BASE}`,
        // The upstream service-ordering read (load-context re-reads the
        // service order — the event is a trigger, not a data source, ADR-0015;
        // add-orchestration deploy dry-run: this env was missing, so the
        // plan-item load-context failed on an empty base URL — board m-1254).
        GALAXY_SERVICE_ORDERING_API_URL: `${props.serviceOrderingApiUrl}${SERVICE_ORDERING_API_BASE}`,
        // The dedicated M2M client (ADR-0003/0004 — consumed from
        // ComponentIdentities). The client SECRET stays in Secrets Manager
        // (read at run time by m2m.py, never an env var).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
        // The 1-year rollover guard margin (design › Workflows: cap =
        // 365d − elapsed − 7d margin).
        GALAXY_ROLLOVER_MARGIN_DAYS: '7',
      },
      policyStatements: [
        // DSQL (design › Security and IAM). ICA-12: the `admin` role requires
        // DbConnectAdmin; DbConnect kept as the baseline connect grant.
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The rollover self-invoke (design › Security and IAM — the g+1
        // continuation invokes the same function at the QUALIFIED alias with
        // a fresh DurableExecutionName): `lambda:InvokeFunction` on its OWN
        // alias ARN. Built as a DETERMINISTIC ARN STRING (the explicit
        // functionName makes it known at synth): a Ref-based grant
        // (alias.grantInvoke) would close a CFN cycle — every Galaxy function
        // DependsOn its own role's DefaultPolicy (standard CDK), and the
        // alias DependsOn the version which DependsOn the function.
        new iam.PolicyStatement({
          actions: ['lambda:InvokeFunction'],
          resources: [
            `arn:aws:lambda:${region}:${account}:function:${ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}:live`,
          ],
        }),
        // The dedicated M2M client secret (hub invoke/poll auth — design ›
        // Security and IAM). The wildcard is confined to the orchestration
        // secret path (Secrets Manager ARNs carry a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // NO SendDurableExecutionCallback* (it is the waiter — design ›
        // Security and IAM); the checkpoint permissions come from the
        // AWSLambdaBasicDurableExecutionRolePolicy managed policy (attached
        // by the construct because durableConfig is set).
      ],
    });

    // ------------------------------------------------------------ router API
    // The authorizer seam is deliberately UNSET (design › D14: handler-side
    // RS256/JWKS JWT verification + the fail-closed Cedar gate on every
    // route, so the 401 log carries the request's correlation id). The stage
    // throttle is set EXPLICITLY (the delivered T-21 values).
    const orchestrationApi = new GalaxyHttpApi(this, 'OrchestrationApi', {
      component: 'orchestration',
      apiName: 'galaxy-dev-orchestration',
      description: 'Galaxy orchestration API (TMF701 process flows + jobs + fallout)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });
    this.apiEndpoint = orchestrationApi.api.apiEndpoint;

    // The router Lambda (design › Handlers — `orchestration.router.handler`
    // dispatches by path to the 14 contract operations; every read gated by
    // viewOrchestrationData, every command by orchestrationCommand — both
    // fail closed).
    const routerFunction = new GalaxyPythonFunction(this, 'RouterFunction', {
      component: 'orchestration',
      entry: path.join(__dirname, '..', '..', 'services', 'orchestration'),
      handler: 'orchestration.router.handler',
      description: 'Galaxy orchestration handlers (add-orchestration)',
      timeout: Duration.seconds(30),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        GALAXY_VP_POLICY_STORE_ID: props.policyStoreId,
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        // Allowed aud/client_id: the PKCE web client id + the orchestration
        // M2M client id (design › D14 — the two accepted caller kinds; both
        // are Identity/ComponentIdentities tokens resolved at deploy).
        GALAXY_AUTH_AUDIENCE: `${props.webClientClientId},${props.m2mClientId}`,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): the only write path to the bus.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The hub management seam (design §5.3/§11): capability resolution at
        // plan-item creation (sync plan build + amendment-add) reuses the
        // plan-item function's GALAXY_HUB_URL contract.
        GALAXY_HUB_URL: props.hubUrl,
        // The upstream reads the sync plan-building trigger + commands make
        // (plan_builder re-reads the service order; commands resolve the
        // published pattern — the event is a trigger, not a data source;
        // add-orchestration deploy dry-run: these envs were missing — board
        // m-1254).
        GALAXY_SERVICE_ORDERING_API_URL: `${props.serviceOrderingApiUrl}${SERVICE_ORDERING_API_BASE}`,
        GALAXY_SERVICE_CATALOG_API_URL: `${props.serviceCatalogApiUrl}${SERVICE_CATALOG_API_BASE}`,
        // The product-order read the shared plan builder makes on the sync
        // trigger (add-four-date-model CR-1): plan_builder calls
        // deps.get_product_ordering_client() (which reads
        // GALAXY_PRODUCT_ORDERING_API_URL), so without this env the sync
        // POST /planBuildingTrigger raises in the client constructor (500).
        // Same fixed base as the coordinator's client (no SSRF surface).
        GALAXY_PRODUCT_ORDERING_API_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        // Platform scheduling defaults (add-four-date-model CR-1; ADR-0039):
        // the cached SSM read (≤ 30 s TTL) on the read/command paths
        // (reads.job/plan_to_resource, commands hold/unhold/fallout/cancel)
        // and the sync plan build (plan_builder snapshots lead_time_days and
        // reads the live window); read-only on the exact parameter ARN.
        SCHEDULING_DEFAULTS_PARAMETER: SCHEDULING_DEFAULTS_PARAMETER,
        SCHEDULING_DEFAULTS_TTL_SECONDS: SCHEDULING_DEFAULTS_TTL_SECONDS,
        // The dedicated M2M client (ADR-0004 — consumed from
        // ComponentIdentities).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › Security and IAM).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // One fail-closed Cedar decision per operation (orchestrationCommand /
        // viewOrchestrationData), on the store's ACTUAL ARN (passed from the
        // identity stack — never a hand-built string).
        new iam.PolicyStatement({
          actions: ['verifiedpermissions:IsAuthorized'],
          resources: [props.policyStoreArn],
        }),
        // Powertools idempotency: ALL FIVE verbs (the m-0015 lesson — the
        // shared IdempotencyGateway on the six commands).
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
        // The control-callback grants (design › Security and IAM): the router
        // sends cancel/amend/retry/skip control callbacks to the plan-item
        // durable function via SendDurableExecutionCallbackSuccess/Failure.
        // Control callbacks target the VERSION-QUALIFIED durable-execution
        // resource (function:<name>:<version>/durable-execution/<execution>/
        // <callback> — the live alias resolves to a new version every deploy),
        // so the grant must carry the version/path wildcard scoped to the
        // plan-item function name (SEC-R2-01 / m-1288, same shape as the
        // hub grant fix d560630e). No other function, no InvokeFunction.
        new iam.PolicyStatement({
          actions: [
            'lambda:SendDurableExecutionCallbackSuccess',
            'lambda:SendDurableExecutionCallbackFailure',
          ],
          resources: [
            `arn:aws:lambda:${region}:${account}:function:${ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}:*`,
          ],
        }),
        // The dedicated M2M client secret (hub publish auth — design ›
        // Security and IAM).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // Platform scheduling defaults (add-four-date-model CR-1; ADR-0039):
        // read-only on the EXACT parameter ARN (no wildcard, no write/delete
        // verb — only the seed CR role holds ssm:PutParameter, advisory A-2).
        // The router's reads and commands call the shared reader.
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [schedulingDefaultsParameterArn],
        }),
        // NO events:PutEvents grant: publication goes through the hub's HTTP
        // publish boundary (ADR-0001), never direct IAM.
      ],
    });

    // Wire the contract route (contracts/openapi/orchestration.yaml, base
    // path /tmf-api/processFlowManagement/v4) to the router Lambda: one proxy
    // route covering every method + sub-resource (the router dispatches).
    const integration = new HttpLambdaIntegration('OrchestrationIntegration', routerFunction);
    orchestrationApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    // --------------------------------------- delivery queues + DLQs + ESMs
    // The async entry: THREE standard SQS queues (+ DLQ each, maxReceiveCount
    // 5 — AGENTS.md §2.4), one per hub consumer (design › Integration Q6 —
    // the m-1253 decision m-1259: the hub derives the bus-rule AND queue name
    // from the consumer_id and enforces one active registration per consumer,
    // so each event family gets its own consumer_id/queue). The ONE
    // coordinator Lambda consumes all three (three ESMs below) and branches on
    // `detail.type`. The queues carry NO `owner=event-hub` tag, so the hub
    // never deletes them on unregister.
    const deliveryQueues = HUB_CONSUMERS.map(({ consumerId }) => {
      const queueName = `galaxy-eventhub-${consumerId}`;
      const dlq = new sqs.Queue(this, `DeliveryDlq${consumerId.toUpperCase()}`, {
        queueName: `${queueName}-dlq`,
        retentionPeriod: Duration.days(14),
      });
      const queue = new sqs.Queue(this, `DeliveryQueue${consumerId.toUpperCase()}`, {
        queueName,
        retentionPeriod: Duration.days(4),
        // The ESM's visibility timeout must exceed the worst-case batch
        // invocation: batch 10 × the coordinator's 60 s timeout = 600 s
        // ceiling; 300 s covers the realistic case and a redelivered in-flight
        // message is safe — the dedupe claim + the state guards are the
        // complete redelivery guard (design › Plan coordinator).
        visibilityTimeout: Duration.seconds(300),
        deadLetterQueue: { queue: dlq, maxReceiveCount: 5 },
      });

      // Queue policy — the producer-trust invariant (m-0919/m-1119; the
      // delivered service-ordering pattern): `SendMessage` ONLY from
      // EventBridge (the hub's bus rule target; the hub creates the rule at
      // registration time) from this account over TLS — plus the SSL-only
      // enforcement (AwsSolutions-SQS4: an explicit Deny of non-TLS requests).
      // No user-facing or cross-service principal can produce; the queue
      // policy is the authorization boundary for the async entry (the bus
      // registration is the trust boundary).
      queue.addToResourcePolicy(
        new iam.PolicyStatement({
          principals: [new iam.ServicePrincipal('events.amazonaws.com')],
          actions: ['sqs:SendMessage'],
          resources: [queue.queueArn],
          conditions: {
            StringEquals: { 'aws:SourceAccount': account },
            Bool: { 'aws:SecureTransport': 'true' },
          },
        }),
      );
      // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request.
      // The EventBridge delivery and the ESM both use HTTPS, so this never
      // blocks a legitimate caller.
      queue.addToResourcePolicy(
        new iam.PolicyStatement({
          effect: iam.Effect.DENY,
          principals: [new iam.AnyPrincipal()],
          actions: ['sqs:*'],
          resources: [queue.queueArn],
          conditions: { Bool: { 'aws:SecureTransport': 'false' } },
        }),
      );
      return { consumerId, queue, dlq };
    });

    // ------------------------------------------------------- coordinator
    // The plan coordinator (design › Plan coordinator — plain, event-driven,
    // NO durable execution): one SQS ESM entry over the delivery queue
    // (batch 10, ReportBatchItemFailures) branching on `detail.type` to the
    // plan-build / advance / amend / cancel branches. Env: the router's env
    // MINUS the JWT/Cedar vars (the queue path runs no JWT/Cedar step — the
    // queue policy is the authorization boundary), PLUS the dedupe table,
    // the upstream API URLs and the plan-item alias ARN.
    const coordinatorFunction = new GalaxyPythonFunction(this, 'CoordinatorFunction', {
      component: 'orchestration',
      entry: path.join(__dirname, '..', '..', 'services', 'orchestration'),
      handler: 'orchestration.coordinator.handler',
      description: 'Galaxy orchestration plan coordinator (add-orchestration)',
      // Batch 10 × per-message work (DSQL transactions, upstream reads,
      // async invokes): 60 s gives the batch headroom inside one invocation.
      timeout: Duration.seconds(60),
      memorySize: 512,
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // The shared dedupe table (claim {coordinator}#<eventId> + release;
        // design › Plan coordinator).
        GALAXY_DEDUPE_TABLE: props.dedupeTableName,
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
        // The hub publish boundary (ADR-0001): post-commit publish.
        GALAXY_HUB_PUBLISH_URL: props.hubPublishUrl,
        // The hub management seam (design §5.3/§11): the async plan build
        // resolves capabilities at plan-item creation through the same
        // GALAXY_HUB_URL contract as the router and plan-item function.
        GALAXY_HUB_URL: props.hubUrl,
        // The upstream API base URLs (fixed — no SSRF surface): the
        // fulfillmentStatusReport receiver + the service-order read.
        GALAXY_SERVICE_ORDERING_API_URL: `${props.serviceOrderingApiUrl}${SERVICE_ORDERING_API_BASE}`,
        GALAXY_PRODUCT_ORDERING_API_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        // The published-pattern read (the plan builder resolves the pattern
        // version at build time — design › D1).
        GALAXY_SERVICE_CATALOG_API_URL: `${props.serviceCatalogApiUrl}${SERVICE_CATALOG_API_BASE}`,
        // The dedicated M2M client (ADR-0004 — consumed from
        // ComponentIdentities).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
        // The plan-item qualified alias ARN (design › Configuration — the
        // async invoke target; unqualified fails for durable functions).
        GALAXY_PLAN_ITEM_FUNCTION_ARN: planItemFunction.aliasArn,
        // Platform scheduling defaults (add-four-date-model 5.2; ADR-0039):
        // the cached SSM read (≤ 30 s TTL) for the committed-date refresh
        // branch. The parameter is seeded create-once by the
        // SchedulingDefaultsSeed CR below; read-only on the exact ARN.
        SCHEDULING_DEFAULTS_PARAMETER: SCHEDULING_DEFAULTS_PARAMETER,
        SCHEDULING_DEFAULTS_TTL_SECONDS: SCHEDULING_DEFAULTS_TTL_SECONDS,
        // GALAXY_POLICY_FORCE_FAIL is NEVER set here (test-only toggle).
      },
      policyStatements: [
        // DSQL (design › Security and IAM).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // Powertools idempotency + the dedupe claim: the FIVE verbs on BOTH
        // the shared idempotency table and the shared dedupe table (design ›
        // Security and IAM — the coordinator row).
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
            `arn:aws:dynamodb:${region}:${account}:table/${props.dedupeTableName}`,
          ],
        }),
        // The async invoke of started items: `lambda:InvokeFunction` on the
        // plan-item QUALIFIED ALIAS (design › Security and IAM) — granted
        // below via alias.grantInvoke (it mutates the role directly).
        // The control-callback grants (design › Security and IAM): the
        // coordinator sends cancel/amend control callbacks (the pre-send
        // state check is an optimization — the execution re-validates on
        // receipt, TM-ORCH-02). Version-qualified resource form: control
        // callbacks target function:<name>:<version>/durable-execution/...,
        // so the grant carries the version/path wildcard scoped to the
        // plan-item function name (SEC-R2-01 / m-1288, same shape as the
        // hub grant fix d560630e). No other function, no InvokeFunction.
        new iam.PolicyStatement({
          actions: [
            'lambda:SendDurableExecutionCallbackSuccess',
            'lambda:SendDurableExecutionCallbackFailure',
          ],
          resources: [
            `arn:aws:lambda:${region}:${account}:function:${ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}:*`,
          ],
        }),
        // The dedicated M2M client secret (upstream reports + catalog reads
        // — design › Security and IAM).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // Platform scheduling defaults (add-four-date-model 5.2; ADR-0039):
        // read-only on the EXACT parameter ARN (no wildcard, no write/delete
        // verb — all writes are operator IAM / the seed CR only, advisory A-2).
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [schedulingDefaultsParameterArn],
        }),
        // NO events:PutEvents grant (ADR-0001 — the hub publish boundary).
      ],
    });

    // The async invoke of started items: `lambda:InvokeFunction` on the
    // plan-item QUALIFIED ALIAS (design › Security and IAM — grantInvoke
    // mutates the coordinator's role directly).
    planItemFunction.alias.grantInvoke(coordinatorFunction);

    // The coordinator's ESM grants: ReceiveMessage/DeleteMessage on the THREE
    // delivery queues + their DLQs ONLY (design › Security and IAM — the
    // coordinator row).
    for (const { queue, dlq } of deliveryQueues) {
      queue.grantConsumeMessages(coordinatorFunction);
      dlq.grantConsumeMessages(coordinatorFunction);
    }

    // The THREE event source mappings — one per delivery queue (design › Plan
    // coordinator: batch size 10, ReportBatchItemFailures — one bad message
    // must not redeliver the whole batch). The coordinator branches on
    // `detail.type`; TM-ORCH-04 validates each event's `source` against the
    // consuming queue's component (the queue ARN is in the event record).
    deliveryQueues.forEach(({ queue }, index) => {
      new lambda.EventSourceMapping(this, `CoordinatorEsm${index + 1}`, {
        eventSourceArn: queue.queueArn,
        target: coordinatorFunction,
        batchSize: 10,
        reportBatchItemFailures: true,
      });
    });

    // --------------------------------------------- deploy-time coordinator warm-up (CR)
    // The m-1281 decision (board m-1270/m-1281): the LEG2 plan-build latency was
    // event-delivery/processing latency on a COLD path, not a routing regression.
    // This custom resource invokes the coordinator ONCE at deploy time with an
    // empty SQS batch ({"Records": []} — the handler's no-op path) so a warm
    // execution environment exists before the first real event; the first
    // ServiceOrderCreateEvent consume no longer pays the coordinator's cold
    // start. BEST EFFORT: the handler absorbs any invoke failure (logs + reports
    // it in Data) — a warm-up blip never fails the deploy. The CloudWatch check
    // in docs/runbooks/deploy-dev.md §3p confirms the warm-up ran.
    const warmupFunction = new GalaxyPythonFunction(this, 'WarmupFunction', {
      component: 'orchestration',
      entry: path.join(__dirname, '..', 'lambda', 'orchestration-warmup'),
      handler: 'galaxy_orchestration_warmup.handler.lambda_handler',
      description:
        'Galaxy orchestration deploy-time coordinator warm-up custom resource (add-orchestration)',
      timeout: Duration.minutes(2),
      environment: {
        // The coordinator the warm-up invokes (an empty batch — a no-op).
        GALAXY_COORDINATOR_FUNCTION_ARN: coordinatorFunction.functionArn,
      },
      policyStatements: [
        // The warm-up invokes the coordinator ONLY (least privilege — no SQS,
        // no DSQL, no Secrets Manager, no VP).
        new iam.PolicyStatement({
          actions: ['lambda:InvokeFunction'],
          resources: [coordinatorFunction.functionArn],
        }),
      ],
    });
    const warmupProvider = new cr.Provider(this, 'WarmupProvider', {
      onEventHandler: warmupFunction,
    });
    const warmupResource = new cdk.CustomResource(this, 'Warmup', {
      serviceToken: warmupProvider.serviceToken,
      resourceType: 'Custom::GalaxyOrchestrationWarmup',
      // No properties: the warm-up is a fixed one-shot invoke, so CFN never
      // re-invokes it on a no-change re-deploy (idempotent).
      properties: {},
    });
    // The coordinator must exist before the warm-up invokes it.
    warmupResource.node.addDependency(coordinatorFunction);

    // ------------------------------------------------------------- sweeper
    // The jeopardy/start reconciliation function (design › D6; task 6.8):
    // EventBridge Scheduler rate(5 min). Raises jeopardy for timer-less items
    // past the risk threshold, clears jeopardy on recovery/due-date arrival,
    // and re-invokes unconfirmed starts (the D3 safety net — the execution
    // name + state guard make the re-invoke safe).
    const sweeperFunction = new GalaxyPythonFunction(this, 'SweeperFunction', {
      component: 'orchestration',
      entry: path.join(__dirname, '..', '..', 'services', 'orchestration'),
      handler: 'orchestration.sweeper.handler',
      description: 'Galaxy orchestration jeopardy/reconciliation sweeper (add-orchestration)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        GALAXY_DSQL_USER: 'admin',
        // The plan-item qualified alias ARN (the unconfirmed-start re-invoke).
        GALAXY_PLAN_ITEM_FUNCTION_ARN: planItemFunction.aliasArn,
        // The jeopardy risk threshold (design › Configuration — the tuning
        // constant: the default is due date − 20% of the item's window, or
        // the pattern's jeopardyAfter when present; the code implements the
        // default and this env overrides the fraction).
        GALAXY_JEOPARDY_RISK_THRESHOLD: '0.2',
        // Platform scheduling defaults (add-four-date-model 5.2; ADR-0039):
        // the cached SSM read (≤ 30 s TTL) for the derived-date pass and the
        // reconciliation snapshot backfill (lead_time_days); read-only on the
        // exact parameter ARN.
        SCHEDULING_DEFAULTS_PARAMETER: SCHEDULING_DEFAULTS_PARAMETER,
        SCHEDULING_DEFAULTS_TTL_SECONDS: SCHEDULING_DEFAULTS_TTL_SECONDS,
        // The product-ordering read base URL for the reconciliation pass (one
        // order read per active plan; fixed — no SSRF surface, design ›
        // Configuration / Integration). Coordinator already has
        // GALAXY_PRODUCT_ORDERING_API_URL; the sweeper uses this name.
        PRODUCT_ORDERING_BASE_URL: `${props.productOrderingApiUrl}${PRODUCT_ORDERING_API_BASE}`,
        // The dedicated M2M client (ADR-0004 — consumed from
        // ComponentIdentities; design › Security and IAM grants the sweeper
        // the scoped secret read).
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
      },
      policyStatements: [
        // DSQL (design › Security and IAM).
        new iam.PolicyStatement({
          actions: ['dsql:DbConnect', 'dsql:DbConnectAdmin'],
          resources: [props.dsqlClusterArn],
        }),
        // The unconfirmed-start re-invoke: `lambda:InvokeFunction` on the
        // plan-item QUALIFIED ALIAS (design › Security and IAM) — granted
        // below via alias.grantInvoke (it mutates the role directly).
        // The dedicated M2M client secret (design › Security and IAM).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // Platform scheduling defaults (add-four-date-model 5.2; ADR-0039):
        // read-only on the EXACT parameter ARN (no wildcard, no write/delete
        // verb — all writes are operator IAM / the seed CR only, advisory A-2).
        new iam.PolicyStatement({
          actions: ['ssm:GetParameter'],
          resources: [schedulingDefaultsParameterArn],
        }),
      ],
    });

    // The unconfirmed-start re-invoke: `lambda:InvokeFunction` on the
    // plan-item QUALIFIED ALIAS (design › Security and IAM — grantInvoke
    // mutates the sweeper's role directly).
    planItemFunction.alias.grantInvoke(sweeperFunction);

    const sweeperTarget = new LambdaInvoke(sweeperFunction);
    new scheduler.Schedule(this, 'SweeperSchedule', {
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(5)),
      target: sweeperTarget,
    });

    // ------------------------------------ platform scheduling defaults (CR)
    // /galaxy/<env>/platform/scheduling-defaults (add-four-date-model 5.2;
    // ADR-0039, design › Configuration): one platform-level JSON parameter
    // `{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}` seeded CREATE-ONCE
    // by a custom resource — NOT as a CDK-managed `ssm.StringParameter`, which
    // would be drift-corrected on every deploy and silently revert an
    // operator's in-place edit. The handler creates the parameter only when
    // absent (put WITHOUT overwrite), is a no-op on Update, and removes it on
    // Delete (stack lifecycle). The seed function's role is the ONLY role in
    // the account's stack holding ssm:PutParameter on the exact parameter ARN
    // (Get = existence check, Put = create-only seed, Delete = cleanup;
    // advisory A-2). The coordinator and sweeper roles hold read-only
    // ssm:GetParameter on the same exact ARN (no wildcard).
    const schedulingDefaultsSeedFunction = new GalaxyPythonFunction(
      this,
      'SchedulingDefaultsSeedFunction',
      {
        component: 'orchestration',
        entry: path.join(__dirname, '..', 'lambda', 'orchestration-scheduling-defaults-seed'),
        handler: 'galaxy_orchestration_scheduling_defaults_seed.handler.lambda_handler',
        description:
          'Galaxy platform scheduling-defaults SSM seed-once custom resource (add-four-date-model)',
        timeout: Duration.minutes(2),
        environment: {
          SCHEDULING_DEFAULTS_PARAMETER: SCHEDULING_DEFAULTS_PARAMETER,
          SCHEDULING_DEFAULTS_DEFAULT: JSON.stringify(DEFAULT_SCHEDULING_DEFAULTS),
        },
        policyStatements: [
          // Seed function: the THREE parameter verbs on the EXACT parameter ARN
          // (Get = the existence check, Put = the create-only seed, Delete =
          // stack-lifecycle cleanup). No wildcard, no other SSM surface, and
          // the only ssm:PutParameter holder in this stack (advisory A-2).
          new iam.PolicyStatement({
            actions: ['ssm:GetParameter', 'ssm:PutParameter', 'ssm:DeleteParameter'],
            resources: [schedulingDefaultsParameterArn],
          }),
        ],
      },
    );
    const schedulingDefaultsSeedProvider = new cr.Provider(
      this,
      'SchedulingDefaultsSeedProvider',
      {
        onEventHandler: schedulingDefaultsSeedFunction,
      },
    );
    new cdk.CustomResource(this, 'SchedulingDefaultsSeed', {
      serviceToken: schedulingDefaultsSeedProvider.serviceToken,
      resourceType: 'Custom::GalaxyOrchestrationSchedulingDefaultsSeed',
      // The seed parameters ride as resource properties (deploy-time visibility
      // in CFN events; the handler prefers them over its env fallbacks) + a
      // contentHash property (board m-2078) so a bundled-handler change
      // re-fires the CR — the Update branch is a deliberate no-op (seed-once),
      // so the value is never re-asserted or overwritten. No explicit
      // dependency on the coordinator/sweeper: the parameter is read at
      // invocation time (not deploy time).
      properties: {
        contentHash: bundledContentHash(schedulingDefaultsSeedFunction.entry),
        ParameterName: SCHEDULING_DEFAULTS_PARAMETER,
        DefaultValue: JSON.stringify(DEFAULT_SCHEDULING_DEFAULTS),
      },
    });

    // ------------------------------------------------- DSQL migrations (CR)
    // Applies the bundled orchestration migrations (orchestration_plan,
    // orchestration_plan_item, orchestration_fallout_task,
    // orchestration_plan_revision, orchestration_order_status + their async
    // indexes, and the orchestration_outbox table derived from py-common's
    // OUTBOX_DDL) — byte-identical copies of `services/orchestration/
    // migrations/` + `services/orchestration/outbox/`, proven by the lambda's
    // parity test. Idempotent (`schema_migrations` ledger). No seed custom
    // resource: this stack inserts no role rows.
    const migrationFunction = new GalaxyPythonFunction(this, 'MigrationFunction', {
      component: 'orchestration',
      entry: path.join(__dirname, '..', 'lambda', 'orchestration-migrations'),
      handler: 'galaxy_orchestration_migrations.handler.lambda_handler',
      description: 'Galaxy orchestration DSQL migration custom resource (add-orchestration)',
      timeout: Duration.minutes(5),
      environment: {
        GALAXY_DSQL_HOST: props.dsqlClusterEndpoint,
        GALAXY_DSQL_REGION: region,
        // ICA-12: connects as the `admin` DSQL role (the delivered pattern).
        GALAXY_DSQL_USER: 'admin',
      },
      policyStatements: [
        // Migration function: DSQL connect only (design › Security and IAM —
        // no SQS, no VP, no DynamoDB, no Secrets Manager).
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
      resourceType: 'Custom::GalaxyOrchestrationMigrations',
      // Content trigger (board m-2078): the hash of the bundled migration set
      // (the Lambda's shipped `src/`). CFN re-invokes a custom resource only on
      // a PROPERTY change, never on a Lambda-code-only update, so without this
      // the CR would not re-run when a change bundles new migrations into the
      // existing stack. The handler is idempotent (`schema_migrations` ledger).
      properties: { contentHash: bundledContentHash(migrationFunction.entry) },
    });

    // -------------------------------------------- hub listener registration (CR)
    // The deploy-time TMF688 listener registrations (design › Integration Q6 —
    // the m-1253 decision m-1259): THREE registrations with DISTINCT
    // callbacks/consumer_ids — `sqs:orchestration-so`
    // (`component=service-ordering`, the plan-build trigger + cancellation),
    // `sqs:orchestration-po` (`component=product-ordering`, the revision
    // branch) and `sqs:orchestration-self` (`component=orchestration`, own
    // item events — the plan-advance branch). The hub derives the bus-rule
    // AND delivery-queue name from the consumer_id and enforces one active
    // registration per consumer (migration 0008), so each event family needs
    // its own consumer_id. The lambda uses the component's OWN M2M token
    // (granted `registerHub` + the legacy-cleanup `listHub`/`unregisterHub`
    // by the additive Cedar policies above). Ensure-idempotent per
    // registration: 201 → done; 409 AlreadyRegistered → done (log + success —
    // with distinct consumer_ids a 409 can only mean a genuine duplicate of
    // THAT registration); any other error → fail the deploy. The handler also
    // retires the LEGACY single-consumer registration (`orchestration`,
    // superseded — board m-1253) so the stale bus rule + DB row do not dangle
    // once the old queue is replaced. The hub verifies each pre-provisioned
    // queue's dead-letter policy (maxReceiveCount 5 — the producer-trust
    // invariant) and never mutates a queue it does not own (the queues carry
    // no `owner=event-hub` tag).
    const hubRegistrationFunction = new GalaxyPythonFunction(this, 'HubRegistrationFunction', {
      component: 'orchestration',
      entry: path.join(__dirname, '..', 'lambda', 'orchestration-hub-registration'),
      handler: 'galaxy_orchestration_hub_registration.handler.lambda_handler',
      description:
        'Galaxy orchestration deploy-time hub listener registration custom resource (add-orchestration)',
      timeout: Duration.minutes(2),
      environment: {
        GALAXY_HUB_API_URL: props.hubApiUrl,
        GALAXY_M2M_CLIENT_ID: props.m2mClientId,
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        GALAXY_M2M_SECRET_NAME: M2M_SECRET_NAME,
      },
      policyStatements: [
        // Hub-registration function: the M2M secret read ONLY (design ›
        // Security and IAM — it calls the hub's HTTPS endpoint; no DSQL, no
        // SQS, no VP, no DynamoDB). The wildcard is confined to the
        // orchestration secret path (Secrets Manager ARNs carry a random
        // suffix).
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
    const hubRegistrationResource = new cdk.CustomResource(this, 'HubRegistration', {
      serviceToken: hubRegistrationProvider.serviceToken,
      resourceType: 'Custom::GalaxyOrchestrationHubRegistration',
      // The registration parameters ride as resource properties (deploy-time
      // visibility in CFN events; the handler prefers them over its defaults).
      properties: {
        Registrations: JSON.stringify(
          HUB_CONSUMERS.map(({ consumerId, component }) => ({
            callback: `sqs:${consumerId}`,
            query: `component=${component}`,
          })),
        ),
        // The superseded single-consumer registration (board m-1253): the
        // handler retires it at deploy (idempotent — once retired the list
        // finds nothing).
        LegacyConsumerIds: JSON.stringify(LEGACY_CONSUMER_IDS),
      },
    });
    // The hub verifies each pre-provisioned queue's dead-letter policy at
    // registration time — the queues (and their DLQ policies) must exist first.
    for (const { queue } of deliveryQueues) {
      hubRegistrationResource.node.addDependency(queue);
    }

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: orchestrationApi.api.apiEndpoint,
      description: 'Orchestration HTTP API endpoint (TMF701 processFlowManagement v4)',
    });
    new CfnOutput(this, 'DeliveryQueueUrls', {
      // JSON map {consumerId: queueUrl} — the THREE hub delivery queues (the
      // bus-rule targets; the coordinator consumes all three).
      value: JSON.stringify(
        Object.fromEntries(
          deliveryQueues.map(({ consumerId, queue }) => [consumerId, queue.queueUrl]),
        ),
      ),
      description:
        'Orchestration delivery queue URLs (JSON map consumerId -> queueUrl; ' +
        'the three hub bus-rule targets)',
    });
    new CfnOutput(this, 'PlanItemFunctionArn', {
      value: planItemFunction.functionArn,
      description:
        'Orchestration plan-item durable function ARN (the TM-ORCH-03 grant target; ' +
        'invocations use the qualified :live alias ARN)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // service-ordering / project-management stacks.

    // APIG4 — the API authenticates in the handler (handler-side RS256/JWKS
    // JWT verification + the fail-closed Cedar gate, design › D14), not at the
    // gateway. The authorizer seam is deliberately unset; unauthenticated
    // requests reach the Lambda (stage-throttled 100 rps / 50 burst) and are
    // rejected with a TMF 401.
    Validations.of(orchestrationApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (RS256/JWKS verification + the fail-closed Cedar gate on every ' +
        'route, design › D14) is the decided mechanism; the gateway authorizer seam is ' +
        'deliberately unset. Unauthenticated requests are throttled at the stage (rateLimit ' +
        '100 / burstLimit 50) and rejected with a TMF 401 in application code.',
    });

    // SQS4 — each DLQ is internal: only SQS's own redrive writes to it and only
    // the coordinator's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to each delivery queue (the surface
    // EventBridge writes to).
    for (const { dlq } of deliveryQueues) {
      Validations.of(dlq).acknowledge({
        id: 'AwsSolutions-SQS4',
        reason:
          'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
          'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the delivery ' +
          'queue, the surface EventBridge writes to (design › Integration Q6).',
      });
    }

    // L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5); AwsSolutions-L1
    // compares against the latest runtime known to aws-cdk-lib 2.278
    // (python3.15), which Galaxy does not target.
    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    // IAM4 — the execution roles carry the standard AWS-managed policy plus
    // scoped least-privilege inline statements (design › Security and IAM).
    // The plan-item role carries the AWS-managed
    // AWSLambdaBasicDurableExecutionRolePolicy (the durable-execution
    // checkpoint permissions — the durable IaC doc's pattern) instead of the
    // standard AWSLambdaBasicExecutionRole.
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only) — or, for the plan-item durable function, the ' +
      'AWS-managed AWSLambdaBasicDurableExecutionRolePolicy (the durable-execution ' +
      'checkpoint permissions, the durable IaC doc pattern) — the standard minimal Lambda ' +
      'role, plus scoped least-privilege inline statements (design › Security and IAM).';
    // IAM5 — the secret-path grants use a trailing wildcard (Secrets Manager
    // ARNs carry a random suffix), confined to the orchestration secret path.
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/orchestration ' +
      'secret path (design › Security and IAM).';

    for (const fn of [
      planItemFunction,
      routerFunction,
      coordinatorFunction,
      sweeperFunction,
      migrationFunction,
      hubRegistrationFunction,
      warmupFunction,
      schedulingDefaultsSeedFunction,
    ]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the secret-path grants).
    for (const fn of [
      planItemFunction,
      routerFunction,
      coordinatorFunction,
      sweeperFunction,
      hubRegistrationFunction,
    ]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The EventBridge Scheduler target role (SchedulerRoleForTarget-<hash>)
    // grants lambda:InvokeFunction on the function ARN with a version/alias
    // suffix (:<name>:*) — the trailing wildcard is how Scheduler targets a
    // function version, not an over-broad grant (aws-cdk-lib
    // aws-scheduler-targets LambdaInvoke internal role).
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

    // The CDK custom-resources Provider framework Lambdas + ServiceRoles are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    for (const provider of [
      migrationProvider,
      hubRegistrationProvider,
      warmupProvider,
      schedulingDefaultsSeedProvider,
    ]) {
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
      Validations.of(provider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
    }
  }
}