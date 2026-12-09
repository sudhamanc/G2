/**
 * Smoke-test event-hub probe tests (add-event-hub build-2, from the
 * devops-engineer handoff; task 6.5's verify clause).
 *
 * `scripts/smoke-test.mjs` probes the event-hub API with an UNAUTHENTICATED
 * GET on the hub collection after the health endpoint is healthy, and
 * requires a TMF-shaped 401 (non-empty `code` and `reason`) — the hub is
 * authenticated from day one (event-hub spec: "missing token is rejected").
 * These tests cover the probe's observable contract by spawning the script
 * as a subprocess against local stub servers (the same pattern as
 * smoke-test.test.mjs). Run with the Node built-in test runner:
 *
 *     node --test tests/scripts/
 *
 * The four cases (the devops-engineer's verified harness behaviour):
 *   1. the hub answers a TMF-shaped 401 → the smoke test exits 0, and the
 *      probe carries NO Authorization header;
 *   2. the hub answers 200 → the probe fails (exit 1);
 *   3. the hub answers 401 with a non-TMF body → the probe fails (exit 1);
 *   4. no hub URL resolved → the probe is skipped (exit 0).
 *
 * No AWS, no network beyond 127.0.0.1.
 */
import { test } from 'node:test';
import assert from 'node:assert';
import { spawn } from 'node:child_process';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const SCRIPT = path.join(ROOT, 'scripts', 'smoke-test.mjs');
const HUB_PROBE_PATH = '/tmf-api/event/v4/hub';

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

/**
 * Start a stub server: /health answers the healthy contract; the hub probe
 * path answers with `hubResponse` ({ status, body }). Returns
 * { url, hubUrl, close, requests }.
 */
function startStub(hubResponse) {
  return new Promise((resolve) => {
    const requests = [];
    const server = http.createServer((req, res) => {
      requests.push({ headers: req.headers, method: req.method, url: req.url });
      if (req.url === '/health') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ status: 'ok', version: 'a1b2c3d4e5f60718' }));
        return;
      }
      if (req.url.startsWith(HUB_PROBE_PATH)) {
        const { status, body } = hubResponse;
        res.writeHead(status, { 'content-type': 'application/json' });
        res.end(typeof body === 'string' ? body : JSON.stringify(body));
        return;
      }
      res.writeHead(404, { 'content-type': 'application/json' });
      res.end('{}');
    });
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        url: `http://127.0.0.1:${port}/health`,
        hubUrl: `http://127.0.0.1:${port}`,
        close: () => new Promise((r) => server.close(r)),
        requests,
      });
    });
  });
}

test('event-hub probe: a TMF-shaped 401 passes the smoke test (exit 0)', async () => {
  const stub = await startStub({
    status: 401,
    body: { code: '401', reason: 'Unauthorized', message: 'missing token', status: '401' },
  });
  try {
    const { code, stdout } = await runSmoke([
      stub.url,
      '--allow-url',
      '--hub-url',
      stub.hubUrl,
    ]);
    assert.equal(code, 0, `expected exit 0, got ${code}\n${stdout}`);
    assert.match(stdout, /smoke test passed/);
    assert.match(stdout, /event-hub unauthenticated call → TMF 401/);
  } finally {
    await stub.close();
  }
});

test('event-hub probe: the probe carries NO Authorization header', async () => {
  const stub = await startStub({
    status: 401,
    body: { code: '401', reason: 'Unauthorized', message: 'missing token', status: '401' },
  });
  try {
    const { code } = await runSmoke([
      stub.url,
      '--allow-url',
      '--hub-url',
      stub.hubUrl,
    ]);
    assert.equal(code, 0, `expected exit 0, got ${code}`);
    const probeRequests = stub.requests.filter((r) => r.url.startsWith(HUB_PROBE_PATH));
    assert.ok(probeRequests.length >= 1, 'the hub probe was never made');
    for (const req of probeRequests) {
      assert.equal(
        req.headers.authorization,
        undefined,
        `the probe sent an Authorization header: ${JSON.stringify(req.headers)}`,
      );
    }
  } finally {
    await stub.close();
  }
});

test('event-hub probe: a 200 from the hub fails the smoke test (exit 1)', async () => {
  const stub = await startStub({ status: 200, body: [{ id: 'x' }] });
  try {
    const { code, stderr } = await runSmoke([
      stub.url,
      '--allow-url',
      '--hub-url',
      stub.hubUrl,
    ]);
    assert.equal(code, 1, `expected exit 1, got ${code}`);
    assert.match(stderr, /event-hub 401 probe failed/);
    assert.match(stderr, /expected HTTP 401, got 200/);
  } finally {
    await stub.close();
  }
});

test('event-hub probe: a 401 with a non-TMF body fails the smoke test (exit 1)', async () => {
  const stub = await startStub({ status: 401, body: { error: 'unauthorized' } });
  try {
    const { code, stderr } = await runSmoke([
      stub.url,
      '--allow-url',
      '--hub-url',
      stub.hubUrl,
    ]);
    assert.equal(code, 1, `expected exit 1, got ${code}`);
    assert.match(stderr, /event-hub 401 probe failed/);
    assert.match(stderr, /not TMF-shaped/);
  } finally {
    await stub.close();
  }
});

test('event-hub probe: no hub URL resolved → the probe is skipped (exit 0)', async () => {
  // A positional health URL never resolves a hub URL from the outputs file
  // (a local run must never reach a real endpoint), so the probe is skipped.
  const stub = await startStub({ status: 200, body: [{ id: 'x' }] });
  try {
    const { code, stdout } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 0, `expected exit 0, got ${code}\n${stdout}`);
    assert.match(stdout, /smoke test passed/);
    assert.match(stdout, /skipping event-hub 401 probe/);
    const probeRequests = stub.requests.filter((r) => r.url.startsWith(HUB_PROBE_PATH));
    assert.equal(probeRequests.length, 0, 'the probe must not run without a hub URL');
  } finally {
    await stub.close();
  }
});