/**
 * Task 2.1 — Role definitions screen (`/admin/roles`): role gate, list,
 * create/edit form dialog, server refusal/error rendering and axe on every
 * state (design › UI › Role definitions screen, › Forms and validation, ›
 * Shared admin screen state machine, › Command idempotency lifecycle, › Test
 * design hooks; studio spec "Role definitions screen lists, creates and
 * updates roles", "Admin screens are usable only by platform admins", "Admin
 * screens show loading, empty and retryable failure states", "Admin commands
 * carry an idempotency key and apply once"; threat-model S1, T1, T2, T3/TM-1,
 * T6, E1, E2, I1, I7, V-1, V-6, V-10).
 *
 * Server strings (reason, message, correlation id) are asserted from the
 * rendered text against the values the fake server returned (VS-5), never
 * frozen scenario literals in the component.
 */
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import type { components as IdentityComponents } from '@galaxy/api-clients/generated/identity-access';
import { RoleDefinitionsScreen } from '@/features/role-definitions/RoleDefinitionsScreen';
import { type FakeCall, type FakeClientOptions, roleFixture, tmfError } from './helpers';
import { renderStudioProviders, type StudioUser } from './studioRender';

type Role = IdentityComponents['schemas']['Role'];
type RoleCreate = IdentityComponents['schemas']['RoleCreate'];
type RoleUpdate = IdentityComponents['schemas']['RoleUpdate'];

type FakeResult = { data?: unknown; error?: unknown };

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const SCREEN_DESCRIPTION =
  'List, create and update role records. Assigning roles to users happens in Users and groups.';

const ADMIN_USER: StudioUser = { sub: 'admin-1', groups: ['admin'], email: 'admin@galaxy.test' };
const CATALOG_MANAGER: StudioUser = {
  sub: 'cat-1',
  groups: ['catalogManager'],
  email: 'catalog@galaxy.test',
};

/* -------------------------------------------------------------------------- */
/* Fixtures and fake handlers                                                 */
/* -------------------------------------------------------------------------- */

function baseRoles(): Role[] {
  return [
    roleFixture({ id: 'r-admin', name: 'admin' }),
    roleFixture({ id: 'r-cpm', name: 'customerProjectManager' }),
    roleFixture({ id: 'r-billing', name: 'billingClerk' }),
  ];
}

interface RoleState {
  roles: Role[];
}

/** Fake identity-access handlers: GET/POST/PATCH dispatch by path and persist
 *  to the shared state so a re-render proves persistence. */
function createHandlers(state: RoleState): FakeClientOptions {
  return {
    GET: async (path) => {
      if (path === '/role') return { data: [...state.roles] };
      return { data: [] };
    },
    POST: async (path, body) => {
      if (path === '/role') {
        const create = body as RoleCreate;
        const created = roleFixture({
          id: `r-${create.name}`,
          name: create.name,
          description: create.description ?? '',
          isSystem: false,
        });
        state.roles = [...state.roles, created];
        return { data: created };
      }
      return { data: {} };
    },
    PATCH: async (path, body, pathParams) => {
      if (path === '/role/{id}') {
        const id = String(pathParams?.id ?? '');
        const existing = state.roles.find((role) => role.id === id);
        if (!existing) return tmfError(404, 'NotFound', 'Role not found.', 'corr-404');
        const patch = body as RoleUpdate;
        const updated: Role = { ...existing, ...patch };
        state.roles = state.roles.map((role) => (role.id === id ? updated : role));
        return { data: updated };
      }
      return { data: {} };
    },
  };
}

function renderRoles(opts: { user?: StudioUser; clients?: FakeClientOptions } = {}) {
  return renderStudioProviders(<RoleDefinitionsScreen />, {
    user: opts.user ?? ADMIN_USER,
    clients: opts.clients ?? createHandlers({ roles: baseRoles() }),
    endpoint: null,
  });
}

function callsOf(calls: FakeCall[], method: FakeCall['method'], path: string): FakeCall[] {
  return calls.filter((call) => call.method === method && call.path === path);
}

