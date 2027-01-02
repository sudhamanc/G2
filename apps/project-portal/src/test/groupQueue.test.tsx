/**
 * Task 5.3 — /group-queue view (project-portal spec: group queues and group
 * assignment in the portal; design › UI › Project Portal; threat-model I-1,
 * I-2, I-9, RR-5).
 *
 * Verifies:
 * - a member sees their group's queue rows with name, customer reference,
 *   owning group and creation time, a claim action and the "Group queues" nav
 *   route; the table carries no project-detail column and links each row to
 *   `/projects/$projectId`;
 * - a group admin sees only the queues the API returns (the administered
 *   queues) and is offered assign (not transfer); the assign dialog lists only
 *   the server-returned eligible members, shows the display name and group
 *   names, searches server-side and has no typed identifier field;
 * - a platform admin sees every group's queue with owning group names,
 *   assign and transfer (no claim), and the assign/transfer dialog also offers
 *   the user-group tab; a selected group is sent as `targetGroupId` and the
 *   project appears in that group's queue after the refetch;
 * - a program manager is offered no claim/assign/transfer; internalReadOnly
 *   sees no mutating control and a no-authority 403 renders `AccessRefused`
 *   with reason and correlation id and no entries;
 * - claim and assign remove/move the row without a reload and invalidate
 *   `['groupQueue']`, `['queue']`, `['followUps']`, `['oversight']`,
 *   `['overdue']` and `['project', projectId]`;
 * - a non-member claim refusal renders the generic message with reason and
 *   correlation id; a coverage refusal names the customer; an assign refusal
 *   renders through `RefusalNotice` and keeps the dialog open; every refusal
 *   leaves the row in the queue;
 * - loading skeleton, empty (`No projects are waiting in a group queue`),
 *   error with retry and correlation id states;
 * - the fallback poll is never faster than 30 s, both a view and an open dialog
 *   are axe-clean (WCAG 2.2 AA) and the view never uses
 *   `dangerouslySetInnerHTML`.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { createMemoryHistory, createRouter, RouterProvider } from '@tanstack/react-router';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it, vi } from 'vitest';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';
import { ROLES } from '@/lib/roles';
import { routeTree } from '@/router';
import { fakePmClient, renderProviders, renderRoute, type FakeClient } from '@/test/helpers';

type GroupQueueEntry = components['schemas']['GroupQueueEntry'];
type AssignmentTargetEntry = components['schemas']['AssignmentTargetEntry'];

const G1 = { id: 'g-1', name: 'Connectivity PMs' };
const G2 = { id: 'g-2', name: 'Field Services' };

const MEMBER = { sub: 'pm-2', groups: [ROLES.customerProjectManager] };
const GROUP_ADMIN = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };
const PGM = { sub: 'pgm-1', groups: [ROLES.programManager] };
const ADMIN = { sub: 'galaxy-admin', groups: [ROLES.admin] };
const READ_ONLY = { sub: 'ro-1', groups: [ROLES.internalReadOnly] };

function entry(overrides: Partial<GroupQueueEntry> & { id: string }): GroupQueueEntry {
  return {
    '@type': 'GroupQueueEntry',
    name: `Project ${overrides.id}`,
    customerExternalId: 'c-1',
    state: 'active',
    ownerGroupId: G1.id,
    ownerGroupName: G1.name,
    ownerDisplayName: G1.name,
    createdDate: '2026-12-01T10:00:00Z',
    ...overrides,
    id: overrides.id,
    href: `/tmf-api/projectManagement/v5/customerProject/${overrides.id}`,
  };
}

const PROJ1: GroupQueueEntry = entry({
  id: 'proj-1',
  name: 'Acme enterprise rollout',
  customerExternalId: 'c-1',
  ownerGroupId: G1.id,
  ownerGroupName: G1.name,
  ownerDisplayName: G1.name,
  createdDate: '2026-12-01T10:00:00Z',
});
const PROJ2: GroupQueueEntry = entry({
  id: 'proj-2',
  name: 'Globex site expansion',
  customerExternalId: 'c-2',
  ownerGroupId: G2.id,
  ownerGroupName: G2.name,
  ownerDisplayName: G2.name,
  createdDate: '2026-12-02T10:00:00Z',
});

const PM2_TARGET: AssignmentTargetEntry = {
  id: 'pm-2',
  kind: 'person',
  displayName: 'pm-2@example.internal',
  userGroups: [{ id: G1.id, name: G1.name }],
};
const GROUP_TARGETS: AssignmentTargetEntry[] = [
  { id: G1.id, kind: 'group', displayName: G1.name },
  { id: G2.id, kind: 'group', displayName: G2.name },
];

function tmfError(status: number, reason: string, message: string, correlationId: string) {
  return { error: { status, code: String(status), reason, message, correlationId } };
}

interface QueueClientOptions {
  /** Returned by `GET /assignmentTarget?kind=person`. */
  persons?: AssignmentTargetEntry[];
  /** Returned by `GET /assignmentTarget?kind=group`. */
  groups?: AssignmentTargetEntry[];
  /** A refusal returned by `POST /claim`. */
  claimError?: { error: Record<string, unknown> };
  /** A refusal returned by `POST /assign`. */
  assignError?: { error: Record<string, unknown> };
  /** A refusal returned by `POST /transfer`. */
  transferError?: { error: Record<string, unknown> };
}

