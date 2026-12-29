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
 *    GetSecretValue + the galaxy-* queue grants incl. the deterministic
 *    receiver-secret namespace ARN), health sweeper (DSQL + registry secret
 *    only), delivery sweeper (correlation table + DSQL + receiver secrets
 *    only), migration (DSQL only);
 *  - the two hub tables (correlation TTL `ttl`), the OpenAPI bucket, the two
 *    1-minute Scheduler rules, the migrations custom resource and the outputs.
 *
 * The `hub_caller` seed (D16) lives in the standalone HubSeed stack since the
 * m-0745 arbitration (it moved out of this stack to break the CFN cycle task
 * 10.3's seam flip would create); its assertions live in
 * `hub-seed-stack.test.ts`. The ORCHESTRATION `hub_caller` durable-mode seed
 * (add-orchestration task 7.1) stays in THIS stack (no cycle: it references
 * only the ComponentIdentities client id + the deterministic plan-item ARN) —
 * asserted in the `orchestration additive entries` describe below.
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

/**
 * The deterministic receiver-secret grant pattern (board m-0749 RR-01 →
 * m-0751): the hub's GetSecretValue grant is an ARN string built from the
 * stack's account/region + the InventorySync secret-name constant — never a
 * cross-stack reference (Fn::ImportValue) to the InventorySync secret export,
 * which would close a cycle with task 10.3's flip edge.
 */
const RECEIVER_SECRET_ARN_PATTERN =
  'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-sync/callback-hmac-*';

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
    // add-appointment-flowback 8.1/8.3: the hub's publisher identity + the
    // event-hub publish URL + the token endpoint (literals for the test).
    integrationHubPublisherClientId: 'integration-hub-m2m-id-3456',
    hubPublishUrl: 'https://hub-api.example.com/tmf-api/event/v4/publish',
    authTokenEndpoint: 'https://users.example.com/oauth2/token',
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

  test('the five surfaces are wired to the router Lambda', () => {
    const routes = synthIntegrationHub().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('POST /invoke');
    expect(keys).toContain('POST /poll');
    expect(keys).toContain('POST /callbacks/{systemId}');
    // add-appointment-flowback 8.3: the inbound notification ingress.
    expect(keys).toContain('POST /notifications/{systemId}');
    expect(keys).toContain('ANY /tmf-api/integrationHubManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthIntegrationHub().findResources('AWS::Lambda::Url')).toEqual({});
  });

  test('the L1 stage depends on EVERY route (the F-07 deploy-order fix)', () => {
    // CreateStage validates its RouteSettings keys against the API's routes at
    // creation time; CFN creates the stage and the routes in parallel, so the
    // stage MUST depend on every CfnRoute or the first deploy races and fails
    // with "Unable to find Route by key POST /invoke" (observed 2026-12-08).
    const template = synthIntegrationHub();
    const routeIds = Object.keys(template.findResources('AWS::ApiGatewayV2::Route'));
    expect(routeIds.length).toBeGreaterThan(0);
    const stages = template.findResources('AWS::ApiGatewayV2::Stage');
    const [, stage] = Object.entries(stages)[0];
    const dependsOn = (stage as { DependsOn?: string[] }).DependsOn ?? [];
    for (const routeId of routeIds) {
      expect(dependsOn).toContain(routeId);
    }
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
    // The deterministic receiver-secret namespace ARN (D12; board m-0751 —
    // not a cross-stack reference).
    expect(policies).toContain(RECEIVER_SECRET_ARN_PATTERN);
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
    expect(policies).not.toContain(RECEIVER_SECRET_ARN_PATTERN);
  });

  test('the delivery-sweeper role grants the correlation table + DSQL + receiver secrets ONLY', () => {
    const policies = rolePoliciesJson('DeliverySweeperFunctionExecutionRole');
    expect(policies).toContain('dynamodb:Scan');
    expect(policies).toContain('dynamodb:UpdateItem');
    expect(policies).toContain(logicalIdOfTable('galaxy-hub-callback-correlation'));
    // DSQL to resolve the caller's hub_caller row (design §4.4; §8.2 gap flagged).
    expect(policies).toContain('dsql:DbConnect');
    // Receiver secrets only — no registry namespace, no rate-limit table.
    expect(policies).toContain(RECEIVER_SECRET_ARN_PATTERN);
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

describe('IntegrationHubStack — no InventorySync cross-stack edge (RR-01, m-0751)', () => {
  test('the template has NO Fn::ImportValue of any InventorySync export', () => {
    // The receiver-secret grants are deterministic ARN strings (board m-0751);
    // the only future edge between the two stacks is InventorySync →
    // IntegrationHub (task 10.3's GALAXY_HUB_URL from this stack's apiUrl
    // output). Any Fn::ImportValue of an InventorySync export here would
    // recreate the cycle CloudFormation would reject.
    const imports: string[] = [];
    const walk = (node: unknown): void => {
      if (Array.isArray(node)) {
        node.forEach(walk);
        return;
      }
      if (node !== null && typeof node === 'object') {
        for (const [key, value] of Object.entries(node as Record<string, unknown>)) {
          if (key === 'Fn::ImportValue') {
            imports.push(String(value));
          }
          walk(value);
        }
      }
    };
    walk(synthIntegrationHub().toJSON());
    expect(imports.filter((i) => i.includes('InventorySync'))).toEqual([]);
  });
});

describe('IntegrationHubStack — orchestration additive entries (add-orchestration 7.1, TM-ORCH-03)', () => {
  /**
   * A second synth WITH the orchestration caller configured (the cached
   * template above is the prop-absent path). The plan-item function ARN is
   * the DETERMINISTIC string built from the exported function-name constant
   * (board m-0751 precedent — a cross-stack token reference would close a CFN
   * cycle: Orchestration consumes this stack's API endpoint as its
   * GALAXY_HUB_URL).
   */
  const PLAN_ITEM_FUNCTION_ARN =
    'arn:aws:lambda:us-east-2:123456789012:function:galaxy-dev-orchestration-plan-item';
  let orchestrationTemplate: Template | undefined;

  function synthWithOrchestration(): Template {
    if (orchestrationTemplate) {
      return orchestrationTemplate;
    }
    const app = new cdk.App({
      outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-integration-hub-orch-test-')),
    });
    cdk.Tags.of(app).add('project', 'galaxy');
    cdk.Tags.of(app).add('env', 'dev');
    const stack = new IntegrationHubStack(app, 'Galaxy-dev-IntegrationHub-OrchTest', {
      env: { account: '123456789012', region: 'us-east-2' },
      dsqlClusterEndpoint: 'cluster-endpoint.example',
      dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
      idempotencyTableName: 'galaxy-idempotency',
      policyStoreId: 'policy-store-id-1234',
      policyStoreArn:
        'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
      userPoolId: 'user-pool-id-1234',
      webClientClientId: 'web-client-id-1234',
      hubAudienceClientIds: 'inventory-sync-m2m-id-1234,orchestration-m2m-id-5678',
      orchestrationM2mClientId: 'orchestration-m2m-id-5678',
      // add-appointment-flowback 8.1/8.3 (the publisher identity is required
      // on every synth — the notification ingress is delivered).
      integrationHubPublisherClientId: 'integration-hub-m2m-id-3456',
      hubPublishUrl: 'https://hub-api.example.com/tmf-api/event/v4/publish',
      authTokenEndpoint: 'https://users.example.com/oauth2/token',
    });
    orchestrationTemplate = Template.fromStack(stack);
    return orchestrationTemplate;
  }

  // The stack bundles five Python Lambdas (uv) + the seed asset; one-time synth.
  beforeAll(() => {
    synthWithOrchestration();
  }, 300_000);

  test('the hub_caller durable-mode seed row is created for orchestration', () => {
    synthWithOrchestration().hasResourceProperties('Custom::GalaxyOrchestrationHubCallerSeed', {});
    const seedFunctions = Object.entries(
      synthWithOrchestration().findResources('AWS::Lambda::Function'),
    ).filter(([, f]) =>
      ((f.Properties as { Handler?: string }).Handler ?? '').startsWith(
        'galaxy_integration_hub_seed.handler',
      ),
    );
    // The delivered seed asset is reused (env-driven UPSERT).
    expect(seedFunctions.length).toBeGreaterThanOrEqual(1);
    const env =
      (seedFunctions[0][1].Properties as {
        Environment?: { Variables?: Record<string, unknown> };
      }).Environment?.Variables ?? {};
    expect(env.GALAXY_HUB_CALLER_COMPONENT).toBe('orchestration');
    expect(env.GALAXY_HUB_CALLER_CLIENT_ID).toBe('orchestration-m2m-id-5678');
    expect(env.GALAXY_HUB_CALLER_MODE).toBe('durable');
    // The durable mode requires the plan-item function ARN (the delivered seed
    // asset validates it) — the deterministic ARN, never a cross-stack token.
    expect(env.GALAXY_HUB_CALLER_FUNCTION_ARN).toBe(PLAN_ITEM_FUNCTION_ARN);
    // No http-mode delivery fields (durable completion goes through
    // SendDurableExecutionCallback*, not a receiver URL/secret).
    expect(env.GALAXY_HUB_CALLER_CALLBACK_URL).toBeUndefined();
    expect(env.GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN).toBeUndefined();
  });

  test('the seed custom resource depends on the migrations CR (the hub_caller table)', () => {
    // CFN creates resources in parallel; the seed writes the `hub_caller` row
    // the migrations CR creates. The explicit addDependency renders as a
    // DependsOn on the seed CustomResource referencing the migrations CR's
    // logical ID.
    const template = synthWithOrchestration().toJSON();
    const resources = (template.Resources ?? {}) as Record<
      string,
      { Type?: string; DependsOn?: string[] }
    >;
    const [seedId] = Object.keys(resources).filter((id) =>
      resources[id].Type === 'Custom::GalaxyOrchestrationHubCallerSeed',
    );
    const [migrationId] = Object.keys(resources).filter((id) =>
      resources[id].Type === 'Custom::GalaxyIntegrationHubMigrations',
    );
    expect(seedId).toBeDefined();
    expect(migrationId).toBeDefined();
    expect(resources[seedId!].DependsOn ?? []).toContain(migrationId!);
  });

  test('TM-ORCH-03: the router role gains SendDurableExecutionCallback* on the plan-item ARN ONLY', () => {
    const policies = synthWithOrchestration().findResources('AWS::IAM::Policy');
    const routerPolicy = Object.entries(policies).find(([pid]) =>
      pid.includes('RouterFunctionExecutionRole'),
    );
    expect(routerPolicy).toBeDefined();
    const doc = JSON.stringify(
      (routerPolicy![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {},
    );
    expect(doc).toContain('lambda:SendDurableExecutionCallbackSuccess');
    expect(doc).toContain('lambda:SendDurableExecutionCallbackFailure');
    // Scoped to the plan-item function's durable-execution resources: the
    // version/path wildcard (`:<name>:*`) is REQUIRED — the callback targets
    // the version-qualified durable execution
    // (`function:<name>:<version>/durable-execution/<execution>/<callback>`),
    // and the version changes on every deploy (the `live` alias resolves to a
    // new version), so the bare ARN would not match (IAM exact-match →
    // AccessDeniedException). The wildcard is pinned to the plan-item
    // function's NAME — it cannot reach any other function.
    expect(doc).toContain(`${PLAN_ITEM_FUNCTION_ARN}:*`);
    // No broader wildcard (any function, any resource).
    expect(doc).not.toContain('function:*');
    // NO lambda:InvokeFunction anywhere in the router role (TM-ORCH-03: the
    // hub completes waits via callbacks; it never invokes the function).
    expect(doc).not.toContain('lambda:InvokeFunction');
  });

  test('the prop-absent path adds NEITHER the seed NOR the callback grant', () => {
    // The cached template (synthIntegrationHub) has no orchestrationM2mClientId.
    const seedResources = synthIntegrationHub().findResources('Custom::GalaxyOrchestrationHubCallerSeed');
    expect(seedResources).toEqual({});
    const policies = synthIntegrationHub().findResources('AWS::IAM::Policy');
    for (const policy of Object.values(policies)) {
      const doc = JSON.stringify(
        (policy.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {},
      );
      expect(doc).not.toContain('SendDurableExecutionCallback');
    }
  });

  // ---- add-capability-registry task 1.8: the additive named-Client Cedar
  // policy `name/orchestrationCapabilityResolution` (design › §10.2). Emitted
  // ONLY when props.orchestrationM2mClientId is set; the literal client id is
  // a stack prop (no cross-stack token, no CFN cycle — board m-1333).

  /** Cedar statements of every verifiedpermissions CfnPolicy, keyed by policy name. */
  function namedPolicyStatements(template: Template): Record<string, string> {
    const result: Record<string, string> = {};
    for (const policy of Object.values(
      template.findResources('AWS::VerifiedPermissions::Policy'),
    )) {
      const props = policy.Properties as {
        Name?: string;
        Definition?: { Static?: { Statement?: string } };
      };
      if (props.Name !== undefined) {
        result[props.Name] = props.Definition?.Static?.Statement ?? '';
      }
    }
    return result;
  }

  /** Resource-type counts across a template (the additive-only check). */
  function resourceTypeCounts(template: Template): Record<string, number> {
    const counts: Record<string, number> = {};
    const resources = (template.toJSON().Resources ?? {}) as Record<string, { Type?: string }>;
    for (const resource of Object.values(resources)) {
      const type = resource.Type ?? '';
      counts[type] = (counts[type] ?? 0) + 1;
    }
    return counts;
  }

  /** Every Fn::ImportValue target in a template (CFN cross-stack edges). */
  function importValues(template: Template): string[] {
    const imports: string[] = [];
    const walk = (node: unknown): void => {
      if (Array.isArray(node)) {
        node.forEach(walk);
        return;
      }
      if (node !== null && typeof node === 'object') {
        for (const [key, value] of Object.entries(node as Record<string, unknown>)) {
          if (key === 'Fn::ImportValue') {
            imports.push(String(value));
          }
          walk(value);
        }
      }
    };
    walk(template.toJSON());
    return imports;
  }

  test('task 1.8: the named-Client policy name/orchestrationCapabilityResolution pins orchestration M2M to resolveCapability', () => {
    const policies = synthWithOrchestration().findResources('AWS::VerifiedPermissions::Policy');
    const matches = Object.entries(policies).filter(
      ([, p]) =>
        (p.Properties as { Name?: string }).Name === 'name/orchestrationCapabilityResolution',
    );
    expect(matches).toHaveLength(1);
    const policy = matches[0][1];
    const props = policy.Properties as {
      PolicyStoreId?: string;
      Definition?: { Static?: { Statement?: string } };
    };
    // Additive policy in the EXISTING policy store (no new store).
    expect(props.PolicyStoreId).toBe('policy-store-id-1234');
    // Exact Cedar text (design › §10.2; task 1.8): a named-Client permit only.
    expect(props.Definition?.Static?.Statement).toBe(
      'permit(principal == Client::"orchestration-m2m-id-5678", ' +
        'action == GalaxyIdentity::Action::"resolveCapability", resource);',
    );
    // No blanket principal, no User permit, no other M2M client id.
    expect(props.Definition?.Static?.Statement).not.toContain('principal is Client');
    expect(props.Definition?.Static?.Statement).not.toContain('principal is User');
    expect(props.Definition?.Static?.Statement).not.toContain('inventory-sync-m2m-id-1234');
    expect(props.Definition?.Static?.Statement).not.toContain('integration-hub-m2m-id-3456');
    // The policy consumes the stack prop verbatim (a literal in this test), so
    // it adds no cross-stack token/import of its own — no CFN cycle edge
    // (board m-1333).
    expect(JSON.stringify(policy)).not.toContain('Fn::ImportValue');
  });

  test('task 1.8: the prop-absent synth emits NO orchestrationCapabilityResolution policy', () => {
    const statements = namedPolicyStatements(synthIntegrationHub());
    // Only the delivered publish binding exists when the prop is absent; no
    // policy mentions resolveCapability or the orchestration client id.
    expect(Object.keys(statements)).toEqual(['name/integrationHubPublishBinding']);
    for (const statement of Object.values(statements)) {
      expect(statement).not.toContain('resolveCapability');
      expect(statement).not.toContain('orchestration-m2m-id-5678');
    }
  });

  test('task 1.8: only that one named-Client policy is added — no other Client/User permit, IAM grant, secret or resource', () => {
    const absentStatements = namedPolicyStatements(synthIntegrationHub());
    const orchestrationStatements = namedPolicyStatements(synthWithOrchestration());
    expect(Object.keys(orchestrationStatements).sort()).toEqual([
      'name/integrationHubPublishBinding',
      'name/orchestrationCapabilityResolution',
    ]);
    // The delivered publish binding is unchanged.
    expect(orchestrationStatements['name/integrationHubPublishBinding']).toBe(
      absentStatements['name/integrationHubPublishBinding'],
    );
    // Exactly one statement names resolveCapability, and only the named-Client
    // policy does; no policy gains a blanket principal or User permit.
    for (const [name, statement] of Object.entries(orchestrationStatements)) {
      if (statement.includes('resolveCapability')) {
        expect(name).toBe('name/orchestrationCapabilityResolution');
      }
      expect(statement).not.toContain('principal is Client');
      expect(statement).not.toContain('principal is User');
    }
    // The resource-type delta is the delivered add-orchestration seed entries
    // (task 7.1: 2 IAM policies, 2 IAM roles, 2 Lambdas, 1 log group, 1 custom
    // resource) PLUS exactly the one new Verified Permissions policy — no new
    // IAM grant, secret, store or other resource from task 1.8.
    const absentCounts = resourceTypeCounts(synthIntegrationHub());
    const orchestrationCounts = resourceTypeCounts(synthWithOrchestration());
    const delta: Record<string, number> = {};
    for (const type of new Set([
      ...Object.keys(absentCounts),
      ...Object.keys(orchestrationCounts),
    ])) {
      const diff = (orchestrationCounts[type] ?? 0) - (absentCounts[type] ?? 0);
      if (diff !== 0) {
        delta[type] = diff;
      }
    }
    expect(delta).toEqual({
      'AWS::IAM::Policy': 2,
      'AWS::IAM::Role': 2,
      'AWS::Lambda::Function': 2,
      'AWS::Logs::LogGroup': 1,
      'Custom::GalaxyOrchestrationHubCallerSeed': 1,
      'AWS::VerifiedPermissions::Policy': 1,
    });
    expect(orchestrationCounts['AWS::SecretsManager::Secret'] ?? 0).toBe(
      absentCounts['AWS::SecretsManager::Secret'] ?? 0,
    );
    expect(orchestrationCounts['AWS::VerifiedPermissions::PolicyStore'] ?? 0).toBe(0);
    // No IAM grant is added: the verifiedpermissions grant set is unchanged
    // and no IAM policy document grants resolveCapability.
    const iamDocs = (template: Template): string[] =>
      Object.values(template.findResources('AWS::IAM::Policy')).map((policy) =>
        JSON.stringify((policy.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}),
      );
    const absentIamDocs = iamDocs(synthIntegrationHub());
    const orchestrationIamDocs = iamDocs(synthWithOrchestration());
    expect(
      orchestrationIamDocs.filter((d) => d.includes('verifiedpermissions:')).length,
    ).toBe(absentIamDocs.filter((d) => d.includes('verifiedpermissions:')).length);
    for (const doc of orchestrationIamDocs) {
      expect(doc).not.toContain('resolveCapability');
    }
    // No CFN cycle edge: no Fn::ImportValue of an Orchestration or
    // ComponentIdentities export is introduced.
    const imports = importValues(synthWithOrchestration());
    expect(imports.filter((i) => i.includes('ComponentIdentities') || i.includes('Orchestration'))).toEqual([]);
  });
});

describe('IntegrationHubStack — appointment-flowback additive entries (add-appointment-flowback 8.1/8.3)', () => {
  test('the router receives the event-producer identity env (design › Configuration)', () => {
    const env = envOfHandler('integration_hub.router.handler');
    // The HubPublisher's target (ADR-0001: the hub publish boundary is the
    // only write path to the bus) + the dedicated M2M identity.
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe('https://hub-api.example.com/tmf-api/event/v4/publish');
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('integration-hub-m2m-id-3456');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe('https://users.example.com/oauth2/token');
    expect(env.GALAXY_M2M_SECRET_NAME).toBe('galaxy/dev/integration-hub/m2m-client-secret');
  });

  test('the router role gains GetSecretValue scoped to the publisher-secret path ONLY', () => {
    const policies = rolePoliciesJson('RouterFunctionExecutionRole');
    // The publisher secret (the wildcard is confined to the
    // integration-hub publisher-secret path — the delivered
    // billing-bridge-scoping pattern).
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/m2m-client-secret*',
    );
    // The delivered scopes are unchanged (registry namespace + receiver
    // namespaces) — the new grant is ADDITIVE, nothing replaced.
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/',
    );
    expect(policies).toContain(RECEIVER_SECRET_ARN_PATTERN);
  });

  test('the additive Cedar policy name/integrationHubPublishBinding pins the hub publisher client', () => {
    // design › Security and IAM › item 2 (the billing-bridge precedent): the
    // hub can publish ONLY as its own source (TM-01 — the publish boundary's
    // caller↔component binding). Placed in THIS stack (it already depends on
    // ComponentIdentities — no cycle; the m-1333 lesson).
    const policies = synthIntegrationHub().findResources('AWS::VerifiedPermissions::Policy');
    const binding = Object.values(policies).find(
      (p) => (p.Properties as { Name?: string }).Name === 'name/integrationHubPublishBinding',
    );
    expect(binding).toBeDefined();
    // The statement is a plain string in the template (read it directly —
    // JSON.stringify would escape the inner quotes).
    const statement =
      (binding!.Properties as { Definition?: { Static?: { Statement?: string } } }).Definition
        ?.Static?.Statement ?? '';
    expect(statement).toContain('Client::"integration-hub-m2m-id-3456"');
    expect(statement).toContain('GalaxyIdentity::Action::"publishEvent"');
    expect(statement).toContain('context.sourceComponent == "integration-hub"');
    // No blanket Client principal (the named-Client permit, never
    // `principal is Client`).
    expect(statement).not.toContain('principal is Client');
  });

  test('the notifications route carries NO per-route throttle (the 6.3 documented-posture outcome)', () => {
    // tm-2 / task 6.3: the ingress has no application-level per-route rate
    // limit and no dedicated stage throttle — the stage default (100/200) is
    // the backstop; floods are observable via hub_notification (the README
    // posture paragraph). The RouteSettings map must NOT gain a
    // 'POST /notifications/{systemId}' entry.
    const stages = synthIntegrationHub().findResources('AWS::ApiGatewayV2::Stage');
    const [, stage] = Object.entries(stages)[0];
    const routeSettings = (stage.Properties as { RouteSettings?: Record<string, unknown> })
      .RouteSettings ?? {};
    expect(routeSettings['POST /notifications/{systemId}']).toBeUndefined();
    // The delivered F-07 route throttles are unchanged.
    expect(routeSettings['POST /callbacks/{systemId}']).toEqual({
      ThrottlingRateLimit: 20,
      ThrottlingBurstLimit: 40,
    });
  });
});