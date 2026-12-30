#!/usr/bin/env node
/**
 * Galaxy root workspace task runner (add-platform-baseline task 4.1).
 *
 * Discovers workspaces by directory scan (no maintained list, no glob dependency):
 *   - Python workspaces: dirs under services/, agents/, simulators/, packages/,
 *     infra/lambda/ that contain a pyproject.toml marker file.
 *   - TS workspaces: infra/, apps/*, packages/ui-kit, packages/api-clients
 *     that contain a package.json marker file.
 *
 * Marker skip rule: a folder without its marker file is skipped, so scaffolding
 * in progress never breaks the run. New folders are picked up automatically.
 *
 * Per-workspace commands:
 *   Python  lint      -> uv run ruff check .  +  uv run ruff format --check .
 *   Python  typecheck -> uv run mypy --strict src        (skipped when no src/)
 *   Python  test      -> uv run pytest -q                (skipped when no tests/)
 *   TS      <task>    -> npm run <task> --if-present --workspace <dir>
 *
 * Runs every workspace for the requested task (no fail-fast) in parallel with a
 * bounded worker pool (default: min(available CPUs, 8); override with
 * GALAXY_TASK_CONCURRENCY). Aggregates failures, names each failing workspace
 * and echoes its failing lines, and exits 1 if any workspace failed.
 * Usage: node scripts/workspace-tasks.mjs <lint|typecheck|test>
 */
import { readdirSync, existsSync, statSync } from 'node:fs';
import { spawn } from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const TASKS = ['lint', 'typecheck', 'test'];

const task = process.argv[2];
if (!TASKS.includes(task)) {
  console.error(`usage: node scripts/workspace-tasks.mjs <${TASKS.join('|')}>`);
  process.exit(2);
}

const parseConcurrency = () => {
  const raw = process.env.GALAXY_TASK_CONCURRENCY;
  if (raw !== undefined && raw !== '') {
    const parsed = Number.parseInt(raw, 10);
    if (Number.isFinite(parsed) && parsed > 0) return parsed;
  }
  const cpus = os.availableParallelism?.() ?? os.cpus().length ?? 4;
  return Math.max(1, Math.min(cpus, 8));
};
const CONCURRENCY = parseConcurrency();

/** Bounded slot pool: caps all child processes (including pytest chunks) at CONCURRENCY. */
let availableSlots = CONCURRENCY;
const slotWaiters = [];

function acquireSlot() {
  if (availableSlots > 0) {
    availableSlots -= 1;
    return Promise.resolve();
  }
  return new Promise((resolve) => slotWaiters.push(resolve));
}

function releaseSlot() {
  const next = slotWaiters.shift();
  if (next) next();
  else availableSlots += 1;
}

/** Run a command asynchronously; returns { exitCode, output }. Never throws. */
async function run(cmd, args, cwd) {
  await acquireSlot();
  return new Promise((resolve) => {
    let child;
    try {
      child = spawn(cmd, args, { cwd, stdio: ['ignore', 'pipe', 'pipe'] });
    } catch {
      releaseSlot();
      resolve({ exitCode: 127, output: `failed to start ${cmd}\n` });
      return;
    }
    let output = '';
    let settled = false;
    const finish = (exitCode, message) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      releaseSlot();
      resolve({ exitCode, output: `${output}${message ?? ''}` });
    };
    const timer = setTimeout(() => {
      child.kill('SIGKILL');
      finish(124, `\ntimed out after 30m: ${cmd}\n`);
    }, 30 * 60 * 1000);
    child.stdout?.on('data', (chunk) => {
      output += chunk.toString();
    });
    child.stderr?.on('data', (chunk) => {
      output += chunk.toString();
    });
    child.on('error', (err) => {
      finish(127, `failed to start ${cmd}: ${err.message}\n`);
    });
    child.on('close', (code) => {
      finish(code ?? 1, '');
    });
  });
}

