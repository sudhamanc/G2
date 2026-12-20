#!/usr/bin/env node
/**
 * Galaxy factory collaboration board — CLI.
 *
 * A file-backed, threadable message board for factory agents (and the human)
 * to raise questions, challenges, red flags, answers and decisions. The board
 * is the dialogue record; the handoff block in AGENTS.md §4.3 remains the
 * verdict channel.
 *
 * Storage: .opencode/board/messages/m-NNNN.json (one file per message).
 *
 * Usage:
 *   node scripts/factory-board.mjs post   --author <agent> --kind <kind> --subject <s> [--body <b> | --body-file <f>] [--thread <id>] [--refs <a,b>] [--to <agent[,agent]>] [--change <id>] [--stage <stage>] [--severity <sev>] [--owner <agent>]
 *   node scripts/factory-board.mjs reply  --id <root-id> --author <agent> [--kind <kind>] [--body <b> | --body-file <f>] [--to <agent[,agent]>]
 *   node scripts/factory-board.mjs list   [--kind <kind>] [--thread <id>] [--open] [--status <s>] [--change <id>] [--limit <n>] [--json]
 *   node scripts/factory-board.mjs threads [--open] [--to <agent>] [--json]
 *   node scripts/factory-board.mjs show   <id> [--json]
 *   node scripts/factory-board.mjs ack    <id> --by <agent>            # open -> acked (addressee acknowledges)
 *   node scripts/factory-board.mjs fix    <id> --by <agent>            # -> fixed (owner posts the fix)
 *   node scripts/factory-board.mjs verify <id> --by <agent>            # fixed -> verified (RAISER confirms)
 *   node scripts/factory-board.mjs close  <id> --by <agent> [--force]  # verified -> closed (RAISER closes; --force = factory arbitration)
 *   node scripts/factory-board.mjs reopen <id> --by <agent>            # -> open
 *   node scripts/factory-board.mjs resolve <id> [--by <agent>]         # legacy alias for close (permissive)
 *
 * Kinds: message | question | challenge | red-flag | answer | decision | status | review-request
 *
 * Lifecycle (actionable kinds only: question, challenge, red-flag, review-request):
 *   open -> acked -> fixed -> verified -> closed   (fixed -> open on reopen)
 * The raiser of a thread is the one who verifies and closes it (raiser-closes).
 * `verify`/`close` require --by to match the raiser, unless --force (factory).
 */
import { readdir, readFile, writeFile, mkdir, open, stat, rm } from 'node:fs/promises';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const ROOT = process.env.GALAXY_BOARD_WORKTREE || path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const BOARD_DIR = path.join(ROOT, '.opencode', 'board');
const MSG_DIR = path.join(BOARD_DIR, 'messages');
const execFileP = promisify(execFile);

const USAGE = 'Usage:\n  node scripts/factory-board.mjs post   --author <agent> --kind <kind> --subject <s> [--body <b> | --body-file <f>] [--thread <id>] [--refs <a,b>] [--to <agent[,agent]>] [--change <id>] [--stage <stage>] [--severity <sev>] [--owner <agent>]\n  node scripts/factory-board.mjs reply  --id <root-id> --author <agent> [--kind <kind>] [--body <b> | --body-file <f>] [--to <agent[,agent]>]\n  node scripts/factory-board.mjs list   [--kind <kind>] [--thread <id>] [--open] [--status <s>] [--change <id>] [--limit <n>] [--json]\n  node scripts/factory-board.mjs threads [--open] [--to <agent>] [--json]\n  node scripts/factory-board.mjs show   <id> [--json]\n  node scripts/factory-board.mjs ack    <id> --by <agent>            # open -> acked (addressee acknowledges)\n  node scripts/factory-board.mjs fix    <id> --by <agent>            # -> fixed (owner posts the fix)\n  node scripts/factory-board.mjs verify <id> --by <agent>            # fixed -> verified (RAISER confirms)\n  node scripts/factory-board.mjs close  <id> --by <agent> [--force]  # verified -> closed (RAISER closes; --force = factory arbitration)\n  node scripts/factory-board.mjs reopen <id> --by <agent>            # -> open\n  node scripts/factory-board.mjs resolve <id> [--by <agent>]         # legacy alias for close (permissive)\n\nKinds: message | question | challenge | red-flag | answer | decision | status | review-request\nLifecycle (question, challenge, red-flag, review-request): open -> acked -> fixed -> verified -> closed; the raiser verifies and closes.';

