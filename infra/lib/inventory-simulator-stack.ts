import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The inventory-simulator stack (add-inventory-sync task 8.3; design › §9/§10;
 * ADR-0008 shape — `Galaxy-dev-InventorySimulator`): the inventory simulator
 * deployed as a standalone external-system unit with its own HTTP API and
 * router Lambda. It is the source of truth (SoT) stand-in for product/service
 * inventory: it applies TMF637/638/639 update instructions idempotently, runs
 * the four scripted scenarios, and confirms via the response or a signed
 * callback. **Independent of the InventorySync stack** (the two new stacks do
 * not depend on each other).
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → EventHub → … →
 * **InventorySimulator**. The simulator has NO M2M client (it is a target, not
 * a client — design › §9) and publishes NO hub events (CPQ precedent); its
 * confirmations go through the response or the callback only.
 *
 * **TM-IS-01 (the split callback-secret topology):** the simulator signs its
 * callback to the hub's receiver with the REGISTRY entry's callback secret in
 * the HUB-MANAGED namespace
 * (`galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac`),
 * created by THIS stack until change 7's hub takes ownership of the namespace
 * (**forward obligation — change 7 must adopt, not duplicate, this secret**;
 * threat-model §4). The simulator's role reads ONLY that secret and its own
 * API key — **never** the receiver secret
 * `galaxy/dev/inventory-sync/callback-hmac` (created by the InventorySync
 * stack, read only by the API function's role). No external system can forge a
 * confirmation to the public endpoint.
 *
 * The control API's authorizer seam is deliberately UNSET (handler-side Cognito
 * JWT + the delivered `admin` role); the stage throttle is explicit (rate 100 /
 * burst 50). The router Lambda runs with a 300 s timeout (the bounded-injection
 * budget guard — the CPQ precedent).
 */
export interface InventorySimulatorStackProps extends cdk.StackProps {
  /** The Cognito user pool id (Identity) — the control-API JWT issuer. */
  readonly userPoolId: string;
  /**
   * The PKCE web client id (Identity) — the control-API audience. The
   * simulator's control API authenticates human admins (the `admin` role), so
   * the audience is the web client, NOT an M2M client (design › §9; the CPQ
   * precedent).
   */
  readonly webClientClientId: string;
}

/** The simulator's run-state table (design › §9). */
const STATE_TABLE = 'inventory-simulator-state';
/** The simulator's API key secret path (the registry entry's `X-Api-Key` value;
 * least-privilege `GetSecretValue` scope). */
const API_KEY_SECRET_NAME = 'galaxy/dev/inventory-simulator/api-key';
/** The REGISTRY entry's callback HMAC secret path (the HUB-MANAGED namespace —
 * TM-IS-01). Created by this stack until change 7's hub takes ownership. */
const REGISTRY_CALLBACK_SECRET_NAME =
  'galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac';

export class InventorySimulatorStack extends cdk.Stack {
  /** The simulator control-API endpoint (the registry entry's `baseUrl` points here). */
  public readonly apiEndpoint: string;
  /** The simulator API function's execution-role ARN (the registry entry points at it). */
  public readonly apiFunctionRoleArn: string;

  constructor(scope: Construct, id: string, props: InventorySimulatorStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'inventory-simulator');

    const region = this.region;
    const account = this.account;

