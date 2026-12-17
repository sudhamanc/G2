import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as cr from 'aws-cdk-lib/custom-resources';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The CPQ simulator stack (add-cpq-simulator task 6.2; design › §6b, ADR-0008):
 * the CPQ simulator deployed as a standalone external-system unit with its own
 * HTTP API and router Lambda (ADR-0008 decision 1). It submits scripted TMF622
 * product orders (sync + async) from seeded templates to a configurable target
 * (the order-intake stub until change 4), with an admin-protected control API
 * under `/_sim/cpq` and ephemeral run state in a simulator-owned DynamoDB
 * single table (ADR-0008 decision 2).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → **CpqSimulator**
 * → OrderIntakeStub. The dedicated outbound M2M client is CONSUMED from the
 * ComponentIdentities `SIMULATOR_REGISTRY` (`cpqSimulatorClientId` prop —
 * ADR-0008 decision 4), never provisioned here. The simulator publishes no hub
 * events (HLD D10), so its client id is deliberately NOT in the hub audience.
 *
 * The control API's authorizer seam is deliberately UNSET (handler-side Cognito
 * JWT + the delivered `admin` role, design › D7); the stage throttle is
 * explicit (rate 100 / burst 50, threat-model T-9). The router Lambda runs with
 * a 300 s timeout (design › §5 — the bounded-injection budget guard allows up
 * to 270 s of injected latency + retries inside one invocation).
 *
 * **Seed custom resource:** `SeedFunction` + `Custom::GalaxyCpqSimulatorSeed`
 * get-or-creates the `CONFIG#current`, the seven `SCENARIO#<name>` and the
 * three `TEMPLATE#<id>` items idempotently at deploy time (design › §4, the
 * m-0120 CFN-Provider-onEvent precedent). The handler
 * `cpq_simulator.seed.lambda_handler` is a thin CFN wrapper around
 * `cpq_simulator.seed.seed_all` (owned by backend-developer; see board).
 *
 * **add-intake-routing-and-agreement (task 7.3, additive):** the TMF651
 * agreement read surface — a second route
 * `/tmf-api/agreementManagement/v5/{proxy+}` on the SAME API + Lambda (the
 * handler enforces `X-Api-Key` independently of the control surface's admin
 * JWT, threat-model build-verification point 5), the
 * `galaxy/dev/cpq-simulator/api-key` secret (generated placeholder; the
 * registration script mirrors it into the hub-managed registry namespace) and
 * the function role's `GetSecretValue` scoped to THAT secret's exact ARN
 * (no wildcard — build-verification point 7; no new execution roles).
 */
export interface CpqSimulatorStackProps extends cdk.StackProps {
  /** The Cognito user pool id (Identity) — the control-API JWT issuer. */
  readonly userPoolId: string;
  /**
   * The PKCE web client id (Identity) — the control-API audience. The
   * simulator's control API authenticates human admins (the `admin` role), so
   * the audience is the web client, NOT the M2M client (design › §6b).
   */
  readonly webClientClientId: string;
  /** The client-credentials token endpoint (Identity) — the M2M token grant. */
  readonly authTokenEndpoint: string;
  /**
   * The CPQ simulator's dedicated outbound M2M client id — CONSUMED from the
   * ComponentIdentities `SIMULATOR_REGISTRY` (ADR-0008 decision 4), never
   * provisioned here. Used for `GALAXY_CPQ_M2M_CLIENT_ID` (the target-facing
   * token the simulator presents to the order-intake endpoint).
   */
  readonly cpqSimulatorClientId: string;
  /**
   * Shared idempotency table name (Foundation) — `IDEMPOTENCY_TABLE_NAME`.
   * The control command's `Idempotency-Key` is enforced by the delivered
   * `IdempotencyGateway` (design › Two-layer idempotency; threat model T-11 —
   * the gateway is REUSED, principal-scoped keys), which persists to this
   * table exactly like every other component stack (product-catalog,
   * service-catalog, identity, event-hub).
   */
  readonly idempotencyTableName: string;
}

