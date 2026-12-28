import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { mkdtemp, mkdir, readFile, writeFile, rm, realpath, glob } from 'node:fs/promises';
import { tmpdir, homedir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { board } from '../../scripts/board-ui.mjs';
import f from './intake.json' with { type: 'json' };

// Use the installed headless Chromium via its private pipe. No remote port or
// persistent user profile is opened, and writes only target the disposable repo.
async function chromium(t, dir) {
  const bins = await Array.fromAsync(
    glob(
      `${homedir()}/Library/Caches/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell`,
    ),
  );
  const proc = spawn(
    process.env.CHROME_BIN || bins.sort().at(-1),
    ['--remote-debugging-pipe', '--user-data-dir=' + dir, '--headless', '--disable-gpu'],
    { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'] },
  );
  t.after(async () => {
    if (proc.exitCode !== null) return;
    proc.kill();
    // A wedged browser may ignore SIGTERM; never let cleanup hang the suite.
    const force = setTimeout(() => proc.kill('SIGKILL'), 2000);
    await once(proc, 'exit');
    clearTimeout(force);
  });
  const callbacks = new Map(),
    errors = [];
  let buf = '',
    seq = 0,
    sessionId;
  const output = /** @type {import('node:stream').Readable} */ (proc.stdio[4]);
  const input = /** @type {import('node:stream').Writable} */ (proc.stdio[3]);
  output.setEncoding('utf8').on('data', (s) => {
    const messages = (buf + s).split('\0');
    buf = messages.pop();
    for (const line of messages) {
      const m = JSON.parse(line);
      if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails.exception?.description);
      if (m.method === 'Page.javascriptDialogOpening') void call('Page.handleJavaScriptDialog', { accept: true });
      if (m.id) {
        callbacks.get(m.id)?.(m);
        callbacks.delete(m.id);
      }
    }
  });
  const call = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const id = ++seq;
      const timer = setTimeout(() => {
        callbacks.delete(id);
        reject(Error(`Chromium did not answer ${method} within 15s`));
      }, 15000);
      callbacks.set(id, (m) => {
        clearTimeout(timer);
        if (m.error) reject(Error(m.error.message));
        else resolve(m.result);
      });
      input.write(JSON.stringify({ method, params, id, sessionId }) + '\0');
    });
  const { targetId } = await call('Target.createTarget', { url: 'about:blank' });
  sessionId = (await call('Target.attachToTarget', { targetId, flatten: true })).sessionId;
  await call('Runtime.enable');
  await call('Page.enable');
  const evaluate = async (expression) => {
    const result = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (result.exceptionDetails) throw Error(result.exceptionDetails.exception.description);
    return result.result.value;
  };
  async function until(condition) {
    const end = Date.now() + 9000;
    while (Date.now() < end) {
      if (errors.length) throw Error(errors.join('\n'));
      if (await evaluate(condition)) return;
      await delay(50);
    }
    assert.fail(condition + ' · ' + (await evaluate('document.body.innerText.slice(0,400)')));
  }
  return { call, evaluate, until, errors };
}