/**
 * A stateful project-management fake: a claimed project leaves the queue, a
 * project assigned/transferred to a person leaves the queue and one assigned/
 * transferred to a group moves to that group's queue (so the refetch after the
 * invalidation shows the move).
 */
function groupQueueClient(
  initial: GroupQueueEntry[] = [],
  opts: QueueClientOptions = {},
): FakeClient & { rows: GroupQueueEntry[] } {
  const rows = initial.map((row) => ({ ...row }));
  const persons = opts.persons ?? [PM2_TARGET];
  const groups = opts.groups ?? GROUP_TARGETS;

  function applyTarget(projectId: string, body: unknown): void {
    const index = rows.findIndex((row) => row.id === projectId);
    if (index < 0) return;
    const target =
      body && typeof body === 'object' && 'targetGroupId' in body
        ? String((body as { targetGroupId: unknown }).targetGroupId)
        : null;
    if (target !== null) {
      const group = groups.find((g) => g.id === target);
      if (group) {
        rows[index] = {
          ...rows[index],
          ownerGroupId: group.id,
          ownerGroupName: group.displayName,
          ownerDisplayName: group.displayName,
        };
      }
      return;
    }
    rows.splice(index, 1);
  }

  const client = fakePmClient({
    GET: async (pathName, query) => {
      if (pathName.includes('groupQueue')) {
        const groupId = typeof query?.groupId === 'string' ? query.groupId : undefined;
        return { data: groupId ? rows.filter((row) => row.ownerGroupId === groupId) : [...rows] };
      }
      if (pathName.includes('assignmentTarget')) {
        const kind = query?.kind === 'group' ? 'group' : 'person';
        const search = typeof query?.search === 'string' ? query.search.trim().toLowerCase() : '';
        const source = kind === 'group' ? groups : persons;
        const filtered =
          search.length > 0
            ? source.filter((target) => target.displayName.toLowerCase().includes(search))
            : source;
        return { data: filtered };
      }
      return { data: [] };
    },
    POST: async (pathName, body, pathParams) => {
      const projectId = String(pathParams?.id ?? '');
      if (pathName.includes('/claim')) {
        if (opts.claimError) return opts.claimError;
        applyTarget(projectId, { targetOwner: 'pm-2' });
        return { data: { id: projectId, ownerUserId: 'pm-2', ownerGroupId: null } };
      }
      if (pathName.includes('/assign')) {
        if (opts.assignError) return opts.assignError;
        applyTarget(projectId, body);
        return { data: { id: projectId } };
      }
      if (pathName.includes('/transfer')) {
        if (opts.transferError) return opts.transferError;
        applyTarget(projectId, body);
        return { data: { id: projectId } };
      }
      return { data: {} };
    },
  });
  return Object.assign(client, { rows });
}

/** Render `/group-queue` in the full provider stack and return the QueryClient. */
async function renderGroupQueue(user: { sub: string; groups: string[] }, pm: FakeClient) {
  const history = createMemoryHistory({ initialEntries: ['/group-queue'] });
  const router = createRouter({ routeTree, history });
  const result = renderProviders(<RouterProvider router={router} />, { user, pm });
  await vi.waitFor(() => {
    if (router.state.isLoading) throw new Error('router still loading');
  });
  await new Promise((resolve) => setTimeout(resolve, 0));
  await vi.waitFor(
    () => {
      if (result.queryClient.isFetching() > 0 || result.queryClient.isMutating() > 0) {
        throw new Error('route queries still in flight');
      }
    },
    { timeout: 5000 },
  );
  await new Promise((resolve) => setTimeout(resolve, 0));
  return { ...result, router };
}

