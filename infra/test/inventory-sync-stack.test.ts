import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { InventorySyncStack } from '../lib/inventory-sync-stack';

/**
 * Inventory-sync stack tests (add-inventory-sync task 8.2; design › §10).
 * The stack is instantiated with the Foundation + Identity + ComponentIdentities
 * + EventHub outputs it consumes, then asserted via Template.fromStack. Synth
 * stages the Lambda assets (uv local bundling), so the template is synthesized
 * once in `beforeAll` and reused.
 *
 * Coverage (task 8.2's verify clause):
 *  - the three Cedar policies — `inventorySubmitUpdate` (order-operations + the
 *    submitter client), `inventoryManageAssignment` (admin/order-operations
 *    ONLY — system clients excluded), `inventorySyncPublishBinding` (publisher
 *    pinned to sourceComponent "inventory-sync");
 *  - the consumer/sweeper env + grant split (TM-IS-04): both drop
 *    GALAXY_CALLBACK_HMAC_SECRET_ARN and the callback-hmac secret scope; only
 *    the API function carries them;
 *  - the TM-IS-01 receiver-secret split: the CallbackHmacSecret is read ONLY by
 *    the API function's role;
 *  - the scoped cross-stack SQS grant (AR-1 — SendMessage only from the
 *    dedicated submitter role, never a wildcard);
 *  - the least-privilege IAM grant lists per function (design › §10);
 *  - the queue + DLQ (maxReceiveCount 5), the ESM (batch 10,
 *    ReportBatchItemFailures), the Scheduler rule, the migration custom
 *    resource and the outputs.
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;
let cachedStack: InventorySyncStack | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
// D16 seam flip (task 10.3): the IntegrationHub ApiUrl output literal.
const HUB_API_URL = 'https://integration-hub-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';

function synthInventorySync(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-inventory-sync-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new InventorySyncStack(app, 'Galaxy-dev-InventorySync', {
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
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    // ADR-0004: the dedicated M2M client id is CONSUMED from ComponentIdentities
    // (a deploy-time token in production; a literal here for the template test).
    m2mClientId: 'inventory-sync-m2m-id-1234',
    // The submitter client id — the same ComponentIdentities entry for this
    // change (board m-0329).
    submitterClientId: 'inventory-sync-m2m-id-1234',
    // D16 seam flip (add-integration-hub task 10.3): the IntegrationHub
    // stack's ApiUrl output — GALAXY_HUB_URL for the http seam.
    hubApiUrl: HUB_API_URL,
  });
  cachedStack = stack;
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The four Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthInventorySync();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthInventorySync().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthInventorySync().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthInventorySync().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthInventorySync().findResources('AWS::VerifiedPermissions::Policy');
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
  const policies = synthInventorySync().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

describe('InventorySyncStack — HTTP API (8.2, D1/T-22)', () => {
  test('stage throttle is set explicitly: rateLimit 100, burstLimit 50', () => {
    synthInventorySync().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthInventorySync().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /tmf-api/inventorySyncManagement/v5/{proxy+}', () => {
    const routes = synthInventorySync().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /tmf-api/inventorySyncManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthInventorySync().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('InventorySyncStack — Cedar policies (8.2, design §5)', () => {
  test('inventorySubmitUpdate grants the order-operations role AND the submitter client', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/inventorySubmitUpdate');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('submitInventoryUpdate');
    expect(policy!.statementJson).toContain('order-operations');
    // The consumed ComponentIdentities client id (a deploy-time token; a literal
    // in this template test).
    expect(policy!.statementJson).toContain('inventory-sync-m2m-id-1234');
    // Cross-kind confusion is default-denied: no blanket `principal is Client`.
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('inventoryManageAssignment is admin/order-operations ONLY (system clients excluded)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/inventoryManageAssignment');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageInventoryAssignment');
    expect(policy!.statementJson).toContain('admin');
    expect(policy!.statementJson).toContain('order-operations');
    // System clients are DELIBERATELY EXCLUDED (a machine never repoints a
    // source of truth): no Client principal, no client-id token.
    expect(policy!.statementJson).not.toContain('Client::');
    expect(policy!.statementJson).not.toContain('inventory-sync-m2m-id-1234');
  });

  test('inventorySyncPublishBinding pins the publisher to sourceComponent "inventory-sync"', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/inventorySyncPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"inventory-sync\\"');
    expect(policy!.statementJson).toContain('inventory-sync-m2m-id-1234');
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('all three policy names carry the name/ prefix (the delivered ICA fix)', () => {
    const names = cedarPolicies().map((p) => p.name);
    expect(names).toHaveLength(3);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });

  test('every Cedar statement has balanced parentheses (the deploy-validation guard)', () => {
    // The real Verified Permissions service rejects a malformed policy body at
    // deploy ("Failed to validate policy body"); cdk synth does NOT validate
    // Cedar. The first InventorySync deploy failed on an extra ')' in
    // inventorySubmitUpdate (2026-12-08). Guard the balance here so a syntax
    // slip is caught at test time, not at deploy.
    const policies = cedarPolicies();
    expect(policies).toHaveLength(3);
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

describe('InventorySyncStack — env split (8.2, TM-IS-04)', () => {
  test('the API Lambda receives the documented configuration env vars', () => {
    const env = envOfHandler('inventory_sync.router.handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE web client id + the submitter client id.
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('inventory-sync-m2m-id-1234');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('inventory-sync-m2m-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    // D16 seam flip (task 10.3): the http seam at the fixed hub URL.
    expect(env.GALAXY_HUB_SEAM).toBe('http');
    expect(env.GALAXY_HUB_URL).toBe(HUB_API_URL);
    // TM-IS-04: the RECEIVER callback secret ARN is on the API function ONLY.
    expect(env.GALAXY_CALLBACK_HMAC_SECRET_ARN).toBeDefined();
    // The client SECRET is never an env var.
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    // The retry-policy vars (design §3.3).
    expect(env.GALAXY_INVENTORY_MAX_ATTEMPTS).toBe('3');
  });

  test('the consumer RETAINS the M2M/token/hub vars and DROPS the JWT/Cedar/idempotency vars', () => {
    const env = envOfHandler('inventory_sync.consumer.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // RETAINED: the shared accept module's dispatch + post-commit publish need
    // the M2M identity on the queue path too.
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('inventory-sync-m2m-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    // D16 seam flip (task 10.3): the http seam is retained on the queue path.
    expect(env.GALAXY_HUB_SEAM).toBe('http');
    expect(env.GALAXY_HUB_URL).toBe(HUB_API_URL);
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
    const env = envOfHandler('inventory_sync.sweeper.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('inventory-sync-m2m-id-1234');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    // D16 seam flip (task 10.3): the http seam is retained (the sweeper's
    // polling fallback posts to {GALAXY_HUB_URL}/poll).
    expect(env.GALAXY_HUB_SEAM).toBe('http');
    expect(env.GALAXY_HUB_URL).toBe(HUB_API_URL);
    // TM-IS-04: the sweeper never verifies a callback — no receiver-secret var.
    expect(env.GALAXY_CALLBACK_HMAC_SECRET_ARN).toBeUndefined();
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the migration Lambda connects as the admin DSQL role', () => {
    expect(
      envOfHandler('galaxy_inventory_sync_migrations.handler.lambda_handler').GALAXY_DSQL_USER,
    ).toBe('admin');
  });
});

describe('InventorySyncStack — IAM grants (8.2, design §10, m-0015 lesson)', () => {
  test('the API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const policies = rolePoliciesJson('InventorySyncApiFunctionExecutionRole');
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
    const policies = rolePoliciesJson('InventorySyncApiFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('TM-IS-01/04: ONLY the API role reads the receiver callback secret', () => {
    const api = rolePoliciesJson('InventorySyncApiFunctionExecutionRole');
    expect(api).toContain('secretsmanager:GetSecretValue');
    expect(api).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-sync/callback-hmac',
    );
    expect(api).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-sync/m2m-client-secret',
    );
    // The consumer and sweeper roles read the M2M secret but NOT the receiver
    // secret (TM-IS-04 — they never verify a callback).
    const consumer = rolePoliciesJson('InventorySyncConsumerFunctionExecutionRole');
    const sweeper = rolePoliciesJson('InventorySyncSweeperFunctionExecutionRole');
    for (const policies of [consumer, sweeper]) {
      expect(policies).toContain('secretsmanager:GetSecretValue');
      expect(policies).toContain(
        'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-sync/m2m-client-secret',
      );
      expect(policies).not.toContain('callback-hmac');
    }
    // Exactly THREE roles carry a GetSecretValue grant (API + consumer +
    // sweeper); the migration role carries none (asserted below).
    const secretPolicies = Object.entries(synthInventorySync().findResources('AWS::IAM::Policy'))
      .filter(([, p]) =>
        JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
          'secretsmanager:GetSecretValue',
        ),
      );
    expect(secretPolicies).toHaveLength(3);
  });

  test('the API role grants DSQL connect and NO SQS (design §10)', () => {
    const policies = rolePoliciesJson('InventorySyncApiFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).not.toContain('sqs:');
  });

  test('the consumer role grants SQS consume on queue + DLQ, DSQL and the scoped M2M secret — no VP, no DynamoDB, no callback secret', () => {
    const policies = rolePoliciesJson('InventorySyncConsumerFunctionExecutionRole');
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
    const policies = rolePoliciesJson('InventorySyncSweeperFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-sync/m2m-client-secret',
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

  test('NO events:PutEvents grant anywhere — publication goes through the hub boundary (ADR-0001)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('events:PutEvents');
    }
  });
});

describe('InventorySyncStack — intake queue + DLQ + ESM (8.2, §6)', () => {
  test('the intake queue and DLQ exist with maxReceiveCount 5', () => {
    const queues = synthInventorySync().findResources('AWS::SQS::Queue');
    const intake = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-inventory-sync-intake',
    );
    expect(intake).toBeDefined();
    const redrive = (intake!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-inventory-sync-intake-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('the intake queue enforces SSL-only (AwsSolutions-SQS4 remediated)', () => {
    const queuePolicies = synthInventorySync().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('the ESM consumes the intake queue with batch 10 and ReportBatchItemFailures', () => {
    const esms = synthInventorySync().findResources('AWS::Lambda::EventSourceMapping');
    const esm = Object.values(esms)[0].Properties as {
      EventSourceArn?: unknown;
      BatchSize?: number;
      FunctionResponseTypes?: string[];
    };
    expect(esm.BatchSize).toBe(10);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
    expect(JSON.stringify(esm.EventSourceArn)).toContain('Fn::GetAtt');
  });

  test('the submitter role is granted sqs:SendMessage on the intake queue ONLY (AR-1)', () => {
    // The submitter role is created by this stack; the grant attaches an IAM
    // policy scoped to the intake queue's ARN (via Fn::GetAtt) — never a
    // wildcard.
    const queues = synthInventorySync().findResources('AWS::SQS::Queue');
    const [queueId] = Object.entries(queues).find(
      ([, q]) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-dev-inventory-sync-intake',
    )!;

    const policies = synthInventorySync().findResources('AWS::IAM::Policy');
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
    const roles = synthInventorySync().findResources('AWS::IAM::Role');
    const submitter = Object.values(roles).find((r) =>
      JSON.stringify((r.Properties as { RoleName?: unknown }).RoleName ?? '').includes(
        'galaxy-dev-inventory-sync-submitter',
      ),
    );
    expect(submitter).toBeDefined();
  });
});

describe('InventorySyncStack — sweeper schedule + custom resources + outputs (8.2)', () => {
  test('the sweeper is scheduled at rate(1 minute)', () => {
    const schedules = synthInventorySync().findResources('AWS::Scheduler::Schedule');
    const rates = Object.values(schedules).map(
      (s) => (s.Properties as { ScheduleExpression?: string }).ScheduleExpression,
    );
    expect(rates).toContain('rate(1 minute)');
  });

  test('the migrations custom resource is created (Custom::GalaxyInventorySyncMigrations)', () => {
    synthInventorySync().hasResourceProperties('Custom::GalaxyInventorySyncMigrations', {});
  });

  test('the receiver callback secret is created with the documented name', () => {
    synthInventorySync().hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: 'galaxy/dev/inventory-sync/callback-hmac',
    });
  });

  test('the outputs are ApiEndpoint, IntakeQueueUrl, IntakeQueueArn and SubmitterRoleArn', () => {
    const template = synthInventorySync().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(4);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('IntakeQueueUrl');
    expect(keys).toContain('IntakeQueueArn');
    expect(keys).toContain('SubmitterRoleArn');
  });

  test('the stack exposes the hub_caller seed inputs (add-integration-hub D16)', () => {
    // The HubSeed stack's `hub_caller` seed consumes these (the caller
    // callback URL + receiver-secret ARN, design › §8.1/§8.2, D12; the seed
    // moved to the standalone HubSeed stack per the m-0745 arbitration).
    synthInventorySync(); // ensure the stack is synthesized
    expect(cachedStack).toBeDefined();
    expect(cachedStack!.callbackUrl).toBe(
      `${cachedStack!.apiEndpoint}/tmf-api/inventorySyncManagement/v5/callbacks/inventory-sync`,
    );
    // The exposed ARN is the RECEIVER secret's actual ARN (a deploy-time
    // token): the template proves it by wiring the API function's
    // GALAXY_CALLBACK_HMAC_SECRET_ARN to the callback-hmac secret resource
    // (the same `secretArn` expression the public property carries).
    expect(typeof cachedStack!.callbackHmacSecretArn).toBe('string');
    const secrets = synthInventorySync().findResources('AWS::SecretsManager::Secret');
    const secretEntry = Object.entries(secrets).find(
      ([, s]) =>
        (s.Properties as { Name?: unknown }).Name === 'galaxy/dev/inventory-sync/callback-hmac',
    );
    expect(secretEntry).toBeDefined();
    const [secretId] = secretEntry!;
    const functions = synthInventorySync().findResources('AWS::Lambda::Function');
    const apiFunction = Object.values(functions).find(
      (f) =>
        (f.Properties as { Environment?: { Variables?: Record<string, unknown> } })
          .Environment?.Variables?.GALAXY_CALLBACK_HMAC_SECRET_ARN !== undefined,
    );
    expect(apiFunction).toBeDefined();
    expect(
      (apiFunction!.Properties as { Environment?: { Variables?: Record<string, unknown> } })
        .Environment?.Variables?.GALAXY_CALLBACK_HMAC_SECRET_ARN,
    ).toEqual({ Ref: secretId });
  });
});
