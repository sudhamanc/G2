/**
 * Task 6.4 — Studio Users and groups editor dialogs: GroupEditorDialog (admin
 * create/rename/delete with searchable pickers), UserEditorDialog (admin roles
 * and direct customers) and GroupMembersDialog (admin and group admin member
 * add/remove). (design › UI › Components/files, States; studio spec "Users and
 * groups screen configures groups, memberships and user access", "Users and
 * groups screen uses searchable pickers with no typed identifiers", "Group
 * admin view is limited to members of administered groups"; threat-model T-3,
 * T-8, I-9).
 *
 * Verifies:
 * - admin creates/renames a group selecting administrators, members and
 *   covered customers from searchable pickers and the saved state persists;
 * - delete runs through a destructive ConfirmAction;
 * - admin edits roles and direct customers and sees the saved state on reopen;
 * - group admin adds a member from the server-mode `GET /user?search=` picker
 *   and removes a member with `DELETE /userGroupMember/{id}`;
 * - pickers filter as the person types and offer nothing on no match (only
 *   selectable entries are listed);
 * - no text input on any dialog accepts a user, customer, role or group
 *   identifier (the only free-text field is the group name);
 * - a 409/400 save refusal renders the inline alert
 *   `users-and-groups-save-error` with the TMF reason and correlation id,
 *   leaves the change unapplied and reloads the list;
 * - a 503 renders ErrorState with the correlation id and a Retry that keeps
 *   the entered values and re-submits the same body with the same
 *   Idempotency-Key;
 * - a 403 renders AccessRefused with the reason and correlation id;
 * - input validation blocks a blank name or missing administrator;
 * - axe (WCAG 2.2 AA) is clean for the dialogs.
 */
import { useState, type ReactNode } from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import axe from 'axe-core';
import { describe, expect, it, vi } from 'vitest';
import { ClientsProvider, type GalaxyStudioClients } from '@/lib/api/clients';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import {
  useUserGroups,
  type CustomerAssignment,
  type DemoCustomer,
  type Role,
  type User,
  type UserGroup,
  type UserGroupCreate,
  type UserGroupUpdate,
  type UserRole,
} from '@/features/users-and-groups/usersAndGroupsQueries';
import { GroupEditorDialog } from '@/features/users-and-groups/GroupEditorDialog';
import { UserEditorDialog } from '@/features/users-and-groups/UserEditorDialog';
import { GroupMembersDialog } from '@/features/users-and-groups/GroupMembersDialog';

const BASE = '/tmf-api/identityAccessManagement/v1';
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/* -------------------------------------------------------------------------- */
/* Fake identity-access client (mirrors the auth-fetch wrapper)               */
/* -------------------------------------------------------------------------- */

type FakeMethod = 'GET' | 'POST' | 'PATCH' | 'DELETE';

interface GeneratedRequest {
  params?: {
    path?: { id?: string };
    query?: Record<string, unknown>;
    header?: Record<string, string>;
  };
  headers?: Record<string, string>;
  body?: unknown;
}

interface RecordedCall {
  method: FakeMethod;
  path: string;
  pathParam?: string;
  query?: Record<string, unknown>;
  body?: unknown;
  headers: Record<string, string>;
}

interface EndpointInput {
  pathParam?: string;
  query?: Record<string, unknown>;
  body?: unknown;
  headers: Record<string, string>;
}

interface EndpointResult {
  data?: unknown;
  error?: ApiError;
}

type Endpoint = (input: EndpointInput) => EndpointResult | Promise<EndpointResult>;

interface IdentityFake {
  client: GalaxyStudioClients['identityAccess'];
  calls: RecordedCall[];
}

function apiError(status: number, code: string, reason: string, correlationId: string): ApiError {
  return new ApiError(
    parseTmfError(status, { code, reason, message: `${reason} from identity-access` }, correlationId),
  );
}

function createIdentityFake(endpoints: Record<string, Endpoint>): IdentityFake {
  const calls: RecordedCall[] = [];

  async function invoke(
    method: FakeMethod,
    path: string,
    request?: GeneratedRequest,
  ): Promise<{ data?: unknown }> {
    const headers: Record<string, string> = {};
    for (const [name, value] of Object.entries(request?.params?.header ?? {})) {
      headers[name.toLowerCase()] = value;
    }
    for (const [name, value] of Object.entries(request?.headers ?? {})) {
      headers[name.toLowerCase()] = value;
    }
    const pathParam = request?.params?.path?.id;
    const query = request?.params?.query;
    const body = request?.body;
    calls.push({ method, path, pathParam, query, body, headers });

    const endpoint = endpoints[`${method} ${path}`];
    if (!endpoint) throw apiError(404, 'NotFound', 'NotFound', 'corr-404');
    const result = await endpoint({ pathParam, query, body, headers });
    // Mirror the auth-fetch wrapper: a non-2xx response throws an ApiError.
    if (result.error) throw result.error;
    return { data: result.data };
  }

  const client = {
    GET: vi.fn((path: string, request?: GeneratedRequest) => invoke('GET', path, request)),
    POST: vi.fn((path: string, request?: GeneratedRequest) => invoke('POST', path, request)),
    PATCH: vi.fn((path: string, request?: GeneratedRequest) => invoke('PATCH', path, request)),
    DELETE: vi.fn((path: string, request?: GeneratedRequest) => invoke('DELETE', path, request)),
  };

  return { client: client as unknown as GalaxyStudioClients['identityAccess'], calls };
}

function renderWithClients(ui: ReactNode, fake: IdentityFake) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const clients: GalaxyStudioClients = {
    productCatalog: {} as GalaxyStudioClients['productCatalog'],
    serviceCatalog: {} as GalaxyStudioClients['serviceCatalog'],
    orchestration: {} as GalaxyStudioClients['orchestration'],
    identityAccess: fake.client,
    modelRegistry: {} as unknown as GalaxyStudioClients['modelRegistry'],
  };
  return render(
    <QueryClientProvider client={queryClient}>
      <ClientsProvider clients={clients}>{ui}</ClientsProvider>
    </QueryClientProvider>,
  );
}

function callsOf(fake: IdentityFake, method: FakeMethod, path: string): RecordedCall[] {
  return fake.calls.filter((call) => call.method === method && call.path === path);
}

function callAt(fake: IdentityFake, method: FakeMethod, path: string, index = 0): RecordedCall {
  const call = callsOf(fake, method, path)[index];
  if (!call) throw new Error(`No ${method} ${path} call recorded at index ${index}`);
  return call;
}

/* -------------------------------------------------------------------------- */
/* Fixtures (design › Test design hooks › Seed data)                          */
/* -------------------------------------------------------------------------- */

