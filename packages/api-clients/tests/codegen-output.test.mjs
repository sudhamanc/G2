// Smoke test for the codegen output (add-project-reporting-and-appointments task
// 1.2; revised-spec regeneration add-pm-assignment-and-checklists task 10.7;
// add-user-groups task 1.3; assign-projects-through-user-groups task 1.3).
// Guards that the generated clients track the contract: the new appointment /
// jeopardy-summary / status-report schemas and operations must be present in
// the generated types, the revised project-management 1.5.0 and identity-access
// 1.2.0 shapes must be reflected (summary-only queue entries, follow-ups
// without checklist items, closure gate 409 reasons and closure-template
// invariant, explicit-template selection, camelCase role identifiers), the
// identity-access 1.3.0 user-group operations/schemas and `GET /user` search
// parameter, the party-account 1.0.1 coverage-basis JSDoc refresh, and the
// assign-projects-through-user-groups 1.6.0 project-management / 1.4.0
// identity-access shapes (group queue, eligible assignment targets, owner
// display names, group-target assignment commands and rules, the `ownerGroupId`
// filter, the user display name and group memberships, the `deleteUserGroup`
// 409) must be reflected; every contract must have a client factory.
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

/** Extract one single-line generated parameter type from the `components.parameters` interface. */
function parameterBlock(source, parameter) {
  const start = source.indexOf(`        ${parameter}:`);
  assert.ok(start !== -1, `expected parameter ${parameter} in generated output`);
  const end = source.indexOf('\n', start);
  return source.slice(start, end === -1 ? undefined : end);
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
    listUser.includes("Case-insensitive substring of the user's recorded name or email"),
    'expected search to document the recorded-name-or-email substring matching rule',
  );
  assert.ok(
    listUser.includes('never matches the user identifier'),
    'expected search to document that the user identifier is never matched',
  );
});

test('generated project-management types include the 1.6.0 group queue and assignment target schemas', () => {
  for (const schema of [
    'GroupQueueEntry:',
    'GroupQueueEntryCollection:',
    'AssignmentTargetEntry:',
    'AssignmentTargetEntryCollection:',
    'UserGroupNameRef:',
  ]) {
    assert.ok(pm.includes(schema), `expected schema ${schema.replace(/:$/, '')} in generated project-management types`);
  }
  const entry = schemaBlock(pm, 'GroupQueueEntry');
  assert.ok(entry.includes('ownerGroupId: string;'), 'expected GroupQueueEntry.ownerGroupId');
  assert.ok(entry.includes('ownerGroupName: string;'), 'expected GroupQueueEntry.ownerGroupName');
  assert.ok(entry.includes('ownerDisplayName?: string;'), 'expected GroupQueueEntry.ownerDisplayName');
  assert.ok(entry.includes('customerExternalId: string;'), 'expected GroupQueueEntry.customerExternalId');
  assert.ok(!/\bsites\??:/.test(entry), 'expected no sites member on GroupQueueEntry');
  assert.ok(!/\btasks\??:/.test(entry), 'expected no tasks member on GroupQueueEntry');
  const target = schemaBlock(pm, 'AssignmentTargetEntry');
  assert.ok(target.includes('id: string;'), 'expected AssignmentTargetEntry.id');
  assert.ok(target.includes('kind: "person" | "group";'), 'expected AssignmentTargetEntry.kind person|group');
  assert.ok(target.includes('displayName: string;'), 'expected AssignmentTargetEntry.displayName');
  assert.ok(
    target.includes('userGroups?: components["schemas"]["UserGroupNameRef"][]'),
    'expected AssignmentTargetEntry.userGroups to be an array of UserGroupNameRef',
  );
  const groupRef = schemaBlock(pm, 'UserGroupNameRef');
  assert.ok(groupRef.includes('id: string;'), 'expected UserGroupNameRef.id');
  assert.ok(groupRef.includes('name: string;'), 'expected UserGroupNameRef.name');
});

