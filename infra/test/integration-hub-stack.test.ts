import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { IntegrationHubStack } from '../lib/integration-hub-stack';

/**
 * Integration-hub stack tests (add-integration-hub task 7.2; design › §8).
 * The stack is instantiated with the Foundation + Identity + ComponentIdentities
 * outputs it consumes, then asserted via Template.fromStack. Synth stages the
 * Lambda assets (uv local bundling), so the template is synthesized once in
 * `beforeAll` and reused.
 *
 * Coverage (task 7.2's verify clause):
 *  - the F-07 throttling (stage default 100/200 + the four per-route limits);
 *  - the deliberately unset authorizer seam (handler-side auth, D11);
 *  - the router env (§8.4) incl. GALAXY_HUB_AUDIENCE_CLIENT_IDS, the mapping
 *    timeout and the correlation TTL;
 *  - the least-privilege IAM grant lists per function (design › §8.2): router
 *    (DSQL, IsAuthorized, hub tables, five idempotency verbs, S3, scoped
 *    GetSecretValue + the galaxy-* queue grants incl. the receiver-secret
 *    ARNs), health sweeper (DSQL + registry secret only), delivery sweeper
 *    (correlation table + DSQL + receiver secrets only), migration + seed
 *    (DSQL only);
 *  - the `hub_caller` seed custom resource (D16): its env (the inventory-sync
 *    caller config), its dependency on the migrations CR and its DSQL-only
 *    grant;
 *  - the two hub tables (correlation TTL `ttl`), the OpenAPI bucket, the two
 *    1-minute Scheduler rules, the migrations custom resource and the outputs.
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const RECEIVER_SECRET_ARN =
  'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-sync/callback-hmac-abc123';

function synthIntegrationHub(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-integration-hub-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new IntegrationHubStack(app, 'Galaxy-dev-IntegrationHub', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    // The caller M2M client id (ComponentIdentities; a deploy-time token in
    // production, a literal here for the template test).
    hubAudienceClientIds: 'inventory-sync-m2m-id-1234',
    // The registered receiver-secret ARN (D12; a literal here for the test).
    receiverSecretArns: [RECEIVER_SECRET_ARN],
    // The `hub_caller` seed config (D16): the inventory-sync caller — its M2M
    // client id, its receiver callback URL (InventorySync API endpoint + the
    // callbacks/inventory-sync route) and its receiver-secret ARN.
    hubCallerClientId: 'inventory-sync-m2m-id-1234',
    hubCallerCallbackUrl:
      'https://abc123.execute-api.us-east-2.amazonaws.com' +
      '/tmf-api/inventorySyncManagement/v5/callbacks/inventory-sync',
    hubCallerReceiverSecretArn: RECEIVER_SECRET_ARN,
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The five Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthIntegrationHub();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthIntegrationHub().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthIntegrationHub().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthIntegrationHub().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** The logical ID of the DynamoDB table with the given name (the in-stack
 * resources render as `Fn::GetAtt`, so grants reference the logical ID). */
function logicalIdOfTable(tableName: string): string {
  const tables = synthIntegrationHub().findResources('AWS::DynamoDB::Table');
  const [id] = Object.entries(tables).find(
    ([, t]) => (t.Properties as { TableName?: string }).TableName === tableName,
  )!;
  expect(id).toBeDefined();
  return id;
}

/** The logical ID of the S3 bucket with the given name. */
function logicalIdOfBucket(bucketName: string): string {
  const buckets = synthIntegrationHub().findResources('AWS::S3::Bucket');
  const [id] = Object.entries(buckets).find(
    ([, b]) => (b.Properties as { BucketName?: string }).BucketName === bucketName,
  )!;
  expect(id).toBeDefined();
  return id;
}

