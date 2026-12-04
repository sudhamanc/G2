import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';

/**
 * Resolve the `BUILD_VERSION` injected into the health Lambda at synth time.
 *
 * Strategy (design.md › Seed / demo path, HLD open question 8 — closes the
 * baseline TM-01 fingerprint finding): the value is an **opaque** build
 * identifier — the first 16 hex characters of `sha256(<git describe output>)`.
 * It is deterministic (same git SHA → same hash, so re-deploy idempotency is
 * unaffected), stable across calls, and reveals **no** source-control detail
 * (no branch, tag, commit count or SHA substring is visible). When git is
 * unavailable (no repo, no binary) or produces no output the literal
 * `0.0.0-dev` is returned — already non-revealing — so synth never fails on
 * version resolution.
 *
 * The `platform-baseline` health spec still holds: it requires only a non-empty
 * version string.
 */

/** Fallback when git is unavailable or yields no output. */
export const BUILD_VERSION_FALLBACK = '0.0.0-dev';

/**
 * Pure, deterministic hash of a `git describe` string. Exported for unit tests
 * (determinism: same input → same output; no input substring leaks).
 */
export function hashGitDescribe(gitDescribe: string): string {
  return createHash('sha256').update(gitDescribe).digest('hex').slice(0, 16);
}

/**
 * Resolve the opaque build version. Returns {@link BUILD_VERSION_FALLBACK} when
 * git is unavailable or produces no output; otherwise the truncated SHA-256 of
 * `git describe --always --dirty`.
 */
export function buildVersion(): string {
  let out: string;
  try {
    out = execFileSync('git', ['describe', '--always', '--dirty'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    }).trim();
  } catch {
    return BUILD_VERSION_FALLBACK;
  }
  if (out.length === 0) {
    return BUILD_VERSION_FALLBACK;
  }
  return hashGitDescribe(out);
}