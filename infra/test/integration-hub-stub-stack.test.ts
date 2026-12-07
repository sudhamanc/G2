import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { IntegrationHubStubStack } from '../lib/integration-hub-stub-stack';

/**
 * Integration-hub STUB stack tests (add-integration-hub task 7.3; design D15).
 *
 * GATED: the stub stack's Lambda bundles the stub target service
 * `services/integration-hub-stub` (backend-developer's task 6.1), which does
 * not exist on this branch yet and is outside devops-engineer's write scope.
 * While that service is absent the whole suite is SKIPPED (synth would fail on
 * the missing asset path); it activates automatically once task 6.1 lands, so
 * the stack is verified the moment its dependency exists.
 *
 * Coverage (task 7.3's verify clause):
 *  - one Lambda + HTTP API with the three D15 endpoints;
 *  - the registry callback secret in the hub-managed namespace
 *    `galaxy/dev/integration-hub/registry/integration-hub-stub/callback-hmac`;
 *  - the stub Lambda's scoped GetSecretValue (its own secret only — no
 *    cross-component grants);
 *  - the callback receiver URL env + the outputs.
 */

const STUB_SERVICE_DIR = path.join(__dirname, '..', '..', 'services', 'integration-hub-stub');
const stubServiceExists = fs.existsSync(path.join(STUB_SERVICE_DIR, 'pyproject.toml'));

const HUB_API_ENDPOINT = 'https://hub-api.example.com';

let cachedTemplate: Template | undefined;

function synthStub(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-integration-hub-stub-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new IntegrationHubStubStack(app, 'Galaxy-dev-IntegrationHubStub', {
    env: { account: '123456789012', region: 'us-east-2' },
    hubApiEndpoint: HUB_API_ENDPOINT,
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The suite is skipped until the stub target service (task 6.1) exists.
const describeStub = stubServiceExists ? describe : describe.skip;

describeStub('IntegrationHubStubStack — API + Lambda (7.3, D15)', () => {
  beforeAll(() => {
    synthStub();
  }, 300_000);

  test('the three D15 endpoints are wired to the stub Lambda', () => {
    const routes = synthStub().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('POST /services/activations');
    expect(keys).toContain('GET /services/activations/{id}');
    expect(keys).toContain('GET /health');
  });

  test('the authorizer seam is unset and the stage throttle is explicit', () => {
    expect(synthStub().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
    synthStub().hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      DefaultRouteSettings: { ThrottlingRateLimit: 100, ThrottlingBurstLimit: 50 },
    });
  });

  test('the stub Lambda carries the callback URL, secret ARN and seed env', () => {
    const functions = synthStub().findResources('AWS::Lambda::Function');
    const stub = Object.values(functions).find(
      (f) => (f.Properties as { Handler?: string }).Handler === 'integration_hub_stub.handler.handler',
    );
    expect(stub).toBeDefined();
    const env = (stub!.Properties as { Environment?: { Variables?: Record<string, string> } })
      .Environment?.Variables ?? {};
    expect(env.GALAXY_HUB_CALLBACK_URL).toBe(
      `${HUB_API_ENDPOINT}/callbacks/integration-hub-stub`,
    );
    expect(env.GALAXY_STUB_CALLBACK_SECRET_ARN).toBeDefined();
    expect(env.GALAXY_STUB_SEED).toBeDefined();
  });
});

describeStub('IntegrationHubStubStack — secret + IAM (7.3, D12)', () => {
  beforeAll(() => {
    synthStub();
  }, 300_000);

  test('the registry callback secret is in the hub-managed namespace', () => {
    synthStub().hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: 'galaxy/dev/integration-hub/registry/integration-hub-stub/callback-hmac',
    });
  });

  test('the stub role grants GetSecretValue on its own secret ONLY (no cross-component grants)', () => {
    const policies = synthStub().findResources('AWS::IAM::Policy');
    const doc = Object.values(policies)
      .map((p) => JSON.stringify((p.Properties as { PolicyDocument?: unknown }).PolicyDocument))
      .join('');
    expect(doc).toContain('secretsmanager:GetSecretValue');
    expect(doc).toContain(
      'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/integration-hub-stub/callback-hmac',
    );
    // No cross-component grants: no DSQL, no VP, no SQS/EventBridge, no other
    // secret namespaces.
    expect(doc).not.toContain('dsql:');
    expect(doc).not.toContain('verifiedpermissions:');
    expect(doc).not.toContain('sqs:');
    expect(doc).not.toContain('events:PutEvents');
    expect(doc).not.toContain('galaxy/dev/inventory-sync/');
  });
});

describeStub('IntegrationHubStubStack — outputs (7.3)', () => {
  beforeAll(() => {
    synthStub();
  }, 300_000);

  test('the outputs are ApiEndpoint, CallbackSecretArn and StubSystemId', () => {
    const template = synthStub().toJSON();
    const outputs = (template.Outputs ?? {}) as Record<string, { Value?: unknown }>;
    const keys = Object.keys(outputs);
    expect(keys).toContain('ApiEndpoint');
    expect(keys).toContain('CallbackSecretArn');
    expect(keys).toContain('StubSystemId');
  });
});