import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { FulfillmentSimulatorStack } from '../lib/fulfillment-simulator-stack';
import { findWorkspaceLibrarySrcs } from '../lib/constructs/galaxy-python-function';

/**
 * Fulfillment-simulator stack tests (add-fulfillment-simulators tasks 7.1/7.2;
 * design › §9/§15/§16). The ONE parameterized stack class is instantiated
 * twice (Cosmos + OSO), then asserted via Template.fromStack. Synth stages
 * the Lambda assets (uv local bundling), so the templates are synthesized
 * once in `beforeAll` and reused.
 *
 * Coverage (task 7.2's verify clause):
 *  - the env/grant SPLIT assertions (design › §15): the router role reads
 *    the api-key secret ONLY and never the callback-hmac secret; the
 *    dispatcher role reads the callback-hmac secret ONLY and never the
 *    api-key or any receiver secret; the seed role is GetItem+PutItem only;
 *  - the scoped secret paths (the per-simulator api-key + the hub-managed
 *    registry callback-hmac namespace);
 *  - the env vars per design › §16 (router / dispatcher / seed);
 *  - the state table (on-demand + TTL + the two GSIs), the callback queue +
 *    DLQ + ESM, the backstop schedule, the API (route, no authorizer,
 *    throttle) and the outputs;
 *  - the BUNDLING PARITY check (HLD D1 shared-core risk):
 *    `findWorkspaceLibrarySrcs` includes `packages/fulfillment-core/src`
 *    for BOTH simulator entries (the full `UvLocalBundling.tryBundle`
 *    assertion lives in the tagged pytest
 *    `tests/integration/test_fulfillment_simulator_bundling.py`).
 */

const REPO_ROOT = path.resolve(__dirname, '..', '..');

let cosmosTemplate: Template | undefined;
let osoTemplate: Template | undefined;

function synthBoth(): { cosmos: Template; oso: Template } {
  if (cosmosTemplate && osoTemplate) {
    return { cosmos: cosmosTemplate, oso: osoTemplate };
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-fulfillment-simulator-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const cosmos = new FulfillmentSimulatorStack(app, 'Galaxy-dev-CosmosSimulator', {
    env: { account: '123456789012', region: 'us-east-2' },
    systemId: 'cosmos',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
  });
  const oso = new FulfillmentSimulatorStack(app, 'Galaxy-dev-OsoSimulator', {
    env: { account: '123456789012', region: 'us-east-2' },
    systemId: 'oso',
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
  });
  cosmosTemplate = Template.fromStack(cosmos);
  osoTemplate = Template.fromStack(oso);
  return { cosmos: cosmosTemplate, oso: osoTemplate };
}

// The Python Lambda bundles with uv (manylinux aarch64 wheels); two simulator
// assets are staged (one per stack — the three functions per stack share one
// asset hash), so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthBoth();
}, 600_000);

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(template: Template, handler: string): Record<string, unknown> {
  const functions = template.findResources('AWS::Lambda::Function');
  const ids = Object.entries(functions)
    .filter(([, f]) => (f.Properties as { Handler?: string }).Handler === handler)
    .map(([id]) => id);
  expect(ids).toHaveLength(1);
  return (
    (functions[ids[0]].Properties as { Environment?: { Variables?: Record<string, unknown> } })
      .Environment?.Variables ?? {}
  );
}

/** The inline policy document (as a JSON string) of the execution role whose
 * logical ID contains the given fragment. */
