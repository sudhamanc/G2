import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { bundledContentHash } from '../lib/cr-trigger';

/**
 * Unit tests for the custom-resource content trigger (board m-2078).
 *
 * The migration/seed CRs carry `contentHash: bundledContentHash(fn.entry)` so
 * CloudFormation re-invokes the CR whenever the bundled set changes (CFN only
 * re-invokes a custom resource on a PROPERTY change, never on a Lambda-code-only
 * update). These tests pin the two properties the fix depends on:
 *  - **determinism** — unchanged content yields the same hash, so a no-change
 *    redeploy does NOT spuriously re-invoke the CR;
 *  - **change detection** — any added/removed/edited bundled file changes the
 *    hash, so the CR re-invokes and the new migrations/seeds apply.
 * Plus the scoping/exclusion rules (the `src/` subtree, build artifacts skipped).
 */

let tmpRoot: string;

beforeEach(() => {
  tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'galaxy-cr-trigger-'));
});

afterEach(() => {
  fs.rmSync(tmpRoot, { recursive: true, force: true });
});

/** Create a file (with parent dirs) under `root` and return its path. */
function write(root: string, rel: string, contents: string): string {
  const full = path.join(root, rel);
  fs.mkdirSync(path.dirname(full), { recursive: true });
  fs.writeFileSync(full, contents);
  return full;
}

describe('bundledContentHash — determinism (no spurious re-invocation)', () => {
  test('the same content hashes identically across calls', () => {
    const entry = path.join(tmpRoot, 'pkg');
    write(entry, 'src/handler.py', 'def lambda_handler(event, context):\n    return {}\n');
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int);');
    write(entry, 'src/sql/0002_b.sql', 'CREATE TABLE b (id int);');

    const first = bundledContentHash(entry);
    const second = bundledContentHash(entry);
    expect(first).toBe(second);
  });

  test('rewriting a file with identical bytes does not change the hash', () => {
    const entry = path.join(tmpRoot, 'pkg');
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int);');
    const before = bundledContentHash(entry);
    // Rewrite the same bytes (e.g. a checkout touch) — content is unchanged.
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int);');
    expect(bundledContentHash(entry)).toBe(before);
  });

  test('the hash is a 16-char lowercase hex string (build-version convention)', () => {
    const entry = path.join(tmpRoot, 'pkg');
    write(entry, 'src/a.sql', 'SELECT 1;');
    expect(bundledContentHash(entry)).toMatch(/^[0-9a-f]{16}$/);
  });
});

describe('bundledContentHash — change detection (CR re-invokes on new migrations)', () => {
  test('adding a migration file changes the hash', () => {
    const entry = path.join(tmpRoot, 'pkg');
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int);');
    const before = bundledContentHash(entry);
    write(entry, 'src/sql/0002_b.sql', 'CREATE TABLE b (id int);');
    expect(bundledContentHash(entry)).not.toBe(before);
  });

  test('editing a migration file changes the hash', () => {
    const entry = path.join(tmpRoot, 'pkg');
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int);');
    const before = bundledContentHash(entry);
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int, name text);');
    expect(bundledContentHash(entry)).not.toBe(before);
  });

  test('removing a migration file changes the hash', () => {
    const entry = path.join(tmpRoot, 'pkg');
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int);');
    write(entry, 'src/sql/0002_b.sql', 'CREATE TABLE b (id int);');
    const before = bundledContentHash(entry);
    fs.rmSync(path.join(entry, 'src/sql/0002_b.sql'));
    expect(bundledContentHash(entry)).not.toBe(before);
  });

  test('the order of files on disk does not matter (sorted before hashing)', () => {
    const entryA = path.join(tmpRoot, 'a');
    const entryB = path.join(tmpRoot, 'b');
    // Same two files, written in opposite orders.
    write(entryA, 'src/0001_a.sql', 'A');
    write(entryA, 'src/0002_b.sql', 'B');
    write(entryB, 'src/0002_b.sql', 'B');
    write(entryB, 'src/0001_a.sql', 'A');
    expect(bundledContentHash(entryA)).toBe(bundledContentHash(entryB));
  });
});

describe('bundledContentHash — scoping and exclusions', () => {
  test('changes outside src/ do not change the hash (src/ subtree is the trigger)', () => {
    const entry = path.join(tmpRoot, 'pkg');
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int);');
    write(entry, 'pyproject.toml', '[project]\nname = "pkg"\n');
    write(entry, 'tests/test_x.py', 'def test_x():\n    assert True\n');
    const before = bundledContentHash(entry);
    // A test/manifest change is NOT bundled source — the CR must not re-invoke.
    write(entry, 'tests/test_x.py', 'def test_x():\n    assert False\n');
    write(entry, 'pyproject.toml', '[project]\nname = "pkg"\nversion = "2"\n');
    expect(bundledContentHash(entry)).toBe(before);
  });

  test('build artifacts (__pycache__, *.pyc) are excluded', () => {
    const entry = path.join(tmpRoot, 'pkg');
    write(entry, 'src/sql/0001_a.sql', 'CREATE TABLE a (id int);');
    const before = bundledContentHash(entry);
    write(entry, 'src/__pycache__/handler.cpython-313.pyc', 'binary-ish');
    write(entry, 'src/galaxy_pkg/handler.py', 'x = 1\n');
    write(entry, 'src/galaxy_pkg/__pycache__/handler.cpython-313.pyc', 'binary-ish');
    // The new .py source changes the hash; the .pyc artifacts alone would not.
    expect(bundledContentHash(entry)).not.toBe(before);

    const withoutPyc = bundledContentHash(entry);
    fs.rmSync(path.join(entry, 'src/__pycache__'), { recursive: true, force: true });
    fs.rmSync(path.join(entry, 'src/galaxy_pkg/__pycache__'), { recursive: true, force: true });
    expect(bundledContentHash(entry)).toBe(withoutPyc);
  });

  test('an entry without src/ hashes the whole tree (fallback)', () => {
    const entry = path.join(tmpRoot, 'flat');
    write(entry, 'handler.py', 'def lambda_handler(event, context):\n    return {}\n');
    const before = bundledContentHash(entry);
    write(entry, 'data.sql', 'SELECT 1;');
    expect(bundledContentHash(entry)).not.toBe(before);
  });

  test('throws when the entry directory does not exist (synth fails loudly)', () => {
    const missing = path.join(tmpRoot, 'does-not-exist');
    expect(() => bundledContentHash(missing)).toThrow(/does not exist/);
  });
});