describe('IntegrationHubStack — HTTP API + F-07 throttling (7.2, design §8.5)', () => {
  test('stage default throttle is 100 rps / 200 burst', () => {
    synthIntegrationHub().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 200,
      },
    });
  });

  test('the four per-route throttles are set (F-07)', () => {
    synthIntegrationHub().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      RouteSettings: {
        'POST /callbacks/{systemId}': { ThrottlingRateLimit: 20, ThrottlingBurstLimit: 40 },
        'POST /invoke': { ThrottlingRateLimit: 50, ThrottlingBurstLimit: 100 },
        'POST /poll': { ThrottlingRateLimit: 50, ThrottlingBurstLimit: 100 },
        'ANY /tmf-api/integrationHubManagement/v5/{proxy+}': {
          ThrottlingRateLimit: 50,
          ThrottlingBurstLimit: 100,
        },
      },
    });
  });

  test('the authorizer seam is unset (handler-side auth, D11)', () => {
    expect(synthIntegrationHub().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the four surfaces are wired to the router Lambda', () => {
    const routes = synthIntegrationHub().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('POST /invoke');
    expect(keys).toContain('POST /poll');
    expect(keys).toContain('POST /callbacks/{systemId}');
    expect(keys).toContain('ANY /tmf-api/integrationHubManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthIntegrationHub().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('IntegrationHubStack — router configuration (7.2, design §8.4)', () => {
  test('the router receives the documented configuration env vars', () => {
    const env = envOfHandler('integration_hub.router.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE web client + the caller M2M client id (design › D11).
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('inventory-sync-m2m-id-1234');
    // The seam's M2M audience gate (§8.4).
    expect(env.GALAXY_HUB_AUDIENCE_CLIENT_IDS).toBe('inventory-sync-m2m-id-1234');
    expect(env.GALAXY_HUB_CORRELATION_TABLE).toBe('galaxy-hub-callback-correlation');
    expect(env.GALAXY_HUB_RATE_LIMIT_TABLE).toBe('galaxy-hub-rate-limit');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_OPENAPI_BUCKET).toBe('galaxy-dev-integration-hub-openapi');
    expect(env.GALAXY_MAPPING_TIMEOUT_MS).toBe('2000');
    expect(env.GALAXY_CORRELATION_TTL_DAYS).toBe('7');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the delivery sweeper receives the backoff bounds (§4.4)', () => {
    const env = envOfHandler('integration_hub.delivery.handler');
    expect(env.GALAXY_HUB_CORRELATION_TABLE).toBe('galaxy-hub-callback-correlation');
    expect(env.GALAXY_DELIVERY_BACKOFF_INITIAL_S).toBe('60');
    expect(env.GALAXY_DELIVERY_BACKOFF_MAX_S).toBe('1800');
    expect(env.GALAXY_DELIVERY_MAX_ATTEMPTS).toBe('10');
  });

  test('the delivery sweeper receives the DSQL connection env (§8.4; m-0343 item 1)', () => {
    // The http-mode retry resolves the caller's `hub_caller` row via the
    // default DSQL provider (design › §4.4), which requires these three vars
    // (galaxy_common db.py raises without GALAXY_DSQL_HOST).
    const env = envOfHandler('integration_hub.delivery.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
  });
});

describe('IntegrationHubStack — IAM grants (7.2, design §8.2)', () => {
  test('the router role grants DSQL, IsAuthorized, the hub tables and the five idempotency verbs', () => {
    const policies = rolePoliciesJson('RouterFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
    // The two hub tables (Get/Put/Update/Scan/Query), referenced via
    // Fn::GetAtt (they are created in this stack).
    expect(policies).toContain(logicalIdOfTable('galaxy-hub-callback-correlation'));
    expect(policies).toContain(logicalIdOfTable('galaxy-hub-rate-limit'));
    expect(policies).toContain('dynamodb:Scan');
    expect(policies).toContain('dynamodb:Query');
    // The shared idempotency table: ALL FIVE verbs (m-0015 lesson).
    expect(policies).toContain('arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-idempotency');
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:ConditionCheckItem',
      'dynamodb:DeleteItem',
    ]) {
      expect(policies).toContain(verb);
    }
  });

  test('the router role grants S3 Put/Get on the bucket and the scoped GetSecretValue', () => {
    const policies = rolePoliciesJson('RouterFunctionExecutionRole');
    expect(policies).toContain('s3:PutObject');
    expect(policies).toContain('s3:GetObject');
    // The bucket is referenced via Fn::GetAtt (created in this stack).
    expect(policies).toContain(logicalIdOfBucket('galaxy-dev-integration-hub-openapi'));
    // Registry namespace (wildcard confined to the galaxy path).
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/',
    );
    // The explicitly registered receiver-secret ARN (D12).
    expect(policies).toContain(RECEIVER_SECRET_ARN);
  });

  test('the router role grants the F-02-scoped galaxy-* queue destinations', () => {
    const policies = rolePoliciesJson('RouterFunctionExecutionRole');
    expect(policies).toContain('sqs:SendMessage');
    expect(policies).toContain('arn:aws:sqs:us-east-2:123456789012:galaxy-*');
    expect(policies).toContain('events:PutEvents');
    expect(policies).toContain('arn:aws:events:us-east-2:123456789012:event-bus/galaxy-*');
  });

  test('the health-sweeper role grants DSQL + the registry secret ONLY', () => {
    const policies = rolePoliciesJson('HealthSweeperFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain('galaxy/dev/integration-hub/registry/');
    // No VP, no DynamoDB, no queue grants, no receiver secrets.
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('events:PutEvents');
    expect(policies).not.toContain(RECEIVER_SECRET_ARN);
  });

  test('the delivery-sweeper role grants the correlation table + DSQL + receiver secrets ONLY', () => {
    const policies = rolePoliciesJson('DeliverySweeperFunctionExecutionRole');
    expect(policies).toContain('dynamodb:Scan');
    expect(policies).toContain('dynamodb:UpdateItem');
    expect(policies).toContain(logicalIdOfTable('galaxy-hub-callback-correlation'));
    // DSQL to resolve the caller's hub_caller row (design §4.4; §8.2 gap flagged).
    expect(policies).toContain('dsql:DbConnect');
    // Receiver secrets only — no registry namespace, no rate-limit table.
    expect(policies).toContain(RECEIVER_SECRET_ARN);
    expect(policies).not.toContain('galaxy/dev/integration-hub/registry/');
    expect(policies).not.toContain(logicalIdOfTable('galaxy-hub-rate-limit'));
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the migration role grants DSQL connect ONLY', () => {
    const policies = rolePoliciesJson('MigrationFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('verifiedpermissions:');
  });
});

describe('IntegrationHubStack — hub_caller seed (7.2 remainder, D16)', () => {
  test('the seed custom resource is created (Custom::GalaxyIntegrationHubCallerSeed)', () => {
    synthIntegrationHub().hasResourceProperties('Custom::GalaxyIntegrationHubCallerSeed', {});
  });

  test('the seed Lambda receives the inventory-sync caller config', () => {
    const env = envOfHandler('galaxy_integration_hub_seed.handler.lambda_handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_HUB_CALLER_COMPONENT).toBe('inventory-sync');
    expect(env.GALAXY_HUB_CALLER_CLIENT_ID).toBe('inventory-sync-m2m-id-1234');
    expect(env.GALAXY_HUB_CALLER_MODE).toBe('http');
    expect(env.GALAXY_HUB_CALLER_CALLBACK_URL).toBe(
      'https://abc123.execute-api.us-east-2.amazonaws.com' +
        '/tmf-api/inventorySyncManagement/v5/callbacks/inventory-sync',
    );
    expect(env.GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN).toBe(RECEIVER_SECRET_ARN);
  });

  test('the seed depends on the migrations custom resource (table exists first)', () => {
    const template = synthIntegrationHub().toJSON();
    const resources = template.Resources as Record<
      string,
      { Type?: string; DependsOn?: string | string[] }
    >;
    const seed = Object.values(resources).find(
      (r) => r.Type === 'Custom::GalaxyIntegrationHubCallerSeed',
    );
    expect(seed).toBeDefined();
    const migrations = Object.values(resources).find(
      (r) => r.Type === 'Custom::GalaxyIntegrationHubMigrations',
    );
    expect(migrations).toBeDefined();
    const dependsOn = Array.isArray(seed!.DependsOn) ? seed!.DependsOn : [seed!.DependsOn];
    const migrationLogicalIds = Object.entries(resources)
      .filter(([, r]) => r.Type === 'Custom::GalaxyIntegrationHubMigrations')
      .map(([id]) => id);
    expect(dependsOn).toEqual(expect.arrayContaining(migrationLogicalIds));
  });

  test('the seed role grants DSQL connect ONLY (no secrets, no DynamoDB, no queues)', () => {
    const policies = rolePoliciesJson('HubCallerSeedFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    // The receiver-secret ARN is a REFERENCE (the hub reads the secret at run
    // time); the seed itself never touches Secrets Manager.
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('events:PutEvents');
    expect(policies).not.toContain('verifiedpermissions:');
  });
});

describe('IntegrationHubStack — data plane (7.2, design §2.2/§2.3)', () => {
  test('the correlation table has pk `pk` and TTL attribute `ttl`', () => {
    synthIntegrationHub().hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: 'galaxy-hub-callback-correlation',
      KeySchema: [{ AttributeName: 'pk', KeyType: 'HASH' }],
      TimeToLiveSpecification: { AttributeName: 'ttl', Enabled: true },
      BillingMode: 'PAY_PER_REQUEST',
    });
  });

  test('the rate-limit table has pk `pk` and no TTL', () => {
    const tables = synthIntegrationHub().findResources('AWS::DynamoDB::Table');
    const rateLimit = Object.values(tables).find(
      (t) => (t.Properties as { TableName?: string }).TableName === 'galaxy-hub-rate-limit',
    );
    expect(rateLimit).toBeDefined();
    expect((rateLimit!.Properties as { TimeToLiveSpecification?: unknown }).TimeToLiveSpecification).toBeUndefined();
  });

  test('the OpenAPI bucket is encrypted with public access blocked', () => {
    synthIntegrationHub().hasResourceProperties('AWS::S3::Bucket', {
      BucketName: 'galaxy-dev-integration-hub-openapi',
      BucketEncryption: {
        ServerSideEncryptionConfiguration: [
          { ServerSideEncryptionByDefault: { SSEAlgorithm: 'AES256' } },
        ],
      },
      PublicAccessBlockConfiguration: {
        BlockPublicAcls: true,
        BlockPublicPolicy: true,
        IgnorePublicAcls: true,
        RestrictPublicBuckets: true,
      },
    });
  });
});

describe('IntegrationHubStack — schedulers, custom resource and outputs (7.2)', () => {
  test('two 1-minute Scheduler rules exist (health + delivery sweepers)', () => {
    const schedules = synthIntegrationHub().findResources('AWS::Scheduler::Schedule');
    expect(Object.keys(schedules)).toHaveLength(2);
    for (const schedule of Object.values(schedules)) {
      expect((schedule.Properties as { ScheduleExpression?: string }).ScheduleExpression).toBe(
        'rate(1 minute)',
      );
    }
  });

  test('the migrations custom resource is created (Custom::GalaxyIntegrationHubMigrations)', () => {
    synthIntegrationHub().hasResourceProperties('Custom::GalaxyIntegrationHubMigrations', {});
  });

  test('the outputs are ApiUrl and OpenApiBucketName', () => {
    const template = synthIntegrationHub().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toContain('ApiUrl');
    expect(keys).toContain('OpenApiBucketName');
  });
});