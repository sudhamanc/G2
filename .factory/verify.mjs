// Offline checks only. No network, telemetry export, cloud commands or writes.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { resolve, join } from 'node:path';
import { loadConfig, slug } from './node_modules/software-factory/src/config.mjs';
import { render } from './node_modules/software-factory/src/render.mjs';
import { standards } from './node_modules/software-factory/src/standards.mjs';
import { roadmaps } from './node_modules/software-factory/src/roadmaps.mjs';
import { dependencies } from './node_modules/software-factory/src/dashboard/plan.mjs';
import { parseHandoff } from '../.opencode/plugins/galaxy-factory-tracing/handoff.ts';
import { createRunTracer } from '../.opencode/plugins/galaxy-factory-tracing/runs.ts';

const root = resolve(import.meta.dirname, '..');
const read = (file) => readFileSync(join(root, file), 'utf8');
const config = loadConfig(root);
const pkg = JSON.parse(read('.factory/package.json'));
const locked = JSON.parse(read('.factory/package-lock.json')).packages['node_modules/software-factory'];
assert.equal(locked.resolved, pkg.dependencies['software-factory']);
assert.match(locked.resolved, /^https:\/\/codeload\.github\.com\/sudhamanc\/factory\/tar\.gz\/[0-9a-f]{40}$/);
assert.ok(locked.integrity);
assert.equal(config.paths.board, '.opencode/board/messages');
assert.equal(config.paths.changes, 'openspec/changes');
assert.equal(config.paths.roadmaps, 'docs/roadmap');
assert.equal(config.telemetry.langfuse.project, slug(config.project.name));
assert.ok(read('docs/architecture/brief.md').includes('(architecture-brief.md)'));
assert.ok(read('docs/architecture/architecture-brief.md').trim());
for (const item of standards(root, config)) assert.ok(item.pass, item.name + ' ' + item.detail);

const output = render(root, config);
const roles = ['coordinator','factory','product-analyst','spec-validator','solution-architect','technical-designer','delivery-planner',
  'backend-developer','frontend-developer','agent-developer','devops-engineer','test-engineer',
  'code-reviewer','security-reviewer','tech-writer'];
