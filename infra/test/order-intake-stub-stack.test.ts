import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { OrderIntakeStubStack } from '../lib/order-intake-stub-stack';

/**
 * Order-intake stub stack tests (add-cpq-simulator task 6.3). Mirrors
 * service-catalog-stack.test.ts: one synth in `beforeAll`, then asserts the
 * audience (the simulator's client id), the cross-stack SQS grant, the queue +
 * DLQ + ESM, the orders-table shape and the outputs.
 */

let cachedTemplate: Template | undefined;
let cachedStack: OrderIntakeStubStack | undefined;

const SIMULATOR_ROLE_ARN =
  'arn:aws:iam::123456789012:role/Galaxy-dev-CpqSimulator-CpqSimulatorApiFunctionExecutionRole1A2B3C4D';

function synthStack(): OrderIntakeStubStack {
  if (cachedStack) {
    return cachedStack;
  }
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-order-intake-stub-test-'));
  const app = new cdk.App({ outdir });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  cachedStack = new OrderIntakeStubStack(app, 'Galaxy-dev-OrderIntakeStub', {
    env: { account: '123456789012', region: 'us-east-2' },
    userPoolId: 'user-pool-id-1234',
    cpqSimulatorClientId: 'cpq-m2m-id-5678',
    cpqSimulatorApiFunctionRoleArn: SIMULATOR_ROLE_ARN,
  });
  return cachedStack;
}

function synth(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  cachedTemplate = Template.fromStack(synthStack());
  return cachedTemplate;
}

beforeAll(() => {
  synth();
}, 300_000);

const INTAKE_HANDLER = 'stub_order_intake.router.handler';
const RECORDER_HANDLER = 'stub_order_intake.recorder.handler';

function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synth().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

function envOfHandler(handler: string): Record<string, unknown> {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  const props = synth().findResources('AWS::Lambda::Function')[ids[0]].Properties as {
    Environment?: { Variables?: Record<string, unknown> };
  };
  return props.Environment?.Variables ?? {};
}

function iamPolicyDocs(): string[] {
  const policies = synth().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) =>
    JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  );
}

describe('OrderIntakeStubStack — sync intake API (6.3)', () => {
  test('API is named galaxy-dev-order-intake-stub', () => {
    synth().hasResourceProperties('AWS::ApiGatewayV2::Api', { Name: 'galaxy-dev-order-intake-stub' });
  });

  test('stage throttle is explicit: rateLimit 100, burstLimit 50', () => {
    synth().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: { ThrottlingRateLimit: 100, ThrottlingBurstLimit: 50 },
    });
  });

  test('authorizer seam unset (handler-side M2M auth, T-10) and no function URLs', () => {
    expect(synth().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
    expect(synth().findResources('AWS::Lambda::Url')).toEqual({});
  });

  test('one proxy route ANY /tmf-api/productOrderingManagement/v5/{proxy+}', () => {
    const routes = Object.values(synth().findResources('AWS::ApiGatewayV2::Route')).map(
      (r) => (r.Properties as { RouteKey?: string }).RouteKey,
    );
    expect(routes).toEqual(['ANY /tmf-api/productOrderingManagement/v5/{proxy+}']);
  });
});

describe('OrderIntakeStubStack — Lambda configuration (6.3)', () => {
  test('intake Lambda audience is the simulator client id (T-10); no secrets', () => {
    const env = envOfHandler(INTAKE_HANDLER);
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    expect(env.GALAXY_AUTH_AUDIENCE).toBe('cpq-m2m-id-5678');
    expect(env.STUB_ORDERS_TABLE_NAME).toBe('stub-orders');
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
  });

  test('recorder Lambda carries the orders-table name only (no auth — SQS consumer)', () => {
    const env = envOfHandler(RECORDER_HANDLER);
    expect(env.STUB_ORDERS_TABLE_NAME).toBe('stub-orders');
    expect(env.GALAXY_AUTH_AUDIENCE).toBeUndefined();
  });

  test('log groups retain 14 days', () => {
    const groups = Object.values(synth().findResources('AWS::Logs::LogGroup'));
    expect(groups.length).toBeGreaterThanOrEqual(3);
    for (const g of groups) {
      expect((g.Properties as { RetentionInDays?: number }).RetentionInDays).toBe(14);
    }
  });
});

