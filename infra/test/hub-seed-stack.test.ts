import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { HubSeedStack } from '../lib/hub-seed-stack';

/**
 * Hub seed stack tests (add-integration-hub task 7.2 remainder, D16; board
 * m-0744 red-flag → m-0745 factory arbitration). The `hub_caller` seed moved
 * OUT of the IntegrationHub stack into this standalone stack to break the CFN
 * stack cycle task 10.3's seam flip would create (the seed references
 * InventorySync outputs; the seam flip references the IntegrationHub API
 * output from InventorySync). Deploy order: InventorySync → IntegrationHub →
 * HubSeed.
 *
 * Coverage:
 *  - the seed custom resource (Custom::GalaxyIntegrationHubCallerSeed);
 *  - the seed Lambda env (the inventory-sync caller config — DSQL connection +
 *    the GALAXY_HUB_CALLER_* vars);
 *  - the least-privilege IAM grant (DSQL-connect ONLY — the receiver-secret
 *    ARN is a reference, never a secret value; design › §8.2);
 *  - the stack carries NO migrations CR, no API Gateway and no function URLs
 *    (it is a seed-only stack; the migrations live in IntegrationHub).
 */

// Synth once and reuse: the stack bundles one Python Lambda (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

const RECEIVER_SECRET_ARN =
  'arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-sync/callback-hmac-abc123';

const CALLBACK_URL =
  'https://abc123.execute-api.us-east-2.amazonaws.com' +
  '/tmf-api/inventorySyncManagement/v5/callbacks/inventory-sync';

function synthHubSeed(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-hub-seed-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new HubSeedStack(app, 'Galaxy-dev-HubSeed', {
    env: { account: '123456789012', region: 'us-east-2' },
    dsqlClusterEndpoint: 'cluster-endpoint.example',
    dsqlClusterArn: 'arn:aws:dsql:us-east-2:123456789012:cluster/abc123',
    // The first caller's M2M client id (ComponentIdentities; a deploy-time
    // token in production, a literal here for the template test).
    hubCallerClientId: 'inventory-sync-m2m-id-1234',
    // The InventorySync cross-stack references (D12): the caller callback URL
    // and the receiver-secret ARN.
    hubCallerCallbackUrl: CALLBACK_URL,
    hubCallerReceiverSecretArn: RECEIVER_SECRET_ARN,
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The Python Lambda bundles with uv (manylinux aarch64 wheels); a cold cache
// can be slow, so the one-time synth gets a generous timeout.
beforeAll(() => {
  synthHubSeed();
}, 300_000);

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const functions = synthHubSeed().findResources('AWS::Lambda::Function');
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
  const policies = synthHubSeed().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

describe('HubSeedStack — hub_caller seed (7.2 remainder, D16; m-0745)', () => {
  test('the seed custom resource is created (Custom::GalaxyIntegrationHubCallerSeed)', () => {
    synthHubSeed().hasResourceProperties('Custom::GalaxyIntegrationHubCallerSeed', {});
  });

  test('the seed Lambda receives the inventory-sync caller config', () => {
    const env = envOfHandler('galaxy_integration_hub_seed.handler.lambda_handler');
    expect(env.GALAXY_DSQL_HOST).toBe('cluster-endpoint.example');
    expect(env.GALAXY_DSQL_REGION).toBe('us-east-2');
    expect(env.GALAXY_DSQL_USER).toBe('admin');
    expect(env.GALAXY_HUB_CALLER_COMPONENT).toBe('inventory-sync');
    expect(env.GALAXY_HUB_CALLER_CLIENT_ID).toBe('inventory-sync-m2m-id-1234');
    expect(env.GALAXY_HUB_CALLER_MODE).toBe('http');
    expect(env.GALAXY_HUB_CALLER_CALLBACK_URL).toBe(CALLBACK_URL);
    expect(env.GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN).toBe(RECEIVER_SECRET_ARN);
  });

  test('the seed role grants DSQL connect ONLY (no secrets, no DynamoDB, no queues)', () => {
    const policies = rolePoliciesJson('HubCallerSeedFunctionExecutionRole');
    expect(policies).toContain('dsql:DbConnect');
    expect(policies).toContain('dsql:DbConnectAdmin');
    expect(policies).toContain('arn:aws:dsql:us-east-2:123456789012:cluster/abc123');
    // The receiver-secret ARN is a REFERENCE (the hub reads the secret at run
    // time); the seed itself never touches Secrets Manager.
    expect(policies).not.toContain('secretsmanager:');
    expect(policies).not.toContain('dynamodb:');
    expect(policies).not.toContain('sqs:');
    expect(policies).not.toContain('events:PutEvents');
    expect(policies).not.toContain('verifiedpermissions:');
  });

  test('the stack is seed-only: no migrations CR, no API Gateway, no function URLs', () => {
    // The migrations CR (which creates the `hub_caller` table) lives in the
    // IntegrationHub stack; the HubSeed stack depends on it via a stack-level
    // dependency wired in bin/galaxy.ts (addStackDependency).
    expect(synthHubSeed().findResources('Custom::GalaxyIntegrationHubMigrations')).toEqual({});
    expect(synthHubSeed().findResources('AWS::ApiGatewayV2::Api')).toEqual({});
    expect(synthHubSeed().findResources('AWS::Lambda::Url')).toEqual({});
  });
});