test('generated project-management types carry the 1.6.0 owner display fields', () => {
  const project = schemaBlock(pm, 'CustomerProject');
  assert.ok(
    project.includes('readonly ownerGroupId?: string | null;'),
    'expected CustomerProject.ownerGroupId readOnly',
  );
  assert.ok(
    project.includes('readonly ownerGroupName?: string | null;'),
    'expected CustomerProject.ownerGroupName readOnly',
  );
  assert.ok(
    project.includes('readonly ownerDisplayName?: string | null;'),
    'expected CustomerProject.ownerDisplayName readOnly',
  );
  const task = schemaBlock(pm, 'ProjectTask');
  assert.ok(
    task.includes('readonly ownerDisplayName?: string | null;'),
    'expected ProjectTask.ownerDisplayName readOnly',
  );
  for (const schema of ['OverdueTask', 'MyFollowUpProject', 'MyFollowUpTask']) {
    const block = schemaBlock(pm, schema);
    assert.ok(
      block.includes('readonly ownerDisplayName?: string | null;'),
      `expected ${schema}.ownerDisplayName readOnly`,
    );
  }
});

test('generated project-management types include the 1.6.0 group queue and assignment target operations', () => {
  for (const op of ['listGroupQueue', 'listAssignmentTarget']) {
    assert.ok(pm.includes(`    ${op}: {`), `expected operation ${op} in generated project-management types`);
  }
  const groupQueue = operationBlock(pm, 'listGroupQueue');
  assert.ok(
    groupQueue.includes('components["schemas"]["GroupQueueEntryCollection"]'),
    'expected listGroupQueue to return GroupQueueEntryCollection',
  );
  assert.ok(
    groupQueue.includes('components["parameters"]["GroupQueueIdFilter"]'),
    'expected listGroupQueue to take the GroupQueueIdFilter parameter',
  );
  assert.ok(
    groupQueue.includes('components["parameters"]["GroupQueueEntryFields"]'),
    'expected listGroupQueue to take the GroupQueueEntryFields parameter',
  );
  assert.ok(
    groupQueue.includes('403: components["responses"]["Forbidden"]'),
    'expected listGroupQueue to declare the 403 Forbidden response',
  );
  assert.ok(
    groupQueue.includes('503: components["responses"]["ServiceUnavailable"]'),
    'expected listGroupQueue to declare the 503 ServiceUnavailable response',
  );
  assert.ok(
    operationDescription(pm, 'listGroupQueue').includes('readProjectData'),
    'expected listGroupQueue to document the readProjectData policy action on GroupQueue',
  );
  const targets = operationBlock(pm, 'listAssignmentTarget');
  assert.ok(
    targets.includes('components["schemas"]["AssignmentTargetEntryCollection"]'),
    'expected listAssignmentTarget to return AssignmentTargetEntryCollection',
  );
  for (const parameter of [
    'CustomerProjectIdFilter',
    'ProjectTaskIdFilter',
    'AssignmentTargetKindFilter',
    'AssignmentTargetSearch',
    'AssignmentTargetFields',
  ]) {
    assert.ok(
      targets.includes(`components["parameters"]["${parameter}"]`),
      `expected listAssignmentTarget to take the ${parameter} parameter`,
    );
  }
  assert.ok(
    targets.includes('404: components["responses"]["NotFound"]'),
    'expected listAssignmentTarget to declare the 404 NotFound response',
  );
  assert.ok(
    targets.includes('503: components["responses"]["ServiceUnavailable"]'),
    'expected listAssignmentTarget to declare the 503 ServiceUnavailable response',
  );
  assert.ok(
    operationDescription(pm, 'listAssignmentTarget').includes('readAssignmentTarget'),
    'expected listAssignmentTarget to document the readAssignmentTarget policy action',
  );
});