function invalidatedKeys(spy: { mock: { calls: unknown[][] } }): string[][] {
  return spy.mock.calls
    .map((call) => (call[0] as { queryKey?: unknown } | undefined)?.queryKey)
    .filter((key): key is string[] => Array.isArray(key));
}

const OWNERSHIP_KEYS: string[][] = [
  ['groupQueue'],
  ['queue'],
  ['followUps'],
  ['oversight'],
  ['overdue'],
  ['project', 'proj-1'],
];

/* -------------------------------------------------------------------------- */
/* View by role                                                               */
/* -------------------------------------------------------------------------- */

describe('portal__group_queue_view__member', () => {
  it("shows the member's group queue with name, customer, owning group and created date, offers claim, and renders no project detail column", async () => {
    await renderRoute('/group-queue', { user: MEMBER, pm: groupQueueClient([PROJ1]) });

    const row = screen.getByTestId('group-queue-row-proj-1');
    expect(row).toHaveTextContent('Acme enterprise rollout');
    expect(screen.getByTestId('group-queue-customer-proj-1')).toHaveTextContent('c-1');
    expect(screen.getByTestId('group-queue-owning-group-proj-1')).toHaveTextContent('Connectivity PMs');
    expect(screen.getByTestId('group-queue-created-proj-1')).toHaveTextContent(/2026/);

    // The row links to the project detail.
    const projectCell = screen.getByTestId('group-queue-project-proj-1');
    const link = within(projectCell).getByRole('link');
    expect(link).toHaveAttribute('href', '/projects/proj-1');
    expect(link).toHaveTextContent('Acme enterprise rollout');

    // Claim is offered to the member; transfer is a platform-admin action.
    expect(screen.getByTestId('group-queue-claim-proj-1')).toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-transfer-proj-1')).not.toBeInTheDocument();

    // No project detail columns: the summary columns and the actions column only.
    const table = screen.getByRole('table');
    const headers = within(table).getAllByRole('columnheader').map((header) => header.textContent?.trim());
    expect(headers).toEqual(['Project', 'Customer', 'Owning group', 'Created', 'Actions']);
    expect(within(table).queryByText(/sites/i)).not.toBeInTheDocument();
    expect(within(table).queryByText(/tasks/i)).not.toBeInTheDocument();

    // The nav entry "Group queues" is wired to the route.
    const navLink = screen.getByRole('link', { name: 'Group queues' });
    expect(navLink).toHaveAttribute('href', '/group-queue');
    // The fallback poll is never faster than 30 s.
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });

  it("a member's claim removes the row without a reload and invalidates the ownership query family", async () => {
    const user = userEvent.setup();
    const pm = groupQueueClient([PROJ1, PROJ2]);
    const { queryClient } = await renderGroupQueue(MEMBER, pm);
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries');
    const groupQueueGetsBefore = pm.calls.filter(
      (call) => call.method === 'GET' && call.path.includes('groupQueue'),
    ).length;

    await user.click(screen.getByTestId('group-queue-claim-proj-1'));
    await user.click(screen.getByTestId('group-queue-claim-confirm-proj-1'));

    await vi.waitFor(() => {
      expect(screen.queryByTestId('group-queue-row-proj-1')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('group-queue-row-proj-2')).toBeInTheDocument();
    expect(pm.calls.some((call) => call.method === 'POST' && call.path.includes('/claim'))).toBe(true);

    const keys = invalidatedKeys(invalidate);
    for (const expected of OWNERSHIP_KEYS) expect(keys).toContainEqual(expected);

    // The queue read is refetched after the invalidation (no reload).
    await vi.waitFor(() => {
      const groupQueueGetsAfter = pm.calls.filter(
        (call) => call.method === 'GET' && call.path.includes('groupQueue'),
      ).length;
      expect(groupQueueGetsAfter).toBeGreaterThan(groupQueueGetsBefore);
    });
  });
});

describe('portal__group_queue_view__group_admin', () => {
  it('a group admin sees only the administered queues and is offered assign, not transfer', async () => {
    await renderRoute('/group-queue', { user: GROUP_ADMIN, pm: groupQueueClient([PROJ1]) });

    expect(screen.getByTestId('group-queue-row-proj-1')).toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-row-proj-2')).not.toBeInTheDocument();
    // Only the administered group's queue is offered in the selector.
    expect(screen.getByTestId('group-queue-group-Connectivity PMs')).toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-group-Field Services')).not.toBeInTheDocument();
    expect(screen.getByTestId('group-queue-assign-proj-1')).toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-transfer-proj-1')).not.toBeInTheDocument();
  });

  it("a group admin assigns to an eligible member from the searchable list; the row leaves the view and ownership keys are invalidated", async () => {
    const user = userEvent.setup();
    // The API returns only the eligible members of the owning group.
    const pm = groupQueueClient([PROJ1], { persons: [PM2_TARGET] });
    const { queryClient } = await renderGroupQueue(GROUP_ADMIN, pm);
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries');

    await user.click(screen.getByTestId('group-queue-assign-proj-1'));
    expect(screen.getByTestId('group-queue-assign-dialog')).toBeInTheDocument();

    // Options are the server-returned eligible entries with name and groups;
    // an ineligible person is never offered.
    const option = await screen.findByTestId('group-queue-assign-picker-option-pm-2');
    expect(option).toHaveTextContent('pm-2@example.internal');
    expect(option).toHaveTextContent('Connectivity PMs');
    expect(screen.queryByTestId('group-queue-assign-picker-option-pm-4')).not.toBeInTheDocument();
    // The user-group tab is offered only to a platform admin.
    expect(screen.queryByTestId('group-queue-assign-tab-group')).not.toBeInTheDocument();

    // No field accepts a typed user or group identifier.
    const dialog = screen.getByTestId('group-queue-assign-dialog');
    const inputs = dialog.querySelectorAll('input');
    expect(inputs).toHaveLength(1);
    expect(inputs[0]).toHaveAttribute('type', 'search');
    expect(inputs[0]).toHaveAttribute('role', 'combobox');
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/user id/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/group id/i)).not.toBeInTheDocument();

    // The server search reads the eligible targets for this project only.
    const firstTargetGet = pm.calls.find(
      (call) => call.method === 'GET' && call.path.includes('assignmentTarget'),
    );
    expect(firstTargetGet?.query).toEqual({ customerProjectId: 'proj-1', kind: 'person', limit: 50 });

    // Typing filters through the server search and is never a selection.
    await user.type(screen.getByTestId('group-queue-assign-picker-search'), 'pm-2');
    await vi.waitFor(() => {
      const targetGets = pm.calls.filter(
        (call) => call.method === 'GET' && call.path.includes('assignmentTarget'),
      );
      expect(targetGets.some((call) => call.query?.search === 'pm-2' && call.query?.kind === 'person')).toBe(true);
    });
    expect(screen.getByTestId('group-queue-assign-confirm')).toBeDisabled();

    const filtered = await screen.findByTestId('group-queue-assign-picker-option-pm-2');
    await user.click(filtered);
    expect(screen.getByTestId('group-queue-assign-confirm')).toBeEnabled();
    await user.click(screen.getByTestId('group-queue-assign-confirm'));

    await vi.waitFor(() => {
      expect(screen.queryByTestId('group-queue-row-proj-1')).not.toBeInTheDocument();
    });
    const assignCall = pm.calls.find((call) => call.method === 'POST' && call.path.includes('/assign'));
    expect(assignCall?.body).toEqual({ targetOwner: 'pm-2' });

    const keys = invalidatedKeys(invalidate);
    for (const expected of OWNERSHIP_KEYS) expect(keys).toContainEqual(expected);
  });

  it('an assign search with no eligible match offers nothing to select', async () => {
    const user = userEvent.setup();
    const pm = groupQueueClient([PROJ1], { persons: [PM2_TARGET] });
    await renderGroupQueue(GROUP_ADMIN, pm);

    await user.click(screen.getByTestId('group-queue-assign-proj-1'));
    const search = await screen.findByTestId('group-queue-assign-picker-search');
    await user.type(search, 'Zzz');
    await vi.waitFor(() => {
      const targetGets = pm.calls.filter(
        (call) => call.method === 'GET' && call.path.includes('assignmentTarget'),
      );
      expect(targetGets.some((call) => call.query?.search === 'Zzz')).toBe(true);
    });
    expect(await screen.findByTestId('group-queue-assign-picker-empty')).toBeInTheDocument();
    expect(screen.queryByRole('option')).not.toBeInTheDocument();
    expect(screen.getByTestId('group-queue-assign-confirm')).toBeDisabled();
  });
});

