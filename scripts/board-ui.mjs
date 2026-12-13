#!/usr/bin/env node
/**
 * Galaxy factory collaboration board — live UI (aggregated across worktrees).
 *
 * One UI, three views, served at http://localhost:4711 (override with --port):
 *
 *   Threads — Slack-style threadable board of .opencode/board/ messages.
 *   Kanban  — pipeline view of every OpenSpec change: Done / Ready to
 *             archive / In progress / Blocked / Queued, aggregated from all
 *             worktrees' factory logs, roadmaps and board messages. Cards are
 *             tagged with the agent that last acted and the worktree; click a
 *             card to expand its full stage history (which agent did what).
 *   Plan    — visual project plan: the roadmap tracks as timelines (done /
 *             active / ready / blocked / planned) plus a clickable dependency
 *             graph with upstream-chain highlighting, built from
 *             docs/roadmap/*.md merged with live factory state.
 *
 * The board lives in .opencode/board/messages/ per git branch, so each
 * worktree carries its own copy. Both views aggregate ALL worktrees of the
 * repository: messages are read directly from every worktree's message
 * directory, deduplicated (same id + same content), and tagged with their
 * worktree/branch. Replies written from the UI are routed to the worktree
 * that owns the thread's root message; new posts go to the worktree the UI
 * runs from.
 *
 * Usage: node scripts/board-ui.mjs [--port 4711]
 */
import { createServer } from 'node:http';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const execFileP = promisify(execFile);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const CLI = path.join(ROOT, 'scripts', 'factory-board.mjs');

const args = process.argv.slice(2);
const portIdx = args.indexOf('--port');
const PORT = portIdx >= 0 ? Number.parseInt(args[portIdx + 1], 10) : 4711;

// ---------------------------------------------------------------- discovery

async function discoverRoots() {
  const roots = new Map(); // path -> branch label
  roots.set(ROOT, '');
  try {
    const { stdout } = await execFileP('git', ['worktree', 'list', '--porcelain'], { cwd: ROOT });
    let cur = null;
    for (const line of stdout.split('\n')) {
      if (line.startsWith('worktree ')) {
        cur = line.slice('worktree '.length).trim();
        if (cur && !roots.has(cur)) roots.set(cur, '');
      } else if (line.startsWith('branch refs/heads/') && cur && roots.has(cur) && !roots.get(cur)) {
        roots.set(cur, line.slice('branch refs/heads/'.length).trim());
      }
    }
  } catch { /* not a git repo — serve ROOT only */ }
  for (const [p, label] of roots) if (!label) roots.set(p, path.basename(p));
  return roots;
}

async function lastCommitTs(root) {
  try {
    const { stdout } = await execFileP('git', ['log', '-1', '--format=%cI'], { cwd: root });
    return stdout.trim();
  } catch { return ''; }
}

// ---------------------------------------------------------------- board data

async function loadBoard() {
  const roots = await discoverRoots();
  const seen = new Set();
  const out = [];
  for (const [root, label] of roots) {
    const dir = path.join(root, '.opencode/board', 'messages');
    let files = [];
    try {
      files = (await fs.readdir(dir)).filter(f => f.endsWith('.json'));
    } catch { continue; }
    for (const f of files) {
      try {
        const raw = await fs.readFile(path.join(dir, f), 'utf8');
        const m = JSON.parse(raw);
        // Deduplicate identical messages (same id + same content) that exist
        // in several worktrees. Same id with different content (a collision
        // not yet renumbered) is kept — both are real.
        const key = m.id + '::' + JSON.stringify([m.ts, m.author, m.kind, m.subject, m.body]);
        if (seen.has(key)) continue;
        seen.add(key);
        out.push({ ...m, wt: label, wtPath: root });
      } catch { /* mid-write or corrupt file — skip this poll */ }
    }
  }
  out.sort((a, b) => (a.ts > b.ts ? 1 : a.ts < b.ts ? -1 : 0));
  return { roots: [...roots.entries()].map(([p, l]) => ({ path: p, label: l })), messages: out };
}

// ---------------------------------------------------------------- kanban data

const LOG_ENTRY = /^##\s+\d+\.\s+(.+?)\s*·\s*(.+?)\s*·\s*(.+?)\s*·\s*(\d{4}-\d{2}-\d{2}T[\d:Z+.+-]+)\s*$/;

async function parseFactoryLog(file) {
  try {
    const text = await fs.readFile(file, 'utf8');
    const entries = [];
    for (const line of text.split('\n')) {
      const m = line.match(LOG_ENTRY);
      if (m) entries.push({ stage: m[1], agent: m[2], status: m[3], ts: m[4] });
    }
    return entries;
  } catch { return []; }
}

async function parseRoadmap(file) {
  // | n | change-id | title | ... | status |
  try {
    const text = await fs.readFile(file, 'utf8');
    const out = [];
    for (const line of text.split('\n')) {
      const cells = line.split('|').map(c => c.trim()).filter((c, i, a) => !(i === 0 && c === '') && !(i === a.length - 1 && c === ''));
      if (cells.length >= 7 && /^\d+$/.test(cells[0]) && /^[a-z][a-z0-9-]+$/.test(cells[1])) {
        out.push({ id: cells[1], title: cells[2], status: cells[cells.length - 1] });
      }
    }
    return out;
  } catch { return []; }
}

