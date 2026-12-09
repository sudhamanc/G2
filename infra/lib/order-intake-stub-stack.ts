import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { HttpMethod } from 'aws-cdk-lib/aws-apigatewayv2';
import { HttpLambdaIntegration } from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import { CfnOutput, Duration, RemovalPolicy, Tags, Validations } from 'aws-cdk-lib';
import { GalaxyHttpApi } from './constructs/galaxy-http-api';
import { GalaxyPythonFunction } from './constructs/galaxy-python-function';
import type { Construct } from 'constructs';

/**
 * The order-intake stub stack (add-cpq-simulator task 6.3; design › §6c, HLD
 * D6, ADR-0008 decision 3): a minimal, deployable stand-in for the
 * product-ordering intake edge, implementing the **published baseline**
 * (`openspec/specs/product-ordering`) so the CPQ simulator's scenarios —
 * idempotent duplicate, TMF 400 rejection, retry with the same key — are
 * observable before the real product-ordering (change 4) exists.
 *
 * **Test-scoped infrastructure:** this stack is retired (or kept clearly
 * test-scoped) when change 4 lands (ADR-0008 consequence). Its code lives
 * under `tests/stubs/order-intake` (HLD D6); the stack is deployed to dev so
 * the integration tests and the demo can point the simulator's `targetUrl` at
 * it.
 *
 * Deploy order: Foundation → Identity → ComponentIdentities → CpqSimulator →
 * **OrderIntakeStub**. The stub's auth audience is the CPQ simulator's
 * dedicated M2M client id (`cpqSimulatorClientId` — the simulator's tokens are
 * the only ones accepted, threat-model T-10). The **cross-stack SQS grant**
 * (§6c) imports the simulator's API-function role and grants it
 * `sqs:SendMessage` on the stub queue ONLY (never a wildcard — T-5); the
 * simulator's own stack grants no SQS.
 */
export interface OrderIntakeStubStackProps extends cdk.StackProps {
  /** The Cognito user pool id (Identity) — the stub's JWT issuer. */
  readonly userPoolId: string;
  /**
   * The CPQ simulator's dedicated M2M client id (ComponentIdentities) — the
   * stub's auth audience. Only the simulator's tokens are accepted (T-10).
   */
  readonly cpqSimulatorClientId: string;
  /**
   * The CPQ simulator API-function execution-role ARN (CpqSimulator output).
   * Imported here to grant it `sqs:SendMessage` on the stub queue (the
   * simulator's async channel; §6c — the simulator's own stack grants none).
   */
  readonly cpqSimulatorApiFunctionRoleArn: string;
}

/** The stub dedupe store (design › §2b). */
const ORDERS_TABLE = 'stub-orders';
/** The stub async queue + DLQ naming prefix. */
const QUEUE_PREFIX = 'galaxy-order-intake-stub';
/** The deployed API base path (TMF622 v5 product-ordering intake). */
const API_BASE = '/tmf-api/productOrderingManagement/v5';

export class OrderIntakeStubStack extends cdk.Stack {
  /** The stub API endpoint (the simulator's `targetUrl` points here). */
  public readonly apiEndpoint: string;
  /** The stub async queue URL (the simulator's async channel target). */
  public readonly queueUrl: string;

