import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { CpqSimulatorStack } from '../lib/cpq-simulator-stack';

/**
 * CPQ simulator stack tests (add-cpq-simulator task 6.2). Mirrors
 * service-catalog-stack.test.ts: one synth in `beforeAll`, then asserts the
 * throttle/authorizer seam, the router timeout + env, the state-table shape,
 * the IAM grant lists (least privilege), the seed custom resource and the
 * outputs.
 */

let cachedTemplate: Template | undefined;
let cachedStack: CpqSimulatorStack | undefined;

const TOKEN_ENDPOINT = 'https://galaxy-dev-users.auth.us-east-2.amazoncognito.com/oauth2/token';

function synthStack(): CpqSimulatorStack {
  if (cachedStack) {
    return cachedStack;
  }
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-cpq-simulator-test-'));
  const app = new cdk.App({ outdir });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  cachedStack = new CpqSimulatorStack(app, 'Galaxy-dev-CpqSimulator', {
    env: { account: '123456789012', region: 'us-east-2' },
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
    authTokenEndpoint: TOKEN_ENDPOINT,
    cpqSimulatorClientId: 'cpq-m2m-id-5678',
    idempotencyTableName: 'galaxy-idempotency',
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

const API_HANDLER = 'cpq_simulator.router.handler';
const SEED_HANDLER = 'cpq_simulator.seed.lambda_handler';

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

function iamPolicyDocs(): Array<{ doc: string; statements: Array<{ Action: unknown; Resource: unknown }> }> {
  const policies = synth().findResources('AWS::IAM::Policy');
  return Object.values(policies).map((p) => {
    const document = (p.Properties as { PolicyDocument: { Statement: never[] } }).PolicyDocument;
    return { doc: JSON.stringify(document), statements: document.Statement };
  });
}

describe('CpqSimulatorStack — control API (6.2)', () => {
  test('API is named galaxy-dev-cpq-simulator', () => {
    synth().hasResourceProperties('AWS::ApiGatewayV2::Api', { Name: 'galaxy-dev-cpq-simulator' });
  });

  test('stage throttle is explicit: rateLimit 100, burstLimit 50 (T-9)', () => {
    synth().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: { ThrottlingRateLimit: 100, ThrottlingBurstLimit: 50 },
    });
  });

  test('authorizer seam unset (handler-side auth, D7) and no function URLs', () => {
    expect(synth().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
    expect(synth().findResources('AWS::Lambda::Url')).toEqual({});
  });

  test('two proxy routes: ANY /_sim/cpq/{proxy+} + ANY /tmf-api/agreementManagement/v5/{proxy+} (7.3)', () => {
    // add-intake-routing-and-agreement task 7.3 (design › Configuration): the
    // TMF651 agreement read surface is a SECOND route on the SAME API + Lambda
    // (the handler enforces X-Api-Key independently of the control surface's
    // admin JWT — threat-model build-verification point 5).
    const routes = Object.values(synth().findResources('AWS::ApiGatewayV2::Route')).map(
      (r) => (r.Properties as { RouteKey?: string }).RouteKey,
    );
    expect(routes.sort()).toEqual([
      'ANY /_sim/cpq/{proxy+}',
      'ANY /tmf-api/agreementManagement/v5/{proxy+}',
    ]);
  });
});

describe('CpqSimulatorStack — Lambda configuration (6.2)', () => {
  test('router Lambda is 512 MB / 300 s on python3.13 arm64 (design §5 budget)', () => {
    const props = propsOfHandler(API_HANDLER);
    expect(props.MemorySize).toBe(512);
    expect(props.Timeout).toBe(300);
    expect(props.Runtime).toBe('python3.13');
    expect(props.Architectures).toEqual(['arm64']);
  });

  test('router env per the design §6b Configuration table; no secrets', () => {
    const env = envOfHandler(API_HANDLER);
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    // The control-API audience is the PKCE web client (human admins), NOT the
    // M2M client (design §6b).
    expect(env.GALAXY_AUTH_AUDIENCE).toBe('web-client-id-1234');
    expect(env.GALAXY_AUTH_TOKEN_ENDPOINT).toBe(TOKEN_ENDPOINT);
    expect(env.CPQ_STATE_TABLE_NAME).toBe('cpq-simulator-state');
    expect(env.GALAXY_CPQ_M2M_CLIENT_ID).toBe('cpq-m2m-id-5678');
    expect(env.GALAXY_CPQ_M2M_SECRET_NAME).toBe('galaxy/dev/cpq-simulator/m2m-client-secret');
    // The shared idempotency table the delivered IdempotencyGateway persists
    // the control command's Idempotency-Key to (design › Two-layer
    // idempotency; threat model T-11 — the gateway is reused).
    expect(env.IDEMPOTENCY_TABLE_NAME).toBe('galaxy-idempotency');
    // The client SECRET is never an env var (Secrets Manager only).
    expect(env.GALAXY_CPQ_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.GALAXY_M2M_CLIENT_SECRET).toBeUndefined();
    expect(env.POWERTOOLS_METRICS_NAMESPACE).toBe('Galaxy');
  });

  test('seed Lambda carries the state-table name only', () => {
    const env = envOfHandler(SEED_HANDLER);
    expect(env.CPQ_STATE_TABLE_NAME).toBe('cpq-simulator-state');
  });

  test('log groups retain 14 days', () => {
    const groups = Object.values(synth().findResources('AWS::Logs::LogGroup'));
    expect(groups.length).toBeGreaterThanOrEqual(3);
    for (const g of groups) {
      expect((g.Properties as { RetentionInDays?: number }).RetentionInDays).toBe(14);
    }
  });
});

describe('CpqSimulatorStack — state table (design §2a)', () => {
  test('on-demand table cpq-simulator-state with PK pk / SK sk and TTL ttl', () => {
    synth().hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: 'cpq-simulator-state',
      BillingMode: 'PAY_PER_REQUEST',
      KeySchema: [
        { AttributeName: 'pk', KeyType: 'HASH' },
        { AttributeName: 'sk', KeyType: 'RANGE' },
      ],
      TimeToLiveSpecification: { AttributeName: 'ttl', Enabled: true },
    });
  });

  test('GSI gsi1 on entity + created_at (the time-ordered submission index)', () => {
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

describe('CpqSimulatorStack — seed custom resource (design §4)', () => {
  test('Custom::GalaxyCpqSimulatorSeed is wired to the seed provider', () => {
    const seeds = synth().findResources('Custom::GalaxyCpqSimulatorSeed');
    expect(Object.keys(seeds)).toHaveLength(1);
  });

  test('the seed handler is the CFN wrapper around seed_all', () => {
    expect(functionIdsByHandler([SEED_HANDLER])).toHaveLength(1);
  });
});

describe('CpqSimulatorStack — IAM grants (6.2, least privilege)', () => {
  test('API role grants the five DynamoDB verbs on the state table + its indexes', () => {
    const ddb = iamPolicyDocs().find(
      ({ doc }) => doc.includes('dynamodb:GetItem') && doc.includes('table/cpq-simulator-state'),
    );
    expect(ddb).toBeDefined();
    for (const verb of ['GetItem', 'PutItem', 'UpdateItem', 'Query', 'DeleteItem']) {
      expect(ddb!.doc).toContain(`dynamodb:${verb}`);
    }
    expect(ddb!.doc).toContain('table/cpq-simulator-state/index/*');
  });

  test('GetSecretValue only on the cpq-simulator secret path', () => {
    const matches = iamPolicyDocs().filter(({ doc }) => doc.includes('secretsmanager:'));
    expect(matches).toHaveLength(1);
    expect(matches[0].doc).toContain('secret:galaxy/dev/cpq-simulator/m2m-client-secret*');
    expect(matches[0].doc).toContain('secretsmanager:GetSecretValue');
    expect(matches[0].doc).not.toContain('secretsmanager:Create');
    expect(matches[0].doc).not.toContain('product-catalog');
    expect(matches[0].doc).not.toContain('service-catalog');
  });

  test('the agreement API-key secret is created with the delivered name (7.3)', () => {
    // add-intake-routing-and-agreement task 7.3 (design › Configuration): the
    // stack creates galaxy/dev/cpq-simulator/api-key (generated placeholder;
    // the registration script mirrors it into the hub-managed registry
    // namespace).
    synth().hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: 'galaxy/dev/cpq-simulator/api-key',
    });
  });

  test('the API role GetSecretValue on the API-key secret is scoped to its exact ARN — no wildcard (7.3, build-verification point 7)', () => {
    // Threat-model build-verification point 7: the new grant names the secret
    // created in this stack (Fn::GetAtt — the exact deploy-time ARN, which
    // resolves to the real ARN including Secrets Manager's random suffix).
    // No wildcard, no new execution role.
    const matches = iamPolicyDocs().filter(({ doc }) => doc.includes('secretsmanager:'));
    expect(matches).toHaveLength(1);
    const apiKeyStatements = matches[0].statements.filter((s) =>
      JSON.stringify(s.Resource).includes('ApiKeySecret'),
    );
    expect(apiKeyStatements).toHaveLength(1);
    expect(JSON.stringify(apiKeyStatements[0].Action)).toContain('secretsmanager:GetSecretValue');
    // The resource is the secret created in THIS stack (a Ref/GetAtt token
    // resolving to the exact deploy-time ARN) — no '*' anywhere in it.
    const resourceJson = JSON.stringify(apiKeyStatements[0].Resource);
    expect(resourceJson).toContain('ApiKeySecret');
    expect(resourceJson).not.toContain('*');
    // The grant is on the API function's role (no new execution role): the
    // same policy document carries the M2M + DynamoDB grants of that role.
    expect(matches[0].doc).toContain('dynamodb:GetItem');
  });

  test('events:PutEvents on the account+region event-bus/* (TM-CPQ-06)', () => {
    const events = iamPolicyDocs().find(({ doc }) => doc.includes('events:PutEvents'));
    expect(events).toBeDefined();
    expect(events!.doc).toContain('arn:aws:events:us-east-2:123456789012:event-bus/*');
  });

  test('NO sqs:SendMessage grant on the simulator role (the stub stack grants it, §6c)', () => {
    for (const { doc } of iamPolicyDocs()) {
      expect(doc).not.toContain('sqs:SendMessage');
    }
  });

  test('NO DSQL / Verified Permissions grants (the simulator has neither)', () => {
    for (const { doc } of iamPolicyDocs()) {
      expect(doc).not.toContain('dsql:');
      expect(doc).not.toContain('verifiedpermissions:');
    }
  });

  test('API role grants ALL FIVE idempotency verbs on the shared galaxy-idempotency table (T-11)', () => {
    // The delivered IdempotencyGateway persists the control command's
    // Idempotency-Key to the shared table (design › Two-layer idempotency;
    // threat model T-11 — the gateway is reused). ALL FIVE Powertools verbs
    // (the m-0015 lesson — a missing verb 500s with AccessDenied at deploy
    // smoke), copied verbatim from the product-catalog / identity grants.
    const idem = iamPolicyDocs().find(
      ({ doc }) => doc.includes('dynamodb:GetItem') && doc.includes('table/galaxy-idempotency'),
    );
    expect(idem).toBeDefined();
    for (const verb of ['GetItem', 'PutItem', 'UpdateItem', 'ConditionCheckItem', 'DeleteItem']) {
      expect(idem!.doc).toContain(`dynamodb:${verb}`);
    }
  });

  test('seed role grants get-or-create verbs only (GetItem + conditional PutItem) on the state table', () => {
    // The seed function's role is the one with GetItem/PutItem but WITHOUT
    // DeleteItem (the seed never deletes) and WITHOUT UpdateItem/Query (the
    // seed path is get_item + conditional put_item only — RC-4, least
    // privilege).
    const seedDocs = iamPolicyDocs().filter(
      ({ doc }) =>
        doc.includes('dynamodb:GetItem') &&
        doc.includes('table/cpq-simulator-state') &&
        !doc.includes('dynamodb:DeleteItem'),
    );
    expect(seedDocs).toHaveLength(1);
    for (const verb of ['GetItem', 'PutItem']) {
      expect(seedDocs[0].doc).toContain(`dynamodb:${verb}`);
    }
    expect(seedDocs[0].doc).not.toContain('dynamodb:UpdateItem');
    expect(seedDocs[0].doc).not.toContain('dynamodb:Query');
  });
});

describe('CpqSimulatorStack — outputs', () => {
  test('ApiEndpoint, StateTableName and ApiFunctionRoleArn are the outputs', () => {
    const template = synth().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(3);
    const json = JSON.stringify(outputs);
    expect(json).toContain('ApiEndpoint');
    expect(json).toContain('StateTableName');
    expect(json).toContain('ApiFunctionRoleArn');
    expect(json).toContain('cpq-simulator-state');
  });

  test('the public properties are deploy-time tokens (resolved by CloudFormation)', () => {
    const stack = synthStack();
    // Both are CFN tokens (Fn::GetAtt / Fn::GetAtt on the role); they must not
    // be plain literals — they only exist at deploy time.
    expect(stack.apiEndpoint).not.toBe('');
    expect(stack.apiFunctionRoleArn).not.toBe('');
    const json = JSON.stringify(synth().toJSON().Outputs ?? {});
    expect(json).toContain('Fn::GetAtt');
  });
});