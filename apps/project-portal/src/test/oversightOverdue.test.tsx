/**
 * Task 10.3 — /oversight + /overdue views.
 *
 * Oversight: lists exactly the supervised PMs' projects (owner, state) with
 * in-scope assign/transfer actions; projects outside the scope never appear
 * (the API never returns them — the fixture is the API-scoped page).
 * Overdue: rows carry task, project, owner, due date and days past due and
 * link to the project.
 */
import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderRoute, fakePmClient, projectFixture } from '@/test/helpers';
import { ROLES } from '@/lib/roles';
import type { components } from '@galaxy/api-clients/generated/project-management';

type OverdueTask = components['schemas']['OverdueTask'];

const PGM = { sub: 'pgm-1', groups: [ROLES.programManager] };
const ADMIN = { sub: 'admin-1', groups: [ROLES.admin] };

describe('/oversight (task 10.3)', () => {
  function oversightClient() {
    // The API returns exactly the supervised PMs' projects — nothing else.
    return fakePmClient({
      GET: async (path) => {
        if (path.includes('/customerProject')) {
          return {
            data: [
              projectFixture({ id: 'proj-1', name: 'Acme rollout', ownerUserId: 'pm-1' }),
              projectFixture({ id: 'proj-2', name: 'Acme phase 2', ownerUserId: 'pm-1', customerExternalId: 'ext-cust-4' }),
            ],
          };
        }
        return { data: [] };
      },
      POST: async (path) => {
        if (path.includes('/transfer')) {
          return { data: projectFixture({ id: 'proj-1', name: 'Acme rollout', ownerUserId: 'pm-3' }) };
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
    // A project of a PM outside the scope never appears (the API never returns it).
    expect(screen.queryByTestId('oversight-row-proj-3')).not.toBeInTheDocument();
    expect(screen.queryByText(/pm-2/)).not.toBeInTheDocument();
  });

  it('transfer-from-oversight succeeds and fires the transfer command with the target', async () => {
    const user = userEvent.setup();
    const pm = oversightClient();
    await renderRoute('/oversight', { user: PGM, pm });
    await user.click(screen.getByTestId('oversight-transfer-proj-1'));
    await user.type(screen.getByTestId('oversight-transfer-target'), 'pm-3');
    await user.click(screen.getByTestId('oversight-transfer-confirm'));
    await vi.waitFor(() => {
      const call = pm.calls.find((c) => c.method === 'POST' && c.path.includes('/transfer'));
      expect(call).toBeDefined();
      expect(call?.body).toEqual({ targetOwner: 'pm-3' });
    });
    // The dialog closes and the row remains (the API-scoped refetch keeps it).
    await vi.waitFor(() => {
      expect(screen.queryByTestId('oversight-transfer-dialog')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('oversight-row-proj-1')).toBeInTheDocument();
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
      customerProjectId: 'proj-2',
      customerExternalId: 'ext-cust-4',
      dueDate: '2026-12-15T00:00:00Z',
      daysPastDue: 4,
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