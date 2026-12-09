/**
 * Smoke-test service-catalog probe tests (add-service-catalog task 6.4).
 *
 * `scripts/smoke-test.mjs` probes the service-catalog API with an
 * UNAUTHENTICATED GET on the service-specification collection and requires a
 * TMF-shaped 401 (service-catalog spec: "Unauthenticated caller"). Same
 * subprocess-against-local-stub pattern as smoke-test-event-hub.test.mjs.
 *
 *     node --test tests/scripts/
 */
import { test } from 'node:test';
import assert from 'node:assert';
import { spawn } from 'node:child_process';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const SCRIPT = path.join(ROOT, 'scripts', 'smoke-test.mjs');
const PROBE_PATH = '/tmf-api/serviceCatalogManagement/v5/serviceSpecification';

function runSmoke(args) {
  return new Promise((resolve) => {
    const child = spawn('node', [SCRIPT, ...args], {
      cwd: ROOT,
      env: { ...process.env, SMOKE_TIMEOUT_S: '2', SMOKE_POLL_INTERVAL_S: '1' },
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (d) => (stdout += d));
    child.stderr.on('data', (d) => (stderr += d));
    child.on('close', (code) => resolve({ code, stdout, stderr }));
  });
}

function startStub(probeResponse) {
  return new Promise((resolve) => {
    const requests = [];
    const server = http.createServer((req, res) => {
      requests.push({ headers: req.headers, url: req.url });
      if (req.url === '/health') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ status: 'ok', version: 'a1b2c3d4e5f60718' }));
        return;
      }
      if (req.url.startsWith(PROBE_PATH)) {
        res.writeHead(probeResponse.status, { 'content-type': 'application/json' });
        res.end(
          typeof probeResponse.body === 'string'
            ? probeResponse.body
            : JSON.stringify(probeResponse.body),
        );
        return;
      }
      res.writeHead(404, { 'content-type': 'application/json' });
      res.end('{}');
    });
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        url: `http://127.0.0.1:${port}/health`,
        scUrl: `http://127.0.0.1:${port}`,
        close: () => new Promise((r) => server.close(r)),
        requests,
      });
    });
  });
}

const TMF_401 = {
  status: 401,
  body: { code: '401', reason: 'MissingToken', message: 'missing token', status: '401' },
};

test('service-catalog probe: a TMF-shaped 401 passes (exit 0), no Authorization header', async () => {
  const stub = await startStub(TMF_401);
  try {
    const { code, stdout } = await runSmoke([
      stub.url,
      '--allow-url',
      '--service-catalog-url',
      stub.scUrl,
    ]);
    assert.equal(code, 0, stdout);
    assert.match(stdout, /service-catalog unauthenticated call → TMF 401/);
    const probe = stub.requests.find((r) => r.url.startsWith(PROBE_PATH));
    assert.ok(probe, 'probe request was made');
    assert.equal(probe.headers.authorization, undefined);
  } finally {
    await stub.close();
  }
});

test('service-catalog probe: a 200 fails the smoke test (exit 1)', async () => {
  const stub = await startStub({ status: 200, body: [] });
  try {
    const { code, stderr } = await runSmoke([
      stub.url,
      '--allow-url',
      '--service-catalog-url',
      stub.scUrl,
    ]);
    assert.equal(code, 1);
    assert.match(stderr, /service-catalog 401 probe failed/);
  } finally {
    await stub.close();
  }
});

test('service-catalog probe: a 401 with a non-TMF body fails (exit 1)', async () => {
  const stub = await startStub({ status: 401, body: 'nope' });
  try {
    const { code } = await runSmoke([
      stub.url,
      '--allow-url',
      '--service-catalog-url',
      stub.scUrl,
    ]);
    assert.equal(code, 1);
  } finally {
    await stub.close();
  }
});

test('service-catalog probe: skipped when no URL resolves (exit 0)', async () => {
  const stub = await startStub(TMF_401);
  try {
    const { code, stdout } = await runSmoke([stub.url, '--allow-url']);
    assert.equal(code, 0, stdout);
    assert.match(stdout, /skipping service-catalog 401 probe/);
  } finally {
    await stub.close();
  }
});
