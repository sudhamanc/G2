#!/usr/bin/env node
/**
 * Galaxy dev release: the one command the software factory may run without a
 * person (`deployment` in .factory/config.json).
 *
 *   node scripts/release.mjs preview  --target=dev   read-only: what would change
 *   node scripts/release.mjs apply    --target=dev   check, deploy, smoke test
 *   node scripts/release.mjs teardown --target=dev   delete dev (a person, in a terminal)
 *
 * `apply` stops before touching dev when:
 *   - the AWS session has expired;
 *   - the checkout has uncommitted product changes, or lacks origin/main;
 *   - dev runs a commit this checkout does not contain (it would undo that work);
 *   - a live resource or a whole live stack would be deleted;
 *   - a new resource has a standing charge (AGENTS.md §7 needs an ADR for those).
 * Then, for each changed stack, it creates a CloudFormation change set and
 * executes it only if nothing live would be deleted or replaced.
 *
 * Exit codes: 0 released (or nothing to do), 1 deploy or smoke failure,
 * 2 usage, 3 stopped by a safety check (a person or a merge must resolve it).
 */
import { execFile, spawn } from 'node:child_process';
import { closeSync, existsSync, mkdirSync, openSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { createInterface } from 'node:readline/promises';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';

const execFileP = promisify(execFile);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const INFRA = path.join(ROOT, 'infra');
const CDK = path.join(ROOT, 'node_modules', '.bin', 'cdk');
const PROFILE = 'aws-toolkit';
const REGION = 'us-east-2';
const PREFIX = 'Galaxy-dev-';
const ENV = { ...process.env, AWS_PROFILE: PROFILE, AWS_REGION: REGION, AWS_DEFAULT_REGION: REGION, AWS_PAGER: '' };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
/** Stacks in one dependency wave that deploy at once (override: GALAXY_DEPLOY_CONCURRENCY). */
const DEPLOY_CONCURRENCY = (() => {
  const parsed = Number.parseInt(process.env.GALAXY_DEPLOY_CONCURRENCY ?? '', 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 4;
})();

/** A safety check refused the release. */
export class Stop extends Error {}

// Published versions are immutable snapshots: every code change makes a new
// one under a new logical id. API deployments work the same way.
const CHURN = new Set(['AWS::Lambda::Version', 'AWS::ApiGatewayV2::Deployment', 'AWS::ApiGateway::Deployment', 'AWS::CDK::Metadata']);

// For these, even a "maybe" replacement can lose data or break every client.
const STATEFUL = new Set([
  'AWS::DSQL::Cluster', 'AWS::DynamoDB::Table', 'AWS::DynamoDB::GlobalTable', 'AWS::S3::Bucket', 'AWS::Cognito::UserPool',
  'AWS::Cognito::UserPoolClient', 'AWS::SecretsManager::Secret', 'AWS::SQS::Queue', 'AWS::Events::EventBus',
  'AWS::VerifiedPermissions::PolicyStore', 'AWS::KMS::Key', 'AWS::SSM::Parameter', 'AWS::ApiGatewayV2::Api',
]);

const STANDING_COST = [
  /^AWS::EC2::(NatGateway|Instance|VPCEndpoint|EIP|TransitGateway|VPNConnection|ClientVpnEndpoint)/,
  /^AWS::(RDS|ElastiCache|MemoryDB|Neptune|Redshift|DocDB|DAX|EKS|MSK|AmazonMQ|Kinesis|KinesisFirehose|OpenSearchService|OpenSearchServerless|Elasticsearch|ElasticLoadBalancing|ElasticLoadBalancingV2|SageMaker|AppRunner|GlobalAccelerator|WAFv2|WAFRegional|FSx|EFS|Lightsail)::/,
  /^AWS::ECS::(Service|CapacityProvider)/,
  /^AWS::(AutoScaling::AutoScalingGroup|KMS::Key|Route53::HostedZone)$/,
];

/** Compare one live template with its new version. `live` is null for a new stack. */
export function compareStack(stack, live, next) {
  const before = live?.Resources ?? {};
  const after = next.Resources ?? {};
  const removed = [], costly = [];
  for (const [id, r] of Object.entries(before)) {
    if (CHURN.has(r.Type)) continue;
    if (!after[id]) removed.push(`${stack}: ${id} (${r.Type})`);
    else if (after[id].Type !== r.Type) removed.push(`${stack}: ${id} (${r.Type} becomes ${after[id].Type})`);
  }
  for (const [id, r] of Object.entries(after))
    if (before[id]?.Type !== r.Type && STANDING_COST.some((p) => p.test(r.Type))) costly.push(`${stack}: ${id} (${r.Type})`);
  return { stack, isNew: !live, changed: !live || !same(live, next), removed, costly };
}

function same(a, b) {
  const canonical = (v) =>
    Array.isArray(v) ? v.map(canonical)
    : v && typeof v === 'object' ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, canonical(v[k])]))
    : v;
  // The metadata resource only records which CDK constructs were used.
  const strip = (t) => ({
    ...t, Resources: Object.fromEntries(Object.entries(t.Resources ?? {}).filter(([, r]) => r.Type !== 'AWS::CDK::Metadata')),
  });
  return JSON.stringify(canonical(strip(a))) === JSON.stringify(canonical(strip(b)));
}

