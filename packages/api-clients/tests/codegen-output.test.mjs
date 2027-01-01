// Smoke test for the codegen output (add-project-reporting-and-appointments task
// 1.2; revised-spec regeneration add-pm-assignment-and-checklists task 10.7;
// add-user-groups task 1.3).
// Guards that the generated clients track the contract: the new appointment /
// jeopardy-summary / status-report schemas and operations must be present in
// the generated types, the revised project-management 1.5.0 and identity-access
// 1.2.0 shapes must be reflected (summary-only queue entries, follow-ups
// without checklist items, closure gate 409 reasons and closure-template
// invariant, explicit-template selection, camelCase role identifiers), the
// identity-access 1.3.0 user-group operations/schemas and `GET /user` search
// parameter and the party-account 1.0.1 coverage-basis JSDoc refresh must be
// reflected, and every contract must have a client factory.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PKG_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const GENERATED = path.join(PKG_ROOT, 'src', 'generated');
const pm = readFileSync(path.join(GENERATED, 'project-management.ts'), 'utf8');
const identity = readFileSync(path.join(GENERATED, 'identity-access.ts'), 'utf8');
const partyAccount = readFileSync(path.join(GENERATED, 'party-account.ts'), 'utf8');
const productOrdering = readFileSync(path.join(GENERATED, 'product-ordering.ts'), 'utf8');
const serviceOrdering = readFileSync(path.join(GENERATED, 'service-ordering.ts'), 'utf8');
const clients = readFileSync(path.join(PKG_ROOT, 'src', 'clients.ts'), 'utf8');

