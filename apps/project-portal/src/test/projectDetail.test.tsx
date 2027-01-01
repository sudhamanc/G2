/**
 * Task 10.4 — project detail checklist panels + gate actions.
 * Task 10.9 — revised-spec closure refusals.
 * Task 5.4 — owners by name and the people-only task-transfer picker.
 *
 * Verifies: handoff/closure panels with item state and completing actor +
 * timestamp; the complete action with confirmation (`checklist-item-{itemId}`,
 * `checklist-complete-{itemId}`); the gate indication; a gate refusal renders
 * the 409's `openItems[]` named list (`gate-open-items`) instead of proceeding
 * and the project does NOT become ready; completing the last mandatory item
 * clears the gate via the checklist event + project refetch and the
 * ready-for-execution action then succeeds (`gate-banner-ready`); a close
 * refused for `MissingCustomerAcceptance` renders `gate-missing-acceptance`
 * naming the missing acceptance and the project stays active; a close refused
 * for `NoClosureChecklist` renders `gate-no-closure-checklist`; the reserved
 * `customerAcceptance` item carries the evidence field
 * (`checklist-acceptance-evidence`) and completing it with evidence `ev-1`
 * sends the reference and shows complete with actor + timestamp.
 *
 * Task 5.4: the project owner and every task owner render `ownerDisplayName`
 * (identifier only when the directory records neither name nor email; the
 * group's name for a group-owned project; never the identifier substituted
 * for a recorded name); task transfer uses the people-only
 * `EligibleTargetDialog` (the task's current owner is excluded server-side; no
 * typed identifier input; a transferred task shows the new owner by name); a
 * task-transfer refusal renders through `RefusalNotice` with message, reason
 * and correlation id; an `internalReadOnly` caller sees no mutating control.
 */
import { describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderRoute, fakePmClient, projectFixture } from '@/test/helpers';
import { ROLES } from '@/lib/roles';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import type { components } from '@galaxy/api-clients/generated/project-management';

type ProjectChecklistItem = components['schemas']['ProjectChecklistItem'];
type ProjectTask = components['schemas']['ProjectTask'];
type AssignmentTargetEntry = components['schemas']['AssignmentTargetEntry'];
type CustomerProject = components['schemas']['CustomerProject'];

const PM = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };

interface DetailState {
  ready: boolean;
  items: ProjectChecklistItem[];
  closureItems: ProjectChecklistItem[];
  hasClosureChecklist: boolean;
  acceptanceCaptured: boolean;
  /** Server-side the project is already closed (stale active page) — PATCH 409 ProjectClosed. */
  staleClosed: boolean;
  /** Project owner fields as the API returns them. */
  ownerUserId: string | null;
  ownerDisplayName: string | null;
  ownerGroupId: string | null;
  ownerGroupName: string | null;
  /** Project tasks returned by GET projectTask. */
  tasks: ProjectTask[];
  /** Eligible people returned by GET assignmentTarget for a task scope. */
  assignmentTargets: AssignmentTargetEntry[];
  /** When set, POST projectTask/{id}/transfer is refused with this TMF error body. */
  taskTransferRefusal: Record<string, unknown> | null;
  /** Display names the fake directory resolves for a transferred task's new owner. */
  displayNames: Record<string, string>;
}

function itemFixture(overrides: Partial<ProjectChecklistItem> & { id: string }): ProjectChecklistItem {
  return {
    href: `/tmf-api/projectManagement/v5/projectChecklistItem/${overrides.id}`,
    '@type': 'ProjectChecklistItem',
    projectChecklistId: 'cl-handoff',
    label: `Item ${overrides.id}`,
    mandatory: false,
    state: 'open',
    ...overrides,
  };
}

function taskFixture(overrides: Partial<ProjectTask> & { id: string }): ProjectTask {
  return {
    href: `/tmf-api/projectManagement/v5/projectTask/${overrides.id}`,
    '@type': 'ProjectTask',
    customerProjectId: 'proj-1',
    title: `Task ${overrides.id}`,
    status: 'open',
    ...overrides,
  };
}

