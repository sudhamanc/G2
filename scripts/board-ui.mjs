#!/usr/bin/env node
/**
 * Galaxy factory collaboration board — live UI (aggregated across worktrees).
 *
 * Serves a Slack-style threadable view of the factory board at
 * http://localhost:4711 (override with --port). Polls every few seconds so
 * the board updates live while agents post.
 *
 * The board lives in .opencode/board/messages/ per git branch, so each
 * worktree carries its own copy. This UI aggregates ALL worktrees of the
 * repository into one view: messages are read directly from every worktree's
 * message directory, deduplicated (same id + same content), and tagged with
 * their worktree/branch. Replies written from the UI are routed to the
 * worktree that owns the thread's root message; new posts go to the worktree
 * the UI runs from.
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

// ---------------------------------------------------------------- aggregation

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
  for (const [p, label] of roots) {
    if (!label) roots.set(p, path.basename(p));
  }
  return roots;
}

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
    display:flex; align-items:center; gap:10px; }
  header h1 { font-size:15px; margin:0; }
  header .live { font-size:11px; color:var(--muted); }
  header .dot { display:inline-block; width:8px; height:8px; border-radius:50%;
    background:var(--green); margin-right:4px; animation:pulse 2s infinite; }
  @keyframes pulse { 50% { opacity:.4; } }
  main { flex:1; display:flex; min-height:0; }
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
</style>
</head>
<body>
<header>
  <h1>Galaxy factory board</h1>
  <span class="live"><span class="dot"></span>live · all worktrees · polls every 4s · <span id="count"></span></span>
</header>
<main>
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
<script>
const KINDS = ['message','question','challenge','red-flag','answer','decision','status'];
let messages = [], roots = [], selected = null, filter = 'all', wtFilter = 'all';

const $ = (id) => document.getElementById(id);

async function load() {
  try {
    const r = await fetch('/api/board');
    const data = await r.json();
    const changed = JSON.stringify(data) !== JSON.stringify({ messages, roots });
    messages = data.messages || [];
    roots = data.roots || [];
    if (changed) render();
  } catch (e) { /* server restarting */ }
}

function threads() {
  const rootsM = messages.filter(m => !m.thread);
  return rootsM.map(r => {
    const replies = messages.filter(m => m.thread === r.id);
    const open = [r, ...replies].some(m => !m.resolved &&
      ['question','challenge','red-flag'].includes(m.kind));
    return { root: r, replies, open };
  }).filter(t => {
    if (wtFilter !== 'all' && t.root.wt !== wtFilter) return false;
    return filter === 'all' || (filter === 'open' ? t.open : t.root.kind === filter);
  }).sort((a,b) => (b.root.ts > a.root.ts ? 1 : -1));
}

function render() {
  const ts = threads();
  $('count').textContent = messages.length + ' messages · ' + roots.length + ' worktrees';
  $('threads').innerHTML = ts.map(t => \`
    <div class="thread \${selected === t.root.id ? 'sel' : ''}" onclick="selectThread('\${t.root.id}')">
      <div class="subj">\${t.open ? '<span class="open-dot">●</span> ' : ''}\${esc(t.root.subject || '(no subject)')}</div>
      <div class="meta">\${t.root.kind} · \${esc(t.root.author)} · \${t.replies.length} replies · \${ago(t.root.ts)} · <span class="wt">\${esc(t.root.wt)}</span></div>
    </div>\`).join('') || '<div style="padding:12px 14px;color:var(--muted)">No threads yet.</div>';

  const fb = $('filters');
  fb.innerHTML = ['all','open',...KINDS].map(k =>
    \`<button class="\${filter===k?'on':''}" onclick="setFilter('\${k}')">\${k}</button>\`).join('');

  const wf = $('wtfilter');
  const cur = wf.value;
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

function esc(s) { return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function ago(ts) {
  const s = (Date.now() - new Date(ts).getTime()) / 1000;
  if (s < 60) return Math.max(1, Math.round(s)) + 's ago';
  if (s < 3600) return Math.round(s/60) + 'm ago';
  if (s < 86400) return Math.round(s/3600) + 'h ago';
  return new Date(ts).toLocaleDateString();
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
  console.log(`Galaxy factory board UI (aggregated): http://localhost:${PORT}`);
});