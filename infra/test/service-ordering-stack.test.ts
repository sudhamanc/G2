import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { ServiceOrderingStack } from '../lib/service-ordering-stack';

/**
 * Service-ordering stack tests (add-service-ordering task 7.2; design › §8).
 * The stack is instantiated with the Foundation + Identity + ComponentIdentities
 * + EventHub + ProductOrdering + ServiceCatalog outputs it consumes, then
 * asserted via Template.fromStack. Synth stages the Lambda assets (uv local
 * bundling), so the template is synthesized once in `beforeAll` and reused.
 *
 * Coverage (task 7.2's verify clause):
 *  - the consumer env split (design › §8): the queue path drops ONLY the
 *    JWT/Cedar/idempotency vars and RETAINS the M2M/token/hub/order/catalog
 *    vars, gaining GALAXY_DEDUPE_TABLE;
 *  - the delivery queue policy (SendMessage only from EventBridge with
 *    aws:SourceAccount + SSL-only) + the explicit non-TLS Deny
 *    (AwsSolutions-SQS4 remediated);
 *  - the explicit stage throttle (T-21) and the deliberately unset authorizer
 *    seam (D1);
 *  - the three Cedar policy texts — `serviceOrderingCommand` pinning the M2M
 *    client id, `serviceOrderingRegisterHub`, and
 *    `serviceOrderingPublishBinding` pinning the publisher to
 *    `sourceComponent == "service-ordering"` (deploy-time tokens, never
 *    literals);
 *  - the least-privilege IAM grant lists per function (design › §8): API
 *    (five idempotency verbs, IsAuthorized, scoped GetSecretValue, DSQL, no
 *    SQS), consumer (SQS consume on queue + DLQ, scoped GetSecretValue,
 *    dedupe Get/Put/Delete, DSQL, no VP), migration (DSQL only),
 *    hub-registration (the M2M secret read only);
 *  - the queue + DLQ (maxReceiveCount 5, the hub-derived queue name), the ESM
 *    (batch 10, ReportBatchItemFailures), the two custom resources and the
 *    outputs.
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const HUB_API_URL = 'https://hub-api.example.com';
const PRODUCT_ORDERING_API_URL = 'https://product-ordering-api.example.com';
const SERVICE_CATALOG_API_URL = 'https://service-catalog-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';

function synthServiceOrdering(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-service-ordering-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ServiceOrderingStack(app, 'Galaxy-dev-ServiceOrdering', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    idempotencyTableName: 'galaxy-idempotency',
    dedupeTableName: 'galaxy-event-dedupe',
    policyStoreId: 'policy-store-id-1234',
    policyStoreArn:
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    hubPublishUrl: HUB_PUBLISH_URL,
    hubApiUrl: HUB_API_URL,
    productOrderingApiUrl: PRODUCT_ORDERING_API_URL,
    serviceCatalogApiUrl: SERVICE_CATALOG_API_URL,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    // ADR-0004: the dedicated M2M client id is CONSUMED from ComponentIdentities
    // (a deploy-time token in production; a literal here for the template test).
    m2mClientId: 'service-ordering-m2m-id-9012',
    orchestrationM2mClientId: 'orchestration-m2m-id-9999',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The four Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthServiceOrdering();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthServiceOrdering().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthServiceOrdering().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. CDK renders a role's inline
 * policies as an `AWS::IAM::Policy` resource named `<Role>DefaultPolicy<hash>`
 * (the delivered pattern the product-ordering / service-catalog tests assert too). */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthServiceOrdering().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthServiceOrdering().findResources('AWS::VerifiedPermissions::Policy');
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
  const policies = synthServiceOrdering().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