const USER_PM1: User = {
  id: 'pm-1',
  href: `${BASE}/user/pm-1`,
  '@type': 'User',
  email: 'pm-1@example.internal',
  status: 'active',
};
const USER_PM2: User = {
  id: 'pm-2',
  href: `${BASE}/user/pm-2`,
  '@type': 'User',
  email: 'pm-2@example.internal',
  status: 'active',
};
const USER_PM3: User = {
  id: 'pm-3',
  href: `${BASE}/user/pm-3`,
  '@type': 'User',
  email: 'pm-3@example.internal',
  status: 'active',
};
const USER_PM4_DISABLED: User = {
  id: 'pm-4',
  href: `${BASE}/user/pm-4`,
  '@type': 'User',
  email: 'pm-4@example.internal',
  status: 'disabled',
};

const ROLE_CPM: Role = {
  id: 'role-cpm',
  href: `${BASE}/role/role-cpm`,
  '@type': 'Role',
  name: 'customerProjectManager',
  isSystem: true,
};
const ROLE_PGM: Role = {
  id: 'role-pgm',
  href: `${BASE}/role/role-pgm`,
  '@type': 'Role',
  name: 'programManager',
  isSystem: true,
};
const ROLE_OPS: Role = {
  id: 'role-ops',
  href: `${BASE}/role/role-ops`,
  '@type': 'Role',
  name: 'orderOperations',
  isSystem: true,
};
const ROLE_RO: Role = {
  id: 'role-ro',
  href: `${BASE}/role/role-ro`,
  '@type': 'Role',
  name: 'internalReadOnly',
  isSystem: true,
};

const CUSTOMER_A: DemoCustomer = {
  id: 'customer-a',
  href: `${BASE}/demoCustomer/customer-a`,
  '@type': 'DemoCustomer',
  customerKey: 'customer-a',
  name: 'Customer A',
};
const CUSTOMER_B: DemoCustomer = {
  id: 'customer-b',
  href: `${BASE}/demoCustomer/customer-b`,
  '@type': 'DemoCustomer',
  customerKey: 'customer-b',
  name: 'Customer B',
};

type MemberRef = UserGroup['members'][number];

function memberRef(id: string, userId: string): MemberRef {
  return {
    id,
    href: `${BASE}/userGroupMember/${id}`,
    '@type': 'UserGroupMember',
    user: { id: userId },
  };
}

function groupG1(overrides: Partial<UserGroup> = {}): UserGroup {
  return {
    id: 'g-1',
    href: `${BASE}/userGroup/g-1`,
    '@type': 'UserGroup',
    name: 'Connectivity PMs',
    administrators: [{ id: 'pm-1' }],
    members: [memberRef('m-1', 'pm-2')],
    coveredCustomers: [{ id: 'customer-b' }],
    createdAt: '2026-12-01T10:00:00Z',
    updatedAt: '2026-12-01T10:00:00Z',
    ...overrides,
  };
}

interface IdentityState {
  groups: UserGroup[];
  users: User[];
  roles: Role[];
  userRoles: UserRole[];
  assignments: CustomerAssignment[];
  customers: DemoCustomer[];
}

function identityState(overrides: Partial<IdentityState> = {}): IdentityState {
  return {
    groups: [groupG1()],
    users: [USER_PM1, USER_PM2, USER_PM3, USER_PM4_DISABLED],
    roles: [ROLE_CPM, ROLE_PGM, ROLE_OPS, ROLE_RO],
    userRoles: [],
    assignments: [],
    customers: [CUSTOMER_A, CUSTOMER_B],
    ...overrides,
  };
}

function baseEndpoints(state: IdentityState): Record<string, Endpoint> {
  return {
    // Return fresh array copies so React Query sees changed content on refetch.
    'GET /userGroup': () => ({ data: [...state.groups] }),
    'GET /user': (req) => {
      const search = typeof req.query?.search === 'string' ? req.query.search : undefined;
      if (search) {
        const needle = search.toLowerCase();
        return { data: state.users.filter((u) => (u.email ?? '').toLowerCase().includes(needle)) };
      }
      return { data: [...state.users] };
    },
    'GET /role': () => ({ data: [...state.roles] }),
    'GET /userRole': () => ({ data: [...state.userRoles] }),
    'GET /customerAssignment': () => ({ data: [...state.assignments] }),
    'GET /demoCustomer': () => ({ data: [...state.customers] }),
  };
}

/* -------------------------------------------------------------------------- */
/* Harnesses                                                                  */
/* -------------------------------------------------------------------------- */

/** Mirrors the screen's active groups list so invalidation refetches are observable. */
function GroupsProbe() {
  const groups = useUserGroups();
  return (
    <ul data-testid="groups-probe">
      {(groups.data ?? []).map((group) => (
        <li key={group.id} data-testid={`groups-probe-${group.id}`}>
          {group.name}
        </li>
      ))}
    </ul>
  );
}

function GroupEditorHarness({
  group,
  onDeleted,
  onAccessRefused,
}: {
  group?: UserGroup;
  onDeleted?: (groupId: string) => void;
  onAccessRefused?: () => void;
}) {
  const [open, setOpen] = useState(true);
  return (
    <>
      <GroupsProbe />
      <GroupEditorDialog
        open={open}
        onOpenChange={setOpen}
        group={group}
        onDeleted={onDeleted}
        onAccessRefused={onAccessRefused}
      />
    </>
  );
}

function UserEditorHarness({
  user,
  onAccessRefused,
}: {
  user: User;
  onAccessRefused?: () => void;
}) {
  const [open, setOpen] = useState(true);
  return (
    <>
      <button type="button" data-testid="reopen-user-editor" onClick={() => setOpen(true)}>
        Reopen
      </button>
      <UserEditorDialog open={open} onOpenChange={setOpen} user={user} onAccessRefused={onAccessRefused} />
    </>
  );
}

function GroupMembersHarness({
  group,
  onAccessRefused,
}: {
  group: UserGroup;
  onAccessRefused?: () => void;
}) {
  const [open, setOpen] = useState(true);
  return (
    <GroupMembersDialog
      open={open}
      onOpenChange={setOpen}
      group={group}
      onAccessRefused={onAccessRefused}
    />
  );
}

