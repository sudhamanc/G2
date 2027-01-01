/**
 * Task 10.3 — /oversight + /overdue views; task 5.4 — owners by name and the
 * eligible-people transfer picker.
 *
 * Oversight: lists exactly the supervised PMs' projects (owner, state) with
 * in-scope assign/transfer actions; projects outside the scope never appear
 * (the API never returns them — the fixture is the API-scoped page). The
 * owner column renders `ownerDisplayName` (ADV-5): a recorded name, the
 * identifier when the directory records neither a name nor an email, and the
 * owning group's name for a group-owned project of a covered customer; it
 * never substitutes `ownerUserId`. Transfer is a searchable list of eligible
 * people (`EligibleTargetDialog`) with names and group names, no typed
 * identifier input, and refusals render through `RefusalNotice`.
 * Overdue: rows carry task, project, owner, due date and days past due and
 * link to the project; the owner cell renders `ownerDisplayName`.
 */
import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderRoute, fakePmClient, projectFixture } from '@/test/helpers';
import { ROLES } from '@/lib/roles';
import type { components } from '@galaxy/api-clients/generated/project-management';

type OverdueTask = components['schemas']['OverdueTask'];
type AssignmentTargetEntry = components['schemas']['AssignmentTargetEntry'];

const PGM = { sub: 'pgm-1', groups: [ROLES.programManager] };
const ADMIN = { sub: 'admin-1', groups: [ROLES.admin] };

