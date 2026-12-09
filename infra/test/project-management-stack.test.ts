import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { ProjectManagementStack } from '../lib/project-management-stack';

/**
 * Project-management stack tests (add-project-management-core task 7.2;
 * design › Deployment view + §7/§8). The stack is instantiated with the
 * Foundation + Identity + ComponentIdentities + EventHub + ProductOrdering
 * outputs it consumes, then asserted via Template.fromStack. Synth stages
 * the Lambda assets (uv local bundling), so the template is synthesized once
 * in `beforeAll` and reused.
 *
 * Coverage (task 7.2's verify clause):
 *  - the consumer env split (design › §8): the queue path drops ONLY the
 *    JWT/Cedar/idempotency vars and RETAINS the hub/order/M2M vars, gaining
 *    EVENT_DEDUPE_TABLE_NAME;
 *  - the grant split (design › §7, T11/AR-1): the consumer role has NO
 *    `verifiedpermissions:IsAuthorized` grant (the queue policy is the
 *    authorization boundary); the API role carries the five idempotency
 *    verbs + IsAuthorized + scoped GetSecretValue + DSQL and no SQS;
 *  - the five Cedar policy texts — the two PM read permits, the scoped
 *    manage permit, the named-Client registerHub grant and the named-Client
 *    publish binding pinning `sourceComponent == "project-management"` (T8);
 *  - the delivery queue + DLQ (maxReceiveCount 5, the hub-derived queue
 *    name, EventBridge-only SendMessage + SSL-only), the ESM (batch 10,
 *    ReportBatchItemFailures), the two custom resources and the outputs.
 */

// Synth once and reuse: the stack bundles four Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const HUB_API_URL = 'https://hub-api.example.com';
const PRODUCT_ORDERING_API_URL = 'https://product-ordering-api.example.com';
const PARTY_ACCOUNT_API_URL = 'https://party-account-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';