describe('ServiceOrderingStack — HTTP API (7.2, D1/T-21)', () => {
  test('stage throttle is set explicitly: rateLimit 100, burstLimit 50', () => {
    synthServiceOrdering().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthServiceOrdering().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /tmf-api/serviceOrderingManagement/v5/{proxy+}', () => {
    const routes = synthServiceOrdering().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /tmf-api/serviceOrderingManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthServiceOrdering().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('ServiceOrderingStack — Cedar policies (7.2, design §8)', () => {
  test('serviceOrderingCommand pins the M2M client (never a blanket permit)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/serviceOrderingCommand');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageServiceOrder');
    // The consumed ComponentIdentities PUBLISHER_REGISTRY client id (a
    // deploy-time token; a literal in this template test).
    expect(policy!.statementJson).toContain('service-ordering-m2m-id-9012');
    // Cross-kind confusion is default-denied: exactly one client principal.
    expect(policy!.statementJson).not.toContain('principal is Client');
    expect(policy!.statementJson).not.toContain('principal is User');
  });

  test('serviceOrderingRegisterHub grants the M2M client registerHub (deploy-time registration)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/serviceOrderingRegisterHub');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('registerHub');
    expect(policy!.statementJson).toContain('service-ordering-m2m-id-9012');
  });

  test('serviceOrderingPublishBinding pins the publisher to sourceComponent "service-ordering"', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/serviceOrderingPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"service-ordering\\"');
    // ADR-0004: the client id is the CONSUMED ComponentIdentities client id
    // (the m2mClientId prop), interpolated into the statement — resolved by
    // CloudFormation at deploy.
    expect(policy!.statementJson).toContain('service-ordering-m2m-id-9012');
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('all three policy names carry the name/ prefix (the delivered ICA fix)', () => {
    const names = cedarPolicies().map((p) => p.name);
    expect(names).toHaveLength(3);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });
});

describe('ServiceOrderingStack — consumer env split (7.2, design §8)', () => {
  test('the consumer RETAINS the M2M/token/hub/order/catalog vars and GAINS the dedupe table', () => {
    const env = envOfHandler('service_ordering.consumer.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // The shared decomposition module reads the M2M secret for order/catalog
    // reads and post-commit hub publish on the queue path too.
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('service-ordering-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_PRODUCT_ORDERING_API_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    expect(env.GALAXY_SERVICE_CATALOG_API_URL).toBe(
      `${SERVICE_CATALOG_API_URL}/tmf-api/serviceCatalogManagement/v5`,
    );
    // GAINS the shared dedupe table (claim + release; design › §6).
    expect(env.GALAXY_DEDUPE_TABLE).toBe('galaxy-event-dedupe');
  });

  test('the consumer DROPS only the JWT/Cedar/idempotency vars', () => {
    const env = envOfHandler('service_ordering.consumer.handler');
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the API Lambda receives the documented configuration env vars (design §10)', () => {
    const env = envOfHandler('service_ordering.router.handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE web client id + the service-ordering M2M client id
    // (design › §9 — the two accepted caller kinds).
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('service-ordering-m2m-id-9012');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_PRODUCT_ORDERING_API_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    expect(env.GALAXY_SERVICE_CATALOG_API_URL).toBe(
      `${SERVICE_CATALOG_API_URL}/tmf-api/serviceCatalogManagement/v5`,
    );
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('service-ordering-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    // The client SECRET is never an env var; the dedupe table is consumer-only.
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_DEDUPE_TABLE).toBeUndefined();
  });

  test('the migration Lambda connects as the admin DSQL role', () => {
    expect(
      envOfHandler('galaxy_service_ordering_migrations.handler.lambda_handler').GALAXY_DSQL_USER,
    ).toBe('admin');
  });

  test('the hub-registration Lambda carries the hub URL + M2M identity env', () => {
    const env = envOfHandler('galaxy_service_ordering_hub_registration.handler.lambda_handler');
    expect(env.GALAXY_HUB_API_URL).toBe(HUB_API_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('service-ordering-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_M2M_SECRET_NAME).toBe('galaxy/dev/service-ordering/m2m-client-secret');
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });
});

describe('ServiceOrderingStack — IAM grants (7.2, design §8, m-0015 lesson)', () => {
  test('the API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const policies = rolePoliciesJson('ServiceOrderingApiFunctionExecutionRole');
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
    const policies = rolePoliciesJson('ServiceOrderingApiFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('BOTH the API and the consumer roles grant GetSecretValue scoped to the service-ordering secret path', () => {
    const api = rolePoliciesJson('ServiceOrderingApiFunctionExecutionRole');
    const consumer = rolePoliciesJson('ServiceOrderingConsumerFunctionExecutionRole');
    for (const policies of [api, consumer]) {
      expect(policies).toContain('secretsmanager:GetSecretValue');
      expect(policies).toContain(
        'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/service-ordering/m2m-client-secret',
      );
      // No other secret path is granted.
      expect(policies).not.toContain('galaxy/dev/product-ordering/');
      expect(policies).not.toContain('galaxy/dev/identity/');
    }
    // Exactly three roles carry the scoped secret grant (API + consumer +
    // hub-registration); the migration role carries none (asserted below).
    const policies = synthServiceOrdering().findResources('AWS::IAM::Policy');
    const secretPolicies = Object.entries(policies).filter(([, p]) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
        'secretsmanager:GetSecretValue',
      ),
    );
    expect(secretPolicies).toHaveLength(3);
  });

  test('the API role grants DSQL connect and NO SQS (design §8)', () => {
    const policies = rolePoliciesJson('ServiceOrderingApiFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).not.toContain('sqs:');
  });

  test('the consumer role grants SQS consume on queue + DLQ, dedupe verbs, DSQL and the scoped secret — no VP', () => {
    const policies = rolePoliciesJson('ServiceOrderingConsumerFunctionExecutionRole');
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    // The dedupe claim + release verbs on the SHARED dedupe table only.
    expect(policies).toContain('dynamodb:GetItem');
    expect(policies).toContain('dynamodb:PutItem');
    expect(policies).toContain('dynamodb:DeleteItem');
    expect(policies).toContain(
      'arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-event-dedupe',
    );
    // No idempotency-table grant (no gateway on the queue path).
    expect(policies).not.toContain('table/galaxy-idempotency');
    // No JWT/Cedar step on the queue path (design › §8).
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the migration role grants DSQL connect ONLY (design §8)', () => {
    const policies = rolePoliciesJson('MigrationFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('verifiedpermissions:');
  });

  test('the hub-registration role grants the scoped secret read ONLY (design §8)', () => {
    const policies = rolePoliciesJson('HubRegistrationFunctionExecutionRole');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/service-ordering/m2m-client-secret',
    );
    expect(policies).not.toContain('dsql:');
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

describe('ServiceOrderingStack — delivery queue + DLQ + ESM (7.2, design §6)', () => {
  test('the delivery queue and DLQ exist with the hub-derived name and maxReceiveCount 5', () => {
    const queues = synthServiceOrdering().findResources('AWS::SQS::Queue');
    const delivery = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-service-ordering',
    );
    expect(delivery).toBeDefined();
    // RedrivePolicy renders as an object in the template (the delivered
    // product-ordering test reads it the same way).
    const redrive = (delivery!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-service-ordering-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('the delivery queue policy allows SendMessage ONLY from EventBridge (same account, TLS)', () => {
    // The queue's resource policy renders as an AWS::SQS::QueuePolicy (the
    // event-hub delivery-queue precedent).
    const queuePolicies = synthServiceOrdering().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    const allow = docs.find(
      (d) => d.includes('sqs:SendMessage') && d.includes('events.amazonaws.com'),
    );
    expect(allow).toBeDefined();
    expect(allow).toContain('aws:SourceAccount');
    expect(allow).toContain('123456789012');
  });

  test('the delivery queue enforces SSL-only (AwsSolutions-SQS4 remediated)', () => {
    const queuePolicies = synthServiceOrdering().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('the ESM consumes the delivery queue with batch 10 and ReportBatchItemFailures', () => {
    const esms = synthServiceOrdering().findResources('AWS::Lambda::EventSourceMapping');
    const esm = Object.values(esms)[0].Properties as {
      EventSourceArn?: unknown;
      BatchSize?: number;
      FunctionResponseTypes?: string[];
    };
    expect(esm.BatchSize).toBe(10);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
    // The ESM targets the delivery queue (Fn::GetAtt to the queue resource).
    expect(JSON.stringify(esm.EventSourceArn)).toContain('Fn::GetAtt');
  });
});

describe('ServiceOrderingStack — custom resources and outputs (7.2)', () => {
  test('the migrations custom resource is created (Custom::GalaxyServiceOrderingMigrations)', () => {
    synthServiceOrdering().hasResourceProperties('Custom::GalaxyServiceOrderingMigrations', {});
  });

  test('the hub-registration custom resource carries the design callback + query', () => {
    synthServiceOrdering().hasResourceProperties('Custom::GalaxyServiceOrderingHubRegistration', {
      Callback: 'sqs:service-ordering',
      Query: 'component=product-ordering',
    });
  });

  test('the stack has no seed custom resource (no role rows to insert)', () => {
    const resources = synthServiceOrdering().findResources('Custom::GalaxyServiceOrderingSeed');
    expect(resources).toEqual({});
  });

  test('the outputs are ApiEndpoint, DeliveryQueueUrl and DeliveryQueueArn', () => {
    const template = synthServiceOrdering().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(3);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('DeliveryQueueUrl');
    expect(keys).toContain('DeliveryQueueArn');
  });
});

describe('ServiceOrderingStack — read-scoping wiring confirmation (task 5.3, design › Security and IAM)', () => {
  test('the API env keeps GALAXY_VP_POLICY_STORE_ID and the unchanged exact GALAXY_AUTH_AUDIENCE (web + own M2M + orchestration)', () => {
    const env = envOfHandler('service_ordering.router.handler');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    // Unchanged: PKCE web client + this component's own M2M client + the
    // orchestration M2M client. The audience is the registered-system
    // boundary (T-14): no client was added or removed by this change.
    expect(env.GALAXY_AUTH_AUDIENCE).toBe(
      'web-client-id-1234,service-ordering-m2m-id-9012,orchestration-m2m-id-9999',
    );
  });

  test('all four Lambda environments keep their exact unchanged variable sets (no new env var)', () => {
    const api = envOfHandler('service_ordering.router.handler');
    const consumer = envOfHandler('service_ordering.consumer.handler');
    const migration = envOfHandler('galaxy_service_ordering_migrations.handler.lambda_handler');
    const hubRegistration = envOfHandler(
      'galaxy_service_ordering_hub_registration.handler.lambda_handler',
    );
    expect(Object.keys(api).sort()).toEqual(
      [
        'GALAXY_AUTH_AUDIENCE',
        'GALAXY_AUTH_ISSUER',
        'GALAXY_AUTH_JWKS_URL',
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_HUB_PUBLISH_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_PRODUCT_ORDERING_API_URL',
        'GALAXY_SERVICE_CATALOG_API_URL',
        'GALAXY_VP_POLICY_STORE_ID',
        'IDEMPOTENCY_TABLE_NAME',
        'POWERTOOLS_METRICS_NAMESPACE',
      ].sort(),
    );
    expect(Object.keys(consumer).sort()).toEqual(
      [
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_DEDUPE_TABLE',
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'GALAXY_HUB_PUBLISH_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_PRODUCT_ORDERING_API_URL',
        'GALAXY_SERVICE_CATALOG_API_URL',
        'POWERTOOLS_METRICS_NAMESPACE',
      ].sort(),
    );
    expect(Object.keys(migration).sort()).toEqual(
      [
        'GALAXY_DSQL_HOST',
        'GALAXY_DSQL_REGION',
        'GALAXY_DSQL_USER',
        'POWERTOOLS_METRICS_NAMESPACE',
      ].sort(),
    );
    expect(Object.keys(hubRegistration).sort()).toEqual(
      [
        'GALAXY_AUTH_TOKEN_ENDPOINT',
        'GALAXY_HUB_API_URL',
        'GALAXY_M2M_CLIENT_ID',
        'GALAXY_M2M_SECRET_NAME',
        'POWERTOOLS_METRICS_NAMESPACE',
      ].sort(),
    );
  });

  test('no Lambda function in the stack receives GALAXY_POLICY_FORCE_FAIL or a Cedar-mode toggle', () => {
    const functions = synthServiceOrdering().findResources('AWS::Lambda::Function');
    for (const fn of Object.values(functions)) {
      const vars =
        ((fn.Properties as { Environment?: { Variables?: Record<string, unknown> } }).Environment
          ?.Variables ?? {}) as Record<string, unknown>;
      expect(vars.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
      expect(vars.GALAXY_CEDAR_TARGET_ANY_MODE).toBeUndefined();
    }
  });

  test('the API role still grants IsAuthorized on the policy-store ARN and the DSQL connect pair (no wildcard)', () => {
    const policies = rolePoliciesJson('ServiceOrderingApiFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
    expect(policies).not.toContain('policy-store/*');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
  });

  test('exactly the three delivered component Cedar policies remain — no order-read permit is added here', () => {
    const policies = cedarPolicies();
    expect(policies.map((p) => p.name).sort()).toEqual([
      'name/serviceOrderingCommand',
      'name/serviceOrderingPublishBinding',
      'name/serviceOrderingRegisterHub',
    ]);
    for (const policy of policies) {
      expect(policy.statementJson).not.toContain('readProductOrderData');
      expect(policy.statementJson).not.toContain('readServiceOrderData');
      expect(policy.statementJson).not.toContain('orderRead');
      expect(policy.statementJson).not.toContain('targetCustomers');
    }
  });

  test('the stack resource inventory is pinned: no new resource (no secret/table/scheduler/url/policy-store/authorizer)', () => {
    const template = synthServiceOrdering().toJSON();
    const resources = (template.Resources ?? {}) as Record<string, { Type: string }>;
    const counts: Record<string, number> = {};
    for (const resource of Object.values(resources)) {
      // CDK adds its metadata resource to every stack; not a Galaxy resource.
      if (resource.Type === 'AWS::CDK::Metadata') continue;
      counts[resource.Type] = (counts[resource.Type] ?? 0) + 1;
    }
    expect(counts).toEqual({
      'AWS::VerifiedPermissions::Policy': 3,
      'AWS::Logs::LogGroup': 5,
      'AWS::IAM::Role': 6,
      'AWS::IAM::Policy': 6,
      'AWS::Lambda::Function': 6,
      'Custom::GalaxyServiceOrderingMigrations': 1,
      'Custom::GalaxyServiceOrderingHubRegistration': 1,
      'AWS::ApiGatewayV2::Api': 1,
      'AWS::ApiGatewayV2::Integration': 1,
      'AWS::Lambda::Permission': 1,
      'AWS::ApiGatewayV2::Route': 1,
      'AWS::ApiGatewayV2::Stage': 1,
      'AWS::SQS::Queue': 2,
      'AWS::SQS::QueuePolicy': 1,
      'AWS::Lambda::EventSourceMapping': 1,
    });
    // Explicit absence checks for clarity on regression.
    expect(synthServiceOrdering().findResources('AWS::SecretsManager::Secret')).toEqual({});
    expect(synthServiceOrdering().findResources('AWS::DynamoDB::Table')).toEqual({});
    expect(synthServiceOrdering().findResources('AWS::Scheduler::Schedule')).toEqual({});
    expect(synthServiceOrdering().findResources('AWS::Lambda::Url')).toEqual({});
    expect(synthServiceOrdering().findResources('AWS::VerifiedPermissions::PolicyStore')).toEqual({});
    expect(synthServiceOrdering().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('no service-ordering migration change: one Custom::GalaxyServiceOrderingMigrations carrying only the contentHash trigger', () => {
    const migrations = synthServiceOrdering().findResources('Custom::GalaxyServiceOrderingMigrations');
    const entries = Object.values(migrations);
    expect(entries).toHaveLength(1);
    const properties = (entries[0].Properties ?? {}) as Record<string, unknown>;
    expect(Object.keys(properties).sort()).toEqual(['ServiceToken', 'contentHash']);
    expect(properties.contentHash).toMatch(/^[0-9a-f]{16}$/);
    // No product-ordering migration CR in this stack (the new migration SQL
    // belongs to product-ordering's own stack).
    expect(
      synthServiceOrdering().findResources('Custom::GalaxyProductOrderingMigrations'),
    ).toEqual({});
  });
});