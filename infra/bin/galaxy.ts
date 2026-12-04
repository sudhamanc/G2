#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import { AwsSolutionsChecks } from 'cdk-nag';
import { RegionConfinementCheck, RequiredTagsCheck } from '../lib/aspects';
import { BaselineStack } from '../lib/baseline-stack';
import { FoundationStack } from '../lib/foundation-stack';
import { IdentityStack } from '../lib/identity-stack';

/**
 * Galaxy CDK app entry point (task 3.4 of add-platform-baseline).
 *
 * Wires, in order:
 *  1. app-level tags (`project`, `env`) applied to every stack and resource;
 *  2. the two synth-time guard aspects (region confinement, required tags);
 *  3. cdk-nag v3 `AwsSolutionsChecks` as a policy-validation plugin;
 *  4. the baseline stack, pinned to us-east-2 (AGENTS.md §7);
 *  5. the single acknowledged `AwsSolutions-APIG4` suppression on the health
 *     API construct (design.md §Nag).
 *
 * Later changes add sibling stacks here, each with the same pinned env.
 */
const app = new cdk.App();

// 1. App-level tags. `Tags.of(app)` propagates to every stack and resource.
cdk.Tags.of(app).add('project', 'galaxy');
cdk.Tags.of(app).add('env', 'dev');

// 2. Synth-time guards. RequiredTagsCheck must run at READONLY priority so it
// observes the final tag state after the mutating Tag aspects (see aspects.ts).
cdk.Aspects.of(app).add(new RegionConfinementCheck('us-east-2'));
cdk.Aspects.of(app).add(new RequiredTagsCheck(['project', 'env', 'component']), {
  priority: cdk.AspectPriority.READONLY,
});

// 3. cdk-nag v3: register the AwsSolutions pack as a policy-validation plugin.
// Nag errors fail `cdk synth`, so no resources are created when the scan fails.
cdk.Validations.of(app).addPlugins(new AwsSolutionsChecks(app));

// 4. The baseline stack, pinned to us-east-2. The account resolves from the
// CLI profile at deploy time (CDK_DEFAULT_ACCOUNT is unset during synth).
const baseline = new BaselineStack(app, 'Galaxy-dev-Baseline', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
});

// 4b. The platform's first shared data infrastructure (add-identity-access
// Decision 7): the DSQL cluster + shared idempotency table. Deploy order is
// Foundation → Identity (the Identity stack consumes the Foundation outputs).
const foundation = new FoundationStack(app, 'Galaxy-dev-Foundation', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
});

// 4c. The identity stack (add-identity-access): Cognito, Verified Permissions,
// the identity HTTP API (authorizer seam unset — handler-side auth), and the
// M2M-provisioning + seed custom resources. Its cdk-nag acknowledgments live on
// the constructs inside the stack, so no handle is kept here.
new IdentityStack(app, 'Galaxy-dev-Identity', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-2' },
  dsqlClusterEndpoint: foundation.cluster.attrEndpoint,
  dsqlClusterArn: foundation.cluster.attrResourceArn,
  idempotencyTableName: foundation.idempotencyTable.tableName,
});

// 5. Acknowledged suppressions. design.md §Nag predicted exactly one
// (AwsSolutions-APIG4), but aws-cdk-lib 2.278 + cdk-nag 3.1 produce three
// findings; each is acknowledged below with a written reason. See the
// deploy-report / handoff for the deviation note.

// 5a. APIG4 — the health probe is intentionally unauthenticated (design.md §Nag).
cdk.Validations.of(baseline.healthApi).acknowledge({
  id: 'AwsSolutions-APIG4',
  reason:
    'Health probe is intentionally unauthenticated for the add-platform-baseline change ' +
    '(recorded proposal assumption); no data, no side effects; exposure revisited in add-identity-access.',
});

// 5b. IAM4 — CDK's generated Lambda execution role attaches the AWS-managed
// AWSLambdaBasicExecutionRole policy (CloudWatch Logs write only), the standard
// minimal Lambda role. The design assumed scoped inline policies; a custom
// inline-policy role is out of scope for the baseline.
cdk.Validations.of(baseline.healthFunction).acknowledge({
  id: 'AwsSolutions-IAM4',
  reason:
    'CDK-generated Lambda execution role uses the AWS-managed AWSLambdaBasicExecutionRole ' +
    'policy (CloudWatch Logs write only), the standard minimal Lambda role; a custom ' +
    'inline-policy role is out of scope for the baseline.',
});

// 5c. L1 — Galaxy standardizes on Python 3.13 (AGENTS.md §5), but
// AwsSolutions-L1 compares against the latest runtime known to aws-cdk-lib
// 2.278 (python3.15), which Galaxy does not target.
cdk.Validations.of(baseline.healthFunction).acknowledge({
  id: 'AwsSolutions-L1',
  reason:
    'Galaxy standardizes on Python 3.13 (AGENTS.md section 5); AwsSolutions-L1 compares ' +
    'against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy does ' +
    'not target.',
});