import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createHash } from 'node:crypto';
import { readdir, readFile, realpath, stat } from 'node:fs/promises';
import { join } from 'node:path';
import { statusOf, isActionable, addressedTo } from '../factory-board.mjs';
import { rows, dependencies } from './plan.mjs';

const exec = promisify(execFile);
export const hash = (value) => createHash('sha256').update(JSON.stringify(value)).digest('hex').slice(0, 24);
const git = async (cwd, ...args) => (await exec('git', args, { cwd })).stdout.trim();
export async function sources(base) {
  const entries = new Map([[base, 'local']]);
  const text = await git(base, 'worktree', 'list', '--porcelain', '-z');
  for (const record of text.split('\0\0')) {
    const [line, ...info] = record.split('\0');
    if (!line.startsWith('worktree ') || info.includes('bare')) continue;
    const path = line.slice(9);
    entries.set(path, info.find((l) => l.startsWith('branch '))?.slice(18) || `detached-${hash(path).slice(0, 5)}`);
  }
  return [...entries].map(([path, label]) => ({ path, label, key: hash(path) }));
}

export function parseLog(text) {
  return [...text.matchAll(/^##\s+\d+\.\s+(.+?)\s*·\s*(.+?)\s*·\s*(.+?)\s*·\s*(\S+)\s*$/gm)].map(
    ([, stage, agent, status, ts]) => ({ stage, agent, status, ts }),
  );
}

const actionable = (m) => !m.resolved && isActionable(m) && statusOf(m) !== 'closed';
export function transitions(m, root) {
  if (!isActionable(m)) return [];
  const owner = m.owner === 'human' || addressedTo(m, 'human');
  const raiser = root.author === 'human';
  return (
    {
      open: owner ? ['ack', 'fix'] : [],
      acked: owner ? ['fix'] : [],
      fixed: raiser ? ['verify', 'reopen'] : [],
      verified: raiser ? ['close'] : [],
    }[statusOf(m)] || []
  );
}

function conversations(roots, warnings) {
  const groups = new Map();
  for (const { key, label, messages } of roots) {
    const children = Map.groupBy(
      messages.filter((m) => m.thread),
      (m) => m.thread,
    );
    for (const root of messages.filter((m) => !m.thread)) {
      const items = [root, ...(children.get(root.id) || [])];
      children.delete(root.id);
      const identity = hash([root.id, root.ts, root.author, root.subject, root.body]);
      const digest = hash(items);
      if (groups.has(digest)) {
        groups.get(digest).sources.push(key);
        continue;
      }
      const targets = new Set(
        items.flatMap((m) => [...(m.to || []), m.owner, /^\s*@([\w-]+):/.exec(m.subject)?.[1]].filter(Boolean)),
      );
      groups.set(digest, {
        key: `${key}-${identity}`,
        identity,
        version: digest,
        source: key,
        sources: [key],
        wt: label,
        id: root.id,
        author: root.author,
        subject: root.subject,
        kind: root.kind,
        severity: root.severity,
        change: root.change,
        stage: root.stage,
        ts: items.at(-1).ts,
        count: items.length - 1,
        targets: [...targets],
        open: items.some(actionable),
        status: statusOf(root),
        human: items.some(
          (m) => actionable(m) && (m.author === 'human' || m.owner === 'human' || addressedTo(m, 'human')),
        ),
        items: items.map((m) => ({ ...m, status: statusOf(m), actions: transitions(m, root) })),
      });
    }
    if (children.size) warnings.push(`${label}: ${children.size} missing thread roots`);
  }
  return [...groups.values()].sort((a, b) => b.ts.localeCompare(a.ts));
}

export function project(roots, warnings = []) {
  const threads = conversations(roots, warnings),
    cards = new Map(),
    files = new Map();
  const ensure = (id) => {
    if (!cards.has(id))
      cards.set(id, {
        id,
        entries: [],
        deps: [],
        sources: [],
        archived: false,
        title: id.replace(/^add-/, '').replaceAll('-', ' '),
      });
    return cards.get(id);
  };
  for (const r of roots) {
    for (const t of r.tracks) if (!files.has(t.name)) files.set(t.name, t);
    for (const log of r.logs) {
      const c = ensure(log.id);
      c.sources.push(r.key);
      const last = log.entries.at(-1);
      const score = (r.label === `change/${c.id}` ? 4 : 0) + (log.archived ? 2 : 0);
      if (c.score !== undefined && (score < c.score || (score === c.score && (c.ts || '') >= (last?.ts || ''))))
        continue;
      if (c.score !== undefined && c.archived !== log.archived)
        warnings.push(`${c.id}: active and archived copies differ; using ${r.label}`);
      Object.assign(c, { stage: '', status: '', agent: '', ts: '' }, log, last, {
        score,
        wt: r.label,
        source: r.key,
        commit: r.commit,
      });
    }
  }
  const tracks = [...files.values()];
  dependencies(tracks);
  for (const t of tracks)
    for (const r of t.changes) {
      const { status, ...fields } = r;
      Object.assign(ensure(r.id), fields, { roadmapStatus: status });
    }
  for (const t of threads) {
    const m = t.items[0];
    const mentions = [
      ...new Set(
        `${m.subject} ${m.body} ${(m.refs || []).join(' ')}`
          .match(/[a-z][a-z0-9]+(?:-[a-z0-9]+)+/g)
          ?.filter((id) => cards.has(id)),
      ),
    ];
    t.change ||= mentions.length === 1 ? mentions[0] : null;
    const c = cards.get(t.change);
    if (!c || m.author !== 'factory' || m.kind !== 'status' || (c.factoryLast?.ts || '') >= m.ts) continue;
    c.factoryLast = { subject: m.subject, ts: m.ts, key: t.key };
  }
  for (const c of cards.values()) {
    const f = c.factoryLast,
      newer = f && Date.parse(f.ts) >= Date.parse(c.ts || '1970');
    const resumed = newer && /dispatch|resumed|fix cycle/i.test(f.subject) && !/escalat/i.test(f.subject);
    c.derived =
      !c.archived &&
      c.wt === `change/${c.id}` &&
      !!c.commit &&
      (!c.ts || Date.parse(c.commit) - Date.parse(c.ts) > 3600000);
    if (c.archived) c.state = 'Archived';
    else if (newer && /final (?:test|verification)|re-verification pending/i.test(f.subject)) c.state = 'Verifying';
    else if (/^(BLOCKED|FAIL)/.test(c.status) && !resumed) c.state = 'Blocked';
    else if (c.ts || c.derived || resumed || /^in-progress/i.test(c.roadmapStatus)) c.state = 'In progress';
    else if (c.issue || !c.track || c.roadmapStatus === 'done') c.state = 'Check evidence';
    else c.state = c.deps.every((id) => cards.get(id)?.archived) ? 'Ready to start' : 'Waiting';
    c.column = c.archived
      ? 'done'
      : c.state === 'Blocked'
        ? 'blocked'
        : ['Verifying', 'In progress'].includes(c.state)
          ? 'in-progress'
          : 'queued';
    c.next = {
      Verifying: 'Collect final test report',
      Blocked: 'Resolve blocker',
      'Check evidence': 'Check source records',
      Waiting: 'Complete prerequisites',
      'Ready to start': 'Available for dispatch',
      'In progress': 'Await next handoff',
      Archived: 'Completed',
    }[c.state];
  }
  return { cards: [...cards.values()], threads, roots: roots.map(({ key, label }) => ({ key, label })), warnings };
}

export function reader(base) {
  const cache = new Map();
  return async () => {
    const warnings = [],
      used = new Set();
    async function list(dir) {
      try {
        if ((await realpath(dir)) !== dir) throw Error('Unsafe directory');
        return (await readdir(dir)).sort();
      } catch (e) {
        if (e.code === 'ENOENT') return [];
        throw e;
      }
    }
    async function read(file, optional = false) {
      try {
        const s = await stat(file, { bigint: true });
        const version = `${s.ino}:${s.mtimeNs}:${s.size}`;
        used.add(file);
        if (cache.get(file)?.version !== version) {
          if ((await realpath(file)) !== file) throw Error('Unsafe source');
          cache.set(file, { version, text: await readFile(file, 'utf8') });
        }
        return cache.get(file).text;
      } catch (e) {
        if (optional && e.code === 'ENOENT') return '';
        throw e;
      }
    }
    const roots = (await sources(base)).map((r) => ({ ...r, messages: [], logs: [], tracks: [], commit: null }));
    for (const r of roots) {
      const dir = join(r.path, '.opencode/board/messages'),
        changes = join(r.path, 'openspec/changes'),
        docs = join(r.path, 'docs/roadmap');
      r.commit = await git(r.path, 'log', '-1', '--format=%cI').catch(() => null);
      const files = (await list(dir)).filter((f) => /^m-\d+\.json$/.test(f));
      for (let i = 0; i < files.length; i += 48) {
        r.messages.push(
          ...(await Promise.all(
            files.slice(i, i + 48).map(async (f) => {
              const m = JSON.parse(await read(join(dir, f)));
              if (m.id + '.json' !== f || !m.ts) throw Error('Incomplete message');
              return m;
            }),
          )),
        );
      }
      r.messages.sort((a, b) => a.ts.localeCompare(b.ts));
      for (const archive of ['', 'archive'])
        for (const d of await list(join(changes, archive))) {
          const id = d.replace(/^\d{4}-\d{2}-\d{2}-/, '');
          if (d === 'archive' || !/^[a-z][a-z0-9-]+$/.test(id)) continue;
          const text = await read(join(changes, archive, d, 'factory/log.md'), true);
          r.logs.push({ id, archived: !!archive, entries: parseLog(text) });
        }
      for (const f of await list(docs))
        if (f.endsWith('.md')) {
          const name = f.slice(0, -3),
            changes = rows(await read(join(docs, f)), name);
          if (changes.length) r.tracks.push({ name, changes });
        }
    }
    for (const k of cache.keys()) if (!used.has(k)) cache.delete(k);
    return project(roots, warnings);
  };
}
