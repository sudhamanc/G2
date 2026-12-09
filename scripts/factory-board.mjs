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
 *   node scripts/factory-board.mjs post   --author <agent> --kind <kind> --subject <s> [--body <b> | --body-file <f>] [--thread <id>] [--refs <a,b>]
 *   node scripts/factory-board.mjs reply  --id <root-id> --author <agent> [--kind <kind>] [--body <b> | --body-file <f>]
 *   node scripts/factory-board.mjs list   [--kind <kind>] [--thread <id>] [--open] [--limit <n>] [--json]
 *   node scripts/factory-board.mjs threads [--open] [--to <agent>] [--json]
 *   (post/reply accept --to <agent[,agent]> to address a message; a subject starting '@<agent>:' also addresses it)
 *   node scripts/factory-board.mjs show   <id> [--json]
 *   node scripts/factory-board.mjs resolve <id> [--by <agent>]
 *
 * Kinds: message | question | challenge | red-flag | answer | decision | status | review-request
 */
import { readdir, readFile, writeFile, mkdir } from 'node:fs/promises';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const BOARD_DIR = path.join(ROOT, '.opencode', 'board');
const MSG_DIR = path.join(BOARD_DIR, 'messages');

const KINDS = ['message', 'question', 'challenge', 'red-flag', 'answer', 'decision', 'status', 'review-request'];
const KIND_ICON = {
  message: '💬', question: '❓', challenge: '⚔️', 'red-flag': '🚩',
  answer: '✅', decision: '⚖️', status: '📣', 'review-request': '🔍',
};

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
  return `m-${String(max + 1).padStart(4, '0')}`;
}

async function saveMessage(msg) {
  await mkdir(MSG_DIR, { recursive: true });
  const file = path.join(MSG_DIR, `${msg.id}.json`);
  await writeFile(file, JSON.stringify(msg, null, 2) + '\n');
}

function resolveThread(msgs, id) {
  const byId = new Map(msgs.map((m) => [m.id, m]));
  let cur = byId.get(id);
  if (!cur) return null;
  while (cur.thread && byId.has(cur.thread)) cur = byId.get(cur.thread);
  return cur.id;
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
  if (args['body-file']) {
    return readFileSync(args['body-file'], 'utf8');
  }
  return typeof args.body === 'string' ? args.body : '';
}

function printMessage(m, { full = false } = {}) {
  const icon = KIND_ICON[m.kind] ?? '💬';
  const head = `${icon} ${m.id}  [${m.kind}]  ${m.subject ?? '(no subject)'}  — ${m.author} @ ${m.ts}`;
  console.log(head);
  if (full || !m.body) console.log(m.body || '');
  else console.log(m.body.split('\n').slice(0, 3).join('\n') + (m.body.split('\n').length > 3 ? ' …' : ''));
  if (m.refs?.length) console.log(`   refs: ${m.refs.join(', ')}`);
  if (m.resolved) console.log(`   ✔ resolved${m.resolvedBy ? ` by ${m.resolvedBy}` : ''}`);
  console.log('');
}

async function main() {
  const [cmd, ...rest] = process.argv.slice(2);
  const args = parseArgs(rest);
  const msgs = await loadMessages();

  switch (cmd) {
    case 'post': {
      const kind = args.kind ?? 'message';
      if (!KINDS.includes(kind)) fail(`--kind must be one of ${KINDS.join(', ')}`);
      if (!args.author) fail('--author is required');
      if (!args.subject) fail('--subject is required');
      const msg = {
        id: nextId(msgs),
        ts: new Date().toISOString(),
        author: args.author,
        kind,
        thread: args.thread ? resolveThread(msgs, args.thread) : null,
        subject: args.subject,
        body: readBody(args),
        refs: args.refs ? String(args.refs).split(',').map((s) => s.trim()).filter(Boolean) : [],
        to: parseTo(args, args.subject),
        resolved: false,
        resolvedBy: null,
      };
      await saveMessage(msg);
      console.log(`posted ${msg.id}${msg.thread ? ` (reply in thread ${msg.thread})` : ''}`);
      break;
    }
    case 'reply': {
      if (!args.id) fail('--id <root-or-message-id> is required');
      if (!args.author) fail('--author is required');
      const root = resolveThread(msgs, args.id);
      if (!root) fail(`unknown message ${args.id}`);
      const msg = {
        id: nextId(msgs),
        ts: new Date().toISOString(),
        author: args.author,
        kind: args.kind ?? 'answer',
        thread: root,
        subject: null,
        body: readBody(args),
        refs: [],
        to: parseTo(args, null),
        resolved: false,
        resolvedBy: null,
      };
      if (!msg.body) fail('a reply needs --body or --body-file');
      await saveMessage(msg);
      console.log(`replied ${msg.id} in thread ${root}`);
      break;
    }
    case 'list': {
      let out = msgs;
      if (args.kind) out = out.filter((m) => m.kind === args.kind);
      if (args.thread) {
        const root = resolveThread(msgs, args.thread);
        out = out.filter((m) => m.id === root || m.thread === root);
      }
      if (args.open) out = out.filter((m) => !m.resolved);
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
        if (!m.resolved && ['question', 'challenge', 'red-flag'].includes(m.kind)) {
          openByRoot.set(m.thread, true);
        }
      }
      let out = roots;
      if (args.open) out = out.filter((m) => openByRoot.has(m.id) || (!m.resolved && ['question', 'challenge', 'red-flag'].includes(m.kind)));
      if (args.to && args.to !== true) {
        const agent = String(args.to).replace(/^@/, '');
        out = out.filter((m) => addressedTo(m, agent) || msgs.some((r) => r.thread === m.id && addressedTo(r, agent)));
      }
      if (args.json) {
        console.log(JSON.stringify(out.map((m) => ({ ...m, replies: counts.get(m.id) ?? 0, open: openByRoot.has(m.id) || (!m.resolved && ['question', 'challenge', 'red-flag'].includes(m.kind)) })), null, 2));
        break;
      }
      if (!out.length) console.log('(no threads)');
      for (const m of out) {
        const open = openByRoot.has(m.id) || (!m.resolved && ['question', 'challenge', 'red-flag'].includes(m.kind));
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
    case 'resolve': {
      const id = args._[0];
      if (!id) fail('resolve needs a message id');
      const m = msgs.find((x) => x.id === id);
      if (!m) fail(`unknown message ${id}`);
      m.resolved = true;
      m.resolvedBy = args.by ?? 'factory';
      m.ts = m.ts; // original timestamp kept
      await saveMessage(m);
      console.log(`resolved ${m.id}`);
      break;
    }
    default:
      fail(`unknown command '${cmd ?? ''}' — see the header of scripts/factory-board.mjs for usage`);
  }
}

function fail(msg) {
  console.error(`factory-board: ${msg}`);
  process.exit(1);
}

main().catch((e) => { console.error(e); process.exit(1); });