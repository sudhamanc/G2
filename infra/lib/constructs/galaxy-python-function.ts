import { createHash, type Hash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { Duration, ILocalBundling, RemovalPolicy, Tags } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import type { Construct } from 'constructs';

/** Target Python runtime version/platform for Lambda wheels. */
const PYTHON_VERSION = '3.13';
const PYTHON_PLATFORM = 'aarch64-unknown-linux-gnu';

/** Optional override for the persistent dependency bundle cache directory. */
const BUNDLE_CACHE_DIR_ENV = 'GALAXY_BUNDLE_CACHE_DIR';

/** Directory names that are build artifacts/caches and never ship in an asset. */
const EXCLUDED_SOURCE_DIRS = new Set([
  '__pycache__',
  '.venv',
  'venv',
  'node_modules',
  '.pytest_cache',
  '.mypy_cache',
  '.ruff_cache',
  '.tox',
  'dist',
  'build',
  '.git',
]);

/** File-name patterns that are build artifacts and never ship in an asset. */
const EXCLUDED_SOURCE_FILE = /(\.pyc|\.pyo|\.DS_Store)$/;

/** Memoized `uv --version` (one spawn per synth process instead of per asset). */
let uvVersionCache: string | undefined;
/** In-process memo of the exported requirements file per dependency key. */
const requirementsCache = new Map<string, string>();
/** In-process memo of dependency keys per entry (pyproject/lock are immutable during a synth). */
const dependencyKeyCache = new Map<string, string>();
/** In-process memo of content-addressed asset keys per (entry, requirements file). */
const assetKeyCache = new Map<string, string>();

function uvVersion(): string {
  if (uvVersionCache !== undefined) return uvVersionCache;
  const out = execFileSync('uv', ['--version'], {
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'ignore'],
  }).trim();
  uvVersionCache = out;
  return out;
}

function bundleCacheRoot(): string {
  const configured = process.env[BUNDLE_CACHE_DIR_ENV];
  const root =
    configured !== undefined && configured.trim() !== ''
      ? configured
      : path.join(os.tmpdir(), 'galaxy-uv-bundle-cache');
  fs.mkdirSync(root, { recursive: true });
  return root;
}

/**
 * Stable key for the dependency inputs of a service: its `pyproject.toml`,
 * the workspace `pyproject.toml`/`uv.lock` (or the entry's own `uv.lock`), and
 * the `uv` version. A change to any of these invalidates the cached export.
 */
function dependencyExportKey(entry: string): string {
  const cached = dependencyKeyCache.get(entry);
  if (cached !== undefined) return cached;
  const workspaceRoot = findWorkspaceRoot(entry);
  const files: string[] = [path.join(entry, 'pyproject.toml')];
  if (workspaceRoot !== undefined) {
    files.push(path.join(workspaceRoot, 'pyproject.toml'), path.join(workspaceRoot, 'uv.lock'));
  } else {
    files.push(path.join(entry, 'uv.lock'));
  }
  const hash = createHash('sha256');
  hash.update(uvVersion());
  for (const file of files) {
    hash.update(file);
    hash.update('\0');
    if (fs.existsSync(file)) hash.update(fs.readFileSync(file));
    hash.update('\0');
  }
  const key = hash.digest('hex');
  dependencyKeyCache.set(entry, key);
  return key;
}

/**
 * Export and filter the locked production requirements for `entry`, returning
 * the path to a cached requirements file.
 *
 * The exported requirements are cached persistently (keyed by the dependency
 * inputs) so repeated synths and parallel CDK test workers never re-run
 * `uv export` for an unchanged service. The actual wheel install still goes
 * through `uv pip install`, whose own content cache serves the target asset
 * with hardlinks in milliseconds. Editable workspace references
 * (`-e ./packages/...`) are dropped because workspace library sources are
 * copied separately.
 */
