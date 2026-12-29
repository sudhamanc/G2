#!/usr/bin/env node
import { createServer } from 'node:http';
import { randomUUID } from 'node:crypto';
import { execFile, execFileSync } from 'node:child_process';
import { readFile, realpath, mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { KINDS } from './factory-board.mjs';
import { hash, reader, sources } from './board/state.mjs';
import { gate } from './board/control.mjs';
import { provider } from './board/telemetry.mjs';
import { activityProvider } from './board/activity.mjs';

const dir = join(import.meta.dirname, 'board');
const assets = new Map(['app.mjs', 'plan.mjs', 'metrics.mjs', 'rows.mjs', 'style.css'].map((f) => ['/' + f, f]));
const problem = (status, message) => Object.assign(Error(message), { status });
// SEC-1: loopback peer addresses as Node reports them — 127.0.0.0/8, ::1, and
// the ::ffff:127.0.0.1 IPv4-mapped form a dual-stack socket reports for IPv4
// peers. Anything else (LAN, link-local, public) is refused regardless of bind.
const isLoopback = (addr) => {
  if (typeof addr !== 'string' || !addr) return false;
  const v4 = addr.startsWith('::ffff:') ? addr.slice(7) : addr;
  return v4 === '::1' || /^127\.\d+\.\d+\.\d+$/.test(v4);
};
async function write(base, data, route, b) {
  const root = (await sources(base)).find((r) => r.key === b.source);
  if (!root) throw problem(409, 'Worktree changed. Refresh first.');
  for (const part of ['.opencode', '.opencode/board', '.opencode/board/messages']) {
    const path = join(root.path, part);
    await mkdir(path).catch((e) => {
      if (e.code !== 'EEXIST') throw e;
    });
    if ((await realpath(path)) !== path) throw problem(409, 'Invalid worktree target');
  }
  const args = [],
    text = typeof b.body === 'string' ? b.body.trim() : '';
  if (route !== 'post') {
    const t = data.threads.find((t) => t.key === b.key && t.sources.includes(root.key));
    if (!t || b.version !== t.version) throw problem(409, 'Thread changed. Review the latest version.');
    if (route === 'lifecycle') {
      const m = t.items.find((m) => m.id === b.id);
      if (!m?.actions.includes(b.action)) throw problem(403, 'This transition is not available to you.');
      args.push(b.action, m.id, '--by', 'human');
    } else args.push('reply', '--id', t.id, '--author', 'human', '--stdin');
  } else {
    if (
      !KINDS.includes(b.kind) ||
      b.kind === 'status' ||
      typeof b.subject !== 'string' ||
      !b.subject.trim() ||
      b.subject.startsWith('--') ||
      b.subject.length > 300 ||
      b.subject.includes('\0')
    )
      throw problem(400, 'Invalid subject or kind');
    args.push('post', '--author', 'human', '--subject', b.subject, '--kind', b.kind, '--stdin');
    if (b.change && data.cards.some((c) => c.id === b.change)) args.push('--change', b.change);
  }
  if (route !== 'lifecycle' && !text) throw problem(400, 'Message required');
  return new Promise((resolve, reject) => {
    const child = execFile(
      process.execPath,
      [join(import.meta.dirname, 'factory-board.mjs'), ...args],
      { cwd: root.path, timeout: 15000, env: { ...process.env, GALAXY_BOARD_WORKTREE: root.path } },
      (err, out) =>
        err ? reject(problem(409, 'Message not saved. Refresh and retry.')) : resolve({ result: out.trim() }),
    );
    child.stdin.on('error', () => {});
    child.stdin.end(text);
  });
}

export function board(
  base = join(import.meta.dirname, '..'),
  telemetry = provider(),
  activity = activityProvider(base),
) {
  const git = execFileSync('git', ['rev-parse', '--absolute-git-dir'], { cwd: base, encoding: 'utf8' }).trim();
  const controls = gate(join(git, 'factory-board')),
    read = reader(base),
    sessions = new Map();
  let current,
    pending,
    expires = 0,
    queue = Promise.resolve();
  async function snapshot(force = false) {
    if (force && pending) await pending;
    if (force || Date.now() >= expires) {
      pending ??= read()
        .then((data) => {
          const { threads, ...rest } = data;
          const view = { ...rest, threads: threads.map((t) => ({ ...t, items: undefined })), ...controls.snapshot() };
          current = { data, view, etag: `"${hash(view)}"` };
          expires = Date.now() + 1500;
        })
        .finally(() => {
          pending = null;
        });
      await pending;
    }
    return current;
  }
  const server = createServer(async (req, res) => {
    const send = (code, obj) => {
      res.writeHead(code, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(obj));
    };
    try {
      // SEC-1: the peer itself must be loopback, whatever the bind says. The
      // Host header below is attacker-controlled and proves nothing about
      // locality, so this remoteAddress check — not the Host check — is the
      // control that keeps off-machine callers out.
      if (!isLoopback(req.socket.remoteAddress)) throw problem(403, 'Local access only');
      const host = req.headers.host;
      if (!['localhost', '127.0.0.1'].some((h) => host === `${h}:${req.socket.localPort}`))
        throw problem(403, 'Local access only');
      const origin = 'http://' + host,
        url = new URL(req.url, origin),
        path = url.pathname;
      res.setHeader('Cache-Control', 'no-store');
      res.setHeader(
        'Content-Security-Policy',
        `default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`,
      );
      res.setHeader('Cross-Origin-Resource-Policy', 'same-origin');
      res.setHeader('X-Content-Type-Options', 'nosniff');
      if (req.headers.origin && req.headers.origin !== origin) throw problem(403, 'Wrong origin');
      if (req.method === 'GET' && path === '/') {
        for (const [key, time] of sessions) if (time < Date.now()) sessions.delete(key);
        const token = randomUUID();
        sessions.set(token, Date.now() + 8 * 3600000);
        res.setHeader('Content-Type', 'text/html; charset=utf-8');
        return res.end((await readFile(join(dir, 'index.html'), 'utf8')).replace('SESSION_TOKEN', token));
      }
      if (assets.has(path)) {
        res.setHeader('Content-Type', path.endsWith('.css') ? 'text/css' : 'text/javascript');
        return res.end(await readFile(join(dir, assets.get(path))));
      }
      if (!(sessions.get(req.headers['x-board-session']) > Date.now()))
        throw problem(401, 'Session expired. Reload the board.');
      const route = path.slice(5);
      if (!path.startsWith('/api/')) throw problem(404, 'Unknown route');
      if (req.method === 'POST') {
        if (req.headers.origin !== origin || !req.headers['content-type']?.startsWith('application/json'))
          throw problem(403, 'Invalid request origin');
        if (!['controls', 'lifecycle', 'reply', 'post'].includes(route)) throw problem(404, 'Unknown action');
        let body = '';
        req.setEncoding('utf8');
        for await (const part of req) {
          body += part;
          if (body.length > 32000) throw problem(400, 'Request too large');
        }
        let b;
        try {
          b = JSON.parse(body);
        } catch {}
        if (!b || typeof b !== 'object') throw problem(400, 'Invalid request');
        const task = queue
          .then(async () => {
            if (route === 'controls') {
              let receipt;
              try {
                receipt = controls.request(b);
              } catch (e) {
                throw problem(e.message === 'invalid' ? 400 : 409, 'Invalid or conflicting command');
              }
              if (receipt.status === 'rejected')
                throw problem(receipt.reason === 'Runner unavailable' ? 503 : 409, receipt.reason);
              return receipt;
            }
            return write(base, (await snapshot(true)).data, route, b);
          })
          .finally(() => {
            expires = 0;
          });
        queue = task.catch(() => {});
        return send(route === 'controls' ? 202 : 200, await task);
      }
      if (req.method !== 'GET') throw problem(405, 'Unsupported method');
      const { data, view, etag } = await snapshot();
      if (route === 'snapshot') {
        res.setHeader('ETag', etag);
        if (req.headers['if-none-match'] === etag) {
          res.writeHead(304);
          return res.end();
        }
        return send(200, view);
      }
      if (route === 'thread') {
        const t = data.threads.find((t) => t.key === url.searchParams.get('key'));
        if (t) return send(200, t);
      }
      if (route === 'activity') {
        const report = await activity(new Set(data.cards.map((c) => c.id)));
        res.setHeader('ETag', report.etag);
        res.setHeader('X-Activity-As-Of', String(report.time));
        if (req.headers['if-none-match'] === report.etag) {
          res.writeHead(304);
          return res.end();
        }
        return send(200, { ...report.result, asOf: report.time });
      }
      if (route === 'traces') {
        const days = Number(url.searchParams.get('days') || 7),
          change = url.searchParams.get('change');
        if (![1, 7, 30].includes(days) || (change && !data.cards.some((c) => c.id === change)))
          throw problem(400, 'Invalid trace filter');
        const result = await telemetry(days, change);
        return send(200, {
          ...result,
          observations: result.observations.filter((o) => data.cards.some((c) => c.id === o.change)),
        });
      }
      if (route === 'board')
        return send(200, {
          roots: data.roots,
          messages: data.threads.flatMap((t) => t.items.map((m) => ({ ...m, wt: t.wt }))),
        });
      const cards = data.cards;
      if (route === 'kanban') return send(200, { cards });
      if (route === 'plan') {
        const planned = cards.filter((c) => c.track);
        const focus = (column) => planned.filter((c) => c.column === column);
        return send(200, {
          tracks: [...new Set(planned.map((c) => c.track))].map((name) => ({
            name,
            changes: planned.filter((c) => c.track === name),
          })),
          edges: planned.flatMap((c) => c.deps.map((d) => [d, c.id])),
          focus: {
            active: focus('in-progress'),
            blocked: focus('blocked'),
            ready: planned.filter((c) => c.state === 'Ready to start'),
          },
        });
      }
      throw problem(404, 'Not found');
    } catch (e) {
      send(e.status || 503, { error: e.status ? e.message : 'Source unavailable. Retrying.' });
    }
  });
  server.on('close', controls.close);
  return server;
}

/**
 * @typedef {import('node:http').Server & { v6?: import('node:http').Server }} DualServer
 */
/**
 * SEC-1: production entry — binds LOOPBACK ONLY, one listener per address
 * family sharing the single request handler, so http://localhost works whether
 * the browser resolves localhost to 127.0.0.1 (IPv4) or ::1 (IPv6) first. The
 * '::' wildcard is never bound: it accepts connections on every interface, LAN
 * peers included (the old bind let a LAN peer mint a session token with a
 * spoofed Host header). The handler additionally rejects any non-loopback
 * remoteAddress, so locality is enforced even if a future change re-binds a
 * wildcard. Returns the IPv4 server; the IPv6 listener is attached as `.v6`.
 */
export function serve(port = 4711, onListen, base) {
  /** @type {DualServer} */
  const server = board(base);
  const handler = /** @type {import('node:http').RequestListener} */ (server.listeners('request')[0]);
  const v6 = createServer(handler);
  server.v6 = v6;
  server.on('close', () => v6.close());
  v6.on('error', (e) => console.error(`board-ui: IPv6 loopback listener failed (${e.message})`));
  v6.listen(port, '::1');
  server.listen(port, '127.0.0.1', onListen);
  return server;
}
if (import.meta.main) {
  const i = process.argv.indexOf('--port'),
    port = i < 0 ? 4711 : Number(process.argv[i + 1]);
  serve(port, () => console.log(`Galaxy Factory · http://localhost:${port}`));
}
