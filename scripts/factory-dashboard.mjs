#!/usr/bin/env node
/**
 * Factory dashboard with agent cost at OpenRouter prices.
 *
 *   node scripts/factory-dashboard.mjs [--port 4711]
 *
 * The local models report a cost of $0, and OpenCode records no model on most
 * sub-agent sessions. This starts the pinned Factory dashboard unchanged, apart
 * from its session source: a missing model is read from the session's messages,
 * and every session is priced at OpenRouter's list price for its model. The
 * figures are a reference, not an invoice.
 */
import { execFile } from 'node:child_process';
import { existsSync, readFileSync, readdirSync, realpathSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { loadConfig } from '../.factory/node_modules/software-factory/src/config.mjs';
import { collect } from '../.factory/node_modules/software-factory/src/dashboard/activity.mjs';
import { board } from '../.factory/node_modules/software-factory/src/dashboard/server.mjs';
import { hash } from '../.factory/node_modules/software-factory/src/dashboard/state.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const PRICES_URL = 'https://openrouter.ai/api/v1/models';
const exec = promisify(execFile);

/** USD per million tokens on 2026-12-28, used when OpenRouter cannot be reached. */
export const FALLBACK_PRICES = {
  'deepseek/deepseek-v4.1-flash': { input: 0.05, output: 0.24, read: 0.018, write: 0.05 },
  'qwen/qwen4-35b-a3b': { input: 0.02, output: 0.15, read: 0.02, write: 0.02 },
  'anthropic/claude-sonnet-5.5': { input: 2, output: 10, read: 0.1, write: 2.5 },
  'anthropic/claude-opus-5.5': { input: 4, output: 20, read: 0.2, write: 5 },
  'anthropic/claude-sonnet-5.6': { input: 2, output: 10, read: 0.1, write: 2.5 },
  'anthropic/claude-opus-5.6': { input: 4, output: 20, read: 0.2, write: 5 },
};

/** OpenRouter's model list as USD per million tokens. Cache use without its own price costs the input price. */
export function parsePrices(models) {
  const usd = (v) => (v === undefined || v === null || !Number.isFinite(Number(v)) ? null : Number(v) * 1e6);
  const prices = {};
  for (const { id, pricing } of models) {
    const input = usd(pricing?.prompt);
    const output = usd(pricing?.completion);
    if (input === null || output === null || input < 0 || output < 0) continue;
    prices[id] = { input, output, read: usd(pricing.input_cache_read) ?? input, write: usd(pricing.input_cache_write) ?? input };
  }
  return prices;
}

/** The OpenRouter price for an OpenCode model, whichever provider served it. */
export function priceOf(model, prices) {
  if (!model?.id) return null;
  const id = model.id.toLowerCase().replace(/^.*\//, '')
    .replace(/-(?:high|low|medium|free)$/, '')
    .replace(/^(claude-[a-z]+-\d+)-(\d{1,2})$/, '$1.$2');
  const match = Object.keys(prices).find((key) => key.split('/')[1] === id);
  return match ? prices[match] : null;
}

/** OpenCode counts reasoning apart from output. It is billed at the output price. */
export function costOf(tokens, price) {
  if (!tokens || !price) return null;
  const n = (v) => v ?? 0;
  return (n(tokens.input) * price.input + (n(tokens.output) + n(tokens.reasoning)) * price.output
    + n(tokens.cache?.read) * price.read + n(tokens.cache?.write) * price.write) / 1e6;
}

/** The model most of a session's messages used. */
export function modelFrom(messages) {
  const seen = new Map();
  for (const m of messages) {
    const model = m.model ?? m.info?.model;
    const id = model?.id ?? model?.modelID;
    if (!id || !model.providerID) continue;
    const key = `${model.providerID}/${id}`;
    seen.set(key, { count: (seen.get(key)?.count ?? 0) + 1, model: { providerID: model.providerID, id } });
  }
  return [...seen.values()].sort((a, b) => b.count - a.count)[0]?.model ?? null;
}

/** Wrap an OpenCode reader so that each session row has its model and reference cost. */
export function pricedReader(read, prices, models) {
  return async (route) => {
    const body = await read(route);
    if (!route.startsWith('/api/session?')) return body;
    const queue = body.data.filter((s) => !s.model?.id && !models[s.id]);
    await Promise.all(Array.from({ length: 6 }, async () => {
      for (let s = queue.shift(); s; s = queue.shift()) {
        // A session that has not answered yet is looked up again next time.
        const found = await read(`/api/session/${s.id}/message?limit=20`).then((r) => modelFrom(r.data)).catch(() => null);
        if (found) models[s.id] = found;
      }
    }));
    return {
      ...body,
      data: body.data.map((s) => {
        const model = s.model?.id ? s.model : models[s.id];
        return { ...s, model, cost: costOf(s.tokens, priceOf(model, prices)) };
      }),
    };
  };
}

const LABELS = [
  ["['Reported USD', money(totals.cost)]", "['OpenRouter USD', money(totals.cost)]"],
  ['<p>Reported ${money(totals.cost)} · ', '<p>OpenRouter price ${money(totals.cost)} · '],
  ['${money(s.cost)} reported</small>', '${money(s.cost)} at OpenRouter prices</small>'],
  ['<span>Estimate <b>${estimateTotal}</b></span>', ''],
  ["${predicted === null ? 'No rate estimate' : `Estimated ${money(predicted)}`}", "${predicted === null ? 'your own rates not set' : `your rates ${money(predicted)}`}"],
  ['OpenCode counters are not invoices. A reported $0 may mean pricing is not configured. Estimates use each session’s recorded model and your rates.',
    'Cost is OpenRouter’s list price for each session’s model, as a reference. It is not an invoice.'],
];

/** The dashboard calls its figures "reported". Here they are reference prices, so say so. */
export function relabel(source) {
  return LABELS.reduce((text, [from, to]) => {
    if (!text.includes(from)) throw Error(`The dashboard text changed. Update LABELS: ${from}`);
    return text.replaceAll(from, to);
  }, source);
}

async function loadPrices() {
  try {
    const response = await fetch(PRICES_URL, { signal: AbortSignal.timeout(10000) });
    if (!response.ok) throw Error(`HTTP ${response.status}`);
    return { ...FALLBACK_PRICES, ...parsePrices((await response.json()).data) };
  } catch (e) {
    console.error(`OpenRouter prices unavailable (${e.message}). Using the prices saved on 2026-12-28.`);
    return FALLBACK_PRICES;
  }
}

function activity(config, prices) {
  const file = path.join(ROOT, config.paths.state, 'session-models.json');
  const models = existsSync(file) ? JSON.parse(readFileSync(file, 'utf8')) : {};
  const get = async (route) =>
    JSON.parse((await exec('opencode', ['api', 'get', route], { cwd: ROOT, timeout: 30000, maxBuffer: 64 * 1024 * 1024 })).stdout);
  const roles = new Set(readdirSync(path.join(ROOT, '.opencode/agents')).filter((f) => f.endsWith('.md')).map((f) => f.slice(0, -3)));
  let last;
  let pending;
  return async (changes) => {
    if (last && Date.now() - last.time < 15000) return last;
    pending ??= collect(pricedReader(get, prices, models), realpathSync(ROOT), roles, changes)
      .then((result) => {
        writeFileSync(file, JSON.stringify(models));
        return (last = { result, etag: `"${hash(result)}"`, time: Date.now() });
      })
      .finally(() => (pending = undefined));
    return pending;
  };
}

async function main(args) {
  const port = args[0] === '--port' ? Number(args[1]) : 4711;
  if (!Number.isInteger(port) || (args.length && args[0] !== '--port')) throw Error('Usage: node scripts/factory-dashboard.mjs [--port 4711]');
  const config = loadConfig(ROOT);
  const server = board(ROOT, config, undefined, activity(config, await loadPrices()));
  const app = relabel(readFileSync(path.join(ROOT, '.factory/node_modules/software-factory/src/dashboard/app.mjs'), 'utf8'));
  const [serve] = server.listeners('request');
  server.removeListener('request', serve);
  server.on('request', (req, res) => {
    if (req.url !== '/app.mjs' || req.headers.host !== `localhost:${port}` && req.headers.host !== `127.0.0.1:${port}`) return serve(req, res);
    res.writeHead(200, { 'Content-Type': 'text/javascript', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' });
    return res.end(app);
  });
  server.once('error', (e) => {
    console.error(e.message);
    process.exitCode = 1;
  });
  server.listen(port, '127.0.0.1', () => console.log(`${config.project.name} · Factory · http://localhost:${port}`));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main(process.argv.slice(2));
