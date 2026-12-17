import { execFileSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { Duration, ILocalBundling, RemovalPolicy, Tags } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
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

      // 2. Export the locked dependencies (project itself excluded; dev group
      // excluded — dev tools like pytest must never ship in the Lambda asset).
      execFileSync(
        'uv',
        [
          'export',
          '--project',
          this.entry,
          '--frozen',
          '--no-emit-project',
          '--no-hashes',
          '--no-dev',
          '-o',
          requirements,
        ],
        { stdio: 'ignore' },
      );

      // 2b. Drop editable workspace references (`-e ./packages/...`) from the
      // exported requirements. `uv export` emits uv workspace/path dependencies
      // (e.g. `galaxy-common`) as editable installs; those are incompatible with
      // `--only-binary :all:` and resolve relative to the wrong directory during
      // bundling. The workspace library *sources* are copied explicitly in step 5
      // (their third-party deps remain in `requirements.txt`), so these editable
      // lines are removed here.
      const filteredRequirements = fs
        .readFileSync(requirements, 'utf8')
        .split('\n')
        .filter((line) => !/^-e\s/.test(line.trim()))
        .join('\n');
      fs.writeFileSync(requirements, filteredRequirements);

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

      // 5. Copy uv workspace library sources (e.g. packages/py-common).
      // `uv export --no-emit-project` emits the locked *third-party* dependencies
      // but NOT the workspace/path-dependency sources themselves, so a service
      // that imports `galaxy_common` would otherwise ship without it. The
      // library's own third-party deps are already in `requirements.txt` (they
      // are transitive deps of the service), so copying the source is enough.
      for (const libSrc of findWorkspaceLibrarySrcs(this.entry)) {
        fs.cpSync(libSrc, outputDir, { recursive: true });
      }

      return true;
    } catch {
      // Any failure falls back to Docker bundling.
      return false;
    }
  }
}

/**
 * Locate the uv workspace root (the directory whose `pyproject.toml` declares
 * `[tool.uv.workspace]`) by walking up from `entry`. Returns `undefined` when
 * no workspace root is found (e.g. a standalone package outside the repo).
 */
function findWorkspaceRoot(entry: string): string | undefined {
  let dir = path.resolve(entry);
  for (;;) {
    const pyproject = path.join(dir, 'pyproject.toml');
    if (
      fs.existsSync(pyproject) &&
      fs.readFileSync(pyproject, 'utf8').includes('[tool.uv.workspace]')
    ) {
      return dir;
    }
    const parent = path.dirname(dir);
    if (parent === dir) {
      return undefined;
    }
    dir = parent;
  }
}

/**
 * Return the `src/` directories of the Python **library** packages in the uv
 * workspace (convention: `packages/<name>/` with a `pyproject.toml` and a
 * `src/`). These are the shared dependencies (currently `packages/py-common`)
 * that `uv export` does not emit and that must be copied into the asset.
 * TypeScript-only packages (no `pyproject.toml`) are skipped.
 */
export function findWorkspaceLibrarySrcs(entry: string): string[] {
  const root = findWorkspaceRoot(entry);
  if (root === undefined) {
    return [];
  }
  const packagesDir = path.join(root, 'packages');
  if (!fs.existsSync(packagesDir)) {
    return [];
  }
  const entryResolved = path.resolve(entry);
  const results: string[] = [];
  for (const name of fs.readdirSync(packagesDir)) {
    const pkgDir = path.join(packagesDir, name);
    const srcDir = path.join(pkgDir, 'src');
    if (
      fs.statSync(pkgDir).isDirectory() &&
      fs.existsSync(srcDir) &&
      fs.existsSync(path.join(pkgDir, 'pyproject.toml')) &&
      path.resolve(pkgDir) !== entryResolved
    ) {
      results.push(srcDir);
    }
  }
  return results;
}

export interface GalaxyPythonFunctionProps {
  /** Component-group tag value applied to this function for clarity. */
  readonly component: string;
  /** Service directory containing `pyproject.toml`, `uv.lock` and `src/`. */
  readonly entry: string;
  /** Handler, e.g. `galaxy_health.handler.handler`. */
  readonly handler: string;
  /**
   * Explicit Lambda function name (add-orchestration task 7.2). Set by the
   * orchestration plan-item durable function so its ARN is DETERMINISTIC —
   * the IntegrationHub stack builds the TM-ORCH-03 grant as an ARN string
   * (board m-0751 precedent; a cross-stack token reference would close a CFN
   * cycle). Safe with `durableConfig` because the function is CREATED with
   * its durable configuration (the AWS docs' replacement caveat applies only
   * to ADDING durability to an existing function). Omitted everywhere else
   * (CDK generates the name).
   */
  readonly functionName?: string;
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
  /**
   * Least-privilege permissions for this function's execution role (design ›
   * Security and IAM). When set, an explicit execution role is created carrying
   * the standard CloudWatch Logs policy plus these statements; when omitted,
   * CDK auto-creates the minimal default role. `cdk-nag` `AwsSolutions-IAM4`
   * (the AWS-managed Logs policy) is acknowledged per function in the app entry.
   */
  readonly policyStatements?: iam.PolicyStatement[];
  /**
   * Additional AWS-managed policies attached to the explicit execution role
   * (add-model-registry design › §10: `AWSXRayDaemonWriteAccess` for the
   * X-Ray traces). Only applied when {@link policyStatements} is set (an
   * explicit role exists); a function without statements has no role to attach
   * them to.
   */
  readonly additionalManagedPolicies?: iam.IManagedPolicy[];
  /**
   * Lambda Durable Functions configuration (add-orchestration task 7.2;
   * ADR-0020). When set, the function is created WITH durable execution
   * enabled — it can only be enabled at creation, never added to an existing
   * function (a replacement would be required, and the AWS docs forbid an
   * explicit `functionName` in that path). Two effects:
   *  1. the explicit execution role (created when {@link policyStatements} is
   *     set) attaches the AWS-managed
   *     `service-role/AWSLambdaBasicDurableExecutionRolePolicy` (the
   *     checkpoint permissions — `lambda:CheckpointDurableExecution` +
   *     `lambda:GetDurableExecutionState`) INSTEAD of the standard
   *     `AWSLambdaBasicExecutionRole`;
   *  2. the `durableConfig` is passed through to the Lambda function (CDK
   *     renders `DurableConfig` on `AWS::Lambda::Function`).
   * The `live` alias + qualified-ARN invocation convention lives in the
   * {@link GalaxyDurableFunction} construct, which wraps this one.
   */
  readonly durableConfig?: lambda.DurableConfig;
}