function projectFromState(state: DetailState, overrides: Partial<CustomerProject> = {}): CustomerProject {
  return projectFixture({
    id: 'proj-1',
    name: 'Acme rollout',
    ownerUserId: state.ownerUserId,
    ownerDisplayName: state.ownerDisplayName,
    ownerGroupId: state.ownerGroupId,
    ownerGroupName: state.ownerGroupName,
    executionReadiness: state.ready ? 'ready' : 'pending',
    ...overrides,
  });
}

function filterTargets(
  entries: AssignmentTargetEntry[],
  query?: Record<string, unknown>,
): AssignmentTargetEntry[] {
  const search = typeof query?.search === 'string' ? query.search.trim().toLowerCase() : '';
  if (!search) return entries;
  return entries.filter(
    (entry) =>
      entry.displayName.toLowerCase().includes(search) ||
      (entry.userGroups ?? []).some((group) => group.name.toLowerCase().includes(search)),
  );
}

function detailClient(state: DetailState) {
  return fakePmClient({
    GET: async (path, query) => {
      if (path.includes('assignmentTarget')) {
        return { data: filterTargets(state.assignmentTargets, query) };
      }
      if (path.includes('/customerProject/')) {
        return { data: projectFromState(state) };
      }
      if (/\/projectChecklist(\?|$)/.test(path)) {
        return {
          data: [
            { id: 'cl-handoff', href: '/x', '@type': 'ProjectChecklist', customerProjectId: 'proj-1', kind: 'handoff', templateId: 'tpl-1', createdDate: '2026-12-01T10:00:00Z' },
            ...(state.hasClosureChecklist
              ? [{ id: 'cl-closure', href: '/x', '@type': 'ProjectChecklist', customerProjectId: 'proj-1', kind: 'closure', templateId: 'tpl-2', createdDate: '2026-12-01T10:00:00Z' }]
              : []),
          ],
        };
      }
      if (path.includes('projectChecklistItem')) {
        // Discriminate the two item queries by the checklist id filter.
        const checklistId = typeof query?.projectChecklistId === 'string' ? query.projectChecklistId : 'cl-handoff';
        return { data: checklistId === 'cl-closure' ? state.closureItems : state.items };
      }
      if (path.includes('projectTask')) {
        return { data: state.tasks };
      }
      return { data: [] };
    },
    POST: async (path, body, pathParams) => {
      if (path.includes('/readyForExecution')) {
        const openMandatory = state.items.filter((i) => i.mandatory && i.state === 'open');
        if (openMandatory.length > 0) {
          throw new ApiError(
            parseTmfError(409, {
              code: 'Conflict',
              reason: 'OpenMandatoryChecklistItems',
              message: `Open mandatory handoff items: ${openMandatory.map((i) => i.label).join(', ')}`,
              openItems: openMandatory.map((i) => ({ id: i.id, label: i.label, mandatory: true })),
            }, null),
          );
        }
        state.ready = true;
        return { data: projectFromState(state, { executionReadiness: 'ready' }) };
      }
      if (path.includes('/complete')) {
        const itemId = String(pathParams?.id ?? '');
        const target = [...state.items, ...state.closureItems].find((i) => i.id === itemId);
        if (target) {
          target.state = 'complete';
          target.completedByUserId = 'pm-1';
          target.completedAt = '2026-12-19T12:00:00Z';
          if (target.itemKey === 'customerAcceptance') state.acceptanceCaptured = true;
        }
        return { data: target ?? itemFixture({ id: itemId }) };
      }
      if (path.includes('/projectTask/') && path.includes('/transfer')) {
        if (state.taskTransferRefusal) return { error: state.taskTransferRefusal };
        const taskId = String(pathParams?.id ?? '');
        const targetOwner =
          typeof (body as { targetOwner?: string } | undefined)?.targetOwner === 'string'
            ? (body as { targetOwner: string }).targetOwner
            : '';
        const index = state.tasks.findIndex((t) => t.id === taskId);
        const ownerDisplayName = state.displayNames[targetOwner] ?? targetOwner;
        const updated: ProjectTask = {
          ...(index >= 0 ? state.tasks[index] : taskFixture({ id: taskId })),
          owner: targetOwner,
          ownerDisplayName,
        };
        if (index >= 0) state.tasks[index] = updated;
        return { data: updated };
      }
      void body;
      return { data: {} };
    },
    PATCH: async (_path, body) => {
      const patch = (body ?? {}) as { state?: string };
      if (patch.state === 'closed') {
        if (state.staleClosed) {
          throw new ApiError(
            parseTmfError(409, {
              code: 'Conflict',
              reason: 'ProjectClosed',
              message: 'The project is closed and rejects every mutation.',
            }, null),
          );
        }
        // Revised-spec closure gate, pinned order (contract 1.5.0).
        if (!state.hasClosureChecklist) {
          throw new ApiError(
            parseTmfError(409, {
              code: 'Conflict',
              reason: 'NoClosureChecklist',
              message: 'Cannot close: the project has no closure checklist.',
            }, null),
          );
        }
        const openMandatory = state.closureItems.filter((i) => i.mandatory && i.state === 'open');
        if (openMandatory.length > 0) {
          throw new ApiError(
            parseTmfError(409, {
              code: 'Conflict',
              reason: 'OpenMandatoryClosureItems',
              message: `Open mandatory closure items: ${openMandatory.map((i) => i.label).join(', ')}`,
              openItems: openMandatory.map((i) => ({ id: i.id, label: i.label, mandatory: true })),
            }, null),
          );
        }
        if (!state.acceptanceCaptured) {
          throw new ApiError(
            parseTmfError(409, {
              code: 'Conflict',
              reason: 'MissingCustomerAcceptance',
              message: 'Cannot close: the project has no captured customer acceptance.',
            }, null),
          );
        }
        return { data: projectFromState(state, { state: 'closed' }) };
      }
      return { data: {} };
    },
  });
}