for (const id of roles) {
  const agent = output.get('agents/' + id + '.md');
  assert.ok(agent?.includes(read('.factory/roles/' + id + '.md').trim().split('\n')[0]), id + ' guidance');
  assert.doesNotMatch(agent, /^model:|\{\{/m);
  if (!['coordinator','factory'].includes(id)) assert.ok(agent.includes('"attempt":') && agent.includes('"assigned":'), id + ' handoff');
}
const validator = output.get('agents/spec-validator.md');
assert.match(validator, /validate-spec/);
assert.doesNotMatch(validator, /action: "edit"\n\s+resource: [^\n]+\n\s+effect: allow/);
assert.match(output.get('agents/test-engineer.md'), /validationRun/);
assert.ok(output.get('agents/factory.md').includes(config.cli + ' lessons save'));
assert.ok(output.get('agents/factory.md').includes(config.cli + ' validation check'));
assert.match(read('opencode.jsonc'), /"default_agent": "coordinator"/);
assert.ok(config.model, 'Set the factory model with `model set`');
for (const name of ['factory','factory-status','factory-resume']) assert.ok(output.has('commands/' + name + '.md'));
for (const [name, value] of output) assert.ok(read('.opencode/' + name) === value, name + ' requires neutral sync');
for (const item of [...Object.values(config.developers), ...Object.values(config.roles)]) {
  for (const name of item.skills || []) assert.ok(existsSync(join(root, '.opencode/skills', name, 'SKILL.md')), name);
}
// Rendering into memory must leave the neutral checkout untouched.
const ref = execFileSync('git', ['branch', '--show-current'], {cwd: root, encoding:'utf8'}).trim();
if (ref.startsWith('change/')) {
  const change = ref.slice('change/'.length);
  const scoped = render(root, config, {change});
  const digestGrant = 'resource: "' + config.cli + ' validation digest ' + change + ' *"\n    effect: allow';
  assert.ok(scoped.get('agents/spec-validator.md').includes(digestGrant));
  assert.ok(!validator.includes(digestGrant));
  assert.ok(scoped.get('agents/test-engineer.md').includes('resource: "' + config.cli + ' validation check ' + change + '"\n    effect: allow'));
  for (const [stage, owner] of [['review-code','code-reviewer'], ['review-security','security-reviewer'], ['test-report','test-engineer']]) {
    const grant = 'resource: "' + config.paths.changes + '/' + change + '/factory/' + stage + '.md"\n    effect: allow';
    for (const role of roles) {
      assert.equal(scoped.get('agents/' + role + '.md').includes(grant), role === owner, role + ' / ' + stage);
      assert.ok(!output.get('agents/' + role + '.md').includes(grant));
    }
  }
  assert.deepEqual(render(root, config), output);
}
const tracks = roadmaps(root, config.paths);
dependencies(tracks);
const features = tracks.flatMap(t => t.changes);
const blocked = features.filter(f => f.issue);
for (const f of blocked) console.warn('Blocked roadmap dependency', f.track, f.n, f.id);
const board = new Map();
for (const name of readdirSync(join(root, config.paths.board)).filter(name => /^m-\d+\.json$/.test(name))) {
  const {id, thread} = JSON.parse(read(join(config.paths.board, name)));
  assert.equal(id + '.json', name);
  board.set(id, thread);
}
const boardCount = board.size;
let nestedReplies = 0;
for (const [id, parent] of board) {
  const seen = new Set([id]);
  for (let current = parent; current; current = board.get(current)) {
    assert.ok(board.has(current) && !seen.has(current), 'Missing or circular board reference at ' + id);
    seen.add(current);
  }
  if (seen.size > 2) nestedReplies++;
}
const archiveCount = readdirSync(join(root, config.paths.changes, 'archive'), {withFileTypes: true}).filter(d => d.isDirectory()).length;
assert.ok(features.length && boardCount && archiveCount, 'Missing project history. Use a full checkout.');

// Exercise the real parser and session tracker with inert observations.
const change = 'add-' + 'x'.repeat(76);
const uuid = 'a0fcd716-93ae-41e3-94bb-11f2a9b7e5df';
const legacy = 'FACTORY HANDOFF\nchange: add-x\nstage: build\nrole: agent-developer';
const handoff = legacy.replace('add-x', change) + '\nrun: ' + uuid;
assert.equal(parseHandoff(handoff).run, uuid);
assert.equal(parseHandoff(legacy).change, 'add-x');
assert.equal(parseHandoff(handoff.replace(change, change + 'x')), null);
assert.equal(parseHandoff(handoff + 'x'), null);
const stages = [], children = [], results = [];
assert.ok(read('.opencode/plugins/galaxy-factory-tracing/index.ts').includes('project: "' + config.telemetry.langfuse.project + '"'));
const observation = { update: data => results.push(data.output), end() {} };
const tracer = createRunTracer({
  project: config.telemetry.langfuse.project,
  environment: 'dev', createTraceId: async seed => seed, maxObservationChars: 8000,
  tracer: {
    openStageSegment(data) { stages.push(data); return observation; },
    openChild(parent, data) { children.push(data); return observation; },
    async flush() {},
  },
});
for (const callID of ['a', 'b']) tracer.onTaskDispatch({parentID:'root',callID,input:{prompt:handoff}});
await tracer.onChildSessionCreated({sessionID:'unknown',parentID:'root'});
assert.equal(stages.length, 0, 'Ambiguous dispatch should not be attributed');
await Promise.all(['first','second'].map(sessionID => tracer.onChildSessionCreated({
  sessionID, parentID:'root', handoffText: sessionID === 'first' ? handoff : handoff.replace(uuid, uuid.slice(0,-1) + '0'),
})));
assert.equal(stages.length, 1);
assert.equal(stages[0].traceId, 'galaxy-factory:' + change + ':build');
assert.ok(stages[0].tags.includes('project=galaxy-2-0'));
assert.equal(new Set(children.map(child => child.metadata.run)).size, 2);
assert.ok(children.some(child => child.metadata.run === uuid));
tracer.onSessionEnd({sessionID:'first',reason:'idle',output:'\x60\x60\x60json\n{"summary":"tested","detail":"omit"}\n\x60\x60\x60'});
tracer.onSessionEnd({sessionID:'second',reason:'idle',output:'summary: previous'});
assert.deepEqual(results,['tested','previous']);
await tracer.shutdown();
console.log(JSON.stringify({roles:roles.length, generated:output.size, features:features.length,
  blocked:blocked.length, boardCount, nestedReplies, archiveCount, telemetry:'synthetic checks passed'}));
