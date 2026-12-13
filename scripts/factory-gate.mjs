import { execFileSync } from 'node:child_process';
import { gate, checkpoint } from './board/control.mjs';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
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
} finally {
  g.close();
}