/** Lines worth echoing from a failing command's output. */
function failingLines(output) {
  const lines = output.split('\n');
  const interesting = lines
    .filter(
      (line) =>
        /(FAILED|ERROR|Error:|AssertionError|error\[|error TS|\b[EWFIC]\d{3}\b|✗|×|failed|FAIL|Test Files|Tests\s+\d+|timed out)/i.test(
          line,
        ) && !/Not implemented: window\.scrollTo/.test(line),
    )
    .map((line) => `    ${line.trimEnd()}`);
  if (interesting.length > 0) return interesting.slice(0, 40);
  // Fall back to the tail of the output so the failure is never invisible.
  return lines
    .filter((l) => l.trim() !== '')
    .slice(-20)
    .map((line) => `    ${line.trimEnd()}`);
}

// ---------------------------------------------------------------- ordering

/** Directories never worth walking when estimating workspace cost. */
const COST_SKIP_DIRS = new Set([
  'node_modules',
  '.venv',
  'venv',
  '__pycache__',
  '.pytest_cache',
  '.mypy_cache',
  '.ruff_cache',
  '.tox',
  'dist',
  'build',
  'cdk.out',
  '.git',
  'coverage',
  '.hypothesis',
  'test-results',
]);

function fileSizeOrZero(file) {
  try {
    return statSync(file).size;
  } catch {
    return 0;
  }
}

/**
 * Rough relative cost of one workspace for this task: byte size of the files
 * that task executes. Used for longest-processing-time-first scheduling so the
 * long suites (orchestration, project-management, infra jest) start at t=0
 * instead of waiting behind short ones.
 */
function estimateCost(ws) {
  let bytes = 0;
  const walk = (dir, rel) => {
    let entries;
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      if (COST_SKIP_DIRS.has(entry.name)) continue;
      const absolute = path.join(dir, entry.name);
      const relative = rel === '' ? entry.name : `${rel}/${entry.name}`;
      if (entry.isDirectory()) {
        walk(absolute, relative);
        continue;
      }
      if (!entry.isFile()) continue;
      if (task === 'test') {
        const isTest =
          ws.kind === 'python'
            ? relative === 'tests' || relative.startsWith('tests/')
            : /(^|\/)(tests?|__tests__)\//.test(relative) ||
              /\.(test|spec)\.[cm]?[jt]sx?$/.test(entry.name);
        if (!isTest) continue;
      }
      bytes += fileSizeOrZero(absolute);
    }
  };
  walk(ws.dir, '');
  return bytes;
}

// ---------------------------------------------------------------- discovery

function isDir(p) {
  try {
    return existsSync(p) && readdirSync(p) !== undefined;
  } catch {
    return false;
  }
}

/**
 * Python workspaces: services/, agents/, simulators/, packages/ and
 * infra/lambda/ (the standalone custom-resource Lambdas) dirs with a
 * pyproject.toml marker.
 */
function discoverPythonWorkspaces() {
  const found = [];
  for (const parent of ['services', 'agents', 'simulators', 'packages', 'infra/lambda']) {
    const parentDir = path.join(ROOT, parent);
    if (!isDir(parentDir)) continue; // parent absent -> nothing to scan
    for (const entry of readdirSync(parentDir, { withFileTypes: true })) {
      if (!entry.isDirectory()) continue;
      const dir = path.join(parentDir, entry.name);
      if (existsSync(path.join(dir, 'pyproject.toml'))) {
        found.push({ dir, name: `${parent}/${entry.name}` });
      }
      // Folders without the marker file are skipped (marker skip rule).
    }
  }
  return found;
}

/** TS workspaces: infra/, apps/*, packages/ui-kit, packages/api-clients with package.json. */
function discoverTsWorkspaces() {
  const found = [];
  const candidates = [
    { dir: path.join(ROOT, 'infra'), name: 'infra' },
    { dir: path.join(ROOT, 'packages', 'ui-kit'), name: 'packages/ui-kit' },
    { dir: path.join(ROOT, 'packages', 'api-clients'), name: 'packages/api-clients' },
  ];
  const appsDir = path.join(ROOT, 'apps');
  if (isDir(appsDir)) {
    for (const entry of readdirSync(appsDir, { withFileTypes: true })) {
      if (entry.isDirectory()) {
        candidates.push({ dir: path.join(appsDir, entry.name), name: `apps/${entry.name}` });
      }
    }
  }
  for (const { dir, name } of candidates) {
    if (existsSync(path.join(dir, 'package.json'))) found.push({ dir, name });
    // Marker skip rule: no package.json -> skipped.
  }
  return found;
}

// ------------------------------------------------------------- task runners