function freshState(): DetailState {
  return {
    ready: false,
    items: [
      itemFixture({ id: 'ci-m', label: 'Sign off site survey', mandatory: true, projectChecklistId: 'cl-handoff' }),
      itemFixture({ id: 'ci-o', label: 'Collect final drawings', mandatory: false, projectChecklistId: 'cl-handoff' }),
    ],
    closureItems: [itemFixture({ id: 'cl-m', label: 'Customer acceptance', mandatory: true, itemKey: 'customerAcceptance', projectChecklistId: 'cl-closure' })],
    hasClosureChecklist: true,
    acceptanceCaptured: false,
    staleClosed: false,
    ownerUserId: 'pm-1',
    ownerDisplayName: 'pm-1@example.internal',
    ownerGroupId: null,
    ownerGroupName: null,
    tasks: [],
    assignmentTargets: [],
    taskTransferRefusal: null,
    displayNames: {
      'pm-1': 'pm-1@example.internal',
      'pm-2': 'pm-2@example.internal',
    },
  };
}

describe('project detail — checklists + gates (task 10.4)', () => {
  it('renders the handoff and closure panels with item state and test ids', async () => {
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(freshState()) });
    expect(await screen.findByTestId('handoff-checklist-panel')).toBeInTheDocument();
    expect(screen.getByTestId('closure-checklist-panel')).toBeInTheDocument();
    expect(await screen.findByTestId('checklist-item-ci-m')).toBeInTheDocument();
    expect(screen.getByTestId('checklist-complete-ci-m')).toBeInTheDocument();
    expect(screen.getByTestId('checklist-item-ci-o')).toBeInTheDocument();
    expect(screen.getByTestId('gate-banner-pending')).toBeInTheDocument();
  });

  it('a gate refusal names the open items and the project does not become ready', async () => {
    const user = userEvent.setup();
    const state = freshState();
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    await user.click(await screen.findByTestId('ready-for-execution'));
    await user.click(screen.getByTestId('ready-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-open-items')).toBeInTheDocument();
    });
    // The refusal names the open mandatory item by label.
    expect(screen.getByTestId('gate-open-items')).toHaveTextContent('Sign off site survey');
    expect(screen.getByTestId('gate-open-item-ci-m')).toBeInTheDocument();
    // The project did NOT become ready.
    expect(screen.queryByTestId('gate-banner-ready')).not.toBeInTheDocument();
    expect(screen.getByTestId('gate-banner-pending')).toBeInTheDocument();
  });

  it('completing the last mandatory item clears the gate and ready then succeeds', async () => {
    const user = userEvent.setup();
    const state = freshState();
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });

    // Complete the mandatory handoff item (with confirmation).
    await user.click(await screen.findByTestId('checklist-complete-ci-m'));
    await user.click(screen.getByTestId('checklist-complete-confirm-ci-m'));
    // The item shows complete with the actor + timestamp after the refetch.
    await vi.waitFor(() => {
      expect(screen.getByTestId('checklist-completed-by-ci-m')).toHaveTextContent('pm-1');
    });

    // The gate cleared: marking ready now succeeds from the portal.
    await user.click(screen.getByTestId('ready-for-execution'));
    await user.click(screen.getByTestId('ready-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-banner-ready')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('gate-open-items')).not.toBeInTheDocument();
  });

  it('completed items render the completing actor and timestamp', async () => {
    const state = freshState();
    state.items[0] = { ...state.items[0], state: 'complete', completedByUserId: 'pm-1', completedAt: '2026-12-18T09:30:00Z' };
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    expect(await screen.findByTestId('checklist-completed-by-ci-m')).toHaveTextContent('pm-1');
    expect(screen.getByTestId('checklist-completed-by-ci-m')).toHaveTextContent('2026');
    // A complete item offers no complete control.
    expect(screen.queryByTestId('checklist-complete-ci-m')).not.toBeInTheDocument();
  });

  it('the close action reports the open closure items instead of closing', async () => {
    const user = userEvent.setup();
    const state = freshState();
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    await user.click(await screen.findByTestId('close-project'));
    await user.click(screen.getByTestId('close-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-open-items')).toBeInTheDocument();
    });
    expect(screen.getByTestId('gate-open-items')).toHaveTextContent('Customer acceptance');
    // The project stays open.
    expect(screen.queryByTestId('gate-banner-closed')).not.toBeInTheDocument();
    expect(screen.getByTestId('project-state')).toHaveTextContent('active');
  });

  it('a close attempt with no captured acceptance renders gate-missing-acceptance and the project stays active', async () => {
    const user = userEvent.setup();
    const state = freshState();
    // The reserved acceptance item is complete but no acceptance record exists.
    state.closureItems = [
      itemFixture({
        id: 'cl-m',
        label: 'Customer acceptance',
        mandatory: true,
        itemKey: 'customerAcceptance',
        state: 'complete',
        completedByUserId: 'pm-1',
        completedAt: '2026-12-18T09:30:00Z',
        projectChecklistId: 'cl-closure',
      }),
    ];
    state.acceptanceCaptured = false;
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    await user.click(await screen.findByTestId('close-project'));
    await user.click(screen.getByTestId('close-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-missing-acceptance')).toBeInTheDocument();
    });
    // The refusal names the missing customer acceptance.
    expect(screen.getByTestId('gate-missing-acceptance')).toHaveTextContent(/customer acceptance/i);
    expect(screen.queryByTestId('gate-open-items')).not.toBeInTheDocument();
    expect(screen.queryByTestId('gate-no-closure-checklist')).not.toBeInTheDocument();
    // The project remains active — the close did not proceed.
    expect(screen.queryByTestId('gate-banner-closed')).not.toBeInTheDocument();
    expect(screen.getByTestId('project-state')).toHaveTextContent('active');
  });

  it('a close attempt with no closure checklist renders gate-no-closure-checklist', async () => {
    const user = userEvent.setup();
    const state = freshState();
    state.hasClosureChecklist = false;
    state.closureItems = [];
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    await user.click(await screen.findByTestId('close-project'));
    await user.click(screen.getByTestId('close-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-no-closure-checklist')).toBeInTheDocument();
    });
    expect(screen.getByTestId('gate-no-closure-checklist')).toHaveTextContent(/closure checklist/i);
    expect(screen.queryByTestId('gate-open-items')).not.toBeInTheDocument();
    expect(screen.queryByTestId('gate-banner-closed')).not.toBeInTheDocument();
    expect(screen.getByTestId('project-state')).toHaveTextContent('active');
  });

  it('completing the reserved customerAcceptance item with evidence ev-1 shows complete with actor and timestamp', async () => {
    const user = userEvent.setup();
    const state = freshState();
    const pm = detailClient(state);
    await renderRoute('/projects/proj-1', { user: PM, pm });

    // The evidence field belongs to the reserved customerAcceptance item.
    const evidenceInput = await screen.findByTestId('checklist-acceptance-evidence');
    await user.type(evidenceInput, 'ev-1');

    await user.click(screen.getByTestId('checklist-complete-cl-m'));
    await user.click(screen.getByTestId('checklist-complete-confirm-cl-m'));

    await vi.waitFor(() => {
      expect(screen.getByTestId('checklist-completed-by-cl-m')).toHaveTextContent('pm-1');
    });
    expect(screen.getByTestId('checklist-completed-by-cl-m')).toHaveTextContent('2026');
    // A complete item offers no complete control or evidence field.
    expect(screen.queryByTestId('checklist-complete-cl-m')).not.toBeInTheDocument();
    expect(screen.queryByTestId('checklist-acceptance-evidence')).not.toBeInTheDocument();

    // The evidence reference reached the API on the completion call.
    const completeCall = pm.calls.find(
      (c) => c.method === 'POST' && c.path.includes('/projectChecklistItem/') && c.path.includes('/complete'),
    );
    expect(completeCall?.body).toEqual({ evidenceReference: 'ev-1' });
  });

  it('an unclassified 409 conflict falls back to the plain refusal message', async () => {
    const user = userEvent.setup();
    const state = freshState();
    state.staleClosed = true;
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    await user.click(await screen.findByTestId('close-project'));
    await user.click(screen.getByTestId('close-confirm'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('gate-action-error')).toHaveTextContent('closed and rejects');
    });
    expect(screen.queryByTestId('gate-open-items')).not.toBeInTheDocument();
    expect(screen.queryByTestId('gate-missing-acceptance')).not.toBeInTheDocument();
    expect(screen.queryByTestId('gate-no-closure-checklist')).not.toBeInTheDocument();
  });

  it('the detail view never uses dangerouslySetInnerHTML (S15)', () => {
    const src = readFileSync(path.resolve(import.meta.dirname, '../routes/ProjectDetailView.tsx'), 'utf8');
    // Prose in comments may name the rule; the JSX prop assignment must never appear.
    expect(src).not.toMatch(/dangerouslySetInnerHTML\s*=/);
  });

  it('read-only users see the panels without controls', async () => {
    const state = freshState();
    state.tasks = [
      taskFixture({ id: 't-1', title: 'Confirm Site A access window', owner: 'pm-1', ownerDisplayName: 'pm-1@example.internal' }),
    ];
    await renderRoute('/projects/proj-1', {
      user: { sub: 'ro-1', groups: [ROLES.internalReadOnly] },
      pm: detailClient(state),
    });
    expect(await screen.findByTestId('handoff-checklist-panel')).toBeInTheDocument();
    expect(await screen.findByTestId('checklist-item-ci-m')).toBeInTheDocument();
    expect(screen.queryByTestId('checklist-complete-ci-m')).not.toBeInTheDocument();
    expect(screen.queryByTestId('ready-for-execution')).not.toBeInTheDocument();
    expect(screen.queryByTestId('close-project')).not.toBeInTheDocument();
    // Every task mutating control is hidden for the read-only caller.
    expect(screen.queryByTestId('task-recall-t-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('task-bypass-t-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('task-transfer-t-1')).not.toBeInTheDocument();
    // The owner is still shown by name in read-only mode.
    expect(screen.getByTestId('task-owner-t-1')).toHaveTextContent('pm-1@example.internal');
  });
});

