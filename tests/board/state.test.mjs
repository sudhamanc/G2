import test from 'node:test';
import assert from 'node:assert/strict';
import { project, parseLog, transitions } from '../../scripts/board/state.mjs';
import { rows, dependencies, schedule } from '../../scripts/board/plan.mjs';
import f from './intake.json' with { type: 'json' };

const root = {
  key: 'one',
  label: 'main',
  tracks: [],
  messages: [f.message],
  logs: [{ id: f.id, entries: parseLog(f.log) }],
};
test('Verification follows deployment', () => {
  const {
    cards: [c],
  } = project([root]);
  assert.equal(c.status, 'PASS');
  assert.equal(c.state, 'Verifying');
  assert.equal(c.next, 'Collect final test report');
});
test('Reconcile scope', () => {
  const changes = Array.from({ length: 66 }, (_, i) => ({ id: `change-${i}`, depends: '-', track: 'p' }));
  const result = project([
    { ...root, tracks: [{ name: 'p', changes }], logs: [{ id: 'outside', archived: true, entries: [] }] },
  ]);
  assert.equal(result.cards.length, 67);
  assert.equal(result.cards.filter((c) => c.track).length, 66);
});
test('Colliding roots and review lifecycle', () => {
  const m = { ...f.message, id: 'm-0301', kind: 'review-request', to: ['human'] };
  const { threads } = project([
    { ...root, messages: [m] },
    { ...root, key: 'two', messages: [{ ...m, subject: 'other' }] },
  ]);
  assert.equal(threads.length, 2);
  assert.ok(threads.every((t) => t.human && t.open));
  assert.deepEqual(transitions({ ...m, status: 'verified' }, m), []);
  assert.deepEqual(transitions({ ...m, status: 'verified' }, { author: 'human' }), ['close']);
});
test('Incomplete dependency evidence, alphanumeric ranges and cycles', () => {
  const changes = rows(
    ['1|-', '1b|1', '2|1-1', '3|9', '4|5', '5|4', '6|skeleton 1, 2']
      .map((s) => {
        const [i, d] = s.split('|');
        return `| ${i} | add-${i} | name | c | ${d} | d | pending |`;
      })
      .join('\n'),
    'order-walking-skeleton',
  );
  dependencies([{ name: 'order-walking-skeleton', changes }]);
  assert.deepEqual(changes[2].deps, ['add-1', 'add-1b']);
  assert.ok(changes.slice(3).every((c) => c.issue));
});
test('Change an assumption', () => {
  const cards = [
    { track: 'x', id: 'a', deps: [] },
    { track: 'x', id: 'b', deps: ['a'] },
  ];
  assert.equal(schedule(cards, 2, 'a', 3, 5).bound, 7);
  assert.equal(schedule(cards, 2, 'a', 3, 1).bound, 10);
  assert.deepEqual(cards[1].deps, ['a']);
});