test(
  'Desktop and mobile command center, recovery, telemetry and operator round trip',
  { timeout: 60000 },
  async (t) => {
    const base = await realpath(await mkdtemp(join(tmpdir(), 'cc-')));
    t.after(() => rm(base, { recursive: true, force: true }));
    const { call, evaluate, until, errors } = await chromium(t, join(base, 'browser'));
    const root = join(base, 'repo');
    await mkdir(root);
    const git = (...args) => execFileSync('git', args, { cwd: root, stdio: 'ignore' });
    git('init');
    git('-c', 'user.name=test', '-c', 'user.email=test@localhost', 'commit', '--allow-empty', '-m', 'init');
    const messages = join(root, '.opencode/board/messages');
    const log = join(root, 'openspec/changes', f.id, 'factory');
    const roads = join(root, 'docs/roadmap');
    for (const dir of [messages, log, roads]) await mkdir(dir, { recursive: true });
    await writeFile(join(log, 'log.md'), f.log);
    await writeFile(join(messages, 'm-1439.json'), JSON.stringify(f.message));
    await writeFile(
      join(roads, 'demo.md'),
      Array.from(
        { length: 40 },
        (_, i) => `| ${i + 1} | ${i ? 'change-' + i : f.id} | ${i} | cap | ${i || '-'} | demo | planned |`,
      ).join('\n'),
    );
    const cli = (...args) =>
      JSON.parse(
        execFileSync(
          process.execPath,
          [join(import.meta.dirname, '../../scripts/factory-gate.mjs'), args[0], 'demo', ...args.slice(1)],
          { cwd: root, encoding: 'utf8', stdio: 'pipe' },
        ),
      );
    cli('start', f.id, 'test', 'test-engineer');
    const server = board(
      root,
      async () => ({
        observations: [
          {
            trace: 'test',
            id: 'a',
            name: 'test-engineer',
            type: 'AGENT',
            change: f.id,
            stage: 'test',
            start: Date.now() - 500,
            end: Date.now(),
          },
        ],
        asOf: Date.now(),
      }),
      async () => ({
        etag: '"demo"',
        time: Date.now(),
        result: {
          live: true,
          partial: false,
          sessions: [
            {
              key: 'abc123',
              scope: 'Factory child',
              role: 'test-engineer',
              model: 'local/demo',
              updated: Date.now(),
              state: 'Running',
              input: 1000000,
              output: 0,
              reasoning: 0,
              read: 0,
              write: 0,
              cost: 0,
            },
          ],
        },
      }),
    );
    await new Promise((r) => server.listen(0, '127.0.0.1', () => r(undefined)));
    t.after(() => {
      server.closeAllConnections();
      server.close();
    });
    const address = /** @type {import('node:net').AddressInfo} */ (server.address());
    const path = `http://127.0.0.1:${address.port}/`;
    const waitText = (text) => until(`document.body?.innerText.includes(${JSON.stringify(text)})`);
    const navigate = async (hash, text) => {
      await evaluate(`location.hash=${JSON.stringify(hash)}`);
      await waitText(text);
    };
    const click = async (selector) => {
      const element = `document.querySelector(${JSON.stringify(selector)})`;
      await until(`!!${element}`);
      await evaluate(`${element}.click()`);
    };
    await call('Profiler.enable');
    await call('Profiler.startPreciseCoverage', { callCount: true, detailed: true });
    await call('Page.navigate', { url: path });
    await waitText('Verifying');
    assert.match(
      await evaluate(`document.querySelector('.hero').innerText`),
      /Verifying[\s\S]*Intake routing and agreement/,
      'Overview shows the pending-verification state for the change',
    );
    await click('.hero .btn');
    await waitText('Collect final test report');
    const summary = await evaluate(`document.getElementById('view').innerText`);
    assert.match(summary, /Verifying/, 'change detail shows the pending-verification state');
    assert.match(summary, /final test round/, 'change detail links the outstanding-verification request');
    assert.match(summary, /Last report: devops-engineer/, 'last reporter is shown as the last report, not as assigned');
    await navigate(`change/${f.id}/dependencies`, 'Downstream');
    await navigate(`change/${f.id}/evidence`, 'Related threads');
    await click('a[href^="#thread/"]');
    await waitText('Reply to m-1439');
    await evaluate(
      `const field=document.querySelector('textarea');field.value='keep me';field.focus();field.dispatchEvent(new Event('input',{bubbles:true}))`,
    );
    await call('Network.enable');
    await call('Network.emulateNetworkConditions', {
      offline: true,
      latency: 0,
      downloadThroughput: -1,
      uploadThroughput: -1,
    });
    await waitText('Stale');
    await call('Network.emulateNetworkConditions', {
      offline: false,
      latency: 0,
      downloadThroughput: -1,
      uploadThroughput: -1,
    });
    await writeFile(
      join(messages, 'm-1440.json'),
      JSON.stringify({ ...f.message, id: 'm-1440', subject: 'another status' }),
    );
    await until(`document.querySelector('#fresh').className==='green'`);
    assert.equal(await evaluate('document.activeElement.value'), 'keep me');
    await click('form button');
    await waitText('keep me');
    await navigate('kanban', 'Ready to start');
    await navigate('plan/roadmaps/demo', 'Change 1');
    await navigate('plan/timeline', 'Earliest starts');
    await evaluate(`document.querySelector('.scroll').scrollTop=280`);
    await writeFile(
      join(messages, 'm-1500.json'),
      JSON.stringify({ ...f.message, id: 'm-1500', subject: 'fresh status' }),
    );
    const old = await evaluate(`document.querySelector('#fresh').textContent`);
    await until(`document.querySelector('#fresh').textContent!==${JSON.stringify(old)}`);
    assert.equal(await evaluate(`document.querySelector('.scroll').scrollTop`), 280);
    await navigate('plan/forecast', 'Earliest modeled finish');
    await navigate('plan/critical', 'Longest remaining chain');
    await navigate('change/' + f.id + '/history', 'Stage reports');
    const history = await evaluate(`document.getElementById('view').innerText`);
    assert.match(history, /deploy · devops-engineer/, 'history keeps the deploy report');
    assert.match(history, /PASS/, 'history keeps the last formal verdict PASS');
    await navigate('threads', 'All worktrees');
    await navigate('insights/cost', 'Usage by change');
    await waitText('local/demo');
    await click('details:has(form[data-rates]) summary');
    await evaluate(`document.querySelector('form[data-rates] input[name=input]').value='1.25'`);
    await click('form[data-rates] button');
    await waitText('Estimated $1.2500');
    await waitText('Unavailable');
    await navigate('insights/traces', 'Factory traces');
    await click('a[href^="#trace/"]');
    await waitText('Observation waterfall');
    await navigate('agents', 'Runner activity');
    await waitText('Live OpenCode sessions');
    await waitText('Session history');
    await click('a[href="#run/demo"]');
    await waitText('Pause');
    await click('[data-action="pause"]');
    await waitText('requested');
    assert.equal(cli('checkpoint').state, 'paused');
    await waitText('Resume');
    await click('[data-action="resume"]');
    await waitText('Awaiting acknowledgement');
    assert.equal(cli('checkpoint').state, 'running');
    cli('failed');
    await waitText('Retry');
    await click('[data-action="retry"]');
    await waitText('Awaiting acknowledgement');
    const retry = cli('checkpoint');
    assert.equal(retry.attempt, 2);
    cli('dispatched', retry.dispatch);
    assert.throws(() => cli('dispatched', retry.dispatch));
    cli('complete');
    await waitText('dispatched');
    // validate-spec-2: Scenario 'Verification follows deployment' — a deploy PASS
    // with final tests outstanding must show pending verification in all six
    // views (Overview, Kanban, Project Plan, Threads, Agents, Insights).
    const pendingViews = [
      ['Overview', 'overview', 'Delivery overview', 'Intake routing and agreement'],
      ['Kanban', 'kanban', 'Board', 'Intake routing and agreement'],
      ['Project Plan', 'plan/roadmaps/demo', 'Change 1', 'Intake routing and agreement'],
      ['Threads', 'threads', 'All worktrees', f.id],
      ['Agents', 'agents', 'Runner activity', 'Intake routing and agreement'],
      ['Insights', 'insights/traces', 'Factory traces', 'Intake routing and agreement'],
    ];
    const missing = [];
    for (const [view, hash, marker, name] of pendingViews) {
      await navigate(hash, marker);
      const shown = await evaluate(`(() => {
        const text = document.getElementById('view').innerText;
        return { pending: text.includes('Verifying'), named: text.includes(${JSON.stringify(name)}) };
      })()`);
      if (!shown.named) missing.push(`${view} does not name ${name}`);
      if (!shown.pending) missing.push(`${view} does not show verification pending (Verifying)`);
    }
    assert.deepEqual(
      missing,
      [],
      `pending verification must be visible in every view: ${missing.join('; ')}`,
    );
    await call('Emulation.setDeviceMetricsOverride', { width: 375, height: 760, mobile: true, deviceScaleFactor: 1 });
    for (const [hash, text] of [
      ['overview', 'Delivery overview'],
      ['plan', 'Roadmaps'],
      ['kanban', 'Board'],
      ['threads', 'New thread'],
      ['agents', 'Agent workload'],
      ['insights', 'First pass'],
      ['search', 'Intake routing'],
    ]) {
      await navigate(hash, text);
      assert.equal(await evaluate('document.documentElement.scrollWidth'), 375, hash);
    }
    assert.deepEqual(errors, []);
    const { result } = await call('Profiler.takePreciseCoverage');
    const app = result.find((s) => s.url.endsWith('/app.mjs'));
    const source = await readFile(join(import.meta.dirname, '../../scripts/board/app.mjs'), 'utf8');
    const covered = new Uint8Array(source.length);
    for (const range of app.functions
      .flatMap((fn) => fn.ranges)
      .sort((a, b) => b.endOffset - b.startOffset - (a.endOffset - a.startOffset))) {
      covered.fill(Number(range.count > 0), range.startOffset, range.endOffset);
    }
    let offset = 0,
      hit = 0,
      total = 0;
    for (const line of source.split('\n')) {
      if (line.trim()) {
        total++;
        if (covered[offset + line.search(/\S/)]) hit++;
      }
      offset += line.length + 1;
    }
    t.diagnostic(`Chromium app.mjs coverage: ${hit}/${total} nonblank lines`);
    assert.ok(hit / total >= 0.8);
  },
);