describe('OrderIntakeStubStack — orders table (design §2b)', () => {
  test('on-demand table stub-orders with PK pk / SK sk and TTL ttl', () => {
    synth().hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: 'stub-orders',
      BillingMode: 'PAY_PER_REQUEST',
      KeySchema: [
        { AttributeName: 'pk', KeyType: 'HASH' },
        { AttributeName: 'sk', KeyType: 'RANGE' },
      ],
      TimeToLiveSpecification: { AttributeName: 'ttl', Enabled: true },
    });
  });
});

describe('OrderIntakeStubStack — async queue + recorder (6.3)', () => {
  test('stub queue galaxy-order-intake-stub with a DLQ (maxReceiveCount 5)', () => {
    const queues = synth().findResources('AWS::SQS::Queue');
    const main = Object.values(queues).find(
      (q) => (q.Properties as { QueueName?: unknown }).QueueName === 'galaxy-order-intake-stub',
    );
    expect(main).toBeDefined();
    const redrivePolicy = (main!.Properties as { RedrivePolicy?: { maxReceiveCount: number } })
      .RedrivePolicy;
    expect(redrivePolicy).toBeDefined();
    expect(redrivePolicy!.maxReceiveCount).toBe(5);
  });

  test('the recorder is wired to the queue via an event source mapping', () => {
    const esms = synth().findResources('AWS::Lambda::EventSourceMapping');
    expect(Object.keys(esms)).toHaveLength(1);
    const esm = Object.values(esms)[0].Properties as {
      BatchSize?: number;
      FunctionResponseTypes?: string[];
    };
    expect(esm.BatchSize).toBe(1);
    expect(esm.FunctionResponseTypes).toContain('ReportBatchItemFailures');
  });
});

describe('OrderIntakeStubStack — cross-stack SQS grant (6.3, T-5)', () => {
  test('the simulator role is granted sqs:SendMessage on the stub queue ONLY', () => {
    // The cross-stack grant creates an IAM policy (in this stack) attached to
    // the imported simulator role, scoped to the stub queue's ARN (via
    // Fn::GetAtt to the queue resource) — never a wildcard.
    const queues = synth().findResources('AWS::SQS::Queue');
    const queueId = Object.entries(queues)
      .find(
        ([, q]) => (q.Properties as { QueueName?: string }).QueueName === 'galaxy-order-intake-stub',
      )![0];

    const policies = synth().findResources('AWS::IAM::Policy');
    const grant = Object.values(policies).find((p) => {
      const doc = JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument);
      return doc.includes('sqs:SendMessage');
    });
    expect(grant).toBeDefined();

    const props = grant!.Properties as {
      PolicyDocument: { Statement: Array<{ Action: unknown; Resource: unknown }> };
      Roles?: unknown;
    };
    const doc = JSON.stringify(props.PolicyDocument);

    // The grant targets the stub queue's ARN (Fn::GetAtt to the queue), not a
    // wildcard.
    expect(doc).toContain(`"${queueId}"`);
    expect(doc).toContain('Fn::GetAtt');
    expect(doc).not.toContain('"*"');

    // The grant is attached to the simulator's (imported) role — the role name
    // from the passed ARN appears in the policy's Roles.
    const roleName = SIMULATOR_ROLE_ARN.split('/').pop();
    expect(JSON.stringify(props.Roles)).toContain(roleName);
  });

  test('the grant is queue-scoped: no sqs:* or event-bus wildcard in any role', () => {
    for (const doc of iamPolicyDocs()) {
      expect(doc).not.toContain('sqs:*');
      expect(doc).not.toContain('events:PutEvents');
    }
  });
});

describe('OrderIntakeStubStack — IAM least privilege', () => {
  test('intake + recorder roles grant only GetItem/PutItem on the orders table', () => {
    const ddbDocs = iamPolicyDocs().filter((doc) => doc.includes('dynamodb:GetItem'));
    expect(ddbDocs).toHaveLength(2);
    for (const doc of ddbDocs) {
      expect(doc).toContain('table/stub-orders');
      expect(doc).not.toContain('dynamodb:DeleteItem');
      expect(doc).not.toContain('dynamodb:Query');
    }
  });
});

describe('OrderIntakeStubStack — outputs', () => {
  test('ApiEndpoint and QueueUrl are the outputs', () => {
    const template = synth().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(2);
    const json = JSON.stringify(outputs);
    expect(json).toContain('ApiEndpoint');
    expect(json).toContain('QueueUrl');
  });

  test('the public properties are deploy-time tokens', () => {
    const stack = synthStack();
    expect(stack.apiEndpoint).not.toBe('');
    expect(stack.queueUrl).not.toBe('');
  });
});