const KINDS = ['message', 'question', 'challenge', 'red-flag', 'answer', 'decision', 'status', 'review-request'];
const KIND_ICON = {
  message: '💬', question: '❓', challenge: '⚔️', 'red-flag': '🚩',
  answer: '✅', decision: '⚖️', status: '📣', 'review-request': '🔍',
};
// Kinds that carry a lifecycle and are tracked to closure.
const LIFECYCLE_KINDS = ['question', 'challenge', 'red-flag', 'review-request'];
const STATUSES = ['open', 'acked', 'fixed', 'verified', 'closed', 'n/a'];
const STATUS_ICON = { open: '🔴', acked: '🟠', fixed: '🟡', verified: '🟢', closed: '✅', 'n/a': '' };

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

async function loadMessages() {
  if (!existsSync(MSG_DIR)) return [];
  const files = (await readdir(MSG_DIR)).filter((f) => f.endsWith('.json')).sort();
  const msgs = [];
  for (const f of files) {
    try { msgs.push(JSON.parse(await readFile(path.join(MSG_DIR, f), 'utf8'))); }
    catch { /* skip corrupt entries rather than dying */ }
  }
  return msgs;
}

function nextId(msgs) {
  let max = 0;
  for (const m of msgs) {
    const n = Number.parseInt(String(m.id).replace(/^m-/, ''), 10);
    if (Number.isFinite(n) && n > max) max = n;
  }
  return max + 1;
}

/**
 * Global id allocation — reduces cross-worktree id collisions. Scans the board
 * message dir of EVERY registered git worktree and returns max+1 across all of
 * them (the root cause of board id collisions: change branches each numbered
 * independently from the same divergence point). Falls back to local-only when
 * git/worktree discovery is unavailable.
 *
 * The scan is only as authoritative as the moment it reads: two concurrent
 * posters in DIFFERENT worktrees can both compute the same max before either
 * write lands. withAllocationLock() serialises scan-and-create across worktrees
 * via a lock in the shared git common dir; when that lock is unavailable (no
 * git, or contended past its deadline) the residual race remains — a collision
 * then renders as two same-id messages in different worktrees (state.mjs groups
 * conversations by content digest and keeps both sources), not data loss.
 */
async function globalNextId() {
  let max = 0;
  const dirs = [MSG_DIR];
  try {
    const { stdout } = await execFileP('git', ['worktree', 'list', '--porcelain'], { cwd: ROOT });
    for (const line of stdout.split('\n')) {
      if (line.startsWith('worktree ')) {
        const d = path.join(line.slice('worktree '.length).trim(), '.opencode', 'board', 'messages');
        if (d !== MSG_DIR && existsSync(d)) dirs.push(d);
      }
    }
  } catch { /* not a git repo, or git unavailable — local only */ }
  for (const d of dirs) {
    if (!existsSync(d)) continue;
    try {
      for (const f of await readdir(d)) {
        const m = /^m-(\d+)\.json$/.exec(f);
        if (m) { const n = Number.parseInt(m[1], 10); if (Number.isFinite(n) && n > max) max = n; }
      }
    } catch { /* skip unreadable dir */ }
  }
  return max + 1;
}

/**
 * SEC-2: serialise cross-worktree message-id allocation. globalNextId()'s scan
 * is only authoritative while no other worktree is writing; this best-effort
 * lock — an atomic mkdir in the git common dir, which every worktree of the
 * repo shares — makes scan-and-create atomic across worktrees. If the lock
 * cannot be taken (no git, or it stays contended past the deadline) allocation
 * proceeds unsynchronised, i.e. exactly the pre-lock behaviour: the residual
 * race is then the one documented on globalNextId() above.
 */