function rolePoliciesJson(template: Template, logicalIdFragment: string): string {
  const policies = template.findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

describe.each([
  ['cosmos', 'CosmosSimulator', 'cosmos-simulator'],
  ['oso', 'OsoSimulator', 'oso-simulator'],
] as const)('FulfillmentSimulatorStack — %s (7.1, design §9)', (sys, stackName, component) => {
  test('the state table is on-demand with TTL and the two GSIs', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    template.hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: `${sys}-simulator-state`,
      BillingMode: 'PAY_PER_REQUEST',
      TimeToLiveSpecification: { AttributeName: 'ttl', Enabled: true },
      GlobalSecondaryIndexes: [
        {
          IndexName: 'records-by-time',
          KeySchema: [
            { AttributeName: 'GSI1PK', KeyType: 'HASH' },
            { AttributeName: 'GSI1SK', KeyType: 'RANGE' },
          ],
        },
        {
          IndexName: 'callbacks-due',
          KeySchema: [
            { AttributeName: 'GSI2PK', KeyType: 'HASH' },
            { AttributeName: 'GSI2SK', KeyType: 'RANGE' },
          ],
        },
      ],
    });
  });

  test('the api-key secret and the hub-managed registry callback secret exist', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    template.hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: `galaxy/dev/${sys}-simulator/api-key`,
    });
    template.hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: `galaxy/dev/integration-hub/registry/${sys}/callback-hmac`,
    });
  });

  test('the callback queue + DLQ exist (maxReceiveCount 5) with the SSL-only deny', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const queues = template.findResources('AWS::SQS::Queue');
    const byName = new Map(
      Object.values(queues).map((q) => [
        (q.Properties as { QueueName?: string }).QueueName,
        q,
      ]),
    );
    expect(byName.has(`${sys}-simulator-callbacks`)).toBe(true);
    expect(byName.has(`${sys}-simulator-callbacks-dlq`)).toBe(true);
    // The main queue's redrive policy: maxReceiveCount 5 (the token targetArn
    // renders as an Fn::Join object, so assert on the serialized form).
    const mainQueue = JSON.stringify(byName.get(`${sys}-simulator-callbacks`));
    expect(mainQueue).toContain('maxReceiveCount');
    expect(mainQueue).toContain('5');
    // The SSL-only deny (SQS4 remediation) on the main queue.
    const policies = template.findResources('AWS::SQS::QueuePolicy');
    const all = JSON.stringify(Object.values(policies));
    expect(all).toContain('aws:SecureTransport');
  });

  test('the dispatcher ESM has batchSize 10 and the backstop schedule is rate(1 minute)', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    template.hasResourceProperties('AWS::Lambda::EventSourceMapping', { BatchSize: 10 });
    template.hasResourceProperties('AWS::Scheduler::Schedule', {
      ScheduleExpression: 'rate(1 minute)',
    });
  });

  test('the API has the proxy route, no authorizer, the explicit throttle, no function URLs', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const routes = template.findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /{proxy+}');
    expect(template.findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
    template.hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: { ThrottlingRateLimit: 100, ThrottlingBurstLimit: 50 },
    });
    expect(template.findResources('AWS::Lambda::Url')).toEqual({});
  });

  test('the seed custom resource is wired to the seed provider', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const capitalized = sys.charAt(0).toUpperCase() + sys.slice(1);
    const seeds = template.findResources(`Custom::Galaxy${capitalized}SimulatorSeed`);
    expect(Object.keys(seeds).length).toBe(1);
  });

  test('the stack has the documented outputs', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const outputs = template.toJSON().Outputs as Record<string, unknown>;
    expect(outputs).toHaveProperty('ApiEndpoint');
    expect(outputs).toHaveProperty('ApiFunctionRoleArn');
    expect(outputs).toHaveProperty('DispatcherFunctionRoleArn');
  });

  test('the router Lambda receives the design §16 env (and NOT the hmac secret)', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const env = envOfHandler(template, `${sys}_simulator.router.handler`);
    expect(env.SIM_STATE_TABLE_NAME).toBe(`${sys}-simulator-state`);
    expect(env.SIM_SYSTEM_ID).toBe(sys);
    // The api-key secret ARN (a Ref to the ApiKeySecret resource).
    expect(JSON.stringify(env.SIM_API_KEY_SECRET_ARN)).toContain('ApiKeySecret');
    // The fast-lane queue URL.
    expect(JSON.stringify(env.SIM_CALLBACK_QUEUE_URL)).toContain('CallbackQueue');
    // Handler-side JWT auth (the control API authenticates human admins).
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    expect(env.GALAXY_AUTH_AUDIENCE).toBe('web-client-id-1234');
    // SPLIT-SECRET: the router NEVER carries the callback-hmac secret.
    expect(env.SIM_CALLBACK_HMAC_SECRET_ARN).toBeUndefined();
  });

  test('the dispatcher Lambda receives the design §16 env (and NOT the api-key secret)', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const env = envOfHandler(template, `${sys}_simulator.dispatcher.handler`);
    expect(env.SIM_STATE_TABLE_NAME).toBe(`${sys}-simulator-state`);
    expect(env.SIM_SYSTEM_ID).toBe(sys);
    expect(env.SIM_MAX_DELIVERY_ATTEMPTS).toBe('5');
    // The registry callback-hmac secret ARN (a Ref to RegistryCallbackSecret).
    expect(JSON.stringify(env.SIM_CALLBACK_HMAC_SECRET_ARN)).toContain('RegistryCallbackSecret');
    // SPLIT-SECRET: the dispatcher NEVER carries the api-key secret.
    expect(env.SIM_API_KEY_SECRET_ARN).toBeUndefined();
  });

  test('the seed Lambda receives the design §16 env', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const env = envOfHandler(template, `${sys}_simulator.seed_function.lambda_handler`);
    expect(env.SIM_STATE_TABLE_NAME).toBe(`${sys}-simulator-state`);
    expect(env.SIM_SYSTEM_ID).toBe(sys);
  });

  test('SPLIT-SECRET grants (design §15): router = api-key only, dispatcher = hmac only', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const router = rolePoliciesJson(template, 'RouterFunctionExecutionRole');
    const dispatcher = rolePoliciesJson(template, 'DispatcherFunctionExecutionRole');
    const seed = rolePoliciesJson(template, 'SeedFunctionExecutionRole');

    // The router reads the api-key secret ONLY — never the callback-hmac
    // secret (it never signs), never any receiver secret.
    expect(router).toContain('secretsmanager:GetSecretValue');
    expect(router).toContain('ApiKeySecret');
    expect(router).not.toContain('RegistryCallbackSecret');
    expect(router).toContain('dynamodb:TransactWriteItems');
    // BatchWriteItem: the delivered history.reset deletes run items in chunks
    // of 25 via BatchWriteItem (store.py delete_run_items) — the design's §9
    // table named DeleteItem only; the deploy smoke (2026-12-23) caught the
    // AccessDeniedException. Pinned here so the grant cannot regress.
    expect(router).toContain('dynamodb:BatchWriteItem');
    expect(router).toContain('sqs:SendMessage');

    // The dispatcher reads the callback-hmac secret ONLY — never the api-key
    // secret, never any receiver secret (the hub/billing-bridge/
    // inventory-sync side owns those).
    expect(dispatcher).toContain('secretsmanager:GetSecretValue');
    expect(dispatcher).toContain('RegistryCallbackSecret');
    expect(dispatcher).not.toContain('ApiKeySecret');
    for (const receiver of [
      'billing-bridge',
      'inventory-sync',
      'nrm-simulator',
      'integration-hub-stub',
    ]) {
      expect(dispatcher).not.toContain(receiver);
    }
    // The dispatcher's DynamoDB verbs are read + mark only (no Put/Scan/Delete).
    expect(dispatcher).toContain('dynamodb:GetItem');
    expect(dispatcher).toContain('dynamodb:UpdateItem');
    expect(dispatcher).toContain('dynamodb:Query');
    expect(dispatcher).not.toContain('dynamodb:PutItem');
    expect(dispatcher).not.toContain('dynamodb:Scan');
    expect(dispatcher).not.toContain('dynamodb:DeleteItem');
    // SQS consume (the ESM grants) — no SendMessage.
    expect(dispatcher).toContain('sqs:ReceiveMessage');
    expect(dispatcher).toContain('sqs:DeleteMessage');
    expect(dispatcher).not.toContain('sqs:SendMessage');

    // The seed role is GetItem + PutItem ONLY (m-0227/RC-4).
    expect(seed).toContain('dynamodb:GetItem');
    expect(seed).toContain('dynamodb:PutItem');
    expect(seed).not.toContain('dynamodb:UpdateItem');
    expect(seed).not.toContain('dynamodb:Query');
    expect(seed).not.toContain('dynamodb:Scan');
    expect(seed).not.toContain('dynamodb:DeleteItem');
    expect(seed).not.toContain('secretsmanager:');
    expect(seed).not.toContain('sqs:');
  });

  test('no hub-event permissions anywhere (D10 — the simulators publish nothing)', () => {
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const policies = template.findResources('AWS::IAM::Policy');
    const all = JSON.stringify(Object.values(policies));
    expect(all).not.toContain('events:PutEvents');
    expect(all).not.toContain('dsql:');
    expect(all).not.toContain('verifiedpermissions:');
  });

  test('the component tag is the derived per-simulator value', () => {
    // Stack-level tags (project/env from the app + component from the stack)
    // are applied per resource by CDK — assert on the state table's tags.
    const template = sys === 'cosmos' ? synthBoth().cosmos : synthBoth().oso;
    const tables = template.findResources('AWS::DynamoDB::Table');
    const table = Object.values(tables)[0];
    const tags = (table.Properties as { Tags?: Array<{ Key: string; Value: string }> }).Tags ?? [];
    expect(tags).toEqual(
      expect.arrayContaining([
        { Key: 'project', Value: 'galaxy' },
        { Key: 'env', Value: 'dev' },
        { Key: 'component', Value: component },
      ]),
    );
  });
});

describe('FulfillmentSimulatorStack — bundling parity (7.2, HLD D1)', () => {
  test.each(['cosmos', 'oso'] as const)(
    'findWorkspaceLibrarySrcs(%s) includes packages/fulfillment-core/src',
    (sys) => {
      const entry = path.join(REPO_ROOT, 'simulators', sys);
      const coreSrc = path.join(REPO_ROOT, 'packages', 'fulfillment-core', 'src');
      const libSrcs = findWorkspaceLibrarySrcs(entry);
      expect(libSrcs).toContain(coreSrc);
      // The shared core ships alongside galaxy_common (the other workspace lib).
      expect(libSrcs).toContain(path.join(REPO_ROOT, 'packages', 'py-common', 'src'));
    },
  );
});