test('generated project-management assignment parameters, filters and field allow-lists are extended', () => {
  assert.ok(
    parameterBlock(pm, 'OwnerGroupIdFilter').includes('string'),
    'expected OwnerGroupIdFilter parameter type in generated project-management types',
  );
  assert.ok(
    parameterBlock(pm, 'GroupQueueIdFilter').includes('string'),
    'expected GroupQueueIdFilter parameter type in generated project-management types',
  );
  assert.ok(
    parameterBlock(pm, 'ProjectTaskIdFilter').includes('string'),
    'expected ProjectTaskIdFilter parameter type in generated project-management types',
  );
  const kind = parameterBlock(pm, 'AssignmentTargetKindFilter');
  assert.ok(
    kind.includes('"person"') && kind.includes('"group"'),
    'expected AssignmentTargetKindFilter to expose person and group',
  );
  assert.ok(
    parameterBlock(pm, 'AssignmentTargetSearch').includes('string'),
    'expected AssignmentTargetSearch parameter type in generated project-management types',
  );
  const projectFields = parameterBlock(pm, 'CustomerProjectFields');
  for (const field of ['"ownerGroupId"', '"ownerGroupName"', '"ownerDisplayName"']) {
    assert.ok(projectFields.includes(field), `expected CustomerProjectFields to include ${field}`);
  }
  assert.ok(
    parameterBlock(pm, 'ProjectTaskFields').includes('"ownerDisplayName"'),
    'expected ProjectTaskFields to include "ownerDisplayName"',
  );
  assert.ok(
    parameterBlock(pm, 'OverdueTaskFields').includes('"ownerDisplayName"'),
    'expected OverdueTaskFields to include "ownerDisplayName"',
  );
  assert.ok(
    parameterBlock(pm, 'ProjectAssignmentRuleFields').includes('"targetGroupId"'),
    'expected ProjectAssignmentRuleFields to include "targetGroupId"',
  );
  const queueFields = parameterBlock(pm, 'GroupQueueEntryFields');
  assert.ok(queueFields.includes('"ownerGroupName"'), 'expected GroupQueueEntryFields to include "ownerGroupName"');
  assert.ok(
    queueFields.includes('"ownerDisplayName"'),
    'expected GroupQueueEntryFields to include "ownerDisplayName"',
  );
  const targetFields = parameterBlock(pm, 'AssignmentTargetFields');
  assert.ok(targetFields.includes('"displayName"'), 'expected AssignmentTargetFields to include "displayName"');
  assert.ok(targetFields.includes('"userGroups"'), 'expected AssignmentTargetFields to include "userGroups"');
  const unassignedFields = parameterBlock(pm, 'UnassignedQueueEntryFields');
  assert.ok(
    !unassignedFields.includes('"ownerGroupId"') && !unassignedFields.includes('"ownerDisplayName"'),
    'expected UnassignedQueueEntryFields to stay unchanged',
  );
  const listProjects = operationBlock(pm, 'listCustomerProject');
  assert.ok(
    listProjects.includes('ownerGroupId?: components["parameters"]["OwnerGroupIdFilter"]'),
    'expected listCustomerProject to take the ownerGroupId filter parameter',
  );
  const groupQueue = operationBlock(pm, 'listGroupQueue');
  assert.ok(
    groupQueue.includes('groupId?: components["parameters"]["GroupQueueIdFilter"]'),
    'expected listGroupQueue to take the groupId filter parameter',
  );
  const targets = operationBlock(pm, 'listAssignmentTarget');
  assert.ok(
    targets.includes('customerProjectId?: components["parameters"]["CustomerProjectIdFilter"]'),
    'expected listAssignmentTarget to take the customerProjectId query parameter',
  );
  assert.ok(
    targets.includes('projectTaskId?: components["parameters"]["ProjectTaskIdFilter"]'),
    'expected listAssignmentTarget to take the projectTaskId query parameter',
  );
  assert.ok(
    targets.includes('kind?: components["parameters"]["AssignmentTargetKindFilter"]'),
    'expected listAssignmentTarget to take the kind query parameter',
  );
  assert.ok(
    targets.includes('search?: components["parameters"]["AssignmentTargetSearch"]'),
    'expected listAssignmentTarget to take the search query parameter',
  );
});

