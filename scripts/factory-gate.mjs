import { execFileSync } from 'node:child_process';
import { gate, checkpoint } from './board/control.mjs';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
const ERRORS = {
  invalid:
    'Invalid arguments: run, change, stage and agent must match ^[a-z0-9][a-z0-9_-]{0,119}$ (use "intake" as the change before a change id exists)',
  conflict:
    'Conflicting transition: the run already exists, or the transition is not allowed in its current state. Run `checkpoint <run>` to read it.',
  missing: 'Unknown run id. Start it first with `start <run> <change> <stage> <agent>`.',
};
const [op, run, change, stage, agent] = process.argv.slice(2);
const dir = execFileSync('git', ['rev-parse', '--absolute-git-dir'], { encoding: 'utf8' }).trim();
const g = gate(join(dir, 'factory-board'));
try {
  if (op === 'watch') {
    // Bounded lease: a lost factory session cannot advertise availability forever.
    const deadline = Date.now() + 15 * 60000;
    while (Date.now() < deadline) {
      const current = g.signal(run, 'heartbeat');
      if (current.state !== 'running') break;
      await sleep(15000);
    }
  }
  const result =
    op === 'wait'
      ? await checkpoint(g, run)
      : op === 'watch'
        ? { run, watch: 'ended' }
        : g.signal(run, op, { change, stage, agent, id: change });
  console.log(JSON.stringify(result));
} catch (e) {
  if (!ERRORS[e.message]) throw e;
  console.log(JSON.stringify({ run, error: e.message, message: ERRORS[e.message] }));
  process.exitCode = 1;
} finally {
  g.close();
}