function synthProjectManagement(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-project-management-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new ProjectManagementStack(app, 'Galaxy-dev-ProjectManagement', {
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
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    // D12: the party-account API endpoint (PARTY_ACCOUNT_BASE_URL, consumer
    // only — the customer-reference resolution base URL).
    partyAccountApiUrl: PARTY_ACCOUNT_API_URL,
    // ADR-0004: the dedicated M2M client id is CONSUMED from ComponentIdentities
    // (a deploy-time token in production; a literal here for the template test).
    m2mClientId: 'project-management-m2m-id-9012',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The four Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthProjectManagement();
}, 300_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthProjectManagement().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthProjectManagement().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. CDK renders a role's inline
 * policies as an `AWS::IAM::Policy` resource named `<Role>DefaultPolicy<hash>`
 * (the delivered pattern the service-ordering / party-account tests assert too). */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthProjectManagement().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthProjectManagement().findResources('AWS::VerifiedPermissions::Policy');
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
  const policies = synthProjectManagement().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

describe('ProjectManagementStack — HTTP API (7.2, design §4)', () => {
  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthProjectManagement().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /tmf-api/projectManagement/v5/{proxy+}', () => {
    const routes = synthProjectManagement().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /tmf-api/projectManagement/v5/{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthProjectManagement().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('ProjectManagementStack — Cedar policies (7.1/7.2, design §5, T8)', () => {
  test('projectManagementReadCollection permits PM reads of the collection (row-filter pattern)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/projectManagementReadCollection');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readProjectData');
    expect(policy!.statementJson).toContain('ProjectCollection');
    expect(policy!.statementJson).toContain('customerProjectManager');
    // The collection permit makes ONE decision; the handler row-filters.
    expect(policy!.statementJson).not.toContain('targetCustomer');
  });

  test('projectManagementReadAssignedRecord permits PM per-item reads scoped to assigned customers', () => {
    const policy = cedarPolicies().find(
      (p) => p.name === 'name/projectManagementReadAssignedRecord',
    );
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('readProjectData');
    expect(policy!.statementJson).toContain('ProjectRecord');
    expect(policy!.statementJson).toContain(
      'context.assignedCustomers.contains(context.targetCustomer)',
    );
  });

  test('projectManagementManageRecord permits PM + order-operations writes scoped to assigned customers', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/projectManagementManageRecord');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('manageProjectData');
    expect(policy!.statementJson).toContain('ProjectRecord');
    expect(policy!.statementJson).toContain('customerProjectManager');
    expect(policy!.statementJson).toContain('orderOperations');
    expect(policy!.statementJson).toContain(
      'context.assignedCustomers.contains(context.targetCustomer)',
    );
  });

  test('projectManagementRegisterHub grants the M2M client registerHub (deploy-time registration)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/projectManagementRegisterHub');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('registerHub');
    expect(policy!.statementJson).toContain('project-management-m2m-id-9012');
  });

  test('projectManagementPublishBinding pins the publisher to sourceComponent "project-management" (T8)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/projectManagementPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"project-management\\"');
    // ADR-0004: the client id is the CONSUMED ComponentIdentities client id
    // (the m2mClientId prop), interpolated into the statement — resolved by
    // CloudFormation at deploy.
    expect(policy!.statementJson).toContain('project-management-m2m-id-9012');
    // T8: a named-Client permit — never a blanket `principal is Client`.
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('all five policy names carry the name/ prefix (the delivered ICA fix)', () => {
    const names = cedarPolicies().map((p) => p.name);
    expect(names).toHaveLength(5);
    for (const name of names) {
      expect(name).toMatch(/^name\//);
    }
  });
});

describe('ProjectManagementStack — consumer env split (7.2, design §8)', () => {
  test('the consumer RETAINS the hub/order/M2M vars and GAINS the dedupe table', () => {
    const env = envOfHandler('project_management.consumer.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    // The projection reads the current order with the component's own M2M
    // token and publishes post-commit on the queue path too.
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.PRODUCT_ORDERING_BASE_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    // GAINS the shared event-dedupe table (dedupe before any side effect).
    expect(env.EVENT_DEDUPE_TABLE_NAME).toBe('galaxy-event-dedupe');
    // D12 (design › §6/§8): the customer-reference resolution base URL —
    // the consumer resolves the relatedParty customer through party-account.
    expect(env.PARTY_ACCOUNT_BASE_URL).toBe(PARTY_ACCOUNT_API_URL);
  });

  test('the consumer DROPS only the JWT/Cedar/idempotency vars', () => {
    const env = envOfHandler('project_management.consumer.handler');
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_AUTH_JWKS_URL).toBeUndefined();
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
    expect(env.IDEMPOTENCY_TABLE_NAME).toBeUndefined();
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the API Lambda receives the documented configuration env vars (design §8)', () => {
    const env = envOfHandler('project_management.router.handler');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // Audience: the PKCE web client id + the project-management M2M client id
    // (design › §8 — the two accepted caller kinds).
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('project-management-m2m-id-9012');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.PRODUCT_ORDERING_BASE_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    // The client SECRET is never an env var; the dedupe table is consumer-only.
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.EVENT_DEDUPE_TABLE_NAME).toBeUndefined();
    // D12: PARTY_ACCOUNT_BASE_URL is consumer-only (design › §8).
    expect(env.PARTY_ACCOUNT_BASE_URL).toBeUndefined();
  });

  test('the migration Lambda connects as the admin DSQL role', () => {
    expect(
      envOfHandler('galaxy_project_management_migrations.handler.lambda_handler').GALAXY_DSQL_USER,
    ).toBe('admin');
  });

  test('the hub-registration Lambda carries the hub URL + M2M identity env', () => {
    const env = envOfHandler('galaxy_project_management_hub_registration.handler.lambda_handler');
    expect(env.GALAXY_HUB_API_URL).toBe(HUB_API_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe('project-management-m2m-id-9012');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_M2M_SECRET_NAME).toBe('galaxy/dev/project-management/m2m-client-secret');
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });
});

