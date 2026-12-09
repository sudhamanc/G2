/**
 * Smoke-test script tests (add-platform-baseline task 5.4 test hardening).
 *
 * `scripts/smoke-test.mjs` had no committed automated test; these cover its
 * observable contract and error paths (threat model T2 false-green guard and
 * TM-03 URL guard) by spawning the script as a subprocess against local stub
 * servers. Run with the Node built-in test runner from the repository root:
 *
 *     node --test tests/scripts/
 *
 * No AWS, no network beyond 127.0.0.1. Timeouts are driven by the script's
 * own SMOKE_TIMEOUT_S / SMOKE_POLL_INTERVAL_S env vars so each case is fast.
 */
import { test } from 'node:test';
import assert from 'node:assert';
import { spawn } from 'node:child_process';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const SCRIPT = path.join(ROOT, 'scripts', 'smoke-test.mjs');

/** Run the smoke script; resolve with { code, stdout, stderr }. Never rejects. */
function runSmoke(args, env = {}) {
  return new Promise((resolve) => {
    const child = spawn('node', [SCRIPT, ...args], {
      cwd: ROOT,
      env: { ...process.env, SMOKE_TIMEOUT_S: '2', SMOKE_POLL_INTERVAL_S: '1', ...env },
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (d) => {
      stdout += d;
    });
    child.stderr.on('data', (d) => {
      stderr += d;
    });
    child.on('close', (code) => resolve({ code, stdout, stderr }));
  });
}

/** Start a stub HTTP server responding with `body` (status 200). Returns { url, close, requests }. */
function startStub(body) {
  return new Promise((resolve) => {
    const requests = [];
    const server = http.createServer((req, res) => {
      requests.push({ headers: req.headers, method: req.method, url: req.url });
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(typeof body === 'string' ? body : JSON.stringify(body));
    });
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        url: `http://127.0.0.1:${port}/health`,
        close: () => new Promise((r) => server.close(r)),
        requests,
      });
    });
  });
}

test('smoke test exits 0 against a healthy endpoint (contract satisfied)', async () => {
  // The opaque build identifier (add-identity-access task 6.2): a 16-hex-char
  // sha256 truncation of `git describe` (infra/lib/build-version.ts).
  const stub = await startStub({ status: 'ok', version: 'a1b2c3d4e5f60718' });
  try {
    const { code, stdout } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 0, `expected exit 0, got ${code}\n${stdout}`);
    assert.match(stdout, /smoke test passed/);
    assert.match(stdout, /opaque version/);
  } finally {
    await stub.close();
  }
});

test('smoke test exits 0 for the 0.0.0-dev fallback version (task 6.2)', async () => {
  // The literal fallback build-version.ts uses when git is unavailable.
  const stub = await startStub({ status: 'ok', version: '0.0.0-dev' });
  try {
    const { code, stdout } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 0, `expected exit 0, got ${code}\n${stdout}`);
    assert.match(stdout, /smoke test passed/);
  } finally {
    await stub.close();
  }
});

test('smoke test exits 1 on a 40-hex git SHA version (fingerprint leak, task 6.2)', async () => {
  const sha = 'a'.repeat(40);
  const stub = await startStub({ status: 'ok', version: sha });
  try {
    const { code, stderr } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 1, `expected exit 1, got ${code}`);
    assert.match(stderr, /did not become healthy/);
    assert.match(stderr, /not an opaque build identifier/);
    assert.match(stderr, /fingerprint leak/);
  } finally {
    await stub.close();
  }
});

test('smoke test exits 1 on a git describe version (fingerprint leak, task 6.2)', async () => {
  const stub = await startStub({ status: 'ok', version: 'v1.0.0-5-g1a2b3c4' });
  try {
    const { code, stderr } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 1, `expected exit 1, got ${code}`);
    assert.match(stderr, /not an opaque build identifier/);
    assert.match(stderr, /fingerprint leak/);
  } finally {
    await stub.close();
  }
});

test('smoke test exits 1 on a non-opaque arbitrary version (task 6.2)', async () => {
  const stub = await startStub({ status: 'ok', version: 'abc1234' });
  try {
    const { code, stderr } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 1, `expected exit 1, got ${code}`);
    assert.match(stderr, /not an opaque build identifier/);
    // Not a git fingerprint — just an arbitrary string: no leak suffix.
    assert.doesNotMatch(stderr, /fingerprint leak/);
  } finally {
    await stub.close();
  }
});

test('health probe is requested WITHOUT any Authorization header (task 6.2)', async () => {
  // identity-access spec: the health probe stays reachable without a token.
  // The smoke script must never send credentials to it.
  const stub = await startStub({ status: 'ok', version: 'a1b2c3d4e5f60718' });
  try {
    const { code } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 0, `expected exit 0, got ${code}`);
    assert.ok(stub.requests.length >= 1, 'stub should have received a request');
    for (const req of stub.requests) {
      assert.equal(req.method, 'GET');
      assert.equal(
        req.headers.authorization,
        undefined,
        `smoke test sent an Authorization header: ${JSON.stringify(req.headers)}`,
      );
    }
  } finally {
    await stub.close();
  }
});

test('smoke test exits 1 on an unreachable endpoint and reports not-healthy', async () => {
  // Port 1 on loopback is closed; fetch fails fast (ECONNREFUSED) and the
  // script retries until SMOKE_TIMEOUT_S, then exits 1.
  const { code, stderr } = await runSmoke(['http://127.0.0.1:1/health', '--allow-url']);
  assert.equal(code, 1, `expected exit 1, got ${code}`);
  assert.match(stderr, /health endpoint did not become healthy within 2s/);
  assert.match(stderr, /last status seen/);
});

test('smoke test exits 1 on a generic 200 with a wrong body (T2 false-green guard)', async () => {
  const stub = await startStub({ status: 'degraded', version: '' });
  try {
    const { code, stderr } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 1, `expected exit 1, got ${code}`);
    assert.match(stderr, /did not become healthy/);
    assert.match(stderr, /failed contract validation/);
  } finally {
    await stub.close();
  }
});

test('TM-03: rejects an http:// URL with exit 2 unless --allow-url is given', async () => {
  const { code, stderr } = await runSmoke(['http://example.execute-api.us-east-2.amazonaws.com/health']);
  assert.equal(code, 2, `expected exit 2, got ${code}`);
  assert.match(stderr, /only https:\/\//);
});

test('TM-03: rejects a non-execute-api https host with exit 2', async () => {
  const { code, stderr } = await runSmoke(['https://evil.example.com/health']);
  assert.equal(code, 2, `expected exit 2, got ${code}`);
  assert.match(stderr, /not an API Gateway endpoint/);
});

test('TM-03: a valid us-east-2 execute-api URL passes the guard', async () => {
  // The guard only validates the URL shape; the request itself will fail
  // (no such host resolves to a healthy endpoint), so we assert the guard did
  // NOT reject it with exit 2 — i.e. it proceeded to polling and timed out.
  const { code, stderr } = await runSmoke([
    'https://abc.execute-api.us-east-2.amazonaws.com/health',
  ]);
  assert.notEqual(code, 2, `guard should not reject a valid execute-api URL, got exit 2\n${stderr}`);
  assert.equal(code, 1, `expected timeout exit 1, got ${code}`);
});