import { createHash } from 'node:crypto';
import * as fs from 'node:fs';
import * as path from 'node:path';

/**
 * Custom-resource **content trigger** (board m-2078 — the retired-versions
 * deploy lesson).
 *
 * The seed/migration custom resources are `custom-resources.Provider` CRs whose
 * `onEvent` handler applies a bundled set (DSQL migrations or seed rows). The
 * handlers are idempotent, but CloudFormation re-invokes a custom-resource
 * handler **only when the resource's properties change** — never on a
 * Lambda-code-only update. With `properties: {}` (only `ServiceToken`), a change
 * that adds migrations to an *existing* stack (bundled into the migration
 * Lambda) left the CR un-re-invoked and the migrations unapplied (the
 * product-ordering ledger stopped at 0019 while 0020-0023 were bundled).
 *
 * The durable fix is the idiomatic CloudFormation approach: give the CR a
 * property that changes **whenever the bundled set changes**, so CFN sees a
 * property delta and re-invokes the handler. {@link bundledContentHash} computes
 * exactly that: a deterministic SHA-256 (truncated to 16 hex chars, the
 * `build-version.ts` convention) over the bundled source tree.
 *
 * Scope: the hash covers the Lambda's shipped source — the `src/` subtree of the
 * entry when present (what `UvLocalBundling`/the Docker fallback copy into the
 * asset), otherwise the whole entry. Build artifacts (`__pycache__`, `*.pyc`,
 * virtualenvs, caches, `*.egg-info`, `dist`) are excluded so they never cause a
 * spurious re-invocation. The result is deterministic (same content → same hash,
 * so an unchanged redeploy does NOT re-invoke the CR) and changes as soon as any
 * bundled file is added, removed or edited.
 *
 * Usage: `properties: { contentHash: bundledContentHash(fn.entry) }` on every
 * migration/seed CR, where `fn` is the CR's `onEvent` `GalaxyPythonFunction`.
 */

/** Directory names skipped while walking the tree (build artifacts / caches). */
const EXCLUDED_DIRS = new Set([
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

/** File-name patterns skipped while walking the tree. */
const EXCLUDED_FILE = /(\.pyc|\.pyo|\.DS_Store)$/;

/**
 * Deterministic content hash of the source bundled into a Lambda `entry`.
 *
 * Returns the first 16 hex characters of the SHA-256 over the sorted
 * `<relative-path>\0<file-contents>` pairs of the bundled tree (the `src/`
 * subtree when present, else the whole entry). Use it as a custom-resource
 * property so CloudFormation re-invokes the CR whenever the bundled
 * migrations/seeds change.
 *
 * @param entry the Lambda asset entry directory (the `entry` passed to
 *   {@link GalaxyPythonFunction}).
 * @throws if `entry` does not exist (synth must fail loudly, never hash nothing).
 */
export function bundledContentHash(entry: string): string {
  if (!fs.existsSync(entry) || !fs.statSync(entry).isDirectory()) {
    throw new Error(`bundledContentHash: entry directory does not exist: ${entry}`);
  }
  // The bundler ships `entry/src` (UvLocalBundling copies `src/` into the asset;
  // the Docker fallback does `cp -r /asset-input/src/. /asset-output/`). Hash
  // that subtree when present so the trigger tracks the shipped code; fall back
  // to the whole entry for a layout without `src/`.
  const srcDir = path.join(entry, 'src');
  const root = fs.existsSync(srcDir) && fs.statSync(srcDir).isDirectory() ? srcDir : entry;

  const files: string[] = [];
  collect(root, root, files);
  files.sort();

  const hash = createHash('sha256');
  for (const rel of files) {
    hash.update(rel);
    hash.update('\0');
    hash.update(fs.readFileSync(path.join(root, rel)));
    hash.update('\0');
  }
  return hash.digest('hex').slice(0, 16);
}

/** Recursively collect the relative paths of all non-excluded files under `dir`. */
function collect(root: string, dir: string, out: string[]): void {
  for (const name of fs.readdirSync(dir)) {
    const full = path.join(dir, name);
    const stat = fs.statSync(full);
    if (stat.isDirectory()) {
      if (EXCLUDED_DIRS.has(name) || name.endsWith('.egg-info')) {
        continue;
      }
      collect(root, full, out);
    } else if (stat.isFile()) {
      if (EXCLUDED_FILE.test(name)) {
        continue;
      }
      out.push(path.relative(root, full));
    }
  }
}