describe('ProjectManagementStack — IAM grants (7.2, design §7, T11/AR-1)', () => {
  test('the API role grants ALL FIVE idempotency verbs on the shared table', () => {
    const policies = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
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
    const policies = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
  });

  test('BOTH the API and the consumer roles grant GetSecretValue scoped to the project-management secret path', () => {
    const api = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
    const consumer = rolePoliciesJson('ProjectManagementConsumerFunctionExecutionRole');
    for (const policies of [api, consumer]) {
      expect(policies).toContain('secretsmanager:GetSecretValue');
      expect(policies).toContain(
        'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/project-management/m2m-client-secret',
      );
      // No other secret path is granted.
      expect(policies).not.toContain('galaxy/dev/service-ordering/');
      expect(policies).not.toContain('galaxy/dev/identity/');
    }
    // Exactly three roles carry the scoped secret grant (API + consumer +
    // hub-registration); the migration role carries none (asserted below).
    const policies = synthProjectManagement().findResources('AWS::IAM::Policy');
    const secretPolicies = Object.entries(policies).filter(([, p]) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {}).includes(
        'secretsmanager:GetSecretValue',
      ),
    );
    expect(secretPolicies).toHaveLength(3);
  });

  test('the API role grants DSQL connect and NO SQS (design §7)', () => {
    const policies = rolePoliciesJson('ProjectManagementApiFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    expect(policies).not.toContain('sqs:');
  });

  test('the consumer role grants SQS consume on queue + DLQ, dedupe verbs, DSQL and the scoped secret — NO Cedar grant (AR-1)', () => {
    const policies = rolePoliciesJson('ProjectManagementConsumerFunctionExecutionRole');
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    // The dedupe check + mark verbs on the SHARED dedupe table only.
    expect(policies).toContain('dynamodb:GetItem');
    expect(policies).toContain('dynamodb:PutItem');
    expect(policies).toContain(
      'arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-event-dedupe',
    );
    // No idempotency-table grant (no gateway on the queue path).
    expect(policies).not.toContain('table/galaxy-idempotency');
    // NO Cedar step on the queue path (AR-1 — the queue policy is the
    // authorization boundary; design › §7).
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the migration role grants DSQL connect ONLY (design §7)', () => {
    const policies = rolePoliciesJson('MigrationFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('verifiedpermissions:');
  });

  test('the hub-registration role grants the scoped secret read ONLY (design §7)', () => {
    const policies = rolePoliciesJson('HubRegistrationFunctionExecutionRole');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/project-management/m2m-client-secret',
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

describe('ProjectManagementStack — delivery queue + DLQ + ESM (7.2, design §3)', () => {
  test('the delivery queue and DLQ exist with the hub-derived name and maxReceiveCount 5', () => {
    const queues = synthProjectManagement().findResources('AWS::SQS::Queue');
    const delivery = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-project-management',
    );
    expect(delivery).toBeDefined();
    // RedrivePolicy renders as an object in the template (the delivered
    // service-ordering test reads it the same way).
    const redrive = (delivery!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrive).toBeDefined();
    expect(redrive!.maxReceiveCount).toBe(5);
    const dlq = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-project-management-dlq',
    );
    expect(dlq).toBeDefined();
  });

  test('the delivery queue policy allows SendMessage ONLY from EventBridge (same account, TLS)', () => {
    // The queue's resource policy renders as an AWS::SQS::QueuePolicy (the
    // service-ordering delivery-queue precedent).
    const queuePolicies = synthProjectManagement().findResources('AWS::SQS::QueuePolicy');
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
    const queuePolicies = synthProjectManagement().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    expect(docs.some((d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'))).toBe(true);
  });

  test('the ESM consumes the delivery queue with batch 10 and ReportBatchItemFailures', () => {
    const esms = synthProjectManagement().findResources('AWS::Lambda::EventSourceMapping');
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

describe('ProjectManagementStack — custom resources and outputs (7.2)', () => {
  test('the migrations custom resource is created (Custom::GalaxyProjectManagementMigrations)', () => {
    synthProjectManagement().hasResourceProperties('Custom::GalaxyProjectManagementMigrations', {});
  });

  test('the hub-registration custom resource carries the design callback + query', () => {
    synthProjectManagement().hasResourceProperties('Custom::GalaxyProjectManagementHubRegistration', {
      Callback: 'sqs:project-management',
      Query: 'component=product-ordering',
    });
  });

  test('the stack has no seed custom resource (no role rows to insert)', () => {
    const resources = synthProjectManagement().findResources('Custom::GalaxyProjectManagementSeed');
    expect(resources).toEqual({});
  });

  test('the outputs are ApiEndpoint and DeliveryQueueUrl', () => {
    const template = synthProjectManagement().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(2);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('DeliveryQueueUrl');
  });
});