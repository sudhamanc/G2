/** Safety rules of scripts/release.mjs. No AWS and no network. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { Stop, compareStack, deployWaves, dirtyFiles, isEmptyChangeSet, ordered, parseArgs, parseTemplateBody, pruneAssets, stackOutcome, unlockedPackages, unsafeChanges, worstFailure } from '../../scripts/release.mjs';

const T = (Resources) => ({ Resources });
const fn = (key) => ({ Type: 'AWS::Lambda::Function', Properties: { Code: key } });
const change = (Action, ResourceType, Replacement) => ({ ResourceChange: { Action, ResourceType, Replacement, LogicalResourceId: 'X' } });

test('an identical stack is not released, whatever its key order or CDK metadata', () => {
  const live = T({ A: { Type: 'AWS::Lambda::Function', Properties: { Code: 'v1' } }, M: { Type: 'AWS::CDK::Metadata', Properties: 1 } });
  const next = T({ A: { Properties: { Code: 'v1' }, Type: 'AWS::Lambda::Function' } });
  assert.equal(compareStack('S', live, next).changed, false);
});

test('a code change is released without a stop', () => {
  const r = compareStack('S', T({ A: fn('v1') }), T({ A: fn('v2') }));
  assert.deepEqual([r.changed, r.removed, r.costly], [true, [], []]);
});

test('deleting or retyping a live resource stops the release', () => {
  const live = T({ A: fn('v1'), Q: { Type: 'AWS::SQS::Queue' } });
  assert.deepEqual(compareStack('S', live, T({ A: fn('v1') })).removed, ['S: Q (AWS::SQS::Queue)']);
  assert.equal(compareStack('S', live, T({ A: fn('v1'), Q: { Type: 'AWS::SNS::Topic' } })).removed.length, 1);
});

test('a new published Lambda version is normal and does not stop the release', () => {
  const r = compareStack('S', T({ V1: { Type: 'AWS::Lambda::Version' } }), T({ V2: { Type: 'AWS::Lambda::Version' } }));
  assert.deepEqual([r.changed, r.removed], [true, []]);
  assert.deepEqual(unsafeChanges('S', [change('Remove', 'AWS::Lambda::Version')]), []);
});

test('only a new resource with a standing charge stops the release', () => {
  const waf = { Type: 'AWS::WAFv2::WebACL' };
  assert.equal(compareStack('S', null, T({ W: waf, N: { Type: 'AWS::EC2::NatGateway' } })).costly.length, 2);
  assert.deepEqual(compareStack('S', T({ W: waf }), T({ W: waf })).costly, []);
  assert.deepEqual(compareStack('S', null, T({ A: fn('v1') })).costly, []);
});

test('change sets that delete or replace live resources are refused', () => {
  for (const c of [change('Remove', 'AWS::IAM::Policy'), change('Modify', 'AWS::DynamoDB::Table', 'True'),
    change('Modify', 'AWS::Lambda::Function', 'True'), change('Modify', 'AWS::DSQL::Cluster', 'Conditional'), change('Dynamic', 'AWS::SQS::Queue')])
    assert.equal(unsafeChanges('S', [c]).length, 1, JSON.stringify(c));
});

test('additions, in-place updates and migration reruns are allowed', () => {
  assert.deepEqual(unsafeChanges('S', [change('Add', 'AWS::SQS::Queue'), change('Modify', 'AWS::DynamoDB::Table', 'False'),
    change('Modify', 'AWS::IAM::Policy', 'Conditional'), change('Modify', 'Custom::GalaxyOrchestrationMigrations', 'True')]), []);
  assert.equal(unsafeChanges('S', [change('Remove', 'Custom::GalaxyOrchestrationMigrations')]).length, 1);
});

test('uncommitted product files are found and factory records are ignored', () => {
  assert.deepEqual(dirtyFiles(' M services/a.py\0?? openspec/changes/x/log.md\0R  infra/new.ts\0docs/old.ts\0 M .opencode/board/messages/m-1.json\0'),
    ['services/a.py', 'infra/new.ts']);
  assert.deepEqual(dirtyFiles(''), []);
});

test('installed packages that differ from the lock file are found', () => {
  const locked = { 'node_modules/aws-cdk-lib': { version: '2.278.0' }, 'node_modules/a/node_modules/b': { version: '1.0.0' }, 'apps/studio': {} };
  // A package the lock file does not know, such as a test tool, changes nothing that is released.
  const installed = { 'node_modules/aws-cdk-lib': { version: '2.280.1' }, 'node_modules/a/node_modules/b': { version: '1.0.0' }, 'node_modules/extra': { version: '3.0.0' } };
  assert.deepEqual(unlockedPackages(locked, installed), ['aws-cdk-lib 2.280.1 (locked 2.278.0)']);
});

test('stacks are released after the stacks they depend on', () => {
  const s = (dependencies) => ({ type: 'aws:cloudformation:stack', properties: {}, dependencies });
  const manifest = { artifacts: { C: s(['B', 'C.assets']), B: s(['A']), A: s([]), 'C.assets': { type: 'cdk:asset-manifest' } } };
  assert.deepEqual(ordered(manifest, new Set(['C', 'A'])), ['A', 'C']);
});

test('changed stacks are grouped into dependency waves of independent stacks', () => {
  const s = (dependencies) => ({ type: 'aws:cloudformation:stack', properties: {}, dependencies });
  const manifest = {
    artifacts: {
      E: s(['C', 'D']),
      C: s(['B']),
      D: s([]),
      B: s(['A']),
      A: s([]),
      'A.assets': { type: 'cdk:asset-manifest' },
    },
  };
  assert.deepEqual(deployWaves(manifest, new Set(['E', 'D', 'C', 'B', 'A'])), [['D', 'A'], ['B'], ['C'], ['E']]);
  // C needs A through B, so it still waits for A when B itself is unchanged.
  assert.deepEqual(deployWaves(manifest, new Set(['C', 'A'])), [['A'], ['C']]);
  assert.deepEqual(deployWaves(manifest, new Set(['C', 'D'])), [['C', 'D']]);
});

test('a safety stop is reported even when another stack failed first', () => {
  const stop = new Stop('S.Table: would be replaced');
  const main = worstFailure([Error('T: UPDATE_FAILED'), stop]);
  assert.equal(main, stop);
  assert.match(main.message, /would be replaced[^]*T: UPDATE_FAILED/);
});

test('a template body from describe-stacks or get-template is parsed from its JSON string', () => {
  const live = { Resources: { A: fn('v1') } };
  assert.deepEqual(parseTemplateBody(JSON.stringify(live)), live);
  assert.deepEqual(parseTemplateBody(live), live);
  assert.equal(compareStack('S', parseTemplateBody(JSON.stringify(live)), live).changed, false);
});

test('stack polling treats rollback completion as a failure and cleanup as pending', () => {
  assert.equal(stackOutcome(true, 'CREATE_COMPLETE'), 'done');
  assert.equal(stackOutcome(true, 'ROLLBACK_COMPLETE'), 'failed');
  assert.equal(stackOutcome(false, 'UPDATE_COMPLETE'), 'done');
  assert.equal(stackOutcome(false, 'UPDATE_COMPLETE_CLEANUP_IN_PROGRESS'), 'wait');
  assert.equal(stackOutcome(false, 'UPDATE_ROLLBACK_COMPLETE'), 'failed');
  assert.equal(stackOutcome(false, 'UPDATE_IN_PROGRESS'), 'wait');
});

test('only an empty change set counts as nothing to change', () => {
  const StatusReason = "The submitted information didn't contain changes. Submit different information to create a change set.";
  const empty = { Status: 'FAILED', StatusReason, Changes: [] };
  assert.equal(isEmptyChangeSet(empty), true);
  assert.equal(isEmptyChangeSet({ ...empty, StatusReason: 'Template format error' }), false);
  assert.equal(isEmptyChangeSet({ ...empty, StatusReason: undefined }), false);
  assert.equal(isEmptyChangeSet({ ...empty, Changes: [change('Remove', 'AWS::SQS::Queue')] }), false);
  assert.equal(isEmptyChangeSet({ ...empty, Status: 'CREATE_COMPLETE' }), false);
});

test('only the dev target is accepted', () => {
  assert.equal(parseArgs(['apply', '--target=dev']), 'apply');
  for (const bad of [[], ['apply'], ['apply', '--target=prod'], ['apply', '--target=dev', 'x'], ['destroy', '--target=dev']])
    assert.throws(() => parseArgs(bad), /Usage/);
});

test('teardown refuses to run without a terminal', () => {
  const r = spawnSync(process.execPath, [path.resolve(import.meta.dirname, '../../scripts/release.mjs'), 'teardown', '--target=dev'], { input: 'delete dev\n', encoding: 'utf8' });
  assert.equal(r.status, 3);
  assert.match(r.stderr, /A person must run it in a terminal/);
});

test('only packages that the latest build no longer names are removed', () => {
  const out = mkdtempSync(path.join(tmpdir(), 'galaxy-prune-'));
  try {
    const [kept, stale] = ['a', 'b'].map((c) => 'asset.' + c.repeat(64));
    for (const name of [kept, stale]) mkdirSync(path.join(out, name));
    writeFileSync(path.join(out, 'S.assets.json'), JSON.stringify({ files: { x: { source: { path: kept } } } }));
    writeFileSync(path.join(out, 'manifest.json'), '{}');
    pruneAssets(out);
    assert.deepEqual(readdirSync(out).sort(), ['S.assets.json', kept, 'manifest.json'].sort());
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});
