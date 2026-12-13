import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { readdir, realpath } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { hash } from './state.mjs';

const exec = promisify(execFile);
const numeric = (n) => (Number.isFinite(n) && n >= 0 ? n : null);
const identifier = (s) => typeof s === 'string' && /^[\w.:/-]{1,120}$/.test(s);

// Session usage is a cumulative counter. Read one latest row per session,
// never add repeated samples, parent dispatch counts or Langfuse observations.
export function summarize(rows, active, roles, changes) {
  const sessions = new Map();
  for (const s of rows) {
    if (!s.id || !s.time?.created || sessions.get(s.id)?.time.updated >= s.time.updated) continue;
    sessions.set(s.id, s);
  }
  const results = [];
  for (const s of sessions.values()) {
    const parents = new Set();
    let ancestor = s;
    while (ancestor && ancestor.agent !== 'factory' && !parents.has(ancestor.id)) {
      parents.add(ancestor.id);
      ancestor = sessions.get(ancestor.parentID);
    }
    const factory = ancestor?.agent === 'factory';
    if (!factory && !roles.has(s.agent)) continue;
    const matches = [
      ...new Set((s.title?.match(/[a-z][a-z0-9]+(?:-[a-z0-9]+)+/g) || []).filter((id) => changes.has(id))),
    ];
    const model = s.model;
    const { created, updated, busy, idle } = s.time;
    const state =
      active === null
        ? 'Unknown'
        : active[s.id]?.type === 'running'
          ? 'Running'
          : s.time.archived
            ? 'Archived'
            : s.outcome === 'failed'
              ? 'Failed'
              : s.outcome === 'interrupted'
                ? 'Interrupted'
                : 'Idle';
    results.push({
      key: hash(s.id),
      role: identifier(s.agent) ? s.agent : 'unassigned',
      scope: s.agent === 'factory' ? 'Supervisor' : factory ? 'Factory child' : 'Specialist',
      model: identifier(model?.providerID) && identifier(model?.id) ? `${model.providerID}/${model.id}` : 'unknown',
      change: matches.length === 1 ? matches[0] : null,
      state,
      created: numeric(created),
      updated: numeric(updated),
      busy: numeric(busy),
      idle: numeric(idle),
      input: numeric(s.tokens?.input),
      output: numeric(s.tokens?.output),
      reasoning: numeric(s.tokens?.reasoning),
      read: numeric(s.tokens?.cache?.read),
      write: numeric(s.tokens?.cache?.write),
      cost: numeric(s.cost),
    });
  }
  return results.sort((a, b) => Number(b.state === 'Running') - Number(a.state === 'Running') || b.updated - a.updated);
}

export async function collect(read, canonical, roles, changes) {
  const projects = await read('/api/project');
  const ids = [...new Set(projects.filter((p) => p.canonical === canonical && identifier(p.id)).map((p) => p.id))];
  if (!ids.length) throw Error('No matching project');
  let partial = false;
  const active = await read('/api/session/active')
    .then((r) => r.data ?? null)
    .catch(() => null);
  const pages = await Promise.all(
    ids.map(async (project) => {
      const rows = [];
      const params = new URLSearchParams({ project, limit: '500' });
      try {
        for (let i = 0; i < 10; i++) {
          const { data, cursor } = await read('/api/session?' + params);
          rows.push(...data.filter((r) => r.projectID === project));
          if (!cursor?.next || !data.length) return rows;
          params.set('cursor', cursor.next);
        }
      } catch {
        if (!rows.length) throw Error('History unavailable');
      }
      partial = true;
      return rows;
    }),
  );
  return { sessions: summarize(pages.flat(), active, roles, changes), partial, live: active !== null };
}

export function activityProvider(base) {
  let pending, last;
  async function load(changes) {
    const signal = AbortSignal.timeout(12000);
    const opts = { cwd: base, signal, maxBuffer: 16 * 1024 * 1024 };
    const git = await exec('git', ['rev-parse', '--path-format=absolute', '--git-common-dir'], opts);
    const canonical = await realpath(dirname(git.stdout.trim()));
    const roles = new Set(
      (await readdir(join(base, '.opencode/agents'))).filter((f) => f.endsWith('.md')).map((f) => f.slice(0, -3)),
    );
    const read = async (path) => JSON.parse((await exec('opencode', ['api', 'get', path], opts)).stdout);
    const result = await collect(read, canonical, roles, changes);
    return { result, etag: `"${hash(result)}"`, time: Date.now() };
  }
  return async (changes) => {
    if (last && Date.now() - last.time < 15000) return last;
    pending ??= load(changes)
      .then((value) => (last = value))
      .finally(() => (pending = null));
    return pending;
  };
}