  constructor(scope: Construct, id: string, props: OrderIntakeStubStackProps) {
    super(scope, id, props);

    // One stack = one component group; the aspect checks this stack-level tag.
    Tags.of(this).add('component', 'order-intake-stub');

    const region = this.region;

    // ------------------------------------------------------- orders table (§2b)
    // The stub dedupe store: on-demand, PK `pk` / SK `sk`, TTL 30 days. Holds
    // the idempotency replay records (`IDEM#`), the natural-key records
    // (`EXTERNAL#`) and the cancellation records (`CANCEL#`). On-demand + PITR
    // off in dev (galaxy-aws-deploy skill); idle cost ≈ $0.
    const ordersTable = new dynamodb.Table(this, 'StubOrdersTable', {
      tableName: ORDERS_TABLE,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: 'ttl',
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const ordersTableArn = `arn:aws:dynamodb:${region}:${this.account}:table/${ORDERS_TABLE}`;

    // ------------------------------------------------------- sync intake API (§7)
    // The authorizer seam is deliberately UNSET (handler-side M2M Bearer auth,
    // RS256/JWKS, audience = the simulator's client id — T-10). The stage
    // throttle is explicit (rate 100 / burst 50). One proxy route under the
    // TMF622 v5 product-ordering base → the router Lambda.
    const stubApi = new GalaxyHttpApi(this, 'StubIntakeApi', {
      component: 'order-intake-stub',
      apiName: 'galaxy-dev-order-intake-stub',
      description: 'Galaxy order-intake stub (test-scoped stand-in for product-ordering)',
      throttle: { rateLimit: 100, burstLimit: 50 },
    });

    // The sync intake Lambda: M2M Bearer auth (audience = the simulator's
    // client id), minimal validation → TMF 400, 201 acknowledged, dedupe on
    // Idempotency-Key + externalId. IAM: DynamoDB get/put on the orders table
    // only (the store uses get_item + put_item — least privilege).
    const intakeFunction = new GalaxyPythonFunction(this, 'StubIntakeApiFunction', {
      component: 'order-intake-stub',
      entry: path.join(__dirname, '..', '..', 'tests', 'stubs', 'order-intake'),
      handler: 'stub_order_intake.router.handler',
      description: 'Galaxy order-intake stub sync receiver (add-cpq-simulator)',
      memorySize: 512,
      environment: {
        // Handler-side M2M auth (design §7): audience = the CPQ simulator's
        // dedicated client id, so only the simulator's tokens are accepted.
        GALAXY_AUTH_ISSUER: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}`,
        GALAXY_AUTH_JWKS_URL: `https://cognito-idp.${region}.amazonaws.com/${props.userPoolId}/.well-known/jwks.json`,
        GALAXY_AUTH_AUDIENCE: props.cpqSimulatorClientId,
        STUB_ORDERS_TABLE_NAME: ORDERS_TABLE,
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
          resources: [ordersTableArn],
        }),
      ],
    });

    const integration = new HttpLambdaIntegration('StubIntakeIntegration', intakeFunction);
    stubApi.api.addRoutes({
      path: `${API_BASE}/{proxy+}`,
      methods: [HttpMethod.ANY],
      integration,
    });

    this.apiEndpoint = stubApi.api.apiEndpoint;

    // ------------------------------------------------- async queue + DLQ + ESM (§7)
    // The stub async channel: a standard SQS queue (+ DLQ, maxReceiveCount 5 —
    // AGENTS.md §2.4) and a recorder Lambda (SQS event source) running the SAME
    // idempotent handler as the sync endpoint (one handler for both entries).
    const stubDlq = new sqs.Queue(this, 'StubRecorderDlq', {
      queueName: `${QUEUE_PREFIX}-dlq`,
      retentionPeriod: Duration.days(14),
    });
    const stubQueue = new sqs.Queue(this, 'StubQueue', {
      queueName: QUEUE_PREFIX,
      retentionPeriod: Duration.days(4),
      // The ESM's visibility timeout (≥ the recorder's 30 s function timeout).
      visibilityTimeout: Duration.seconds(60),
      deadLetterQueue: { queue: stubDlq, maxReceiveCount: 5 },
    });

