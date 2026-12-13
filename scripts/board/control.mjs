import { DatabaseSync } from 'node:sqlite';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const valid = (value) => typeof value === 'string' && /^[a-z0-9][a-z0-9_-]{0,119}$/i.test(value);
const fresh = (r) => Date.now() - r.time < 60000;
const limit = (stage) => ({ test: 3, 'review-security': 2, 'review-code': 2 })[stage] || 0;
export function actions(r) {
  if (!fresh(r) || r.pending || r.dispatch) return [];
  if (r.state === 'paused') return ['resume'];
  if (r.state === 'running') return ['pause'];
  if (r.state === 'failed' && r.attempt <= limit(r.stage)) return ['retry'];
  return [];
}

// One private local ledger per checkout. A transaction covers both the
// capability revision and its receipt; no authority comes from a board post.
export function gate(dir) {
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const db = new DatabaseSync(join(dir, 'controls.sqlite'));
  db.exec(`PRAGMA busy_timeout=2500;
    CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,data TEXT);
    CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY,data TEXT)`);
  const get = (table, id) =>
    JSON.parse(String(db.prepare(`SELECT data FROM ${table} WHERE id=?`).get(id)?.data || 'null'));
  const put = (table, id, obj) =>
    db.prepare(`INSERT OR REPLACE INTO ${table} VALUES(?,?)`).run(id, JSON.stringify(obj));
  const list = (table) =>
    db
      .prepare(`SELECT data FROM ${table} ORDER BY rowid DESC`)
      .all()
      .map((r) => JSON.parse(String(r.data)));
  function atomic(fn) {
    db.exec('BEGIN IMMEDIATE');
    try {
      const result = fn();
      db.exec('COMMIT');
      return result;
    } catch (e) {
      db.exec('ROLLBACK');
      throw e;
    }
  }
  function request(b) {
    if (
      ![b.run, b.change, b.stage, b.requestId].every(valid) ||
      !['pause', 'resume', 'retry'].includes(b.action) ||
      !Number.isSafeInteger(b.attempt) ||
      !Number.isSafeInteger(b.revision)
    )
      throw Error('invalid');
    return atomic(() => {
      const { run, change, stage, attempt, revision, action, requestId } = b;
      const intent = { run, change, stage, attempt, revision, action, requestId };
      const old = get('receipts', requestId);
      if (old) {
        if (!Object.keys(intent).every((k) => intent[k] === old[k])) throw Error('conflict');
        return old;
      }
      const r = get('runs', run);
      const allowed =
        r && ['change', 'stage', 'attempt', 'revision'].every((k) => r[k] === b[k]) && actions(r).includes(action);
      const receipt = {
        ...intent,
        operator: 'human',
        time: Date.now(),
        status: allowed ? 'requested' : 'rejected',
        reason: undefined,
      };
      if (allowed) {
        r.pending = requestId;
        put('runs', run, r);
      } else receipt.reason = !r || !fresh(r) ? 'Runner unavailable' : 'Stale or ineligible action';
      put('receipts', requestId, receipt);
      return receipt;
    });
  }
  function signal(run, op, fields = {}) {
    if (!valid(run)) throw Error('invalid');
    return atomic(() => {
      let r = get('runs', run);
      if (op === 'start') {
        if (![fields.change, fields.stage, fields.agent].every(valid)) throw Error('invalid');
        if (r) throw Error('conflict');
        r = {
          run,
          change: fields.change,
          stage: fields.stage,
          agent: fields.agent,
          state: 'running',
          revision: 1,
          attempt: 1,
          started: Date.now(),
        };
      } else if (!r) throw Error('missing');
      else if (op === 'checkpoint') {
        if (r.pending) {
          const receipt = get('receipts', r.pending);
          const { action } = receipt;
          delete r.pending;
          if (!actions(r).includes(action) || receipt.revision !== r.revision) {
            receipt.status = 'rejected';
            receipt.reason = 'Expired capability';
          } else {
            r.revision++;
            r.state = action === 'pause' ? 'paused' : 'running';
            if (action === 'retry') {
              r.attempt++;
              r.started = Date.now();
              r.dispatch = receipt.requestId;
            }
            receipt.status = 'acknowledged';
            receipt.consumed = Date.now();
          }
          put('receipts', receipt.requestId, receipt);
        }
      } else if (op === 'dispatched') {
        if (!r.dispatch || fields.id !== r.dispatch || !fresh(r)) throw Error('conflict');
        const receipt = get('receipts', r.dispatch);
        receipt.status = 'dispatched';
        receipt.reference = `${run}:${r.attempt}`;
        put('receipts', r.dispatch, receipt);
        delete r.dispatch;
      } else if (op === 'failed' || op === 'complete') {
        if (r.pending || r.state === 'paused' || r.dispatch || r.state === 'complete') throw Error('conflict');
        r.state = op;
        r.revision++;
      } else if (op !== 'heartbeat') throw Error('invalid');
      if (op === 'heartbeat' && r.state === 'complete') return r;
      r.time = Date.now();
      put('runs', run, r);
      return r;
    });
  }
  function snapshot() {
    const runs = list('runs').map((r) => ({ ...r, actions: actions(r), stale: !fresh(r) && r.state !== 'complete' }));
    const receipts = list('receipts').map((a) =>
      a.status === 'requested' && runs.find((r) => r.run === a.run)?.stale ? { ...a, status: 'indeterminate' } : a,
    );
    return { runs, receipts };
  }
  return { request, signal, snapshot, close: () => db.close() };
}

export async function checkpoint(g, run, wait = sleep) {
  let r = g.signal(run, 'checkpoint');
  while (r.state === 'paused' || (r.state === 'failed' && actions(r).includes('retry'))) {
    await wait(1000);
    r = g.signal(run, 'checkpoint');
  }
  return r;
}
