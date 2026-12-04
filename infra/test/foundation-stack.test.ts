import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { FoundationStack } from '../lib/foundation-stack';

/**
 * Foundation stack tests (add-identity-access task 5.1). The stack is
 * instantiated in an app carrying the same app-level tags the real entry point
 * applies, then asserted via Template.fromStack.
 */

function synthFoundation(): Template {
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-foundation-test-')),
  });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  const stack = new FoundationStack(app, 'Galaxy-dev-Foundation', {
    env: { account: '123456789012', region: 'us-east-2' },
  });
  return Template.fromStack(stack);
}

describe('FoundationStack', () => {
  test('DSQL cluster: single-Region with deletion protection off (dev)', () => {
    const template = synthFoundation();
    template.hasResourceProperties('AWS::DSQL::Cluster', {
      DeletionProtectionEnabled: false,
    });
    // Single-Region: no MultiRegionProperties.
    const clusters = template.findResources('AWS::DSQL::Cluster');
    const cluster = Object.values(clusters)[0];
    const props = cluster.Properties as Record<string, unknown>;
    expect(props.MultiRegionProperties).toBeUndefined();
  });

  test('idempotency table: on-demand, PK id, TTL expiration', () => {
    const template = synthFoundation();
    template.hasResourceProperties('AWS::DynamoDB::Table', {
      TableName: 'galaxy-idempotency',
      BillingMode: 'PAY_PER_REQUEST',
      KeySchema: [{ AttributeName: 'id', KeyType: 'HASH' }],
      TimeToLiveSpecification: { AttributeName: 'expiration', Enabled: true },
    });
  });

  test('exposes the DSQL endpoint and idempotency table name outputs', () => {
    const template = synthFoundation();
    template.hasOutput('DsqlClusterEndpoint', {});
    template.hasOutput('IdempotencyTableName', {});
  });

  test('resources carry the project/env/component tags', () => {
    const template = synthFoundation();
    const tables = template.findResources('AWS::DynamoDB::Table');
    const table = Object.values(tables)[0];
    const tags =
      (table.Properties as { Tags?: Array<{ Key: string; Value: string }> }).Tags ?? [];
    const tagMap: Record<string, string> = {};
    for (const t of tags) tagMap[t.Key] = t.Value;
    expect(tagMap).toMatchObject({ project: 'galaxy', env: 'dev', component: 'foundation' });
  });

  test('contains only foundation resources (no component-group resources)', () => {
    const template = synthFoundation();
    const resources = (template.toJSON().Resources ?? {}) as Record<string, { Type: string }>;
    const types = Object.values(resources).map((r) => r.Type);
    // The foundation must not pre-create component-group resources (Cognito, VP,
    // API, Lambda) — those arrive in the Identity stack.
    const forbidden = types.filter((t: string) =>
      /^AWS::(Cognito|VerifiedPermissions|ApiGatewayV2|Lambda|Events|SQS|AppSync)/.test(t),
    );
    expect(forbidden).toEqual([]);
  });
});