    // SSL-only enforcement (AwsSolutions-SQS4): deny any non-TLS request. The
    // simulator's SendMessage and the ESM both use HTTPS, so this never blocks
    // a legitimate caller.
    stubQueue.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ['sqs:*'],
        resources: [stubQueue.queueArn],
        conditions: { Bool: { 'aws:SecureTransport': 'false' } },
      }),
    );

    // The recorder Lambda: consumes the queue and runs the same idempotent
    // handler (dedupe on externalId, record to stub-orders). IAM: DynamoDB
    // get/put on the orders table + SQS consume on the queue.
    const recorderFunction = new GalaxyPythonFunction(this, 'StubRecorderFunction', {
      component: 'order-intake-stub',
      entry: path.join(__dirname, '..', '..', 'tests', 'stubs', 'order-intake'),
      handler: 'stub_order_intake.recorder.handler',
      description: 'Galaxy order-intake stub async recorder (add-cpq-simulator)',
      memorySize: 512,
      environment: {
        STUB_ORDERS_TABLE_NAME: ORDERS_TABLE,
      },
      policyStatements: [
        new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
          resources: [ordersTableArn],
        }),
      ],
    });
    stubQueue.grantConsumeMessages(recorderFunction);

    // The event source mapping (batchSize 1, partial batch responses — the
    // event-hub precedent).
    new lambda.EventSourceMapping(this, 'StubRecorderEsm', {
      eventSourceArn: stubQueue.queueArn,
      target: recorderFunction,
      batchSize: 1,
      reportBatchItemFailures: true,
    });

    this.queueUrl = stubQueue.queueUrl;

    // ------------------------------------------------- cross-stack SQS grant (§6c)
    // The simulator's async channel: import the simulator's API-function role
    // (fromRoleArn) and grant it `sqs:SendMessage` on the stub queue ONLY —
    // never a wildcard (T-5). The simulator's own stack grants no SQS; the
    // grant lands here, on the target stack, least-privilege via the queue ARN.
    const simulatorRole = iam.Role.fromRoleArn(
      this,
      'CpqSimulatorApiFunctionRole',
      props.cpqSimulatorApiFunctionRoleArn,
    );
    stubQueue.grantSendMessages(simulatorRole);

    // ---------------------------------------------------------------- outputs
    new CfnOutput(this, 'ApiEndpoint', {
      value: stubApi.api.apiEndpoint,
      description: 'Order-intake stub API endpoint (the simulator targetUrl points here)',
    });
    new CfnOutput(this, 'QueueUrl', {
      value: stubQueue.queueUrl,
      description: 'Order-intake stub async queue URL (the simulator async channel target)',
    });

    // ---------------------------------------------------------- acknowledgments
    // Documented cdk-nag suppressions (written reasons), matching the
    // service-catalog / event-hub stacks.

    // APIG4 — the stub API authenticates in the handler (handler-side M2M
    // Bearer, audience = the simulator's client id, T-10), not at the gateway.
    // The authorizer seam is deliberately unset; unauthenticated requests are
    // throttled at the stage (rate 100 / burst 50) and rejected with a 401.
    Validations.of(stubApi).acknowledge({
      id: 'AwsSolutions-APIG4',
      reason:
        'Handler-side M2M Bearer auth (RS256/JWKS, audience = the CPQ simulator client id, ' +
        'threat-model T-10) is the decided mechanism (design › §7); the gateway authorizer ' +
        'seam is deliberately unset. Unauthenticated requests are throttled at the stage ' +
        '(rateLimit 100 / burstLimit 50) and rejected with a 401 in application code.',
    });

    // DDB3 — PITR off in dev (galaxy-aws-deploy skill). The table holds
    // ephemeral stub dedupe records (30-day TTL), not durable records.
    Validations.of(ordersTable).acknowledge({
      id: 'AwsSolutions-DDB3',
      reason:
        'Point-in-time Recovery is off in dev (galaxy-aws-deploy skill); the table holds ' +
        'ephemeral stub dedupe records (30-day-TTL idempotency/natural-key/cancellation ' +
        'rows), not durable records (test-scoped infrastructure, ADR-0008 decision 3).',
    });

    // SQS4 — the DLQ is internal: only SQS's own redrive writes to it and only
    // the recorder's ESM reads from it; there is no external principal.
    // SSL-only enforcement is applied to the delivery queue (the surface the
    // simulator writes to).
    Validations.of(stubDlq).acknowledge({
      id: 'AwsSolutions-SQS4',
      reason:
        'The DLQ is internal (only SQS redrive writes to it; no external principal can ' +
        'reach it); SSL-only enforcement (aws:SecureTransport) is applied to the delivery ' +
        'queue, the surface the simulator writes to (design › §7).',
    });

    const l1Reason =
      'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
      'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy ' +
      'does not target.';
    const iam4Reason =
      'The Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole policy ' +
      '(CloudWatch Logs write only), the standard minimal Lambda role, plus scoped ' +
      'least-privilege inline statements (design › §6c).';

    for (const fn of [intakeFunction, recorderFunction]) {
      Validations.of(fn).acknowledge({ id: 'AwsSolutions-L1', reason: l1Reason });
      if (fn.role) {
        Validations.of(fn.role).acknowledge({ id: 'AwsSolutions-IAM4', reason: iam4Reason });
      }
    }
  }
}