async function loadKanban() {
  const roots = await discoverRoots();
  const changes = new Map(); // id -> card
  const boardByChange = new Map();
  const factoryStatusByChange = new Map();

  const ensure = (id) => {
    if (!changes.has(id)) {
      changes.set(id, {
        id, title: '', column: 'queued', stage: '', agent: '', status: '', ts: '',
        wt: '', path: '', root: '', archived: false, factoryLast: null, derived: false, entries: [],
      });
    }
    return changes.get(id);
  };

  for (const [root, label] of roots) {
    const chDir = path.join(root, 'openspec', 'changes');
    let active = [];
    try { active = (await fs.readdir(chDir)).filter(d => !d.startsWith('.') && d !== 'archive'); } catch { }
    for (const id of active) {
      const entries = await parseFactoryLog(path.join(chDir, id, 'factory', 'log.md'));
      const card = ensure(id);
      const canonical = label === `change/${id}`;
      const last = entries[entries.length - 1];
      const cardTs = last ? last.ts : '';
      const curTs = card.ts || '';
      if (canonical || cardTs >= curTs) {
        card.wt = label;
        card.root = root;
        card.path = path.join(root, 'openspec', 'changes', id, 'factory', 'log.md');
        if (last) { card.stage = last.stage; card.agent = last.agent; card.status = last.status; card.ts = last.ts; }
        card.entries = entries;
      }
    }
    let archived = [];
    try { archived = (await fs.readdir(path.join(chDir, 'archive'))).filter(d => !d.startsWith('.')); } catch { }
    for (const dir of archived) {
      const id = dir.replace(/^\d{4}-\d{2}-\d{2}-/, '');
      const card = ensure(id);
      card.archived = true;
      if (!card.wt) card.wt = label;
      if (!card.path) card.path = path.join(chDir, 'archive', dir, 'factory', 'log.md');
      if (!card.ts) {
        const entries = await parseFactoryLog(path.join(chDir, 'archive', dir, 'factory', 'log.md'));
        const last = entries[entries.length - 1];
        if (last) { card.stage = last.stage; card.agent = last.agent; card.status = last.status; card.ts = last.ts; }
        card.entries = entries;
      }
    }
    let roadmaps = [];
    try { roadmaps = (await fs.readdir(path.join(root, 'docs', 'roadmap'))).filter(f => f.endsWith('.md')); } catch { }
    for (const rf of roadmaps) {
      for (const r of await parseRoadmap(path.join(root, 'docs', 'roadmap', rf))) {
        const card = ensure(r.id);
        if (!card.title) card.title = r.title;
      }
    }
    // Board messages — attribute to changes by mentions in subject/body/refs
    try {
      const dir = path.join(root, '.opencode', 'board', 'messages');
      for (const f of (await fs.readdir(dir)).filter(x => x.endsWith('.json'))) {
        let m;
        try { m = JSON.parse(await fs.readFile(path.join(dir, f), 'utf8')); } catch { continue; }
        const hay = `${m.subject || ''} ${m.body || ''} ${(m.refs || []).join(' ')}`;
        for (const id of changes.keys()) {
          if (hay.includes(id)) {
            const cur = boardByChange.get(id);
            if (!cur || m.ts > cur.ts) boardByChange.set(id, m);
            if (m.author === 'factory' && m.kind === 'status') {
              const fsCur = factoryStatusByChange.get(id);
              if (!fsCur || m.ts > fsCur.ts) factoryStatusByChange.set(id, m);
            }
          }
        }
      }
    } catch { /* no board dir */ }
  }

  const SELF_HEAL_MIN = 60; // a log this many minutes behind real activity counts as stale
  for (const card of changes.values()) {
    if (card.archived) { card.column = 'done'; card.status = 'archived'; continue; }
    const s = (card.status || '').toUpperCase();
    if (s.startsWith('BLOCKED') || s.startsWith('FAIL')) card.column = 'blocked';
    else if (!card.ts) card.column = 'queued';
    else if (s.startsWith('CHANGES_REQUESTED')) card.column = 'in-progress';
    else if (/^(deploy|docs)/.test(card.stage) && s.startsWith('PASS')) card.column = 'ready';
    else card.column = 'in-progress';
    const fm = boardByChange.get(card.id);
    if (fm && fm.author === 'factory') card.factoryLast = { ts: fm.ts, subject: fm.subject, kind: fm.kind };

    // A factory dispatch/status message newer than the last log verdict
    // supersedes a blocked state: the factory has arbitrated and re-dispatched
    // (or work resumed), and the next log entry only lands when that round
    // reports. Keep the log as the verdict channel, but do not render a
    // superseded BLOCKED as the card's true state. Escalation messages
    // ("BLOCKED — escalating") deliberately do not match.
    const fsm = factoryStatusByChange.get(card.id);
    if (card.column === 'blocked' && fsm && fsm.ts > (card.ts || '') &&
        /dispatch|fix cycle|resumed|re-dispatch/i.test(fsm.subject || '')) {
      card.column = 'in-progress';
      card.dispatchNote = fsm.subject;
      card.dispatchTs = fsm.ts;
    }

    // Self-heal: when the factory log is missing or far behind real activity
    // (board messages + git commits), derive the card from that activity so a
    // stale/absent log never renders as the true state. `factory-log.mjs check`
    // flags the same gap so the factory can write the missing entry.
    const commitTs = card.root ? await lastCommitTs(card.root) : '';
    // Self-heal ONLY a change that really exists (has an openspec/changes dir,
    // so card.root is set) with real git activity landing and a log that is
    // missing or behind that git. A board message alone is dialogue, not work,
    // and a planned change has no worktree — neither may mark a card derived.
    const logStale = !card.ts || (commitTs && (Date.parse(commitTs) - Date.parse(card.ts)) / 60000 > SELF_HEAL_MIN);
    if (card.root && commitTs && logStale && card.wt === 'change/' + card.id) {
      card.column = 'in-progress';
      card.agent = (fm && fm.author) ? fm.author : (card.agent || 'factory');
      card.status = 'DERIVED';
      card.stage = card.stage || 'active';
      card.ts = commitTs;
      card.derived = true;
    }
  }

  return { cards: [...changes.values()] };
}

// ---------------------------------------------------------------- plan data

const TRACK_ORDER = [
  'platform-foundations.md',
  'order-walking-skeleton.md',
  'full-platform.md',
  'consolidate-requirements-and-close-stakeholder-gaps.md',
];
const TRACK_ALIAS = {
  'full-platform': 'full-platform.md',
  skeleton: 'order-walking-skeleton.md',
  'walking-skeleton': 'order-walking-skeleton.md',
  foundations: 'platform-foundations.md',
};