async function expectAxeClean() {
  const results = await axe.run(document.body, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((violation) => `${violation.id}: ${violation.description}`)).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* GroupEditorDialog                                                          */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_editors__group_editor', () => {
  it('creates a group selecting administrators and covered customers from pickers and saving persists', async () => {
    const user = userEvent.setup();
    const state = identityState({ groups: [] });
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userGroup': (req) => {
        const body = req.body as UserGroupCreate;
        const created: UserGroup = {
          id: 'g-new',
          href: `${BASE}/userGroup/g-new`,
          '@type': 'UserGroup',
          name: body.name,
          administrators: body.administrators ?? [],
          members: [],
          coveredCustomers: body.coveredCustomers ?? [],
        };
        state.groups = [...state.groups, created];
        return { data: created };
      },
    });
    renderWithClients(<GroupEditorHarness />, fake);

    const dialog = await screen.findByTestId('group-editor-dialog');
    await screen.findByTestId('group-editor-administrators-option-pm-1');
    await user.type(screen.getByTestId('group-editor-name'), 'Connectivity PMs');

    const admins = within(dialog).getByTestId('group-editor-administrators');
    await user.type(within(admins).getByTestId('group-editor-administrators-search'), 'pm-1@');
    await user.click(within(admins).getByTestId('group-editor-administrators-option-pm-1'));
    expect(within(admins).getByTestId('group-editor-administrators-selected-pm-1')).toBeInTheDocument();

    const customers = within(dialog).getByTestId('group-editor-customers');
    await screen.findByTestId('group-editor-customers-option-customer-b');
    await user.type(within(customers).getByTestId('group-editor-customers-search'), 'B');
    expect(within(customers).queryByTestId('group-editor-customers-option-customer-a')).not.toBeInTheDocument();
    await user.click(within(customers).getByTestId('group-editor-customers-option-customer-b'));
    expect(within(customers).getByTestId('group-editor-customers-selected-customer-b')).toBeInTheDocument();

    await user.click(screen.getByTestId('group-editor-save'));

    await waitFor(() => expect(callsOf(fake, 'POST', '/userGroup')).toHaveLength(1));
    const post = callAt(fake, 'POST', '/userGroup');
    expect(post.body).toEqual({
      name: 'Connectivity PMs',
      administrators: [{ id: 'pm-1' }],
      members: [],
      coveredCustomers: [{ id: 'customer-b' }],
    });
    expect(post.headers['idempotency-key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('group-editor-dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId('groups-probe-g-new')).toHaveTextContent('Connectivity PMs'));
    await waitFor(() => expect(callsOf(fake, 'GET', '/userGroup').length).toBeGreaterThanOrEqual(2));
  });

  it('renames a group from the edit dialog with a merge-patch and the saved name persists', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'PATCH /userGroup/{id}': (req) => {
        const patch = req.body as UserGroupUpdate;
        const current = state.groups.find((group) => group.id === req.pathParam);
        if (!current) return { error: apiError(404, 'NotFound', 'NotFound', 'corr-404') };
        const updated: UserGroup = { ...current, ...(patch.name !== undefined ? { name: patch.name } : {}) };
        state.groups = state.groups.map((group) => (group.id === current.id ? updated : group));
        return { data: updated };
      },
    });
    renderWithClients(<GroupEditorHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-editor-dialog');
    await screen.findByTestId('group-editor-administrators-selected-pm-1');
    const nameInput = screen.getByTestId('group-editor-name');
    expect(nameInput).toHaveValue('Connectivity PMs');
    await user.clear(nameInput);
    await user.type(nameInput, 'Core Connectivity PMs');
    await user.click(screen.getByTestId('group-editor-save'));

    await waitFor(() => expect(callsOf(fake, 'PATCH', '/userGroup/{id}')).toHaveLength(1));
    const patch = callAt(fake, 'PATCH', '/userGroup/{id}');
    expect(patch.pathParam).toBe('g-1');
    expect(patch.body).toEqual({ name: 'Core Connectivity PMs' });
    expect(patch.headers['content-type']).toBe('application/merge-patch+json');
    expect(patch.headers['idempotency-key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('group-editor-dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId('groups-probe-g-1')).toHaveTextContent('Core Connectivity PMs'));
  });

  it('edits administrators, members and covered customers with pickers and PATCHes replacement sets', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'PATCH /userGroup/{id}': (req) => {
        const patch = req.body as UserGroupUpdate;
        const current = state.groups.find((group) => group.id === req.pathParam);
        if (!current) return { error: apiError(404, 'NotFound', 'NotFound', 'corr-404') };
        const updated: UserGroup = {
          ...current,
          ...(patch.administrators ? { administrators: patch.administrators } : {}),
          ...(patch.members
            ? { members: patch.members.map((ref, index) => memberRef(`m-${index + 10}`, ref.id)) }
            : {}),
          ...(patch.coveredCustomers ? { coveredCustomers: patch.coveredCustomers } : {}),
        };
        state.groups = state.groups.map((group) => (group.id === current.id ? updated : group));
        return { data: updated };
      },
    });
    renderWithClients(<GroupEditorHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-editor-dialog');

    // add administrator pm-3 (pm-1 stays selected)
    const admins = screen.getByTestId('group-editor-administrators');
    await within(admins).findByTestId('group-editor-administrators-option-pm-3');
    await user.type(within(admins).getByTestId('group-editor-administrators-search'), 'pm-3@');
    await user.click(within(admins).getByTestId('group-editor-administrators-option-pm-3'));

    // add member pm-3 (pm-2 stays selected)
    const members = screen.getByTestId('group-editor-members');
    await within(members).findByTestId('group-editor-members-option-pm-3');
    await user.type(within(members).getByTestId('group-editor-members-search'), 'pm-3@');
    await user.click(within(members).getByTestId('group-editor-members-option-pm-3'));

    // remove covered customer B and add Customer A
    const customers = screen.getByTestId('group-editor-customers');
    await within(customers).findByTestId('group-editor-customers-option-customer-a');
    await user.click(within(customers).getByTestId('group-editor-customers-remove-customer-b'));
    await user.click(within(customers).getByTestId('group-editor-customers-option-customer-a'));

    await user.click(screen.getByTestId('group-editor-save'));

    await waitFor(() => expect(callsOf(fake, 'PATCH', '/userGroup/{id}')).toHaveLength(1));
    const patch = callAt(fake, 'PATCH', '/userGroup/{id}');
    expect(patch.pathParam).toBe('g-1');
    expect(patch.body).toEqual({
      administrators: [{ id: 'pm-1' }, { id: 'pm-3' }],
      members: [{ id: 'pm-2' }, { id: 'pm-3' }],
      coveredCustomers: [{ id: 'customer-a' }],
    });
  });

  it('deletes a group after confirming through a destructive ConfirmAction', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const onDeleted = vi.fn();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'DELETE /userGroup/{id}': (req) => {
        state.groups = state.groups.filter((group) => group.id !== req.pathParam);
        return { data: undefined };
      },
    });
    renderWithClients(<GroupEditorHarness group={groupG1()} onDeleted={onDeleted} />, fake);

    await screen.findByTestId('group-editor-dialog');
    await user.click(screen.getByTestId('group-editor-delete'));
    const confirmDialog = await screen.findByTestId('group-editor-delete-dialog');
    expect(confirmDialog).toHaveTextContent(/delete/i);
    await user.click(screen.getByTestId('group-editor-delete-confirm'));

    await waitFor(() => expect(callsOf(fake, 'DELETE', '/userGroup/{id}')).toHaveLength(1));
    const del = callAt(fake, 'DELETE', '/userGroup/{id}');
    expect(del.pathParam).toBe('g-1');
    expect(del.headers['idempotency-key']).toMatch(UUID_RE);

    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith('g-1'));
    await waitFor(() => expect(screen.queryByTestId('group-editor-dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(screen.queryByTestId('groups-probe-g-1')).not.toBeInTheDocument());
  });

  it('validates a required name and at least one administrator before sending any request', async () => {
    const user = userEvent.setup();
    const state = identityState({ groups: [] });
    const fake = createIdentityFake(baseEndpoints(state));
    renderWithClients(<GroupEditorHarness />, fake);

    await screen.findByTestId('group-editor-dialog');
    await user.click(screen.getByTestId('group-editor-save'));
    expect(await screen.findByTestId('group-editor-validation-error')).toHaveTextContent(
      'Group name is required.',
    );

    await user.type(screen.getByTestId('group-editor-name'), 'Connectivity PMs');
    await user.click(screen.getByTestId('group-editor-save'));
    expect(screen.getByTestId('group-editor-validation-error')).toHaveTextContent(
      'Select at least one administrator.',
    );
    expect(callsOf(fake, 'POST', '/userGroup')).toHaveLength(0);
  });

  it('closes an edit with no changes without sending a PATCH', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake(baseEndpoints(state));
    renderWithClients(<GroupEditorHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-editor-dialog');
    await screen.findByTestId('group-editor-administrators-selected-pm-1');
    await user.click(screen.getByTestId('group-editor-save'));
    await waitFor(() => expect(screen.queryByTestId('group-editor-dialog')).not.toBeInTheDocument());
    expect(callsOf(fake, 'PATCH', '/userGroup/{id}')).toHaveLength(0);
  });

  it('shows the 409 reason and correlation id inline, leaves the change unapplied and reloads the list', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'PATCH /userGroup/{id}': () => ({ error: apiError(409, 'Conflict', 'Conflict', 'corr-2') }),
    });
    renderWithClients(<GroupEditorHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-editor-dialog');
    const nameInput = screen.getByTestId('group-editor-name');
    await user.clear(nameInput);
    await user.type(nameInput, 'Field Services');
    await user.click(screen.getByTestId('group-editor-save'));

    const alert = await screen.findByTestId('users-and-groups-save-error');
    expect(alert).toHaveAttribute('role', 'alert');
    expect(alert).toHaveTextContent('Conflict');
    expect(alert).toHaveTextContent('corr-2');
    // Dialog stays open with the entered name so it can be corrected.
    expect(screen.getByTestId('group-editor-dialog')).toBeInTheDocument();
    expect(nameInput).toHaveValue('Field Services');
    // The refused change is unapplied and the list reloads (invalidation refetch).
    await waitFor(() => expect(screen.getByTestId('groups-probe-g-1')).toHaveTextContent('Connectivity PMs'));
    await waitFor(() => expect(callsOf(fake, 'GET', '/userGroup').length).toBeGreaterThanOrEqual(2));
    expect(state.groups[0]?.name).toBe('Connectivity PMs');
  });

  it('shows ErrorState with correlation id on 503, keeps values and retries with the same Idempotency-Key', async () => {
    const user = userEvent.setup();
    const state = identityState({ groups: [] });
    let attempts = 0;
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userGroup': (req) => {
        attempts += 1;
        if (attempts === 1) {
          return { error: apiError(503, 'PolicyServiceUnavailable', 'PolicyServiceUnavailable', 'corr-9') };
        }
        const body = req.body as UserGroupCreate;
        const created: UserGroup = {
          id: 'g-new',
          href: `${BASE}/userGroup/g-new`,
          '@type': 'UserGroup',
          name: body.name,
          administrators: body.administrators ?? [],
          members: [],
          coveredCustomers: body.coveredCustomers ?? [],
        };
        state.groups = [...state.groups, created];
        return { data: created };
      },
    });
    renderWithClients(<GroupEditorHarness />, fake);

    await screen.findByTestId('group-editor-dialog');
    await screen.findByTestId('group-editor-administrators-option-pm-1');
    await user.type(screen.getByTestId('group-editor-name'), 'Connectivity PMs');
    const admins = screen.getByTestId('group-editor-administrators');
    await user.click(within(admins).getByTestId('group-editor-administrators-option-pm-1'));
    await user.click(screen.getByTestId('group-editor-save'));

    const errorState = await screen.findByTestId('error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(within(errorState).getByTestId('error-retry')).toBeInTheDocument();
    // Entered values are kept.
    expect(screen.getByTestId('group-editor-name')).toHaveValue('Connectivity PMs');
    expect(screen.getByTestId('group-editor-administrators-selected-pm-1')).toBeInTheDocument();

    const first = callAt(fake, 'POST', '/userGroup');
    await user.click(screen.getByTestId('error-retry'));
    await waitFor(() => expect(callsOf(fake, 'POST', '/userGroup')).toHaveLength(2));
    const second = callAt(fake, 'POST', '/userGroup', 1);
    expect(second.headers['idempotency-key']).toBe(first.headers['idempotency-key']);
    expect(second.body).toEqual(first.body);

    await waitFor(() => expect(screen.queryByTestId('group-editor-dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId('groups-probe-g-new')).toHaveTextContent('Connectivity PMs'));
  });

  it('renders AccessRefused with reason and correlation id on a 403 save', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const onAccessRefused = vi.fn();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'PATCH /userGroup/{id}': () => ({ error: apiError(403, 'Forbidden', 'Forbidden', 'corr-5') }),
    });
    renderWithClients(<GroupEditorHarness group={groupG1()} onAccessRefused={onAccessRefused} />, fake);

    await screen.findByTestId('group-editor-dialog');
    const nameInput = screen.getByTestId('group-editor-name');
    await user.clear(nameInput);
    await user.type(nameInput, 'Core Connectivity PMs');
    await user.click(screen.getByTestId('group-editor-save'));

    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(refused).toHaveTextContent('Forbidden');
    expect(refused).toHaveTextContent('corr-5');
    expect(onAccessRefused).toHaveBeenCalledTimes(1);
    // The form is hidden once access is refused.
    expect(screen.queryByTestId('group-editor-save')).not.toBeInTheDocument();
  });

  it('filters the covered-customers picker as the person types and offers nothing on no match', async () => {
    const user = userEvent.setup();
    const state = identityState({ groups: [] });
    const fake = createIdentityFake(baseEndpoints(state));
    renderWithClients(<GroupEditorHarness />, fake);

    await screen.findByTestId('group-editor-dialog');
    await screen.findByTestId('group-editor-customers-option-customer-a');
    const customers = screen.getByTestId('group-editor-customers');

    await user.type(within(customers).getByTestId('group-editor-customers-search'), 'Zzz');
    expect(within(customers).getByTestId('group-editor-customers-empty')).toBeInTheDocument();
    expect(within(customers).queryByRole('option')).not.toBeInTheDocument();
    expect(within(customers).queryByTestId('group-editor-customers-selected-customer-a')).not.toBeInTheDocument();

    await user.clear(within(customers).getByTestId('group-editor-customers-search'));
    await user.type(within(customers).getByTestId('group-editor-customers-search'), 'B');
    expect(within(customers).getByTestId('group-editor-customers-option-customer-b')).toBeInTheDocument();
    expect(within(customers).queryByTestId('group-editor-customers-option-customer-a')).not.toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* UserEditorDialog                                                           */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_editors__user_editor', () => {
  it('assigns a role and a direct customer from pickers and the saved state shows on reopen', async () => {
    const user = userEvent.setup();
    const state = identityState({ userRoles: [], assignments: [] });
    let counter = 0;
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userRole': (req) => {
        const body = req.body as { user: { id: string }; role: { id: string } };
        counter += 1;
        const created: UserRole = {
          id: `ur-new-${counter}`,
          href: `${BASE}/userRole/ur-new-${counter}`,
          '@type': 'UserRole',
          user: body.user,
          role: body.role,
          assignedAt: '2026-12-20T10:00:00Z',
        };
        state.userRoles = [...state.userRoles, created];
        return { data: created };
      },
      'POST /customerAssignment': (req) => {
        const body = req.body as { user: { id: string }; customer: { id: string } };
        counter += 1;
        const created: CustomerAssignment = {
          id: `ca-new-${counter}`,
          href: `${BASE}/customerAssignment/ca-new-${counter}`,
          '@type': 'CustomerAssignment',
          user: body.user,
          customer: body.customer,
          assignedAt: '2026-12-20T10:00:00Z',
        };
        state.assignments = [...state.assignments, created];
        return { data: created };
      },
    });
    renderWithClients(<UserEditorHarness user={USER_PM3} />, fake);

    await screen.findByTestId('user-editor-dialog');
    // Roles are listed by name; the picker filters as the person types.
    const roles = screen.getByTestId('user-editor-roles');
    await within(roles).findByTestId('user-editor-roles-option-role-cpm');
    expect(within(roles).getByTestId('user-editor-roles-option-role-cpm')).toHaveTextContent(
      'customerProjectManager',
    );
    expect(within(roles).getByTestId('user-editor-roles-option-role-pgm')).toHaveTextContent('programManager');
    await user.type(within(roles).getByTestId('user-editor-roles-search'), 'customer');
    expect(within(roles).queryByTestId('user-editor-roles-option-role-pgm')).not.toBeInTheDocument();
    await user.click(within(roles).getByTestId('user-editor-roles-option-role-cpm'));
    expect(within(roles).getByTestId('user-editor-roles-selected-role-cpm')).toBeInTheDocument();

    // no match offers nothing selectable
    await user.clear(within(roles).getByTestId('user-editor-roles-search'));
    await user.type(within(roles).getByTestId('user-editor-roles-search'), 'Zzz');
    expect(within(roles).getByTestId('user-editor-roles-empty')).toBeInTheDocument();
    expect(within(roles).queryByRole('option')).not.toBeInTheDocument();

    const customers = screen.getByTestId('user-editor-customers');
    await within(customers).findByTestId('user-editor-customers-option-customer-a');
    await user.type(within(customers).getByTestId('user-editor-customers-search'), 'A');
    expect(within(customers).queryByTestId('user-editor-customers-option-customer-b')).not.toBeInTheDocument();
    await user.click(within(customers).getByTestId('user-editor-customers-option-customer-a'));

    await user.click(screen.getByTestId('user-editor-save'));

    await waitFor(() => expect(callsOf(fake, 'POST', '/userRole')).toHaveLength(1));
    await waitFor(() => expect(callsOf(fake, 'POST', '/customerAssignment')).toHaveLength(1));
    const rolePost = callAt(fake, 'POST', '/userRole');
    expect(rolePost.body).toEqual({ user: { id: 'pm-3' }, role: { id: 'role-cpm' } });
    expect(rolePost.headers['idempotency-key']).toMatch(UUID_RE);
    const customerPost = callAt(fake, 'POST', '/customerAssignment');
    expect(customerPost.body).toEqual({ user: { id: 'pm-3' }, customer: { id: 'customer-a' } });
    expect(customerPost.headers['idempotency-key']).toMatch(UUID_RE);
    expect(customerPost.headers['idempotency-key']).not.toBe(rolePost.headers['idempotency-key']);

    await waitFor(() => expect(screen.queryByTestId('user-editor-dialog')).not.toBeInTheDocument());
    // Reopen shows the saved access.
    await user.click(screen.getByTestId('reopen-user-editor'));
    await screen.findByTestId('user-editor-dialog');
    await screen.findByTestId('user-editor-roles-selected-role-cpm');
    await screen.findByTestId('user-editor-customers-selected-customer-a');
  });

  it('removes a role assignment and a direct customer assignment with DELETE commands', async () => {
    const user = userEvent.setup();
    const roleAssignment: UserRole = {
      id: 'ur-1',
      href: `${BASE}/userRole/ur-1`,
      '@type': 'UserRole',
      user: { id: 'pm-3' },
      role: { id: 'role-cpm' },
      assignedAt: '2026-12-03T10:00:00Z',
    };
    const customerAssignment: CustomerAssignment = {
      id: 'ca-1',
      href: `${BASE}/customerAssignment/ca-1`,
      '@type': 'CustomerAssignment',
      user: { id: 'pm-3' },
      customer: { id: 'customer-a' },
      assignedAt: '2026-12-03T10:00:00Z',
    };
    const otherAssignment: CustomerAssignment = {
      id: 'ca-other',
      href: `${BASE}/customerAssignment/ca-other`,
      '@type': 'CustomerAssignment',
      user: { id: 'pm-2' },
      customer: { id: 'customer-b' },
      assignedAt: '2026-12-03T10:00:00Z',
    };
    const state = identityState({
      userRoles: [roleAssignment],
      assignments: [customerAssignment, otherAssignment],
    });
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'DELETE /userRole/{id}': (req) => {
        state.userRoles = state.userRoles.filter((assignment) => assignment.id !== req.pathParam);
        return { data: undefined };
      },
      'DELETE /customerAssignment/{id}': (req) => {
        state.assignments = state.assignments.filter((assignment) => assignment.id !== req.pathParam);
        return { data: undefined };
      },
    });
    renderWithClients(<UserEditorHarness user={USER_PM3} />, fake);

    await screen.findByTestId('user-editor-dialog');
    await screen.findByTestId('user-editor-roles-selected-role-cpm');
    await screen.findByTestId('user-editor-customers-selected-customer-a');
    // Another user's assignment is never offered as this user's selection.
    expect(screen.queryByTestId('user-editor-customers-selected-customer-b')).not.toBeInTheDocument();

    await user.click(screen.getByTestId('user-editor-roles-remove-role-cpm'));
    await user.click(screen.getByTestId('user-editor-customers-remove-customer-a'));
    await user.click(screen.getByTestId('user-editor-save'));

    await waitFor(() => expect(callsOf(fake, 'DELETE', '/userRole/{id}')).toHaveLength(1));
    await waitFor(() => expect(callsOf(fake, 'DELETE', '/customerAssignment/{id}')).toHaveLength(1));
    const roleDelete = callAt(fake, 'DELETE', '/userRole/{id}');
    expect(roleDelete.pathParam).toBe('ur-1');
    expect(roleDelete.headers['idempotency-key']).toMatch(UUID_RE);
    const customerDelete = callAt(fake, 'DELETE', '/customerAssignment/{id}');
    expect(customerDelete.pathParam).toBe('ca-1');
    expect(customerDelete.headers['idempotency-key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('user-editor-dialog')).not.toBeInTheDocument());
    expect(state.userRoles).toHaveLength(0);
    expect(state.assignments.map((assignment) => assignment.id)).toEqual(['ca-other']);
  });

  it('shows a 409 refusal inline with reason and correlation id, keeps the selection and reloads the lists', async () => {
    const user = userEvent.setup();
    const state = identityState({ userRoles: [], assignments: [] });
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /customerAssignment': () => ({ error: apiError(409, 'Conflict', 'Conflict', 'corr-2') }),
    });
    renderWithClients(<UserEditorHarness user={USER_PM3} />, fake);

    await screen.findByTestId('user-editor-dialog');
    const customers = screen.getByTestId('user-editor-customers');
    await within(customers).findByTestId('user-editor-customers-option-customer-a');
    await user.click(within(customers).getByTestId('user-editor-customers-option-customer-a'));
    await user.click(screen.getByTestId('user-editor-save'));

    const alert = await screen.findByTestId('users-and-groups-save-error');
    expect(alert).toHaveAttribute('role', 'alert');
    expect(alert).toHaveTextContent('Conflict');
    expect(alert).toHaveTextContent('corr-2');
    expect(screen.getByTestId('user-editor-dialog')).toBeInTheDocument();
    expect(state.assignments).toHaveLength(0);
    await waitFor(() => expect(callsOf(fake, 'GET', '/customerAssignment').length).toBeGreaterThanOrEqual(2));
    expect(within(customers).getByTestId('user-editor-customers-selected-customer-a')).toBeInTheDocument();
  });

  it('keeps the selection on 503 and retries the role assignment with the same Idempotency-Key', async () => {
    const user = userEvent.setup();
    const state = identityState({ userRoles: [], assignments: [] });
    let attempts = 0;
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userRole': (req) => {
        attempts += 1;
        if (attempts === 1) {
          return { error: apiError(503, 'PolicyServiceUnavailable', 'PolicyServiceUnavailable', 'corr-9') };
        }
        const body = req.body as { user: { id: string }; role: { id: string } };
        const created: UserRole = {
          id: 'ur-1',
          href: `${BASE}/userRole/ur-1`,
          '@type': 'UserRole',
          user: body.user,
          role: body.role,
        };
        state.userRoles = [...state.userRoles, created];
        return { data: created };
      },
    });
    renderWithClients(<UserEditorHarness user={USER_PM3} />, fake);

    await screen.findByTestId('user-editor-dialog');
    const roles = screen.getByTestId('user-editor-roles');
    await within(roles).findByTestId('user-editor-roles-option-role-cpm');
    await user.click(within(roles).getByTestId('user-editor-roles-option-role-cpm'));
    await user.click(screen.getByTestId('user-editor-save'));

    const errorState = await screen.findByTestId('error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(screen.getByTestId('user-editor-roles-selected-role-cpm')).toBeInTheDocument();

    const first = callAt(fake, 'POST', '/userRole');
    await user.click(screen.getByTestId('error-retry'));
    await waitFor(() => expect(callsOf(fake, 'POST', '/userRole')).toHaveLength(2));
    const second = callAt(fake, 'POST', '/userRole', 1);
    expect(second.headers['idempotency-key']).toBe(first.headers['idempotency-key']);
    expect(second.body).toEqual(first.body);
    await waitFor(() => expect(screen.queryByTestId('user-editor-dialog')).not.toBeInTheDocument());
  });

  it('renders AccessRefused with reason and correlation id on a 403 save', async () => {
    const user = userEvent.setup();
    const state = identityState({ userRoles: [], assignments: [] });
    const onAccessRefused = vi.fn();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userRole': () => ({ error: apiError(403, 'Forbidden', 'Forbidden', 'corr-5') }),
    });
    renderWithClients(<UserEditorHarness user={USER_PM3} onAccessRefused={onAccessRefused} />, fake);

    await screen.findByTestId('user-editor-dialog');
    const roles = screen.getByTestId('user-editor-roles');
    await within(roles).findByTestId('user-editor-roles-option-role-cpm');
    await user.click(within(roles).getByTestId('user-editor-roles-option-role-cpm'));
    await user.click(screen.getByTestId('user-editor-save'));

    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveTextContent('Forbidden');
    expect(refused).toHaveTextContent('corr-5');
    expect(onAccessRefused).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('user-editor-save')).not.toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* GroupMembersDialog                                                         */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_editors__group_members', () => {
  it('adds a member from the server-mode picker and removes a member with DELETE commands', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userGroupMember': (req) => {
        const body = req.body as { group: { id: string }; user: { id: string } };
        const created = {
          id: 'm-2',
          href: `${BASE}/userGroupMember/m-2`,
          '@type': 'UserGroupMember',
          group: body.group,
          user: body.user,
          addedAt: '2026-12-20T10:00:00Z',
        };
        state.groups = state.groups.map((group) =>
          group.id === body.group.id
            ? { ...group, members: [...group.members, memberRef('m-2', body.user.id)] }
            : group,
        );
        return { data: created };
      },
      'DELETE /userGroupMember/{id}': (req) => {
        state.groups = state.groups.map((group) => ({
          ...group,
          members: group.members.filter((member) => member.id !== req.pathParam),
        }));
        return { data: undefined };
      },
    });
    renderWithClients(<GroupMembersHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-members-dialog');
    await screen.findByTestId('group-members-row-m-1');
    expect(screen.getByTestId('group-members-row-m-1')).toHaveTextContent('pm-2');

    // Server-mode search uses GET /user?search=; the typed text is never a selection.
    const picker = screen.getByTestId('group-members-picker');
    await user.type(within(picker).getByTestId('group-members-picker-search'), 'pm-3@');
    await waitFor(() =>
      expect(callsOf(fake, 'GET', '/user').some((call) => call.query?.search === 'pm-3@')).toBe(true),
    );
    await within(picker).findByTestId('group-members-picker-option-pm-3');
    expect(within(picker).getByTestId('group-members-picker-option-pm-3')).toHaveTextContent(
      'pm-3@example.internal',
    );
    await user.click(within(picker).getByTestId('group-members-picker-option-pm-3'));
    expect(within(picker).getByTestId('group-members-picker-selected-pm-3')).toBeInTheDocument();

    await user.click(screen.getByTestId('group-members-save'));
    await waitFor(() => expect(callsOf(fake, 'POST', '/userGroupMember')).toHaveLength(1));
    const post = callAt(fake, 'POST', '/userGroupMember');
    expect(post.body).toEqual({ group: { id: 'g-1' }, user: { id: 'pm-3' } });
    expect(post.headers['idempotency-key']).toMatch(UUID_RE);

    await screen.findByTestId('group-members-row-m-2');
    expect(screen.getByTestId('group-members-row-m-2')).toHaveTextContent('pm-3@example.internal');
    expect(screen.queryByTestId('group-members-picker-selected-pm-3')).not.toBeInTheDocument();

    await user.click(screen.getByTestId('group-members-remove-m-1'));
    await waitFor(() => expect(callsOf(fake, 'DELETE', '/userGroupMember/{id}')).toHaveLength(1));
    const del = callAt(fake, 'DELETE', '/userGroupMember/{id}');
    expect(del.pathParam).toBe('m-1');
    expect(del.headers['idempotency-key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('group-members-row-m-1')).not.toBeInTheDocument());
    expect(screen.getByTestId('group-members-row-m-2')).toBeInTheDocument();
  });

  it('offers only selectable active non-members and shows the empty state for a no-match search', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake(baseEndpoints(state));
    renderWithClients(<GroupMembersHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-members-dialog');
    await screen.findByTestId('group-members-row-m-1');
    const picker = screen.getByTestId('group-members-picker');
    expect(within(picker).getByTestId('group-members-picker-empty')).toBeInTheDocument();

    await user.type(within(picker).getByTestId('group-members-picker-search'), 'pm-');
    await within(picker).findByTestId('group-members-picker-option-pm-1');
    expect(within(picker).getByTestId('group-members-picker-option-pm-1')).toBeInTheDocument();
    expect(within(picker).getByTestId('group-members-picker-option-pm-3')).toBeInTheDocument();
    // already a member
    expect(within(picker).queryByTestId('group-members-picker-option-pm-2')).not.toBeInTheDocument();
    // disabled user is not selectable
    expect(within(picker).queryByTestId('group-members-picker-option-pm-4')).not.toBeInTheDocument();

    await user.clear(within(picker).getByTestId('group-members-picker-search'));
    await user.type(within(picker).getByTestId('group-members-picker-search'), 'nobody@');
    await waitFor(() =>
      expect(callsOf(fake, 'GET', '/user').some((call) => call.query?.search === 'nobody@')).toBe(true),
    );
    await waitFor(() => expect(within(picker).getByTestId('group-members-picker-empty')).toBeInTheDocument());
    expect(within(picker).queryByRole('option')).not.toBeInTheDocument();
  });

  it('renders AccessRefused with reason and correlation id on a refused add and refreshes the list', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const onAccessRefused = vi.fn();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userGroupMember': () => ({ error: apiError(403, 'Forbidden', 'Forbidden', 'corr-5') }),
    });
    renderWithClients(<GroupMembersHarness group={groupG1()} onAccessRefused={onAccessRefused} />, fake);

    await screen.findByTestId('group-members-dialog');
    await screen.findByTestId('group-members-row-m-1');
    const picker = screen.getByTestId('group-members-picker');
    await user.type(within(picker).getByTestId('group-members-picker-search'), 'pm-3@');
    await within(picker).findByTestId('group-members-picker-option-pm-3');
    await user.click(within(picker).getByTestId('group-members-picker-option-pm-3'));
    await user.click(screen.getByTestId('group-members-save'));

    const refused = await screen.findByTestId('access-refused');
    expect(refused).toHaveAttribute('role', 'alert');
    expect(refused).toHaveTextContent('Forbidden');
    expect(refused).toHaveTextContent('corr-5');
    expect(onAccessRefused).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(callsOf(fake, 'GET', '/userGroup').length).toBeGreaterThanOrEqual(2));
    expect(state.groups[0]?.members.map((member) => member.id)).toEqual(['m-1']);
    expect(screen.queryByTestId('group-members-row-m-2')).not.toBeInTheDocument();
  });

  it('shows a 409 duplicate-member refusal inline and reloads the list', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userGroupMember': () => ({ error: apiError(409, 'Conflict', 'Conflict', 'corr-2') }),
    });
    renderWithClients(<GroupMembersHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-members-dialog');
    await screen.findByTestId('group-members-row-m-1');
    const picker = screen.getByTestId('group-members-picker');
    await user.type(within(picker).getByTestId('group-members-picker-search'), 'pm-3@');
    await within(picker).findByTestId('group-members-picker-option-pm-3');
    await user.click(within(picker).getByTestId('group-members-picker-option-pm-3'));
    await user.click(screen.getByTestId('group-members-save'));

    const alert = await screen.findByTestId('users-and-groups-save-error');
    expect(alert).toHaveAttribute('role', 'alert');
    expect(alert).toHaveTextContent('Conflict');
    expect(alert).toHaveTextContent('corr-2');
    // The dialog keeps the member list and reloads it (invalidation refetch).
    expect(screen.getByTestId('group-members-row-m-1')).toBeInTheDocument();
    await waitFor(() => expect(callsOf(fake, 'GET', '/userGroup').length).toBeGreaterThanOrEqual(2));
    expect(state.groups[0]?.members.map((member) => member.id)).toEqual(['m-1']);
  });

  it('keeps the picked member on 503 and retries the add with the same Idempotency-Key', async () => {
    const user = userEvent.setup();
    const state = identityState();
    let attempts = 0;
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userGroupMember': (req) => {
        attempts += 1;
        if (attempts === 1) {
          return { error: apiError(503, 'PolicyServiceUnavailable', 'PolicyServiceUnavailable', 'corr-9') };
        }
        const body = req.body as { group: { id: string }; user: { id: string } };
        const created = {
          id: 'm-2',
          href: `${BASE}/userGroupMember/m-2`,
          '@type': 'UserGroupMember',
          group: body.group,
          user: body.user,
          addedAt: '2026-12-20T10:00:00Z',
        };
        state.groups = state.groups.map((group) =>
          group.id === body.group.id
            ? { ...group, members: [...group.members, memberRef('m-2', body.user.id)] }
            : group,
        );
        return { data: created };
      },
    });
    renderWithClients(<GroupMembersHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-members-dialog');
    await screen.findByTestId('group-members-row-m-1');
    const picker = screen.getByTestId('group-members-picker');
    await user.type(within(picker).getByTestId('group-members-picker-search'), 'pm-3@');
    await within(picker).findByTestId('group-members-picker-option-pm-3');
    await user.click(within(picker).getByTestId('group-members-picker-option-pm-3'));
    await user.click(screen.getByTestId('group-members-save'));

    const errorState = await screen.findByTestId('error-state');
    expect(within(errorState).getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(screen.getByTestId('group-members-picker-selected-pm-3')).toBeInTheDocument();

    const first = callAt(fake, 'POST', '/userGroupMember');
    await user.click(screen.getByTestId('error-retry'));
    await waitFor(() => expect(callsOf(fake, 'POST', '/userGroupMember')).toHaveLength(2));
    const second = callAt(fake, 'POST', '/userGroupMember', 1);
    expect(second.headers['idempotency-key']).toBe(first.headers['idempotency-key']);
    expect(second.body).toEqual(first.body);
    await screen.findByTestId('group-members-row-m-2');
    expect(screen.queryByTestId('error-state')).not.toBeInTheDocument();
  });
});

