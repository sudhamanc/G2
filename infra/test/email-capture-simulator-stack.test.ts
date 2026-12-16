import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { EmailCaptureSimulatorStack } from '../lib/email-capture-simulator-stack';

/**
 * Email-capture simulator stack tests (add-notification-service task 8.2;
 * design › Contracts + Integration › Email transport; ADR-0028 shape). The
 * stack is instantiated with the Identity outputs it consumes (user pool id,
 * web client id), then asserted via Template.fromStack. Synth stages the
 * Lambda asset (uv local bundling), so the template is synthesized once in
 * `beforeAll` and reused.
 *
 * Coverage (task 8.2's verify clause):
 *  - the capture API-key secret (TM-1/V-7: generated, stored in Secrets
 *    Manager only — `galaxy/dev/email-capture-simulator/api-key`);
 *  - the scoped grant: the simulator role reads ONLY its API key (no DSQL, no
 *    VP, no events:PutEvents, no SQS);
 *  - the env split (SIM_API_KEY_SECRET_ARN + the control-API JWT vars);
 *  - the proxy route + the output.
 */

// Synth once and reuse: the stack bundles one Python Lambda (uv), so
// re-synthesizing per test would be needlessly slow. The template is read-only.
let cachedTemplate: Template | undefined;

function synthEmailCapture(): Template {
  if (cachedTemplate) {
    return cachedTemplate;
  }
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-email-capture-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new EmailCaptureSimulatorStack(app, 'Galaxy-dev-EmailCaptureSimulator', {
    env: { account: '123456789012', region: 'us-east-2' },
    userPoolId: 'user-pool-id-1234',
    webClientClientId: 'web-client-id-1234',
  });
  cachedTemplate = Template.fromStack(stack);
  return cachedTemplate;
}

// The Python Lambda bundles with uv; a cold cache can be slow.
beforeAll(() => {
  synthEmailCapture();
}, 300_000);

/** The Environment.Variables of the single Lambda with the given handler. */
function envOfHandler(handler: string): Record<string, unknown> {
  const functions = synthEmailCapture().findResources('AWS::Lambda::Function');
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
  const policies = synthEmailCapture().findResources('AWS::IAM::Policy');
  const entry = Object.entries(policies).find(([pid]) => pid.includes(logicalIdFragment));
  expect(entry).toBeDefined();
  return JSON.stringify((entry![1].Properties as { PolicyDocument?: unknown }).PolicyDocument ?? {});
}

describe('EmailCaptureSimulatorStack — secret + env (8.2, TM-1/V-7)', () => {
  test('the capture API-key secret is created with the documented name', () => {
    const secrets = synthEmailCapture().findResources('AWS::SecretsManager::Secret');
    const names = Object.values(secrets).map((s) => (s.Properties as { Name?: string }).Name);
    expect(names).toContain('galaxy/dev/email-capture-simulator/api-key');
    expect(names).toHaveLength(1);
  });

  test('the router Lambda receives the SIM_API_KEY_SECRET_ARN + the control-API JWT vars', () => {
    const env = envOfHandler('email_capture_simulator.router.handler');
    expect(env.SIM_API_KEY_SECRET_ARN).toBeDefined();
    expect(env.GALAXY_AUTH_ISSUER).toContain('user-pool-id-1234');
    expect(env.GALAXY_AUTH_AUDIENCE).toBe('web-client-id-1234');
    // The API key VALUE is never an env var (TM-1/V-7 — Secrets Manager only).
    expect(env.SIM_API_KEY).toBeUndefined();
    expect(env.GALAXY_EMAIL_CAPTURE_API_KEY).toBeUndefined();
  });

  test('the simulator role reads ONLY its API key (no DSQL/VP/PutEvents/SQS)', () => {
    const policies = rolePoliciesJson('EmailCaptureSimulatorApiFunctionExecutionRole');
    expect(policies).toContain('secretsmanager:GetSecretValue');
    expect(policies).toContain('galaxy/dev/email-capture-simulator/api-key');
    expect(policies).not.toContain('dsql:');
    expect(policies).not.toContain('verifiedpermissions:');
    expect(policies).not.toContain('events:PutEvents');
    expect(policies).not.toContain('sqs:');
  });
});

describe('EmailCaptureSimulatorStack — API shape (8.2)', () => {
  test('the authorizer seam is unset (the capture API is API-key authenticated)', () => {
    expect(synthEmailCapture().findResources('AWS::ApiGatewayV2::Authorizer')).toEqual({});
  });

  test('the single proxy route covers ANY /{proxy+} (capture + control paths)', () => {
    const routes = synthEmailCapture().findResources('AWS::ApiGatewayV2::Route');
    const keys = Object.values(routes).map((r) => (r.Properties as { RouteKey?: string }).RouteKey);
    expect(keys).toContain('ANY /{proxy+}');
  });

  test('the ApiEndpoint output is present', () => {
    const outputs = (synthEmailCapture().toJSON().Outputs ?? {}) as Record<string, { Value?: unknown }>;
    expect(Object.keys(outputs)).toContain('ApiEndpoint');
  });
});