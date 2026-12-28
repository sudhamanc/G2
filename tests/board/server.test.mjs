import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtemp, mkdir, writeFile, rm, readFile, realpath } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { board } from '../../scripts/board-ui.mjs';
import { actions, gate, checkpoint } from '../../scripts/board/control.mjs';
import { query } from '../../scripts/board/telemetry.mjs';
import { busy, usage, performanceFor } from '../../scripts/board/metrics.mjs';
import { randomUUID } from 'node:crypto';
import f from './intake.json' with { type: 'json' };

async function temp(t) {
  const dir = await realpath(await mkdtemp(join(tmpdir(), 'board-')));
  t.after(() => rm(dir, { recursive: true, force: true }));
  return dir;
}
test('Cross-worktree writes, review permissions and conditional reads', async (t) => {
  const base = await temp(t),
    other = join(base, 'other');
  const git = (...args) => execFileSync('git', args, { cwd: base, stdio: 'ignore' });
  git('init');
  git('-c', 'user.name=test', '-c', 'user.email=test@localhost', 'commit', '--allow-empty', '-m', 'test');
  git('worktree', 'add', '-b', 'second', other);
  for (const [i, root] of [base, other].entries()) {
    const dir = join(root, '.opencode/board/messages');
    await mkdir(dir, { recursive: true });
    for (const id of ['m-0301', 'm-1415']) {
      await writeFile(
        join(dir, id + '.json'),
        JSON.stringify({
          ...f.message,
          id,
          subject: `Message ${i}`,
          author: 'reviewer',
          kind: 'review-request',
          to: ['human'],
        }),
      );
    }
  }
  const server = board(base);
  await new Promise((r) => server.listen(0, '127.0.0.1', () => r(undefined)));
  t.after(() => server.close());
  const address = /** @type {import('node:net').AddressInfo} */ (server.address());
  const url = `http://127.0.0.1:${address.port}`;
  const html = await (await fetch(url)).text();
  const headers = { 'x-board-session': html.match(/name="session" content="([^"]+)/)[1] };
  const get = (path, h = {}) => fetch(url + '/api/' + path, { headers: { ...headers, ...h } });
  const post = (route, b, origin = url) =>
    fetch(url + '/api/' + route, {
      method: 'POST',
      headers: { ...headers, origin, 'content-type': 'application/json' },
      body: JSON.stringify(b),
    });
  assert.equal((await fetch(url + '/api/snapshot')).status, 401);
  const snap = await get('snapshot'),
    s = await snap.json();
  assert.equal((await get('snapshot', { 'if-none-match': snap.headers.get('etag') })).status, 304);
  assert.ok(s.threads.find((t) => t.id === 'm-1415').open);
  const m = s.threads.find((t) => t.wt === 'second' && t.id === 'm-0301');
  const target = { ...m, body: 'Second only' };
  assert.equal((await post('reply', target, 'https://example.org')).status, 403);
  assert.equal((await post('lifecycle', { ...target, action: 'close' })).status, 403);
  assert.equal((await post('reply', target)).status, 200);
  assert.equal((await post('reply', target)).status, 409);
  const file = '.opencode/board/messages/m-1416.json';
  assert.equal(JSON.parse(await readFile(join(other, file), 'utf8')).thread, 'm-0301');
  await assert.rejects(readFile(join(base, file)));
  assert.equal((await post('post', { ...target, kind: 'message' })).status, 200);
  const cli = (...args) =>
    execFileSync(process.execPath, [join(import.meta.dirname, '../../scripts/factory-board.mjs'), ...args], {
      env: { ...process.env, GALAXY_BOARD_WORKTREE: other },
      encoding: 'utf8',
    });
  for (const [action, actor] of [
    ['ack', 'human'],
    ['fix', 'human'],
    ['reopen', 'reviewer'],
    ['fix', 'human'],
    ['verify', 'reviewer'],
    ['close', 'reviewer'],
  ])
    cli(action, 'm-1415', '--by', actor);
  assert.ok(!JSON.parse(cli('threads', '--open', '--json')).some((t) => t.id === 'm-1415'));
  assert.match(cli('show', 'm-1415'), /closed/);
  assert.match(cli('list', '--open'), /m-0301/);
  for (const route of ['board', 'kanban', 'plan', 'thread?key=' + m.key]) assert.equal((await get(route)).status, 200);
});