function exportRequirementsFile(entry: string): string {
  const exportKey = dependencyExportKey(entry);
  const inMemory = requirementsCache.get(exportKey);
  if (inMemory !== undefined && fs.existsSync(inMemory)) return inMemory;

  const cacheRoot = bundleCacheRoot();
  const requirementsFile = path.join(cacheRoot, `requirements-${exportKey}.txt`);
  if (fs.existsSync(requirementsFile)) {
    requirementsCache.set(exportKey, requirementsFile);
    return requirementsFile;
  }

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-uv-export-'));
  try {
    const rawFile = path.join(tmpDir, 'requirements.txt');
    execFileSync(
      'uv',
      [
        'export',
        '--project',
        entry,
        '--frozen',
        '--no-emit-project',
        '--no-hashes',
        '--no-dev',
        '-o',
        rawFile,
      ],
      { stdio: 'ignore' },
    );
    const filtered = fs
      .readFileSync(rawFile, 'utf8')
      .split('\n')
      .filter((line) => !/^-e\s/.test(line.trim()))
      .join('\n');
    const tmpCacheFile = `${requirementsFile}.tmp-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    fs.writeFileSync(tmpCacheFile, filtered);
    try {
      fs.renameSync(tmpCacheFile, requirementsFile);
    } catch {
      fs.rmSync(tmpCacheFile, { force: true });
    }
    requirementsCache.set(exportKey, requirementsFile);
    return requirementsFile;
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

/** Copy service/library source into the asset, excluding build artifacts/caches. */
function copySourceTree(srcDir: string, destDir: string): void {
  fs.cpSync(srcDir, destDir, {
    recursive: true,
    filter: (src) => {
      const base = path.basename(src);
      if (EXCLUDED_SOURCE_DIRS.has(base)) return false;
      if (EXCLUDED_SOURCE_FILE.test(base)) return false;
      return true;
    },
  });
}

/** Bump when the bundled asset's hash inputs/layout change. */
const ASSET_HASH_FORMAT = 'v1';

/**
 * Hash the relative paths and contents of a source tree with the same
 * exclusions copySourceTree applies, so the asset hash changes on any shipped
 * source edit (and never on caches or build output).
 */
function hashSourceTree(root: string, hash: Hash): void {
  const walk = (dir: string, rel: string): void => {
    if (!fs.existsSync(dir)) return;
    const entries = fs
      .readdirSync(dir, { withFileTypes: true })
      .sort((a, b) => a.name.localeCompare(b.name));
    for (const entry of entries) {
      if (EXCLUDED_SOURCE_DIRS.has(entry.name)) continue;
      if (EXCLUDED_SOURCE_FILE.test(entry.name)) continue;
      const absolute = path.join(dir, entry.name);
      const relative = rel === '' ? entry.name : `${rel}/${entry.name}`;
      if (entry.isDirectory()) {
        walk(absolute, relative);
      } else if (entry.isSymbolicLink()) {
        hash.update(relative);
        hash.update('\0link:');
        hash.update(fs.readlinkSync(absolute));
        hash.update('\0');
      } else if (entry.isFile()) {
        hash.update(relative);
        hash.update('\0');
        hash.update(fs.readFileSync(absolute));
        hash.update('\0');
      }
    }
  };
  walk(root, '');
}

/**
 * Content key for one bundled Python asset: the shipped sources (service
 * `src/` plus uv-workspace library sources), the filtered requirements and the
 * target platform/uv version. Supplied to CDK as the asset's custom hash so
 * CDK can reuse an already-staged `asset.<hash>/` directory on the next synth
 * without re-bundling or re-fingerprinting gigabytes of installed wheels.
 */
function assetCacheKey(entry: string, requirementsFile: string): string {
  const hash = createHash('sha256');
  hash.update(ASSET_HASH_FORMAT);
  hash.update('\0');
  hash.update(uvVersion());
  hash.update('\0');
  hash.update(PYTHON_VERSION);
  hash.update('\0');
  hash.update(PYTHON_PLATFORM);
  hash.update('\0requirements\0');
  hash.update(fs.readFileSync(requirementsFile));
  hash.update('\0service\0');
  hashSourceTree(path.join(entry, 'src'), hash);
  const workspaceRoot = findWorkspaceRoot(entry);
  for (const libSrc of findWorkspaceLibrarySrcs(entry).sort()) {
    hash.update('\0lib\0');
    hash.update(
      workspaceRoot !== undefined
        ? path.relative(workspaceRoot, libSrc)
        : path.basename(path.dirname(libSrc)),
    );
    hash.update('\0');
    hashSourceTree(libSrc, hash);
  }
  return hash.digest('hex');
}

/** Memoized {@link assetCacheKey} (sources cannot change during one synth). */
function cachedAssetKey(entry: string, requirementsFile: string): string {
  const memoKey = `${entry}\0${requirementsFile}`;
  const cached = assetKeyCache.get(memoKey);
  if (cached !== undefined) return cached;
  const key = assetCacheKey(entry, requirementsFile);
  assetKeyCache.set(memoKey, key);
  return key;
}

/**
 * Local (host) bundling for a Galaxy Python service using `uv`.
 *
 * Runs before Docker bundling: `tryBundle` returns `true` when the asset was
 * produced on the host, `false` to fall back to the Docker command. It installs
 * manylinux `aarch64-unknown-linux-gnu` wheels for the Lambda target regardless
 * of host architecture, then copies the service's `src/` tree into the asset
 * output.
 *
 * Asset reuse: the function passes a content hash of every shipped input as
 * CDK's custom asset hash. CDK then stages under `asset.<hash>/` and skips
 * both bundling and its default OUTPUT fingerprinting when that directory
 * already exists in the cloud-assembly output — so a repeated synth (same
 * output dir) only builds the assets whose sources/lock changed.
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
      // 1. Require `uv` on PATH (memoized per process) and resolve the locked
      // production requirements (cached persistently by dependency inputs).
      const requirementsFile = exportRequirementsFile(this.entry);

      // 2. Install manylinux aarch64 wheels for the Lambda target. `uv`'s own
      // cache hardlinks the pinned wheels into the asset output (fast: no
      // per-file JS copy loop over thousands of files).
      execFileSync(
        'uv',
        [
          'pip',
          'install',
          '--target',
          outputDir,
          '--python-version',
          PYTHON_VERSION,
          '--python-platform',
          PYTHON_PLATFORM,
          '--only-binary',
          ':all:',
          '-r',
          requirementsFile,
        ],
        { stdio: 'ignore' },
      );

      // 3. Copy the service source tree into the asset output, excluding
      // build artifacts/caches so test runs never bloat or invalidate assets.
      copySourceTree(path.join(this.entry, 'src'), outputDir);

      // 4. Copy uv workspace library sources (e.g. packages/py-common).
      // `uv export --no-emit-project` emits the locked *third-party* dependencies
      // but NOT the workspace/path-dependency sources themselves, so a service
      // that imports `galaxy_common` would otherwise ship without it. The
      // library's own third-party deps are already in `requirements.txt` (they
      // are transitive deps of the service), so copying the source is enough.
      for (const libSrc of findWorkspaceLibrarySrcs(this.entry)) {
        copySourceTree(libSrc, outputDir);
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

    // Supply a CUSTOM asset hash that covers every shipped input (service src,
    // uv-workspace library sources, locked requirements, target platform/uv).
    // With a known hash, CDK stages the bundled output under that name and
    // skips its default OUTPUT fingerprint — which would otherwise re-read and
    // hash ~2.9 GB of installed wheels on every synth. Falls back to CDK's
    // default hash when uv/local bundling is unavailable (Docker fallback).
    let assetHash: string | undefined;
    if (!forceDocker) {
      try {
        assetHash = cachedAssetKey(props.entry, exportRequirementsFile(props.entry));
      } catch {
        assetHash = undefined;
      }
    }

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
        assetHash,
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