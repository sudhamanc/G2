import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { InventorySimulatorStack } from '../lib/inventory-simulator-stack';

/**
 * Inventory-simulator stack tests (add-inventory-sync task 8.3; design › §9/§10).
 * The stack is instantiated with the Identity outputs it consumes (user pool id,
 * web client id), then asserted via Template.fromStack. Synth stages the Lambda
 * asset (uv local bundling), so the template is synthesized once in `beforeAll`
 * and reused.
 *
 * Coverage (task 8.3's verify clause):
 *  - the two secret NAMES — the simulator's API key and the hub-managed
 *    registry callback secret (TM-IS-01);
 *  - the scoped grants: the simulator role reads ONLY its API key + the
 *    registry callback secret, and NEVER the receiver secret
 *    `galaxy/dev/inventory-sync/callback-hmac*` (TM-IS-01 as built);
 *  - the env split (SIM_* vars, the registry callback secret ARN, no receiver
 *    secret ARN);
 *  - the state table (on-demand + TTL), the proxy route, the Scheduler-free
 *    shape (the simulator is not scheduled) and the outputs.
 */

// Synth once and reuse: the stack bundles one Python Lambda (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

function synthInventorySimulator(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-inventory-simulator-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new InventorySimulatorStack(app, 'Galaxy-dev-InventorySimulator', {
    env: { account: '123456789012', region: 'us-east-2' },
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The Python Lambda bundles with uv; a cold cache can be slow.
beforeAll(() => {
  synthInventorySimulator();
}, 300_000);

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const functions = synthInventorySimulator().findResources('AWS::Lambda::Function');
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
function rolePoliciesJson(logicalIdFragment: string): string {
  const policies = synthInventorySimulator().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

describe('InventorySimulatorStack — HTTP API (8.3)', () => {
  test('stage throttle is set explicitly: rateLimit 100, burstLimit 50', () => {
    synthInventorySimulator().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthInventorySimulator().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /{proxy+} (TMF paths + /_sim/inventory)', () => {
    const routes = synthInventorySimulator().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /{proxy+}');
  });
});

describe('InventorySimulatorStack — secrets + env (8.3, TM-IS-01)', () => {
  test('the API key and the hub-managed registry callback secrets are created with the documented names', () => {
    const secrets = synthInventorySimulator().findResources('AWS::SecretsManager::Secret');
    const names = Object.values(secrets).map((s) => (s.Properties as { Name?: string }).Name);
    expect(names).toContain('galaxy/dev/inventory-simulator/api-key');
    expect(names).toContain(
      'galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac',
    );
    // The RECEIVER secret is NOT created here (the InventorySync stack owns it).
    expect(names).not.toContain('galaxy/dev/inventory-sync/callback-hmac');
  });

  test('the simulator Lambda receives the SIM_* env vars and the registry callback secret ARN', () => {
    const env = envOfHandler('inventory_simulator.router.handler');
    expect(env.SIM_STATE_TABLE_NAME).toBe('inventory-simulator-state');
    expect(env.SIM_API_KEY_SECRET_ARN).toBeDefined();
    // TM-IS-01: the simulator signs with the REGISTRY entry's callback secret
    // (hub-managed namespace) — the env var is a deploy-time token referencing
    // that secret's resource (not a literal, and never the receiver secret).
    const callbackArnToken = JSON.stringify(env.SIM_CALLBACK_HMAC_SECRET_ARN);
    expect(callbackArnToken).toContain('RegistryCallbackSecret');
    expect(callbackArnToken).not.toContain('inventory-sync');
    // The control-API admin JWT config.
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    expect(env.GALAXY_AUTH_AUDIENCE).toBe('web-client-id-1234');
    // No secret VALUES in env (Secrets Manager only).
    expect(env.SIM_API_KEY).toBeUndefined();
    expect(env.SIM_CALLBACK_HMAC_SECRET).toBeUndefined();
  });
});

describe('InventorySimulatorStack — IAM grants (8.3, design §9/§10, TM-IS-01)', () => {
  test('the simulator role grants DynamoDB CRUD + Query + Scan on the state table (no GSI wildcard)', () => {
    const policies = rolePoliciesJson('InventorySimulatorApiFunctionExecutionRole');
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:Query',
      // Scan is required: POST /reset -> store.delete_all() scans the whole
      // table (many partition keys) and DeleteItems each row (deploy fix
      // 2026-12-08 — the first dev deploy's /reset 500'd without it).
      'dynamodb:Scan',
      'dynamodb:DeleteItem',
    ]) {
      expect(policies).toContain(verb);
    }
    expect(policies).toContain(
      'arn:aws:dynamodb:us-east-2:123456789012:table/inventory-simulator-state',
    );
    // No GSI on the state table → no `index/*` wildcard.
    expect(policies).not.toContain('index/*');
  });

  test('TM-IS-01: the simulator role reads ONLY its API key + the registry callback secret — NEVER the receiver secret', () => {
    const policies = rolePoliciesJson('InventorySimulatorApiFunctionExecutionRole');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-simulator/api-key',
    );
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac',
    );
    // The RECEIVER secret is never granted to the simulator role (TM-IS-01).
    expect(policies).not.toContain('galaxy/dev/inventory-sync/callback-hmac');
    expect(policies).not.toContain('galaxy/dev/inventory-sync/');
  });

  test('the simulator role grants NO DSQL, NO VP, NO events:PutEvents, NO SQS (design §9)', () => {
    const policies = rolePoliciesJson('InventorySimulatorApiFunctionExecutionRole');
    expect(policies).not.toContain('dsql:');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('events:PutEvents');
    expect(policies).not.toContain('sqs:');
  });
});

describe('InventorySimulatorStack — state table + outputs (8.3)', () => {
  test('the state table is on-demand with a TTL attribute', () => {
    synthInventorySimulator().hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: 'inventory-simulator-state',
      BillingMode: 'PAY_PER_REQUEST',
      TimeToLiveSpecification: { AttributeName: 'ttl', Enabled: true },
    });
  });

  test('the stack has no Scheduler schedule (the simulator is not scheduled)', () => {
    expect(synthInventorySimulator().findResources('AWS::Scheduler::Schedule')).toEqual({});
  });

  test('the outputs are ApiEndpoint and ApiFunctionRoleArn', () => {
    const template = synthInventorySimulator().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toHaveLength(2);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('ApiFunctionRoleArn');
  });
});
