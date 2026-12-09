import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { CfnCluster } from 'aws-cdk-lib/aws-dsql';
import { AwsSolutionsChecks } from 'cdk-nag';
import { RegionConfinementCheck, RequiredTagsCheck } from '../lib/aspects';

/**
 * DSQL cluster creation path verification (task 1.5 of add-identity-access —
 * design Decision 10c / Risk 1: the biggest build risk, verified first).
 *
 * Proves, at synth level with the pinned aws-cdk-lib 2.278.0:
 *  1. the L1 `CfnCluster` from `aws-cdk-lib/aws-dsql` synths a valid
 *     `AWS::DSQL::Cluster` CloudFormation resource;
 *  2. it passes cdk-nag `AwsSolutionsChecks` (no suppression needed);
 *  3. it passes the app's two synth-time guard aspects (region confinement,
 *     required tags) with the same wiring `bin/galaxy.ts` applies;
 *  4. the dev configuration (single-Region, deletion protection off, tagged)
 *     renders as expected.
 *
 * This is the go/no-go for the Foundation stack's DSQL cluster: if this test
 * passes, no CLI bootstrap is needed and the cluster is plain CDK.
 */

function synthDsqlCluster(): Template {
  const app = new cdk.App({
    outdir: fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-dsql-test-')),
  });

  // Same app-level wiring as bin/galaxy.ts.
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  cdk.Aspects.of(app).add(new RegionConfinementCheck('us-east-2'));
  cdk.Aspects.of(app).add(new RequiredTagsCheck(['project', 'env', 'component']), {
    priority: cdk.AspectPriority.READONLY,
  });
  // cdk-nag: any finding throws during synth, which fails this test.
  cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));

  const stack = new cdk.Stack(app, 'Galaxy-dev-Foundation-SynthProbe', {
    env: { account: '123456789012', region: 'us-east-2' },
  });
  cdk.Tags.of(stack).add('component', 'foundation');

  // Minimal L1 cluster exactly as the Foundation stack will declare it
  // (design §Infrastructure: single-Region, deletionProtectionEnabled false
  // in dev, tagged).
  new CfnCluster(stack, 'GalaxyDsqlCluster', {
    deletionProtectionEnabled: false,
  });

  return Template.fromStack(stack);
}

describe('DSQL cluster creation path (task 1.5)', () => {
  test('L1 CfnCluster synths an AWS::DSQL::Cluster resource', () => {
    const template = synthDsqlCluster();
    const clusters = template.findResources('AWS::DSQL::Cluster');
    expect(Object.keys(clusters)).toHaveLength(1);
  });

  test('dev configuration: deletion protection off (single-Region default)', () => {
    const template = synthDsqlCluster();
    template.hasResourceProperties('AWS::DSQL::Cluster', {
      DeletionProtectionEnabled: false,
    });
  });

  test('cluster carries the project/env/component tags', () => {
    const template = synthDsqlCluster();
    const clusters = template.findResources('AWS::DSQL::Cluster');
    const cluster = Object.values(clusters)[0];
    const tags =
      (cluster.Properties as { Tags?: Array<{ Key: string; Value: string }> }).Tags ?? [];
    const tagMap: Record<string, string> = {};
    for (const t of tags) tagMap[t.Key] = t.Value;
    expect(tagMap).toMatchObject({ project: 'galaxy', env: 'dev', component: 'foundation' });
  });

  test('passes cdk-nag AwsSolutionsChecks with zero findings (no suppression)', () => {
    // synthDsqlCluster() registers AwsSolutionsChecks as a validation plugin;
    // any nag error throws during synth and fails this test. Reaching the
    // assertion below proves the cluster is nag-clean without suppressions.
    const template = synthDsqlCluster();
    expect(Object.keys(template.findResources('AWS::DSQL::Cluster'))).toHaveLength(1);
  });

  test('passes the region-confinement and required-tags aspects', () => {
    // Both aspects are registered in synthDsqlCluster(); a violation throws
    // during synth. Reaching the assertion proves the DSQL cluster passes
    // the same gates the production app enforces.
    const template = synthDsqlCluster();
    expect(template.toJSON().Resources).toBeDefined();
  });
});