/** Classify a CloudFormation stack status while waiting for a release deploy. */
export function stackOutcome(isNew, status) {
  if (isNew) {
    if (status === 'CREATE_COMPLETE') return 'done';
    if (status === 'CREATE_FAILED' || status === 'ROLLBACK_COMPLETE' || status === 'ROLLBACK_FAILED') return 'failed';
    return 'wait';
  }
  if (status === 'UPDATE_COMPLETE') return 'done';
  if (status === 'UPDATE_FAILED' || status === 'UPDATE_ROLLBACK_COMPLETE' || status === 'UPDATE_ROLLBACK_FAILED'
    || status === 'ROLLBACK_COMPLETE' || status === 'ROLLBACK_FAILED') return 'failed';
  return 'wait';
}

/** Live resources a CloudFormation change set would delete or replace. */
export function unsafeChanges(stack, changes) {
  const out = [];
  for (const { ResourceChange: c } of changes) {
    if (!c || CHURN.has(c.ResourceType)) continue;
    const name = `${stack}: ${c.LogicalResourceId} (${c.ResourceType})`;
    // A custom resource holds nothing itself. It reruns its handler, such as a migration.
    const custom = /^(Custom::|AWS::CloudFormation::CustomResource$)/.test(c.ResourceType);
    if (c.Action === 'Remove') out.push(name + ' would be deleted');
    else if (c.Action === 'Dynamic') out.push(name + ' has an undetermined change');
    else if (c.Action === 'Modify' && !custom && c.Replacement === 'True') out.push(name + ' would be replaced');
    else if (c.Action === 'Modify' && c.Replacement === 'Conditional' && STATEFUL.has(c.ResourceType)) out.push(name + ' might be replaced');
  }
  return out;
}

// Factory records move while a release runs and are never deployed.
const RECORDS = ['openspec/', '.opencode/board/', '.opencode/agents/', 'docs/'];
/** Product files with uncommitted changes, from `git status --porcelain -z`. */
export function dirtyFiles(porcelain) {
  const entries = porcelain.split('\0');
  const files = [];
  for (let i = 0; i < entries.length; i++) {
    if (!entries[i]) continue;
    files.push(entries[i].slice(3));
    if (/[RC]/.test(entries[i].slice(0, 2))) files.push(entries[++i]);
  }
  return files.filter((f) => !RECORDS.some((dir) => f.startsWith(dir)));
}

export function parseArgs(argv) {
  const [action, target, ...rest] = argv;
  if (!['preview', 'apply', 'teardown'].includes(action) || target !== '--target=dev' || rest.length)
    throw Object.assign(Error('Usage: node scripts/release.mjs preview|apply|teardown --target=dev'), { usage: true });
  return action;
}

