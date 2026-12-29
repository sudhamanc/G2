import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { connect } from 'node:net';
import { mkdtemp, rm, realpath } from 'node:fs/promises';
import { tmpdir, networkInterfaces } from 'node:os';
import { join } from 'node:path';
import { board, serve } from '../../scripts/board-ui.mjs';

// SEC-1 / SEC-2 regression tests for the add-factory-command-center security
// review. STAGED HERE for test-engineer to land at tests/board/security-regression.test.mjs
// (tests/ is outside the devops-engineer write scope). The pre-existing board
// tests bind 127.0.0.1 directly, so they never exercised the production '::'
// bind (SEC-1) or cross-worktree id allocation (SEC-2). These tests would have
// caught both findings.

const LAN = () =>
  Object.values(networkInterfaces())
    .flat()
    .find((i) => i.family === 'IPv4' && !i.internal)?.address;

// Raw HTTP/1.1 request with an explicit Host header. undici fetch overrides the
// host header, so a socket is used to control it precisely — the SEC-1 exploit
// spoofed "Host: localhost" from a LAN peer to mint a session token.
function raw(addr, port, hostHeader, path = '/') {
  return new Promise((resolve) => {
    const sock = connect({ port, host: addr });
    const done = (v) => {
      sock.destroy();
      resolve(v);
    };
    sock.setTimeout(3000, () => done('TIMEOUT'));
    sock.on('error', (e) => done('ERR ' + /** @type {NodeJS.ErrnoException} */ (e).code));
    sock.on('connect', () => sock.write(`GET ${path} HTTP/1.1\r\nHost: ${hostHeader}\r\nConnection: close\r\n\r\n`));
    let data = '';
    sock.on('data', (d) => (data += d));
    sock.on('close', () => done(data));
  });
}

async function gitRepo(t) {
  const dir = await realpath(await mkdtemp(join(tmpdir(), 'board-sec-')));
  t.after(() => rm(dir, { recursive: true, force: true }));
  execFileSync('git', ['init', '-q'], { cwd: dir });
  execFileSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@localhost', 'commit', '--allow-empty', '-qm', 'init'], {
    cwd: dir,
  });
  return dir;
}

test('SEC-1: a ::-bound board refuses a LAN peer even with a spoofed Host header', async (t) => {
  const lan = LAN();
  if (!lan) return t.skip('no non-internal IPv4 interface on this host');
  const base = await gitRepo(t);
  const server = board(base);
  await new Promise((r) => server.listen(0, '::', () => r(undefined))); // the OLD production bind
  t.after(() => server.close());
  const port = /** @type {import('node:net').AddressInfo} */ (server.address()).port;
  const res = await raw(lan, port, `localhost:${port}`);
  assert.match(res, /HTTP\/1\.1 403/);
  assert.match(res, /Local access only/);
  assert.doesNotMatch(res, /session/); // no token minted for the LAN peer
});

/** @typedef {import('node:http').Server & { v6?: import('node:http').Server }} DualServer */

test('SEC-1: serve() binds loopback only — LAN peers are refused at the socket', async (t) => {
  const base = await gitRepo(t);
  const probe = createServer();
  await new Promise((r) => probe.listen(0, '127.0.0.1', () => r(undefined)));
  const port = /** @type {import('node:net').AddressInfo} */ (probe.address()).port;
  await new Promise((r) => probe.close(r));
  const server = /** @type {DualServer} */ (serve(port, undefined, base));
  t.after(() => {
    server.closeAllConnections();
    server.v6?.closeAllConnections();
    server.close();
    server.v6?.close();
  });
  const deadline = Date.now() + 5000;
  while ((!server.listening || !server.v6?.listening) && Date.now() < deadline)
    await new Promise((r) => setTimeout(r, 25));
  assert.ok(server.listening && server.v6?.listening, 'both loopback listeners are up');
  // The bind is loopback-only: IPv4 on 127.0.0.1, IPv6 on ::1 — never the '::' wildcard.
  assert.equal(/** @type {import('node:net').AddressInfo} */ (server.address()).address, '127.0.0.1');
  assert.equal(/** @type {import('node:net').AddressInfo} */ (server.v6?.address()).address, '::1');
  // Loopback on both families serves the board.
  assert.match(await raw('127.0.0.1', port, `localhost:${port}`), /HTTP\/1\.1 200/);
  assert.match(await raw('::1', port, `localhost:${port}`), /HTTP\/1\.1 200/);
  // A LAN peer is refused at the socket — nothing is bound off loopback.
  const lan = LAN();
  if (lan) {
    const lanProbe = createServer();
    const lanFree = await new Promise((r) => {
      lanProbe.once('error', () => r(false));
      lanProbe.listen(port, lan, () => r(true));
    });
    if (lanFree) {
      await new Promise((r) => lanProbe.close(r));
      assert.match(await raw(lan, port, `localhost:${port}`), /ERR ECONNREFUSED|ERR ENETUNREACH|ERR EHOSTUNREACH/);
    }
  }
});

test('SEC-2: concurrent posts from different worktrees mint distinct ids', async (t) => {
  const base = await realpath(await mkdtemp(join(tmpdir(), 'board-sec-')));
  t.after(() => rm(base, { recursive: true, force: true }));
  const other = join(base, 'other');
  const git = (...a) => execFileSync('git', a, { cwd: base, stdio: 'ignore' });
  git('init');
  git('-c', 'user.name=t', '-c', 'user.email=t@localhost', 'commit', '--allow-empty', '-m', 'init');
  git('worktree', 'add', '-b', 'second', other);
  const cli = join(import.meta.dirname, '../../scripts/factory-board.mjs');
  const post = (root, subject) =>
    new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [cli, 'post', '--author', 't', '--kind', 'message', '--subject', subject], {
        cwd: root,
        env: { ...process.env, GALAXY_BOARD_WORKTREE: root },
      });
      let out = '';
      child.stdout.on('data', (d) => (out += d));
      child.stderr.on('data', (d) => (out += d));
      child.on('error', reject);
      child.on('close', (code) => (code === 0 ? resolve(out) : reject(Error(out))));
    });
  const runs = [];
  for (const root of [base, other]) for (let i = 0; i < 6; i++) runs.push(post(root, `race ${i} ${root === base ? 'a' : 'b'}`));
  const outs = await Promise.all(runs);
  const ids = outs.map((o) => /posted (m-\d+)/.exec(o)?.[1]);
  assert.ok(ids.every(Boolean), `every post reports an id: ${outs.join(' | ')}`);
  assert.equal(new Set(ids).size, ids.length, `distinct ids across worktrees, got: ${ids.join(', ')}`);
});