async function withAllocationLock(fn) {
  let lock,
    held = false;
  try {
    const { stdout } = await execFileP('git', ['rev-parse', '--git-common-dir'], { cwd: ROOT });
    const dir = path.join(path.resolve(ROOT, stdout.trim()), 'factory-board');
    await mkdir(dir, { recursive: true });
    lock = path.join(dir, 'id.lock');
    const deadline = Date.now() + 5000;
    for (;;) {
      try {
        await mkdir(lock); // atomic create — this is the lock
        held = true;
        break;
      } catch (e) {
        if (e.code !== 'EEXIST') throw e;
        try {
          // Steal a lock whose holder died: one older than 10 s.
          const st = await stat(lock);
          if (Date.now() - st.mtimeMs > 10000) await rm(lock, { recursive: true, force: true });
        } catch { /* lock vanished — retry the create */ }
        if (Date.now() > deadline) break; // best-effort: proceed unsynchronised
        await new Promise((r) => setTimeout(r, 20));
      }
    }
  } catch {
    lock = undefined; // no git / no common dir — unsynchronised, as before
  }
  try {
    return await fn();
  } finally {
    if (held) await rm(lock, { recursive: true, force: true }).catch(() => {});
  }
}

/**
 * m-0211 fix: allocate the message id atomically within this worktree. Two
 * concurrent posters that both computed the same next id can no longer silently
 * overwrite each other — the exclusive `wx` create makes exactly one win and
 * the loser retries with the next id. Returns the saved message with its final
 * id. NOTE: `wx` only guards collisions WITHIN one directory; cross-worktree
 * serialisation is withAllocationLock()'s job (SEC-2).
 */
async function saveMessageUnique(msg, startN) {
  await mkdir(MSG_DIR, { recursive: true });
  let n = startN;
  for (let attempt = 0; attempt < 500; attempt++) {
    const id = `m-${String(n).padStart(4, '0')}`;
    const file = path.join(MSG_DIR, `${id}.json`);
    try {
      const handle = await open(file, 'wx');
      try { await handle.writeFile(JSON.stringify({ ...msg, id }, null, 2) + '\n'); }
      finally { await handle.close(); }
      return { ...msg, id };
    } catch (e) {
      if (e && e.code === 'EEXIST') { n++; continue; }
      throw e;
    }
  }
  throw new Error('could not allocate a message id after 500 attempts');
}

// Legacy write (used by resolve/reopen which mutate an existing message).
async function saveMessage(msg) {
  await mkdir(MSG_DIR, { recursive: true });
  const file = path.join(MSG_DIR, `${msg.id}.json`);
  await writeFile(file, JSON.stringify(msg, null, 2) + '\n');
}

function statusOf(m) {
  if (m.status && STATUSES.includes(m.status)) return m.status;
  if (m.resolved) return 'closed';
  if (LIFECYCLE_KINDS.includes(m.kind)) return 'open';
  return 'n/a';
}

function isActionable(m) { return LIFECYCLE_KINDS.includes(m.kind); }

function resolveThread(msgs, id) {
  const byId = new Map(msgs.map((m) => [m.id, m]));
  let cur = byId.get(id);
  if (!cur) return null;
  const seen = new Set();
  while (cur.thread && byId.has(cur.thread)) {
    if (seen.has(cur.id)) return null;
    seen.add(cur.id);
    cur = byId.get(cur.thread);
  }
  return cur.id;
}

function rootOf(msgs, id) {
  const r = resolveThread(msgs, id);
  return r ? msgs.find((m) => m.id === r) : null;
}

function parseTo(args, subject) {
  const to = new Set(args.to && args.to !== true ? String(args.to).split(',').map((x) => x.trim().replace(/^@/, '')).filter(Boolean) : []);
  const m = /^\s*@([\w-]+):/.exec(subject ?? '');
  if (m) to.add(m[1]);
  return [...to];
}

function addressedTo(m, agent) {
  if ((m.to ?? []).includes(agent)) return true;
  const sm = /^\s*@([\w-]+):/.exec(m.subject ?? '');
  return !!sm && sm[1] === agent;
}

