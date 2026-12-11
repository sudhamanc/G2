// Smoke test for the codegen output (add-project-reporting-and-appointments task 1.2).
// Guards that the generated clients track the contract: the new appointment /
// jeopardy-summary / status-report schemas and operations must be present in
// the generated types, and every contract must have a client factory.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PKG_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const GENERATED = path.join(PKG_ROOT, 'src', 'generated');
const pm = readFileSync(path.join(GENERATED, 'project-management.ts'), 'utf8');
const clients = readFileSync(path.join(PKG_ROOT, 'src', 'clients.ts'), 'utf8');

test('generated project-management types include the new schemas', () => {
  for (const schema of [
    'Appointment:',
    'AppointmentCreate:',
    'AppointmentPatch:',
    'AppointmentParticipant:',
    'AppointmentPlace:',
    'StatusReport:',
    'StatusReportSnapshot:',
    'StatusReportExportResult:',
    'JeopardySummary:',
  ]) {
    assert.ok(pm.includes(schema), `expected schema ${schema} in generated project-management types`);
  }
});

test('generated project-management types include the 9 new operations', () => {
  for (const op of [
    'listAppointment',
    'getAppointment',
    'createAppointment',
    'patchAppointment',
    'getJeopardySummary',
    'listStatusReport',
    'generateStatusReport',
    'getStatusReport',
    'exportStatusReport',
  ]) {
    assert.ok(pm.includes(op), `expected operation ${op} in generated project-management types`);
  }
});

test('every contract has a typed client factory', () => {
  const contracts = [
    ...readdirSync(path.join(GENERATED))
      .filter((f) => f.endsWith('.ts'))
      .map((f) => f.replace(/\.ts$/, '')),
  ];
  assert.ok(contracts.length >= 17, `expected at least 17 generated contracts, got ${contracts.length}`);
  for (const slug of contracts) {
    const camel = slug.replace(/-([a-z0-9])/g, (_, c) => c.toUpperCase());
    const factory = `create${camel.charAt(0).toUpperCase()}${camel.slice(1)}Client`;
    assert.ok(clients.includes(factory), `expected client factory ${factory} in src/clients.ts`);
  }
});
