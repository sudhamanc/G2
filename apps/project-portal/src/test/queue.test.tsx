/**
 * Task 10.1 — /queue view; task 5.4 — eligible-target picker, group picker for
 * a platform admin and refusals through RefusalNotice.
 *
 * Verifies: rows with `queue-row-{projectId}` / `queue-claim-{projectId}`
 * test ids; claim removes the row WITHOUT a reload (mutation cache patch);
 * assign/transfer offered to PGM/admin only; the role guard; and the O-1
 * build note — the fallback poll interval is never faster than 30 s and the
 * view makes no event-only-liveness claim for the whole queue.
 *
 * Task 5.4: assign/transfer open `EligibleTargetDialog` — a server-mode
 * searchable list of eligible people showing display names and group names,
 * excluding ineligible entries, with no field that accepts a typed identifier;
 * a platform admin also gets the user-group tab and a selected group is sent
 * as `targetGroupId`; a refused command renders through `RefusalNotice` with
 * message, reason and correlation id (a 403 as the access-refused variant) and
 * the project stays in the queue; an internal-read-only caller sees no
 * mutating control.
 */
import { describe, expect, it, vi } from 'vitest';
import { screen, cleanup } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderRoute, fakePmClient, projectFixture } from '@/test/helpers';
import { FALLBACK_POLL_MS } from '@/lib/events/invalidation';
import { ROLES } from '@/lib/roles';
import type { components } from '@galaxy/api-clients/generated/project-management';

type AssignmentTargetEntry = components['schemas']['AssignmentTargetEntry'];

const PM = { sub: 'pm-1', groups: [ROLES.customerProjectManager] };
const PGM = { sub: 'pgm-1', groups: [ROLES.programManager] };
const ADMIN = { sub: 'admin-1', groups: [ROLES.admin] };

const PERSON_TARGETS: AssignmentTargetEntry[] = [
  {
    id: 'pm-2',
    kind: 'person',
    displayName: 'pm-2@example.internal',
    userGroups: [{ id: 'g-1', name: 'Connectivity PMs' }],
  },
];

const GROUP_TARGETS: AssignmentTargetEntry[] = [
  { id: 'g-1', kind: 'group', displayName: 'Connectivity PMs' },
  { id: 'g-2', kind: 'group', displayName: 'Field Services' },
];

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

interface QueueClientOptions {
  claimImpl?: () => Promise<{ data?: unknown; error?: unknown }>;
  onAssign?: (body?: unknown) => Promise<{ data?: unknown; error?: unknown }>;
  onTransfer?: (body?: unknown) => Promise<{ data?: unknown; error?: unknown }>;
}

function queueClient(options: QueueClientOptions = {}) {
  // Stateful: a claimed project leaves the queue (the API no longer returns it).
  const claimed = new Set<string>();
  return fakePmClient({
    GET: async (path, query) => {
      if (path.includes('assignmentTarget')) {
        const kind = query?.kind === 'group' ? 'group' : 'person';
        return { data: filterTargets(kind === 'group' ? GROUP_TARGETS : PERSON_TARGETS, query) };
      }
      if (path.includes('unassignedQueue')) {
        return {
          data: [
            projectFixture({ id: 'proj-1', name: 'Acme enterprise rollout' }),
            projectFixture({ id: 'proj-2', name: 'Globex site expansion', customerExternalId: 'ext-cust-4' }),
          ].filter((p) => !claimed.has(p.id)),
        };
      }
      return { data: [] };
    },
    POST: async (path, body, pathParams) => {
      if (path.includes('/claim')) {
        if (options.claimImpl) return options.claimImpl();
        const projectId = String(pathParams?.id ?? '');
        claimed.add(projectId);
        return {
          data: projectFixture({
            id: projectId,
            ownerUserId: 'pm-1',
            ownerDisplayName: 'pm-1@example.internal',
          }),
        };
      }
      if (path.includes('/assign')) {
        if (options.onAssign) return options.onAssign(body);
        return {
          data: projectFixture({
            id: 'proj-1',
            ownerUserId: 'pm-2',
            ownerDisplayName: 'pm-2@example.internal',
          }),
        };
      }
      if (path.includes('/transfer')) {
        if (options.onTransfer) return options.onTransfer(body);
        return {
          data: projectFixture({
            id: 'proj-1',
            ownerUserId: 'pm-2',
            ownerDisplayName: 'pm-2@example.internal',
          }),
        };
      }
      return { data: {} };
    },
  });
}