test('Pause and resume, retry once and reject unsupported actions', async (t) => {
  const dir = await temp(t),
    g = gate(dir),
    run = 'demo';
  const r = g.signal(run, 'start', { stage: 'test', change: 'demo', agent: 'tester' });
  const request = (r, action) => ({ ...r, requestId: randomUUID(), action });
  assert.equal(g.request(request(r, 'retry')).status, 'rejected');
  g.request(request(r, 'pause'));
  const resumed = await checkpoint(
    g,
    run,
    /** @type {Parameters<typeof checkpoint>[2]} */ (async () => {
      const held = g.snapshot().runs[0];
      assert.equal(held.state, 'paused');
      g.request(request(held, 'resume'));
    }),
  );
  assert.equal(resumed.state, 'running');
  const failed = g.signal(run, 'failed'),
    retry = request(failed, 'retry');
  g.request(retry);
  const dispatch = await checkpoint(g, run);
  assert.equal(dispatch.attempt, 2);
  g.signal(run, 'dispatched', { id: dispatch.dispatch });
  g.close();
  const reopened = gate(dir);
  assert.equal(reopened.request(retry).status, 'dispatched');
  assert.equal(reopened.snapshot().runs[0].attempt, 2);
  assert.equal(reopened.request(request(failed, 'retry')).status, 'rejected');
  assert.deepEqual(actions({ ...failed, attempt: 4 }), []);
  assert.deepEqual(actions({ ...failed, time: 0 }), []);
  assert.deepEqual(actions({ ...failed, stage: 'deploy' }), []);
  assert.equal(reopened.request({ ...retry, requestId: randomUUID(), run: 'missing' }).reason, 'Runner unavailable');
  reopened.close();
});
test('Scope runs register as intake; invalid and duplicate starts are told apart', async (t) => {
  const dir = await temp(t);
  const g = gate(dir);
  assert.throws(
    () => g.signal('scope-1', 'start', { change: '(new)', stage: 'scope', agent: 'product-analyst' }),
    /invalid/,
  );
  assert.equal(
    g.signal('scope-1', 'start', { change: 'intake', stage: 'scope', agent: 'product-analyst' }).state,
    'running',
  );
  assert.throws(
    () => g.signal('scope-1', 'start', { change: 'intake', stage: 'scope', agent: 'product-analyst' }),
    /conflict/,
  );
  g.close();
  const base = await temp(t);
  execFileSync('git', ['init', '-q'], { cwd: base });
  const run = (...args) =>
    spawnSync(process.execPath, [join(import.meta.dirname, '../../scripts/factory-gate.mjs'), ...args], {
      cwd: base,
      encoding: 'utf8',
    });
  const bad = run('start', 'scope-2', '(new)', 'scope', 'product-analyst');
  assert.equal(bad.status, 1);
  assert.match(JSON.parse(bad.stdout).message, /intake/);
  const board = (...args) =>
    spawnSync(process.execPath, [join(import.meta.dirname, '../../scripts/factory-board.mjs'), ...args], {
      encoding: 'utf8',
      env: { ...process.env, GALAXY_BOARD_WORKTREE: base },
    });
  assert.match(board('--help').stdout, /Usage:[\s\S]*threads/);
  assert.match(board('nope').stderr, /board\.mjs help/);
});
test('Untagged descendants inherit only their own factory root; session samples are not additive', async () => {
  const root = {
    id: 'root',
    traceId: 'trace',
    name: 'factory-stage:demo:test',
    parentObservationId: 'synthetic',
    tags: ['source=factory', 'change=demo', 'stage=test'],
    type: 'SPAN',
  };
  const child = { id: 'agent', traceId: 'trace', parentObservationId: 'root', type: 'AGENT', name: 'test-engineer' };
  const generation = {
    ...child,
    id: 'gen',
    parentObservationId: 'agent',
    type: 'GENERATION',
    metadata: { 'usage.tokens.input': '33730', 'usage.tokens.output': 39, 'usage.cost': '0', other: 'sensitive' },
  };
  const result = await query(7, 'demo', async (p) =>
    p.has('traceId')
      ? {
          data: [
            generation,
            child,
            { ...child, id: 'foreign', parentObservationId: 'unrelated' },
            { ...child, id: 'bad', tags: ['source=product-agent'] },
          ],
        }
      : { data: [root] },
  );
  assert.equal(result.observations.length, 3);
  assert.equal(result.observations[1].stage, 'test');
  assert.deepEqual(result.observations[1].sessionUsage, { input: 33730, output: 39, cost: 0 });
  assert.equal(usage(result.observations).cost, null);
  assert.ok(!JSON.stringify(result).includes('sensitive'));
});
test('Investigate a run and incomplete telemetry', async () => {
  const o = {
    id: 'one',
    traceId: 'trace',
    tags: ['source=factory', 'change=test', 'stage=build'],
    type: 'GENERATION',
    input: 'secret sentinel',
    name: 'sk-lf-sentinel',
    usageDetails: { input: 1, output: 2 },
    costDetails: { total: 0.02 },
  };
  const data = await query(7, 'test', async (p) => ({
    data: [o, { ...o, tags: ['other'] }],
    meta: { cursor: p.has('cursor') ? null : 'next' },
  }));
  assert.equal(data.observations.length, 1);
  assert.ok(!JSON.stringify(data).includes('sentinel'));
  assert.equal(usage(data.observations).cost, 0.02);
  assert.equal(usage([{ ...o, cost: null }]).cost, null);
  assert.equal(
    busy(
      [
        [3, 8],
        [2, 6],
        [9, 12],
      ],
      3,
      10,
    ),
    6,
  );
  await assert.rejects(
    query(1, null, async () => {
      throw Error('offline');
    }),
  );
  const result = performanceFor(
    [
      {
        archived: true,
        entries: [
          { ts: '2026-01-01', status: 'PASS' },
          { ts: '2026-01-02', status: 'PASS' },
        ],
      },
    ],
    0,
    Date.now(),
  );
  assert.equal(result.median, 86400000);
});
