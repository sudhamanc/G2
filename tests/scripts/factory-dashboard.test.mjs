import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { knowLocalProvider, modelFrom, modelReader, withCachePrices } from '../../scripts/factory-dashboard.mjs';

const metrics = readFileSync(new URL('../../.factory/node_modules/software-factory/src/dashboard/metrics.mjs', import.meta.url), 'utf8');

test('a session without a model takes it from its messages, once', async () => {
  const calls = [];
  const read = async (route) => {
    calls.push(route);
    if (route.startsWith('/api/session?')) return { data: [{ id: 'ses_a' }, { id: 'ses_b', model: { providerID: 'cmaclab', id: 'Qwen4-35B-A3B-high' } }], cursor: {} };
    return { data: [{ info: {} }, { model: { providerID: 'cmaclab', id: 'deepseek-v4.1-flash' } }] };
  };
  const reader = modelReader(read, {});
  const { data } = await reader('/api/session?project=p');
  assert.deepEqual(data.map((s) => s.model.id), ['deepseek-v4.1-flash', 'Qwen4-35B-A3B']);
  await reader('/api/session?project=p');
  assert.equal(calls.filter((c) => c.includes('/message')).length, 1);
  assert.equal(modelFrom([]), null);
});

test('the pinned dashboard prices local models, with the input price for unpriced cache use', async () => {
  const source = knowLocalProvider(metrics).replace(/^import .*$/m, '');
  const { matchModel } = await import(`data:text/javascript,${encodeURIComponent(source)}`);
  const rates = { input: 0.02, output: 0.15, reasoning: 0.15, read: null, write: null };
  const { models } = withCachePrices({ asOf: 1, models: [{ id: 'qwen/qwen4-35b-a3b', snapshot: '', rates }] });
  const found = matchModel('cmaclab/Qwen4-35B-A3B', models);
  assert.equal(found.rates.read, 0.02);
  assert.equal(found.rates.output, 0.15);
  assert.equal(matchModel('cmaclab/never-heard-of-it', models), null);
});