async function capture(file, args, cwd = ROOT) {
  const { stdout } = await execFileP(file, args, { cwd, env: ENV, encoding: 'utf8', maxBuffer: 256 * 1024 * 1024 });
  return stdout;
}
const git = async (...args) => (await capture('git', args)).trim();
const aws = async (...args) => {
  const out = await capture('aws', [...args, '--profile', PROFILE, '--region', REGION, '--output', 'json']);
  return out.trim() ? JSON.parse(out) : null;
};
const contains = (commit) => git('merge-base', '--is-ancestor', commit, 'HEAD').then(() => true, () => false);

function run(file, args, cwd = ROOT) {
  return new Promise((done, fail) => {
    const child = spawn(file, args, { cwd, env: ENV, stdio: ['ignore', 'inherit', 'inherit'] });
    child.on('error', fail);
    child.on('exit', (code) => (code === 0 ? done() : fail(Error(`${path.basename(file)} ${args[0]} exited with ${code}`))));
  });
}

async function pool(items, limit, fn) {
  const results = [];
  let next = 0;
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (next < items.length) { const i = next++; results[i] = await fn(items[i]); }
  }));
  return results;
}

async function login() {
  try {
    await aws('sts', 'get-caller-identity');
  } catch (e) {
    throw new Stop(`No valid AWS session. A person must run: aws login --profile ${PROFILE}\n${String(e.stderr ?? '').trim()}`);
  }
}

/** Shared by every worktree, so parallel features see each other's releases. */
async function stateFile(name) {
  return path.join(path.resolve(ROOT, await git('rev-parse', '--git-common-dir')), name);
}

/**
 * Installed packages whose version is not the locked one. Both arguments are the
 * `packages` of a lock file: the project's, and npm's record in node_modules.
 */
export function unlockedPackages(locked, installed) {
  return Object.entries(installed)
    .filter(([name, p]) => p.version && locked[name]?.version && locked[name].version !== p.version)
    .map(([name, p]) => `${name.replace(/^.*node_modules\//, '')} ${p.version} (locked ${locked[name].version})`);
}

async function checkSource() {
  await git('fetch', '--quiet', 'origin', 'main');
  const problems = [];
  const dirty = dirtyFiles(await capture('git', ['status', '--porcelain', '-z', '--untracked-files=all']));
  if (dirty.length) problems.push(`Commit these first, so the release can be traced: ${dirty.slice(0, 10).join(', ')}${dirty.length > 10 ? ` and ${dirty.length - 10} more` : ''}`);
  if (!(await contains('origin/main'))) problems.push('This branch is behind origin/main. Merge main first, or the release undoes merged work.');
  const packages = (name) => JSON.parse(readFileSync(path.join(ROOT, name), 'utf8')).packages;
  const installed = 'node_modules/.package-lock.json';
  const drift = existsSync(path.join(ROOT, installed)) ? unlockedPackages(packages('package-lock.json'), packages(installed)) : ['nothing is installed'];
  if (drift.length) problems.push(`Installed packages differ from package-lock.json: ${drift.slice(0, 5).join(', ')}${drift.length > 5 ? ` and ${drift.length - 5} more` : ''}. Run \`npm ci --ignore-scripts\`, then test again.`);
  const file = await stateFile('galaxy-dev-release.json');
  if (existsSync(file)) {
    const last = JSON.parse(readFileSync(file, 'utf8'));
    if (!(await contains(last.commit)))
      problems.push(`Dev runs ${last.commit.slice(0, 8)} from ${last.branch}, which this branch does not contain. Merge that feature to main, then merge main here.`);
  }
  return problems;
}

/** Parse a template body as CloudFormation returns it (a JSON string or an object). */
export function parseTemplateBody(body) {
  return typeof body === 'string' ? JSON.parse(body) : body;
}

