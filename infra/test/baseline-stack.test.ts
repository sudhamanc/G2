import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { BaselineStack } from '../lib/baseline-stack';

/**
 * Baseline stack tests (task 3.3 of add-platform-baseline). The stack is
 * instantiated in an app that carries the same app-level tags the real entry
 * point applies, then asserted via Template.fromStack.
 *
 * Bundling runs the real `uv` local path against services/health (stdlib-only,
 * offline-safe).
 */

function synthBaseline(): Template {
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-baseline-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new BaselineStack(app, 'Galaxy-dev-Baseline', {
    env: { account: '123456789012', region: 'us-east-2' },
  });
  return Template.fromStack(stack);
}

describe('BaselineStack', () => {
  test('health Lambda is Python 3.13 arm64 with a 14-day log group', () => {
    const template = synthBaseline();
    template.hasResourceProperties('AWS::Lambda::Function', {
      Runtime: 'python3.13',
      Architectures: ['arm64'],
      MemorySize: 256,
      Timeout: 30,
      Handler: 'galaxy_health.handler.handler',
    });
    template.hasResourceProperties('AWS::Logs::LogGroup', { RetentionInDays: 14 });
  });

  test('health API has JSON access logs, throttle 50/100 and a GET-only /health route', () => {
    const template = synthBaseline();
    template.hasResourceProperties('AWS::ApiGatewayV2::Stage', {
      StageName: '$default',
      DefaultRouteSettings: {
        ThrottlingRateLimit: 50,
        ThrottlingBurstLimit: 100,
      },
      AccessLogSettings: {
        Format: Match.stringLikeRegexp('requestId'),
      },
    });
    template.hasResourceProperties('AWS::ApiGatewayV2::Route', {
      RouteKey: 'GET /health',
    });
    template.hasResourceProperties('AWS::ApiGatewayV2::Integration', {
      IntegrationType: 'AWS_PROXY',
    });
  });

  test('resources carry the project/env/component tags', () => {
    const template = synthBaseline();
    const fns = template.findResources('AWS::Lambda::Function');
    const fn = Object.values(fns)[0];
    const tags = (fn.Properties as { Tags?: Array<{ Key: string; Value: string }> }).Tags ?? [];
    const tagMap: Record<string, string> = {};
    for (const t of tags) tagMap[t.Key] = t.Value;
    // Order-independent: Match.arrayWith is a subsequence matcher, so we read
    // the tags into a map instead.
    expect(tagMap).toMatchObject({ project: 'galaxy', env: 'dev', component: 'baseline' });
  });

  test('exposes the HealthEndpointUrl output', () => {
    const template = synthBaseline();
    template.hasOutput('HealthEndpointUrl', {});
  });

  test('TM-02: HealthFunction env never sets HEALTH_FORCE_FAIL and always sets a non-empty BUILD_VERSION', () => {
    const template = synthBaseline();
    const fns = template.findResources('AWS::Lambda::Function');
    const fn = Object.values(fns)[0];
    const vars =
      (fn.Properties as { Environment?: { Variables?: Record<string, string> } }).Environment
        ?.Variables ?? {};
    // TM-02 (threat model §3.3 L3): the test-only forced-failure toggle must be
    // unreachable in the deployed configuration. Only the service's unit tests
    // monkeypatch it; the stack must never wire it through.
    expect(vars).not.toHaveProperty('HEALTH_FORCE_FAIL');
    // TM-02: BUILD_VERSION must always be present and non-empty.
    expect(vars.BUILD_VERSION).toBeDefined();
    expect(vars.BUILD_VERSION).not.toBe('');
  });

  test('contains only baseline resources (no shared foundation)', () => {
    const template = synthBaseline();
    const resources = (template.toJSON().Resources ?? {}) as Record<string, { Type: string }>;
    const types = Object.values(resources).map((r) => r.Type);
    // The baseline must not pre-create or reserve any shared foundation or
    // other component-group resource (design.md: component-group isolation).
    const forbidden = types.filter((t: string) =>
      /^AWS::(Cognito|DynamoDB|Events|SQS|DSQL|AppSync|SecretsManager|KMS|S3|CloudFront|WAFv2|ECS|EC2|StepFunctions|SNS)/.test(
        t,
      ),
    );
    expect(forbidden).toEqual([]);
  });
});