function callAt(calls: FakeCall[], method: FakeCall['method'], path: string, index = 0): FakeCall {
  const call = callsOf(calls, method, path)[index];
  if (!call) throw new Error(`No ${method} ${path} call recorded at index ${index}`);
  return call;
}

async function expectNoViolations(container: HTMLElement = document.body) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((violation) => `${violation.id}: ${violation.description}`)).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* Screen states                                                              */
/* -------------------------------------------------------------------------- */

describe('studio__role_definitions__screen_states', () => {
  it('shows the loading state while the role read is pending and no role row', async () => {
    let resolveGet: ((result: FakeResult) => void) | undefined;
    const clients: FakeClientOptions = {
      GET: (path) => {
        if (path === '/role') {
          return new Promise<FakeResult>((resolve) => {
            resolveGet = resolve;
          });
        }
        return Promise.resolve({ data: [] });
      },
    };
    const rendered = renderRoles({ clients });
    expect(screen.getByTestId('role-definitions-screen')).toBeInTheDocument();
    expect(screen.getByTestId('table-loading')).toBeInTheDocument();
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    expect(screen.queryByTestId('role-definitions-empty')).not.toBeInTheDocument();
    await expectNoViolations();

    resolveGet?.({ data: baseRoles() });
    await screen.findByTestId('role-row-r-admin');
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('shows the empty state with the New role action when no role exists', async () => {
    renderRoles({ clients: createHandlers({ roles: [] }) });
    const empty = await screen.findByTestId('role-definitions-empty');
    expect(within(empty).getByText('No roles yet')).toBeInTheDocument();
    expect(
      within(empty).getByText('Create a role to name a set of platform permissions.'),
    ).toBeInTheDocument();
    expect(within(empty).getByTestId('role-definitions-new-role')).toBeInTheDocument();
    expect(screen.getByTestId('table-empty')).toBeInTheDocument();
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();
    await expectNoViolations();
  });

  it('renders a retryable error with the server correlation id and a retry that lists the roles', async () => {
    const user = userEvent.setup();
    const state: RoleState = { roles: baseRoles() };
    const base = createHandlers(state);
    const server = {
      reason: 'ServiceUnavailable',
      message: 'The role catalogue is temporarily unavailable.',
      correlationId: 'corr-role-read-503',
    };
    let getCount = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/role') {
          getCount += 1;
          if (getCount === 1) return tmfError(503, server.reason, server.message, server.correlationId);
          return { data: [...state.roles] };
        }
        return { data: [] };
      },
    };
    const rendered = renderRoles({ clients });
    const errorState = await screen.findByTestId('error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(screen.queryByTestId('role-definitions-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(errorState).getByTestId('error-retry'));
    await screen.findByTestId('role-row-r-admin');
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
    expect(screen.getByTestId('role-row-r-cpm')).toBeInTheDocument();
    expect(screen.getByTestId('role-row-r-billing')).toBeInTheDocument();
    const gets = callsOf(rendered.calls, 'GET', '/role');
    expect(gets).toHaveLength(2);
    expect(gets[0].query).toEqual({ limit: 200 });
    expect(gets[1].query).toEqual({ limit: 200 });
    await expectNoViolations();
  });

  it('renders a retryable error and no empty list when the role read returns a non-JSON 200 fallback', async () => {
    const clients: FakeClientOptions = {
      GET: async (path) =>
        path === '/role' ? { data: '<!doctype html><html><body>SPA fallback</body></html>' } : { data: [] },
    };
    renderRoles({ clients });
    const errorState = await screen.findByTestId('error-state');
    expect(within(errorState).getByText(/unexpected response \(not a JSON array\)/)).toBeInTheDocument();
    expect(within(errorState).queryByTestId('error-correlation-id')).not.toBeInTheDocument();
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    expect(screen.queryByTestId('role-definitions-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-empty')).not.toBeInTheDocument();
    await expectNoViolations();
  });

  it('renders the delivered access-refused naming admin with zero requests when the caller lacks the admin role', async () => {
    const rendered = renderRoles({ user: CATALOG_MANAGER });
    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-message')).toHaveTextContent(
      'This screen requires one of these roles: admin.',
    );
    expect(screen.queryByTestId('role-definitions-screen')).not.toBeInTheDocument();
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-loading')).not.toBeInTheDocument();
    expect(rendered.calls).toHaveLength(0);
    await expectNoViolations();
  });

  it('renders access refused with the server reason and correlation id on a 403 read and clears the admin cache', async () => {
    const server = {
      reason: 'Forbidden',
      message: 'Policy denied the role read.',
      correlationId: 'corr-role-read-403',
    };
    const base = createHandlers({ roles: baseRoles() });
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) =>
        path === '/role' ? tmfError(403, server.reason, server.message, server.correlationId) : { data: [] },
    };
    const rendered = renderRoles({ clients });
    const refused = await screen.findByTestId('role-definitions-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    expect(screen.queryByTestId('role-definitions-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-empty')).not.toBeInTheDocument();
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();
  });
});

