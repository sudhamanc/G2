import { execFileSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { Duration, ILocalBundling, RemovalPolicy, Tags } from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import type { Construct } from 'constructs';

/**
 * Local (host) bundling for a Galaxy Python service using `uv`.
 *
 * Runs before Docker bundling: `tryBundle` returns `true` when the asset was
 * produced on the host, `false` to fall back to the Docker command. It installs
 * manylinux `aarch64-unknown-linux-gnu` wheels for the Lambda target regardless
 * of host architecture, then copies the service's `src/` tree into the asset
 * output.
 *
 * Any failure (no `uv` on PATH, stale/missing `uv.lock`, install error) returns
 * `false` so CDK falls back to the Docker bundling command. A stale lock fails
 * both paths and surfaces as a synth error — intentional, because the lockfile
 * is part of the definition.
 */
export class UvLocalBundling implements ILocalBundling {
  constructor(private readonly entry: string) {}

  tryBundle(outputDir: string): boolean {
    try {
      // 1. Require `uv` on PATH; otherwise fall back to Docker.
      execFileSync('uv', ['--version'], { stdio: 'ignore' });

      const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-uv-'));
      const requirements = path.join(tmpDir, 'requirements.txt');

      // 2. Export the locked dependencies (project itself excluded).
      execFileSync(
        'uv',
        [
          'export',
          '--project',
          this.entry,
          '--frozen',
          '--no-emit-project',
          '--no-hashes',
          '-o',
          requirements,
        ],
        { stdio: 'ignore' },
      );

      // 3. Install manylinux aarch64 wheels for the Lambda target.
      execFileSync(
        'uv',
        [
          'pip',
          'install',
          '--target',
          outputDir,
          '--python-version',
          '3.13',
          '--python-platform',
          'aarch64-unknown-linux-gnu',
          '--only-binary',
          ':all:',
          '-r',
          requirements,
        ],
        { stdio: 'ignore' },
      );

      // 4. Copy the service source tree into the asset output.
      fs.cpSync(path.join(this.entry, 'src'), outputDir, { recursive: true });

      return true;
    } catch {
      // Any failure falls back to Docker bundling.
      return false;
    }
  }
}

export interface GalaxyPythonFunctionProps {
  /** Component-group tag value applied to this function for clarity. */
  readonly component: string;
  /** Service directory containing `pyproject.toml`, `uv.lock` and `src/`. */
  readonly entry: string;
  /** Handler, e.g. `galaxy_health.handler.handler`. */
  readonly handler: string;
  readonly description?: string;
  readonly environment?: Record<string, string>;
  /** Memory size in MB. Default 256. */
  readonly memorySize?: number;
  /** Invocation timeout. Default 30 seconds. */
  readonly timeout?: Duration;
  /**
   * Force Docker bundling instead of `uv` local bundling. Default `false`; the
   * `GALAXY_DOCKER_BUNDLING=1` environment variable also forces it.
   */
  readonly forceDockerBundling?: boolean;
}

/**
 * Shared Python Lambda construct (galaxy-aws-deploy skill).
 *
 * Python 3.13 on arm64, 256 MB, 30 s timeout, `RemovalPolicy.DESTROY` (dev), and
 * a dedicated CloudWatch Logs log group with 14-day retention. Code is bundled
 * with `uv` local bundling (manylinux aarch64 wheels) and falls back to Docker;
 * set `GALAXY_DOCKER_BUNDLING=1` (or `forceDockerBundling`) to force Docker.
 *
 * No alias is created here — the `live` qualified alias belongs to the future
 * `GalaxyDurableFunction` construct (AGENTS.md §8.3), so this stays alias-free
 * and is not mistaken for a durable function.
 */
export class GalaxyPythonFunction extends lambda.Function {
  constructor(scope: Construct, id: string, props: GalaxyPythonFunctionProps) {
    const forceDocker =
      props.forceDockerBundling === true || process.env.GALAXY_DOCKER_BUNDLING === '1';

    // The log group must exist before super() (the Function consumes it via the
    // `logGroup` prop), and `this` is not accessible before super(), so it is
    // created as a sibling of the function under the same scope. The Function
    // binds it as its own log group regardless of its position in the tree.
    const logGroup = new logs.LogGroup(scope, `${id}-LogGroup`, {
      retention: logs.RetentionDays.TWO_WEEKS,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    super(scope, id, {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      memorySize: props.memorySize ?? 256,
      timeout: props.timeout ?? Duration.seconds(30),
      handler: props.handler,
      description: props.description,
      environment: props.environment,
      logGroup,
      code: lambda.Code.fromAsset(props.entry, {
        bundling: {
          image: lambda.Runtime.PYTHON_3_13.bundlingImage,
          // Docker fallback: install uv inside the SAM Python 3.13 build image
          // and run the same export/install/copy steps against the asset paths.
          command: [
            'bash',
            '-c',
            'pip install --quiet uv' +
              ' && uv export --project /asset-input --frozen --no-emit-project --no-hashes -o /tmp/req.txt' +
              ' && uv pip install --target /asset-output --python-version 3.13' +
              ' --python-platform aarch64-unknown-linux-gnu --only-binary :all: -r /tmp/req.txt' +
              ' && cp -r /asset-input/src/. /asset-output/',
          ],
          local: forceDocker ? undefined : new UvLocalBundling(props.entry),
        },
      }),
    });

    // `removalPolicy` is not a Function prop; the Resource-level removal policy
    // is applied here (dev: destroy on stack delete).
    this.applyRemovalPolicy(RemovalPolicy.DESTROY);

    Tags.of(this).add('component', props.component);
  }
}