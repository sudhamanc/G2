import { BUILD_VERSION_FALLBACK, buildVersion, hashGitDescribe } from '../lib/build-version';

/**
 * Build-version tests (add-identity-access task 5.7 — closes the baseline TM-01
 * fingerprint finding). The version is an opaque build identifier: the first 16
 * hex chars of sha256(<git describe>), deterministic and revealing no
 * source-control detail.
 */

describe('hashGitDescribe (pure)', () => {
  test('determinism: same input → same hash', () => {
    const input = 'v1.2.3-4-gabcdef1';
    expect(hashGitDescribe(input)).toBe(hashGitDescribe(input));
  });

  test('produces a 16-character lowercase hex string', () => {
    expect(hashGitDescribe('v0.1.0-12-g1a2b3c4')).toMatch(/^[0-9a-f]{16}$/);
  });

  test('different inputs produce different hashes', () => {
    expect(hashGitDescribe('input-a')).not.toBe(hashGitDescribe('input-b'));
  });

  test('no git SHA substring leaks into the hash', () => {
    const gitDescribe = 'v1.0.0-5-g1a2b3c4d5e6f7a8';
    const hash = hashGitDescribe(gitDescribe);
    // The hash must not reveal the git describe output or its SHA/branch/count
    // fragments (the whole point of the opaque identifier).
    expect(hash).not.toContain(gitDescribe);
    expect(hash).not.toContain('1a2b3c4d5e6f7a8');
    expect(hash).not.toContain('g1a2b3c4');
    expect(hash).not.toContain('v1.0.0');
  });
});

describe('buildVersion (resolves from the repo)', () => {
  test('stable across calls', () => {
    expect(buildVersion()).toBe(buildVersion());
  });

  test('returns either the fallback or a 16-char hex hash (never a git SHA)', () => {
    const version = buildVersion();
    expect(version.length).toBeGreaterThan(0);
    const isFallback = version === BUILD_VERSION_FALLBACK;
    const isHexHash = /^[0-9a-f]{16}$/.test(version);
    expect(isFallback || isHexHash).toBe(true);
    // The fallback is the only non-hex value; a resolved version is always the
    // opaque 16-char hash, never a git describe string.
    if (!isFallback) {
      expect(version).not.toMatch(/g[0-9a-f]{7,}/);
    }
  });
});