/** The simulator's run-state table (design › §2a). */
const STATE_TABLE = 'cpq-simulator-state';
/** The dedicated M2M client secret path (least-privilege `GetSecretValue` scope). */
const M2M_SECRET_NAME = 'galaxy/dev/cpq-simulator/m2m-client-secret';
/**
 * The agreement-surface API-key secret (add-intake-routing-and-agreement task
 * 7.3; design › Security and IAM — D15). The TMF651 agreement read surface
 * authenticates with `X-Api-Key`; the key lives ONLY in this secret (the
 * simulator verifies the header against the secret value, and
 * `scripts/register-agreement-simulator.py` mirrors it into the hub-managed
 * registry namespace for the outbound call). Created with a generated
 * placeholder value (galaxy-aws-deploy skill — immediately functional; a human
 * rotates it via Studio/console).
 */
const API_KEY_SECRET_NAME = 'galaxy/dev/cpq-simulator/api-key';
/** The control-API base path (design › §1; ADR-0008 decision 1 — `/_sim/<system>`). */
const CONTROL_API_BASE = '/_sim/cpq';
/**
 * The TMF651 agreement-surface base path (add-intake-routing-and-agreement
 * task 7.3; contracts/openapi/simulators/cpq.yaml 1.1.0 —
 * `GET /tmf-api/agreementManagement/v5/agreement[/{id}]`). A second route on
 * the SAME API + Lambda as the control surface; the two auth schemes
 * (`X-Api-Key` vs admin JWT) are enforced independently in the handler
 * (threat-model build-verification point 5 — no auth fall-through).
 */
const AGREEMENT_API_BASE = '/tmf-api/agreementManagement/v5';

export class CpqSimulatorStack extends cdk.Stack {
  /** The simulator control-API endpoint (the stub's `targetUrl` points at the stub, not this). */
  public readonly apiEndpoint: string;
  /** The simulator API function's execution-role ARN (consumed by the stub for the SQS grant). */
  public readonly apiFunctionRoleArn: string;

  constructor(scope: Construct, id: string, props: CpqSimulatorStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'cpq-simulator');

    const region = this.region;
    const account = this.account;

    // ------------------------------------------------------- state table (CR)
    // Ephemeral single-reader run state (ADR-0008 decision 2): on-demand, PK
    // `pk` / SK `sk`, GSI `gsi1` (`entity` + `created_at` — the time-ordered
    // paginated-submission index), TTL on `ttl` (30-day submission records).
    // On-demand + PITR off in dev (galaxy-aws-deploy skill); idle cost ≈ $0.
    const stateTable = new dynamodb.Table(this, 'CpqSimulatorStateTable', {
      tableName: STATE_TABLE,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: 'ttl',
      removalPolicy: RemovalPolicy.DESTROY,
    });
    stateTable.addGlobalSecondaryIndex({
      indexName: 'gsi1',
      partitionKey: { name: 'entity', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'created_at', type: dynamodb.AttributeType.NUMBER },
      projectionType: dynamodb.ProjectionType.ALL,
    });

    const stateTableArn = `arn:aws:dynamodb:${region}:${account}:table/${STATE_TABLE}`;

    // ------------------------------------------------- agreement API-key secret
    // add-intake-routing-and-agreement task 7.3 (design › Configuration — "the
    // stack creates the galaxy/dev/cpq-simulator/api-key secret"): the TMF651
    // agreement surface's `X-Api-Key` value. Generated placeholder (the NRM
    // simulator precedent — the hub + simulator read whatever value is present,
    // so it is immediately functional; a human rotates it via Studio/console).
    // The registration script mirrors it into the hub-managed registry
    // namespace (`galaxy/dev/integration-hub/registry/agreement-system/api-key`).
    const apiKeySecret = new secretsmanager.Secret(this, 'ApiKeySecret', {
      secretName: API_KEY_SECRET_NAME,
      description:
        'Galaxy cpq-simulator agreement-surface API key (X-Api-Key) — placeholder; ' +
        'set the real one via Studio/console (add-intake-routing-and-agreement)',
      generateSecretString: {
        excludePunctuation: true,
        passwordLength: 64,
      },
    });

