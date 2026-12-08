import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { BillingBridgeStack } from '../lib/billing-bridge-stack';

/**
 * Billing-bridge stack tests (add-nrm-simulator-and-billing-bridge task 8.2;
 * design › §10). The stack is instantiated with the Foundation + Identity +
 * ComponentIdentities + EventHub + IntegrationHub + ProductCatalog outputs it
 * consumes, then asserted via Template.fromStack. Synth stages the Lambda
 * assets (uv local bundling), so the template is synthesized once in
 * `beforeAll` and reused.
 *
 * Coverage (task 8.2's verify clause):
 *  - the four Cedar policies — `billingSubmitInstruction` (order-operations +
 *    the submitter client), `billingManageInstruction` (the same set),
 *    `billingViewRegistry` (the named-Client viewIntegrationSystem grant, D4),
 *    `billingBridgePublishBinding` (publisher pinned to sourceComponent
 *    "billing-bridge");
 *  - the consumer/sweeper env + grant split (TM-IS-04): both drop
 *    GALAXY_CALLBACK_HMAC_SECRET_ARN and the callback-hmac secret scope; only
 *    the API function carries them;
 *  - the TM-IS-01 receiver-secret split: the CallbackHmacSecret is read ONLY by
 *    the API function's role;
 *  - the scoped submitter-role SQS grant (m-0329 — SendMessage only from the
 *    dedicated submitter role, scoped to the queue ARN, never a wildcard);
 *  - the least-privilege IAM grant lists per function (design › §10);
 *  - the queue + DLQ (maxReceiveCount 5), the ESM (batch 10,
 *    ReportBatchItemFailures), the Scheduler rule, the migration + hub_caller
 *    seed custom resources and the outputs.
 */

// Synth once and reuse: the stack bundles five Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;
let cachedStack: BillingBridgeStack | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const HUB_API_URL = 'https://integration-hub-api.example.com';
const PRODUCT_CATALOG_URL = 'https://product-catalog-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';
const M2M_CLIENT_ID = 'billing-bridge-m2m-id-1234';

function synthBillingBridge(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-billing-bridge-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new BillingBridgeStack(app, 'Galaxy-dev-BillingBridge', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    userPoolArn: 'arn:aws:cognito-idp:us-east-2:123456789012:userpool/user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    hubPublishUrl: HUB_PUBLISH_URL,
    hubUrl: HUB_API_URL,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    // ADR-0004: the dedicated M2M client id is CONSUMED from ComponentIdentities
    // (a deploy-time token in production; a literal here for the template test).
    m2mClientId: M2M_CLIENT_ID,
    productCatalogUrl: PRODUCT_CATALOG_URL,
    // The submitter client id — the same ComponentIdentities entry for this
    // change (the m-0329 precedent).
    submitterClientId: M2M_CLIENT_ID,
  });
  cachedStack = stack;
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The five Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthBillingBridge();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthBillingBridge().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthBillingBridge().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthBillingBridge().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthBillingBridge().findResources('AWS::VerifiedPermissions::Policy');
  return Object.values(policies).map((p) => ({
    name: (p.Properties as { Name?: string }).Name ?? '',
    statementJson: JSON.stringify(
      (p.Properties as { Definition?: { Static?: { Statement?: unknown } } }).Definition?.Static
        ?.Statement ?? '',
    ),
  }));
}