function readBody(args) {
  if (args.stdin) return readFileSync(0, 'utf8');
  if (args['body-file']) {
    return readFileSync(args['body-file'], 'utf8');
  }
  return typeof args.body === 'string' ? args.body : '';
}

function printMessage(m, { full = false } = {}) {
  const icon = KIND_ICON[m.kind] ?? '💬';
  const st = statusOf(m);
  const stBadge = st !== 'n/a' ? `  ${STATUS_ICON[st]}${st}` : '';
  const head = `${icon} ${m.id}  [${m.kind}]${stBadge}  ${m.subject ?? '(no subject)'}  — ${m.author} @ ${m.ts}`;
  console.log(head);
  if (full || !m.body) console.log(m.body || '');
  else console.log(m.body.split('\n').slice(0, 3).join('\n') + (m.body.split('\n').length > 3 ? ' …' : ''));
  if (m.refs?.length) console.log(`   refs: ${m.refs.join(', ')}`);
  const meta = [];
  if (m.change) meta.push(`change=${m.change}`);
  if (m.stage) meta.push(`stage=${m.stage}`);
  if (m.severity) meta.push(`severity=${m.severity}`);
  if (m.owner) meta.push(`owner=${m.owner}`);
  if (meta.length) console.log(`   ${meta.join('  ')}`);
  if (m.resolved || st === 'closed') console.log(`   ✔ closed${m.resolvedBy ? ` by ${m.resolvedBy}` : ''}`);
  else if (st !== 'n/a') console.log(`   status: ${st}${m.ackedBy ? ` (acked by ${m.ackedBy})` : ''}${m.verifiedBy ? ` (verified by ${m.verifiedBy})` : ''}`);
  console.log('');
}

