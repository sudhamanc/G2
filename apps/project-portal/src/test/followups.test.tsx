/**
 * Task 10.8 (revised-spec `/follow-ups`; originally task 10.2).
 *
 * Verifies: the view has TWO panels only — `followups-panel-projects` and
 * `followups-panel-tasks`; there is no `followups-panel-checklistItems` test
 * id and no checklist item renders (OM-PM-42 / D-FOLLOWUPS-CHECKLISTS); the
 * aggregate lists only the caller's entries (the API scopes it — the view
 * renders what the caller-scoped aggregate returns); a transferred task moves
 * between the two users' lists WITHOUT reload (live event → cache
 * invalidation → refetch); overdue flag + due date render
 * (`followup-overdue-{taskId}`); stored-XSS safety (S15): task titles render
 * as escaped text — no `dangerouslySetInnerHTML`; the ≤30 s fallback poll
 * remains 30000 ms.
 */
import { describe, expect, it, vi } from 'vitest';
import { screen, within } from '@testing-library/react';
import { renderRoute, fakePmClient, fakeTransport } from '@/test/helpers';
import { ROLES } from '@/lib/roles';
import { EVENT_TYPES, FALLBACK_POLL_MS } from '@/lib/events/invalidation';
import type { components } from '@galaxy/api-clients/generated/project-management';

type FollowUpProject = components['schemas']['MyFollowUpProject'];
type FollowUpTask = components['schemas']['MyFollowUpTask'];

/** Revised-spec `myFollowUps` aggregate: projects + tasks only (no checklistItems). */
interface FollowUpsAggregate {
  projects: FollowUpProject[];
  tasks: FollowUpTask[];
}

const PM1 = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };
const PM2 = { sub: 'pm-2', groups: [ROLES.customerProjectManager] };

function followUpsFixture(overrides: Partial<FollowUpsAggregate> = {}): FollowUpsAggregate {
  return {
    projects: [
      { id: 'proj-1', name: 'Acme enterprise rollout', customerExternalId: 'ext-cust-9', state: 'active', executionReadiness: 'pending', ownerDisplayName: 'pm-1@example.internal' },
    ],
    tasks: [
      { id: 't-1', title: 'Confirm Site A access window', customerProjectId: 'proj-1', status: 'open', dueDate: '2026-12-20T00:00:00Z', overdue: false, ownerDisplayName: 'pm-1@example.internal' },
      { id: 't-2', title: 'Collect final drawings', customerProjectId: 'proj-1', status: 'inProgress', dueDate: '2026-12-01T00:00:00Z', overdue: true, ownerDisplayName: 'pm-1@example.internal' },
    ],
    ...overrides,
  };
}

function followUpsClient(getImpl?: () => FollowUpsAggregate) {
  let current = getImpl ? getImpl() : followUpsFixture();
  return {
    pm: fakePmClient({
      GET: async (path) => (path.includes('myFollowUps') ? { data: current } : { data: [] }),
    }),
    setCurrent: (next: FollowUpsAggregate) => {
      current = next;
    },
  };
}