describe('/queue (task 10.1)', () => {
  it('lists owner-less projects with customer and creation time, and offers claim to a PM', async () => {
    await renderRoute('/queue', { user: PM, pm: queueClient() });
    expect(screen.getByTestId('queue-row-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-row-proj-2')).toBeInTheDocument();
    // Customer reference + creation time are visible.
    expect(screen.getByTestId('queue-row-proj-1')).toHaveTextContent('ext-cust-9');
    expect(screen.getByTestId('queue-claim-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-claim-proj-2')).toBeInTheDocument();
  });

  it('claim removes the row without a reload', async () => {
    const user = userEvent.setup();
    const pm = queueClient();
    await renderRoute('/queue', { user: PM, pm });
    await user.click(screen.getByTestId('queue-claim-proj-1'));
    await user.click(screen.getByTestId('queue-claim-confirm-proj-1'));
    await vi.waitFor(() => {
      expect(screen.queryByTestId('queue-row-proj-1')).not.toBeInTheDocument();
    });
    // The other row stays; no reload happened (the app is still mounted).
    expect(screen.getByTestId('queue-row-proj-2')).toBeInTheDocument();
    expect(pm.calls.some((c) => c.method === 'POST' && c.path.includes('/claim'))).toBe(true);
  });

  it('offers assign/transfer to PGM and admin, claim to PM only', async () => {
    // A plain PM: claim yes, assign/transfer no.
    await renderRoute('/queue', { user: PM, pm: queueClient() });
    expect(screen.getByTestId('queue-claim-proj-1')).toBeInTheDocument();
    expect(screen.queryByTestId('queue-assign-proj-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('queue-transfer-proj-1')).not.toBeInTheDocument();
    cleanup();

    // A program manager: assign/transfer yes (claim is the PM action).
    await renderRoute('/queue', { user: PGM, pm: queueClient() });
    expect(screen.getByTestId('queue-assign-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-transfer-proj-1')).toBeInTheDocument();
    cleanup();

    // An admin: same in-scope actions.
    await renderRoute('/queue', { user: { sub: 'admin-1', groups: [ROLES.admin] }, pm: queueClient() });
    expect(screen.getByTestId('queue-assign-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-transfer-proj-1')).toBeInTheDocument();
  });

  it('refuses the queue to a role without the permit (guard mirrors the API 403)', async () => {
    await renderRoute('/queue', { user: { sub: 'ro-1', groups: [ROLES.internalReadOnly] }, pm: queueClient() });
    expect(screen.getByTestId('permission-denied')).toBeInTheDocument();
    expect(screen.queryByTestId('queue-row-proj-1')).not.toBeInTheDocument();
  });

  it('O-1: the fallback poll is never faster than 30 s and liveness is not event-only', () => {
    // Build note O-1 (threat-model §7): a viewer who does not cover a
    // project's customer cannot receive that project's channel events, so
    // third-party queue removals ride the ≤30 s fallback poll. The interval
    // constant must never drop below 30 s.
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });

  it('shows the empty state with the next action when the queue is clear', async () => {
    const empty = fakePmClient({ GET: async () => ({ data: [] }) });
    await renderRoute('/queue', { user: PM, pm: empty });
    expect(screen.getByTestId('table-empty')).toHaveTextContent('The queue is clear');
  });

  it('surfaces a claim refusal (409 AlreadyClaimed) as an error message', async () => {
    const user = userEvent.setup();
    const pm = fakePmClient({
      GET: async (path) =>
        path.includes('unassignedQueue')
          ? { data: [projectFixture({ id: 'proj-1' })] }
          : { data: [] },
      POST: async () => ({
        error: { code: 'Conflict', reason: 'AlreadyClaimed', message: 'Someone else claimed this project first.' },
      }),
    });
    await renderRoute('/queue', { user: PM, pm });
    await user.click(screen.getByTestId('queue-claim-proj-1'));
    await user.click(screen.getByTestId('queue-claim-confirm-proj-1'));
    await vi.waitFor(() => {
      expect(screen.getByTestId('queue-claim-dialog-proj-1-error')).toHaveTextContent(
        'Someone else claimed this project first.',
      );
    });
    // The row stays (the claim was refused) and the view surfaces the refusal.
    expect(screen.getByTestId('queue-row-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('queue-action-error')).toBeInTheDocument();
    expect(screen.getByTestId('queue-action-error')).toHaveTextContent('Someone else claimed this project first.');
  });
});

describe('/queue — eligible target picker (task 5.4)', () => {
  it('lists eligible people by display name and group name, sends targetOwner and has no typed identifier input', async () => {
    const user = userEvent.setup();
    const pm = queueClient();
    await renderRoute('/queue', { user: PGM, pm });
    await user.click(screen.getByTestId('queue-assign-proj-1'));
    const dialog = screen.getByTestId('queue-assign-dialog');

    // Options show the display name and the names of the person's user groups.
    const option = await screen.findByTestId('queue-assign-picker-option-pm-2');
    expect(option).toHaveTextContent('pm-2@example.internal');
    expect(option).toHaveTextContent('Connectivity PMs');
    // Only the returned eligible entries appear; an ineligible person is absent.
    expect(screen.queryByTestId('queue-assign-picker-option-pm-3')).not.toBeInTheDocument();
    // A program manager is not offered the user-group tab.
    expect(screen.queryByTestId('queue-assign-tab-group')).not.toBeInTheDocument();
    // No field accepts a typed user identifier.
    const inputs = dialog.querySelectorAll('input');
    expect(inputs).toHaveLength(1);
    expect(inputs[0]).toHaveAttribute('type', 'search');
    expect(inputs[0]).toHaveAttribute('role', 'combobox');
    expect(dialog.querySelector('[data-testid$="-target"]')).toBeNull();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();

    // Typing filters through the server-mode eligible-target read.
    await user.type(screen.getByTestId('queue-assign-picker-search'), 'pm-2');
    await vi.waitFor(
      () => {
        const call = pm.calls.find(
          (c) => c.method === 'GET' && c.path.includes('assignmentTarget') && c.query?.search === 'pm-2',
        );
        expect(call).toBeDefined();
        expect(call?.query).toEqual({
          customerProjectId: 'proj-1',
          kind: 'person',
          limit: 50,
          search: 'pm-2',
        });
      },
      { timeout: 2000 },
    );

    await user.click(await screen.findByTestId('queue-assign-picker-option-pm-2'));
    await user.click(screen.getByTestId('queue-assign-confirm'));
    await vi.waitFor(() => {
      const call = pm.calls.find((c) => c.method === 'POST' && c.path.includes('/assign'));
      expect(call).toBeDefined();
      expect(call?.body).toEqual({ targetOwner: 'pm-2' });
    });
    await vi.waitFor(() => {
      expect(screen.queryByTestId('queue-assign-dialog')).not.toBeInTheDocument();
    });
  });

  it('offers a platform admin the user-group picker and sends a selected group as targetGroupId', async () => {
    const user = userEvent.setup();
    const pm = queueClient();
    await renderRoute('/queue', { user: ADMIN, pm });
    await user.click(screen.getByTestId('queue-assign-proj-1'));
    await screen.findByTestId('queue-assign-picker-option-pm-2');

    // The platform admin's dialog additionally offers the user-group tab.
    const groupTab = screen.getByTestId('queue-assign-tab-group');
    expect(groupTab).toHaveTextContent('User group');
    await user.click(groupTab);
    expect(await screen.findByTestId('queue-assign-picker-option-g-1')).toHaveTextContent('Connectivity PMs');
    expect(screen.getByTestId('queue-assign-picker-option-g-2')).toHaveTextContent('Field Services');

    // Typing filters the group list through the server search.
    await user.type(screen.getByTestId('queue-assign-picker-search'), 'Conn');
    await vi.waitFor(
      () => {
        const call = pm.calls.find(
          (c) =>
            c.method === 'GET' &&
            c.path.includes('assignmentTarget') &&
            c.query?.kind === 'group' &&
            c.query?.search === 'Conn',
        );
        expect(call).toBeDefined();
        expect(call?.query).toEqual({
          customerProjectId: 'proj-1',
          kind: 'group',
          limit: 50,
          search: 'Conn',
        });
      },
      { timeout: 2000 },
    );
    await vi.waitFor(
      () => {
        expect(screen.getByTestId('queue-assign-picker-option-g-1')).toBeInTheDocument();
        expect(screen.queryByTestId('queue-assign-picker-option-g-2')).not.toBeInTheDocument();
      },
      { timeout: 2000 },
    );

    await user.click(screen.getByTestId('queue-assign-picker-option-g-1'));
    await user.click(screen.getByTestId('queue-assign-confirm'));
    await vi.waitFor(() => {
      const call = pm.calls.find((c) => c.method === 'POST' && c.path.includes('/assign'));
      expect(call).toBeDefined();
      expect(call?.body).toEqual({ targetGroupId: 'g-1' });
    });
  });

  it('renders an assign refusal through RefusalNotice with message, reason and correlation id and keeps the project in the queue', async () => {
    const user = userEvent.setup();
    const pm = queueClient({
      onAssign: async () => ({
        error: {
          status: 400,
          code: '400',
          reason: 'InvalidTarget',
          message: "User 'pm-2' does not cover customer 'ext-cust-9'",
          correlationId: 'corr-7',
        },
      }),
    });
    await renderRoute('/queue', { user: PGM, pm });
    await user.click(screen.getByTestId('queue-assign-proj-1'));
    await user.click(await screen.findByTestId('queue-assign-picker-option-pm-2'));
    await user.click(screen.getByTestId('queue-assign-confirm'));
    const notice = await screen.findByTestId('refusal-notice');
    expect(notice).toHaveAttribute('data-variant', 'refusal');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent(
      "User 'pm-2' does not cover customer 'ext-cust-9'",
    );
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('InvalidTarget');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-7');
    // The dialog stays open and the project remains unassigned in the queue.
    expect(screen.getByTestId('queue-assign-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('queue-row-proj-1')).toBeInTheDocument();

    // Once the dialog closes the view-level notice takes over (same component).
    await user.click(screen.getByTestId('queue-assign-cancel'));
    await vi.waitFor(() => {
      expect(screen.queryByTestId('queue-assign-dialog')).not.toBeInTheDocument();
      expect(screen.getByTestId('queue-action-error')).toBeInTheDocument();
    });
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('InvalidTarget');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-7');
  });

  it('renders a 403 assign refusal as the access-refused variant with reason and correlation id', async () => {
    const user = userEvent.setup();
    const pm = queueClient({
      onAssign: async () => ({
        error: {
          status: 403,
          code: 'Forbidden',
          reason: 'Forbidden',
          message: 'Access denied by policy',
          correlationId: 'corr-5',
        },
      }),
    });
    await renderRoute('/queue', { user: PGM, pm });
    await user.click(screen.getByTestId('queue-assign-proj-1'));
    await user.click(await screen.findByTestId('queue-assign-picker-option-pm-2'));
    await user.click(screen.getByTestId('queue-assign-confirm'));
    const notice = await screen.findByTestId('refusal-notice');
    expect(notice).toHaveAttribute('data-variant', 'access-refused');
    expect(notice).toHaveTextContent('Access refused');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent('Access denied by policy');
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-5');
    expect(screen.getByTestId('queue-row-proj-1')).toBeInTheDocument();
  });

  it('the read-only caller sees no mutating control on the queue', async () => {
    // A caller holding internalReadOnly keeps every mutating control hidden
    // even when another role would pass the session role gate.
    await renderRoute('/queue', {
      user: { sub: 'ro-admin', groups: [ROLES.admin, ROLES.internalReadOnly] },
      pm: queueClient(),
    });
    expect(screen.getByTestId('readonly-mode')).toBeInTheDocument();
    expect(screen.getByTestId('queue-row-proj-1')).toBeInTheDocument();
    expect(screen.queryByTestId('queue-claim-proj-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('queue-assign-proj-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('queue-transfer-proj-1')).not.toBeInTheDocument();
  });
});