/* -------------------------------------------------------------------------- */
/* No typed identifiers and keyboard/accessibility                            */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_editors__no_typed_identifiers', () => {
  it('has no text field on any dialog that accepts a user, customer, role or group identifier', async () => {
    const state = identityState();

    const groupFake = createIdentityFake(baseEndpoints(state));
    const groupRender = renderWithClients(<GroupEditorHarness group={groupG1()} />, groupFake);
    await screen.findByTestId('group-editor-dialog');
    await screen.findByTestId('group-editor-administrators-option-pm-1');
    const groupInputs = Array.from(
      screen.getByTestId('group-editor-dialog').querySelectorAll('input'),
    );
    const nonSearchGroup = groupInputs.filter((input) => input.getAttribute('type') !== 'search');
    // The only free-text field is the group name, never an identifier.
    expect(nonSearchGroup.map((input) => input.getAttribute('data-testid'))).toEqual([
      'group-editor-name',
    ]);
    expect(groupInputs).toHaveLength(4);
    groupRender.unmount();

    const userFake = createIdentityFake(baseEndpoints(state));
    const userRender = renderWithClients(<UserEditorHarness user={USER_PM3} />, userFake);
    await screen.findByTestId('user-editor-dialog');
    await screen.findByTestId('user-editor-roles-option-role-cpm');
    const userInputs = Array.from(
      screen.getByTestId('user-editor-dialog').querySelectorAll('input'),
    );
    expect(userInputs).toHaveLength(2);
    expect(userInputs.every((input) => input.getAttribute('type') === 'search')).toBe(true);
    userRender.unmount();

    const memberFake = createIdentityFake(baseEndpoints(state));
    const memberRender = renderWithClients(<GroupMembersHarness group={groupG1()} />, memberFake);
    await screen.findByTestId('group-members-dialog');
    await screen.findByTestId('group-members-row-m-1');
    const memberInputs = Array.from(
      screen.getByTestId('group-members-dialog').querySelectorAll('input'),
    );
    expect(memberInputs).toHaveLength(1);
    expect(memberInputs[0]?.getAttribute('type')).toBe('search');
    memberRender.unmount();
  });
});

