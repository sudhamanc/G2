import test from 'node:test';
import assert from 'node:assert/strict';
import { threadRow, runRow, changeLink } from './rows.mjs';

const verifying = {
  id: 'add-intake-routing-and-agreement',
  state: 'Verifying',
  archived: false,
  issue: null,
  track: 'demo',
};
const thread = {
  key: 'root-abc',
  id: 'm-1439',
  subject: 'add-intake-routing-and-agreement: deploy gate PASS — final test round',
  author: 'factory',
  wt: 'local',
  count: 0,
  open: false,
  kind: 'status',
};

test('thread row shows the change state for its change', () => {
  const row = threadRow(thread, verifying, null);
  assert.match(row, /<span class="pill amber">Verifying<\/span>/, 'Threads row must show pending verification');
  assert.match(row, /m-1439/);
});

test('run row shows the change state alongside the runner state', () => {
  const run = {
    run: 'demo',
    change: verifying.id,
    agent: 'devops-engineer',
    stage: 'deploy',
    attempt: 1,
    time: 0,
    state: 'complete',
    stale: false,
  };
  const row = runRow(run, verifying, { state: 'complete' });
  assert.match(row, /<span class="pill amber">Verifying<\/span>/, 'Agents runner row must show pending verification');
  assert.match(row, /Intake routing and agreement/);
});

test('change link in session history shows the change state', () => {
  const link = changeLink(verifying.id, verifying, null);
  assert.match(link, /<span class="pill amber">Verifying<\/span>/, 'Agents session history must show pending verification');
  assert.match(link, /change\/add-intake-routing-and-agreement/);
});

test('rows omit the state pill when the change is unknown', () => {
  assert.doesNotMatch(threadRow(thread, undefined, null), /<span class="pill (?:amber|red|blue|green)">Verifying<\/span>/);
  assert.equal(changeLink('missing', undefined, null), '');
});