describe('portal__group_queue_view__platform_admin', () => {
  it("a platform admin sees every group's queue with owning group names and both assign and transfer", async () => {
    await renderRoute('/group-queue', { user: ADMIN, pm: groupQueueClient([PROJ1, PROJ2]) });

    expect(screen.getByTestId('group-queue-row-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('group-queue-row-proj-2')).toBeInTheDocument();
    expect(screen.getByTestId('group-queue-owning-group-proj-1')).toHaveTextContent('Connectivity PMs');
    expect(screen.getByTestId('group-queue-owning-group-proj-2')).toHaveTextContent('Field Services');
    expect(screen.getByTestId('group-queue-group-Connectivity PMs')).toBeInTheDocument();
    expect(screen.getByTestId('group-queue-group-Field Services')).toBeInTheDocument();
    expect(screen.getByTestId('group-queue-assign-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('group-queue-transfer-proj-1')).toBeInTheDocument();
    // Claim is a customerProjectManager action, not a platform-admin one.
    expect(screen.queryByTestId('group-queue-claim-proj-1')).not.toBeInTheDocument();
  });

  it('the segmented group selector filters to one owning group and back to all groups', async () => {
    const user = userEvent.setup();
    await renderRoute('/group-queue', { user: ADMIN, pm: groupQueueClient([PROJ1, PROJ2]) });

    const all = screen.getByTestId('group-queue-group-all');
    expect(all).toHaveAttribute('aria-pressed', 'true');
    const fieldServices = screen.getByTestId('group-queue-group-Field Services');
    expect(fieldServices).toHaveAttribute('aria-pressed', 'false');

    await user.click(fieldServices);
    expect(fieldServices).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('group-queue-row-proj-2')).toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-row-proj-1')).not.toBeInTheDocument();

    await user.click(all);
    expect(all).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('group-queue-row-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('group-queue-row-proj-2')).toBeInTheDocument();
  });

  it('a platform admin assigns a queued project to another user group from the searchable group list', async () => {
    const user = userEvent.setup();
    const pm = groupQueueClient([PROJ1, PROJ2], { groups: GROUP_TARGETS });
    await renderGroupQueue(ADMIN, pm);

    await user.click(screen.getByTestId('group-queue-assign-proj-1'));
    expect(screen.getByTestId('group-queue-assign-tab-group')).toBeInTheDocument();
    await user.click(screen.getByTestId('group-queue-assign-tab-group'));
    await user.type(screen.getByTestId('group-queue-assign-picker-search'), 'Field');
    await vi.waitFor(() => {
      const targetGets = pm.calls.filter(
        (call) => call.method === 'GET' && call.path.includes('assignmentTarget'),
      );
      expect(targetGets.some((call) => call.query?.kind === 'group' && call.query?.search === 'Field')).toBe(true);
    });

    const option = await screen.findByTestId('group-queue-assign-picker-option-g-2');
    expect(option).toHaveTextContent('Field Services');
    expect(screen.queryByTestId('group-queue-assign-picker-option-g-1')).not.toBeInTheDocument();
    await user.click(option);
    await user.click(screen.getByTestId('group-queue-assign-confirm'));

    await vi.waitFor(() => {
      expect(pm.calls.some((call) => call.method === 'POST' && call.path.includes('/assign'))).toBe(true);
    });
    const assignCall = pm.calls.find((call) => call.method === 'POST' && call.path.includes('/assign'));
    expect(assignCall?.body).toEqual({ targetGroupId: 'g-2' });

    // The project leaves Connectivity PMs' queue and appears in Field Services'.
    await vi.waitFor(() => {
      expect(screen.getByTestId('group-queue-owning-group-proj-1')).toHaveTextContent('Field Services');
    });
    expect(screen.getByTestId('group-queue-row-proj-2')).toBeInTheDocument();
  });

  it('a platform admin transfers a queued project to a user group from the list', async () => {
    const user = userEvent.setup();
    const pm = groupQueueClient([PROJ1, PROJ2], { groups: GROUP_TARGETS });
    await renderGroupQueue(ADMIN, pm);

    await user.click(screen.getByTestId('group-queue-transfer-proj-1'));
    expect(screen.getByTestId('group-queue-transfer-dialog')).toBeInTheDocument();
    await user.click(screen.getByTestId('group-queue-transfer-tab-group'));
    const option = await screen.findByTestId('group-queue-transfer-picker-option-g-2');
    await user.click(option);
    await user.click(screen.getByTestId('group-queue-transfer-confirm'));

    await vi.waitFor(() => {
      expect(pm.calls.some((call) => call.method === 'POST' && call.path.includes('/transfer'))).toBe(true);
    });
    const transferCall = pm.calls.find((call) => call.method === 'POST' && call.path.includes('/transfer'));
    expect(transferCall?.body).toEqual({ targetGroupId: 'g-2' });
    await vi.waitFor(() => {
      expect(screen.getByTestId('group-queue-owning-group-proj-1')).toHaveTextContent('Field Services');
    });
  });
});

describe('portal__group_queue_view__no_authority', () => {
  it('a caller with no authority sees the access-refused state after the 403 with reason and correlation id and no entries', async () => {
    const pm = fakePmClient({
      GET: async (pathName) => {
        if (pathName.includes('groupQueue')) {
          return tmfError(
            403,
            'Forbidden',
            'Caller is not a member or administrator of any user group',
            'corr-9',
          );
        }
        return { data: [] };
      },
    });
    await renderRoute('/group-queue', { user: READ_ONLY, pm });

    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(refused).toHaveTextContent('Access refused');
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-9');

    // No queue entries and no mutating control.
    expect(screen.queryAllByTestId(/^group-queue-row-/)).toHaveLength(0);
    for (const prefix of ['group-queue-claim-', 'group-queue-assign-', 'group-queue-transfer-']) {
      expect(screen.queryAllByTestId(new RegExp(`^${prefix}`))).toHaveLength(0);
    }
    // The nav entry exists so the caller reaches the view and gets the API's 403.
    expect(screen.getByRole('link', { name: 'Group queues' })).toBeInTheDocument();
  });

  it('internalReadOnly sees no mutating control even when rows render', async () => {
    await renderRoute('/group-queue', { user: READ_ONLY, pm: groupQueueClient([PROJ1]) });

    expect(screen.getByTestId('group-queue-row-proj-1')).toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-claim-proj-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-assign-proj-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-transfer-proj-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('readonly-badge')).toBeInTheDocument();
  });

  it('a program manager is offered no claim, assign or transfer on a group queue row', async () => {
    await renderRoute('/group-queue', { user: PGM, pm: groupQueueClient([PROJ1]) });

    expect(screen.getByTestId('group-queue-row-proj-1')).toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-claim-proj-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-assign-proj-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('group-queue-transfer-proj-1')).not.toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* Refusals                                                                   */
/* -------------------------------------------------------------------------- */

describe('portal__group_queue_view__refusals', () => {
  it('a non-member claim refusal renders the generic message with reason and correlation id and leaves the row in the queue', async () => {
    const user = userEvent.setup();
    const pm = groupQueueClient([PROJ1], {
      claimError: tmfError(403, 'Forbidden', 'Access denied by policy', 'corr-5'),
    });
    await renderRoute('/group-queue', { user: MEMBER, pm });

    await user.click(screen.getByTestId('group-queue-claim-proj-1'));
    await user.click(screen.getByTestId('group-queue-claim-confirm-proj-1'));

    const notice = await screen.findByTestId('refusal-notice');
    expect(notice).toHaveAttribute('data-variant', 'access-refused');
    expect(notice).toHaveTextContent('Access refused');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent('Access denied by policy');
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-5');
    // The generic message never names the owning group.
    expect(screen.getByTestId('refusal-message')).not.toHaveTextContent('Connectivity PMs');

    // The Confirmation dialog stays open and the project still waits in the queue.
    expect(screen.getByTestId('group-queue-claim-dialog-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('group-queue-row-proj-1')).toBeInTheDocument();
  });

  it("a member claim refused for missing coverage names the customer and keeps the row waiting", async () => {
    const user = userEvent.setup();
    const pm = groupQueueClient([PROJ1], {
      claimError: tmfError(400, 'InvalidTarget', "User 'pm-3' does not cover customer 'c-1'", 'corr-6'),
    });
    await renderRoute('/group-queue', { user: MEMBER, pm });

    await user.click(screen.getByTestId('group-queue-claim-proj-1'));
    await user.click(screen.getByTestId('group-queue-claim-confirm-proj-1'));

    const notice = await screen.findByTestId('refusal-notice');
    expect(notice).toHaveAttribute('data-variant', 'refusal');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent(/customer 'c-1'/);
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('InvalidTarget');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-6');
    expect(screen.getByTestId('group-queue-row-proj-1')).toBeInTheDocument();
  });

  it('an assign refusal renders through RefusalNotice, keeps the dialog open and leaves the row in the queue', async () => {
    const user = userEvent.setup();
    const pm = groupQueueClient([PROJ1], {
      persons: [PM2_TARGET],
      assignError: tmfError(
        403,
        'Forbidden',
        "User 'pm-2' is not a member of user group 'Connectivity PMs'",
        'corr-7',
      ),
    });
    await renderRoute('/group-queue', { user: GROUP_ADMIN, pm });

    await user.click(screen.getByTestId('group-queue-assign-proj-1'));
    const option = await screen.findByTestId('group-queue-assign-picker-option-pm-2');
    await user.click(option);
    await user.click(screen.getByTestId('group-queue-assign-confirm'));

    const notice = await screen.findByTestId('refusal-notice');
    expect(notice).toHaveAttribute('data-variant', 'access-refused');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent(/not a member of user group 'Connectivity PMs'/);
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-7');

    expect(screen.getByTestId('group-queue-assign-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('group-queue-row-proj-1')).toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* States                                                                     */
/* -------------------------------------------------------------------------- */

describe('portal__group_queue_view__states', () => {
  it('shows the loading skeleton while the group queue read is pending', async () => {
    const pm = fakePmClient({
      GET: async (pathName) => {
        if (pathName.includes('groupQueue')) return new Promise(() => undefined);
        return { data: [] };
      },
    });
    await renderRoute('/group-queue', { user: MEMBER, pm, settle: false });

    expect(await screen.findByTestId('table-loading')).toBeInTheDocument();
  });

  it('shows the empty state when no project waits in any group queue', async () => {
    await renderRoute('/group-queue', { user: MEMBER, pm: groupQueueClient([]) });

    expect(screen.getByTestId('table-empty')).toHaveTextContent('No projects are waiting in a group queue');
  });

  it('shows the error state with retry and the correlation id, and Retry re-reads the queue', async () => {
    const user = userEvent.setup();
    let attempts = 0;
    const pm = fakePmClient({
      GET: async (pathName) => {
        if (pathName.includes('groupQueue')) {
          attempts += 1;
          return attempts === 1
            ? tmfError(
                503,
                'ServiceUnavailable',
                'The project-management service is temporarily unavailable',
                'corr-7',
              )
            : { data: [PROJ1] };
        }
        return { data: [] };
      },
    });
    await renderRoute('/group-queue', { user: MEMBER, pm });

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-7');
    expect(screen.queryByTestId('group-queue-row-proj-1')).not.toBeInTheDocument();

    await user.click(screen.getByTestId('error-retry'));
    expect(await screen.findByTestId('group-queue-row-proj-1')).toBeInTheDocument();
    await vi.waitFor(() => expect(attempts).toBe(2));
  });
});

/* -------------------------------------------------------------------------- */
/* Accessibility and stored-XSS check                                         */
/* -------------------------------------------------------------------------- */

describe('portal__group_queue_view__accessibility', () => {
  it('is axe-clean with the queues rendered', async () => {
    await renderRoute('/group-queue', { user: ADMIN, pm: groupQueueClient([PROJ1, PROJ2]) });
    await screen.findByTestId('group-queue-row-proj-1');

    const results = await axe.run(document.body, {
      runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
    });
    expect(results.violations.map((violation) => `${violation.id}: ${violation.description}`)).toEqual([]);
  });

  it('is axe-clean with the assign dialog open', async () => {
    const user = userEvent.setup();
    await renderRoute('/group-queue', { user: GROUP_ADMIN, pm: groupQueueClient([PROJ1]) });
    await user.click(screen.getByTestId('group-queue-assign-proj-1'));
    await screen.findByTestId('group-queue-assign-picker-option-pm-2');

    const results = await axe.run(document.body, {
      runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
    });
    expect(results.violations.map((violation) => `${violation.id}: ${violation.description}`)).toEqual([]);
  });

  it('never uses dangerouslySetInnerHTML in the view', () => {
    const source = readFileSync(path.resolve(import.meta.dirname, '../routes/GroupQueueView.tsx'), 'utf8');
    expect(source).not.toContain('dangerouslySetInnerHTML');
  });
});