test('generated project-management assignment commands and rules carry the group target', () => {
  const command = schemaBlock(pm, 'ProjectAssignmentCommand');
  assert.ok(command.includes('targetOwner?: string;'), 'expected ProjectAssignmentCommand.targetOwner optional');
  assert.ok(command.includes('targetGroupId?: string;'), 'expected ProjectAssignmentCommand.targetGroupId optional');
  const rule = schemaBlock(pm, 'ProjectAssignmentRule');
  assert.ok(rule.includes('targetUserId?: string | null;'), 'expected ProjectAssignmentRule.targetUserId nullable');
  assert.ok(rule.includes('targetGroupId?: string | null;'), 'expected ProjectAssignmentRule.targetGroupId nullable');
  const create = schemaBlock(pm, 'ProjectAssignmentRuleCreate');
  assert.ok(create.includes('targetUserId?: string;'), 'expected ProjectAssignmentRuleCreate.targetUserId optional');
  assert.ok(create.includes('targetGroupId?: string;'), 'expected ProjectAssignmentRuleCreate.targetGroupId optional');
  const patch = schemaBlock(pm, 'ProjectAssignmentRulePatch');
  assert.ok(patch.includes('targetUserId?: string | null;'), 'expected ProjectAssignmentRulePatch.targetUserId nullable');
  assert.ok(patch.includes('targetGroupId?: string | null;'), 'expected ProjectAssignmentRulePatch.targetGroupId nullable');
});

test('generated identity-access 1.4.0 user shapes carry the display name and group memberships', () => {
  assert.ok(identity.includes('UserGroupNameRef:'), 'expected UserGroupNameRef schema in generated identity-access types');
  const groupRef = schemaBlock(identity, 'UserGroupNameRef');
  assert.ok(groupRef.includes('id: string;'), 'expected UserGroupNameRef.id');
  assert.ok(groupRef.includes('name: string;'), 'expected UserGroupNameRef.name');
  const user = schemaBlock(identity, 'User');
  assert.ok(user.includes('readonly displayName?: string;'), 'expected User.displayName readOnly');
  assert.ok(
    user.includes('userGroups?: components["schemas"]["UserGroupNameRef"][]'),
    'expected User.userGroups to be an array of UserGroupNameRef',
  );
  const memberRef = schemaBlock(identity, 'UserGroupMemberRef');
  assert.ok(memberRef.includes('readonly displayName?: string;'), 'expected UserGroupMemberRef.displayName readOnly');
  const member = schemaBlock(identity, 'UserGroupMember');
  assert.ok(member.includes('readonly displayName?: string;'), 'expected UserGroupMember.displayName readOnly');
  assert.ok(
    operationDescription(identity, 'getUser').includes('displayName'),
    'expected getUser to document the resolved displayName',
  );
  assert.ok(
    operationDescription(identity, 'getUser').includes('userGroups'),
    'expected getUser to document the userGroups memberships',
  );
});

test('generated identity-access deleteUserGroup declares the GroupOwnsProjects 409', () => {
  const deleteGroup = operationBlock(identity, 'deleteUserGroup');
  assert.ok(deleteGroup.includes('409: {'), 'expected deleteUserGroup to declare the 409 response');
  assert.ok(deleteGroup.includes('GroupOwnsProjects'), 'expected deleteUserGroup 409 to name GroupOwnsProjects');
  assert.ok(
    deleteGroup.includes('components["schemas"]["Error"]'),
    'expected deleteUserGroup 409 to return the TMF Error schema',
  );
  assert.ok(
    identity.includes('deleting a user group that owns a project'),
    'expected the shared Conflict response description to cover GroupOwnsProjects',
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
