import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { FALLBACK_PRICES, costOf, modelFrom, parsePrices, priceOf, pricedReader, relabel } from '../../scripts/factory-dashboard.mjs';

const tokens = { input: 1e6, output: 1e6, reasoning: 1e6, cache: { read: 1e6, write: 0 } };

test('OpenRouter prices become USD per million tokens, with the input price for unpriced cache use', () => {
  const prices = parsePrices([
    { id: 'qwen/qwen4-35b-a3b', pricing: { prompt: '0.00000002', completion: '0.00000015' } },
    { id: 'openrouter/auto', pricing: { prompt: '-1', completion: '-1' } },
  ]);
  assert.deepEqual(Object.keys(prices), ['qwen/qwen4-35b-a3b']);
  assert.ok(Math.abs(prices['qwen/qwen4-35b-a3b'].read - 0.02) < 1e-9);
});

test('local and Anthropic model names find their OpenRouter price', () => {
  assert.equal(priceOf({ providerID: 'cmaclab', id: 'Qwen4-35B-A3B-high' }, FALLBACK_PRICES).input, 0.02);
  assert.equal(priceOf({ providerID: 'cmaclab', id: 'deepseek-v4.1-flash' }, FALLBACK_PRICES).output, 0.24);
  assert.equal(priceOf({ providerID: 'anthropic', id: 'claude-opus-5-5' }, FALLBACK_PRICES).input, 4);
  assert.equal(priceOf({ providerID: 'x', id: 'never-heard-of-it' }, FALLBACK_PRICES), null);
});

test('reasoning is billed as output and an unknown price stays unknown', () => {
  assert.ok(Math.abs(costOf(tokens, FALLBACK_PRICES['deepseek/deepseek-v4.1-flash']) - (0.05 + 0.48 + 0.018)) < 1e-9);
  assert.equal(costOf(tokens, null), null);
});

test('a session without a model takes it from its messages, once', async () => {
  const calls = [];
  const read = async (route) => {
    calls.push(route);
    if (route.startsWith('/api/session?')) return { data: [{ id: 'ses_a', tokens, cost: 0 }], cursor: {} };
    return { data: [{ info: {} }, { model: { providerID: 'cmaclab', id: 'deepseek-v4.1-flash' } }] };
  };
  const models = {};
  const priced = pricedReader(read, FALLBACK_PRICES, models);
  const { data } = await priced('/api/session?project=p');
  assert.equal(data[0].model.id, 'deepseek-v4.1-flash');
  assert.ok(data[0].cost > 0);
  await priced('/api/session?project=p');
  assert.equal(calls.filter((c) => c.includes('/message')).length, 1);
  assert.equal(modelFrom([]), null);
});

test('the pinned dashboard still has every label this script renames', () => {
  const app = readFileSync(new URL('../../.factory/node_modules/software-factory/src/dashboard/app.mjs', import.meta.url), 'utf8');
  assert.match(relabel(app), /OpenRouter USD/);
});