/* -------------------------------------------------------------------------- */
/* List, create and update                                                    */
/* -------------------------------------------------------------------------- */

describe('studio__role_definitions__list_and_edit', () => {
  it('lists admin, customerProjectManager and billingClerk with system-role marking and edit actions', async () => {
    const state: RoleState = { roles: baseRoles() };
    const rendered = renderRoles({ clients: createHandlers(state) });
    await screen.findByTestId('role-row-r-admin');

    expect(screen.getByRole('heading', { name: 'Role definitions' })).toBeInTheDocument();
    expect(screen.getByText(SCREEN_DESCRIPTION)).toBeInTheDocument();

    const adminRow = screen.getByTestId('role-row-r-admin');
    expect(within(adminRow).getByTestId('role-name-r-admin')).toHaveTextContent('admin');
    expect(within(adminRow).getByTestId('role-description-r-admin')).toHaveTextContent(
      'Platform administrator — sees all customers and all admin APIs.',
    );
    expect(within(adminRow).getByTestId('role-system-r-admin')).toHaveTextContent('System role');
    expect(within(adminRow).getByTestId('role-edit-r-admin')).toHaveAttribute('aria-label', 'Edit role admin');

    const cpmRow = screen.getByTestId('role-row-r-cpm');
    expect(within(cpmRow).getByTestId('role-name-r-cpm')).toHaveTextContent('customerProjectManager');
    expect(within(cpmRow).getByTestId('role-system-r-cpm')).toHaveTextContent('System role');

    const billingRow = screen.getByTestId('role-row-r-billing');
    expect(within(billingRow).getByTestId('role-name-r-billing')).toHaveTextContent('billingClerk');
    expect(within(billingRow).getByTestId('role-description-r-billing')).toHaveTextContent(
      'Can read billing-bridge records.',
    );
    expect(within(billingRow).getByTestId('role-system-r-billing')).toHaveTextContent(
      'Not a system role',
    );

    expect(screen.getByTestId('role-definitions-new-role')).toBeInTheDocument();
    expect(screen.queryByTestId('role-definitions-empty')).not.toBeInTheDocument();

    const rows = screen.getAllByTestId(/^role-row-/).map((row) => row.getAttribute('data-testid'));
    expect(rows).toEqual(['role-row-r-admin', 'role-row-r-cpm', 'role-row-r-billing']);
    expect(callAt(rendered.calls, 'GET', '/role').query).toEqual({ limit: 200 });
    await expectNoViolations();
  });

  it('creates a role with a name and description, persists it and shows it on re-open', async () => {
    const user = userEvent.setup();
    const state: RoleState = {
      roles: [
        roleFixture({ id: 'r-admin', name: 'admin' }),
        roleFixture({ id: 'r-cpm', name: 'customerProjectManager' }),
      ],
    };
    const rendered = renderRoles({ clients: createHandlers(state) });
    await screen.findByTestId('role-row-r-admin');

    await user.click(screen.getByTestId('role-definitions-new-role'));
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), 'billingClerk');
    await user.type(
      within(dialog).getByTestId('role-form-description'),
      'Can read billing-bridge records.',
    );
    await expectNoViolations();
    await user.click(within(dialog).getByTestId('role-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(1));
    const post = callAt(rendered.calls, 'POST', '/role');
    expect(post.body).toEqual({
      name: 'billingClerk',
      description: 'Can read billing-bridge records.',
    });
    expect(post.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(post.body).not.toHaveProperty('isSystem');
    expect(post.body).not.toHaveProperty('id');
    expect(post.body).not.toHaveProperty('href');

    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
    const row = await screen.findByTestId('role-row-r-billingClerk');
    expect(within(row).getByTestId('role-name-r-billingClerk')).toHaveTextContent('billingClerk');
    expect(within(row).getByTestId('role-description-r-billingClerk')).toHaveTextContent(
      'Can read billing-bridge records.',
    );
    expect(within(row).getByTestId('role-system-r-billingClerk')).toHaveTextContent(
      'Not a system role',
    );
    // onSettled invalidation re-reads the roles list
    await waitFor(() => expect(callsOf(rendered.calls, 'GET', '/role').length).toBeGreaterThanOrEqual(2));

    // re-opening the screen shows the persisted role
    rendered.unmount();
    const reopened = renderRoles({ clients: createHandlers(state) });
    const reopenedRow = await screen.findByTestId('role-row-r-billingClerk');
    expect(within(reopenedRow).getByTestId('role-name-r-billingClerk')).toHaveTextContent(
      'billingClerk',
    );
    expect(within(reopenedRow).getByTestId('role-description-r-billingClerk')).toHaveTextContent(
      'Can read billing-bridge records.',
    );
    expect(reopened.calls.some((call) => call.method === 'POST')).toBe(false);
  });

  it('updates a non-system role name and description with a merge-patch diff and persists it', async () => {
    const user = userEvent.setup();
    const state: RoleState = {
      roles: [
        roleFixture({ id: 'r-admin', name: 'admin' }),
        roleFixture({ id: 'r-billing', name: 'billingClerk' }),
      ],
    };
    const rendered = renderRoles({ clients: createHandlers(state) });
    await screen.findByTestId('role-row-r-billing');

    await user.click(screen.getByTestId('role-edit-r-billing'));
    const dialog = await screen.findByTestId('role-form-dialog');
    const nameInput = within(dialog).getByTestId('role-form-name');
    expect(nameInput).toHaveValue('billingClerk');
    await user.clear(nameInput);
    await user.type(nameInput, 'billingOfficer');
    const descriptionInput = within(dialog).getByTestId('role-form-description');
    expect(descriptionInput).toHaveValue('Can read billing-bridge records.');
    await user.clear(descriptionInput);
    await user.type(descriptionInput, 'Can read billing-bridge and inventory records.');
    await expectNoViolations();
    await user.click(within(dialog).getByTestId('role-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')).toHaveLength(1));
    const patch = callAt(rendered.calls, 'PATCH', '/role/{id}');
    expect(patch.pathParams).toEqual({ id: 'r-billing' });
    expect(patch.body).toEqual({
      name: 'billingOfficer',
      description: 'Can read billing-bridge and inventory records.',
    });
    expect(patch.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(patch.headers?.['Content-Type']).toBe('application/merge-patch+json');
    expect(patch.body).not.toHaveProperty('isSystem');
    expect(patch.body).not.toHaveProperty('id');
    expect(patch.body).not.toHaveProperty('href');

    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
    const row = screen.getByTestId('role-row-r-billing');
    expect(within(row).getByTestId('role-name-r-billing')).toHaveTextContent('billingOfficer');
    expect(within(row).getByTestId('role-description-r-billing')).toHaveTextContent(
      'Can read billing-bridge and inventory records.',
    );

    rendered.unmount();
    renderRoles({ clients: createHandlers(state) });
    const reopened = await screen.findByTestId('role-row-r-billing');
    expect(within(reopened).getByTestId('role-name-r-billing')).toHaveTextContent('billingOfficer');
    expect(within(reopened).getByTestId('role-description-r-billing')).toHaveTextContent(
      'Can read billing-bridge and inventory records.',
    );
  });

  it('shows a system role name read-only with no input control and updates only its description', async () => {
    const user = userEvent.setup();
    const state: RoleState = {
      roles: [
        roleFixture({ id: 'r-admin', name: 'admin' }),
        roleFixture({ id: 'r-cpm', name: 'customerProjectManager' }),
      ],
    };
    const rendered = renderRoles({ clients: createHandlers(state) });
    await screen.findByTestId('role-row-r-admin');

    await user.click(screen.getByTestId('role-edit-r-admin'));
    const dialog = await screen.findByTestId('role-form-dialog');
    expect(within(dialog).getByTestId('role-form-name-readonly')).toHaveTextContent('admin');
    expect(within(dialog).queryByTestId('role-form-name')).not.toBeInTheDocument();
    expect(within(dialog).getByText('Role name (system role — not editable)')).toBeInTheDocument();
    expect(within(dialog).queryByRole('textbox', { name: /role name/i })).not.toBeInTheDocument();

    const descriptionInput = within(dialog).getByTestId('role-form-description');
    expect(descriptionInput).toHaveValue('Platform administrator — sees all customers and all admin APIs.');
    await user.clear(descriptionInput);
    await user.type(descriptionInput, 'Platform administrator.');
    await expectNoViolations();
    await user.click(within(dialog).getByTestId('role-form-save'));

    await waitFor(() => expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')).toHaveLength(1));
    const patch = callAt(rendered.calls, 'PATCH', '/role/{id}');
    expect(patch.pathParams).toEqual({ id: 'r-admin' });
    expect(patch.body).toEqual({ description: 'Platform administrator.' });
    expect(patch.body).not.toHaveProperty('name');
    expect(patch.body).not.toHaveProperty('isSystem');
    expect(patch.body).not.toHaveProperty('id');
    expect(patch.body).not.toHaveProperty('href');
    expect(patch.headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(patch.headers?.['Content-Type']).toBe('application/merge-patch+json');

    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
    const row = screen.getByTestId('role-row-r-admin');
    expect(within(row).getByTestId('role-name-r-admin')).toHaveTextContent('admin');
    expect(within(row).getByTestId('role-description-r-admin')).toHaveTextContent(
      'Platform administrator.',
    );
    expect(within(row).getByTestId('role-system-r-admin')).toHaveTextContent('System role');

    rendered.unmount();
    renderRoles({ clients: createHandlers(state) });
    const reopened = await screen.findByTestId('role-row-r-admin');
    expect(within(reopened).getByTestId('role-name-r-admin')).toHaveTextContent('admin');
    expect(within(reopened).getByTestId('role-description-r-admin')).toHaveTextContent(
      'Platform administrator.',
    );
  });

  it('closes the edit dialog with no request when the diff is empty', async () => {
    const user = userEvent.setup();
    const state: RoleState = {
      roles: [
        roleFixture({ id: 'r-billing', name: 'billingClerk' }),
        roleFixture({ id: 'r-admin', name: 'admin' }),
      ],
    };
    const rendered = renderRoles({ clients: createHandlers(state) });
    await screen.findByTestId('role-row-r-billing');

    await user.click(screen.getByTestId('role-edit-r-billing'));
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.click(within(dialog).getByTestId('role-form-save'));
    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
    expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')).toHaveLength(0);
    expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(0);
    expect(screen.getByTestId('role-row-r-billing')).toBeInTheDocument();
  });

  it('rejects a blank role name before any request and moves focus to the name input', async () => {
    const user = userEvent.setup();
    const state: RoleState = { roles: baseRoles() };
    const rendered = renderRoles({ clients: createHandlers(state) });
    await screen.findByTestId('role-row-r-admin');

    await user.click(screen.getByTestId('role-definitions-new-role'));
    const dialog = await screen.findByTestId('role-form-dialog');
    const nameInput = within(dialog).getByTestId('role-form-name');
    await user.type(nameInput, '   ');
    await user.click(within(dialog).getByTestId('role-form-save'));

    const error = await within(dialog).findByTestId('role-form-name-error');
    expect(error).toHaveAttribute('role', 'alert');
    expect(error).toHaveTextContent('Role name is required.');
    expect(nameInput).toHaveAttribute('aria-invalid', 'true');
    expect(nameInput).toHaveAttribute('aria-describedby', 'role-form-name-error');
    expect(document.activeElement).toBe(nameInput);
    expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(0);
    expect(screen.getByTestId('role-form-dialog')).toBeInTheDocument();
    await expectNoViolations();
  });
});

/* -------------------------------------------------------------------------- */
/* Command refusals and failures                                              */
/* -------------------------------------------------------------------------- */

describe('studio__role_definitions__command_outcomes', () => {
  it('shows a 409 refusal with the server reason, message and correlation id and leaves the list unchanged', async () => {
    const user = userEvent.setup();
    const state: RoleState = {
      roles: [
        roleFixture({ id: 'r-billing', name: 'billingClerk' }),
        roleFixture({ id: 'r-officer', name: 'billingOfficer', description: 'Existing officer role.' }),
      ],
    };
    const server = {
      reason: 'Conflict',
      message: 'A role named billingOfficer already exists.',
      correlationId: 'corr-rename-409',
    };
    const base = createHandlers(state);
    let getCount = 0;
    const clients: FakeClientOptions = {
      ...base,
      GET: async (path) => {
        if (path === '/role') {
          getCount += 1;
          return { data: [...state.roles] };
        }
        return { data: [] };
      },
      PATCH: async (path) =>
        path === '/role/{id}'
          ? tmfError(409, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRoles({ clients });
    await screen.findByTestId('role-row-r-billing');
    const initialGets = getCount;

    await user.click(screen.getByTestId('role-edit-r-billing'));
    const dialog = await screen.findByTestId('role-form-dialog');
    const nameInput = within(dialog).getByTestId('role-form-name');
    await user.clear(nameInput);
    await user.type(nameInput, 'billingOfficer');
    await user.click(within(dialog).getByTestId('role-form-save'));

    const banner = await within(dialog).findByTestId('role-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(within(banner).getByTestId('role-form-error-reason')).toHaveTextContent(server.reason);
    expect(within(banner).getByTestId('role-form-error-message')).toHaveTextContent(server.message);
    expect(within(banner).getByTestId('role-form-error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    // the form values are kept for correction and the dialog stays open
    expect(within(dialog).getByTestId('role-form-name')).toHaveValue('billingOfficer');
    expect(screen.queryByTestId('role-form-error-state')).not.toBeInTheDocument();
    expect(screen.getByTestId('role-form-dialog')).toBeInTheDocument();
    expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')).toHaveLength(1);
    expect(callsOf(rendered.calls, 'PATCH', '/role/{id}')[0].headers?.['Idempotency-Key']).toMatch(
      UUID_RE,
    );

    // onSettled invalidation refreshes the list; the refusal left it unchanged
    await waitFor(() => expect(getCount).toBeGreaterThan(initialGets));
    const row = screen.getByTestId('role-row-r-billing');
    expect(within(row).getByTestId('role-name-r-billing')).toHaveTextContent('billingClerk');
    const names = screen.getAllByTestId(/^role-name-/).map((cell) => cell.textContent);
    expect(names.filter((name) => name === 'billingOfficer')).toHaveLength(1);
    await expectNoViolations();
  });

  it('renders access refused with the server reason and correlation id on a 403 save and clears cached roles', async () => {
    const user = userEvent.setup();
    const state: RoleState = {
      roles: [
        roleFixture({ id: 'r-admin', name: 'admin' }),
        roleFixture({ id: 'r-cpm', name: 'customerProjectManager' }),
      ],
    };
    const server = {
      reason: 'Forbidden',
      message: 'The policy refuses role creation.',
      correlationId: 'corr-save-403',
    };
    const base = createHandlers(state);
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path) =>
        path === '/role'
          ? tmfError(403, server.reason, server.message, server.correlationId)
          : { data: {} },
    };
    const rendered = renderRoles({ clients });
    await screen.findByTestId('role-row-r-admin');

    await user.click(screen.getByTestId('role-definitions-new-role'));
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), 'billingClerk');
    await user.click(within(dialog).getByTestId('role-form-save'));

    const refused = await screen.findByTestId('role-definitions-access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent(server.reason);
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument();
    expect(screen.queryByTestId('role-row-r-admin')).not.toBeInTheDocument();
    expect(screen.queryByTestId('table-empty')).not.toBeInTheDocument();
    expect(screen.queryByTestId('role-definitions-empty')).not.toBeInTheDocument();
    expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(1);
    await waitFor(() => {
      const adminQueries = rendered.queryClient
        .getQueryCache()
        .getAll()
        .filter((query) => query.queryKey[0] === 'admin');
      expect(adminQueries).toHaveLength(0);
    });
    await expectNoViolations();
  });

  it('keeps the entered values on a 503 save and retries with the same Idempotency-Key', async () => {
    const user = userEvent.setup();
    const state: RoleState = {
      roles: [
        roleFixture({ id: 'r-admin', name: 'admin' }),
        roleFixture({ id: 'r-cpm', name: 'customerProjectManager' }),
      ],
    };
    const server = {
      reason: 'ServiceUnavailable',
      message: 'Role creation is temporarily unavailable.',
      correlationId: 'corr-save-503',
    };
    const base = createHandlers(state);
    let postCount = 0;
    const clients: FakeClientOptions = {
      ...base,
      POST: async (path, body) => {
        if (path !== '/role') return { data: {} };
        postCount += 1;
        if (postCount === 1) return tmfError(503, server.reason, server.message, server.correlationId);
        const create = body as RoleCreate;
        const created = roleFixture({
          id: `r-${create.name}`,
          name: create.name,
          description: create.description ?? '',
          isSystem: false,
        });
        state.roles = [...state.roles, created];
        return { data: created };
      },
    };
    const rendered = renderRoles({ clients });
    await screen.findByTestId('role-row-r-admin');

    await user.click(screen.getByTestId('role-definitions-new-role'));
    const dialog = await screen.findByTestId('role-form-dialog');
    await user.type(within(dialog).getByTestId('role-form-name'), 'billingClerk');
    await user.type(
      within(dialog).getByTestId('role-form-description'),
      'Can read billing-bridge records.',
    );
    await user.click(within(dialog).getByTestId('role-form-save'));

    const errorState = await within(dialog).findByTestId('role-form-error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent(
      server.correlationId,
    );
    expect(within(errorState).getByText(server.message)).toBeInTheDocument();
    expect(within(dialog).getByTestId('role-form-name')).toHaveValue('billingClerk');
    expect(within(dialog).getByTestId('role-form-description')).toHaveValue(
      'Can read billing-bridge records.',
    );
    expect(within(dialog).queryByTestId('role-form-error')).not.toBeInTheDocument();
    await expectNoViolations();

    await user.click(within(dialog).getByTestId('error-retry'));
    await waitFor(() => expect(callsOf(rendered.calls, 'POST', '/role')).toHaveLength(2));
    const attempts = callsOf(rendered.calls, 'POST', '/role');
    expect(attempts[0].headers?.['Idempotency-Key']).toMatch(UUID_RE);
    expect(attempts.every((call) => call.headers?.['Idempotency-Key'] === attempts[0].headers?.['Idempotency-Key'])).toBe(
      true,
    );
    expect(attempts[1].body).toEqual(attempts[0].body);

    await waitFor(() => expect(screen.queryByTestId('role-form-dialog')).not.toBeInTheDocument());
    const row = await screen.findByTestId('role-row-r-billingClerk');
    expect(within(row).getByTestId('role-name-r-billingClerk')).toHaveTextContent('billingClerk');
    expect(within(row).getByTestId('role-description-r-billingClerk')).toHaveTextContent(
      'Can read billing-bridge records.',
    );
    expect(screen.getAllByTestId(/^role-name-/).filter((cell) => cell.textContent === 'billingClerk')).toHaveLength(1);
  });
});