const PERSON_TARGETS: AssignmentTargetEntry[] = [
  {
    id: 'pm-3',
    kind: 'person',
    displayName: 'pm-3@example.internal',
    userGroups: [{ id: 'g-1', name: 'Connectivity PMs' }],
  },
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

describe('/oversight (task 10.3)', () => {
  function oversightClient(
    overrides: {
      projects?: () => ReturnType<typeof projectFixture>[];
      targets?: AssignmentTargetEntry[];
      onTransfer?: (body?: unknown) => Promise<{ data?: unknown; error?: unknown }>;
    } = {},
  ) {
    // The API returns exactly the supervised PMs' projects — nothing else.
    let rows =
      overrides.projects?.() ??
      [
        projectFixture({
          id: 'proj-1',
          name: 'Acme rollout',
          ownerUserId: 'pm-1',
          ownerDisplayName: 'pm-1@example.internal',
        }),
        projectFixture({
          id: 'proj-2',
          name: 'Acme phase 2',
          ownerUserId: 'pm-1',
          ownerDisplayName: 'pm-1@example.internal',
          customerExternalId: 'ext-cust-4',
        }),
      ];
    const targets = overrides.targets ?? PERSON_TARGETS;
    return fakePmClient({
      GET: async (path, query) => {
        if (path.includes('assignmentTarget')) return { data: filterTargets(targets, query) };
        if (path.includes('/customerProject')) return { data: rows };
        return { data: [] };
      },
      POST: async (path, body) => {
        if (path.includes('/transfer')) {
          if (overrides.onTransfer) return overrides.onTransfer(body);
          const targetOwner =
            typeof (body as { targetOwner?: string } | undefined)?.targetOwner === 'string'
              ? (body as { targetOwner: string }).targetOwner
              : 'pm-3';
          // Mirror the API: the row now reports the new owner by display name.
          rows = rows.map((row) =>
            row.id === 'proj-1'
              ? {
                  ...row,
                  ownerUserId: targetOwner,
                  ownerDisplayName:
                    targetOwner === 'pm-3' ? 'pm-3@example.internal' : targetOwner,
                }
              : row,
          );
          return { data: rows.find((row) => row.id === 'proj-1') ?? projectFixture({ id: 'proj-1' }) };
        }
        return { data: {} };
      },
    });
  }

  it('lists exactly the supervised projects with owner and state', async () => {
    await renderRoute('/oversight', { user: PGM, pm: oversightClient() });
    expect(screen.getByTestId('oversight-row-proj-1')).toBeInTheDocument();
    expect(screen.getByTestId('oversight-row-proj-2')).toBeInTheDocument();
    expect(screen.getByTestId('oversight-row-proj-1')).toHaveTextContent('pm-1');
    expect(screen.getByTestId('oversight-row-proj-1')).toHaveTextContent('active');
    // Owner is rendered from ownerDisplayName (the display name field), not ownerUserId.
    expect(screen.getByTestId('oversight-owner-proj-1')).toHaveTextContent('pm-1@example.internal');
    // A project of a PM outside the scope never appears (the API never returns it).
    expect(screen.queryByTestId('oversight-row-proj-3')).not.toBeInTheDocument();
    expect(screen.queryByText(/pm-2/)).not.toBeInTheDocument();
  });

  it('renders ownerDisplayName for a recorded name, an identifier-only owner and a group-owned project', async () => {
    // ADV-5: the delivered customer-scoped read still lists a group-owned
    // project of a covered customer, with the group as its owner.
    const rows = [
      projectFixture({
        id: 'proj-1',
        name: 'Acme rollout',
        ownerUserId: 'pm-1',
        ownerDisplayName: 'Priya Nair',
      }),
      projectFixture({
        id: 'proj-2',
        name: 'Acme phase 2',
        ownerUserId: 'pm-noemail',
        ownerDisplayName: 'pm-noemail',
        customerExternalId: 'ext-cust-4',
      }),
      projectFixture({
        id: 'proj-3',
        name: 'Connectivity rollout',
        ownerUserId: null,
        ownerGroupId: 'g-1',
        ownerGroupName: 'Connectivity PMs',
        ownerDisplayName: 'Connectivity PMs',
      }),
    ];
    await renderRoute('/oversight', { user: PGM, pm: oversightClient({ projects: () => rows }) });
    // A recorded name is shown, never the identifier beside it.
    expect(screen.getByTestId('oversight-owner-proj-1')).toHaveTextContent('Priya Nair');
    expect(screen.getByTestId('oversight-owner-proj-1')).not.toHaveTextContent('pm-1');
    // A person with neither a name nor an email address is shown by identifier.
    expect(screen.getByTestId('oversight-owner-proj-2')).toHaveTextContent('pm-noemail');
    // A group-owned project shows the owning group's name.
    expect(screen.getByTestId('oversight-row-proj-3')).toBeInTheDocument();
    expect(screen.getByTestId('oversight-owner-proj-3')).toHaveTextContent('Connectivity PMs');
  });

  it('transfer-from-oversight succeeds and fires the transfer command with the target', async () => {
    const user = userEvent.setup();
    const pm = oversightClient();
    await renderRoute('/oversight', { user: PGM, pm });
    await user.click(screen.getByTestId('oversight-transfer-proj-1'));
    const option = await screen.findByTestId('oversight-transfer-picker-option-pm-3');
    await user.click(option);
    await user.click(screen.getByTestId('oversight-transfer-confirm'));
    await vi.waitFor(() => {
      const call = pm.calls.find((c) => c.method === 'POST' && c.path.includes('/transfer'));
      expect(call).toBeDefined();
      expect(call?.body).toEqual({ targetOwner: 'pm-3' });
    });
    // The dialog closes and the row remains, now showing the new owner by name.
    await vi.waitFor(() => {
      expect(screen.queryByTestId('oversight-transfer-dialog')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('oversight-row-proj-1')).toBeInTheDocument();
    await vi.waitFor(() => {
      expect(screen.getByTestId('oversight-owner-proj-1')).toHaveTextContent('pm-3@example.internal');
    });
  });

  it('offers transfer as a searchable list of eligible people with names and group names and no typed identifier input', async () => {
    const user = userEvent.setup();
    const pm = oversightClient();
    await renderRoute('/oversight', { user: PGM, pm });
    await user.click(screen.getByTestId('oversight-transfer-proj-1'));
    const dialog = screen.getByTestId('oversight-transfer-dialog');
    const option = await screen.findByTestId('oversight-transfer-picker-option-pm-3');
    // The option shows the display name and the group names the person belongs to.
    expect(option).toHaveTextContent('pm-3@example.internal');
    expect(option).toHaveTextContent('Connectivity PMs');
    // Only the returned eligible entries appear; an ineligible person is absent.
    expect(screen.queryByTestId('oversight-transfer-picker-option-pm-4')).not.toBeInTheDocument();
    // No field accepts a typed user identifier.
    const inputs = dialog.querySelectorAll('input');
    expect(inputs).toHaveLength(1);
    expect(inputs[0]).toHaveAttribute('type', 'search');
    expect(inputs[0]).toHaveAttribute('role', 'combobox');
    expect(dialog.querySelector('[data-testid$="-target"]')).toBeNull();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();

    // Typing filters through the server-mode eligible-target read.
    await user.type(screen.getByTestId('oversight-transfer-picker-search'), 'pm-3');
    await vi.waitFor(
      () => {
        const call = pm.calls.find(
          (c) => c.method === 'GET' && c.path.includes('assignmentTarget') && c.query?.search === 'pm-3',
        );
        expect(call).toBeDefined();
        expect(call?.query).toEqual({
          customerProjectId: 'proj-1',
          kind: 'person',
          limit: 50,
          search: 'pm-3',
        });
      },
      { timeout: 2000 },
    );

    // A no-match term shows nothing selectable.
    await user.clear(screen.getByTestId('oversight-transfer-picker-search'));
    await user.type(screen.getByTestId('oversight-transfer-picker-search'), 'Zzz');
    await vi.waitFor(
      () => {
        expect(screen.getByTestId('oversight-transfer-picker-empty')).toHaveTextContent(
          'No eligible targets match.',
        );
        expect(screen.queryByRole('option')).not.toBeInTheDocument();
        expect(screen.getByTestId('oversight-transfer-confirm')).toBeDisabled();
      },
      { timeout: 2000 },
    );
  });

  it('renders a 403 transfer refusal as the access-refused variant with reason and correlation id and leaves the owner unchanged', async () => {
    const user = userEvent.setup();
    const pm = oversightClient({
      onTransfer: async () => ({
        error: {
          status: 403,
          code: 'Forbidden',
          reason: 'Forbidden',
          message: 'Access denied by policy',
          correlationId: 'corr-5',
        },
      }),
    });
    await renderRoute('/oversight', { user: PGM, pm });
    await user.click(screen.getByTestId('oversight-transfer-proj-1'));
    await user.click(await screen.findByTestId('oversight-transfer-picker-option-pm-3'));
    await user.click(screen.getByTestId('oversight-transfer-confirm'));
    const notice = await screen.findByTestId('refusal-notice');
    expect(notice).toHaveAttribute('data-variant', 'access-refused');
    expect(notice).toHaveTextContent('Access refused');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent('Access denied by policy');
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-5');
    // The dialog stays open and the owner is unchanged.
    expect(screen.getByTestId('oversight-transfer-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('oversight-owner-proj-1')).toHaveTextContent('pm-1@example.internal');
  });

  it('refuses oversight to a plain PM (guard mirrors the API 403)', async () => {
    await renderRoute('/oversight', { user: { sub: 'pm-1', groups: [ROLES.customerProjectManager] }, pm: oversightClient() });
    expect(screen.getByTestId('permission-denied')).toBeInTheDocument();
  });
});

describe('/overdue (task 10.3)', () => {
  const overdueFixture: OverdueTask[] = [
    {
      id: 't-1',
      href: '/tmf-api/projectManagement/v5/projectTask/t-1',
      '@type': 'OverdueTask',
      title: 'Confirm Site A access window',
      status: 'open',
      owner: 'pm-1',
      ownerDisplayName: 'pm-1@example.internal',
      customerProjectId: 'proj-1',
      customerExternalId: 'ext-cust-9',
      dueDate: '2026-12-10T00:00:00Z',
      daysPastDue: 9,
    },
    {
      id: 't-2',
      href: '/tmf-api/projectManagement/v5/projectTask/t-2',
      '@type': 'OverdueTask',
      title: 'Collect final drawings',
      status: 'inProgress',
      owner: null,
      ownerDisplayName: null,
      customerProjectId: 'proj-2',
      customerExternalId: 'ext-cust-4',
      dueDate: '2026-12-15T00:00:00Z',
      daysPastDue: 4,
    },
    {
      id: 't-3',
      href: '/tmf-api/projectManagement/v5/projectTask/t-3',
      '@type': 'OverdueTask',
      title: 'Schedule site handover',
      status: 'open',
      owner: 'pm-noemail',
      ownerDisplayName: 'pm-noemail',
      customerProjectId: 'proj-1',
      customerExternalId: 'ext-cust-9',
      dueDate: '2026-12-12T00:00:00Z',
      daysPastDue: 7,
    },
  ];

  function overdueClient() {
    return fakePmClient({
      GET: async (path) => (path.includes('overdueTask') ? { data: overdueFixture } : { data: [] }),
    });
  }

  it('rows carry all five fields and link to the project', async () => {
    await renderRoute('/overdue', { user: PGM, pm: overdueClient() });
    const row = screen.getByTestId('overdue-row-t-1');
    expect(row).toHaveTextContent('Confirm Site A access window'); // task
    expect(row).toHaveTextContent('ext-cust-9'); // project (customer ref)
    expect(row).toHaveTextContent('pm-1'); // owner
    expect(row).toHaveTextContent('2026'); // due date
    expect(screen.getByTestId('overdue-days-t-1')).toHaveTextContent('9'); // days past due
    // The row links to the project.
    const link = row.querySelector('a');
    expect(link).not.toBeNull();
    expect(link?.getAttribute('href')).toContain('/projects/proj-1');
  });

  it('shows owners by display name from the response, including an identifier-only owner', async () => {
    await renderRoute('/overdue', { user: PGM, pm: overdueClient() });
    expect(screen.getByTestId('overdue-owner-t-1')).toHaveTextContent('pm-1@example.internal');
    // A person with neither a name nor an email address is shown by identifier.
    expect(screen.getByTestId('overdue-owner-t-3')).toHaveTextContent('pm-noemail');
  });

  it('never substitutes the owner identifier for a missing display name', async () => {
    const rows: OverdueTask[] = [
      {
        id: 't-5',
        href: '/tmf-api/projectManagement/v5/projectTask/t-5',
        '@type': 'OverdueTask',
        title: 'Confirm access window',
        status: 'open',
        owner: 'pm-9',
        customerProjectId: 'proj-1',
        customerExternalId: 'ext-cust-9',
        dueDate: '2026-12-10T00:00:00Z',
        daysPastDue: 9,
      },
    ];
    const pm = fakePmClient({
      GET: async (path) => (path.includes('overdueTask') ? { data: rows } : { data: [] }),
    });
    await renderRoute('/overdue', { user: PGM, pm });
    const cell = screen.getByTestId('overdue-owner-t-5');
    expect(cell).not.toHaveTextContent('pm-9');
    expect(cell).toHaveTextContent('—');
  });

  it('an unassigned owner renders as unassigned', async () => {
    await renderRoute('/overdue', { user: ADMIN, pm: overdueClient() });
    expect(screen.getByTestId('overdue-row-t-2')).toHaveTextContent('unassigned');
  });

  it('is visible to internal-read-only users (read)', async () => {
    await renderRoute('/overdue', { user: { sub: 'ro-1', groups: [ROLES.internalReadOnly] }, pm: overdueClient() });
    expect(screen.getByTestId('overdue-row-t-1')).toBeInTheDocument();
  });

  it('shows the empty state when nothing is overdue', async () => {
    const empty = fakePmClient({ GET: async (path) => (path.includes('overdueTask') ? { data: [] } : { data: [] }) });
    await renderRoute('/overdue', { user: PGM, pm: empty });
    expect(screen.getByTestId('table-empty')).toHaveTextContent('Nothing overdue');
  });
});