async function parseRoadmapFull(file) {
  // | n | change-id | title | capabilities | depends on | demo value | status |
  try {
    const text = await fs.readFile(file, 'utf8');
    const rows = [];
    for (const line of text.split('\n')) {
      if (!/^\s*\|/.test(line)) continue;
      const cells = line.split('|').map(c => c.trim())
        .filter((c, i, a) => !(i === 0 && c === '') && !(i === a.length - 1 && c === ''));
      if (cells.length >= 7 && /^\d+$/.test(cells[0]) && /^[a-z][a-z0-9-]+$/.test(cells[1])) {
        rows.push({
          n: Number(cells[0]), id: cells[1], title: cells[2], capabilities: cells[3],
          depends: cells[4], demo: cells[5], status: cells[cells.length - 1],
        });
      }
    }
    return rows;
  } catch { return []; }
}

// Resolve a "Depends on" cell (e.g. "skeleton (1-5), skeleton 6 (`add-orchestration`)",
// "1, full-platform 4 (in-progress)", "delivered catalog/ordering work (independent)")
// into change ids using each roadmap file's row-number map.
function resolveDeps(depends, selfFile, rowId) {
  const ids = new Set();
  const re = /(full-platform|skeleton|foundations)?\s*\(?(\d+(?:\s*[-,]\s*\d+)*)\)?/g;
  let m;
  while ((m = re.exec(String(depends || '')))) {
    const tf = m[1] ? (TRACK_ALIAS[m[1]] || selfFile) : selfFile;
    const map = rowId.get(tf);
    if (!map) continue;
    for (const item of m[2].split(',')) {
      const rm = item.trim().match(/^(\d+)\s*-\s*(\d+)$/);
      const ns = rm
        ? Array.from({ length: Number(rm[2]) - Number(rm[1]) + 1 }, (_, i) => Number(rm[1]) + i)
        : [Number(item.trim())];
      for (const n of ns) { const id = map.get(n); if (id) ids.add(id); }
    }
  }
  return [...ids];
}

async function loadPlan() {
  const roots = await discoverRoots();
  const kanban = await loadKanban();
  const live = new Map(kanban.cards.map(c => [c.id, c]));

  // Prefer ROOT's copy of each roadmap file; fall back to any worktree that has it.
  const byFile = new Map();
  const tracks = [];
  for (const f of TRACK_ORDER) {
    let rows = null, source = '';
    for (const [root, label] of roots) {
      const r = await parseRoadmapFull(path.join(root, 'docs', 'roadmap', f));
      if (r.length && !rows) { rows = r; source = label || 'main'; }
    }
    if (rows && rows.length) {
      byFile.set(f, rows);
      tracks.push({ name: f.replace(/\.md$/, ''), file: f, source, changes: rows });
    }
  }

  const rowId = new Map();
  for (const [f, rows] of byFile) rowId.set(f, new Map(rows.map(r => [r.n, r.id])));

  const liveStatus = (id, roadmapStatus) => {
    const c = live.get(id);
    if (c) {
      if (c.archived) return 'done';
      if (c.column === 'blocked') return 'blocked';
      if (c.column === 'in-progress') return 'active';
      if (c.column === 'ready') return 'ready';
    }
    const s = (roadmapStatus || '').toLowerCase();
    if (s === 'done') return 'done';
    if (s.startsWith('in-progress')) return 'active';
    return 'planned';
  };

  const edges = [];
  const layer = new Map();
  const computing = new Set();
  const layerOf = (id, trackOf) => {
    if (layer.has(id)) return layer.get(id);
    if (computing.has(id)) return 0; // cycle guard
    computing.add(id);
    let l = 0;
    for (const dep of (trackOf.get(id)?.deps || [])) {
      if (trackOf.has(dep)) l = Math.max(l, layerOf(dep, trackOf) + 1);
    }
    computing.delete(id);
    layer.set(id, l);
    return l;
  };

  const trackOf = new Map();
  for (const t of tracks) {
    for (const c of t.changes) {
      const deps = resolveDeps(c.depends, t.file, rowId);
      const rec = {
        n: c.n, id: c.id, title: c.title, capabilities: c.capabilities,
        dependsRaw: c.depends, demo: c.demo, deps,
        status: liveStatus(c.id, c.status), track: t.name, layer: 0,
      };
      trackOf.set(c.id, rec);
    }
  }
  for (const rec of trackOf.values()) {
    edges.push(...rec.deps.filter(d => trackOf.has(d)).map(d => [d, rec.id]));
  }
  for (const rec of trackOf.values()) rec.layer = layerOf(rec.id, trackOf);
  for (const t of tracks) {
    t.changes = t.changes.map(c => {
      const rec = trackOf.get(c.id);
      return { ...c, dependsRaw: c.depends, status: rec.status, deps: rec.deps, layer: rec.layer };
    });
  }

  const all = [...trackOf.values()];
  const focus = {
    active: all.filter(c => c.status === 'active' || c.status === 'ready').map(c => ({ id: c.id, track: c.track })),
    blocked: all.filter(c => c.status === 'blocked').map(c => ({ id: c.id, track: c.track })),
    ready: all.filter(c => c.status === 'planned' && c.deps.every(d => !trackOf.has(d) || trackOf.get(d).status === 'done'))
      .map(c => ({ id: c.id, track: c.track })),
  };

  return { tracks, edges, focus, generatedAt: new Date().toISOString() };
}

// ---------------------------------------------------------------- page