/** All IAM policy documents in the stack (as strings). */
function iamPolicyDocuments(): string[] {
  const policies = synthBillingBridge().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

describe('BillingBridgeStack — HTTP API (8.2, D1)', () => {
  test('stage throttle is set explicitly: rateLimit 100, burstLimit 50', () => {
    synthBillingBridge().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthBillingBridge().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /tmf-api/billingBridgeManagement/v5/{proxy+}', () => {
    const routes = synthBillingBridge().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /tmf-api/billingBridgeManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthBillingBridge().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('BillingBridgeStack — Cedar policies (8.2, design §10)', () => {
  test('billingSubmitInstruction grants the order-operations role AND the submitter client', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/billingSubmitInstruction');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('submitBillingInstruction');
    expect(policy!.statementJson).toContain('order-operations');
    // The consumed ComponentIdentities client id (a deploy-time token; a literal
    // in this template test).
    expect(policy!.statementJson).toContain(M2M_CLIENT_ID);
    // Cross-kind confusion is default-denied: no blanket `principal is Client`.
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('billingManageInstruction grants the same set (cancel is a system caller, D10)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/billingManageInstruction');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageBillingInstruction');
    expect(policy!.statementJson).toContain('order-operations');
    expect(policy!.statementJson).toContain(M2M_CLIENT_ID);
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('billingViewRegistry is a named-Client permit on viewIntegrationSystem (D4)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/billingViewRegistry');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('viewIntegrationSystem');
    expect(policy!.statementJson).toContain(`Client::\\"${M2M_CLIENT_ID}\\"`);
    // Read-only on the registry; no blanket Client grant.
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('billingBridgePublishBinding pins the publisher to sourceComponent "billing-bridge"', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/billingBridgePublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"billing-bridge\\"');
    expect(policy!.statementJson).toContain(M2M_CLIENT_ID);
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('all four policy names carry the name/ prefix (the delivered ICA fix)', () => {
    const names = cedarPolicies().map((p) => p.name);
    expect(names).toHaveLength(4);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });

  test('every Cedar statement has balanced parentheses (the deploy-validation guard)', () => {
    // The real Verified Permissions service rejects a malformed policy body at
    // deploy ("Failed to validate policy body"); cdk synth does NOT validate
    // Cedar. Guard the balance here so a syntax slip is caught at test time.
    const policies = cedarPolicies();
    expect(policies).toHaveLength(4);
    for (const { name, statementJson } of policies) {
      let depth = 0;
      for (const ch of statementJson) {
        if (ch === '(') depth += 1;
        if (ch === ')') depth -= 1;
        expect(depth).toBeGreaterThanOrEqual(0);
      }
      expect(depth).toBe(0);
      expect(name).toMatch(/^name\//);
    }
  });
});

describe('BillingBridgeStack — env split (8.2, TM-IS-04)', () => {
  test('the API Lambda receives the documented configuration env vars', () => {
    const env = envOfHandler('billing_bridge.router.handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE web client id + the submitter client id.
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain(M2M_CLIENT_ID);
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_HUB_URL).toBe(HUB_API_URL);
    expect(env.GALAXY_PRODUCT_CATALOG_URL).toBe(PRODUCT_CATALOG_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe(M2M_CLIENT_ID);
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    // TM-IS-04: the RECEIVER callback secret ARN is on the API function ONLY.
    expect(env.GALAXY_CALLBACK_HMAC_SECRET_ARN).toBeDefined();
    // The client SECRET is never an env var.
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    // The retry-policy vars (design §3.3) + the billability/cache vars.
    expect(env.GALAXY_BILLING_MAX_ATTEMPTS).toBe('5');
    expect(env.GALAXY_BILLING_BACKOFF_INITIAL).toBe('PT2S');
    expect(env.GALAXY_BILLING_BACKOFF_COEFFICIENT).toBe('2.0');
    expect(env.GALAXY_BILLING_BACKOFF_MAX).toBe('PT5M');
    expect(env.GALAXY_BILLING_CONFIRMATION_TIMEOUT).toBe('PT2M');
    expect(env.GALAXY_BILLING_DISPATCH_GRACE).toBe('PT30S');
    expect(env.GALAXY_BILLABLE_CHARACTERISTIC).toBe('billable');
    expect(env.GALAXY_BILLING_SYSTEM_CACHE_SECONDS).toBe('30');
  });

  test('the consumer RETAINS the M2M/token/hub/catalog vars and DROPS the JWT/Cedar/idempotency vars AND the callback-secret var', () => {
    const env = envOfHandler('billing_bridge.consumer.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // RETAINED: the shared accept module's dispatch + post-commit publish need
    // the M2M identity on the queue path too.
    expect(env.GALAXY_M2M_CLIENT_ID).toBe(M2M_CLIENT_ID);
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_HUB_URL).toBe(HUB_API_URL);
    expect(env.GALAXY_PRODUCT_CATALOG_URL).toBe(PRODUCT_CATALOG_URL);
    // The retry vars are retained (the shared accept module dispatches on the
    // queue path too).
    expect(env.GALAXY_BILLING_MAX_ATTEMPTS).toBe('5');
    // DROPPED: the queue path has no JWT/Cedar/idempotency step.
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    // TM-IS-04: the consumer never verifies a callback — no receiver-secret var.
    expect(env.GALAXY_CALLBACK_HMAC_SECRET_ARN).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the sweeper DROPS the callback-secret var and the JWT/Cedar/idempotency vars', () => {
    const env = envOfHandler('billing_bridge.sweeper.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_M2M_CLIENT_ID).toBe(M2M_CLIENT_ID);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_HUB_URL).toBe(HUB_API_URL);
    expect(env.GALAXY_PRODUCT_CATALOG_URL).toBe(PRODUCT_CATALOG_URL);
    expect(env.GALAXY_BILLING_MAX_ATTEMPTS).toBe('5');
    // TM-IS-04: the sweeper never verifies a callback — no receiver-secret var.
    expect(env.GALAXY_CALLBACK_HMAC_SECRET_ARN).toBeUndefined();
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the migration Lambda connects as the admin DSQL role', () => {
    expect(
      envOfHandler('galaxy_billing_bridge_migrations.handler.lambda_handler').GALAXY_DSQL_USER,
    ).toBe('admin');
  });

  test('the hub_caller seed CR carries the billing-bridge caller config', () => {
    const env = envOfHandler('galaxy_integration_hub_seed.handler.lambda_handler');
    expect(env.GALAXY_HUB_CALLER_COMPONENT).toBe('billing-bridge');
    expect(env.GALAXY_HUB_CALLER_MODE).toBe('http');
    expect(env.GALAXY_HUB_CALLER_CLIENT_ID).toBe(M2M_CLIENT_ID);
    // The callback URL is `${apiEndpoint}/callbacks/billing-bridge` — the
    // endpoint is a CFN token, so assert on the template JSON.
    expect(JSON.stringify(env.GALAXY_HUB_CALLER_CALLBACK_URL)).toContain('/callbacks/billing-bridge');
    expect(env.GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN).toBeDefined();
  });
});

describe('BillingBridgeStack — IAM grants (8.2, design §10, m-0015 lesson)', () => {
  test('the API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const policies = rolePoliciesJson('BillingBridgeApiFunctionExecutionRole');
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:ConditionCheckItem',
      'dynamodb:DeleteItem',
    ]) {
      expect(policies).toContain(verb);
    }
    expect(policies).toContain('arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-idempotency');
  });

  test('the API role grants IsAuthorized on the policy store ARN (never a hand-built string)', () => {
    const policies = rolePoliciesJson('BillingBridgeApiFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('TM-IS-01/04: ONLY the API role reads the receiver callback secret', () => {
    const api = rolePoliciesJson('BillingBridgeApiFunctionExecutionRole');
    expect(api).toContain('secretsmanager:GetSecretValue');
    expect(api).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/billing-bridge/callback-hmac',
    );
    expect(api).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/billing-bridge/m2m-client-secret',
    );
    // The consumer and sweeper roles read the M2M secret but NOT the receiver
    // secret (TM-IS-04 — they never verify a callback).
    const consumer = rolePoliciesJson('BillingBridgeConsumerFunctionExecutionRole');
    const sweeper = rolePoliciesJson('BillingBridgeSweeperFunctionExecutionRole');
    for (const policies of [consumer, sweeper]) {
      expect(policies).toContain('secretsmanager:GetSecretValue');
      expect(policies).toContain(
        'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/billing-bridge/m2m-client-secret',
      );
      expect(policies).not.toContain('callback-hmac');
    }
    // Exactly THREE roles carry a GetSecretValue grant (API + consumer +
    // sweeper); the migration + seed roles carry none (asserted below).
    const secretPolicies = Object.entries(synthBillingBridge().findResources('AWS::IAM::Policy'))
      .filter(([, p]) =>
        JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
          'secretsmanager:GetSecretValue',
        ),
      );
    expect(secretPolicies).toHaveLength(3);
  });

  test('the API role grants DSQL connect and NO SQS (design §10)', () => {
    const policies = rolePoliciesJson('BillingBridgeApiFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).not.toContain('sqs:');
  });

  test('the consumer role grants SQS consume on queue + DLQ, DSQL and the scoped M2M secret — no VP, no DynamoDB, no callback secret', () => {
    const policies = rolePoliciesJson('BillingBridgeConsumerFunctionExecutionRole');
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('callback-hmac');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the sweeper role grants DSQL + the scoped M2M secret ONLY — no SQS, no VP, no DynamoDB', () => {
    const policies = rolePoliciesJson('BillingBridgeSweeperFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/billing-bridge/m2m-client-secret',
    );
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('callback-hmac');
  });

  test('the migration role grants DSQL connect ONLY (design §10)', () => {
    const policies = rolePoliciesJson('MigrationFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('verifiedpermissions:');
  });

  test('the hub_caller seed role grants DSQL connect ONLY (design §10)', () => {
    const policies = rolePoliciesJson('HubCallerSeedFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('verifiedpermissions:');
  });

  test('NO events:PutEvents grant anywhere — publication goes through the hub boundary (ADR-0001)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('events:PutEvents');
    }
  });
});

describe('BillingBridgeStack — intake queue + DLQ + ESM (8.2, §6)', () => {
  test('the intake queue and DLQ exist with maxReceiveCount 5', () => {
    const queues = synthBillingBridge().findResources('AWS::SQS::Queue');
    const intake = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-billing-bridge-intake',
    );
    expect(intake).toBeDefined();
    const redrive = (intake!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-billing-bridge-intake-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('the intake queue enforces SSL-only (AwsSolutions-SQS4 remediated)', () => {
    const queuePolicies = synthBillingBridge().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('the ESM consumes the intake queue with batch 10 and ReportBatchItemFailures', () => {
    const esms = synthBillingBridge().findResources('AWS::Lambda::EventSourceMapping');
    const esm = Object.values(esms)[0].Properties as {
      EventSourceArn?: unknown;
      BatchSize?: number;
      FunctionResponseTypes?: string[];
    };
    expect(esm.BatchSize).toBe(10);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
    expect(JSON.stringify(esm.EventSourceArn)).toContain('Fn::GetAtt');
  });

  test('the submitter role is granted sqs:SendMessage on the intake queue ONLY (m-0329)', () => {
    // The submitter role is created by this stack; the grant attaches an IAM
    // policy scoped to the intake queue's ARN (via Fn::GetAtt) — never a
    // wildcard.
    const queues = synthBillingBridge().findResources('AWS::SQS::Queue');
    const [queueId] = Object.entries(queues).find(
      ([, q]) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-billing-bridge-intake',
    )!;

    const policies = synthBillingBridge().findResources('AWS::IAM::Policy');
    const grant = Object.values(policies).find((p) => {
      const doc = JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument);
      return doc.includes('sqs:SendMessage');
    });
    expect(grant).toBeDefined();

    const doc = JSON.stringify((grant!.Properties as { PolicyDocument?: unknown }).PolicyDocument);
    // The grant targets the intake queue's ARN (Fn::GetAtt to the queue), not a
    // wildcard.
    expect(doc).toContain(`"${queueId}"`);
    expect(doc).toContain('Fn::GetAtt');
    expect(doc).not.toContain('"*"');

    // The grant is attached to the submitter role (created by this stack).
    const roles = synthBillingBridge().findResources('AWS::IAM::Role');
    const submitter = Object.values(roles).find((r) =>
      JSON.stringify((r.Properties as { RoleName?: unknown }).RoleName ?? '').includes(
        'galaxy-dev-billing-bridge-submitter',
      ),
    );
    expect(submitter).toBeDefined();
  });
});

describe('BillingBridgeStack — sweeper schedule + custom resources (8.2, §5.3/§10)', () => {
  test('the sweeper is scheduled at rate(1 minute) targeting the sweeper Lambda', () => {
    const schedules = synthBillingBridge().findResources('AWS::Scheduler::Schedule');
    const schedule = Object.values(schedules)[0].Properties as {
      ScheduleExpression?: string;
      Target?: { Arn?: unknown };
    };
    expect(schedule.ScheduleExpression).toBe('rate(1 minute)');
    // The target is the sweeper function ARN directly (no alias — plain Lambda
    // per D6; m-0330).
    expect(JSON.stringify(schedule.Target?.Arn)).toContain('BillingBridgeSweeperFunction');
  });

  test('the migration custom resource exists (Custom::GalaxyBillingBridgeMigrations)', () => {
    synthBillingBridge().hasResourceProperties('Custom::GalaxyBillingBridgeMigrations', {});
  });

  test('the hub_caller seed custom resource exists (Custom::GalaxyBillingBridgeHubCallerSeed)', () => {
    synthBillingBridge().hasResourceProperties('Custom::GalaxyBillingBridgeHubCallerSeed', {});
  });
});

describe('BillingBridgeStack — outputs (8.2, design §10)', () => {
  test('the five documented outputs exist', () => {
    const outputs = synthBillingBridge().toJSON().Outputs as Record<string, unknown>;
    for (const name of [
      'ApiEndpoint',
      'IntakeQueueUrl',
      'IntakeQueueArn',
      'SubmitterRoleArn',
      'ApiFunctionRoleArn',
    ]) {
      expect(outputs).toHaveProperty(name);
    }
  });

  test('the stack exposes the API endpoint + receiver-secret ARN as properties', () => {
    expect(cachedStack!.apiEndpoint).not.toBe('');
    expect(cachedStack!.callbackHmacSecretArn).not.toBe('');
  });
});