describe('/follow-ups (task 10.8 revised spec)', () => {
  it('renders two panels only with the caller-scoped aggregate and no checklist items', async () => {
    await renderRoute('/follow-ups', { user: PM1, pm: followUpsClient().pm });
    const projectsPanel = await screen.findByTestId('followups-panel-projects');
    const tasksPanel = await screen.findByTestId('followups-panel-tasks');
    // The checklist-items panel is removed from the revised-spec view.
    expect(screen.queryByTestId('followups-panel-checklistItems')).not.toBeInTheDocument();
    expect(screen.queryAllByTestId(/^followup-item/)).toHaveLength(0);
    expect(screen.queryByText(/checklist/i)).not.toBeInTheDocument();
    // The caller's entries render — including the in-progress task (ad hoc
    // tasks share the task shape and render through the same panel).
    expect(projectsPanel).toHaveTextContent('Acme enterprise rollout');
    expect(tasksPanel).toHaveTextContent('Confirm Site A access window');
    expect(tasksPanel).toHaveTextContent('Collect final drawings');
    // Links to the project are present.
    expect(screen.getByRole('link', { name: 'Acme enterprise rollout' })).toHaveAttribute('href', '/projects/proj-1');
    // …and nothing belonging to another user (the API never returns it; the
    // fixture is the caller-scoped aggregate).
    expect(screen.queryByText(/pm-2/)).not.toBeInTheDocument();
  });

  it('flags overdue tasks with the due date (followup-overdue-{taskId})', async () => {
    await renderRoute('/follow-ups', { user: PM1, pm: followUpsClient().pm });
    const overdueCell = await screen.findByTestId('followup-overdue-t-2');
    expect(overdueCell).toHaveTextContent('Overdue');
    // The due date renders in the row (locale-independent: the year shows).
    const row = screen.getByTestId('followup-task-row-t-2');
    expect(row).toHaveTextContent('2026');
    // A non-overdue task shows no flag.
    expect(screen.getByTestId('followup-overdue-t-1')).toHaveTextContent('—');
  });

  it('a transferred task leaves pm-1 and appears in pm-2 without reload', async () => {
    const pm1 = followUpsClient();
    const pm2 = followUpsClient(() => followUpsFixture({ projects: [], tasks: [] }));
    const transport1 = fakeTransport();
    const transport2 = fakeTransport();
    const view1 = await renderRoute('/follow-ups', { user: PM1, pm: pm1.pm, transport: transport1 });
    const view2 = await renderRoute('/follow-ups', { user: PM2, pm: pm2.pm, transport: transport2 });
    await within(view1.container).findByTestId('followup-task-row-t-1');
    await within(view2.container).findByText('No open tasks');
    expect(within(view2.container).queryByTestId('followup-task-row-t-1')).not.toBeInTheDocument();

    // pm-1 transfers t-1 to pm-2: the API publishes the task-assignment event;
    // the invalidation map refetches each user's aggregate, which now shows
    // t-1 only for pm-2.
    pm1.setCurrent(
      followUpsFixture({
        projects: [],
        tasks: [
          { id: 't-2', title: 'Collect final drawings', customerProjectId: 'proj-1', status: 'inProgress', dueDate: '2026-12-01T00:00:00Z', overdue: true },
        ],
      }),
    );
    pm2.setCurrent(
      followUpsFixture({
        projects: [],
        tasks: [
          { id: 't-1', title: 'Confirm Site A access window', customerProjectId: 'proj-1', status: 'open', dueDate: '2026-12-20T00:00:00Z', overdue: false },
        ],
      }),
    );
    const event = {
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
    };
    transport1.emit(event);
    transport2.emit(event);

    await vi.waitFor(() => {
      expect(within(view1.container).queryByTestId('followup-task-row-t-1')).not.toBeInTheDocument();
    });
    await vi.waitFor(() => {
      expect(within(view2.container).getByTestId('followup-task-row-t-1')).toBeInTheDocument();
    });
    expect(within(view1.container).getByTestId('followup-task-row-t-2')).toBeInTheDocument();
    // No reload: both views stay mounted under their original panels.
    expect(within(view1.container).getByTestId('followups-panel-tasks')).toBeInTheDocument();
    expect(within(view2.container).getByTestId('followups-panel-tasks')).toBeInTheDocument();
    expect(within(view2.container).queryByTestId('followups-panel-checklistItems')).not.toBeInTheDocument();
  });

  it('renders task titles as escaped text (S15 stored-XSS)', async () => {
    const xss = '<img src=x onerror=alert(1)>';
    const fixture = followUpsClient(() =>
      followUpsFixture({
        tasks: [{ id: 't-x', title: xss, customerProjectId: 'proj-1', status: 'open', dueDate: null, overdue: false }],
      }),
    );
    const { container } = await renderRoute('/follow-ups', { user: PM1, pm: fixture.pm });
    // The markup renders as literal text — no element was injected.
    expect(container.querySelector('img')).toBeNull();
    expect(await screen.findByTestId('followup-task-row-t-x')).toHaveTextContent(xss);
    expect(screen.queryByTestId('followups-panel-checklistItems')).not.toBeInTheDocument();
  });

  it('shows empty states when the caller has no follow-ups', async () => {
    const empty = fakePmClient({
      GET: async (path) =>
        path.includes('myFollowUps') ? { data: { projects: [], tasks: [] } } : { data: [] },
    });
    await renderRoute('/follow-ups', { user: PM1, pm: empty });
    expect(await screen.findByTestId('followups-panel-projects')).toHaveTextContent('No owned projects');
    expect(screen.getByTestId('followups-panel-tasks')).toHaveTextContent('No open tasks');
    expect(screen.queryByTestId('followups-panel-checklistItems')).not.toBeInTheDocument();
  });

  it('keeps the fallback poll at 30000 ms', () => {
    expect(FALLBACK_POLL_MS).toBe(30_000);
  });

  it('shows owners by display name on follow-up projects and tasks', async () => {
    await renderRoute('/follow-ups', { user: PM1, pm: followUpsClient().pm });
    // Both panels render the owner from the response's ownerDisplayName field.
    expect(await screen.findByTestId('followup-project-owner-proj-1')).toHaveTextContent('pm-1@example.internal');
    expect(screen.getByTestId('followup-task-owner-t-1')).toHaveTextContent('pm-1@example.internal');
    expect(screen.getByTestId('followup-task-owner-t-2')).toHaveTextContent('pm-1@example.internal');
  });

  it('shows an identifier-only owner as its identifier and a missing label as unassigned', async () => {
    const fixture = followUpsClient(() => ({
      projects: [
        { id: 'proj-1', name: 'Acme enterprise rollout', customerExternalId: 'ext-cust-9', state: 'active', ownerDisplayName: 'pm-noemail' },
        { id: 'proj-2', name: 'Globex rollout', customerExternalId: 'ext-cust-4', state: 'active' },
      ],
      tasks: [
        { id: 't-1', title: 'Confirm Site A access window', customerProjectId: 'proj-1', status: 'open', overdue: false, ownerDisplayName: 'pm-noemail' },
        { id: 't-2', title: 'Collect final drawings', customerProjectId: 'proj-1', status: 'open', overdue: false },
      ],
    }));
    await renderRoute('/follow-ups', { user: PM1, pm: fixture.pm });
    // Neither a name nor an email is recorded: the identifier is the display name.
    expect(await screen.findByTestId('followup-project-owner-proj-1')).toHaveTextContent('pm-noemail');
    expect(screen.getByTestId('followup-task-owner-t-1')).toHaveTextContent('pm-noemail');
    // A missing label is never fabricated from another field.
    expect(screen.getByTestId('followup-task-owner-t-2')).toHaveTextContent('unassigned');
    expect(screen.getByTestId('followup-task-owner-t-2')).not.toHaveTextContent('pm-noemail');
  });
});
