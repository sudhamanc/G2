#!/usr/bin/env node
/**
 * The pinned Factory dashboard, with Galaxy's models priced.
 *
 *   node scripts/factory-dashboard.mjs [--port 4711]
 *
 * Factory estimates each session at OpenRouter's list price for its model. Three
 * things would leave most Galaxy sessions without a price, so this fills them in:
 * OpenCode records no model on most sub-agent sessions, Factory does not know the
 * local `cmaclab` provider, and OpenRouter lists no cache price for some models.
 */
import { execFile } from 'node:child_process';
import { existsSync, readFileSync, readdirSync, realpathSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { loadConfig } from '../.factory/node_modules/software-factory/src/config.mjs';
import { collect } from '../.factory/node_modules/software-factory/src/dashboard/activity.mjs';
import { priceProvider } from '../.factory/node_modules/software-factory/src/dashboard/prices.mjs';
import { board } from '../.factory/node_modules/software-factory/src/dashboard/server.mjs';
import { hash } from '../.factory/node_modules/software-factory/src/dashboard/state.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const exec = promisify(execFile);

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

/** Wrap an OpenCode reader so that each session names its model. The effort suffix (`-high`) has no price of its own. */
export function modelReader(read, models) {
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
        return { ...s, model: model && { ...model, id: model.id.replace(/-(?:high|low|medium)$/, '') } };
      }),
    };
  };
}

/** OpenRouter bills cache use at the input price when a model lists no cache price. */
export function withCachePrices(list) {
  return {
    ...list,
    models: list.models.map((m) => ({
      ...m,
      rates: { ...m.rates, read: m.rates.read ?? m.rates.input, write: m.rates.write ?? m.rates.input },
    })),
  };
}

const RESELLERS = "new Set(['opencode', 'opencode-go', 'github-copilot'])";

/** Let the dashboard match `cmaclab` models by name, as it does for other resellers. */
export function knowLocalProvider(source) {
  if (!source.includes(RESELLERS)) throw Error('The Factory price matching changed. Update RESELLERS.');
  return source.replace(RESELLERS, RESELLERS.replace("'opencode',", "'cmaclab', 'opencode',"));
}

const PLUGIN = '.opencode/plugins/galaxy-factory-tracing';

/** The checkouts whose factory runs do not reach Langfuse, and why. */
export function untraced(checkouts) {
  return checkouts.flatMap((dir) => {
    const file = path.join(dir, '.factory/state/tracing.json');
    try {
      const state = JSON.parse(readFileSync(file, 'utf8'));
      return state.on ? [] : [{ name: path.basename(dir), reason: state.reason }];
    } catch {
      // The plugin has not started here since it began recording its state.
      const ready = !existsSync(path.join(dir, PLUGIN)) || existsSync(path.join(dir, PLUGIN, 'node_modules')) || existsSync(path.join(dir, PLUGIN, 'install.ts'));
      return ready ? [] : [{ name: path.basename(dir), reason: 'the tracing packages are missing' }];
    }
  });
}

/** Add the Langfuse warning to the dashboard page. */
export function withTracingWarning(html, off) {
  if (!off.length) return html;
  const text = (s) => String(s).replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
  const list = off.map((o) => `<b>${text(o.name)}</b>: ${text(o.reason)}`).join('<br>');
  const anchor = '<div id="alert"';
  if (!html.includes(anchor)) throw Error('The Factory page changed. Update the tracing warning.');
  return html.replace(anchor, () => `<p role="alert">Langfuse tracing is off, so these runs are not recorded.<br>${list}</p>${anchor}`);
}

async function checkouts() {
  const { stdout } = await exec('git', ['worktree', 'list', '--porcelain'], { cwd: ROOT });
  return [...stdout.matchAll(/^worktree (.+)$/gm)].map((m) => m[1]).filter((dir) => existsSync(dir));
}

function activity(config) {
  const file = path.join(ROOT, config.paths.state, 'session-models.json');
  const models = existsSync(file) ? JSON.parse(readFileSync(file, 'utf8')) : {};
  const get = async (route) =>
    JSON.parse((await exec('opencode', ['api', 'get', route], { cwd: ROOT, timeout: 30000, maxBuffer: 64 * 1024 * 1024 })).stdout);
  const roles = new Set(readdirSync(path.join(ROOT, '.opencode/agents')).filter((f) => f.endsWith('.md')).map((f) => f.slice(0, -3)));
  let last;
  let pending;
  return async (changes) => {
    if (last && Date.now() - last.time < 15000) return last;
    pending ??= collect(modelReader(get, models), realpathSync(ROOT), roles, changes)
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
  const prices = priceProvider(path.join(ROOT, config.paths.state));
  const server = board(ROOT, config, undefined, activity(config), async () => withCachePrices(await prices()));
  const metrics = knowLocalProvider(readFileSync(path.join(ROOT, '.factory/node_modules/software-factory/src/dashboard/metrics.mjs'), 'utf8'));
  const [serve] = server.listeners('request');
  server.removeListener('request', serve);
  server.on('request', async (req, res) => {
    if (req.method === 'GET' && req.url === '/') {
      const off = await checkouts().then(untraced).catch(() => []);
      const end = res.end.bind(res);
      res.end = (body, ...rest) => end(res.statusCode === 200 ? withTracingWarning(String(body), off) : body, ...rest);
    }
    if (req.url !== '/metrics.mjs' || req.headers.host !== `localhost:${port}` && req.headers.host !== `127.0.0.1:${port}`) return serve(req, res);
    res.writeHead(200, { 'Content-Type': 'text/javascript', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' });
    return res.end(metrics);
  });
  server.once('error', (e) => {
    console.error(e.message);
    process.exitCode = 1;
  });
  server.listen(port, '127.0.0.1', () => console.log(`${config.project.name} · Factory · http://localhost:${port}`));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main(process.argv.slice(2));
