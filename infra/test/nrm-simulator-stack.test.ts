import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { NrmSimulatorStack } from '../lib/nrm-simulator-stack';

/**
 * NRM-simulator stack tests (add-nrm-simulator-and-billing-bridge task 8.3;
 * design › §9/§10). The stack is instantiated with the Identity outputs it
 * consumes, then asserted via Template.fromStack. Synth stages the Lambda
 * asset (uv local bundling), so the template is synthesized once in
 * `beforeAll` and reused.
 *
 * Coverage (task 8.3's verify clause):
 *  - the secret names: the simulator's API key + the hub-managed registry
 *    callback secret;
 *  - the scoped grants: the simulator role reads BOTH of its secrets and
 *    NEVER the receiver secret `galaxy/dev/billing-bridge/callback-hmac`
 *    (TM-IS-01 as built);
 *  - the env (SIM_STATE_TABLE_NAME, SIM_API_KEY_SECRET_ARN,
 *    SIM_CALLBACK_HMAC_SECRET_ARN = the registry secret, the auth vars);
 *  - the state table (on-demand + TTL), the API (route, no authorizer,
 *    throttle) and the outputs.
 */

let cachedTemplate: Template | undefined;
let cachedStack: NrmSimulatorStack | undefined;

function synthNrmSimulator(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-nrm-simulator-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new NrmSimulatorStack(app, 'Galaxy-dev-NrmSimulator', {
    env: { account: '123456789012', region: 'us-east-2' },
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
  });
  cachedStack = stack;
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The Python Lambda bundles with uv (manylinux aarch64 wheels); a cold cache
// can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthNrmSimulator();
}, 300_000);

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const functions = synthNrmSimulator().findResources('AWS::Lambda::Function');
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
  const policies = synthNrmSimulator().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

describe('NrmSimulatorStack — secrets (8.3, TM-IS-01)', () => {
  test('the API-key secret and the hub-managed registry callback secret exist', () => {
    synthNrmSimulator().hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: 'galaxy/dev/nrm-simulator/api-key',
    });
    synthNrmSimulator().hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: 'galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac',
    });
  });

  test('the RECEIVER secret is NOT created by this stack (the BillingBridge stack owns it)', () => {
    const secrets = synthNrmSimulator().findResources('AWS::SecretsManager::Secret');
    for (const s of Object.values(secrets)) {
      const name = (s.Properties as { Name?: string }).Name ?? '';
      expect(name).not.toContain('billing-bridge');
    }
  });

  test('the simulator role reads its two secrets and NEVER the receiver secret (TM-IS-01 as built)', () => {
    const policies = rolePoliciesJson('NrmSimulatorApiFunctionExecutionRole');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/nrm-simulator/api-key',
    );
    expect(policies).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac',
    );
    // NEVER the receiver secret (created by the BillingBridge stack, read only
    // by the API function's role).
    expect(policies).not.toContain('galaxy/dev/billing-bridge/callback-hmac');
    expect(policies).not.toContain('billing-bridge');
  });

  test('the simulator role grants DynamoDB CRUD on the state table and NO DSQL, NO VP, NO SQS', () => {
    const policies = rolePoliciesJson('NrmSimulatorApiFunctionExecutionRole');
    for (const verb of [
      'dynamodb:GetItem',
      'dynamodb:PutItem',
      'dynamodb:UpdateItem',
      'dynamodb:Query',
      'dynamodb:Scan',
      'dynamodb:DeleteItem',
    ]) {
      expect(policies).toContain(verb);
    }
    expect(policies).toContain(
      'arn:aws:dynamodb:us-east-2:123456789012:table/nrm-simulator-state',
    );
    expect(policies).not.toContain('dsql:');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('events:PutEvents');
  });
});

describe('NrmSimulatorStack — env (8.3, design §10)', () => {
  test('the router Lambda receives the documented configuration env vars', () => {
    const env = envOfHandler('nrm_simulator.router.handler');
    expect(env.SIM_STATE_TABLE_NAME).toBe('nrm-simulator-state');
    // The secret ARNs are CFN tokens (Refs to the secret resources); assert
    // they reference the two scoped secrets (logical IDs ApiKeySecret /
    // RegistryCallbackSecret) — never anything billing-bridge.
    expect(JSON.stringify(env.SIM_API_KEY_SECRET_ARN)).toContain('ApiKeySecret');
    // TM-IS-01: SIM_CALLBACK_HMAC_SECRET_ARN is the REGISTRY entry's callback
    // secret (hub-managed namespace) — never the receiver secret.
    expect(JSON.stringify(env.SIM_CALLBACK_HMAC_SECRET_ARN)).toContain('RegistryCallbackSecret');
    expect(JSON.stringify(env.SIM_CALLBACK_HMAC_SECRET_ARN)).not.toContain('BillingBridge');
    // Handler-side JWT auth (the control API authenticates human admins).
    expect(String(env.GALAXY_AUTH_ISSUER)).toContain('user-pool-id-1234');
    expect(String(env.GALAXY_AUTH_JWKS_URL)).toContain('.well-known/jwks.json');
    expect(env.GALAXY_AUTH_AUDIENCE).toBe('web-client-id-1234');
  });
});

describe('NrmSimulatorStack — state table + API (8.3, design §9)', () => {
  test('the state table is on-demand with a TTL attribute', () => {
    synthNrmSimulator().hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: 'nrm-simulator-state',
      BillingMode: 'PAY_PER_REQUEST',
      TimeToLiveSpecification: { AttributeName: 'ttl', Enabled: true },
    });
  });

  test('the stage throttle is set explicitly: rateLimit 100, burstLimit 50', () => {
    synthNrmSimulator().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: {
        ThrottlingRateLimit: 100,
        ThrottlingBurstLimit: 50,
      },
    });
  });

  test('the authorizer seam is unset (no JWT authorizer on the API)', () => {
    expect(synthNrmSimulator().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /{proxy+}', () => {
    const routes = synthNrmSimulator().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /{proxy+}');
  });

  test('the stack has ZERO Lambda function URLs (no public function endpoints)', () => {
    expect(synthNrmSimulator().findResources('AWS::Lambda::Url')).toEqual({});
  });
});

describe('NrmSimulatorStack — outputs (8.3, design §10)', () => {
  test('the two documented outputs exist', () => {
    const outputs = synthNrmSimulator().toJSON().Outputs as Record<string, unknown>;
    expect(outputs).toHaveProperty('ApiEndpoint');
    expect(outputs).toHaveProperty('ApiFunctionRoleArn');
  });

  test('the stack exposes the API endpoint + function role ARN as properties', () => {
    expect(cachedStack!.apiEndpoint).not.toBe('');
    expect(cachedStack!.apiFunctionRoleArn).not.toBe('');
  });
});