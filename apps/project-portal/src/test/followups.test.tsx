/**
 * Task 10.2 — /follow-ups view.
 *
 * Verifies: the three panels (`followups-panel-{projects|tasks|checklistItems}`);
 * the aggregate lists only the caller's entries (the API scopes it — the view
 * renders what the caller-scoped aggregate returns); a transferred task moves
 * between the two users' lists WITHOUT reload (live event → cache
 * invalidation → refetch); overdue flag + due date render
 * (`followup-overdue-{taskId}`); and stored-XSS safety (S15): task titles and
 * checklist labels render as escaped text — no `dangerouslySetInnerHTML`.
 */
import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { renderRoute, fakePmClient, fakeTransport } from '@/test/helpers';
import { ROLES } from '@/lib/roles';
import { EVENT_TYPES } from '@/lib/events/invalidation';
import type { components } from '@galaxy/api-clients/generated/project-management';

type MyFollowUps = components['schemas']['MyFollowUps'];

const PM1 = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };

function followUpsFixture(overrides: Partial<MyFollowUps> = {}): MyFollowUps {
  return {
    projects: [
      { id: 'proj-1', name: 'Acme enterprise rollout', customerExternalId: 'ext-cust-9', state: 'active', executionReadiness: 'pending' },
    ],
    tasks: [
      { id: 't-1', title: 'Confirm Site A access window', customerProjectId: 'proj-1', status: 'open', dueDate: '2026-12-20T00:00:00Z', overdue: false },
      { id: 't-2', title: 'Collect final drawings', customerProjectId: 'proj-1', status: 'inProgress', dueDate: '2026-12-01T00:00:00Z', overdue: true },
    ],
    checklistItems: [
      { id: 'ci-1', label: 'Sign off site survey', customerProjectId: 'proj-1', mandatory: true, state: 'open', overdue: false },
    ],
    ...overrides,
  };
}

function followUpsClient(getImpl?: () => MyFollowUps) {
  let current = getImpl ? getImpl() : followUpsFixture();
  return {
    pm: fakePmClient({
      GET: async (path) => (path.includes('myFollowUps') ? { data: current } : { data: [] }),
    }),
    setCurrent: (next: MyFollowUps) => {
      current = next;
    },
  };
}

describe('/follow-ups (task 10.2)', () => {
  it('renders the three panels with the caller-scoped aggregate', async () => {
    await renderRoute('/follow-ups', { user: PM1, pm: followUpsClient().pm });
    expect(screen.getByTestId('followups-panel-projects')).toBeInTheDocument();
    expect(screen.getByTestId('followups-panel-tasks')).toBeInTheDocument();
    expect(screen.getByTestId('followups-panel-checklistItems')).toBeInTheDocument();
    // The caller's entries render…
    expect(screen.getByTestId('followups-panel-projects')).toHaveTextContent('Acme enterprise rollout');
    expect(screen.getByTestId('followups-panel-tasks')).toHaveTextContent('Confirm Site A access window');
    expect(screen.getByTestId('followups-panel-checklistItems')).toHaveTextContent('Sign off site survey');
    // …and nothing belonging to another user (the API never returns it; the
    // fixture is the caller-scoped aggregate).
    expect(screen.queryByText(/pm-2/)).not.toBeInTheDocument();
  });

  it('flags overdue tasks with the due date (followup-overdue-{taskId})', async () => {
    await renderRoute('/follow-ups', { user: PM1, pm: followUpsClient().pm });
    const overdueCell = screen.getByTestId('followup-overdue-t-2');
    expect(overdueCell).toHaveTextContent('Overdue');
    // The due date renders in the row (locale-independent: the year shows).
    const row = screen.getByTestId('followup-task-row-t-2');
    expect(row).toHaveTextContent('2026');
    // A non-overdue task shows no flag.
    expect(screen.getByTestId('followup-overdue-t-1')).toHaveTextContent('—');
  });

  it('a transferred task moves between the two users lists without reload', async () => {
    const transport = fakeTransport();
    const fixture = followUpsClient();
    await renderRoute('/follow-ups', { user: PM1, pm: fixture.pm, transport });
    expect(screen.getByTestId('followup-task-row-t-1')).toBeInTheDocument();

    // pm-1 transfers t-1 to pm-2: the API publishes the task-assignment event;
    // the invalidation map refetches the aggregate, which now lacks t-1.
    fixture.setCurrent(
      followUpsFixture({
        tasks: [
          { id: 't-2', title: 'Collect final drawings', customerProjectId: 'proj-1', status: 'inProgress', dueDate: '2026-12-01T00:00:00Z', overdue: true },
        ],
      }),
    );
    transport.emit({
      type: EVENT_TYPES.taskAssignmentChange,
      subject: 't-1',
      data: {
        projectTaskId: 't-1',
        customerProjectId: 'proj-1',
        action: 'transferred',
        previousOwnerUserId: 'pm-1',
        ownerUserId: 'pm-2',
        actorUserId: 'pm-1',
        changedAt: '2026-12-19T12:00:00Z',
      },
    });

    await vi.waitFor(() => {
      expect(screen.queryByTestId('followup-task-row-t-1')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('followup-task-row-t-2')).toBeInTheDocument();
    // No reload: the same document is still mounted.
    expect(document.querySelector('[data-testid="followups-panel-tasks"]')).not.toBeNull();
  });

  it('renders task titles and checklist labels as escaped text (S15 stored-XSS)', async () => {
    const xss = '<img src=x onerror=alert(1)>';
    const fixture = followUpsClient(() =>
      followUpsFixture({
        tasks: [{ id: 't-x', title: xss, customerProjectId: 'proj-1', status: 'open', dueDate: null, overdue: false }],
        checklistItems: [{ id: 'ci-x', label: xss, customerProjectId: 'proj-1', mandatory: false, state: 'open', overdue: false }],
      }),
    );
    const { container } = await renderRoute('/follow-ups', { user: PM1, pm: fixture.pm });
    // The markup renders as literal text — no element was injected.
    expect(container.querySelector('img')).toBeNull();
    expect(screen.getByTestId('followup-task-row-t-x')).toHaveTextContent(xss);
    expect(screen.getByTestId('followup-item-row-ci-x')).toHaveTextContent(xss);
  });

  it('shows empty states when the caller has no follow-ups', async () => {
    const empty = fakePmClient({
      GET: async (path) =>
        path.includes('myFollowUps')
          ? { data: { projects: [], tasks: [], checklistItems: [] } }
          : { data: [] },
    });
    await renderRoute('/follow-ups', { user: PM1, pm: empty });
    expect(screen.getByTestId('followups-panel-projects')).toHaveTextContent('No owned projects');
    expect(screen.getByTestId('followups-panel-tasks')).toHaveTextContent('No open tasks');
    expect(screen.getByTestId('followups-panel-checklistItems')).toHaveTextContent('No open checklist items');
  });
});