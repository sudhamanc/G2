import { execFileSync } from 'node:child_process';

/**
 * Resolve the `BUILD_VERSION` injected into the health Lambda at synth time.
 *
 * Strategy (design.md §Handlers / HLD open question "version source"): the git
 * short SHA via `git describe --always --dirty`, which identifies the deployed
 * build precisely and needs no extra plumbing. The `-dirty` suffix marks an
 * uncommitted tree. When git is unavailable (no repo, no binary) we fall back
 * to `0.0.0-dev` so synth never fails on version resolution.
 *
 * The value changes only when the definition changes, so re-deploy idempotency
 * is unaffected; it always satisfies the health contract's "non-empty version".
 */
export function buildVersion(): string {
  try {
    const out = execFileSync('git', ['describe', '--always', '--dirty'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
    return out.length > 0 ? out : '0.0.0-dev';
  } catch {
    return '0.0.0-dev';
  }
}