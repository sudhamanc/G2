import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { PartySimulatorStack } from '../lib/party-simulator-stack';

/**
 * Party simulator stack tests (add-party-account task 8.2; design › §8, D8).
 * Mirrors cpq-simulator-stack.test.ts: one synth in `beforeAll`, then asserts
 * the throttle/authorizer seam, the router env, the state-table shape, the
 * IAM grant lists (least privilege — DynamoDB on the state table ONLY; no
 * M2M, no DSQL, no VP, no VPC), the seed custom resource and the outputs.
 */

let cachedTemplate: Template | undefined;
let cachedStack: PartySimulatorStack | undefined;

function synthStack(): PartySimulatorStack {
  if (cachedStack) {
    return cachedStack;
  }
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-party-simulator-test-'));
  const app = new cdk.App({ outdir });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  cachedStack = new PartySimulatorStack(app, 'Galaxy-dev-PartySimulator', {
    env: { account: '123456789012', region: 'us-east-2' },
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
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

const API_HANDLER = 'party_simulator.router.handler';
const SEED_HANDLER = 'party_simulator.seed.lambda_handler';

function functionIdsByHandler(handlers: string[]): string[] {
  const functions = synth().findResources('AWS::Lambda::Function');
  return Object.entries(functions)
    .filter(([, f]) => handlers.includes((f.Properties as { Handler?: string }).Handler ?? ''))
    .map(([id]) => id);
}

function propsOfHandler(handler: string): {
  MemorySize?: number;
  Timeout?: number;
  Runtime?: string;
  Architectures?: string[];
  Environment?: { Variables?: Record<string, unknown> };
} {
  const ids = functionIdsByHandler([handler]);
  expect(ids).toHaveLength(1);
  return synth().findResources('AWS::Lambda::Function')[ids[0]].Properties as never;
}

function envOfHandler(handler: string): Record<string, unknown> {
  return propsOfHandler(handler).Environment?.Variables ?? {};
}

function iamPolicyDocs(): Array<{ doc: string }> {
  const policies = synth().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) => ({
    doc: JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument),
  }));
}

describe('PartySimulatorStack — API (8.2, D8)', () => {
  test('API is named galaxy-dev-party-simulator', () => {
    synth().hasResourceProperties('AWS::ApiGatewayV2::Api', { Name: 'galaxy-dev-party-simulator' });
  });

  test('stage throttle is explicit: rateLimit 100, burstLimit 50', () => {
    synth().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: { ThrottlingRateLimit: 100, ThrottlingBurstLimit: 50 },
    });
  });

  test('authorizer seam unset (handler-side auth, D8) and no function URLs', () => {
    expect(synth().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
    expect(synth().findResources('AWS::Lambda::Url')).toEqual({});
  });

  test('one root proxy route ANY /{proxy+} covers the data + control paths', () => {
    const routes = Object.values(synth().findResources('AWS::ApiGatewayV2::Route')).map(
      (r) => (r.Properties as { RouteKey?: string }).RouteKey,
    );
    expect(routes).toEqual(['ANY /{proxy+}']);
  });
});

describe('PartySimulatorStack — Lambda configuration (8.2)', () => {
  test('router Lambda is 512 MB / 60 s on python3.13 arm64', () => {
    const props = propsOfHandler(API_HANDLER);
    expect(props.MemorySize).toBe(512);
    expect(props.Timeout).toBe(60);
    expect(props.Runtime).toBe('python3.13');
    expect(props.Architectures).toEqual(['arm64']);
  });

  test('router env per the design §8; no M2M, no secrets', () => {
    const env = envOfHandler(API_HANDLER);
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // The control-API audience is the PKCE web client (human admins), NOT an
    // M2M client (D8 — the simulator makes no outbound calls).
    expect(env.GALAXY_AUTH_AUDIENCE).toBe('web-client-id-1234');
    expect(env.PARTY_STATE_TABLE_NAME).toBe('party-simulator-state');
    // No M2M identity of any kind (D8).
    expect(env.GALAXY_M2M_CLIENT_ID).toBeUndefined();
    expect(env.GALAXY_CPQ_M2M_CLIENT_ID).toBeUndefined();
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.POWERTOOLS_METRICS_NAMESPACE).toBe('Galaxy');
  });

  test('seed Lambda carries the state-table name only', () => {
    const env = envOfHandler(SEED_HANDLER);
    expect(env.PARTY_STATE_TABLE_NAME).toBe('party-simulator-state');
  });

  test('log groups retain 14 days', () => {
    const groups = Object.values(synth().findResources('AWS::Logs::LogGroup'));
    expect(groups.length).toBeGreaterThanOrEqual(3);
    for (const g of groups) {
      expect((g.Properties as { RetentionInDays?: number }).RetentionInDays).toBe(14);
    }
  });
});

