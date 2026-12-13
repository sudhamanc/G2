#!/usr/bin/env node
/**
 * Galaxy factory log — CLI.
 *
 * The factory log (openspec/changes/<id>/factory/log.md) is the Kanban board's
 * data source: every stage transition is one `## n. stage · agent · STATUS · ts`
 * entry, and board-ui.mjs reads the LAST well-formed entry of each change to
 * place its card. A missing or malformed log therefore shows a WRONG board
 * state (a change deep in build can render as "Queued"). This helper makes the
 * log structurally reliable so the board stays accurate without anyone having
 * to remember to write it:
 *
 *   - `log`   appends one correctly-formatted, auto-numbered entry, so a
 *             malformed heading (the failure mode that silently dropped a
 *             change off the board) cannot be produced by hand.
 *   - `check` audits every active change in every worktree against its REAL
 *             activity (latest git commit + latest board message) and reports
 *             any change whose board state is missing or behind — so a gap is
 *             caught instead of silently mis-rendering.
 *
 * Usage:
 *   node scripts/factory-log.mjs log   --change <id> --stage <stage> --agent <agent> \
 *        --status <PASS|CHANGES_REQUESTED|FAIL|BLOCKED|IN-PROGRESS> --summary <text> \
 *        [--artifacts <a,b>] [--issues <text>] [--decision <text>] \
 *        [--root <worktree>] [--ts <iso>] [--dry-run]
 *   node scripts/factory-log.mjs check [--root <worktree>] [--stale-hours <n>] [--json]
 *
 * `log` writes to <root>/openspec/changes/<id>/factory/log.md (default root:
 * this script's repo). `check` scans every git worktree of the repo.
 */
import { readdir, readFile, writeFile, mkdir } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const execFileP = promisify(execFile);
const SCRIPT_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

// Must stay byte-compatible with board-ui.mjs's LOG_ENTRY parser.
const LOG_ENTRY = /^##\s+(\d+)\.\s+(.+?)\s*·\s*(.+?)\s*·\s*(.+?)\s*·\s*(\d{4}-\d{2}-\d{2}T[\d:Z+.+-]+)\s*$/;
const STATUSES = ['PASS', 'CHANGES_REQUESTED', 'FAIL', 'BLOCKED', 'IN-PROGRESS'];

function parseArgs(argv) {
  const args = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith('--')) {
      const key = a.slice(2);
      const next = argv[i + 1];
      if (next === undefined || next.startsWith('--')) { args[key] = true; }
      else { args[key] = next; i++; }
    } else { args._.push(a); }
  }
  return args;
}

