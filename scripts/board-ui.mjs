#!/usr/bin/env node
/**
 * Galaxy factory collaboration board — live UI.
 *
 * Serves a Slack-style threadable view of .opencode/board/ at
 * http://localhost:4711 (override with --port). Polls every few seconds so
 * the board updates live while agents post. Replies written from the UI are
 * appended through the same message store the agents' CLI uses.
 *
 * Usage: node scripts/board-ui.mjs [--port 4711]
 */
import { createServer } from 'node:http';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const execFileP = promisify(execFile);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const CLI = path.join(ROOT, 'scripts', 'factory-board.mjs');

const args = process.argv.slice(2);
const portIdx = args.indexOf('--port');
const PORT = portIdx >= 0 ? Number.parseInt(args[portIdx + 1], 10) : 4711;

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
    --open:#e05c5c; --acked:#e0a45c; --fixed:#e0c95c; --verified:#5cb87a; --closed:#5c9de0;
  }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f7f7f5; --panel:#ffffff; --panel2:#efefec; --text:#1d1c1d; --muted:#616061; --border:#dddcda; }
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
  header input, header select { background:var(--panel2); color:var(--text); border:1px solid var(--border);
    border-radius:6px; padding:4px 8px; font:inherit; font-size:12px; }
  main { flex:1; display:flex; min-height:0; }
  #sidebar { width:330px; min-width:250px; border-right:1px solid var(--border);
    overflow-y:auto; background:var(--panel); display:flex; flex-direction:column; }
  #sidebar h2 { font-size:11px; text-transform:uppercase; letter-spacing:.06em;
    color:var(--muted); margin:12px 14px 6px; }
  .filterbar { padding:8px 14px; border-bottom:1px solid var(--border); display:flex; gap:6px; flex-wrap:wrap; }
  .filterbar button { background:none; border:1px solid var(--border); color:var(--muted);
    border-radius:12px; padding:2px 10px; font-size:11px; cursor:pointer; }
  .filterbar button.on { color:var(--text); border-color:var(--accent); }
  .roster { padding:4px 14px 10px; border-bottom:1px solid var(--border); }
  .roster .agent { display:flex; justify-content:space-between; font-size:12px; padding:2px 0; cursor:pointer; }
  .roster .agent .cnt { color:var(--muted); }
  .roster .agent .cnt.has { color:var(--red); font-weight:700; }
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
  .k-status{background:var(--accent)} .k-review-request{background:#7a6cd0}
  .msg .status { font-size:11px; padding:1px 7px; border-radius:9px; color:#fff; }
  .s-open{background:var(--open)} .s-acked{background:var(--acked)} .s-fixed{background:var(--fixed);color:#222}
  .s-verified{background:var(--verified)} .s-closed{background:var(--closed)}
  .msg .sev { font-size:11px; padding:1px 7px; border-radius:9px; border:1px solid var(--border); color:var(--muted); }
  .msg .author { font-weight:700; }
  .msg .ts { font-size:11px; color:var(--muted); }
  .msg .subj { font-weight:700; margin-top:3px; }
  .msg .body { white-space:pre-wrap; margin-top:3px; }
  .msg .body code, .msg .refs code { background:var(--panel2); padding:0 4px; border-radius:4px; font-size:12px; }
  .msg .refs { font-size:11px; color:var(--muted); margin-top:3px; }
  .msg .refs a, .msg .body a { color:var(--accent); }
  .msg .lifecycle { margin-top:6px; display:flex; gap:6px; }
  .msg .lifecycle button { background:var(--panel2); color:var(--text); border:1px solid var(--border);
    border-radius:6px; padding:3px 10px; font-size:11px; cursor:pointer; }
  .msg .lifecycle button:hover { border-color:var(--accent); }
  #composer { border-top:1px solid var(--border); background:var(--panel); padding:10px 16px; }
  #composer .row { display:flex; gap:8px; margin-bottom:8px; flex-wrap:wrap; }
  #composer input, #composer select, #composer textarea {
    background:var(--panel2); color:var(--text); border:1px solid var(--border);
    border-radius:6px; padding:6px 9px; font:inherit; }
  #composer textarea { width:100%; resize:vertical; min-height:52px; }
  #composer button { background:var(--accent); color:#fff; border:0; border-radius:6px;
    padding:6px 16px; font-weight:600; cursor:pointer; }
  #composer button:disabled { opacity:.5; cursor:default; }
  #empty { color:var(--muted); padding:40px; text-align:center; }
  .pipeline { padding:16px 20px; }
  .pipeline .chg { margin-bottom:18px; }
  .pipeline .chg h3 { font-size:13px; margin:0 0 6px; }
  .pipeline .stage { display:inline-block; margin:2px 6px 2px 0; padding:3px 9px; border-radius:6px;
    font-size:11px; border:1px solid var(--border); color:var(--muted); }
  .pipeline .stage.pass { border-color:var(--green); color:var(--green); }
  .pipeline .stage.fail { border-color:var(--red); color:var(--red); }
</style>
</head>
<body>
<header>
  <h1>Galaxy factory board</h1>
  <span class="live"><span class="dot"></span>live · polls every 4s</span>
  <input id="search" placeholder="search…" style="flex:1;min-width:120px">
  <select id="groupby" title="group threads by">
    <option value="none">group: none</option>
    <option value="change">group: change</option>
    <option value="author">group: agent</option>
    <option value="kind">group: kind</option>
  </select>
  <select id="view">
    <option value="threads">view: threads</option>
    <option value="pipeline">view: pipeline</option>
  </select>
</header>
<main>
  <div id="sidebar">
    <div class="filterbar" id="filters"></div>
    <div class="roster" id="roster"></div>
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
          <option value="review-request">review-request</option>
        </select>
        <input id="subject" placeholder="subject (new threads only)" style="flex:1">
        <button id="send">Send</button>
      </div>
      <textarea id="body" placeholder="Write a message… (Ctrl+Enter to send)"></textarea>
    </div>
  </div>
</main>
<script>
const KINDS = ['message','question','challenge','red-flag','answer','decision','status','review-request'];
const LIFECYCLE = ['question','challenge','red-flag','review-request'];
const STATUS_ORDER = ['open','acked','fixed','verified','closed'];
let messages = [], selected = null, filter = 'all', groupBy = 'none', view = 'threads', search = '';

const $ = (id) => document.getElementById(id);

async function load() {
  try {
    const r = await fetch('/api/board');
    const data = await r.json();
    const changed = JSON.stringify(data) !== JSON.stringify(messages);
    messages = data;
    if (changed) render();
  } catch (e) { /* server restarting */ }
}

function statusOf(m) {
  if (m.status && STATUS_ORDER.concat(['n/a']).includes(m.status)) return m.status;
  if (m.resolved) return 'closed';
  if (LIFECYCLE.includes(m.kind)) return 'open';
  return 'n/a';
}
function rootOf(m) { return m.thread ?? m.id; }
function isActionable(m) { return LIFECYCLE.includes(m.kind); }

function matchesSearch(m) {
  if (!search) return true;
  const q = search.toLowerCase();
  return [m.subject, m.body, m.author, m.change, m.stage, ...(m.refs||[])].some(x => String(x||'').toLowerCase().includes(q));
}

function threads() {
  const roots = messages.filter(m => !m.thread);
  return roots.map(r => {
    const replies = messages.filter(m => m.thread === r.id);
    const st = statusOf(r);
    const open = isActionable(r) && st !== 'closed';
    const needsHuman = (r.to||[]).includes('human') || r.author === 'human' ||
      replies.some(x => (x.to||[]).includes('human'));
    return { root: r, replies, open, needsHuman };
  }).filter(t => {
    if (!matchesSearch(t.root) && !t.replies.some(matchesSearch)) return false;
    if (filter === 'all') return true;
    if (filter === 'open') return t.open;
    if (filter === 'needs-human') return t.needsHuman;
    if (filter === 'answered') return t.replies.some(x => x.kind === 'answer');
    return t.root.kind === filter;
  }).sort((a,b) => (b.root.ts > a.root.ts ? 1 : -1));
}

function groupKey(t) {
  if (groupBy === 'change') return t.root.change || '(no change)';
  if (groupBy === 'author') return t.root.author;
  if (groupBy === 'kind') return t.root.kind;
  return null;
}

function renderThreadRow(t) {
  return \`
    <div class="thread \${selected === t.root.id ? 'sel' : ''}" onclick="selectThread('\${t.root.id}')">
      <div class="subj">\${t.open ? '<span class="open-dot">●</span> ' : ''}\${esc(t.root.subject || '(no subject)')}</div>
      <div class="meta">\${t.root.kind} · \${esc(t.root.author)} · \${t.replies.length} replies · \${ago(t.root.ts)}\${t.root.change ? ' · ' + esc(t.root.change) : ''}</div>
    </div>\`;
}

function render() {
  const ts = threads();

  // filters
  const fb = $('filters');
  const chips = ['all','open','needs-human','answered',...KINDS];
  fb.innerHTML = chips.map(k =>
    \`<button class="\${filter===k?'on':''}" onclick="setFilter('\${k}')">\${k}</button>\`).join('');

  // roster: open-item counts per agent
  const roster = $('roster');
  const counts = {};
  for (const t of ts) if (t.open) counts[t.root.author] = (counts[t.root.author]||0)+1;
  const agents = [...new Set(messages.map(m=>m.author))].sort();
  roster.innerHTML = agents.length ? '<h2 style="margin:8px 0 4px">Agents (open)</h2>' + agents.map(a =>
    \`<div class="agent" onclick="setFilter('all');selectAgent('\${esc(a)}')"><span>\${esc(a)}</span><span class="cnt \${counts[a]?'has':''}">\${counts[a]||0}</span></div>\`).join('') : '';

  // thread list (optionally grouped)
  const tl = $('threads');
  if (view === 'pipeline') { tl.innerHTML = ''; renderPipeline(ts); }
  else if (groupBy === 'none') {
    tl.innerHTML = ts.map(renderThreadRow).join('') || '<div style="padding:12px 14px;color:var(--muted)">No threads.</div>';
  } else {
    const groups = {};
    for (const t of ts) { const g = groupKey(t); (groups[g] = groups[g]||[]).push(t); }
    tl.innerHTML = Object.keys(groups).sort().map(g =>
      \`<h2>\${esc(g)} (\${groups[g].length})</h2>\` + groups[g].map(renderThreadRow).join('')).join('');
  }

  if (view === 'threads' && selected) {
    const t = ts.find(x => x.root.id === selected);
    const list = t ? [t.root, ...t.replies] : messages.filter(m => m.id === selected);
    $('threadview').innerHTML = list.map(m => renderMsg(m)).join('');
    $('threadview').scrollTop = $('threadview').scrollHeight;
  }
}

function renderMsg(m) {
  const st = statusOf(m);
  const stBadge = st !== 'n/a' ? \`<span class="status s-\${st}">\${st}</span>\` : '';
  const sevBadge = m.severity ? \`<span class="sev">\${esc(m.severity)}</span>\` : '';
  const root = messages.find(x => x.id === (m.thread ?? m.id)) || m;
  let lifecycle = '';
  if (isActionable(m) && m.id === (root.id)) {
    const btns = [];
    if (st === 'open') btns.push(\`<button onclick="lifecycle('ack','\${m.id}')">ack</button>\`);
    if (st === 'open' || st === 'acked') btns.push(\`<button onclick="lifecycle('fix','\${m.id}')">mark fixed</button>\`);
    if (st === 'fixed') btns.push(\`<button onclick="lifecycle('verify','\${m.id}')">verify</button>\`);
    if (st === 'verified' || st === 'fixed') btns.push(\`<button onclick="lifecycle('close','\${m.id}')">close</button>\`);
    if (st === 'closed') btns.push(\`<button onclick="lifecycle('reopen','\${m.id}')">reopen</button>\`);
    if (btns.length) lifecycle = \`<div class="lifecycle">\${btns.join('')}</div>\`;
  }
  return \`
    <div class="msg">
      <div class="head">
        <span class="kind k-\${m.kind}">\${m.kind}</span>\${stBadge}\${sevBadge}
        <span class="author">\${esc(m.author)}</span>
        <span class="ts">\${new Date(m.ts).toLocaleString()}</span>
      </div>
      \${m.subject ? \`<div class="subj">\${linkify(esc(m.subject))}</div>\` : ''}
      <div class="body">\${linkify(esc(m.body))}</div>
      \${m.refs && m.refs.length ? \`<div class="refs">refs: \${m.refs.map(r => linkRef(esc(r))).join(', ')}</div>\` : ''}
      \${lifecycle}
    </div>\`;
}

function renderPipeline(ts) {
  // status messages grouped by change → stage, as a pipeline
  const statuses = messages.filter(m => m.kind === 'status');
  const byChange = {};
  for (const s of statuses) {
    const c = s.change || '(unassigned)';
    (byChange[c] = byChange[c]||[]).push(s);
  }
  $('threadview').innerHTML = '<div class="pipeline">' + (Object.keys(byChange).length ? Object.keys(byChange).sort().map(c => {
    const stages = byChange[c].map(s => {
      const pass = /PASS|done|complete/i.test(s.subject + s.body);
      const fail = /FAIL|blocked|CHANGES_REQUESTED/i.test(s.subject + s.body);
      return \`<span class="stage \${pass?'pass':fail?'fail':''}" title="\${esc(s.subject)}">\${esc(s.stage || s.subject)} \${pass?'✓':fail?'✗':''}</span>\`;
    }).join('');
    return \`<div class="chg"><h3>\${esc(c)}</h3>\${stages}</div>\`;
  }).join('') : '<div id="empty">No status messages yet.</div>') + '</div>';
}

// linkify m-XXXX ids and commit hashes; escape is applied first.
function linkify(html) {
  return html
    .replace(/\\b(m-\\d{4})\\b/g, '<a href="#" onclick="selectThread(\\'$1\\');return false">$1</a>')
    .replace(/\\b([0-9a-f]{7,40})\\b(?![^<]*>)/g, '<code>$1</code>');
}
function linkRef(html) {
  const m = html.match(/^\\b(m-\\d{4})\\b/);
  if (m) return \`<a href="#" onclick="selectThread('\${m[1]}');return false">\${html}</a>\`;
  return \`<code>\${html}</code>\`;
}

function esc(s) { return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function ago(ts) {
  const s = (Date.now() - new Date(ts).getTime()) / 1000;
  if (s < 60) return Math.max(1, Math.round(s)) + 's ago';
  if (s < 3600) return Math.round(s/60) + 'm ago';
  if (s < 86400) return Math.round(s/3600) + 'h ago';
  return new Date(ts).toLocaleDateString();
}
function selectThread(id) { selected = id; view='threads'; $('view').value='threads'; render(); }
function setFilter(k) { filter = k; render(); }
function selectAgent(a) { search = a; $('search').value = a; render(); }

async function lifecycle(action, id) {
  const author = $('author').value.trim() || 'human';
  try {
    await fetch('/api/' + action, { method:'POST', headers:{'content-type':'application/json'},
      body: JSON.stringify({ id, by: author }) });
    await load();
  } catch (e) { alert('lifecycle action failed: ' + e); }
}

async function send() {
  const author = $('author').value.trim() || 'anonymous';
  const kind = $('kind').value;
  const subject = $('subject').value.trim();
  const body = $('body').value.trim();
  if (!body) return;
  $('send').disabled = true;
  try {
    if (selected) {
      await fetch('/api/reply', { method:'POST', headers:{'content-type':'application/json'},
        body: JSON.stringify({ thread: selected, author, kind, body }) });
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
$('search').addEventListener('input', e => { search = e.target.value.trim(); render(); });
$('groupby').addEventListener('change', e => { groupBy = e.target.value; render(); });
$('view').addEventListener('change', e => { view = e.target.value; render(); });
load();
setInterval(load, 4000);
</script>
</body>
</html>`;

async function readBodyJson(req) {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  return JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
}

async function runCli(argv) {
  const { stdout } = await execFileP('node', [CLI, ...argv], { cwd: ROOT });
  return stdout;
}

const server = createServer(async (req, res) => {
  try {
    if (req.method === 'GET' && req.url === '/') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(PAGE);
      return;
    }
    if (req.method === 'GET' && req.url === '/api/board') {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(await runCli(['list', '--limit', '500', '--json']));
      return;
    }
    if (req.method === 'POST' && req.url === '/api/post') {
      const b = await readBodyJson(req);
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.end(await runCli(['post', '--author', String(b.author ?? 'human'), '--kind', String(b.kind ?? 'message'),
        '--subject', String(b.subject ?? '(no subject)'), '--body', String(b.body ?? '')]));
      return;
    }
    if (req.method === 'POST' && req.url === '/api/reply') {
      const b = await readBodyJson(req);
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.end(await runCli(['reply', '--id', String(b.thread), '--author', String(b.author ?? 'human'),
        '--kind', String(b.kind ?? 'answer'), '--body', String(b.body ?? '')]));
      return;
    }
    for (const action of ['ack', 'fix', 'verify', 'close', 'reopen']) {
      if (req.method === 'POST' && req.url === '/api/' + action) {
        const b = await readBodyJson(req);
        const argv = [action, String(b.id), '--by', String(b.by ?? 'human')];
        if (action === 'close' && b.force) argv.push('--force');
        res.writeHead(200, { 'content-type': 'text/plain' });
        res.end(await runCli(argv));
        return;
      }
    }
    res.writeHead(404); res.end('not found');
  } catch (e) {
    res.writeHead(500, { 'content-type': 'text/plain' });
    res.end(String(e?.message ?? e));
  }
});

server.listen(PORT, () => {
  console.log(`Galaxy factory board UI: http://localhost:${PORT}`);
});