async function plan(out) {
  console.log('Building the web apps...');
  // The two SPAs are independent; build them concurrently to halve the
  // typecheck+Vite build wall time.
  await Promise.all([
    run('npm', ['run', 'build', '-w', '@galaxy/studio']),
    run('npm', ['run', 'build', '-w', '@galaxy/project-portal']),
  ]);
  console.log('Synthesizing the stacks...');
  await run(CDK, ['synth', '--quiet', '--profile', PROFILE, '--output', out], INFRA);
  pruneAssets(out);
  const manifest = JSON.parse(readFileSync(path.join(out, 'manifest.json'), 'utf8'));
  const next = new Map();
  for (const a of Object.values(manifest.artifacts)) {
    if (a.type !== 'aws:cloudformation:stack') continue;
    const file = a.properties.templateFile;
    next.set(a.properties.stackName ?? file.replace(/\.template\.json$/, ''), JSON.parse(readFileSync(path.join(out, file), 'utf8')));
  }
  // One metadata call lists the live stacks; the template bodies are fetched
  // in parallel (get-template is the only API that returns them).
  const described = await aws('cloudformation', 'describe-stacks',
    '--query', 'Stacks[*].{StackName:StackName,StackStatus:StackStatus}');
  const live = (described ?? []).filter((s) => s.StackName.startsWith(PREFIX));
  const liveByName = new Map(live.map((s) => [s.StackName, s]));
  const names = new Set(liveByName.keys());
  const busy = live.filter((s) => !/^(CREATE|UPDATE|IMPORT)_COMPLETE$|^UPDATE_ROLLBACK_COMPLETE$/.test(s.StackStatus));
  const stacks = await pool([...next], 12, async ([name, template]) => {
    if (!liveByName.has(name)) return compareStack(name, null, template);
    const liveBody = (await aws('cloudformation', 'get-template', '--stack-name', name, '--template-stage', 'Original')).TemplateBody;
    return compareStack(name, parseTemplateBody(liveBody), template);
  });
  const missing = [...names].filter((n) => !next.has(n));
  const problems = [
    ...busy.map((s) => `${s.StackName} is ${s.StackStatus}`),
    ...missing.map((n) => `${n} is live but not in this checkout`),
    ...stacks.flatMap((s) => s.removed.map((r) => 'Would delete ' + r)),
    ...stacks.flatMap((s) => s.costly.map((r) => 'Standing charge: ' + r)),
  ];
  return { changed: stacks.filter((s) => s.changed), problems };
}

/** Poll a stack status directly; `aws cloudformation wait` sleeps 30 s per check. */
async function waitForStack(stack, isNew) {
  const deadline = Date.now() + 60 * 60 * 1000;
  let delay = 1000;
  for (;;) {
    // Wait first: right after the change set starts, the stack can still
    // report the status of its previous deployment.
    await sleep(delay);
    const [status, reason] = await aws('cloudformation', 'describe-stacks', '--stack-name', stack,
      '--query', 'Stacks[0].[StackStatus,StackStatusReason]');
    const outcome = stackOutcome(isNew, status);
    if (outcome === 'done') return;
    if (outcome === 'failed') throw Error(`${stack}: ${status}${reason ? ` (${reason})` : ''}`);
    if (Date.now() > deadline) throw Error(`${stack}: still ${status} after 60 minutes`);
    delay = Math.min(8000, Math.ceil(delay * 1.5));
  }
}

async function deploy(stack, isNew, out) {
  const changeSet = `galaxy-release-${stack}-${Date.now()}`;
  console.log(`\n${stack}: preparing the change set`);
  await run(CDK, ['deploy', stack, '--exclusively', '--app', out, '--profile', PROFILE, '--require-approval', 'never',
    '--method', 'prepare-change-set', '--change-set-name', changeSet, '--ci'], INFRA);
  const id = ['--stack-name', stack, '--change-set-name', changeSet];
  let set;
  try {
    set = await aws('cloudformation', 'describe-change-set', ...id);
  } catch (e) {
    // CDK removes a change set that turns out to be empty.
    if (/ChangeSetNotFound/.test(String(e.stderr))) return console.log(`${stack}: nothing to change`);
    throw e;
  }
  if (isEmptyChangeSet(set)) {
    await aws('cloudformation', 'delete-change-set', ...id);
    return console.log(`${stack}: nothing to change`);
  }
  if (set.ExecutionStatus !== 'AVAILABLE') throw Error(`${stack}: change set is ${set.Status} (${set.StatusReason ?? 'no reason given'})`);
  const unsafe = unsafeChanges(stack, set.Changes ?? []);
  if (unsafe.length) {
    await aws('cloudformation', 'delete-change-set', ...id);
    throw new Stop(unsafe.join('\n'));
  }
  console.log(`${stack}: applying ${set.Changes.length} changes`);
  await aws('cloudformation', 'execute-change-set', ...id);
  await waitForStack(stack, isNew);
  console.log(`${stack}: done`);
}

