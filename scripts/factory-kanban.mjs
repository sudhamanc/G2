#!/usr/bin/env node
/**
 * Galaxy factory Kanban — pipeline view across all worktrees.
 *
 * Serves a Kanban of every OpenSpec change at http://localhost:4712
 * (override with --port). Data is aggregated from every git worktree of
 * the repository:
 *
 *   - openspec/changes/<id>/factory/log.md  -> stage history per change
 *     (entries look like "## N. <stage> · <agent> · <STATUS> · <ts>")
 *   - openspec/changes/archive/...          -> delivered changes
 *   - docs/roadmap/*.md                     -> planned changes not yet started
 *   - .opencode/board/messages/*.json       -> last activity per change
 *
 * Columns: Done (archived) · Ready to archive · In progress · Blocked ·
 * Queued (planned, not started). Cards show the current stage, the agent
 * that last acted, the factory's last board action, and the worktree.
 *
 * Usage: node scripts/factory-kanban.mjs [--port 4712]
 */
import { createServer } from 'node:http';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const execFileP = promisify(execFile);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const args = process.argv.slice(2);
const portIdx = args.indexOf('--port');
const PORT = portIdx >= 0 ? Number.parseInt(args[portIdx + 1], 10) : 4712;

// ---------------------------------------------------------------- discovery

async function discoverRoots() {
  const roots = new Map();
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
  } catch { /* not a git repo */ }
  for (const [p, label] of roots) if (!label) roots.set(p, path.basename(p));
  return roots;
}

// ---------------------------------------------------------------- parsers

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

async function parseBoardMessages(dir) {
  try {
    const files = (await fs.readdir(dir)).filter(f => f.endsWith('.json'));
    const out = [];
    for (const f of files) {
      try {
        const m = JSON.parse(await fs.readFile(path.join(dir, f), 'utf8'));
        out.push(m);
      } catch { /* skip */ }
    }
    return out;
  } catch { return []; }
}

// ---------------------------------------------------------------- aggregation

async function buildKanban() {
  const roots = await discoverRoots();
  const changes = new Map(); // id -> card
  const boardByChange = new Map(); // change id -> latest board message

  const ensure = (id) => {
    if (!changes.has(id)) {
      changes.set(id, {
        id, title: '', column: 'queued', stage: '', agent: '', status: '', ts: '',
        wt: '', path: '', archived: false, factoryLast: null,
      });
    }
    return changes.get(id);
  };

  for (const [root, label] of roots) {
    const chDir = path.join(root, 'openspec', 'changes');
    // Active changes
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
        card.path = path.join(root, 'openspec', 'changes', id, 'factory', 'log.md');
        if (last) { card.stage = last.stage; card.agent = last.agent; card.status = last.status; card.ts = last.ts; }
        card.entries = entries.length;
      }
    }
    // Archived changes
    let archived = [];
    try { archived = (await fs.readdir(path.join(chDir, 'archive'))).filter(d => !d.startsWith('.')); } catch { }
    for (const dir of archived) {
      const id = dir.replace(/^\d{4}-\d{2}-\d{2}-/, '');
      const card = ensure(id);
      card.archived = true;
      card.wt = card.wt || label;
      card.path = card.path || path.join(chDir, 'archive', dir, 'factory', 'log.md');
      if (!card.ts) {
        const entries = await parseFactoryLog(path.join(chDir, 'archive', dir, 'factory', 'log.md'));
        const last = entries[entries.length - 1];
        if (last) { card.stage = last.stage; card.agent = last.agent; card.status = last.status; card.ts = last.ts; }
      }
    }
    // Roadmap (planned changes)
    let roadmaps = [];
    try { roadmaps = (await fs.readdir(path.join(root, 'docs', 'roadmap'))).filter(f => f.endsWith('.md')); } catch { }
    for (const rf of roadmaps) {
      for (const r of await parseRoadmap(path.join(root, 'docs', 'roadmap', rf))) {
        const card = ensure(r.id);
        if (!card.title) card.title = r.title;
        if (!card.ts && r.status === 'planned') card.roadmapStatus = r.status;
      }
    }
    // Board messages — attribute to changes by ref/subject mentions
    const msgs = await parseBoardMessages(path.join(root, '.opencode', 'board', 'messages'));
    for (const m of msgs) {
      const hay = `${m.subject || ''} ${m.body || ''} ${(m.refs || []).join(' ')}`;
      for (const id of changes.keys()) {
        if (hay.includes(id)) {
          const cur = boardByChange.get(id);
          if (!cur || m.ts > cur.ts) boardByChange.set(id, m);
        }
      }
    }
  }

  // Column assignment
  for (const card of changes.values()) {
    if (card.archived) { card.column = 'done'; continue; }
    const s = (card.status || '').toUpperCase();
    if (s.startsWith('BLOCKED') || s.startsWith('FAIL')) card.column = 'blocked';
    else if (!card.ts) card.column = 'queued';
    else if (s.startsWith('CHANGES_REQUESTED')) card.column = 'in-progress';
    else if (/^(deploy|docs)/.test(card.stage) && s.startsWith('PASS')) card.column = 'ready';
    else card.column = 'in-progress';
    const fm = boardByChange.get(card.id);
    if (fm && fm.author === 'factory') card.factoryLast = { ts: fm.ts, subject: fm.subject, kind: fm.kind };
  }

  return { cards: [...changes.values()], roots: [...roots.entries()].map(([p, l]) => ({ path: p, label: l })) };
}

