import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import { LambdaInvoke } from 'aws-cdk-lib/aws-scheduler-targets';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import { bundledContentHash } from './cr-trigger';
import type { Construct } from 'constructs';

/**
 * The fulfillment-simulator stack (add-fulfillment-simulators tasks 7.1/7.2;
 * design › §9 — ONE parameterized class, TWO instantiations): the Cosmos
 * (OTT security + third-party fulfillment) and OSO (connectivity
 * fulfillment) system stand-ins, deployed as standalone external-system units
 * with their own HTTP API, router Lambda, callback queue + dispatcher Lambda
 * (the ADR-0021 two-lane delivery: fast-lane SQS + `rate(1 minute)` Scheduler
 * backstop over ONE delivery path), the simulator-owned run-state table and
 * the seed custom resource.
 *
 * **One class, two instantiations — no drift** (HLD D1): `infra/bin/galaxy.ts`
 * instantiates this stack twice — `Galaxy-dev-CosmosSimulator` and
 * `Galaxy-dev-OsoSimulator` — mirroring the shared-core decision in code
 * (`packages/fulfillment-core` + the two thin shells). Everything
 * per-simulator (table name, secret paths, API name, queue name, handler
 * strings, component tag) is DERIVED from `systemId`, so the two stacks
 * cannot drift; the prop shape is the NRM stack's (`userPoolId`,
 * `webClientClientId`) plus `systemId`.
 *
 * Deploy order: Foundation → Identity → … → CosmosSimulator · OsoSimulator
 * (order free between the two; **no deploy-time dependency on
 * IntegrationHub** — the callback endpoint is runtime configuration, the
 * `callbackUrl` config knob). The simulators have NO M2M client (targets, not
 * clients — design › §9, D8) and publish NO hub events (no `events:PutEvents`
 * grant; CPQ precedent).
 *
 * **TM-IS-01 (the split callback-secret topology, tightened per design › §15):**
 * the simulator signs its callback to the hub's receiver with the REGISTRY
 * entry's callback secret in the HUB-MANAGED namespace
 * (`galaxy/dev/integration-hub/registry/<sys>/callback-hmac`), created by THIS
 * stack until the hub takes ownership (**forward obligation — the hub must
 * adopt, not duplicate, this secret**; the registry system ids `cosmos`/`oso`
 * are assumed — change 9 coordinates; if the ids differ, only the secret path
 * and registry entry change). The SPLIT-SECRET grants are per function:
 * the ROUTER role reads ONLY the api-key secret (it never signs) and the
 * DISPATCHER role reads ONLY the registry callback-hmac secret (never the
 * api-key, never any receiver secret — those live in the hub/receiver stacks).
 *
 * The control API's authorizer seam is deliberately UNSET (handler-side
 * Cognito JWT + the delivered `admin` role); the stage throttle is explicit
 * (rate 100 / burst 50 — the DoS bound, threat-model T-10). The router Lambda
 * runs with a 120 s timeout (the bounded-injection budget: worst case
 * `latencyMs` 25 s + `timeoutHoldMs` 25 s + margin — the CPQ/NRM
 * budget-guard pattern, tightened to the design › §8 bounds).
 */
export type FulfillmentSystemId = 'cosmos' | 'oso';

export interface FulfillmentSimulatorStackProps extends cdk.StackProps {
  /**
   * Which fulfillment system this stack stands in for. Every per-simulator
   * name (state table, secret paths, API name, queue name, handlers,
   * component tag) is derived from it — one class, two instantiations, no
   * drift (design › §9; HLD D1).
   */
  readonly systemId: FulfillmentSystemId;
  /** The Cognito user pool id (Identity) — the control-API JWT issuer. */
  readonly userPoolId: string;
  /**
   * The PKCE web client id (Identity) — the control-API audience. The
   * simulator's control API authenticates human admins (the `admin` role), so
   * the audience is the web client, NOT an M2M client (design › §9/§16; the
   * NRM/inventory-simulator precedent — D8: no M2M client).
   */
  readonly webClientClientId: string;
}

