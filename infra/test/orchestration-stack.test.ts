import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { OrchestrationStack } from '../lib/orchestration-stack';
import { ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME } from '../lib/integration-hub-stack';

/**
 * Orchestration stack tests (add-orchestration task 7.2; design › Security
 * and IAM / Migration Plan 6). The stack is instantiated with the Foundation +
 * Identity + ComponentIdentities + EventHub + ServiceCatalog + ProductOrdering
 * + ServiceOrdering + IntegrationHub outputs it consumes, then asserted via
 * Template.fromStack. Synth stages the Lambda assets (uv local bundling), so
 * the template is synthesized once in `beforeAll` and reused.
 *
 * Coverage (task 7.2's verify clause):
 *  - the durable config + alias `live` (durableConfig at creation, published
 *    version + alias, the explicit functionName making the ARN deterministic
 *    for the IntegrationHub TM-ORCH-03 grant);
 *  - the role/env split: the plan-item function has the self-invoke grant and
 *    NO SendDurableExecutionCallback* (it is the waiter); the coordinator and
 *    router hold the callback grants on the plan-item ARN;
 *  - the THREE delivery queues' policies (SendMessage only from EventBridge
 *    with aws:SourceAccount + SSL-only) + the explicit non-TLS Deny
 *    (the producer-trust invariant m-0919/m-1119, per queue);
 *  - the IAM grant lists per function (design › Security and IAM);
 *  - the five client-id-pinned Cedar policies — the named-Client permit form
 *    (TM-ORCH-05: never a blanket `principal is Client`);
 *  - the THREE ESMs (one per delivery queue; batch 10,
 *    ReportBatchItemFailures), the two custom resources (the THREE hub
 *    registrations with DISTINCT consumer_ids + the legacy-consumer retire —
 *    the m-1253 decision m-1259), the sweeper schedule and the outputs.
 */

// Synth once and reuse: the stack bundles six Python Lambdas (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const HUB_PUBLISH_URL = 'https://hub-api.example.com/tmf-api/event/v4/publish';
const HUB_API_URL = 'https://hub-api.example.com';
const HUB_URL = 'https://integration-hub-api.example.com';
const SERVICE_ORDERING_API_URL = 'https://service-ordering-api.example.com';
const PRODUCT_ORDERING_API_URL = 'https://product-ordering-api.example.com';
const SERVICE_CATALOG_API_URL = 'https://service-catalog-api.example.com';
const AUTH_TOKEN_ENDPOINT =
  'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';
const M2M_CLIENT_ID = 'orchestration-m2m-id-5678';
const PLAN_ITEM_FUNCTION_ARN = `arn:aws:lambda:us-east-2:123456789012:function:${ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}`;