/** CloudFormation reports a change set for an up-to-date stack as FAILED. */
export function isEmptyChangeSet(set) {
  return set.Status === 'FAILED' && !set.Changes?.length
    && /didn't contain changes|No updates are to be performed/.test(set.StatusReason ?? '');
}

/** Changed stacks in dependency order, as CDK recorded it. */
export function ordered(manifest, wanted) {
  const byName = new Map(Object.entries(manifest.artifacts).filter(([, a]) => a.type === 'aws:cloudformation:stack')
    .map(([id, a]) => [id, a.properties.stackName ?? id]));
  const done = new Set(), out = [];
  const visit = (id) => {
    if (done.has(id)) return;
    done.add(id);
    for (const d of manifest.artifacts[id]?.dependencies ?? []) visit(d);
    if (byName.has(id) && wanted.has(byName.get(id))) out.push(byName.get(id));
  };
  for (const id of byName.keys()) visit(id);
  return out;
}

/**
 * Changed stacks grouped into dependency waves; stacks within a wave are
 * independent. Dependencies count through unchanged stacks too, as in `ordered`.
 */
export function deployWaves(manifest, wanted) {
  const byName = new Map(Object.entries(manifest.artifacts).filter(([, a]) => a.type === 'aws:cloudformation:stack')
    .map(([id, a]) => [id, a.properties.stackName ?? id]));
  const levels = new Map();
  const visiting = new Set();
  const level = (id) => {
    if (levels.has(id)) return levels.get(id);
    if (visiting.has(id)) throw Error(`stack dependency cycle at ${byName.get(id) ?? id}`);
    visiting.add(id);
    let value = 0;
    for (const dep of manifest.artifacts[id]?.dependencies ?? []) {
      if (byName.has(dep)) value = Math.max(value, level(dep) + (wanted.has(byName.get(dep)) ? 1 : 0));
    }
    visiting.delete(id);
    levels.set(id, value);
    return value;
  };
  const waves = [];
  for (const [id, name] of byName) {
    if (!wanted.has(name)) continue;
    const index = level(id);
    (waves[index] ??= []).push(name);
  }
  return waves.filter(Boolean);
}

/** Stacks deploy in parallel, so several can fail: report all, and never hide a safety stop. */
export function worstFailure(failures) {
  const main = failures.find((e) => e instanceof Stop) ?? failures[0];
  const others = failures.filter((e) => e !== main);
  if (others.length) main.message += `\nAlso failed:\n${others.map((e) => e.message).join('\n')}`;
  return main;
}

async function lock() {
  const file = await stateFile('galaxy-dev-release.lock');
  try {
    const fd = openSync(file, 'wx');
    writeFileSync(fd, String(process.pid));
    closeSync(fd);
  } catch (e) {
    if (e.code !== 'EEXIST') throw e;
    const pid = Number(readFileSync(file, 'utf8'));
    let alive = true;
    try { process.kill(pid, 0); } catch (err) { alive = err.code === 'EPERM'; }
    throw new Stop(alive ? `Another release is running (process ${pid}). Try again when it ends.`
      : `A release was interrupted. Check the stacks in CloudFormation, then remove ${file}`);
  }
  return () => rmSync(file, { force: true });
}

/**
 * Persistent cloud-assembly output for this checkout and action. Keeping the
 * directory between runs lets CDK reuse unchanged `asset.<hash>/` directories
 * (the Python Lambda construct supplies content hashes), which makes repeat
 * synths faster. It lives in the checkout, not the system temp folder: macOS
 * deletes old files there one by one, which could leave a reused asset partial.
 */
