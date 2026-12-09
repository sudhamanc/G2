import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib';
import * as logs from 'aws-cdk-lib/aws-logs';
import { RegionConfinementCheck, RequiredTagsCheck } from '../lib/aspects';

/**
 * Synth-time gate tests for the two baseline aspects (task 3.1 of
 * add-platform-baseline). Each test synths a throwaway app in a temp
 * outdir and asserts the aspect either fails synth naming the offender, or
 * passes on a compliant stack.
 */

function tempOutdir(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-aspect-test-'));
}

/** Minimal app with the app-level tags the real entry point applies. */
function taggedApp(): cdk.App {
  const app = new cdk.App({ outdir: tempOutdir() });
  cdk.Tags.of(app).add('project', 'galaxy');
  cdk.Tags.of(app).add('env', 'dev');
  return app;
}

describe('RegionConfinementCheck', () => {
  test('throws naming the stack path and region when the stack targets another region', () => {
    const app = taggedApp();
    new cdk.Stack(app, 'Galaxy-dev-Bad', {
      env: { account: '123456789012', region: 'eu-west-1' },
    });
    cdk.Aspects.of(app).add(new RegionConfinementCheck('us-east-2'));

    expect(() => app.synth()).toThrow(
      /Region confinement violation: stack 'Galaxy-dev-Bad' targets region 'eu-west-1'/,
    );
  });

  test('throws on an environment-agnostic stack (unresolved region token)', () => {
    const app = taggedApp();
    new cdk.Stack(app, 'Galaxy-dev-Agnostic');
    cdk.Aspects.of(app).add(new RegionConfinementCheck('us-east-2'));

    expect(() => app.synth()).toThrow(/Region confinement violation: stack 'Galaxy-dev-Agnostic'/);
  });

  test('passes on a stack pinned to us-east-2', () => {
    const app = taggedApp();
    const stack = new cdk.Stack(app, 'Galaxy-dev-Good', {
      env: { account: '123456789012', region: 'us-east-2' },
    });
    new logs.LogGroup(stack, 'Logs', { retention: logs.RetentionDays.TWO_WEEKS });
    cdk.Aspects.of(app).add(new RegionConfinementCheck('us-east-2'));

    expect(() => app.synth()).not.toThrow();
  });
});

describe('RequiredTagsCheck', () => {
  test('throws naming the construct path and the missing tag when component is absent', () => {
    const app = taggedApp();
    const stack = new cdk.Stack(app, 'Galaxy-dev-Untagged', {
      env: { account: '123456789012', region: 'us-east-2' },
    });
    // project/env come from Tags.of(app); component is deliberately missing.
    new logs.LogGroup(stack, 'Logs', { retention: logs.RetentionDays.TWO_WEEKS });
    cdk.Aspects.of(app).add(new RequiredTagsCheck(['project', 'env', 'component']), {
      priority: cdk.AspectPriority.READONLY,
    });

    expect(() => app.synth()).toThrow(/Required tag 'component' is missing on 'Galaxy-dev-Untagged'/);
  });

  test('passes when stack and construct carry all required tags', () => {
    const app = taggedApp();
    const stack = new cdk.Stack(app, 'Galaxy-dev-Tagged', {
      env: { account: '123456789012', region: 'us-east-2' },
    });
    cdk.Tags.of(stack).add('component', 'baseline');
    new logs.LogGroup(stack, 'Logs', { retention: logs.RetentionDays.TWO_WEEKS });
    cdk.Aspects.of(app).add(new RequiredTagsCheck(['project', 'env', 'component']), {
      priority: cdk.AspectPriority.READONLY,
    });

    expect(() => app.synth()).not.toThrow();
  });
});

describe('both aspects together on a minimal compliant stack', () => {
  test('synth succeeds with no findings', () => {
    const app = taggedApp();
    const stack = new cdk.Stack(app, 'Galaxy-dev-Compliant', {
      env: { account: '123456789012', region: 'us-east-2' },
    });
    cdk.Tags.of(stack).add('component', 'baseline');
    new logs.LogGroup(stack, 'Logs', { retention: logs.RetentionDays.TWO_WEEKS });
    cdk.Aspects.of(app).add(new RegionConfinementCheck('us-east-2'));
    cdk.Aspects.of(app).add(new RequiredTagsCheck(['project', 'env', 'component']), {
      priority: cdk.AspectPriority.READONLY,
    });

    expect(() => app.synth()).not.toThrow();
  });
});