/**
 * Shared Python Lambda construct (galaxy-aws-deploy skill).
 *
 * Python 3.13 on arm64, 256 MB, 30 s timeout, `RemovalPolicy.DESTROY` (dev), and
 * a dedicated CloudWatch Logs log group with 14-day retention. Code is bundled
 * with `uv` local bundling (manylinux aarch64 wheels) and falls back to Docker;
 * set `GALAXY_DOCKER_BUNDLING=1` (or `forceDockerBundling`) to force Docker.
 *
 * No alias is created here — the `live` qualified alias belongs to the
 * {@link GalaxyDurableFunction} construct (AGENTS.md §8.3), so this stays
 * alias-free and is not mistaken for a durable function. The `durableConfig`
 * prop (add-orchestration task 7.2) enables durable execution at creation and
 * swaps the role's managed policy to
 * `AWSLambdaBasicDurableExecutionRolePolicy`; the alias convention still lives
 * in {@link GalaxyDurableFunction}.
 */
export class GalaxyPythonFunction extends lambda.Function {
  /**
   * The asset entry directory this function bundles (the `entry` prop). Exposed
   * so custom-resource CRs built on this function can derive a content trigger
   * (`bundledContentHash(fn.entry)`, board m-2078) without re-deriving the path.
   */
  public readonly entry: string;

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

    // When least-privilege statements are supplied, create an explicit execution
    // role (standard CloudWatch Logs policy + the scoped statements) before
    // super(); otherwise CDK auto-creates the minimal default role. The role is
    // a sibling of the function under the same scope (same pattern as the log
    // group, since `this` is unavailable before super()).
    //
    // Durable functions (add-orchestration task 7.2; ADR-0020): when
    // `durableConfig` is set, the role attaches the AWS-managed
    // AWSLambdaBasicDurableExecutionRolePolicy (the checkpoint permissions)
    // INSTEAD of the standard AWSLambdaBasicExecutionRole — CDK only
    // auto-attaches the durable policy when it creates the role itself, so an
    // explicit role must attach it explicitly (the durable IaC doc's pattern).
    let executionRole: iam.IRole | undefined;
    const policyStatements = props.policyStatements ?? [];
    if (policyStatements.length > 0) {
      const role = new iam.Role(scope, `${id}-ExecutionRole`, {
        assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
        description: props.description ?? `Galaxy ${id} execution role`,
      });
      role.addManagedPolicy(
        iam.ManagedPolicy.fromAwsManagedPolicyName(
          props.durableConfig
            ? 'service-role/AWSLambdaBasicDurableExecutionRolePolicy'
            : 'service-role/AWSLambdaBasicExecutionRole',
        ),
      );
      for (const statement of policyStatements) {
        role.addToPolicy(statement);
      }
      for (const managedPolicy of props.additionalManagedPolicies ?? []) {
        role.addManagedPolicy(managedPolicy);
      }
      executionRole = role;
    }

    super(scope, id, {
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      functionName: props.functionName,
      memorySize: props.memorySize ?? 256,
      timeout: props.timeout ?? Duration.seconds(30),
      handler: props.handler,
      description: props.description,
      environment: {
        // Powertools serializes the EMF metric set once it reaches
        // MAX_METRICS = 100 and REQUIRES a namespace; without one,
        // add_metric raises SchemaValidationError and the invocation 500s on
        // roughly every 100th warm call (test-3, add-identity-access). The
        // default namespace is the documented Galaxy value (py-common README);
        // a caller-supplied value wins.
        POWERTOOLS_METRICS_NAMESPACE: 'Galaxy',
        ...props.environment,
      },
      role: executionRole,
      logGroup,
      // Durable execution (add-orchestration task 7.2; ADR-0020): rendered as
      // `DurableConfig` on AWS::Lambda::Function — enabled AT CREATION only.
      durableConfig: props.durableConfig,
      code: lambda.Code.fromAsset(props.entry, {
        bundling: {
          image: lambda.Runtime.PYTHON_3_13.bundlingImage,
          // Docker fallback: install uv inside the SAM Python 3.13 build image
          // and run the same export/install/copy steps against the asset paths.
          //
          // Known limitation: the Docker container only mounts the service asset
          // (`/asset-input`), so it cannot copy the uv workspace library sources
          // (packages/py-common) that `UvLocalBundling` copies on the host. The
          // local `uv` path is the standard bundling route (galaxy-aws-deploy
          // skill) and includes them; the Docker fallback is only reached when
          // `uv` is unavailable, and a service importing `galaxy_common` bundled
          // that way would need the workspace libs mounted separately.
          command: [
            'bash',
            '-c',
            'pip install --quiet uv' +
              ' && uv export --project /asset-input --frozen --no-emit-project --no-hashes --no-dev -o /tmp/req.txt' +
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

    this.entry = props.entry;
    Tags.of(this).add('component', props.component);
  }
}