    // ------------------------------------------------------- control API (CR)
    // The authorizer seam is deliberately UNSET (handler-side Cognito JWT +
    // the delivered `admin` role, design › D7). The stage throttle is explicit
    // (rate 100 / burst 50, threat-model T-9). One proxy route under
    // `/_sim/cpq` → the router Lambda.
    const controlApi = new GalaxyHttpApi(this, 'CpqSimulatorApi', {
      component: 'cpq-simulator',
      apiName: 'galaxy-dev-cpq-simulator',
      description: 'Galaxy CPQ simulator control API (/_sim/cpq — admin-protected)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    // The router Lambda: 300 s timeout (design › §5 — the bounded-injection
    // budget guard allows up to 270 s of injected latency + retries inside one
    // invocation; the 30 s API Gateway ceiling is recorded as TM-CPQ-05).
    const apiFunction = new GalaxyPythonFunction(this, 'CpqSimulatorApiFunction', {
      component: 'cpq-simulator',
      entry: path.join(__dirname, '..', '..', 'simulators', 'cpq'),
      handler: 'cpq_simulator.router.handler',
      description: 'Galaxy CPQ simulator handlers (add-cpq-simulator)',
      memorySize: 512,
      timeout: Duration.seconds(300),
      environment: {
        // Handler-side JWT auth (design › D7): the control API authenticates
        // human admins; the audience is the PKCE web client.
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        GALAXY_AUTH_AUDIENCE: props.webClientClientId,
        // The M2M token grant endpoint (the simulator's outbound target auth).
        GALAXY_AUTH_TOKEN_ENDPOINT: props.authTokenEndpoint,
        // The run-state table + the dedicated outbound M2M identity (the
        // client SECRET stays in Secrets Manager — read at run time, never an
        // env var; ADR-0008 decision 4).
        CPQ_STATE_TABLE_NAME: STATE_TABLE,
        GALAXY_CPQ_M2M_CLIENT_ID: props.cpqSimulatorClientId,
        GALAXY_CPQ_M2M_SECRET_NAME: M2M_SECRET_NAME,
        // The shared idempotency table the delivered IdempotencyGateway
        // persists the control command's Idempotency-Key to (design ›
        // Two-layer idempotency; threat model T-11 — the gateway is reused).
        IDEMPOTENCY_TABLE_NAME: props.idempotencyTableName,
      },
      policyStatements: [
        // DynamoDB on the run-state table (design › §6b — no DSQL, no VP).
        // DeleteItem is included: `POST /reset` clears the submission history
        // (design › §2a).
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:Query',
            'dynamodb:DeleteItem',
          ],
          resources: [stateTableArn, `${stateTableArn}/index/*`],
        }),
        // The shared idempotency table (Foundation): the delivered
        // IdempotencyGateway persists the control command's Idempotency-Key
        // here (design › Two-layer idempotency; threat model T-11 — the
        // gateway is REUSED, principal-scoped keys). ALL FIVE Powertools verbs
        // (the m-0015 lesson — a missing verb 500s with AccessDenied at deploy
        // smoke): GetItem read, PutItem in-progress, UpdateItem success/
        // failure, ConditionCheckItem conditional writes, DeleteItem cleanup.
        // Copied verbatim from the product-catalog / identity grants.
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
        // The dedicated M2M client secret (wildcard confined to the
        // cpq-simulator secret path — the ARN carries a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${M2M_SECRET_NAME}*`,
          ],
        }),
        // add-intake-routing-and-agreement task 7.3 (threat-model
        // build-verification point 7): the agreement-surface API-key secret —
        // `GetSecretValue` scoped to THAT secret's ARN ONLY, no wildcard. The
        // secret is created in this stack, so `apiKeySecret.secretArn` is the
        // exact deploy-time ARN (a Ref/GetAtt token — it resolves to the real
        // ARN including Secrets Manager's random suffix); no new execution
        // role.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [apiKeySecret.secretArn],
        }),
        // The config-driven EventBridge async channel (design › §5.3): the bus
        // ARN is runtime configuration, so the grant is account+region-scoped
        // (`event-bus/*`) — the one documented wildcard (TM-CPQ-06, IAM5
        // suppression below). The SQS async channel's `sqs:SendMessage` is
        // granted by the OrderIntakeStub stack (§6c), NOT here.
        new iam.PolicyStatement({
          actions: ['events:PutEvents'],
          resources: [`arn:aws:events:${region}:${account}:event-bus/*`],
        }),
      ],
    });

    const integration = new HttpLambdaIntegration('CpqSimulatorIntegration', apiFunction);
    controlApi.api.addRoutes({
      path: `${CONTROL_API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });
    // add-intake-routing-and-agreement task 7.3 (design › Configuration —
    // "a second API route /tmf-api/agreementManagement/v5/{proxy+} → the same
    // Lambda"): the TMF651 agreement read surface. The handler enforces the
    // `X-Api-Key` scheme on this route INDEPENDENTLY of the control surface's
    // admin JWT (threat-model build-verification point 5 — no auth
    // fall-through in either direction).
    controlApi.api.addRoutes({
      path: `${AGREEMENT_API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    this.apiEndpoint = controlApi.api.apiEndpoint;
    this.apiFunctionRoleArn = apiFunction.role!.roleArn;

    // ------------------------------------------------- seed custom resource (CR)
    // Get-or-create the seeded state at deploy time (design › §4, the m-0120
    // CFN-Provider-onEvent precedent — NOT lazy seed-on-first-use): the
    // `CONFIG#current`, the seven `SCENARIO#<name>` and the three
    // `TEMPLATE#<id>` items, idempotently (get-or-create by `pk`; an existing
    // item is never overwritten, so a redeploy cannot wipe an operator's
    // configuration). The handler `cpq_simulator.seed.lambda_handler` is a thin
    // CFN wrapper around `cpq_simulator.seed.seed_all` (owned by
    // backend-developer; board message flags the missing handler). IAM:
    // DynamoDB get-or-create verbs on the state table only (no DeleteItem —
    // the seed never deletes).
    const seedFunction = new GalaxyPythonFunction(this, 'SeedFunction', {
      component: 'cpq-simulator',
      entry: path.join(__dirname, '..', '..', 'simulators', 'cpq'),
      handler: 'cpq_simulator.seed.lambda_handler',
      description: 'Galaxy CPQ simulator seed custom resource (add-cpq-simulator)',
      timeout: Duration.minutes(2),
      environment: {
        CPQ_STATE_TABLE_NAME: STATE_TABLE,
      },
      policyStatements: [
        // Get-or-create verbs on the state table only (design › §6b). The seed
        // path (seed_all → put_*_if_absent) uses get_item + put_item
        // (conditional) by `pk` — nothing else — so the grant is exactly
        // GetItem + PutItem (RC-4, least privilege §8.6): no UpdateItem, no
        // Query, and no `index/*` wildcard (the seed role stays
        // wildcard-free — no IAM5).
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
          resources: [stateTableArn],
        }),
      ],
    });
    const seedProvider = new cr.Provider(this, 'SeedProvider', {
      onEventHandler: seedFunction,
    });
    new cdk.CustomResource(this, 'CpqSimulatorSeed', {
      serviceToken: seedProvider.serviceToken,
      resourceType: 'Custom::GalaxyCpqSimulatorSeed',
      // Content trigger (board m-2078): the hash of the bundled seed set (the
      // Lambda's shipped `src/`). CFN re-invokes a custom resource only on a
      // PROPERTY change, never on a Lambda-code-only update, so without this the
      // CR would not re-run when a change adds seed templates/scenarios. The
      // handler is idempotent (get-or-create; an existing item is never
      // overwritten).
      properties: { contentHash: bundledContentHash(seedFunction.entry) },
    });

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: controlApi.api.apiEndpoint,
      description: 'CPQ simulator control-API endpoint (/_sim/cpq)',
    });
    new CfnOutput(this, 'StateTableName', {
      value: STATE_TABLE,
      description: 'CPQ simulator run-state table',
    });
    new CfnOutput(this, 'ApiFunctionRoleArn', {
      value: this.apiFunctionRoleArn,
      description: 'CPQ simulator API function execution role (the stub grants it sqs:SendMessage)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // service-catalog / event-hub stacks.

    // APIG4 — the control API authenticates in the handler (handler-side
    // Cognito JWT + the delivered `admin` role, design › D7), not at the
    // gateway. The authorizer seam is deliberately unset; unauthenticated
    // requests are throttled at the stage (rate 100 / burst 50, T-9) and
    // rejected with a TMF 401.
    Validations.of(controlApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (handler-side Cognito JWT + the delivered admin role, ' +
        'design › D7) is the decided mechanism; the gateway authorizer seam is deliberately ' +
        'unset. Unauthenticated requests are throttled at the stage (rateLimit 100 / ' +
        'burstLimit 50, threat-model T-9) and rejected with a TMF 401 in application code.',
    });

    // DDB3 — PITR off in dev (galaxy-aws-deploy skill). The table holds
    // ephemeral simulator run state (30-day-TTL submissions + seeded config/
    // templates/scenarios), not durable records.
    Validations.of(stateTable).acknowledge({
      id: 'AwsSolutions-DDB3',
      reason:
        'Point-in-time Recovery is off in dev (galaxy-aws-deploy skill); the table holds ' +
        'ephemeral simulator run state (30-day-TTL submission records + seeded config / ' +
        'templates / scenarios), not durable records (ADR-0008 decision 2).',
    });

    // SMG4 — the agreement API-key secret is a static placeholder (no rotation
    // target: not a rotatable RDS/Aurora secret; the simulator and the
    // hub-managed registry copy read the value as-is). Automatic rotation is
    // out of scope for the showcase; a human sets/rotates it via Studio or the
    // console (galaxy-aws-deploy skill; the NRM simulator precedent).
    Validations.of(apiKeySecret).acknowledge({
      id: 'AwsSolutions-SMG4',
      reason:
        'The secret is a static placeholder secret (no rotation target - not a rotatable ' +
        'RDS/Aurora secret); the simulator and the hub-managed registry copy read the ' +
        'value as-is. Automatic rotation is out of scope for the showcase; a human sets ' +
        'or rotates it via Studio or the console (galaxy-aws-deploy skill; ' +
        'add-intake-routing-and-agreement task 7.3).',
    });

    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §6b).';
    // IAM5 — three wildcards on the API function role, all documented:
    //  (a) the M2M secret-path grant uses a trailing wildcard (Secrets Manager
    //      ARNs carry a random suffix), confined to the cpq-simulator secret
    //      path;
    //  (b) `events:PutEvents` on `event-bus/*` (account+region-scoped) — the
    //      bus ARN is runtime configuration (the config-driven EventBridge async
    //      channel), so the grant cannot name a single bus (TM-CPQ-06);
    //  (c) the state-table GSI grant `table/<name>/index/*` — the standard
    //      DynamoDB GSI grant shape (the paginated-submission query on `gsi1`).
    const iam5Reason =
      'Three documented wildcards on the API function role: (a) the M2M secret-path grant ' +
      'uses a trailing wildcard confined to the galaxy/dev/cpq-simulator secret path ' +
      '(Secrets Manager ARNs carry a random suffix); (b) events:PutEvents on event-bus/* ' +
      '(account+region-scoped) — the bus ARN is runtime configuration (the config-driven ' +
      'EventBridge async channel, design › §5.3), so the grant cannot name a single bus ' +
      '(TM-CPQ-06); (c) the state-table GSI grant table/<name>/index/* — the standard ' +
      'DynamoDB GSI grant shape (the paginated-submission query on gsi1, design › §2a).';

    for (const fn of [apiFunction, seedFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the API function role).
    if (apiFunction.role) {
      Validations.of(apiFunction.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
    }

    // The CDK custom-resources Provider framework Lambda + ServiceRole are
    // aws-cdk-lib internals Galaxy does not control.
    const frameworkReason =
      'CDK custom-resources Provider framework internal (aws-cdk-lib): the framework ' +
      'Lambda runtime, its AWS-managed ServiceRole policy, and its invoke/CloudFormation-' +
      'response policy are set by aws-cdk-lib, not by Galaxy.';
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-L1', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-IAM4', reason: frameworkReason });
    Validations.of(seedProvider).acknowledge({ id: 'AwsSolutions-IAM5', reason: frameworkReason });
  }
}