/** Extract one generated operation block from the `operations` interface. */
function operationBlock(source, operation) {
  const start = source.indexOf(`    ${operation}: {`);
  assert.ok(start !== -1, `expected operation ${operation} in generated output`);
  const rest = source.slice(start + 1);
  const next = rest.search(/\n    [a-zA-Z][a-zA-Z0-9]*: \{/);
  return next === -1 ? rest : rest.slice(0, next);
}

/** Extract one generated schema block from the `components.schemas` interface. */
function schemaBlock(source, schema) {
  const start = source.indexOf(`        ${schema}: {`);
  assert.ok(start !== -1, `expected schema ${schema} in generated output`);
  const rest = source.slice(start + 1);
  const next = rest.search(/\n        [A-Za-z][A-Za-z0-9]*: /);
  return next === -1 ? rest : rest.slice(0, next);
}

/** Extract the JSDoc description emitted above a path operation's `operations["..."]` link. */
function operationDescription(source, operation) {
  const idx = source.indexOf(`operations["${operation}"];`);
  assert.ok(idx !== -1, `expected path operation ${operation} in generated output`);
  const commentStart = source.lastIndexOf('/**', idx);
  assert.ok(commentStart !== -1, `expected a description comment above ${operation}`);
  const commentEnd = source.indexOf('*/', commentStart);
  return source.slice(commentStart, commentEnd);
}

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

test('generated project-management myFollowUps drops checklist items', () => {
  assert.ok(pm.includes('MyFollowUps:'), 'expected MyFollowUps schema in generated project-management types');
  assert.ok(
    !pm.includes('MyFollowUpChecklistItem'),
    'expected MyFollowUpChecklistItem to be absent from generated project-management types',
  );
  assert.ok(!pm.includes('checklistItems'), 'expected checklistItems to be absent from generated project-management types');
});

test('generated project-management unassignedQueue returns summary-only entries', () => {
  const schema = schemaBlock(pm, 'UnassignedQueueEntry');
  assert.ok(schema.includes('customerExternalId: string;'), 'expected summary fields on UnassignedQueueEntry');
  assert.ok(!/\bsites\??:/.test(schema), 'expected no sites member on UnassignedQueueEntry');
  assert.ok(!/\btasks\??:/.test(schema), 'expected no tasks member on UnassignedQueueEntry');
  const queue = operationBlock(pm, 'listUnassignedQueue');
  assert.ok(
    queue.includes('components["schemas"]["UnassignedQueueEntryCollection"]'),
    'expected listUnassignedQueue to return UnassignedQueueEntryCollection',
  );
  assert.ok(
    !queue.includes('CustomerProjectCollection'),
    'expected listUnassignedQueue not to return CustomerProjectCollection',
  );
});

test('generated project-management closure gate exposes the 409 shapes and reasons', () => {
  assert.ok(pm.includes('GateConflictError:'), 'expected GateConflictError schema in generated project-management types');
  assert.ok(pm.includes('OpenChecklistItem:'), 'expected OpenChecklistItem schema in generated project-management types');
  assert.ok(
    pm.includes('openItems?: components["schemas"]["OpenChecklistItem"][]'),
    'expected GateConflictError.openItems extension in generated project-management types',
  );
  const patch = operationBlock(pm, 'patchCustomerProject');
  assert.ok(
    patch.includes('components["schemas"]["GateConflictError"]'),
    'expected patchCustomerProject 409 to reference GateConflictError',
  );
  for (const reason of ['OpenMandatoryClosureItems', 'MissingCustomerAcceptance', 'NoClosureChecklist']) {
    assert.ok(
      patch.includes(reason),
      `expected closure gate 409 reason ${reason} in generated patchCustomerProject`,
    );
  }
});

test('generated project-management checklist templates expose ClosureAcceptanceItemRequired and explicit-template selection', () => {
  assert.ok(
    pm.includes('ClosureAcceptanceItemRequired'),
    'expected ClosureAcceptanceItemRequired in generated project-management types',
  );
  const occurrences = pm.split('ClosureAcceptanceItemRequired').length - 1;
  assert.ok(
    occurrences >= 2,
    `expected ClosureAcceptanceItemRequired on create and patch templates, got ${occurrences} occurrence(s)`,
  );
  assert.ok(
    pm.includes('match the kind, else a TMF `404`'),
    'expected explicit-template 404 rule in generated project-management types',
  );
  assert.ok(
    pm.includes('lowest-`priority` active template'),
    'expected explicit-template selection rule in generated project-management types',
  );
});

test('generated identity-access role identifiers are camelCase', () => {
  assert.ok(
    identity.includes('customerProjectManager'),
    'expected customerProjectManager role identifier in generated identity-access types',
  );
  assert.ok(
    identity.includes('must hold the **`customerProjectManager`** role'),
    'expected camelCase role in createProgramAssignment description',
  );
  assert.ok(
    identity.includes('must exist and hold the `customerProjectManager` role'),
    'expected camelCase role in ProgramAssignmentCreate description',
  );
  assert.ok(
    !identity.includes('project-manager role'),
    'expected no legacy hyphenated project-manager role identifier in generated identity-access types',
  );
});

test('generated identity-access types include the user-group schemas', () => {
  for (const schema of [
    'UserGroup:',
    'UserGroupCreate:',
    'UserGroupUpdate:',
    'UserGroupCollection:',
    'UserGroupMember:',
    'UserGroupMemberCreate:',
    'UserGroupMemberRef:',
    'UserGroupAuthority:',
  ]) {
    assert.ok(
      identity.includes(schema),
      `expected schema ${schema.replace(/:$/, '')} in generated identity-access types`,
    );
  }
  const userGroup = schemaBlock(identity, 'UserGroup');
  assert.ok(
    userGroup.includes('administrators: components["schemas"]["Reference"][]'),
    'expected UserGroup.administrators to be an array of Reference',
  );
  assert.ok(
    userGroup.includes('members: components["schemas"]["UserGroupMemberRef"][]'),
    'expected UserGroup.members to be an array of UserGroupMemberRef',
  );
  assert.ok(
    userGroup.includes('coveredCustomers: components["schemas"]["Reference"][]'),
    'expected UserGroup.coveredCustomers to be an array of Reference',
  );
  const authority = schemaBlock(identity, 'UserGroupAuthority');
  assert.ok(
    authority.includes('platformAdmin: boolean;'),
    'expected UserGroupAuthority.platformAdmin boolean',
  );
  assert.ok(authority.includes('groupAdmin: boolean;'), 'expected UserGroupAuthority.groupAdmin boolean');
});

test('generated identity-access types include the user-group operations', () => {
  for (const op of [
    'listUserGroup',
    'createUserGroup',
    'getUserGroup',
    'patchUserGroup',
    'deleteUserGroup',
    'createUserGroupMember',
    'deleteUserGroupMember',
    'getUserGroupAuthority',
  ]) {
    assert.ok(identity.includes(`    ${op}: {`), `expected operation ${op} in generated identity-access types`);
  }
  const listGroups = operationBlock(identity, 'listUserGroup');
  assert.ok(
    listGroups.includes('components["schemas"]["UserGroupCollection"]'),
    'expected listUserGroup to return UserGroupCollection',
  );
  assert.ok(
    listGroups.includes('403: components["responses"]["Forbidden"]'),
    'expected listUserGroup to declare the 403 Forbidden response',
  );
  const createGroup = operationBlock(identity, 'createUserGroup');
  assert.ok(
    createGroup.includes('"application/json": components["schemas"]["UserGroupCreate"]'),
    'expected createUserGroup to accept UserGroupCreate',
  );
  assert.ok(
    createGroup.includes('components["schemas"]["UserGroup"]'),
    'expected createUserGroup to return UserGroup',
  );
  assert.ok(
    createGroup.includes('409: components["responses"]["Conflict"]'),
    'expected createUserGroup to declare the 409 Conflict response',
  );
  const getGroup = operationBlock(identity, 'getUserGroup');
  assert.ok(
    getGroup.includes('components["parameters"]["UserGroupId"]'),
    'expected getUserGroup to take the UserGroupId path parameter',
  );
  const patchGroup = operationBlock(identity, 'patchUserGroup');
  assert.ok(
    patchGroup.includes('"application/merge-patch+json": components["schemas"]["UserGroupUpdate"]'),
    'expected patchUserGroup to accept a UserGroupUpdate merge patch',
  );
  assert.ok(
    patchGroup.includes('409: components["responses"]["Conflict"]'),
    'expected patchUserGroup to declare the 409 Conflict response',
  );
  const deleteGroup = operationBlock(identity, 'deleteUserGroup');
  assert.ok(deleteGroup.includes('204: {'), 'expected deleteUserGroup to return 204');
  const createMember = operationBlock(identity, 'createUserGroupMember');
  assert.ok(
    createMember.includes('"application/json": components["schemas"]["UserGroupMemberCreate"]'),
    'expected createUserGroupMember to accept UserGroupMemberCreate',
  );
  assert.ok(
    createMember.includes('components["schemas"]["UserGroupMember"]'),
    'expected createUserGroupMember to return UserGroupMember',
  );
  assert.ok(
    createMember.includes('409: components["responses"]["Conflict"]'),
    'expected createUserGroupMember to declare the 409 Conflict response',
  );
  const deleteMember = operationBlock(identity, 'deleteUserGroupMember');
  assert.ok(
    deleteMember.includes('components["parameters"]["UserGroupMemberId"]'),
    'expected deleteUserGroupMember to take the UserGroupMemberId path parameter',
  );
  assert.ok(deleteMember.includes('204: {'), 'expected deleteUserGroupMember to return 204');
  const authority = operationBlock(identity, 'getUserGroupAuthority');
  assert.ok(
    authority.includes('components["schemas"]["UserGroupAuthority"]'),
    'expected getUserGroupAuthority to return UserGroupAuthority',
  );
});

test('generated identity-access listUser exposes the search query parameter', () => {
  const listUser = operationBlock(identity, 'listUser');
  assert.ok(listUser.includes('search?: string;'), 'expected the search query parameter on listUser');
  assert.ok(
    listUser.includes('status?: "active" | "disabled";'),
    'expected the status query parameter to remain on listUser',
  );
  assert.ok(
    listUser.includes("Case-insensitive substring of the user's email"),
    'expected search to document the email substring matching rule',
  );
});

test('generated party-account client reflects the 1.0.1 coverage-basis descriptions without losing its surface', () => {
  for (const op of [
    'listCustomer',
    'getCustomer',
    'listPartyRole',
    'getPartyRole',
    'listAccount',
    'getAccount',
    'resolveReferenceByExternalId',
    'resolvePartyContext',
    'listPartyInteraction',
    'createPartyInteraction',
    'listSyncRun',
    'triggerSyncRun',
    'getSyncRun',
  ]) {
    assert.ok(partyAccount.includes(`    ${op}: {`), `expected operation ${op} in generated party-account types`);
  }
  for (const schema of [
    'Error:',
    'Customer:',
    'PartyRole:',
    'Account:',
    'PartyContextResolutionResult:',
    'PartyInteractionCreate:',
    'SyncRun:',
  ]) {
    assert.ok(
      partyAccount.includes(`        ${schema}`),
      `expected schema ${schema.replace(/:$/, '')} in generated party-account types`,
    );
  }
  assert.ok(
    operationDescription(partyAccount, 'listCustomer').includes('**PM scoping (coverage basis):**'),
    'expected listCustomer to describe coverage-basis PM scoping',
  );
  assert.ok(
    operationDescription(partyAccount, 'listCustomer').includes('user group the caller is a member of'),
    'expected listCustomer to describe user-group-covered customers',
  );
  assert.ok(
    !operationDescription(partyAccount, 'listCustomer').includes('references of assigned customers'),
    'expected the stale 1.0.0 assigned-customers wording to be gone from listCustomer',
  );
  assert.ok(
    operationDescription(partyAccount, 'resolveReferenceByExternalId').includes('effective coverage'),
    'expected resolveReferenceByExternalId to describe effective coverage',
  );
  assert.ok(
    operationDescription(partyAccount, 'resolvePartyContext').includes('covered customers'),
    'expected resolvePartyContext to describe covered customers',
  );
});

test('generated product-ordering read operations expose the 403/503 policy responses and readProductOrderData', () => {
  for (const op of ['listProductOrder', 'getProductOrder', 'listProductOrderItemRelationship', 'getCancelProductOrder']) {
    const block = operationBlock(productOrdering, op);
    assert.ok(
      block.includes('403: components["responses"]["Forbidden"]'),
      `expected ${op} to declare the 403 Forbidden response`,
    );
    assert.ok(
      block.includes('503: components["responses"]["ServiceUnavailable"]'),
      `expected ${op} to declare the 503 ServiceUnavailable response`,
    );
    assert.ok(
      operationDescription(productOrdering, op).includes('readProductOrderData'),
      `expected ${op} to document the readProductOrderData policy action`,
    );
  }
  assert.ok(
    productOrdering.includes('collection gate (`readProductOrderData` on'),
    'expected the product-ordering Forbidden response to describe read denials',
  );
  assert.ok(
    !operationDescription(productOrdering, 'listAuditRecord').includes('readProductOrderData'),
    'expected the audit-history read to keep its own viewProductOrderData authorization',
  );
  assert.ok(
    !operationDescription(productOrdering, 'updateProductOrder').includes('readProductOrderData'),
    'expected command operations to stay unchanged (no readProductOrderData)',
  );
});

test('generated service-ordering read operations expose the 403/503 policy responses and readServiceOrderData', () => {
  for (const op of ['listServiceOrder', 'getServiceOrder', 'getCancelServiceOrder', 'getDecomposition']) {
    const block = operationBlock(serviceOrdering, op);
    assert.ok(
      block.includes('403: components["responses"]["Forbidden"]'),
      `expected ${op} to declare the 403 Forbidden response`,
    );
    assert.ok(
      block.includes('503: components["responses"]["ServiceUnavailable"]'),
      `expected ${op} to declare the 503 ServiceUnavailable response`,
    );
    assert.ok(
      operationDescription(serviceOrdering, op).includes('readServiceOrderData'),
      `expected ${op} to document the readServiceOrderData policy action`,
    );
  }
  assert.ok(
    serviceOrdering.includes('ServiceOrderDecomposition'),
    'expected the ServiceOrderDecomposition resource type in the service-ordering read documentation',
  );
  assert.ok(
    !operationDescription(serviceOrdering, 'updateServiceOrder').includes('readServiceOrderData'),
    'expected command operations to stay unchanged (no readServiceOrderData)',
  );
});

test('generated product-ordering and service-ordering operations keep their existing surface', () => {
  for (const op of ['listProductOrder', 'createProductOrder', 'getProductOrder', 'updateProductOrder', 'listProductOrderItemRelationship', 'getCancelProductOrder', 'listAuditRecord']) {
    assert.ok(productOrdering.includes(`    ${op}: {`), `expected operation ${op} in generated product-ordering types`);
  }
  for (const op of ['listServiceOrder', 'getServiceOrder', 'updateServiceOrder', 'getDecomposition', 'getCancelServiceOrder']) {
    assert.ok(serviceOrdering.includes(`    ${op}: {`), `expected operation ${op} in generated service-ordering types`);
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