// ---------------------------------------------------------------- page

const PAGE = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Galaxy factory Kanban</title>
<style>
  :root {
    --bg:#1a1d21; --panel:#222529; --panel2:#2a2e33; --text:#d1d2d3; --muted:#838688;
    --accent:#3aa3e3; --border:#383b3f; --red:#e05c5c; --amber:#e0a45c; --green:#5cb87a;
    --blue:#5c9de0; --purple:#a58ce0;
  }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f7f7f5; --panel:#fff; --panel2:#efefec; --text:#1d1c1d; --muted:#616061; --border:#dddcda; }
  }
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
    background:var(--bg); color:var(--text); height:100vh; display:flex; flex-direction:column; }
  header { padding:10px 16px; background:var(--panel); border-bottom:1px solid var(--border);
    display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
  header h1 { font-size:15px; margin:0; }
  header .live { font-size:11px; color:var(--muted); }
  header .dot { display:inline-block; width:8px; height:8px; border-radius:50%;
    background:var(--green); margin-right:4px; animation:pulse 2s infinite; }
  @keyframes pulse { 50% { opacity:.4; } }
  header select { background:var(--panel2); color:var(--text); border:1px solid var(--border);
    border-radius:6px; padding:4px 8px; font-size:12px; }
  #board { flex:1; display:flex; gap:10px; padding:12px; overflow-x:auto; min-height:0; }
  .col { min-width:250px; max-width:320px; flex:1; background:var(--panel); border:1px solid var(--border);
    border-radius:8px; display:flex; flex-direction:column; min-height:0; }
  .col h2 { font-size:12px; text-transform:uppercase; letter-spacing:.05em; color:var(--muted);
    margin:0; padding:10px 12px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; }
  .col .count { background:var(--panel2); border-radius:9px; padding:0 8px; font-size:11px; }
  .cards { overflow-y:auto; padding:8px; display:flex; flex-direction:column; gap:8px; }
  .card { background:var(--panel2); border:1px solid var(--border); border-left:4px solid var(--muted);
    border-radius:6px; padding:8px 10px; }
  .card .cid { font-weight:700; font-size:13px; }
  .card .title { font-size:11px; color:var(--muted); margin:2px 0 6px; display:-webkit-box;
    -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
  .card .meta { font-size:11px; display:flex; flex-wrap:wrap; gap:4px 8px; align-items:center; }
  .badge { font-size:10px; padding:1px 7px; border-radius:9px; color:#fff; white-space:nowrap; }
  .b-pass{background:var(--green)} .b-blocked{background:var(--red)} .b-changes{background:var(--amber)}
  .b-fail{background:var(--red)} .b-other{background:var(--muted)}
  .agent { color:var(--blue); font-weight:600; }
  .wt { font-size:10px; color:var(--muted); border:1px solid var(--border); border-radius:8px; padding:0 6px; }
  .card .factory { font-size:10px; color:var(--purple); margin-top:4px; }
  .card.done { opacity:.75; }
  .col[data-col=done] .card { border-left-color:var(--green); }
  .col[data-col=ready] .card { border-left-color:var(--blue); }
  .col[data-col=in-progress] .card { border-left-color:var(--accent); }
  .col[data-col=blocked] .card { border-left-color:var(--red); }
  .col[data-col=queued] .card { border-left-color:var(--muted); }
</style>
</head>
<body>
<header>
  <h1>Galaxy factory Kanban</h1>
  <span class="live"><span class="dot"></span>live · all worktrees · polls every 5s · <span id="count"></span></span>
  <select id="agentfilter" onchange="render()"><option value="all">all agents</option></select>
</header>
<div id="board"></div>
<script>
const COLS = [
  ['done','Done / archived'],
  ['ready','Ready to archive'],
  ['in-progress','In progress'],
  ['blocked','Blocked'],
  ['queued','Queued (planned)'],
];
let cards = [], agentFilter = 'all';
const $ = (id) => document.getElementById(id);

async function load() {
  try {
    const r = await fetch('/api/kanban');
    const data = await r.json();
    const changed = JSON.stringify(data.cards) !== JSON.stringify(cards);
    cards = data.cards || [];
    if (changed) render();
  } catch (e) { /* server restarting */ }
}

function badgeClass(s) {
  s = (s||'').toUpperCase();
  if (s.startsWith('PASS')) return 'b-pass';
  if (s.startsWith('BLOCKED')) return 'b-blocked';
  if (s.startsWith('CHANGES_REQUESTED')) return 'b-changes';
  if (s.startsWith('FAIL')) return 'b-fail';
  return 'b-other';
}
function ago(ts) {
  if (!ts) return '';
  const s = (Date.now() - new Date(ts).getTime()) / 1000;
  if (s < 60) return Math.max(1, Math.round(s)) + 's ago';
  if (s < 3600) return Math.round(s/60) + 'm ago';
  if (s < 86400) return Math.round(s/3600) + 'h ago';
  return Math.round(s/86400) + 'd ago';
}
function esc(s) { return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

function render() {
  const agents = [...new Set(cards.flatMap(c => [c.agent, c.factoryLast ? 'factory' : null].filter(Boolean)))].sort();
  const sel = $('agentfilter');
  sel.innerHTML = '<option value="all">all agents</option>' + agents.map(a => \`<option value="\${esc(a)}">\${esc(a)}</option>\`).join('');
  sel.value = agents.includes(agentFilter) ? agentFilter : 'all';
  agentFilter = sel.value;

  $('count').textContent = cards.length + ' changes';
  $('board').innerHTML = COLS.map(([key, label]) => {
    let list = cards.filter(c => c.column === key);
    if (agentFilter !== 'all') {
      list = list.filter(c => c.agent === agentFilter || (agentFilter === 'factory' && c.factoryLast));
    }
    if (key === 'done') list = list.slice(0, 40);
    return \`
    <div class="col" data-col="\${key}">
      <h2>\${label} <span class="count">\${list.length}</span></h2>
      <div class="cards">\${list.map(c => \`
        <div class="card \${c.column}">
          <div class="cid">\${esc(c.id)}</div>
          \${c.title ? \`<div class="title">\${esc(c.title)}</div>\` : ''}
          <div class="meta">
            \${c.stage ? \`<span>\${esc(c.stage)}</span>\` : '<span class="wt">not started</span>'}
            \${c.status ? \`<span class="badge \${badgeClass(c.status)}">\${esc(c.status)}</span>\` : ''}
            \${c.agent ? \`<span class="agent">\${esc(c.agent)}</span>\` : ''}
            \${c.ts ? \`<span>\${ago(c.ts)}</span>\` : ''}
            \${c.wt ? \`<span class="wt" title="\${esc(c.path || '')}">\${esc(c.wt)}</span>\` : ''}
          </div>
          \${c.factoryLast ? \`<div class="factory">factory · \${esc((c.factoryLast.subject||'').slice(0,90))} · \${ago(c.factoryLast.ts)}</div>\` : ''}
        </div>\`).join('')}</div>
    </div>\`;
  }).join('');
}

load();
setInterval(load, 5000);
</script>
</body>
</html>`;

// ---------------------------------------------------------------- server

const server = createServer(async (req, res) => {
  try {
    if (req.method === 'GET' && (req.url === '/' || req.url === '/index.html')) {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(PAGE);
      return;
    }
    if (req.method === 'GET' && req.url === '/api/kanban') {
      const data = await buildKanban();
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(data));
      return;
    }
    res.writeHead(404); res.end('not found');
  } catch (e) {
    res.writeHead(500, { 'content-type': 'text/plain' });
    res.end(String(e?.message ?? e));
  }
});

server.listen(PORT, () => {
  console.log(`Galaxy factory Kanban: http://localhost:${PORT}`);
});