const PAGE = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Galaxy factory board</title>
<style>
  :root {
    --bg: #1a1d21; --panel: #222529; --panel2: #2a2e33; --text: #d1d2d3;
    --muted: #838688; --accent: #3aa3e3; --border: #383b3f;
    --red: #e05c5c; --amber: #e0a45c; --green: #5cb87a; --blue: #5c9de0; --purple: #a58ce0;
  }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f7f7f5; --panel:#ffffff; --panel2:#efefec; --text:#1d1c1d; --muted:#616061;
      --border:#dddcda; }
  }
  * { box-sizing: border-box; }
  body { margin:0; font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
    background:var(--bg); color:var(--text); height:100vh; display:flex; flex-direction:column; }
  header { padding:10px 16px; background:var(--panel); border-bottom:1px solid var(--border);
    display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
  header h1 { font-size:15px; margin:0; }
  header .live { font-size:11px; color:var(--muted); }
  header .dot { display:inline-block; width:8px; height:8px; border-radius:50%;
    background:var(--green); margin-right:4px; animation:pulse 2s infinite; }
  @keyframes pulse { 50% { opacity:.4; } }
  .tabs { display:flex; gap:4px; margin-left:8px; }
  .tabs button { background:none; border:1px solid var(--border); color:var(--muted);
    border-radius:6px; padding:4px 14px; font-size:12px; font-weight:600; cursor:pointer; }
  .tabs button.on { color:var(--text); border-color:var(--accent); background:var(--panel2); }
  header select { background:var(--panel2); color:var(--text); border:1px solid var(--border);
    border-radius:6px; padding:4px 8px; font-size:12px; }
  main { flex:1; display:flex; min-height:0; }
  main.hidden { display:none; }

  /* ---- threads view ---- */
  #sidebar { width:320px; min-width:240px; border-right:1px solid var(--border);
    overflow-y:auto; background:var(--panel); }
  #sidebar h2 { font-size:11px; text-transform:uppercase; letter-spacing:.06em;
    color:var(--muted); margin:12px 14px 6px; }
  .thread { padding:8px 14px; cursor:pointer; border-left:3px solid transparent; }
  .thread:hover { background:var(--panel2); }
  .thread.sel { background:var(--panel2); border-left-color:var(--accent); }
  .thread .subj { font-weight:600; font-size:13px; }
  .thread .meta { font-size:11px; color:var(--muted); margin-top:2px; }
  .thread .open-dot { color:var(--red); font-weight:700; }
  #main { flex:1; display:flex; flex-direction:column; min-width:0; }
  #threadview { flex:1; overflow-y:auto; padding:16px 20px; }
  .msg { margin-bottom:14px; }
  .msg .head { display:flex; align-items:baseline; gap:8px; flex-wrap:wrap; }
  .msg .kind { font-size:11px; padding:1px 7px; border-radius:9px; color:#fff; }
  .k-message{background:var(--muted)} .k-question{background:var(--blue)}
  .k-challenge{background:var(--amber)} .k-red-flag{background:var(--red)}
  .k-answer{background:var(--green)} .k-decision{background:var(--purple)}
  .k-status{background:var(--accent)}
  .msg .author { font-weight:700; }
  .msg .ts { font-size:11px; color:var(--muted); }
  .msg .subj { font-weight:700; margin-top:3px; }
  .msg .body { white-space:pre-wrap; margin-top:3px; }
  .msg .refs { font-size:11px; color:var(--muted); margin-top:3px; }
  .msg .resolved { font-size:11px; color:var(--green); }
  .wt { font-size:10px; color:var(--muted); border:1px solid var(--border);
    border-radius:8px; padding:0 6px; white-space:nowrap; }
  #composer { border-top:1px solid var(--border); background:var(--panel); padding:10px 16px; }
  #composer .row { display:flex; gap:8px; margin-bottom:8px; }
  #composer input, #composer select, #composer textarea {
    background:var(--panel2); color:var(--text); border:1px solid var(--border);
    border-radius:6px; padding:6px 9px; font:inherit; }
  #composer textarea { width:100%; resize:vertical; min-height:52px; }
  #composer button { background:var(--accent); color:#fff; border:0; border-radius:6px;
    padding:6px 16px; font-weight:600; cursor:pointer; }
  #composer button:disabled { opacity:.5; cursor:default; }
  #composer .hint { font-size:11px; color:var(--muted); margin-top:4px; }
  #empty { color:var(--muted); padding:40px; text-align:center; }
  .filterbar { padding:8px 14px; border-bottom:1px solid var(--border); display:flex; gap:6px; flex-wrap:wrap; }
  .filterbar button { background:none; border:1px solid var(--border); color:var(--muted);
    border-radius:12px; padding:2px 10px; font-size:11px; cursor:pointer; }
  .filterbar button.on { color:var(--text); border-color:var(--accent); }
  .wtbar { padding:6px 14px; border-bottom:1px solid var(--border); }
  .wtbar select { width:100%; background:var(--panel2); color:var(--text);
    border:1px solid var(--border); border-radius:6px; padding:4px 8px; font-size:12px; }

  /* ---- kanban view ---- */
  #kanban { flex:1; display:flex; gap:10px; padding:12px; overflow-x:auto; min-height:0; }
  #kanban.hidden { display:none; }
  .col { min-width:250px; max-width:330px; flex:1; background:var(--panel); border:1px solid var(--border);
    border-radius:8px; display:flex; flex-direction:column; min-height:0; }
  .col h2 { font-size:12px; text-transform:uppercase; letter-spacing:.05em; color:var(--muted);
    margin:0; padding:10px 12px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; }
  .col .count { background:var(--panel2); border-radius:9px; padding:0 8px; font-size:11px; }
  .cards { overflow-y:auto; padding:8px; display:flex; flex-direction:column; gap:8px; }
  .card { background:var(--panel2); border:1px solid var(--border); border-left:4px solid var(--muted);
    border-radius:6px; padding:8px 10px; cursor:pointer; }
  .card .cid { font-weight:700; font-size:13px; }
  .card .title { font-size:11px; color:var(--muted); margin:2px 0 6px; display:-webkit-box;
    -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
  .card .meta { font-size:11px; display:flex; flex-wrap:wrap; gap:4px 8px; align-items:center; }
  .badge { font-size:10px; padding:1px 7px; border-radius:9px; color:#fff; white-space:nowrap; }
  .b-pass{background:var(--green)} .b-blocked{background:var(--red)} .b-changes{background:var(--amber)}
  .b-fail{background:var(--red)} .b-other{background:var(--muted)} .b-derived{background:var(--blue,#3b82f6)}
  .agent { color:var(--blue); font-weight:600; }
  .card .factory { font-size:10px; color:var(--purple); margin-top:4px; }
  .card.done { opacity:.75; }
  .col[data-col=done] .card { border-left-color:var(--green); }
  .col[data-col=ready] .card { border-left-color:var(--blue); }
  .col[data-col=in-progress] .card { border-left-color:var(--accent); }
  .col[data-col=blocked] .card { border-left-color:var(--red); }
  .col[data-col=queued] .card { border-left-color:var(--muted); }
  .card .history { display:none; margin-top:8px; border-top:1px solid var(--border); padding-top:6px; }
  .card.expanded .history { display:block; }
  .hist { font-size:11px; display:flex; gap:6px; padding:2px 0; align-items:baseline; flex-wrap:wrap; }
  .hist .hstage { color:var(--text); font-weight:600; }
  .hist .hagent { color:var(--blue); }
  .hist .hts { color:var(--muted); }

  /* ---- plan view ---- */
  #planview { flex:1; overflow-y:auto; padding:14px 18px; min-height:0; }
  #planview.hidden { display:none; }
  .plan-focus { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:6px; }
  .pf-card { background:var(--panel); border:1px solid var(--border); border-radius:8px;
    padding:10px 12px; min-width:230px; flex:1; }
  .pf-card h3 { margin:0 0 6px; font-size:11px; text-transform:uppercase; letter-spacing:.05em; color:var(--muted); }
  .pf-item { font-size:12px; padding:3px 0; border-bottom:1px dashed var(--border); }
  .pf-item:last-child { border-bottom:0; }
  .pf-item .wt { margin-left:6px; }
  .section-title { font-size:12px; text-transform:uppercase; letter-spacing:.05em; color:var(--muted); margin:18px 0 8px; }
  .lane { display:flex; gap:10px; margin-bottom:10px; }
  .lane-label { width:170px; min-width:170px; font-size:12px; font-weight:600; color:var(--text); padding-top:8px; }
  .lane-label .sub { font-weight:400; font-size:10px; color:var(--muted); }
  .lane-track { display:flex; gap:6px; overflow-x:auto; padding-bottom:6px; flex:1; }
  .blk { min-width:150px; max-width:170px; background:var(--panel2); border:1px solid var(--border);
    border-left:4px solid var(--muted); border-radius:6px; padding:6px 8px; font-size:11px; }
  .blk .bid { font-weight:700; font-size:11px; word-break:break-all; }
  .blk.done { border-left-color:var(--green); opacity:.8; }
  .blk.active { border-left-color:var(--accent); }
  .blk.blocked { border-left-color:var(--red); }
  .blk.ready { border-left-color:var(--amber); }
  .legend { display:flex; gap:14px; font-size:11px; color:var(--muted); margin:6px 0 10px; flex-wrap:wrap; align-items:center; }
  .legend i { width:10px; height:10px; border-radius:3px; display:inline-block; margin-right:4px; vertical-align:-1px; }
  .graphwrap { overflow:auto; background:var(--panel); border:1px solid var(--border); border-radius:8px; padding:8px; }
  .node rect { fill:var(--panel2); stroke:var(--border); }
  .node.done rect { stroke:var(--green); }
  .node.active rect { stroke:var(--accent); stroke-width:2; }
  .node.blocked rect { stroke:var(--red); }
  .node.ready rect { stroke:var(--amber); }
  .node text { fill:var(--text); font-size:10px; }
  .node .nsub { fill:var(--muted); }
  .edge { fill:none; stroke:var(--border); stroke-width:1.2; }
  .edge.hl { stroke:var(--accent); stroke-width:2; }
  .node.hl rect { stroke:var(--accent); stroke-width:2.5; }
</style>
</head>
<body>
<header>
  <h1>Galaxy factory board</h1>
  <div class="tabs">
    <button id="tab-threads" class="on" onclick="setView('threads')">Threads</button>
    <button id="tab-kanban" onclick="setView('kanban')">Kanban</button>
    <button id="tab-plan" onclick="setView('plan')">Plan</button>
  </div>
  <span class="live"><span class="dot"></span>live · all worktrees · <span id="count"></span></span>
  <select id="agentfilter" onchange="render()" style="display:none"><option value="all">all agents</option></select>
</header>

<main id="view-threads">
  <div id="sidebar">
    <div class="filterbar" id="filters"></div>
    <div class="wtbar"><select id="wtfilter" onchange="setWt(this.value)"><option value="all">all worktrees</option></select></div>
    <h2>Threads</h2>
    <div id="threads"></div>
  </div>
  <div id="main">
    <div id="threadview"><div id="empty">Select a thread, or post a new one below.</div></div>
    <div id="composer">
      <div class="row">
        <input id="author" placeholder="your name / agent" value="human" size="14">
        <select id="kind">
          <option value="message">message</option>
          <option value="question">question</option>
          <option value="challenge">challenge</option>
          <option value="red-flag">red-flag</option>
          <option value="answer">answer</option>
          <option value="decision">decision</option>
          <option value="status">status</option>
        </select>
        <input id="subject" placeholder="subject (new threads only)" style="flex:1">
        <button id="send">Send</button>
      </div>
      <textarea id="body" placeholder="Write a message… (Ctrl+Enter to send)"></textarea>
      <div class="hint" id="composer-hint"></div>
    </div>
  </div>
</main>

<div id="kanban" class="hidden"></div>
<div id="planview" class="hidden"></div>

<script>
const KINDS = ['message','question','challenge','red-flag','answer','decision','status'];
const KCOLS = [['done','Done / archived'],['ready','Ready to archive'],['in-progress','In progress'],['blocked','Blocked'],['queued','Queued (planned)']];
let messages = [], roots = [], selected = null, filter = 'all', wtFilter = 'all';
let cards = [], view = 'threads', expanded = new Set();
let plan = null, planTrack = 'all', planSel = null;

const $ = (id) => document.getElementById(id);

async function load() {
  try {
    const [br, kr, pr] = await Promise.all([fetch('/api/board'), fetch('/api/kanban'), view === 'plan' ? fetch('/api/plan') : Promise.resolve(null)]);
    const bdata = await br.json();
    const kdata = await kr.json();
    let changed = JSON.stringify(bdata) !== JSON.stringify({ messages, roots }) ||
                  JSON.stringify(kdata.cards) !== JSON.stringify(cards);
    messages = bdata.messages || [];
    roots = bdata.roots || [];
    cards = kdata.cards || [];
    if (pr) {
      const pdata = await pr.json();
      if (JSON.stringify(pdata) !== JSON.stringify(plan)) changed = true;
      plan = pdata;
    }
    if (changed) render();
  } catch (e) { /* server restarting */ }
}

function setView(v) {
  view = v;
  $('tab-threads').classList.toggle('on', v === 'threads');
  $('tab-kanban').classList.toggle('on', v === 'kanban');
  $('tab-plan').classList.toggle('on', v === 'plan');
  $('view-threads').classList.toggle('hidden', v !== 'threads');
  $('kanban').classList.toggle('hidden', v !== 'kanban');
  $('planview').classList.toggle('hidden', v !== 'plan');
  $('agentfilter').style.display = v === 'kanban' ? '' : 'none';
  if (v === 'plan' && !plan) load();
  render();
}

function esc(s) { return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function ago(ts) {
  if (!ts) return '';
  const s = (Date.now() - new Date(ts).getTime()) / 1000;
  if (s < 60) return Math.max(1, Math.round(s)) + 's ago';
  if (s < 3600) return Math.round(s/60) + 'm ago';
  if (s < 86400) return Math.round(s/3600) + 'h ago';
  return Math.round(s/86400) + 'd ago';
}

// ---- threads view ----
function threads() {
  const rootMsgs = messages.filter(m => !m.thread);
  return rootMsgs.map(r => {
    const replies = messages.filter(m => m.thread === r.id);
    const open = [r, ...replies].some(m => !m.resolved &&
      ['question','challenge','red-flag'].includes(m.kind));
    return { root: r, replies, open };
  }).filter(t => {
    if (wtFilter !== 'all' && t.root.wt !== wtFilter) return false;
    return filter === 'all' || (filter === 'open' ? t.open : t.root.kind === filter);
  }).sort((a,b) => (b.root.ts > a.root.ts ? 1 : -1));
}

function renderThreads() {
  const ts = threads();
  $('threads').innerHTML = ts.map(t => \`
    <div class="thread \${selected === t.root.id ? 'sel' : ''}" onclick="selectThread('\${t.root.id}')">
      <div class="subj">\${t.open ? '<span class="open-dot">●</span> ' : ''}\${esc(t.root.subject || '(no subject)')}</div>
      <div class="meta">\${t.root.kind} · \${esc(t.root.author)} · \${t.replies.length} replies · \${ago(t.root.ts)} · <span class="wt">\${esc(t.root.wt)}</span></div>
    </div>\`).join('') || '<div style="padding:12px 14px;color:var(--muted)">No threads yet.</div>';

  const fb = $('filters');
  fb.innerHTML = ['all','open',...KINDS].map(k =>
    \`<button class="\${filter===k?'on':''}" onclick="setFilter('\${k}')">\${k}</button>\`).join('');

  const wf = $('wtfilter');
  wf.innerHTML = '<option value="all">all worktrees</option>' +
    roots.map(r => \`<option value="\${esc(r.label)}">\${esc(r.label)}</option>\`).join('');
  wf.value = [...wf.options].some(o => o.value === wtFilter) ? wtFilter : 'all';

  if (selected) {
    const t = ts.find(x => x.root.id === selected);
    const list = t ? [t.root, ...t.replies] : messages.filter(m => m.id === selected);
    $('threadview').innerHTML = list.map(m => \`
      <div class="msg">
        <div class="head">
          <span class="kind k-\${m.kind}">\${m.kind}</span>
          <span class="author">\${esc(m.author)}</span>
          <span class="ts">\${new Date(m.ts).toLocaleString()}</span>
          <span class="wt" title="\${esc(m.wtPath || '')}">\${esc(m.wt || '')}</span>
          \${m.resolved ? '<span class="resolved">✔ resolved' + (m.resolvedBy ? ' by ' + esc(m.resolvedBy) : '') + '</span>' : ''}
        </div>
        \${m.subject ? \`<div class="subj">\${esc(m.subject)}</div>\` : ''}
        <div class="body">\${esc(m.body)}</div>
        \${m.refs && m.refs.length ? \`<div class="refs">refs: \${m.refs.map(esc).join(', ')}</div>\` : ''}
      </div>\`).join('');
    $('threadview').scrollTop = $('threadview').scrollHeight;
    const root = t ? t.root : list[0];
    $('composer-hint').textContent = root
      ? 'Replying into worktree: ' + (root.wt || '?')
      : 'New posts go to the worktree the UI runs from.';
  } else {
    $('composer-hint').textContent = 'New posts go to the worktree the UI runs from.';
  }
}

function selectThread(id) { selected = id; render(); }
function setFilter(k) { filter = k; render(); }
function setWt(v) { wtFilter = v; render(); }

async function send() {
  const author = $('author').value.trim() || 'anonymous';
  const kind = $('kind').value;
  const subject = $('subject').value.trim();
  const body = $('body').value.trim();
  if (!body) return;
  $('send').disabled = true;
  try {
    if (selected) {
      const t = threads().find(x => x.root.id === selected);
      await fetch('/api/reply', { method:'POST', headers:{'content-type':'application/json'},
        body: JSON.stringify({ thread: selected, author, kind, body, wtPath: t ? t.root.wtPath : undefined }) });
    } else {
      await fetch('/api/post', { method:'POST', headers:{'content-type':'application/json'},
        body: JSON.stringify({ author, kind, subject: subject || '(no subject)', body }) });
      $('subject').value = '';
    }
    $('body').value = '';
    await load();
  } finally { $('send').disabled = false; }
}
$('send').onclick = send;
$('body').addEventListener('keydown', e => { if ((e.ctrlKey||e.metaKey) && e.key === 'Enter') send(); });

// ---- kanban view ----
function badgeClass(s) {
  s = (s||'').toUpperCase();
  if (s === 'ARCHIVED') return 'b-pass';
  if (s.startsWith('PASS')) return 'b-pass';
  if (s.startsWith('BLOCKED')) return 'b-blocked';
  if (s.startsWith('CHANGES_REQUESTED')) return 'b-changes';
  if (s.startsWith('FAIL')) return 'b-fail';
  if (s === 'DERIVED') return 'b-derived';
  return 'b-other';
}

function renderKanban() {
  const agentFilter = $('agentfilter').value || 'all';
  const agents = [...new Set(cards.flatMap(c => [c.agent, c.factoryLast ? 'factory' : null].filter(Boolean)))].sort();
  const sel = $('agentfilter');
  const prev = sel.value;
  sel.innerHTML = '<option value="all">all agents</option>' + agents.map(a => \`<option value="\${esc(a)}">\${esc(a)}</option>\`).join('');
  sel.value = [...sel.options].some(o => o.value === prev) ? prev : 'all';

  $('kanban').innerHTML = KCOLS.map(([key, label]) => {
    let list = cards.filter(c => c.column === key);
    if (agentFilter !== 'all') {
      list = list.filter(c => c.agent === agentFilter || (agentFilter === 'factory' && c.factoryLast));
    }
    if (key === 'done') list = list.slice(0, 40);
    return \`
    <div class="col" data-col="\${key}">
      <h2>\${label} <span class="count">\${list.length}</span></h2>
      <div class="cards">\${list.map(c => \`
        <div class="card \${c.column} \${expanded.has(c.id)?'expanded':''}" onclick="toggleCard('\${c.id}')">
          <div class="cid">\${esc(c.id)}</div>
          \${c.title ? \`<div class="title">\${esc(c.title)}</div>\` : ''}
          <div class="meta">
            \${c.stage ? \`<span>\${esc(c.stage)}</span>\` : '<span class="wt">not started</span>'}
            \${c.status ? \`<span class="badge \${badgeClass(c.status)}">\${esc(c.status)}</span>\` : ''}
            \${c.agent ? \`<span class="agent">\${esc(c.agent)}</span>\` : ''}
            \${c.ts ? \`<span>\${ago(c.ts)}</span>\` : ''}
            \${c.wt ? \`<span class="wt">\${esc(c.wt)}</span>\` : ''}
          </div>
          \${c.factoryLast ? \`<div class="factory">factory · \${esc((c.factoryLast.subject||'').slice(0,90))} · \${ago(c.factoryLast.ts)}</div>\` : ''}
          \${c.dispatchNote ? \`<div class="factory">↻ superseded block · \${esc(c.dispatchNote.slice(0,90))} · \${ago(c.dispatchTs)}</div>\` : ''}
          <div class="history">\${(c.entries||[]).map(e => \`
            <div class="hist">
              <span class="hstage">\${esc(e.stage)}</span>
              <span class="badge \${badgeClass(e.status)}">\${esc(e.status)}</span>
              <span class="hagent">\${esc(e.agent)}</span>
              <span class="hts">\${ago(e.ts)} · \${new Date(e.ts).toLocaleString()}</span>
            </div>\`).join('') || '<div class="hist">no stage entries yet</div>'}</div>
        </div>\`).join('')}</div>
    </div>\`;
  }).join('');
}

function toggleCard(id) {
  if (expanded.has(id)) expanded.delete(id); else expanded.add(id);
  renderKanban();
}

// ---- plan view ----
const PLAN_STATUS = { done: 'done', active: 'active', blocked: 'blocked', ready: 'ready', planned: 'planned' };

function planFocusCard(title, items) {
  return \`<div class="pf-card"><h3>\${esc(title)} <span class="count">\${items.length}</span></h3>\${
    items.length ? items.map(c => \`<div class="pf-item">\${esc(c.id)}<span class="wt">\${esc(c.track)}</span></div>\`).join('')
    : '<div class="pf-item" style="color:var(--muted)">none</div>'}</div>\`;
}

function renderPlan() {
  if (!plan) { $('planview').innerHTML = '<div id="empty">Loading plan…</div>'; return; }
  const allChanges = plan.tracks.flatMap(t => t.changes);
  const done = allChanges.filter(c => c.status === 'done').length;
  const tracksSel = ['all', ...plan.tracks.map(t => t.name)];
  $('planview').innerHTML = \`
    <div class="plan-focus">
      \${planFocusCard('In progress now', plan.focus.active)}
      \${planFocusCard('Blocked', plan.focus.blocked)}
      \${planFocusCard('Ready to start (deps done)', plan.focus.ready)}
      <div class="pf-card"><h3>Progress</h3>
        <div class="pf-item"><b>\${done} / \${allChanges.length}</b> changes done across \${plan.tracks.length} roadmaps</div>
        <div class="pf-item" style="color:var(--muted);font-size:11px">Sources: docs/roadmap/*.md + live factory state (all worktrees). Hover a block or node for details; click a node to highlight its dependency chain.</div>
      </div>
    </div>
    <div class="section-title">Roadmap tracks (in order)</div>
    \${plan.tracks.map(t => {
      const d = t.changes.filter(c => c.status === 'done').length;
      return \`<div class="lane">
        <div class="lane-label">\${esc(t.name.replace(/-/g,' '))}<div class="sub">\${d}/\${t.changes.length} done · \${esc(t.source || '')}</div></div>
        <div class="lane-track">\${t.changes.map(c => \`
          <div class="blk \${PLAN_STATUS[c.status] || 'planned'}" title="\${esc(c.title)}\n\nDepends on: \${esc(c.dependsRaw || '—')}\nCapabilities: \${esc(c.capabilities || '—')}\nStatus: \${esc(c.status)}">
            <div class="bid">\${esc(c.id)}</div>
          </div>\`).join('')}</div>
      </div>\`;
    }).join('')}
    <div class="section-title">Dependency graph
      <select id="plantrack" onchange="planTrack=this.value;renderPlan()" style="margin-left:10px;background:var(--panel2);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:2px 8px;font-size:11px">
        \${tracksSel.map(t => \`<option value="\${esc(t)}" \${t===planTrack?'selected':''}>\${t === 'all' ? 'all tracks' : esc(t)}</option>\`).join('')}
      </select>
    </div>
    <div class="legend">
      <span><i style="background:var(--green)"></i>done</span>
      <span><i style="background:var(--accent)"></i>active</span>
      <span><i style="background:var(--amber)"></i>ready</span>
      <span><i style="background:var(--red)"></i>blocked</span>
      <span><i style="background:var(--muted)"></i>planned</span>
      <span style="margin-left:8px">\${planSel ? '<button onclick="planSel=null;renderPlan()" style="font-size:11px;cursor:pointer">clear highlight</button>' : ''}</span>
    </div>
    <div class="graphwrap" id="graphwrap"></div>\`;
  renderPlanGraph();
}

function renderPlanGraph() {
  if (!plan) return;
  const nodes = [];
  for (const t of plan.tracks) {
    if (planTrack !== 'all' && t.name !== planTrack) continue;
    for (const c of t.changes) nodes.push({ ...c, trackName: t.name });
  }
  const byId = new Map(nodes.map(n => [n.id, n]));
  const edges = plan.edges.filter(([a, b]) => byId.has(a) && byId.has(b));
  if (!nodes.length) { $('graphwrap').innerHTML = '<div style="color:var(--muted);padding:20px">No changes in this track.</div>'; return; }
  const maxLayer = Math.max(...nodes.map(n => n.layer), 0);
  const cols = Array.from({ length: maxLayer + 1 }, () => []);
  for (const n of nodes) cols[n.layer].push(n);
  const NW = 190, NH = 44, GX = 250, GY = 58, PAD = 16;
  const height = PAD * 2 + Math.max(...cols.map(c => c.length)) * GY;
  const width = PAD * 2 + (maxLayer + 1) * GX;
  const pos = new Map();
  cols.forEach((col, li) => col.forEach((n, i) => pos.set(n.id, { x: PAD + li * GX, y: PAD + i * GY })));
  const related = planSel ? new Set([planSel]) : null;
  if (related) {
    for (const [a, b] of edges) {
      if (b === planSel) related.add(a);
      if (a === planSel) related.add(b);
    }
    // full chain: walk up transitively
    let grew = true;
    while (grew) {
      grew = false;
      for (const [a, b] of edges) {
        if (related.has(b) && !related.has(a)) { related.add(a); grew = true; }
      }
    }
  }
  const edgeSvg = edges.map(([a, b]) => {
    const pa = pos.get(a), pb = pos.get(b);
    if (!pa || !pb) return '';
    const x1 = pa.x + NW, y1 = pa.y + NH / 2, x2 = pb.x, y2 = pb.y + NH / 2;
    const mx = (x1 + x2) / 2;
    const hl = related && related.has(a) && related.has(b);
    return \`<path class="edge\${hl ? ' hl' : ''}" d="M\${x1},\${y1} C\${mx},\${y1} \${mx},\${y2} \${x2},\${y2}"/>\`;
  }).join('');
  const nodeSvg = nodes.map(n => {
    const p = pos.get(n.id);
    const hl = related && related.has(n.id);
    const sel = planSel === n.id;
    const label = n.id.length > 26 ? n.id.slice(0, 25) + '…' : n.id;
    return \`<g class="node \${PLAN_STATUS[n.status] || 'planned'}\${hl ? ' hl' : ''}" style="cursor:pointer" onclick="planSel=planSel==='\${esc(n.id)}'?null:'\${esc(n.id)}';renderPlan()" >
      <rect x="\${p.x}" y="\${p.y}" width="\${NW}" height="\${NH}" rx="7" \${sel ? 'stroke-width="3"' : ''}/>
      <text x="\${p.x + 10}" y="\${p.y + 18}">\${esc(label)}</text>
      <text class="nsub" x="\${p.x + 10}" y="\${p.y + 34}">\${esc(n.status)} · deps \${n.deps.length}</text>
      <title>\${esc(n.title)}\n\nTrack: \${esc(n.trackName)} (#\${n.n})\nDepends on: \${esc(n.dependsRaw || '—')}\nCapabilities: \${esc(n.capabilities || '—')}\n\nDemo: \${esc((n.demo || '').slice(0, 220))}</title>
    </g>\`;
  }).join('');
  $('graphwrap').innerHTML = \`<svg width="\${width}" height="\${height}" style="min-width:\${width}px" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">\${edgeSvg}\${nodeSvg}</svg>\`;
}

function render() {
  $('count').textContent = view === 'kanban'
    ? cards.length + ' changes · ' + roots.length + ' worktrees'
    : view === 'plan'
      ? (plan ? plan.tracks.flatMap(t => t.changes).length + ' planned changes' : 'loading plan…') + ' · ' + roots.length + ' worktrees'
      : messages.length + ' messages · ' + roots.length + ' worktrees';
  if (view === 'kanban') renderKanban();
  else if (view === 'plan') renderPlan();
  else renderThreads();
}

load();
setInterval(load, 4000);
</script>
</body>
</html>`;

// ---------------------------------------------------------------- server

async function readBodyJson(req) {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  return JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
}

const server = createServer(async (req, res) => {
  try {
    if (req.method === 'GET' && req.url === '/') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(PAGE);
      return;
    }
    if (req.method === 'GET' && req.url === '/api/board') {
      const board = await loadBoard();
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(board));
      return;
    }
    if (req.method === 'GET' && req.url === '/api/kanban') {
      const kanban = await loadKanban();
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(kanban));
      return;
    }
    if (req.method === 'GET' && req.url === '/api/plan') {
      const plan = await loadPlan();
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(plan));
      return;
    }
    if (req.method === 'POST' && req.url === '/api/post') {
      const b = await readBodyJson(req);
      const argv = [CLI, 'post', '--author', String(b.author ?? 'human'), '--kind', String(b.kind ?? 'message'),
        '--subject', String(b.subject ?? '(no subject)'), '--body', String(b.body ?? '')];
      const { stdout } = await execFileP('node', argv, { cwd: ROOT });
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.end(stdout);
      return;
    }
    if (req.method === 'POST' && req.url === '/api/reply') {
      const b = await readBodyJson(req);
      // Route the reply to the worktree that owns the thread root; fall back
      // to ROOT. Only accept paths that are real worktrees of this repo.
      let cwd = ROOT;
      if (b.wtPath) {
        const { roots } = await loadBoard();
        if (roots.some(r => r.path === String(b.wtPath))) cwd = String(b.wtPath);
      }
      const argv = [CLI, 'reply', '--id', String(b.thread), '--author', String(b.author ?? 'human'),
        '--kind', String(b.kind ?? 'answer'), '--body', String(b.body ?? '')];
      const { stdout } = await execFileP('node', argv, { cwd });
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.end(stdout);
      return;
    }
    res.writeHead(404); res.end('not found');
  } catch (e) {
    res.writeHead(500, { 'content-type': 'text/plain' });
    res.end(String(e?.message ?? e));
  }
});

server.listen(PORT, () => {
  console.log(`Galaxy factory board UI (threads + kanban, aggregated): http://localhost:${PORT}`);
});