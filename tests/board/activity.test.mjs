import test from 'node:test';
import assert from 'node:assert/strict';
import { collect } from '../../scripts/board/activity.mjs';
import { counters, estimate } from '../../scripts/board/metrics.mjs';

const sample = {
  projectID: 'one',
  id: 'private-root',
  agent: 'factory',
  time: { created: 1, updated: 2 },
  title: 'private-title add-demo',
  tokens: { input: 1000000, output: 1, reasoning: 0, cache: { read: 0, write: 0 } },
  cost: 0,
};
const roles = new Set(['developer']);
const changes = new Set(['add-demo']);
test('Recover historical factory sessions across pages without leaking unrelated project data', async () => {
  const read = async (path) => {
    if (path === '/api/project')
      return [
        { canonical: '/here', id: 'one' },
        { canonical: '/other', id: 'two' },
      ];
    if (path === '/api/session/active') return { data: { child: { type: 'running' } } };
    assert.match(path, /project=one/);
    if (path.includes('cursor=next'))
      return { data: [sample, { ...sample, id: 'child', parentID: sample.id, agent: 'explore' }] };
    return {
      data: [
        sample,
        { ...sample, id: 'outside', projectID: 'two' },
        { ...sample, id: 'other', agent: 'build' },
        { ...sample, id: 'dev', agent: 'developer' },
      ],
      cursor: { next: 'next' },
    };
  };
  const r = await collect(read, '/here', roles, changes);
  assert.equal(r.sessions.length, 3);
  assert.equal(r.sessions[0].state, 'Running');
  assert.equal(r.sessions[0].change, 'add-demo');
  assert.deepEqual(
    r.sessions.map((s) => s.scope),
    ['Factory child', 'Supervisor', 'Specialist'],
  );
  assert.doesNotMatch(JSON.stringify(r), /private-/);
  assert.equal(counters(r.sessions).input, 3000000);
});
test('Distinguish estimates and provider records during telemetry outages', async () => {
  const r = await collect(
    async (path) => {
      if (path === '/api/project') return [{ canonical: '/here', id: 'one' }];
      if (path.endsWith('active') || path.includes('cursor')) throw Error('offline');
      return { data: [sample], cursor: { next: 'next' } };
    },
    '/here',
    roles,
    changes,
  );
  assert.equal(r.live, false);
  assert.equal(r.partial, true);
  assert.equal(r.sessions[0].state, 'Unknown');
  const totals = counters(r.sessions);
  assert.equal(totals.cost, 0);
  assert.equal(estimate(totals, { input: 2 }), null);
  assert.equal(estimate(totals, { input: 2, output: 0 }), 2);
  assert.equal(estimate({ ...totals, read: null }, { input: 2, output: 0 }), null);
});