function assemblyDir(action) {
  return path.join(INFRA, 'cdk.out', `release-${action}`);
}

/** Drop assets that the latest synth no longer names. One full set is about 3 GB. */
export function pruneAssets(out) {
  const names = readdirSync(out);
  const used = names.filter((n) => n.endsWith('.assets.json')).map((n) => readFileSync(path.join(out, n), 'utf8')).join('\n');
  for (const name of names) {
    if (/^asset\.[0-9a-f]{64}/.test(name) && !used.includes(name)) rmSync(path.join(out, name), { recursive: true, force: true });
  }
}

async function release(action) {
  await login();
  const unlock = action === 'apply' ? await lock() : () => {};
  const out = assemblyDir(action);
  mkdirSync(out, { recursive: true });
  try {
    const source = await checkSource();
    // A preview still shows the stack changes when the branch is not ready.
    if (action === 'apply' && source.length) throw new Stop(source.join('\n'));
    const commit = await git('rev-parse', 'HEAD');
    const { changed, problems } = await plan(out);
    console.log(changed.length ? `\nStacks to release:\n${changed.map((s) => `  ${s.stack}${s.isNew ? ' (new)' : ''}`).join('\n')}` : '\nDev already matches this checkout.');
    const all = [...source, ...problems];
    if (all.length) throw new Stop(all.join('\n'));
    if (action === 'preview') return console.log('\nNo safety check would stop this release. Replacements are checked during apply.');

    const manifest = JSON.parse(readFileSync(path.join(out, 'manifest.json'), 'utf8'));
    const stacks = new Map(changed.map((s) => [s.stack, s]));
    // Recorded before the first change: a partial release must also be built upon.
    if (stacks.size) writeFileSync(await stateFile('galaxy-dev-release.json'),
      JSON.stringify({ commit, branch: await git('branch', '--show-current') || 'detached', at: new Date().toISOString(), stacks: [...stacks.keys()] }, null, 2) + '\n');
    // Deploy independent stacks in parallel, one dependency wave at a time.
    for (const wave of deployWaves(manifest, new Set(stacks.keys()))) {
      const failures = [];
      await pool(wave, DEPLOY_CONCURRENCY, async (name) => {
        if (failures.length) return;
        try {
          await deploy(name, stacks.get(name).isNew, out);
        } catch (e) {
          failures.push(e);
        }
      });
      if (failures.length) throw worstFailure(failures);
    }

    console.log('\nRefreshing outputs and running the smoke test');
    // Always every stack: an interrupted release may have left stale outputs,
    // and the refresh is a single DescribeStacks call.
    await run(process.execPath, ['scripts/merge-cdk-outputs.mjs']);
    await run(process.execPath, ['scripts/smoke-test.mjs']);
    console.log(`\nReleased ${commit.slice(0, 8)} to dev. Smoke test passed.`);
  } finally {
    // The assembly directory is intentionally retained for asset reuse.
    unlock();
  }
}

async function teardown() {
  // Agents have no terminal, so only a person can get past this point.
  if (!process.stdin.isTTY) throw new Stop('Teardown deletes dev and its data. A person must run it in a terminal.');
  await login();
  const prompt = createInterface({ input: process.stdin, output: process.stdout });
  const answer = await prompt.question('This deletes every Galaxy-dev stack and its data. Type "delete dev" to continue: ');
  prompt.close();
  if (answer !== 'delete dev') throw new Stop('Nothing was deleted.');
  await run(CDK, ['destroy', '--all', '--force', '--profile', PROFILE], INFRA);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const action = parseArgs(process.argv.slice(2));
    await (action === 'teardown' ? teardown() : release(action));
  } catch (e) {
    console.error(e instanceof Stop ? `\nSTOPPED\n${e.message}` : `\n${e.usage ? '' : 'FAILED\n'}${e.message}\n${String(e.stderr ?? '').trim()}`);
    process.exitCode = e instanceof Stop ? 3 : e.usage ? 2 : 1;
  }
}
