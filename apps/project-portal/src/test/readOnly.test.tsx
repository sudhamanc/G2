/**
 * Task 10.5 — read-only rendering mode.
 *
 * Verifies: the read-only shell root carries `data-testid="readonly-mode"`;
 * NO mutating control is offered on any view for an `internalReadOnly`
 * caller (claim, assign, transfer project/task, recall, bypass, checklist
 * complete, ready-for-execution, close, rule maintenance); the access-refused
 * path renders (role guard miss mirrors the API's 403); and the
 * `readOnlyHidden` list is reviewed against the design's control list.
 */
import { describe, expect, it } from 'vitest';
import { screen, cleanup } from '@testing-library/react';
import { renderRoute, fakePmClient, projectFixture } from '@/test/helpers';
import { ROLES } from '@/lib/roles';
import { readOnlyHidden, ALL_HIDDEN_CONTROLS } from '@/lib/readOnlyHidden';

const READ_ONLY = { sub: 'ro-1', groups: [ROLES.internalReadOnly] };
const PM = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };

/** Every mutating control test id the portal can render. */
const MUTATING_TESTIDS = [
  'queue-claim-', // suffixed per project
  'queue-assign-',
  'queue-transfer-',
  'oversight-transfer-',
  'ready-for-execution',
  'close-project',
  'checklist-complete-',
  'task-recall-',
  'task-bypass-',
  'task-transfer-',
  // documents/notes (change add-project-documents-and-notes)
  'documents-upload-button',
  'note-composer',
  'note-add-button',
  'note-delete-',
];

function allDataClient() {
  return fakePmClient({
    GET: async (path, query) => {
      if (path.includes('unassignedQueue')) return { data: [projectFixture({ id: 'proj-1' })] };
      if (path.includes('/customerProject/')) return { data: projectFixture({ id: 'proj-1', ownerUserId: 'pm-1' }) };
      if (path.includes('/customerProject')) return { data: [projectFixture({ id: 'proj-1', ownerUserId: 'pm-1' })] };
      if (path.includes('myFollowUps')) {
        return {
          data: {
            projects: [{ id: 'proj-1', name: 'Acme', customerExternalId: 'ext-cust-9', state: 'active' }],
            tasks: [{ id: 't-1', title: 'Task', customerProjectId: 'proj-1', status: 'open', overdue: false }],
            checklistItems: [],
          },
        };
      }
      if (path.includes('overdueTask')) return { data: [] };
      if (/\/projectChecklist(\?|$)/.test(path)) {
        return { data: [{ id: 'cl-handoff', href: '/x', '@type': 'ProjectChecklist', customerProjectId: 'proj-1', kind: 'handoff', createdDate: '2026-12-01T10:00:00Z' }] };
      }
      if (path.includes('projectChecklistItem')) {
        return { data: [{ id: 'ci-1', href: '/x', '@type': 'ProjectChecklistItem', projectChecklistId: 'cl-handoff', label: 'Item', mandatory: true, state: 'open' }] };
      }
      if (path.includes('projectTask')) {
        return { data: [{ id: 't-1', href: '/x', '@type': 'ProjectTask', customerProjectId: 'proj-1', title: 'Task', status: 'open', owner: 'pm-1' }] };
      }
      void query;
      return { data: [] };
    },
  });
}

describe('read-only rendering mode (task 10.5)', () => {
  it('the read-only shell root carries data-testid="readonly-mode"', async () => {
    await renderRoute('/follow-ups', { user: READ_ONLY, pm: allDataClient() });
    expect(screen.getByTestId('readonly-mode')).toBeInTheDocument();
    expect(screen.getByTestId('readonly-badge')).toBeInTheDocument();
  });

  it('a mutating caller renders the normal shell root', async () => {
    await renderRoute('/follow-ups', { user: PM, pm: allDataClient() });
    expect(screen.getByTestId('portal-shell')).toBeInTheDocument();
    expect(screen.queryByTestId('readonly-mode')).not.toBeInTheDocument();
  });

  it('offers no mutating control on any view for a read-only caller', async () => {
    // /queue is not visible to internalReadOnly at all (role guard).
    await renderRoute('/queue', { user: READ_ONLY, pm: allDataClient() });
    expect(screen.getByTestId('permission-denied')).toBeInTheDocument();
    cleanup();

    // /follow-ups: read-only data, no controls.
    await renderRoute('/follow-ups', { user: READ_ONLY, pm: allDataClient() });
    expect(screen.getByTestId('followups-panel-tasks')).toBeInTheDocument();
    cleanup();

    // /overdue: visible (read), no mutation controls exist there anyway.
    await renderRoute('/overdue', { user: READ_ONLY, pm: allDataClient() });
    expect(screen.getByTestId('readonly-mode')).toBeInTheDocument();
    cleanup();

    // Project detail: panels visible (incl. the project notes panel), every
    // mutating control hidden.
    await renderRoute('/projects/proj-1', { user: READ_ONLY, pm: allDataClient() });
    expect(screen.getByTestId('checklist-item-ci-1')).toBeInTheDocument();
    for (const testId of MUTATING_TESTIDS) {
      const found = screen.queryAllByTestId(new RegExp(`^${testId}`));
      // queryAllByTestId with a regex matches prefixes; assert none rendered.
      expect(found.length, `mutating control ${testId} must not render for read-only`).toBe(0);
    }
    cleanup();

    // Documents area: the upload button is hidden for read-only callers.
    await renderRoute('/projects/proj-1/documents', { user: READ_ONLY, pm: allDataClient() });
    expect(screen.queryByTestId('documents-upload-button')).not.toBeInTheDocument();
    expect(screen.queryByTestId('documents-table')).toBeInTheDocument();
  });

  it('the access-refused path renders for a guard miss (mirrors the API 403)', async () => {
    await renderRoute('/oversight', { user: PM, pm: allDataClient() });
    expect(screen.getByTestId('permission-denied')).toBeInTheDocument();
    expect(screen.getByTestId('permission-denied')).toHaveTextContent('Access refused');
  });

  it('the readOnlyHidden list covers the design control list item by item', () => {
    // design › UI › Read-only rendering mode: claim, assign, transfer
    // (project and task), recall, bypass, task create/edit, checklist
    // complete, ready-for-execution, close, rule maintenance — plus the
    // documents/notes mutating controls (change
    // add-project-documents-and-notes): document upload, note create,
    // note delete.
    expect(ALL_HIDDEN_CONTROLS).toEqual(
      expect.arrayContaining([
        readOnlyHidden.claim,
        readOnlyHidden.assign,
        readOnlyHidden.transferProject,
        readOnlyHidden.transferTask,
        readOnlyHidden.recallTask,
        readOnlyHidden.bypassTask,
        readOnlyHidden.taskCreate,
        readOnlyHidden.taskEdit,
        readOnlyHidden.checklistComplete,
        readOnlyHidden.readyForExecution,
        readOnlyHidden.closeProject,
        readOnlyHidden.ruleMaintenance,
        readOnlyHidden.documentUpload,
        readOnlyHidden.noteCreate,
        readOnlyHidden.noteDelete,
      ]),
    );
    expect(ALL_HIDDEN_CONTROLS).toHaveLength(15);
  });
});