describe('PartySimulatorStack — state table (design §8)', () => {
  test('on-demand table party-simulator-state with PK pk / SK sk', () => {
    const tables = synth().findResources('AWS::DynamoDB::Table');
    const table = Object.values(tables).find(
      (t) => (t.Properties as { TableName?: string }).TableName === 'party-simulator-state',
    );
    expect(table).toBeDefined();
    const props = table!.Properties as {
      BillingMode?: string;
      KeySchema?: Array<{ AttributeName: string; KeyType: string }>;
      TimeToLiveSpecification?: unknown;
    };
    expect(props.BillingMode).toBe('PAY_PER_REQUEST');
    expect(props.KeySchema).toEqual([
      { AttributeName: 'pk', KeyType: 'HASH' },
      { AttributeName: 'sk', KeyType: 'RANGE' },
    ]);
    // No TTL: the design's state table carries no TTL column (reset =
    // delete-and-reseed).
    expect(props.TimeToLiveSpecification).toBeUndefined();
  });

  test('GSI gsi1 on entity + created_at (the time-ordered listing index)', () => {
    const tables = synth().findResources('AWS::DynamoDB::Table');
    const gsi = Object.values(tables).flatMap((t) =>
      ((t.Properties as { GlobalSecondaryIndexes?: never[] }).GlobalSecondaryIndexes ?? []) as Array<{
        IndexName?: string;
        KeySchema?: Array<{ AttributeName: string; KeyType: string }>;
      }>,
    );
    const gsi1 = gsi.find((g) => g.IndexName === 'gsi1');
    expect(gsi1).toBeDefined();
    expect(gsi1!.KeySchema).toEqual([
      { AttributeName: 'entity', KeyType: 'HASH' },
      { AttributeName: 'created_at', KeyType: 'RANGE' },
    ]);
  });
});

describe('PartySimulatorStack — seed custom resource (design §8)', () => {
  test('Custom::GalaxyPartySimulatorSeed is wired to the seed provider', () => {
    const seeds = synth().findResources('Custom::GalaxyPartySimulatorSeed');
    expect(Object.keys(seeds)).toHaveLength(1);
  });

  test('the seed handler is the CFN wrapper around the seed', () => {
    expect(functionIdsByHandler([SEED_HANDLER])).toHaveLength(1);
  });
});

describe('PartySimulatorStack — IAM grants (8.2, least privilege)', () => {
  test('API role grants the five DynamoDB verbs on the state table + its indexes', () => {
    const ddb = iamPolicyDocs().find(
      ({ doc }) => doc.includes('dynamodb:GetItem') && doc.includes('table/party-simulator-state'),
    );
    expect(ddb).toBeDefined();
    for (const verb of ['GetItem', 'PutItem', 'UpdateItem', 'Query', 'DeleteItem']) {
      expect(ddb!.doc).toContain(`dynamodb:${verb}`);
    }
    expect(ddb!.doc).toContain('table/party-simulator-state/index/*');
  });

  test('seed role grants get-or-create verbs only (GetItem + PutItem) on the state table', () => {
    // The seed function's role is the one with GetItem/PutItem but WITHOUT
    // DeleteItem (the seed never deletes) and WITHOUT UpdateItem/Query.
    const seedDocs = iamPolicyDocs().filter(
      ({ doc }) =>
        doc.includes('dynamodb:GetItem') &&
        doc.includes('table/party-simulator-state') &&
        !doc.includes('dynamodb:DeleteItem'),
    );
    expect(seedDocs).toHaveLength(1);
    for (const verb of ['GetItem', 'PutItem']) {
      expect(seedDocs[0].doc).toContain(`dynamodb:${verb}`);
    }
    expect(seedDocs[0].doc).not.toContain('dynamodb:UpdateItem');
    expect(seedDocs[0].doc).not.toContain('dynamodb:Query');
  });

  test('NO Secrets Manager / DSQL / Verified Permissions / SQS / events grants (D8)', () => {
    // No M2M client (the simulator makes no outbound calls), no DSQL, no VP,
    // no SQS, no bus publish — the simulator's only grant is DynamoDB on its
    // own state table.
    for (const { doc } of iamPolicyDocs()) {
      expect(doc).not.toContain('secretsmanager:');
      expect(doc).not.toContain('dsql:');
      expect(doc).not.toContain('verifiedpermissions:');
      expect(doc).not.toContain('sqs:');
      expect(doc).not.toContain('events:');
    }
  });
});

describe('PartySimulatorStack — outputs', () => {
  test('ApiEndpoint and StateTableName are the outputs', () => {
    const template = synth().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(2);
    const json = JSON.stringify(outputs);
    expect(json).toContain('ApiEndpoint');
    expect(json).toContain('StateTableName');
    expect(json).toContain('party-simulator-state');
  });

  test('the public property is a deploy-time token (resolved by CloudFormation)', () => {
    const stack = synthStack();
    expect(stack.apiEndpoint).not.toBe('');
    const json = JSON.stringify(synth().toJSON().Outputs ?? {});
    expect(json).toContain('Fn::GetAtt');
  });
});