export class FulfillmentSimulatorStack extends cdk.Stack {
  /** The simulator control-API endpoint (the registry entry's `baseUrl` points here). */
  public readonly apiEndpoint: string;
  /** The router Lambda's execution-role ARN. */
  public readonly apiFunctionRoleArn: string;
  /** The dispatcher Lambda's execution-role ARN. */
  public readonly dispatcherFunctionRoleArn: string;

  constructor(scope: Construct, id: string, props: FulfillmentSimulatorStackProps) {
    super(scope, id, props);

    const sys = props.systemId;
    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', `${sys}-simulator`);

    const region = this.region;
    const account = this.account;

    // ------------------------------------------------- derived per-sim names
    // Every name derives from `systemId` — the two instantiations are
    // structurally identical by construction (design › §9).
    const stateTableName = `${sys}-simulator-state`;
    const apiKeySecretName = `galaxy/dev/${sys}-simulator/api-key`;
    const registryCallbackSecretName = `galaxy/dev/integration-hub/registry/${sys}/callback-hmac`;
    const apiName = `galaxy-dev-${sys}-simulator`;
    const callbackQueueName = `${sys}-simulator-callbacks`;
    const component = `${sys}-simulator`;

    // ------------------------------------------------------- state table (CR)
    // Ephemeral run state (ADR-0008 decision 2; design › §2/§9): on-demand,
    // PK `pk` / SK `sk`, TTL `ttl` (run items only — config/work types/
    // scenarios never expire). GSI1 `records-by-time` (GSI1PK="RECORDS",
    // GSI1SK = zero-padded epoch ms — newest-first record pages) and GSI2
    // `callbacks-due` (GSI2PK="CALLBACKS", GSI2SK = zero-padded
    // callbackDueAt epoch ms — the backstop scan; keys removed by the
    // delivery mark). On-demand + PITR off in dev (galaxy-aws-deploy skill);
    // idle cost ≈ $0.
    const stateTable = new dynamodb.Table(this, 'SimStateTable', {
      tableName: stateTableName,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: 'ttl',
      removalPolicy: RemovalPolicy.DESTROY,
    });
    stateTable.addGlobalSecondaryIndex({
      indexName: 'records-by-time',
      partitionKey: { name: 'GSI1PK', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'GSI1SK', type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    stateTable.addGlobalSecondaryIndex({
      indexName: 'callbacks-due',
      partitionKey: { name: 'GSI2PK', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'GSI2SK', type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });

    const stateTableArn = `arn:aws:dynamodb:${region}:${account}:table/${stateTableName}`;

    // ------------------------------------------------- callback + API-key secrets
    // TM-IS-01: the REGISTRY entry's callback HMAC secret (the hub-managed
    // namespace) and the simulator's API key. Both are created with generated
    // placeholder values (galaxy-aws-deploy skill: secrets are created
    // empty/placeholder; a human sets the real value through Studio or the
    // console — the hub + simulator read whatever value is present, so the
    // generated value is immediately functional). The RECEIVER secrets
    // (the hub/billing-bridge/inventory-sync side) are NOT created here and
    // are NEVER readable by either function role (the split-secret topology,
    // design › §15).
    const apiKeySecret = new secretsmanager.Secret(this, 'ApiKeySecret', {
      secretName: apiKeySecretName,
      description:
        `Galaxy ${sys}-simulator API key (the registry entry X-Api-Key value) — placeholder; ` +
        'set the real one via Studio/console',
      generateSecretString: {
        excludePunctuation: true,
        passwordLength: 64,
      },
    });
    const registryCallbackSecret = new secretsmanager.Secret(this, 'RegistryCallbackSecret', {
      secretName: registryCallbackSecretName,
      description:
        `Galaxy integration-hub registry entry callback HMAC secret (${sys}-simulator) — ` +
        'hub-managed namespace; the dispatcher signs its callback to the hub receiver with it. ' +
        'Forward obligation: the hub must ADOPT, not duplicate, this secret.',
      generateSecretString: {
        excludePunctuation: true,
        passwordLength: 64,
      },
    });

    // ------------------------------------------------------- vendor + control API (CR)
    // The authorizer seam is deliberately UNSET (handler-side Cognito JWT +
    // the delivered `admin` role — APIG4 ack). The stage throttle is explicit
    // (rate 100 / burst 50 — the DoS bound, T-10). One proxy route → the
    // router Lambda (the disjoint `/v1/*` vendor surface and `/_sim/<sys>/*`
    // control surface; the two gates are independent in the handler).
    const simulatorApi = new GalaxyHttpApi(this, 'SimulatorApi', {
      component,
      apiName,
      description: `Galaxy ${sys} fulfillment simulator (vendor work API + /_sim/${sys} control API)`,
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    // --------------------------------------------- callback queue + DLQ (ADR-0021)
    // The fast lane: the router enqueues `{workId}` messages (delay seconds =
    // time until callbackDueAt, only when ≤ 900 s; enqueue failure absorbed —
    // the Scheduler backstop is the guarantee). Standard queue + DLQ
    // (maxReceiveCount 5 — AGENTS.md §2.4) + SSL-only deny (SQS4 pattern —
    // event-hub precedent).
    const callbackDlq = new sqs.Queue(this, 'CallbackDlq', {
      queueName: `${callbackQueueName}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const callbackQueue = new sqs.Queue(this, 'CallbackQueue', {
      queueName: callbackQueueName,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout must exceed the worst-case batch
      // invocation: batch 10 × the dispatcher's 60 s timeout = 600 s ceiling;
      // 300 s covers the realistic case (each delivery POST is bounded at
      // 10 s) and a redelivered in-flight message is safe — the conditional
      // delivery mark is the complete dedupe guard (design › §2 guard 2).
      visibilityTimeout: Duration.seconds(300),
      deadLetterQueue: { queue: callbackDlq, maxReceiveCount: 5 },
    });

    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // router's SendMessage and the ESM both use HTTPS, so this never blocks a
    // legitimate caller.
    callbackQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [callbackQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // ------------------------------------------------------- router Lambda (CR)
    // 512 MB, 120 s timeout — the bounded-injection budget: worst case
    // `latencyMs` 25 s + `timeoutHoldMs` 25 s + margin (the CPQ/NRM
    // budget-guard pattern, tightened to the design › §8 bounds).
    // SPLIT-SECRET (design › §15): the router reads ONLY the api-key secret
    // (it never signs callbacks) — the exact secret ARN (created in this
    // stack, so the token resolves to the real ARN including Secrets
    // Manager's random suffix; the CPQ build-verification-point-7 precedent —
    // no wildcard).
    const routerFunction = new GalaxyPythonFunction(this, 'RouterFunction', {
      component,
      entry: path.join(__dirname, '..', '..', 'simulators', sys),
      handler: `${sys}_simulator.router.handler`,
      description: `Galaxy ${sys} fulfillment simulator handlers (add-fulfillment-simulators)`,
      memorySize: 512,
      timeout: Duration.seconds(120),
      environment: {
        // Handler-side JWT auth (the control API authenticates human admins;
        // the audience is the PKCE web client — design › §16).
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        GALAXY_AUTH_AUDIENCE: props.webClientClientId,
        // The run-state table + the system id + the api-key secret (the value
        // stays in Secrets Manager — read at run time, never env vars) + the
        // fast-lane queue (design › §16).
        SIM_STATE_TABLE_NAME: stateTableName,
        SIM_SYSTEM_ID: sys,
        SIM_API_KEY_SECRET_ARN: apiKeySecret.secretArn,
        SIM_CALLBACK_QUEUE_URL: callbackQueue.queueUrl,
      },
      policyStatements: [
        // DynamoDB on the run-state table + its GSIs (design › §9 IAM table —
        // no DSQL, no VP). The full verb set: the accept transaction
        // (TransactWriteItems), the config merge (UpdateItem), the record
        // listing (Query on GSI1), the reset (Scan + BatchWriteItem — the
        // delivered history.reset deletes run items in chunks of 25 via
        // BatchWriteItem, store.py delete_run_items; the design's §9 table
        // named DeleteItem, the implementation diverged — deploy smoke
        // 2026-12-23 caught the AccessDeniedException), the
        // workType/scenario lookups (GetItem).
        new iam.PolicyStatement({
          actions: [
            'dynamodb:GetItem',
            'dynamodb:PutItem',
            'dynamodb:UpdateItem',
            'dynamodb:Query',
            'dynamodb:Scan',
            'dynamodb:DeleteItem',
            'dynamodb:BatchWriteItem',
            'dynamodb:TransactWriteItems',
          ],
          resources: [stateTableArn, `${stateTableArn}/index/*`],
        }),
        // SPLIT-SECRET (design › §15): the router reads ONLY the api-key
        // secret — NEVER the registry callback-hmac secret (the dispatcher
        // owns signing) and NEVER any receiver secret. Exact ARN (no
        // wildcard — the secret is created in this stack).
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [apiKeySecret.secretArn],
        }),
        // The fast-lane enqueue: sqs:SendMessage on its callback queue ONLY
        // (grantSendMessages scopes the policy to the queue ARN).
        // NO events:PutEvents (the simulator publishes no hub events — D10),
        // NO DSQL, NO VP.
      ],
    });
    callbackQueue.grantSendMessages(routerFunction);

    const integration = new HttpLambdaIntegration('SimulatorIntegration', routerFunction);
    simulatorApi.api.addRoutes({
      path: '/{proxy+}',
      methods: [HttpMethod.ANY],
      integration,
    });

    // ---------------------------------------------------- dispatcher Lambda (CR)
    // 256 MB, 60 s; SQS event source mapping (batchSize 10) + the Scheduler
    // backstop target — the SAME function, two triggers, one delivery path
    // (design › §5/§9). SPLIT-SECRET (design › §15): the dispatcher reads
    // ONLY the registry callback-hmac secret (it signs every callback) —
    // NEVER the api-key secret, NEVER any receiver secret. Exact ARN (no
    // wildcard — the secret is created in this stack).
    const dispatcherFunction = new GalaxyPythonFunction(this, 'DispatcherFunction', {
      component,
      entry: path.join(__dirname, '..', '..', 'simulators', sys),
      handler: `${sys}_simulator.dispatcher.handler`,
      description: `Galaxy ${sys} fulfillment simulator callback dispatcher (add-fulfillment-simulators)`,
      memorySize: 256,
      timeout: Duration.seconds(60),
      environment: {
        SIM_STATE_TABLE_NAME: stateTableName,
        SIM_SYSTEM_ID: sys,
        // The registry callback-hmac secret (read at delivery time — the
        // value never appears in payloads, records or logs; m-0349: ARNs
        // live in env vars only).
        SIM_CALLBACK_HMAC_SECRET_ARN: registryCallbackSecret.secretArn,
        SIM_MAX_DELIVERY_ATTEMPTS: '5',
      },
      policyStatements: [
        // DynamoDB on the run-state table + its GSIs (design › §9 IAM table):
        // GetItem (read the work + current config), UpdateItem (the
        // conditional delivery marks), Query (the GSI2 backstop scan). NO
        // Put/Scan/Delete — delivery marks and record updates only.
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:UpdateItem', 'dynamodb:Query'],
          resources: [stateTableArn, `${stateTableArn}/index/*`],
        }),
        // SPLIT-SECRET (design › §15): the dispatcher reads ONLY the registry
        // callback-hmac secret — NEVER the api-key secret, NEVER any receiver
        // secret. Exact ARN (no wildcard — the secret is created in this
        // stack). SQS consume is granted below via grantConsumeMessages.
        // NO events:PutEvents, NO DSQL, NO VP.
        new iam.PolicyStatement({
          actions: ['secretsmanager:GetSecretValue'],
          resources: [registryCallbackSecret.secretArn],
        }),
      ],
    });
    // The ESM's grants: ReceiveMessage/DeleteMessage/GetQueueAttributes/
    // ChangeMessageVisibility on its queue ONLY (design › §9 IAM table).
    callbackQueue.grantConsumeMessages(dispatcherFunction);

    // The event source mapping (design › §9: batchSize 10; the dispatcher
    // never raises on delivery failure — it records instead — but partial
    // batch reporting is the delivered safety pattern so one poison message
    // cannot redeliver the whole batch).
    new lambda.EventSourceMapping(this, 'DispatcherEsm', {
      eventSourceArn: callbackQueue.queueArn,
      target: dispatcherFunction,
      batchSize: 10,
      reportBatchItemFailures: true,
    });

    // --------------------------------------------- backstop schedule (CR)
    // The guarantee lane (ADR-0021): `rate(1 minute)` → the dispatcher
    // function ARN directly (the m-0330 / event-hub sweeper pattern — no
    // alias; the dispatcher is a PLAIN Lambda, not a durable execution).
    // Empty payload → the GSI2 due-and-undelivered scan (every due work of
    // ANY delay size, including enqueue losses and redelivery exhaustion).
    const backstopTarget = new LambdaInvoke(dispatcherFunction);
    new scheduler.Schedule(this, 'BackstopSchedule', {
      schedule: scheduler.ScheduleExpression.rate(Duration.minutes(1)),
      target: backstopTarget,
    });

    // ---------------------------------------------------------- seed (CR)
    // Get-or-create the seeded state at deploy time (design › §7; the
    // m-0120/CPQ precedent): `CONFIG#global` created ONLY if absent (a
    // redeploy never wipes an operator's configuration), the `WORKTYPE#`/
    // `SCENARIO#` definitions re-put (identical data every deploy). The
    // handler `<sys>_simulator.seed_function.lambda_handler` is the CFN
    // Provider onEvent wrapper. IAM: GetItem + PutItem ONLY (m-0227/RC-4 —
    // the seed never updates, queries, scans or deletes; no `index/*`
    // wildcard — the seed role stays wildcard-free).
    const seedFunction = new GalaxyPythonFunction(this, 'SeedFunction', {
      component,
      entry: path.join(__dirname, '..', '..', 'simulators', sys),
      handler: `${sys}_simulator.seed_function.lambda_handler`,
      description: `Galaxy ${sys} fulfillment simulator seed custom resource (add-fulfillment-simulators)`,
      timeout: Duration.minutes(2),
      environment: {
        SIM_STATE_TABLE_NAME: stateTableName,
        SIM_SYSTEM_ID: sys,
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
          resources: [stateTableArn],
        }),
      ],
    });
    const seedProvider = new cr.Provider(this, 'SeedProvider', {
      onEventHandler: seedFunction,
    });
    new cdk.CustomResource(this, 'SimulatorSeed', {
      serviceToken: seedProvider.serviceToken,
      resourceType: `Custom::Galaxy${sys.charAt(0).toUpperCase()}${sys.slice(1)}SimulatorSeed`,
      // Content trigger (board m-2078): the hash of the bundled seed set (the
      // Lambda's shipped `src/`). CFN re-invokes a custom resource only on a
      // PROPERTY change, never on a Lambda-code-only update, so without this the
      // CR would not re-run when a change adds seed data. The handler is
      // idempotent (get-or-create; an existing item is never overwritten).
      properties: { contentHash: bundledContentHash(seedFunction.entry) },
    });

    // ---------------------------------------------------------------- outputs
    this.apiEndpoint = simulatorApi.api.apiEndpoint;
    this.apiFunctionRoleArn = routerFunction.role!.roleArn;
    this.dispatcherFunctionRoleArn = dispatcherFunction.role!.roleArn;

    new CfnOutput(this, 'ApiEndpoint', {
      value: simulatorApi.api.apiEndpoint,
      description: `${sys} fulfillment simulator API endpoint (/_sim/${sys} + /v1 vendor paths)`,
    });
    new CfnOutput(this, 'ApiFunctionRoleArn', {
      value: this.apiFunctionRoleArn,
      description: `${sys} fulfillment simulator router function execution role`,
    });
    new CfnOutput(this, 'DispatcherFunctionRoleArn', {
      value: this.dispatcherFunctionRoleArn,
      description: `${sys} fulfillment simulator dispatcher function execution role`,
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // nrm-simulator / inventory-simulator / billing-bridge / event-hub stacks.

    // APIG4 — the control API authenticates in the handler (handler-side
    // Cognito JWT + the delivered `admin` role), not at the gateway. The
    // authorizer seam is deliberately unset; unauthenticated requests are
    // throttled at the stage (rate 100 / burst 50 — the DoS bound, T-10) and
    // rejected with a TMF 401 in application code.
    Validations.of(simulatorApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side JWT auth (handler-side Cognito JWT + the delivered admin role) is the ' +
        'decided mechanism; the gateway authorizer seam is deliberately unset. ' +
        'Unauthenticated requests are throttled at the stage (rateLimit 100 / burstLimit 50) ' +
        'and rejected with a TMF 401 in application code.',
    });

    // DDB3 — PITR off in dev (galaxy-aws-deploy skill). The table holds
    // ephemeral simulator run state (30-day-TTL work records + seeded
    // config/work types/scenarios), not durable records.
    Validations.of(stateTable).acknowledge({
      id: 'AwsSolutions-DDB3',
      reason:
        'Point-in-time Recovery is off in dev (galaxy-aws-deploy skill); the table holds ' +
        'ephemeral simulator run state (30-day-TTL work records + seeded config / work ' +
        'types / scenarios), not durable records (ADR-0008 decision 2; design › §9).',
    });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the dispatcher's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to the callback queue (the surface the
    // router writes to).
    Validations.of(callbackDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the callback ' +
        'queue, the surface the router writes to (design › §5/§9).',
    });

    // SMG4 — both secrets are static placeholders (no rotation target: they are
    // not rotatable RDS/Aurora secrets, and the hub + simulator read the
    // values as-is). Automatic rotation is out of scope for the showcase; a
    // human sets/rotates the values via Studio or the console.
    const smg4Reason =
      'The secret is a static placeholder secret (no rotation target - not a rotatable ' +
      'RDS/Aurora secret); the hub and the simulator read the value as-is. Automatic ' +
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
      'least-privilege inline statements (design › §9/§15).';
    // IAM5 — the state-table GSI grants use `table/<name>/index/*` (the
    // standard DynamoDB GSI grant shape — the record listing queries GSI1,
    // the backstop scan queries GSI2). The secret grants use EXACT ARNs (the
    // secrets are created in this stack — no secret-path wildcard).
    const iam5Reason =
      'The state-table GSI grant table/<name>/index/* is the standard DynamoDB GSI grant ' +
      'shape (the record listing queries GSI1 records-by-time, the backstop scan queries ' +
      'GSI2 callbacks-due — design › §2/§9). The secret grants use exact ARNs (the secrets ' +
      'are created in this stack), so no secret-path wildcard exists.';

    for (const fn of [routerFunction, dispatcherFunction, seedFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
    // IAM5 only where a wildcard grant exists (the router + dispatcher roles
    // carry the `index/*` GSI grants; the seed role is wildcard-free).
    for (const fn of [routerFunction, dispatcherFunction]) {
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM5', reason: iam5Reason });
      }
    }

    // The LambdaInvoke target creates a schedule-invocation role on the stack
    // (`SchedulerRoleForTarget-<hash>`) granting `lambda:InvokeFunction` on the
    // dispatcher function ARN with a version/alias suffix (`:<name>:*`). The
    // trailing `:*` is how EventBridge Scheduler targets a function version —
    // it is not an over-broad grant (the event-hub / billing-bridge precedent).
    for (const child of this.node.children) {
      const leaf = child.node.path.split('/').pop() ?? '';
      if (leaf.startsWith('SchedulerRoleForTarget')) {
        Validations.of(child).acknowledge({
          id: 'AwsSolutions-IAM5',
          reason:
            'EventBridge Scheduler invokes the dispatcher via lambda:InvokeFunction on the ' +
            'function ARN with the version/alias suffix (:<name>:*); the trailing wildcard ' +
            'is how Scheduler targets a function version, not an over-broad grant ' +
            '(aws-cdk-lib aws-scheduler-targets LambdaInvoke internal role).',
        });
      }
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