describe('project detail — owners by name (task 5.4)', () => {
  it('shows the project owner by display name from the response', async () => {
    const state = freshState();
    state.ownerUserId = 'pm-2';
    state.ownerDisplayName = 'pm-2@example.internal';
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    expect(await screen.findByTestId('project-owner')).toHaveTextContent('pm-2@example.internal');
  });

  it('shows a recorded display name and never substitutes the owner identifier', async () => {
    const state = freshState();
    state.ownerUserId = 'pm-2';
    state.ownerDisplayName = 'Priya Nair';
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    const owner = await screen.findByTestId('project-owner');
    expect(owner).toHaveTextContent('Priya Nair');
    expect(owner).not.toHaveTextContent('pm-2');
  });

  it('shows an identifier-only owner by identifier and fabricates no email or name', async () => {
    const state = freshState();
    state.ownerUserId = 'pm-noemail';
    state.ownerDisplayName = 'pm-noemail';
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    const owner = await screen.findByTestId('project-owner');
    expect(owner).toHaveTextContent('pm-noemail');
    expect(owner).not.toHaveTextContent('@');
  });

  it('a group-owned project shows the owning group by name', async () => {
    const state = freshState();
    state.ownerUserId = null;
    state.ownerGroupId = 'g-1';
    state.ownerGroupName = 'Connectivity PMs';
    state.ownerDisplayName = 'Connectivity PMs';
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    const owner = await screen.findByTestId('project-owner');
    expect(owner).toHaveTextContent('Connectivity PMs');
  });

  it('renders task owners by display name and never substitutes the identifier', async () => {
    const state = freshState();
    state.tasks = [
      taskFixture({ id: 't-1', title: 'Confirm Site A access window', owner: 'pm-1', ownerDisplayName: 'pm-1@example.internal' }),
      taskFixture({ id: 't-2', title: 'Schedule site handover', owner: 'pm-noemail', ownerDisplayName: 'pm-noemail' }),
      taskFixture({ id: 't-3', title: 'Unassigned task', owner: null, ownerDisplayName: null }),
      taskFixture({ id: 't-4', title: 'Recorded name task', owner: 'pm-2', ownerDisplayName: 'Priya Nair' }),
      taskFixture({ id: 't-5', title: 'Unlabeled task', owner: 'pm-9' }),
    ];
    await renderRoute('/projects/proj-1', { user: PM, pm: detailClient(state) });
    expect(await screen.findByTestId('task-owner-t-1')).toHaveTextContent('pm-1@example.internal');
    expect(screen.getByTestId('task-owner-t-2')).toHaveTextContent('pm-noemail');
    expect(screen.getByTestId('task-owner-t-3')).toHaveTextContent('unassigned');
    expect(screen.getByTestId('task-owner-t-4')).toHaveTextContent('Priya Nair');
    expect(screen.getByTestId('task-owner-t-4')).not.toHaveTextContent('pm-2');
    // A missing label is never filled from the owner identifier.
    expect(screen.getByTestId('task-owner-t-5')).not.toHaveTextContent('pm-9');
    expect(screen.getByTestId('task-owner-t-5')).toHaveTextContent('—');
  });
});