describe('studio__users_and_groups_editors__accessibility', () => {
  it('is axe-clean for every open editor dialog', async () => {
    const state = identityState();

    const groupFake = createIdentityFake(baseEndpoints(state));
    const groupRender = renderWithClients(<GroupEditorHarness group={groupG1()} />, groupFake);
    await screen.findByTestId('group-editor-dialog');
    await screen.findByTestId('group-editor-administrators-option-pm-1');
    await expectAxeClean();
    groupRender.unmount();

    const userFake = createIdentityFake(baseEndpoints(state));
    const userRender = renderWithClients(<UserEditorHarness user={USER_PM3} />, userFake);
    await screen.findByTestId('user-editor-dialog');
    await screen.findByTestId('user-editor-roles-option-role-cpm');
    await expectAxeClean();
    userRender.unmount();

    const memberFake = createIdentityFake(baseEndpoints(state));
    const memberRender = renderWithClients(<GroupMembersHarness group={groupG1()} />, memberFake);
    await screen.findByTestId('group-members-dialog');
    await screen.findByTestId('group-members-row-m-1');
    await expectAxeClean();
    memberRender.unmount();
  });

  it('is axe-clean with a refused save alert open', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'PATCH /userGroup/{id}': () => ({ error: apiError(409, 'Conflict', 'Conflict', 'corr-2') }),
    });
    renderWithClients(<GroupEditorHarness group={groupG1()} />, fake);

    await screen.findByTestId('group-editor-dialog');
    const nameInput = screen.getByTestId('group-editor-name');
    await user.clear(nameInput);
    await user.type(nameInput, 'Field Services');
    await user.click(screen.getByTestId('group-editor-save'));
    await screen.findByTestId('users-and-groups-save-error');

    await expectAxeClean();
  });
});