    // ------------------------------------------------------- state table (CR)
    // Ephemeral single-reader run state (ADR-0008 decision 2; design › §9):
    // on-demand, PK `pk` / SK `sk`, TTL on `ttl` (UPDATE# rows, ~7 days). No
    // GSI — the order-item history index is a base-table PK-prefix query
    // (design › §9 `UPDATEIDX#orderitem#…`). On-demand + PITR off in dev
    // (galaxy-aws-deploy skill); idle cost ≈ $0.
    const stateTable = new dynamodb.Table(this, 'SimStateTable', {
      tableName: STATE_TABLE,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: 'ttl',
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const stateTableArn = `arn:aws:dynamodb:${region}:${account}:table/${STATE_TABLE}`;

    // ------------------------------------------------- callback + API-key secrets
    // TM-IS-01: the REGISTRY entry's callback HMAC secret (the hub-managed
    // namespace) and the simulator's API key. Both are created with generated
    // placeholder values (galaxy-aws-deploy skill: secrets are created
    // empty/placeholder; a human sets the real value through Studio or the
    // console — the hub/stub reads whatever value is present, so the generated
    // value is immediately functional). The RECEIVER secret
    // `galaxy/dev/inventory-sync/callback-hmac` is NOT created here (the
    // InventorySync stack owns it) and is NEVER readable by this role.
    const apiKeySecret = new secretsmanager.Secret(this, 'ApiKeySecret', {
      secretName: API_KEY_SECRET_NAME,
      description:
        'Galaxy inventory-simulator API key (the registry entry X-Api-Key value) — placeholder; ' +
        'set the real one via Studio/console',
      generateSecretString: {
        excludePunctuation: true,
        passwordLength: 64,
      },
    });
    const registryCallbackSecret = new secretsmanager.Secret(this, 'RegistryCallbackSecret', {
      secretName: REGISTRY_CALLBACK_SECRET_NAME,
      description:
        'Galaxy integration-hub registry entry callback HMAC secret (inventory-simulator) — ' +
        'hub-managed namespace; the simulator signs its callback to the hub receiver with it. ' +
        'Forward obligation: change 7 hub must ADOPT, not duplicate, this secret.',
      generateSecretString: {
        excludePunctuation: true,
        passwordLength: 64,
      },
    });

    // ------------------------------------------------------- control API (CR)
    // The authorizer seam is deliberately UNSET (handler-side Cognito JWT +
    // the delivered `admin` role). The stage throttle is explicit (rate 100 /
    // burst 50). One proxy route → the router Lambda (both the TMF paths and
    // `/_sim/inventory`).
    const simulatorApi = new GalaxyHttpApi(this, 'InventorySimulatorApi', {
      component: 'inventory-simulator',
      apiName: 'galaxy-dev-inventory-simulator',
      description: 'Galaxy inventory simulator (TMF637/638/639 target + /_sim/inventory control API)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    // The router Lambda: 300 s timeout (the bounded-injection budget guard —
    // the CPQ precedent; injected latency + retries inside one invocation).
    const apiFunction = new GalaxyPythonFunction(this, 'InventorySimulatorApiFunction', {
      component: 'inventory-simulator',
      entry: path.join(__dirname, '..', '..', 'simulators', 'inventory'),
      handler: 'inventory_simulator.router.handler',
      description: 'Galaxy inventory simulator handlers (add-inventory-sync)',
      memorySize: 512,
      timeout: Duration.seconds(300),
      environment: {
        // Handler-side JWT auth (the control API authenticates human admins;
        // the audience is the PKCE web client).
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        GALAXY_AUTH_AUDIENCE: props.webClientClientId,
        // The run-state table + the two secrets (the values stay in Secrets
        // Manager — read at run time, never env vars; TM-IS-01).
        SIM_STATE_TABLE_NAME: STATE_TABLE,
        SIM_API_KEY_SECRET_ARN: apiKeySecret.secretArn,
        // TM-IS-01: the REGISTRY entry's callback secret (hub-managed
        // namespace) — NEVER the receiver secret.
        SIM_CALLBACK_HMAC_SECRET_ARN: registryCallbackSecret.secretArn,
      },
      policyStatements: [
        // DynamoDB CRUD + Query + Scan on the run-state table (design › §9 —
        // no DSQL, no VP). DeleteItem + Scan are included: `POST /reset` calls
        // `store.delete_all()`, which SCANS the whole table (the run state spans
        // many partition keys — CONFIG#/ITEM#/UPDATE#/UPDATEIDX#/IDEM# — so a
        // single-pk Query cannot enumerate them; the CPQ precedent only deletes
        // one pk's submissions) and DeleteItems each row. No `index/*` wildcard
        // (the table has no GSI — the history index is a base-table PK-prefix
        // query). DEPLOY FIX 2026-12-08: Scan was missing (the first dev deploy's
        // /reset 500'd with AccessDeniedException on dynamodb:Scan — the m-0015
        // missing-verb class).
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:Query',
            'dynamodb:Scan',
            'dynamodb:DeleteItem',
          ],
          resources: [stateTableArn],
        }),
        // TM-IS-01: the simulator's role reads ONLY its API key and the
        // REGISTRY entry's callback secret (hub-managed namespace) — scoped,
        // and NEVER the receiver secret `galaxy/dev/inventory-sync/callback-hmac`
        // (asserted in the jest test). The wildcards are confined to the two
        // secret paths (Secrets Manager ARNs carry a random suffix).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [
            `arn:aws:secretsmanager:${region}:${account}:secret:${API_KEY_SECRET_NAME}*`,
            `arn:aws:secretsmanager:${region}:${account}:secret:${REGISTRY_CALLBACK_SECRET_NAME}*`,
          ],
        }),
        // NO DSQL, NO VP, NO events:PutEvents (the simulator publishes no hub
        // events — CPQ precedent), NO SQS.
      ],
    });

    const integration = new HttpLambdaIntegration('InventorySimulatorIntegration', apiFunction);
    simulatorApi.api.addRoutes({
      path: '/{proxy+}',
      methods: [HttpMethod.ANY],
      integration,
    });

    this.apiEndpoint = simulatorApi.api.apiEndpoint;
    this.apiFunctionRoleArn = apiFunction.role!.roleArn;

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: simulatorApi.api.apiEndpoint,
      description: 'Inventory simulator control-API endpoint (/_sim/inventory + TMF target paths)',
    });
    new CfnOutput(this, 'ApiFunctionRoleArn', {
      value: this.apiFunctionRoleArn,
      description: 'Inventory simulator API function execution role (the registry entry points at it)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // cpq-simulator stack.

    // APIG4 — the control API authenticates in the handler (handler-side
    // Cognito JWT + the delivered `admin` role), not at the gateway. The
    // authorizer seam is deliberately unset; unauthenticated requests are
    // throttled at the stage (rate 100 / burst 50) and rejected with a TMF 401.
    Validations.of(simulatorApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (handler-side Cognito JWT + the delivered admin role) is the ' +
        'decided mechanism; the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50) ' +
        'and rejected with a TMF 401 in application code.',
    });

    // DDB3 — PITR off in dev (galaxy-aws-deploy skill). The table holds
    // ephemeral simulator run state (TTL update records + seeded config/items),
    // not durable records.
    Validations.of(stateTable).acknowledge({
      id: 'AwsSolutions-DDB3',
      reason:
        'Point-in-time Recovery is off in dev (galaxy-aws-deploy skill); the table holds ' +
        'ephemeral simulator run state (TTL update records + seeded config / items), not ' +
        'durable records (ADR-0008 decision 2; design › §9).',
    });

    // SMG4 — both secrets are static placeholders (no rotation target: they are
    // not rotatable RDS/Aurora secrets, and the hub/stub + simulator read the
    // values as-is). Automatic rotation is out of scope for the showcase; a
    // human sets/rotates the values via Studio or the console.
    const smg4Reason =
      'The secret is a static placeholder secret (no rotation target - not a rotatable ' +
      'RDS/Aurora secret); the hub/stub and the simulator read the value as-is. Automatic ' +
      'rotation is out of scope for the showcase; a human sets/rotates it via Studio or the ' +
      'console (galaxy-aws-deploy skill; TM-IS-01).';
    for (const secret of [apiKeySecret, registryCallbackSecret]) {
      Validations.of(secret).acknowledge({ id: 'AwsSolutions-SMG4', reason: smg4Reason });
    }

    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §9/§10).';
    // IAM5 — the two secret-path grants use a trailing wildcard (Secrets
    // Manager ARNs carry a random suffix), confined to the inventory-simulator
    // API-key + registry-callback secret paths (TM-IS-01).
    const iam5Reason =
      'Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants ' +
      'use a trailing wildcard; the wildcard is confined to the galaxy/dev/inventory-simulator ' +
      'API-key and the hub-managed registry callback-secret paths (design › §9/§10; TM-IS-01).';

    Validations.of(apiFunction).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
    if (apiFunction.role) {
      Validations.of(apiFunction.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      Validations.of(apiFunction.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
    }
  }
}