async function runPythonWorkspace(ws) {
  const steps = [];
  if (task === 'lint') {
    steps.push({
      label: 'ruff check',
      cmd: 'uv',
      args: ['run', '--frozen', 'ruff', 'check', '.'],
    });
    steps.push({
      label: 'ruff format --check',
      cmd: 'uv',
      args: ['run', '--frozen', 'ruff', 'format', '--check', '.'],
    });
  } else if (task === 'typecheck') {
    if (existsSync(path.join(ws.dir, 'src'))) {
      steps.push({
        label: 'mypy --strict src',
        cmd: 'uv',
        args: ['run', '--frozen', 'mypy', '--strict', 'src'],
      });
    } else {
      return { status: 'skip', detail: 'no src/ directory' };
    }
  } else if (task === 'test') {
    if (existsSync(path.join(ws.dir, 'tests'))) {
      steps.push({
        label: 'pytest',
        cmd: 'uv',
        args: ['run', '--frozen', 'pytest', '-q', '-p', 'no:cacheprovider'],
      });
    } else {
      return { status: 'skip', detail: 'no tests/ directory' };
    }
  }

  // Steps within one workspace are independent (e.g. ruff check + format);
  // the global slot pool bounds total child processes at CONCURRENCY.
  const outcomes = await Promise.all(
    steps.map((step) => run(step.cmd, step.args, ws.dir)),
  );
  const failures = [];
  outcomes.forEach((outcome, index) => {
    if (outcome.exitCode !== 0) {
      failures.push({
        step: steps[index].label,
        exitCode: outcome.exitCode,
        output: outcome.output,
      });
    }
  });
  if (failures.length > 0) return { status: 'fail', failures };
  const detail = task === 'test' ? 'pytest' : steps.map((s) => s.label).join(', ');
  return { status: 'pass', detail };
}

async function runTsWorkspace(ws) {
  // --if-present: workspaces that have not defined the task yet are skipped, not failed.
  const { exitCode, output } = await run(
    'npm',
    ['run', task, '--if-present', '--workspace', ws.name],
    ROOT,
  );
  if (/is missing from|no script named/i.test(output) && exitCode === 0) {
    return { status: 'skip', detail: 'no such script (--if-present)' };
  }
  if (exitCode !== 0) return { status: 'fail', failures: [{ step: `npm run ${task}`, exitCode, output }] };
  return { status: 'pass', detail: `npm run ${task}` };
}

// --------------------------------------------------------------------- main

const pyWorkspaces = discoverPythonWorkspaces();
const tsWorkspaces = discoverTsWorkspaces();
const workspaces = [
  ...pyWorkspaces.map((ws) => ({ ...ws, kind: 'python' })),
  ...tsWorkspaces.map((ws) => ({ ...ws, kind: 'ts' })),
];

if (workspaces.length === 0) {
  console.log(`no workspaces discovered for task '${task}' — nothing to do`);
  process.exit(0);
}

// Longest-processing-time-first: the slowest workspace starts immediately, so
// the bounded pool's tail is the single longest suite rather than that suite
// starting late after short ones.
for (const ws of workspaces) ws.cost = estimateCost(ws);
workspaces.sort((a, b) => b.cost - a.cost);

console.log(
  `running '${task}' across ${workspaces.length} workspace(s) ` +
    `(no fail-fast, ${CONCURRENCY} parallel)`,
);
console.log('');

const results = new Array(workspaces.length);
let nextIndex = 0;

async function worker() {
  for (;;) {
    const index = nextIndex++;
    if (index >= workspaces.length) return;
    const ws = workspaces[index];
    const startedAt = Date.now();
    const result = ws.kind === 'python' ? await runPythonWorkspace(ws) : await runTsWorkspace(ws);
    const elapsedS = ((Date.now() - startedAt) / 1000).toFixed(1);
    results[index] = { ...ws, ...result };
    if (result.status === 'pass') {
      console.log(`▶ ${ws.name} (${ws.kind}) ... PASS (${result.detail}) [${elapsedS}s]`);
    } else if (result.status === 'skip') {
      console.log(`▶ ${ws.name} (${ws.kind}) ... SKIP (${result.detail}) [${elapsedS}s]`);
    } else {
      console.log(`▶ ${ws.name} (${ws.kind}) ... FAIL [${elapsedS}s]`);
    }
  }
}

await Promise.all(Array.from({ length: Math.min(CONCURRENCY, workspaces.length) }, worker));

const failed = results.filter((r) => r.status === 'fail');
console.log('');
if (failed.length === 0) {
  console.log(`all ${results.length} workspace(s) passed '${task}'`);
  process.exit(0);
}

console.log(`${failed.length} of ${results.length} workspace(s) FAILED '${task}':\n`);
for (const f of failed) {
  console.log(`✗ ${f.name} (${f.kind})`);
  for (const failure of f.failures) {
    console.log(`  step: ${failure.step} (exit ${failure.exitCode})`);
    for (const line of failingLines(failure.output)) console.log(line);
  }
  console.log('');
}
console.log(`'${task}' failed in: ${failed.map((f) => f.name).join(', ')}`);
process.exit(1);