async function main() {
  const [cmd, ...rest] = process.argv.slice(2);
  if (!cmd || cmd === 'help' || cmd === '--help' || cmd === '-h') {
    console.log(USAGE);
    return;
  }
  const args = parseArgs(rest);
  const msgs = await loadMessages();

  switch (cmd) {
    case 'post': {
      const kind = args.kind ?? 'message';
      if (!KINDS.includes(kind)) fail(`--kind must be one of ${KINDS.join(', ')}`);
      if (!args.author) fail('--author is required');
      if (!args.subject) fail('--subject is required');
      const msg = {
        ts: new Date().toISOString(),
        author: args.author,
        kind,
        thread: args.thread ? resolveThread(msgs, args.thread) : null,
        subject: args.subject,
        body: readBody(args),
        refs: args.refs ? String(args.refs).split(',').map((s) => s.trim()).filter(Boolean) : [],
        to: parseTo(args, args.subject),
        change: args.change && args.change !== true ? String(args.change) : null,
        stage: args.stage && args.stage !== true ? String(args.stage) : null,
        severity: args.severity && args.severity !== true ? String(args.severity) : null,
        owner: args.owner && args.owner !== true ? String(args.owner) : null,
        status: isActionable({ kind }) ? 'open' : 'n/a',
        resolved: false,
        resolvedBy: null,
      };
      const saved = await withAllocationLock(async () => saveMessageUnique(msg, await globalNextId()));
      console.log(`posted ${saved.id}${saved.thread ? ` (reply in thread ${saved.thread})` : ''}`);
      break;
    }
    case 'reply': {
      if (!args.id) fail('--id <root-or-message-id> is required');
      if (!args.author) fail('--author is required');
      const root = resolveThread(msgs, args.id);
      if (!root) fail(`unknown message ${args.id}`);
      const msg = {
        ts: new Date().toISOString(),
        author: args.author,
        kind: args.kind ?? 'answer',
        thread: root,
        subject: null,
        body: readBody(args),
        refs: [],
        to: parseTo(args, null),
        status: 'n/a',
        resolved: false,
        resolvedBy: null,
      };
      if (!msg.body) fail('a reply needs --body or --body-file');
      const saved = await withAllocationLock(async () => saveMessageUnique(msg, await globalNextId()));
      console.log(`replied ${saved.id} in thread ${root}`);
      break;
    }
    case 'list': {
      let out = msgs;
      if (args.kind) out = out.filter((m) => m.kind === args.kind);
      if (args.thread) {
        const root = resolveThread(msgs, args.thread);
        out = out.filter((m) => m.id === root || m.thread === root);
      }
      if (args.status) out = out.filter((m) => statusOf(m) === args.status);
      if (args.change) out = out.filter((m) => m.change === args.change);
      if (args.open) out = out.filter((m) => !m.resolved && statusOf(m) !== 'closed' && statusOf(m) !== 'n/a');
      if (args.to && args.to !== true) out = out.filter((m) => addressedTo(m, String(args.to).replace(/^@/, '')));
      const limit = Number.parseInt(args.limit ?? '50', 10);
      out = out.slice(-limit);
      if (args.json) { console.log(JSON.stringify(out, null, 2)); break; }
      if (!out.length) console.log('(no messages)');
      for (const m of out) printMessage(m);
      break;
    }
    case 'threads': {
      const roots = msgs.filter((m) => !m.thread);
      const counts = new Map();
      const openByRoot = new Map();
      for (const m of msgs) {
        if (!m.thread) continue;
        counts.set(m.thread, (counts.get(m.thread) ?? 0) + 1);
        if (!m.resolved && isActionable(m) && statusOf(m) !== 'closed') {
          openByRoot.set(m.thread, true);
        }
      }
      let out = roots;
      if (args.open) out = out.filter((m) => openByRoot.has(m.id) || (!m.resolved && isActionable(m) && statusOf(m) !== 'closed'));
      if (args.to && args.to !== true) {
        const agent = String(args.to).replace(/^@/, '');
        out = out.filter((m) => addressedTo(m, agent) || msgs.some((r) => r.thread === m.id && addressedTo(r, agent)));
      }
      if (args.json) {
        console.log(JSON.stringify(out.map((m) => ({ ...m, status: statusOf(m), replies: counts.get(m.id) ?? 0, open: openByRoot.has(m.id) || (!m.resolved && isActionable(m) && statusOf(m) !== 'closed') })), null, 2));
        break;
      }
      if (!out.length) console.log('(no threads)');
      for (const m of out) {
        const open = openByRoot.has(m.id) || (!m.resolved && isActionable(m) && statusOf(m) !== 'closed');
        printMessage(m);
        console.log(`   ↳ ${counts.get(m.id) ?? 0} replies${open ? '  · OPEN' : ''}`);
      }
      break;
    }
    case 'show': {
      const id = args._[0];
      if (!id) fail('show needs a message id');
      const m = msgs.find((x) => x.id === id);
      if (!m) fail(`unknown message ${id}`);
      printMessage(m, { full: true });
      const replies = msgs.filter((x) => x.thread === (m.thread ?? m.id));
      for (const r of replies) printMessage(r, { full: true });
      break;
    }
    case 'ack': {
      const id = args._[0];
      if (!id) fail('ack needs a message id');
      const m = msgs.find((x) => x.id === id);
      if (!m) fail(`unknown message ${id}`);
      if (!isActionable(m)) fail(`${m.kind} is not an actionable kind`);
      const by = args.by && args.by !== true ? String(args.by) : null;
      if (!by) fail('ack needs --by <agent>');
      if (statusOf(m) !== 'open') fail(`cannot ack: status is ${statusOf(m)}, expected open`);
      m.status = 'acked';
      m.ackedBy = by;
      m.ackedTs = new Date().toISOString();
      await saveMessage(m);
      console.log(`acked ${m.id} by ${by}`);
      break;
    }
    case 'fix': {
      const id = args._[0];
      if (!id) fail('fix needs a message id');
      const m = msgs.find((x) => x.id === id);
      if (!m) fail(`unknown message ${id}`);
      if (!isActionable(m)) fail(`${m.kind} is not an actionable kind`);
      const by = args.by && args.by !== true ? String(args.by) : null;
      if (!by) fail('fix needs --by <agent>');
      const st = statusOf(m);
      if (!['open', 'acked'].includes(st)) fail(`cannot fix: status is ${st}, expected open or acked`);
      m.status = 'fixed';
      m.fixedBy = by;
      m.fixedTs = new Date().toISOString();
      await saveMessage(m);
      console.log(`fixed ${m.id} by ${by}`);
      break;
    }
    case 'verify': {
      const id = args._[0];
      if (!id) fail('verify needs a message id');
      const m = msgs.find((x) => x.id === id);
      if (!m) fail(`unknown message ${id}`);
      if (!isActionable(m)) fail(`${m.kind} is not an actionable kind`);
      const by = args.by && args.by !== true ? String(args.by) : null;
      if (!by) fail('verify needs --by <agent>');
      if (statusOf(m) !== 'fixed') fail(`cannot verify: status is ${statusOf(m)}, expected fixed`);
      // raiser-closes: only the raiser of the thread verifies.
      const root = rootOf(msgs, id);
      if (root && root.author !== by && by !== 'factory') {
        fail(`raiser-closes: only the raiser (${root.author}) can verify ${m.id} (factory may use close --force)`);
      }
      m.status = 'verified';
      m.verifiedBy = by;
      m.verifiedTs = new Date().toISOString();
      await saveMessage(m);
      console.log(`verified ${m.id} by ${by}`);
      break;
    }
    case 'close': {
      const id = args._[0];
      if (!id) fail('close needs a message id');
      const m = msgs.find((x) => x.id === id);
      if (!m) fail(`unknown message ${id}`);
      const by = args.by && args.by !== true ? String(args.by) : null;
      if (!by) fail('close needs --by <agent>');
      const force = args.force === true || args.force === '';
      if (isActionable(m)) {
        const st = statusOf(m);
        if (!['verified', 'fixed'].includes(st) && !force) {
          fail(`cannot close: status is ${st}, expected verified or fixed (use --force to arbitrate)`);
        }
        if (st !== 'verified' && force) { /* factory arbitration may close early */ }
        // raiser-closes: only the raiser closes, unless factory forces.
        const root = rootOf(msgs, id);
        if (root && root.author !== by && by !== 'factory' && !force) {
          fail(`raiser-closes: only the raiser (${root.author}) can close ${m.id} (factory may use --force)`);
        }
      }
      m.status = 'closed';
      m.resolved = true;
      m.resolvedBy = by;
      m.closedTs = new Date().toISOString();
      await saveMessage(m);
      console.log(`closed ${m.id} by ${by}`);
      break;
    }
    case 'reopen': {
      const id = args._[0];
      if (!id) fail('reopen needs a message id');
      const m = msgs.find((x) => x.id === id);
      if (!m) fail(`unknown message ${id}`);
      if (!isActionable(m)) fail(`${m.kind} is not an actionable kind`);
      m.status = 'open';
      m.resolved = false;
      m.resolvedBy = null;
      delete m.verifiedBy; delete m.verifiedTs;
      await saveMessage(m);
      console.log(`reopened ${m.id}`);
      break;
    }
    case 'resolve': {
      // Legacy permissive alias for close (kept so existing agent calls work).
      const id = args._[0];
      if (!id) fail('resolve needs a message id');
      const m = msgs.find((x) => x.id === id);
      if (!m) fail(`unknown message ${id}`);
      m.status = 'closed';
      m.resolved = true;
      m.resolvedBy = args.by && args.by !== true ? String(args.by) : 'factory';
      m.closedTs = new Date().toISOString();
      await saveMessage(m);
      console.log(`resolved ${m.id}`);
      break;
    }
    default:
      fail(`unknown command '${cmd ?? ''}'. Run \`node scripts/factory-board.mjs help\``);
  }
}

function fail(msg) {
  console.error(`factory-board: ${msg}`);
  process.exit(1);
}

export { KINDS, statusOf, addressedTo, isActionable };
if (import.meta.main) main().catch((e) => { console.error(e); process.exit(1); });