function synthOrchestration(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-orchestration-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new OrchestrationStack(app, 'Galaxy-dev-Orchestration', {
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
    hubUrl: HUB_URL,
    serviceOrderingApiUrl: SERVICE_ORDERING_API_URL,
    productOrderingApiUrl: PRODUCT_ORDERING_API_URL,
    serviceCatalogApiUrl: SERVICE_CATALOG_API_URL,
    authTokenEndpoint: AUTH_TOKEN_ENDPOINT,
    // ADR-0004: the dedicated M2M client id is CONSUMED from ComponentIdentities
    // (a deploy-time token in production; a literal here for the template test).
    m2mClientId: M2M_CLIENT_ID,
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The six Python Lambdas bundle with uv (manylinux aarch64 wheels); a cold
// cache can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthOrchestration();
}, 600_000);

/** Lambda logical IDs whose Handler is one of the given handlers. */
function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synthOrchestration().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const functions = synthOrchestration().findResources('AWS::Lambda::Function');
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The logical ID of the Lambda function with the given handler. */
function functionIdOfHandler(handler: string): string {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  return ids[0];
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. */
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthOrchestration().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

/** The managed policy ARNs attached to the role whose logical ID contains the
 * given fragment. */
function roleManagedPolicies(logicalIdFragment: string): string[] {
  const roles = synthOrchestration().findResources('AWS::IAM::Role');
  const [id, role] = Object.entries(roles).find(([rid]) => rid.includes(logicalIdFragment))!;
  expect(id).toBeDefined();
  return ((role.Properties as { ManagedPolicyArns?: unknown[] }).ManagedPolicyArns ?? []).map(
    (a) => JSON.stringify(a),
  );
}

/** All Cedar policy statements in the stack (as template JSON strings). */
function cedarPolicies(): Array<{ name: string; statementJson: string }> {
  const policies = synthOrchestration().findResources('AWS::VerifiedPermissions::Policy');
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
  const policies = synthOrchestration().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

/** The plan-item function's logical ID (the Fn::GetAtt target of its ARN). */
function planItemFunctionLogicalId(): string {
  return functionIdOfHandler('orchestration.item_execution.handler');
}

/** The `live` alias's logical ID (the Ref target of the qualified ARN). */
function planItemAliasLogicalId(): string {
  const aliases = synthOrchestration().findResources('AWS::Lambda::Alias');
  const [id] = Object.entries(aliases).find(
    ([, a]) => (a.Properties as { Name?: string }).Name === 'live',
  )!;
  expect(id).toBeDefined();
  return id;
}

/** The Fn::GetAtt JSON for the plan-item function ARN (as it renders in a
 * policy document or env var). */
function planItemFunctionArnToken(): string {
  return JSON.stringify({ 'Fn::GetAtt': [planItemFunctionLogicalId(), 'Arn'] });
}

/** The Ref JSON for the plan-item `live` alias (the qualified ARN). */
function planItemAliasRefToken(): string {
  return JSON.stringify({ Ref: planItemAliasLogicalId() });
}

describe('OrchestrationStack — plan-item durable function (7.2, ADR-0020)', () => {
  test('the plan-item function is created WITH durable execution enabled', () => {
    const id = functionIdOfHandler('orchestration.item_execution.handler');
    const functions = synthOrchestration().findResources('AWS::Lambda::Function');
    const props = functions[id].Properties as {
      FunctionName?: string;
      DurableConfig?: { ExecutionTimeout?: number; RetentionPeriodInDays?: number };
      Timeout?: number;
    };
    // Durable config at creation (it cannot be added later).
    expect(props.DurableConfig).toBeDefined();
    // 365 days (the rollover guard caps every wait at 365d − elapsed − 7d).
    expect(props.DurableConfig!.ExecutionTimeout).toBe(365 * 24 * 3600);
    expect(props.DurableConfig!.RetentionPeriodInDays).toBe(14);
    // The explicit functionName makes the ARN deterministic for the
    // IntegrationHub TM-ORCH-03 grant (board m-0751 precedent).
    expect(props.FunctionName).toBe(ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME);
    // The per-invocation timeout (Lambda's maximum — the durable horizon is
    // the durableConfig, not the Lambda Timeout).
    expect(props.Timeout).toBe(900);
  });

  test('a published version + the `live` alias exist (qualified-ARN invocations)', () => {
    const id = functionIdOfHandler('orchestration.item_execution.handler');
    const versions = synthOrchestration().findResources('AWS::Lambda::Version');
    const versionIds = Object.entries(versions).filter(([, v]) =>
      JSON.stringify((v.Properties as { FunctionName?: unknown }).FunctionName).includes(id),
    );
    expect(versionIds.length).toBeGreaterThanOrEqual(1);
    const aliases = synthOrchestration().findResources('AWS::Lambda::Alias');
    const liveAlias = Object.values(aliases).find(
      (a) => (a.Properties as { Name?: string }).Name === 'live',
    );
    expect(liveAlias).toBeDefined();
    // The alias points at the published version.
    expect(JSON.stringify((liveAlias!.Properties as { FunctionVersion?: unknown }).FunctionVersion)).toContain('Fn::GetAtt');
  });

  test('the plan-item role carries the durable managed policy + self-invoke, NO callback grants', () => {
    // The durable execution role policy (the checkpoint permissions — the
    // durable IaC doc's pattern), attached INSTEAD of the standard basic role.
    const managed = roleManagedPolicies('PlanItemFunctionExecutionRole');
    expect(
      managed.some((p) => p.includes('AWSLambdaBasicDurableExecutionRolePolicy')),
    ).toBe(true);
    expect(managed.some((p) => p.includes('AWSLambdaBasicExecutionRole"'))).toBe(false);

    const policies = rolePoliciesJson('PlanItemFunctionExecutionRole');
    // DSQL + the scoped M2M secret read.
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/orchestration/m2m-client-secret',
    );
    // The rollover self-invoke: InvokeFunction on its OWN qualified alias.
    expect(policies).toContain('lambda:InvokeFunction');
    expect(policies).toContain(`${PLAN_ITEM_FUNCTION_ARN}:live`);
    // NO SendDurableExecutionCallback* — it is the waiter (design › Security
    // and IAM; the hub + the coordinator complete its waits).
    expect(policies).not.toContain('SendDurableExecutionCallback');
    // NO SQS, NO VP, NO events:PutEvents.
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the plan-item env carries the hub seam, the catalog read and the rollover margin', () => {
    const env = envOfHandler('orchestration.item_execution.handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_HUB_URL).toBe(HUB_URL);
    // A step's events are published right after its commit (AGENTS.md §2.4).
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    expect(env.GALAXY_SERVICE_CATALOG_API_URL).toBe(
      `${SERVICE_CATALOG_API_URL}/tmf-api/serviceCatalogManagement/v5`,
    );
    expect(env.GALAXY_M2M_CLIENT_ID).toBe(M2M_CLIENT_ID);
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(AUTH_TOKEN_ENDPOINT);
    expect(env.GALAXY_M2M_SECRET_NAME).toBe('galaxy/dev/orchestration/m2m-client-secret');
    expect(env.GALAXY_ROLLOVER_MARGIN_DAYS).toBe('7');
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });
});

describe('OrchestrationStack — role/env split (7.2, design Security and IAM)', () => {
  test('the router role: DSQL, IsAuthorized, five idempotency verbs, callback grants, scoped secret — no SQS', () => {
    const policies = rolePoliciesJson('RouterFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('verifiedpermissions:IsAuthorized');
    expect(policies).toContain(
      'arn:aws:verifiedpermissions:us-east-2:123456789012:policy-store/policy-store-id-1234',
    );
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
    // The control-callback grants scoped to the plan-item function name with
    // the version/path wildcard (SEC-R2-01 / m-1288 — control callbacks
    // target the version-qualified durable-execution resource, so the bare
    // ARN would fail IAM exact-match; same shape as the hub grant fix
    // d560630e). The ARN is a deterministic string, not an Fn::GetAtt.
    expect(policies).toContain('lambda:SendDurableExecutionCallbackSuccess');
    expect(policies).toContain('lambda:SendDurableExecutionCallbackFailure');
    expect(policies).toContain(
      `arn:aws:lambda:us-east-2:123456789012:function:${ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}:*`,
    );
    expect(policies).not.toContain(planItemFunctionArnToken());
    expect(policies).toContain('secretsmanager:GetSecretValue');
    // Platform scheduling defaults (add-four-date-model CR-1; ADR-0039): the
    // router runs the shared reader on reads (reads.job/plan_to_resource) and
    // commands (hold/unhold/fallout/cancellation), so its role gets read-only
    // ssm:GetParameter on the EXACT parameter ARN (no wildcard, no write or
    // delete verb — only the seed CR role holds PutParameter, advisory A-2).
    const doc = JSON.parse(policies) as { Statement: Array<Record<string, unknown>> };
    const ssm = doc.Statement.filter((s) => JSON.stringify(s).includes('ssm:'));
    expect(ssm).toHaveLength(1);
    expect(JSON.stringify(ssm[0].Action)).toContain('ssm:GetParameter');
    expect(JSON.stringify(ssm[0])).not.toContain('ssm:PutParameter');
    expect(JSON.stringify(ssm[0])).not.toContain('ssm:DeleteParameter');
    const ssmResource = JSON.stringify(ssm[0].Resource);
    expect(ssmResource).toContain(
      'arn:aws:ssm:us-east-2:123456789012:parameter/galaxy/dev/platform/scheduling-defaults',
    );
    expect(ssmResource).not.toContain('*');
    // No SQS (the router never touches the queue), no InvokeFunction.
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('lambda:InvokeFunction');
  });

  test('the router env: JWT/Cedar/idempotency + the publish boundary + product-order read + scheduling defaults', () => {
    const env = envOfHandler('orchestration.router.handler');
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBe('policy-store-id-1234');
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain('web-client-id-1234');
    expect(String(env.GALAXY_AUTH_AUDIENCE)).toContain(M2M_CLIENT_ID);
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    // The hub management seam (task 1.9; design §11): resolution queries reuse
    // the plan-item function's GALAXY_HUB_URL contract.
    expect(env.GALAXY_HUB_URL).toBe(HUB_URL);
    expect(env.GALAXY_M2M_CLIENT_ID).toBe(M2M_CLIENT_ID);
    // CR-1 (add-four-date-model): the sync plan-build trigger and the read/
    // command paths on this Lambda read the product order (plan_builder) and
    // the scheduling defaults (plan_builder, reads, commands).
    expect(env.GALAXY_PRODUCT_ORDERING_API_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    expect(env.SCHEDULING_DEFAULTS_PARAMETER).toBe(
      '/galaxy/dev/platform/scheduling-defaults',
    );
    expect(env.SCHEDULING_DEFAULTS_TTL_SECONDS).toBe('30');
    expect(env.GALAXY_POLICY_FORCE_FAIL).toBeUndefined();
  });

  test('the coordinator role: DSQL, five verbs on BOTH tables, SQS consume, alias invoke, callback grants, scoped secret', () => {
    const policies = rolePoliciesJson('CoordinatorFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    // The FIVE verbs on BOTH the idempotency and the dedupe table (design ›
    // Security and IAM — the coordinator row).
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
    expect(policies).toContain('arn:aws:dynamodb:us-east-2:123456789012:table/galaxy-event-dedupe');
    // SQS Receive/Delete on the THREE delivery queues + their DLQs (the
    // m-1253 decision: three consumers, three queues — the grant covers all
    // six, rendered as Fn::GetAtt to each queue's Arn).
    expect(policies).toContain('sqs:ReceiveMessage');
    expect(policies).toContain('sqs:DeleteMessage');
    const queues = synthOrchestration().findResources('AWS::SQS::Queue');
    for (const consumerId of ['orchestration-so', 'orchestration-po', 'orchestration-self']) {
      for (const suffix of ['', '-dlq']) {
        const [queueId] = Object.entries(queues).find(
          ([, q]) =>
            (q.Properties as { QueueName?: string }).QueueName ===
            `galaxy-eventhub-${consumerId}${suffix}`,
        )!;
        expect(queueId).toBeDefined();
        expect(policies).toContain(`"${queueId}"`);
      }
    }
    // The async invoke on the plan-item QUALIFIED ALIAS (the alias renders
    // as a Ref — the grant targets exactly the live alias).
    expect(policies).toContain('lambda:InvokeFunction');
    expect(policies).toContain(planItemAliasRefToken());
    // The control-callback grants scoped to the plan-item function name with
    // the version/path wildcard (SEC-R2-01 / m-1288 — control callbacks
    // target the version-qualified durable-execution resource; same shape as
    // the hub grant fix d560630e).
    expect(policies).toContain('lambda:SendDurableExecutionCallbackSuccess');
    expect(policies).toContain('lambda:SendDurableExecutionCallbackFailure');
    expect(policies).toContain(
      `arn:aws:lambda:us-east-2:123456789012:function:${ORCHESTRATION_PLAN_ITEM_FUNCTION_NAME}:*`,
    );
    expect(policies).toContain('secretsmanager:GetSecretValue');
    // No VP on the queue path (the queue policy is the authorization
    // boundary) and no events:PutEvents (ADR-0001).
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('events:PutEvents');
  });

  test('the coordinator env: dedupe + the upstream URLs + the plan-item alias ARN', () => {
    const env = envOfHandler('orchestration.coordinator.handler');
    expect(env.GALAXY_DEDUPE_TABLE).toBe('galaxy-event-dedupe');
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    expect(env.GALAXY_HUB_PUBLISH_URL).toBe(HUB_PUBLISH_URL);
    // The hub management seam (task 1.9; design §11): the async plan build
    // resolves capabilities through the same GALAXY_HUB_URL contract.
    expect(env.GALAXY_HUB_URL).toBe(HUB_URL);
    expect(env.GALAXY_SERVICE_ORDERING_API_URL).toBe(
      `${SERVICE_ORDERING_API_URL}/tmf-api/serviceOrderingManagement/v5`,
    );
    expect(env.GALAXY_PRODUCT_ORDERING_API_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    expect(env.GALAXY_SERVICE_CATALOG_API_URL).toBe(
      `${SERVICE_CATALOG_API_URL}/tmf-api/serviceCatalogManagement/v5`,
    );
    // The qualified alias ARN (unqualified fails for durable functions) —
    // renders as a Ref to the live alias.
    expect(env.GALAXY_PLAN_ITEM_FUNCTION_ARN).toEqual(
      JSON.parse(planItemAliasRefToken()),
    );
    // The queue path runs no JWT/Cedar step.
    expect(env.GALAXY_AUTH_ISSUER).toBeUndefined();
    expect(env.GALAXY_VP_POLICY_STORE_ID).toBeUndefined();
  });

  test('the sweeper role: DSQL + alias invoke + scoped secret ONLY', () => {
    const policies = rolePoliciesJson('SweeperFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('lambda:InvokeFunction');
    expect(policies).toContain(planItemAliasRefToken());
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('SendDurableExecutionCallback');
  });

  test('the sweeper env: the plan-item alias ARN + the jeopardy risk threshold', () => {
    const env = envOfHandler('orchestration.sweeper.handler');
    expect(env.GALAXY_PLAN_ITEM_FUNCTION_ARN).toEqual(
      JSON.parse(planItemAliasRefToken()),
    );
    expect(env.GALAXY_JEOPARDY_RISK_THRESHOLD).toBe('0.2');
  });

  test('the migration role grants DSQL connect ONLY; the hub-registration role the scoped secret ONLY', () => {
    const migration = rolePoliciesJson('MigrationFunctionExecutionRole');
    expect(migration).toContain('dsql:DbConnect');
    expect(migration).toContain('dsql:DbConnectAdmin');
    expect(migration).not.toContain('secretsmanager:');
    expect(migration).not.toContain('sqs:');
    expect(migration).not.toContain('dynamodb:');
    expect(migration).not.toContain('verifiedpermissions:');

    const hubRegistration = rolePoliciesJson('HubRegistrationFunctionExecutionRole');
    expect(hubRegistration).toContain('secretsmanager:GetSecretValue');
    expect(hubRegistration).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/orchestration/m2m-client-secret',
    );
    expect(hubRegistration).not.toContain('dsql:');
    expect(hubRegistration).not.toContain('sqs:');
    expect(hubRegistration).not.toContain('dynamodb:');
    expect(hubRegistration).not.toContain('verifiedpermissions:');
  });

  test('NO events:PutEvents grant anywhere — publication goes through the hub boundary (ADR-0001)', () => {
    for (const doc of iamPolicyDocuments()) {
      expect(doc).not.toContain('events:PutEvents');
    }
  });
});

describe('OrchestrationStack — delivery queues + DLQs + ESMs (7.2, m-0919/m-1119, m-1253)', () => {
  const CONSUMER_IDS = ['orchestration-so', 'orchestration-po', 'orchestration-self'];

  test('the THREE delivery queues exist with the hub-derived names and maxReceiveCount 5', () => {
    const queues = synthOrchestration().findResources('AWS::SQS::Queue');
    for (const consumerId of CONSUMER_IDS) {
      const delivery = Object.values(queues).find(
        (q) =>
          (q.Properties as { QueueName?: string }).QueueName ===
          `galaxy-eventhub-${consumerId}`,
      );
      expect(delivery).toBeDefined();
      const redrive = (delivery!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
        .RedrivePolicy;
      expect(redrive).toBeDefined();
      expect(redrive!.maxReceiveCount).toBe(5);
      const dlq = Object.values(queues).find(
        (q) =>
          (q.Properties as { QueueName?: string }).QueueName ===
          `galaxy-eventhub-${consumerId}-dlq`,
      );
      expect(dlq).toBeDefined();
    }
    // The legacy single-consumer queue is GONE (replaced by the three).
    const legacy = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-eventhub-orchestration',
    );
    expect(legacy).toBeUndefined();
    // Exactly three delivery queues + three DLQs.
    expect(Object.keys(queues)).toHaveLength(6);
  });

  test('each delivery queue policy allows SendMessage ONLY from EventBridge (same account, TLS)', () => {
    const queuePolicies = synthOrchestration().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    const allows = docs.filter(
      (d) => d.includes('sqs:SendMessage') && d.includes('events.amazonaws.com'),
    );
    // One EventBridge-only allow per delivery queue (the producer-trust
    // invariant holds for EACH queue).
    expect(allows).toHaveLength(3);
    for (const allow of allows) {
      expect(allow).toContain('aws:SourceAccount');
      expect(allow).toContain('123456789012');
    }
  });

  test('each delivery queue enforces SSL-only (the producer-trust invariant)', () => {
    const queuePolicies = synthOrchestration().findResources('AWS::SQS::QueuePolicy');
    const docs = Object.values(queuePolicies).map((p) =>
      JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
    );
    const denies = docs.filter(
      (d) => d.includes('"Deny"') && d.includes('aws:SecureTransport'),
    );
    expect(denies).toHaveLength(3);
  });

  test('THREE ESMs consume the three delivery queues, each batch 10 + ReportBatchItemFailures', () => {
    const esms = synthOrchestration().findResources('AWS::Lambda::EventSourceMapping');
    const entries = Object.values(esms);
    expect(entries).toHaveLength(3);
    const coordinatorId = functionIdOfHandler('orchestration.coordinator.handler');
    const queueArns: string[] = [];
    for (const esm of entries) {
      const props = esm.Properties as {
        EventSourceArn?: unknown;
        BatchSize?: number;
        FunctionResponseTypes?: string[];
        FunctionName?: unknown;
      };
      expect(props.BatchSize).toBe(10);
      expect(props.FunctionResponseTypes).toContain('ReportBatchItemFailures');
      // One ESM per delivery queue (distinct queue ARNs).
      const arn = JSON.stringify(props.EventSourceArn);
      expect(arn).toContain('Fn::GetAtt');
      queueArns.push(arn);
      // All three target the SAME coordinator function.
      expect(JSON.stringify(props.FunctionName)).toContain(coordinatorId);
    }
    expect(new Set(queueArns).size).toBe(3);
  });
});

describe('OrchestrationStack — Cedar policies (7.2, board m-1143, TM-ORCH-05)', () => {
  test('the five client-id-pinned policies exist with the name/ prefix', () => {
    const names = cedarPolicies().map((p) => p.name);
    expect(names).toHaveLength(5);
    for (const name of names) {
      expect(name).toMatch(/^name\/orchestration/);
    }
  });

  test('orchestrationRegisterHub grants the M2M client registerHub (deploy-time registration)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/orchestrationRegisterHub');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('registerHub');
    expect(policy!.statementJson).toContain(M2M_CLIENT_ID);
  });

  test('orchestrationHubLegacyCleanup grants listHub + unregisterHub (the m-1253 legacy retire)', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/orchestrationHubLegacyCleanup');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('listHub');
    expect(policy!.statementJson).toContain('unregisterHub');
    // The named-Client form (TM-ORCH-05): pinned to the orchestration M2M
    // client, never a blanket principal.
    expect(policy!.statementJson).toContain(`Client::\\"${M2M_CLIENT_ID}\\"`);
    expect(policy!.statementJson).not.toContain('principal is Client');
  });

  test('orchestrationPublishBinding pins the publisher to sourceComponent "orchestration"', () => {
    const policy = cedarPolicies().find((p) => p.name === 'name/orchestrationPublishBinding');
    expect(policy).toBeDefined();
    expect(policy!.statementJson).toContain('publishEvent');
    expect(policy!.statementJson).toContain('sourceComponent == \\"orchestration\\"');
    expect(policy!.statementJson).toContain(M2M_CLIENT_ID);
  });

  test('TM-ORCH-05: the report grants are named-Client permits, NEVER a blanket principal is Client', () => {
    const serviceOrder = cedarPolicies().find(
      (p) => p.name === 'name/orchestrationServiceOrderReport',
    );
    const productOrder = cedarPolicies().find(
      (p) => p.name === 'name/orchestrationProductOrderReport',
    );
    expect(serviceOrder).toBeDefined();
    expect(productOrder).toBeDefined();
    expect(serviceOrder!.statementJson).toContain('manageServiceOrder');
    expect(productOrder!.statementJson).toContain('manageProductOrder');
    for (const policy of [serviceOrder!, productOrder!]) {
      // The named-Client form: principal == Client::<orchestration m2m id>.
      expect(policy.statementJson).toContain(`Client::\\"${M2M_CLIENT_ID}\\"`);
      // NEVER a blanket principal is Client (the project-management T14
      // precedent; the test pins the form — task 8.3(e) re-pins it).
      expect(policy.statementJson).not.toContain('principal is Client');
    }
  });
});

describe('OrchestrationStack — HTTP API, custom resources, schedule and outputs (7.2)', () => {
  test('the single proxy route covers ANY /tmf-api/processFlowManagement/v4/{proxy+}', () => {
    const routes = synthOrchestration().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /tmf-api/processFlowManagement/v4/{proxy+}');
  });

  test('the stage throttle is set explicitly and the authorizer seam is unset (handler-side auth)', () => {
    synthOrchestration().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
    expect(synthOrchestration().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthOrchestration().findResources('AWS::Lambda::Url')).toEqual({});
  });

  test('the migrations custom resource is created (Custom::GalaxyOrchestrationMigrations)', () => {
    synthOrchestration().hasResourceProperties('Custom::GalaxyOrchestrationMigrations', {});
  });

  test('the hub-registration custom resource carries the THREE registrations with DISTINCT consumer_ids (m-1253)', () => {
    const resources = synthOrchestration().findResources('Custom::GalaxyOrchestrationHubRegistration');
    const [resource] = Object.values(resources);
    expect(resource).toBeDefined();
    const props = resource.Properties as {
      Registrations?: string;
      LegacyConsumerIds?: string;
    };
    expect(props.Registrations).toBeDefined();
    const registrations = JSON.parse(props.Registrations!);
    expect(registrations).toHaveLength(3);
    expect(registrations.map((r: { query: string }) => r.query)).toEqual([
      'component=service-ordering',
      'component=product-ordering',
      'component=orchestration',
    ]);
    // DISTINCT callbacks/consumer_ids — the m-1253 fix (one consumer cannot
    // hold three queries; the hub enforces one active registration per
    // consumer, migration 0008).
    expect(registrations.map((r: { callback: string }) => r.callback)).toEqual([
      'sqs:orchestration-so',
      'sqs:orchestration-po',
      'sqs:orchestration-self',
    ]);
    // The superseded single-consumer registration is retired at deploy.
    expect(JSON.parse(props.LegacyConsumerIds!)).toEqual(['orchestration']);
  });

  test('the deploy-time coordinator warm-up custom resource is created (m-1281)', () => {
    synthOrchestration().hasResourceProperties('Custom::GalaxyOrchestrationWarmup', {});
  });

  test('the warm-up Lambda invokes ONLY the coordinator (least privilege)', () => {
    const warmupId = functionIdOfHandler('galaxy_orchestration_warmup.handler.lambda_handler');
    // The warm-up env carries the coordinator ARN it invokes (an empty batch) —
    // rendered as Fn::GetAtt to the coordinator function.
    const env = envOfHandler('galaxy_orchestration_warmup.handler.lambda_handler');
    expect(JSON.stringify(env.GALAXY_COORDINATOR_FUNCTION_ARN)).toContain('Fn::GetAtt');
    // The warm-up role grants lambda:InvokeFunction on the coordinator ONLY —
    // no SQS, no DSQL, no Secrets Manager, no VP.
    const policies = rolePoliciesJson('WarmupFunctionExecutionRole');
    expect(policies).toContain('lambda:InvokeFunction');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('dsql:');
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(warmupId).toBeDefined();
  });

  test('the sweeper is scheduled at rate(5 minutes) targeting the sweeper Lambda', () => {
    const schedules = Object.values(
      synthOrchestration().findResources('AWS::Scheduler::Schedule'),
    );
    expect(schedules).toHaveLength(1);
    const scheduleExpression = (
      schedules[0].Properties as { ScheduleExpression?: string; ScheduleExpressionRationale?: string }
    ).ScheduleExpression;
    expect(String(scheduleExpression)).toContain('rate(5 minutes)');
  });

  test('the outputs are ApiEndpoint, DeliveryQueueUrls and PlanItemFunctionArn', () => {
    const template = synthOrchestration().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(3);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('DeliveryQueueUrls');
    expect(keys).toContain('PlanItemFunctionArn');
    // The PlanItemFunctionArn output is the function ARN (the TM-ORCH-03
    // grant target) — an Fn::GetAtt to the plan-item function, whose
    // explicit functionName makes the deployed ARN deterministic (the
    // IntegrationHub grant builds the same ARN as a string).
    expect(JSON.stringify(outputs['PlanItemFunctionArn']?.Value)).toBe(
      planItemFunctionArnToken(),
    );
  });
});

describe('OrchestrationStack — scheduling defaults seed, SSM grants and env (add-four-date-model 5.2, ADR-0039)', () => {
  const PARAMETER_NAME = '/galaxy/dev/platform/scheduling-defaults';
  const PARAMETER_ARN =
    `arn:aws:ssm:us-east-2:123456789012:parameter${PARAMETER_NAME}`;
  const SEED_HANDLER = 'galaxy_orchestration_scheduling_defaults_seed.handler.lambda_handler';
  const SHIPPED_DEFAULTS = { defaultLeadTimeDays: 14, atRiskWindowDays: 0 };

  /** The statement's actions as an array (CDK renders a single action as a
   * one-element array). */
  function actionsOf(statement: Record<string, unknown>): string[] {
    const action = statement.Action;
    return Array.isArray(action) ? (action as string[]) : [action as string];
  }

  /** The parsed inline policy statements of the role whose logical ID contains
   * the given fragment. */
  function statementsOf(logicalIdFragment: string): Array<Record<string, unknown>> {
    const doc = JSON.parse(rolePoliciesJson(logicalIdFragment)) as {
      Statement: Array<Record<string, unknown>>;
    };
    return doc.Statement;
  }

  /** The ssm:* statements of the role whose logical ID contains the fragment. */
  function ssmStatementsOf(logicalIdFragment: string): Array<Record<string, unknown>> {
    return statementsOf(logicalIdFragment).filter((s) =>
      actionsOf(s).some((a) => a.startsWith('ssm:')),
    );
  }

  test('the parameter is seeded create-once by a CR with the shipped defaults; no CDK-managed SSM parameter', () => {
    const template = synthOrchestration();
    // ADR-0039 / the RC-PD-1 precedent: NOT a CDK-managed AWS::SSM::Parameter —
    // a template-managed value would be drift-corrected on every deploy,
    // reverting an operator edit. The seed CR creates it only when absent.
    expect(template.findResources('AWS::SSM::Parameter')).toEqual({});
    const seeds = template.findResources('Custom::GalaxyOrchestrationSchedulingDefaultsSeed');
    const entries = Object.values(seeds);
    expect(entries).toHaveLength(1);
    const props = entries[0].Properties as {
      ParameterName?: string;
      DefaultValue?: string;
      contentHash?: string;
    };
    expect(props.ParameterName).toBe(PARAMETER_NAME);
    expect(JSON.parse(props.DefaultValue ?? '{}')).toEqual(SHIPPED_DEFAULTS);
    // The content trigger re-fires the CR on a bundled-handler change; the
    // Update branch is a deliberate no-op (seed-once), so it never overwrites.
    expect(props.contentHash).toMatch(/^[0-9a-f]{16}$/);
    // The seed function's env carries the same parameter name + defaults (the
    // handler's fallback path).
    const env = envOfHandler(SEED_HANDLER);
    expect(env.SCHEDULING_DEFAULTS_PARAMETER).toBe(PARAMETER_NAME);
    expect(JSON.parse(String(env.SCHEDULING_DEFAULTS_DEFAULT))).toEqual(SHIPPED_DEFAULTS);
  });

  test('the seed handler is create-only: ParameterNotFound guard, no overwrite anywhere, Update no-op', () => {
    // Source-level pin of the seed-once guarantee (the behavioural half lives
    // in the lambda package's pytest suite): the handler branches on
    // ParameterNotFound, deletes on Delete, and NEVER passes an overwrite flag
    // to put_parameter.
    const handlerSrc = fs.readFileSync(
      path.join(
        __dirname,
        '..',
        'lambda',
        'orchestration-scheduling-defaults-seed',
        'src',
        'galaxy_orchestration_scheduling_defaults_seed',
        'handler.py',
      ),
      'utf8',
    );
    expect(handlerSrc).toContain('ParameterNotFound');
    expect(handlerSrc).toContain('put_parameter');
    expect(handlerSrc).toContain('delete_parameter');
    expect(handlerSrc).not.toMatch(/overwrite\s*=\s*True/i);
    expect(handlerSrc).toMatch(/Update is a no-op/);
  });

  test('the seed CR role grants Get/Put/DeleteParameter scoped to the EXACT parameter ARN (no wildcard)', () => {
    const ssm = ssmStatementsOf('SchedulingDefaultsSeedFunctionExecutionRole');
    expect(ssm).toHaveLength(1);
    expect(actionsOf(ssm[0]).sort()).toEqual([
      'ssm:DeleteParameter',
      'ssm:GetParameter',
      'ssm:PutParameter',
    ]);
    const resource = JSON.stringify(ssm[0].Resource);
    expect(resource).toContain(PARAMETER_ARN);
    expect(resource).not.toContain('*');
    // The parameter ARN is in us-east-2 (AGENTS.md §7).
    expect(PARAMETER_ARN).toContain('arn:aws:ssm:us-east-2:123456789012:parameter');
  });

  test('the coordinator role grants ssm:GetParameter on the EXACT parameter ARN only', () => {
    const ssm = ssmStatementsOf('CoordinatorFunctionExecutionRole');
    expect(ssm).toHaveLength(1);
    expect(actionsOf(ssm[0])).toEqual(['ssm:GetParameter']);
    const resource = JSON.stringify(ssm[0].Resource);
    expect(resource).toContain(PARAMETER_ARN);
    expect(resource).not.toContain('*');
    // Read-only: no write or delete verb on the coordinator role.
    const policies = rolePoliciesJson('CoordinatorFunctionExecutionRole');
    expect(policies).not.toContain('ssm:PutParameter');
    expect(policies).not.toContain('ssm:DeleteParameter');
    expect(policies).not.toContain('ssm:*');
  });

  test('the sweeper role grants ssm:GetParameter on the EXACT parameter ARN only', () => {
    const ssm = ssmStatementsOf('SweeperFunctionExecutionRole');
    expect(ssm).toHaveLength(1);
    expect(actionsOf(ssm[0])).toEqual(['ssm:GetParameter']);
    const resource = JSON.stringify(ssm[0].Resource);
    expect(resource).toContain(PARAMETER_ARN);
    expect(resource).not.toContain('*');
    // Read-only: no write or delete verb on the sweeper role.
    const policies = rolePoliciesJson('SweeperFunctionExecutionRole');
    expect(policies).not.toContain('ssm:PutParameter');
    expect(policies).not.toContain('ssm:DeleteParameter');
    expect(policies).not.toContain('ssm:*');
  });

  test('ONLY the seed CR role holds ssm:PutParameter on the parameter ARN — no execution role does (advisory A-2)', () => {
    const policies = synthOrchestration().findResources('AWS::IAM::Policy');
    const putHolders = Object.entries(policies)
      .filter(([, p]) =>
        JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument).includes(
          'ssm:PutParameter',
        ),
      )
      .map(([id]) => id);
    expect(putHolders).toHaveLength(1);
    expect(putHolders[0]).toContain('SchedulingDefaultsSeedFunctionExecutionRole');
    // No other inline policy anywhere writes the parameter.
    for (const [id, p] of Object.entries(policies)) {
      if (id === putHolders[0]) continue;
      expect(
        JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
      ).not.toContain('ssm:PutParameter');
    }
    // No AWS-managed policy mentions the write verb either.
    const managed = synthOrchestration().findResources('AWS::IAM::ManagedPolicy');
    for (const policy of Object.values(managed)) {
      expect(JSON.stringify(policy.Properties)).not.toContain('ssm:PutParameter');
    }
    // And the ONLY ssm:* grants in the stack are the seed role's
    // Get/Put/Delete + the coordinator/sweeper/router read-only GetParameter,
    // all on the exact parameter ARN (no wildcard, no other SSM parameter).
    const ssmDocs = Object.values(policies)
      .map((p) => JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument))
      .filter((doc) => doc.includes('ssm:'));
    for (const doc of ssmDocs) {
      expect(doc).not.toContain('parameter/*');
      expect(doc).not.toContain('arn:aws:ssm:us-east-2:123456789012:parameter*');
    }
    expect(ssmDocs).toHaveLength(4); // seed, coordinator, sweeper, router (CR-1)
  });

  test('the coordinator env carries the scheduling-defaults parameter and TTL', () => {
    const env = envOfHandler('orchestration.coordinator.handler');
    expect(env.SCHEDULING_DEFAULTS_PARAMETER).toBe(PARAMETER_NAME);
    expect(env.SCHEDULING_DEFAULTS_TTL_SECONDS).toBe('30');
  });

  test('the sweeper env carries the scheduling-defaults vars + the product-ordering base URL; schedule and threshold kept', () => {
    const env = envOfHandler('orchestration.sweeper.handler');
    expect(env.SCHEDULING_DEFAULTS_PARAMETER).toBe(PARAMETER_NAME);
    expect(env.SCHEDULING_DEFAULTS_TTL_SECONDS).toBe('30');
    expect(env.PRODUCT_ORDERING_BASE_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    // The delivered tuning constant and 5-minute cadence stay unchanged.
    expect(env.GALAXY_JEOPARDY_RISK_THRESHOLD).toBe('0.2');
    const schedules = Object.values(synthOrchestration().findResources('AWS::Scheduler::Schedule'));
    expect(schedules).toHaveLength(1);
    const expression = (
      schedules[0].Properties as { ScheduleExpression?: string }
    ).ScheduleExpression;
    expect(String(expression)).toContain('rate(5 minutes)');
  });

  test('the sync plan-building trigger path is wired (CR-1): router env, role and route cover POST /planBuildingTrigger', () => {
    const template = synthOrchestration();
    // The router serves POST /planBuildingTrigger -> commands.trigger_plan_building
    // -> plan_builder (which reads the product order) and the read/command
    // paths that call get_scheduling_defaults. Its env and role must carry
    // both dependencies, mirroring the coordinator's product-ordering URL.
    const env = envOfHandler('orchestration.router.handler');
    expect(env.GALAXY_PRODUCT_ORDERING_API_URL).toBe(
      `${PRODUCT_ORDERING_API_URL}/tmf-api/productOrderingManagement/v5`,
    );
    expect(env.SCHEDULING_DEFAULTS_PARAMETER).toBe(PARAMETER_NAME);
    expect(env.SCHEDULING_DEFAULTS_TTL_SECONDS).toBe('30');
    const ssm = ssmStatementsOf('RouterFunctionExecutionRole');
    expect(ssm).toHaveLength(1);
    expect(actionsOf(ssm[0])).toEqual(['ssm:GetParameter']);
    const resource = JSON.stringify(ssm[0].Resource);
    expect(resource).toContain(PARAMETER_ARN);
    expect(resource).not.toContain('*');
    // The proxy route accepts POST /planBuildingTrigger through the router.
    const routes = template.findResources('AWS::ApiGatewayV2::Route');
    const routeKeys = Object.values(routes).map(
      (r) => (r.Properties as { RouteKey?: string }).RouteKey,
    );
    expect(routeKeys).toContain('ANY /tmf-api/processFlowManagement/v4/{proxy+}');
    // The env names match what the service code reads on this path (source
    // pin): plan_builder reads the product order and scheduling defaults via
    // deps.py, reads/commands read the scheduling defaults, and the shared
    // reader reads the SCHEDULING_DEFAULTS_* env vars.
    const read = (rel: string) =>
      fs.readFileSync(path.join(__dirname, '..', '..', rel), 'utf8');
    const planBuilder = read('services/orchestration/src/orchestration/plan_builder.py');
    expect(planBuilder).toContain('deps.get_product_ordering_client()');
    expect(planBuilder).toContain('get_scheduling_defaults()');
    const readsSrc = read('services/orchestration/src/orchestration/reads.py');
    expect(readsSrc).toContain('get_scheduling_defaults');
    const commandsSrc = read('services/orchestration/src/orchestration/commands.py');
    expect(commandsSrc).toContain('get_scheduling_defaults');
    const depsSrc = read('services/orchestration/src/orchestration/deps.py');
    expect(depsSrc).toContain('GALAXY_PRODUCT_ORDERING_API_URL');
    const configSrc = read('packages/py-common/src/galaxy_common/scheduling_config.py');
    expect(configSrc).toContain('SCHEDULING_DEFAULTS_PARAMETER_ENV_VAR');
    expect(configSrc).toContain('SCHEDULING_DEFAULTS_TTL_SECONDS_ENV_VAR');
  });

  test('budgets: us-east-2 only, no VPC/NAT, no hourly-charged resource, required tags', () => {
    const template = synthOrchestration();
    const json = JSON.stringify(template.toJSON());
    // us-east-2 only: no ARN in the stack names another Region.
    expect(json).not.toMatch(/:(us-east-1|us-west-\d|eu-[a-z]+-\d|ap-[a-z]+-\d|sa-[a-z]+-\d):/);
    expect(PARAMETER_ARN).toContain('arn:aws:ssm:us-east-2:123456789012:parameter');
    // No VPC, NAT or any VPC-bound resource (AGENTS.md §7).
    for (const type of [
      'AWS::EC2::VPC',
      'AWS::EC2::Subnet',
      'AWS::EC2::NatGateway',
      'AWS::EC2::InternetGateway',
      'AWS::EC2::VPCEndpoint',
      'AWS::EC2::Instance',
    ]) {
      expect(template.findResources(type)).toEqual({});
    }
    // No hourly-charged resource: only serverless, usage-based services.
    const resources = template.toJSON().Resources as Record<string, { Type?: string }>;
    const hourly = Object.values(resources)
      .map((r) => r.Type ?? '')
      .filter((type) =>
        /^AWS::(EC2::(Instance|NatGateway|VPC|Subnet|TransitGateway|VPN|InternetGateway|AutoScaling|LaunchTemplate)|RDS::|ElastiCache::|ECS::|EKS::|MSK::|Kinesis::|AmazonMQ::|OpenSearchService::|Redshift::|Glue::|EMR::|FSx::|EFS::)/.test(
          type,
        ),
      );
    expect(hourly).toEqual([]);
    // Tags: every Lambda function carries project=galaxy, env=dev,
    // component=orchestration (AGENTS.md §7).
    const functions = template.findResources('AWS::Lambda::Function');
    for (const fn of Object.values(functions)) {
      const tags = (fn.Properties as { Tags?: Array<{ Key?: string; Value?: string }> }).Tags ?? [];
      expect(tags).toEqual(
        expect.arrayContaining([
          { Key: 'project', Value: 'galaxy' },
          { Key: 'env', Value: 'dev' },
          { Key: 'component', Value: 'orchestration' },
        ]),
      );
    }
  });
});