async function discoverRoots() {
  const roots = new Map();
  roots.set(SCRIPT_ROOT, '');
  try {
    const { stdout } = await execFileP('git', ['worktree', 'list', '--porcelain'], { cwd: SCRIPT_ROOT });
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

function parseEntries(text) {
  const entries = [];
  for (const line of text.split('\n')) {
    const m = line.match(LOG_ENTRY);
    if (m) entries.push({ n: Number(m[1]), stage: m[2], agent: m[3], status: m[4], ts: m[5] });
  }
  return entries;
}

async function lastCommitTs(root) {
  try {
    const { stdout } = await execFileP('git', ['log', '-1', '--format=%cI'], { cwd: root });
    return stdout.trim();
  } catch { return ''; }
}

async function latestBoardTs(root, changeId) {
  const dir = path.join(root, '.opencode', 'board', 'messages');
  let files = [];
  try { files = (await readdir(dir)).filter(f => f.endsWith('.json')); } catch { return ''; }
  let latest = '';
  for (const f of files) {
    try {
      const m = JSON.parse(await readFile(path.join(dir, f), 'utf8'));
      const hay = `${m.subject || ''} ${m.body || ''} ${(m.refs || []).join(' ')}`;
      if (hay.includes(changeId) && m.ts && m.ts > latest) latest = m.ts;
    } catch { /* skip */ }
  }
  return latest;
}

// ------------------------------------------------------------------ log

async function cmdLog(args) {
  const change = args.change;
  const stage = args.stage;
  const agent = args.agent;
  const status = args.status;
  const summary = args.summary;
  if (!change || !stage || !agent || !status || !summary || args.change === true || args.stage === true || args.agent === true || args.status === true || args.summary === true) {
    console.error('log requires --change --stage --agent --status --summary');
    process.exit(2);
  }
  if (!STATUSES.includes(status)) {
    console.error(`warning: non-standard status "${status}" (expected one of ${STATUSES.join(', ')}); the board will still render it as in-progress`);
  }
  // Resolve the target worktree: explicit --root wins; otherwise auto-detect the
  // change's canonical worktree (branch change/<id>), falling back to any
  // worktree that carries the change, then to this script's repo.
  let root = typeof args.root === 'string' ? path.resolve(args.root) : null;
  if (!root) {
    const roots = await discoverRoots();
    for (const [r, label] of roots) { if (label === `change/${change}`) { root = r; break; } }
    if (!root) {
      for (const [r] of roots) {
        if (existsSync(path.join(r, 'openspec', 'changes', change))) { root = r; break; }
      }
    }
    if (!root) root = SCRIPT_ROOT;
  }
  const changeDir = path.join(root, 'openspec', 'changes', change);
  if (!existsSync(changeDir)) {
    console.error(
      `error: no such change: ${changeDir}. Log a stage only once its change exists (Scope is logged right after Requirements creates the change), and check --root for worktrees.`,
    );
    process.exit(1);
  }
  const factoryDir = path.join(changeDir, 'factory');
  const logPath = path.join(factoryDir, 'log.md');

  let text = '';
  let entries = [];
  if (existsSync(logPath)) {
    text = await readFile(logPath, 'utf8');
    entries = parseEntries(text);
  }
  const nextN = entries.length ? Math.max(...entries.map(e => e.n)) + 1 : 1;
  const ts = typeof args.ts === 'string' ? args.ts : new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');

  const lines = [];
  if (!text.startsWith('# Factory log:')) {
    lines.push(`# Factory log: ${change}`, '');
  }
  lines.push(`## ${nextN}. ${stage} · ${agent} · ${status} · ${ts}`);
  lines.push(summary);
  lines.push(`- Artifacts: ${typeof args.artifacts === 'string' ? args.artifacts : 'none'}`);
  lines.push(`- Issues: ${typeof args.issues === 'string' ? args.issues : 'none'}`);
  lines.push(`- Decision: ${typeof args.decision === 'string' ? args.decision : '—'}`);
  lines.push('');
  const block = lines.join('\n');

  if (args['dry-run']) {
    console.log(block);
    return;
  }
  await mkdir(factoryDir, { recursive: true });
  const sep = text && !text.endsWith('\n') ? '\n' : '';
  await writeFile(logPath, text + sep + block, 'utf8');
  console.log(`appended entry ${nextN} (${stage} · ${agent} · ${status}) to ${logPath}`);
}

// ------------------------------------------------------------------ check

async function cmdCheck(args) {
  const staleHours = typeof args['stale-hours'] === 'string' ? Number(args['stale-hours']) : 1;
  const roots = await discoverRoots();

  // A change's authoritative worktree is the one whose branch is change/<id>.
  // Integration/fold worktrees (e.g. integrate/*) carry STALE copies of every
  // change and must never be reported in place of the canonical one.
  const canonical = new Map();
  for (const [root, label] of roots) {
    const m = /^change\/(.+)$/.exec(label);
    if (m) canonical.set(m[1], root);
  }

  // Every change id active (not archived) in at least one worktree.
  const activeIds = new Set();
  for (const [root] of roots) {
    const chDir = path.join(root, 'openspec', 'changes');
    try {
      for (const d of await readdir(chDir)) {
        if (!d.startsWith('.') && d !== 'archive') activeIds.add(d);
      }
    } catch { /* no changes dir in this worktree */ }
  }

  const reports = [];
  for (const id of [...activeIds].sort()) {
    let root = canonical.get(id) || null;
    let via = 'canonical';
    if (!root) {
      // Orphaned change (no dedicated worktree): fall back to the worktree with
      // the most recent factory-log entry, best effort.
      let bestTs = '';
      for (const [r] of roots) {
        const lp = path.join(r, 'openspec', 'changes', id, 'factory', 'log.md');
        if (!existsSync(lp)) continue;
        let entries = [];
        try { entries = parseEntries(await readFile(lp, 'utf8')); } catch { entries = []; }
        const last = entries[entries.length - 1];
        if (last && last.ts > bestTs) { bestTs = last.ts; root = r; }
      }
      via = root ? 'most-recent-log' : 'missing';
    }
    const label = root ? (roots.get(root) || path.basename(root)) : '—';
    if (!root) { reports.push({ id, worktree: '—', stale: true, reason: 'no worktree carries this change' }); continue; }

    // Archived in the authoritative worktree => delivered, not stale.
    let archived = false;
    try {
      archived = (await readdir(path.join(root, 'openspec', 'changes', 'archive')))
        .some(d => d.replace(/^\d{4}-\d{2}-\d{2}-/, '') === id);
    } catch { /* no archive dir */ }
    if (archived) { reports.push({ id, worktree: label, archived: true, stale: false, reason: 'archived' }); continue; }

    const logPath = path.join(root, 'openspec', 'changes', id, 'factory', 'log.md');
    const logExists = existsSync(logPath);
    let entries = [];
    if (logExists) { try { entries = parseEntries(await readFile(logPath, 'utf8')); } catch { entries = []; } }
    const last = entries[entries.length - 1] || null;
    const commitTs = await lastCommitTs(root);
    const boardTs = await latestBoardTs(root, id);
    const activityTs = [commitTs, boardTs].filter(Boolean).sort().pop() || '';
    let stale = false;
    let reason = '';
    if (!last) {
      stale = true;
      reason = logExists ? 'log has no parseable entry' : 'NO factory log';
    } else if (activityTs && activityTs > last.ts) {
      const gapMin = (Date.parse(activityTs) - Date.parse(last.ts)) / 60000;
      if (gapMin > staleHours * 60) { stale = true; reason = `last entry ${Math.round(gapMin / 60)}h behind activity`; }
    }
    reports.push({ id, worktree: label, via, logExists, last, activityTs, commitTs, boardTs, stale, reason });
  }

  const active = reports.filter(r => !r.archived);
  const staleOnes = active.filter(r => r.stale);
  if (args.json) {
    console.log(JSON.stringify({ staleHours, reports }, null, 2));
  } else {
    console.log(`factory-log check — ${active.length} active changes, ${staleOnes.length} stale/missing (board may be inaccurate)\n`);
    for (const r of active) {
      const mark = r.stale ? '⚠ STALE ' : '  ok    ';
      const last = r.last ? `${r.last.stage}·${r.last.status} @ ${r.last.ts}` : '—';
      console.log(`${mark}${r.id.padEnd(42)} [${r.worktree}]  log: ${last}  activity: ${r.activityTs || '—'}${r.stale ? '  ← ' + r.reason : ''}`);
    }
    const archivedCount = reports.length - active.length;
    if (archivedCount) console.log(`\n(${archivedCount} archived change(s) skipped — shown as Done on the board.)`);
    if (staleOnes.length) {
      console.log('\nFix: run `factory-log.mjs log` for the missing stage(s). The board self-heals from board status messages + git until then.');
      process.exitCode = 1;
    }
  }
}

// ------------------------------------------------------------------ main

const [cmd, ...rest] = process.argv.slice(2);
const args = parseArgs(rest);
try {
  if (cmd === 'log') await cmdLog(args);
  else if (cmd === 'check') await cmdCheck(args);
  else {
    console.error('usage:\n  factory-log.mjs log   --change <id> --stage <s> --agent <a> --status <st> --summary <text> [--artifacts] [--issues] [--decision] [--root] [--ts] [--dry-run]\n  factory-log.mjs check [--root <worktree>] [--stale-hours <n>] [--json]');
    process.exit(cmd ? 2 : 0);
  }
} catch (e) {
  console.error('factory-log error:', e.message);
  process.exit(1);
}