describe('project detail — task transfer picker (task 5.4)', () => {
  function transferState(): DetailState {
    const state = freshState();
    state.tasks = [
      taskFixture({ id: 't-1', title: 'Confirm Site A access window', owner: 'pm-1', ownerDisplayName: 'pm-1@example.internal' }),
    ];
    state.assignmentTargets = [
      {
        id: 'pm-2',
        kind: 'person',
        displayName: 'pm-2@example.internal',
        userGroups: [{ id: 'g-1', name: 'Connectivity PMs' }],
      },
    ];
    return state;
  }

  it('offers a people-only searchable list with names and group names and no typed identifier input, then sends targetOwner', async () => {
    const user = userEvent.setup();
    const pm = detailClient(transferState());
    await renderRoute('/projects/proj-1', { user: PM, pm });
    await user.click(await screen.findByTestId('task-transfer-t-1'));
    const dialog = screen.getByTestId('task-transfer-dialog');

    // The option shows the display name and the names of the person's user groups.
    const option = await screen.findByTestId('task-transfer-picker-option-pm-2');
    expect(option).toHaveTextContent('pm-2@example.internal');
    expect(option).toHaveTextContent('Connectivity PMs');
    // The task's current owner (excluded server-side) and an ineligible user are never offered.
    expect(screen.queryByTestId('task-transfer-picker-option-pm-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('task-transfer-picker-option-pm-4')).not.toBeInTheDocument();
    // People-only: no user-group tab.
    expect(screen.queryByTestId('task-transfer-tab-group')).not.toBeInTheDocument();
    // No field accepts a typed user identifier.
    const inputs = dialog.querySelectorAll('input');
    expect(inputs).toHaveLength(1);
    expect(inputs[0]).toHaveAttribute('type', 'search');
    expect(inputs[0]).toHaveAttribute('role', 'combobox');
    expect(dialog.querySelector('[data-testid$="-target"]')).toBeNull();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();

    // Typing filters through the server-mode eligible-target read for the task.
    await user.type(screen.getByTestId('task-transfer-picker-search'), 'pm-2');
    await vi.waitFor(
      () => {
        const call = pm.calls.find(
          (c) =>
            c.method === 'GET' &&
            c.path.includes('assignmentTarget') &&
            c.query?.projectTaskId === 't-1' &&
            c.query?.search === 'pm-2',
        );
        expect(call).toBeDefined();
        expect(call?.query).toEqual({
          projectTaskId: 't-1',
          kind: 'person',
          limit: 50,
          search: 'pm-2',
        });
      },
      { timeout: 2000 },
    );

    await user.click(await screen.findByTestId('task-transfer-picker-option-pm-2'));
    await user.click(screen.getByTestId('task-transfer-confirm'));
    await vi.waitFor(() => {
      const call = pm.calls.find(
        (c) => c.method === 'POST' && c.path.includes('/projectTask/') && c.path.includes('/transfer'),
      );
      expect(call).toBeDefined();
      expect(call?.body).toEqual({ targetOwner: 'pm-2' });
    });
    await vi.waitFor(() => {
      expect(screen.queryByTestId('task-transfer-dialog')).not.toBeInTheDocument();
    });
    // The transferred task shows the new owner by display name after the refetch.
    await vi.waitFor(() => {
      expect(screen.getByTestId('task-owner-t-1')).toHaveTextContent('pm-2@example.internal');
    });
  });

  it('renders a task-transfer refusal through RefusalNotice with message, reason and correlation id and keeps the old owner', async () => {
    const user = userEvent.setup();
    const state = transferState();
    state.taskTransferRefusal = {
      status: 400,
      code: '400',
      reason: 'InvalidTarget',
      message: "User 'pm-2' is not active",
      correlationId: 'corr-3',
    };
    const pm = detailClient(state);
    await renderRoute('/projects/proj-1', { user: PM, pm });
    await user.click(await screen.findByTestId('task-transfer-t-1'));
    await user.click(await screen.findByTestId('task-transfer-picker-option-pm-2'));
    await user.click(screen.getByTestId('task-transfer-confirm'));
    const notice = await screen.findByTestId('refusal-notice');
    expect(notice).toHaveAttribute('data-variant', 'refusal');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent("User 'pm-2' is not active");
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('InvalidTarget');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-3');
    // The dialog stays open and the owner is unchanged.
    expect(screen.getByTestId('task-transfer-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('task-owner-t-1')).toHaveTextContent('pm-1@example.internal');
  });
});
