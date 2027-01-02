/**
 * Task 6.5 — Studio Users and groups screen (`/admin/users-and-groups`): the
 * route and nav entry, the authority-probe gate, the admin and group-admin
 * views and the refusal/error states (design › UI › Route and navigation,
 * Components/files, States; studio spec "Users and groups screen configures
 * groups, memberships and user access", "Users and groups screen uses
 * searchable pickers with no typed identifiers", "Users and groups screen
 * gates access by platform admin and group administration", "Group admin view
 * is limited to members of administered groups"; threat-model I-3, I-7, I-8,
 * I-9, T-8, E-3, E-5).
 *
 * Verifies:
 * - the probe is the first and only request while loading and for a caller
 *   with neither authority: skeleton `users-and-groups-probe-loading`, zero
 *   `/userGroup`, `/user`, `/role`, `/userRole`, `/customerAssignment` or
 *   `/demoCustomer` requests, and `users-and-groups-access-refused` naming the
 *   required authority with no data rendered;
 * - a probe error renders `ErrorState` with its correlation id and a Retry
 *   that re-issues only the probe; a probe 403 renders `AccessRefused` with
 *   the TMF reason and correlation id;
 * - the admin view loads `/userGroup` (limit 200), `/user` (limit 200),
 *   `/role`, `/userRole`, `/customerAssignment` and `/demoCustomer` and shows
 *   every group and user with roles, direct customers and group memberships;
 *   create, rename and delete a group and edit a user's roles/direct customers
 *   with searchable pickers (empty state offers "New group");
 * - a user who is both platform admin and group admin gets the admin view;
 * - the group-admin view (`groupAdmin` and not `platformAdmin`) loads only
 *   `/userGroup`, lists only the administered groups, renders admins and
 *   covered customers as read-only text, offers only "Manage members", adds
 *   and removes a member, and has no Users section, role/direct-customer
 *   values, fields or controls and issues no `/role`, `/userRole`,
 *   `/customerAssignment` or `/demoCustomer` request;
 * - a 403 on a later read or a member save renders `AccessRefused` with the
 *   TMF reason and correlation id, clears the group/user data and refreshes
 *   the probe;
 * - the addressed group URL (`?group=g-2`) for a group admin renders access
 *   refused with no data; the addressed administered group is shown;
 * - a reload re-probes: a newly appointed group admin sees their group and a
 *   removed one sees access refused;
 * - the route is not wrapped in `RoleGate` and the "Users and groups" nav link
 *   is visible to every signed-in user and navigates to the screen;
 * - axe (WCAG 2.2 AA tags) is clean for both views.
 */
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axe from 'axe-core';
import { describe, expect, it } from 'vitest';
import type { GalaxyStudioClients } from '@/lib/api/clients';
import { ApiError, parseTmfError } from '@/lib/api/errors';
import {
  type CustomerAssignment,
  type DemoCustomer,
  type Role,
  type User,
  type UserGroup,
  type UserGroupAuthority,
  type UserGroupCreate,
  type UserGroupUpdate,
  type UserRole,
} from '@/features/users-and-groups/usersAndGroupsQueries';
import { renderStudioRoute, type StudioUser } from './studioRender';
import type { FakeCall, FakeClients } from './helpers';

const BASE = '/tmf-api/identityAccessManagement/v1';
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const NO_ADMIN_CLAIM_USER: StudioUser = {
  sub: 'u-1',
  groups: ['catalogManager'],
  email: 'catalog@galaxy.test',
};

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
    GET: async (path: string, request?: GeneratedRequest) => invoke('GET', path, request),
    POST: async (path: string, request?: GeneratedRequest) => invoke('POST', path, request),
    PATCH: async (path: string, request?: GeneratedRequest) => invoke('PATCH', path, request),
    DELETE: async (path: string, request?: GeneratedRequest) => invoke('DELETE', path, request),
  };

  return { client: client as unknown as GalaxyStudioClients['identityAccess'], calls };
}

const catalogClientStub = {
  GET: async () => ({ data: [] }),
  POST: async () => ({ data: {} }),
  PATCH: async () => ({ data: {} }),
  DELETE: async () => ({ data: undefined }),
};

function studioClients(fake: IdentityFake): GalaxyStudioClients {
  return {
    productCatalog: catalogClientStub as unknown as GalaxyStudioClients['productCatalog'],
    serviceCatalog: catalogClientStub as unknown as GalaxyStudioClients['serviceCatalog'],
    orchestration: catalogClientStub as unknown as GalaxyStudioClients['orchestration'],
    identityAccess: fake.client,
    modelRegistry: {} as unknown as GalaxyStudioClients['modelRegistry'],
  };
}

async function renderUsersAndGroups(
  fake: IdentityFake,
  options: { path?: string; user?: StudioUser } = {},
) {
  const clients: FakeClients = { clients: studioClients(fake), calls: [] as FakeCall[] };
  return renderStudioRoute(options.path ?? '/admin/users-and-groups', {
    user: options.user ?? NO_ADMIN_CLAIM_USER,
    clients,
    endpoint: null,
  });
}

function callsOf(fake: IdentityFake, method: FakeMethod, path: string): RecordedCall[] {
  return fake.calls.filter((call) => call.method === method && call.path === path);
}

function callAt(fake: IdentityFake, method: FakeMethod, path: string, index = 0): RecordedCall {
  const call = callsOf(fake, method, path)[index];
  if (!call) throw new Error(`No ${method} ${path} call recorded at index ${index}`);
  return call;
}

const FORBIDDEN_DATA_PATHS = ['/userGroup', '/user', '/role', '/userRole', '/customerAssignment', '/demoCustomer'];

function expectNoDataRequests(fake: IdentityFake): void {
  for (const path of FORBIDDEN_DATA_PATHS) {
    expect(callsOf(fake, 'GET', path), `unexpected GET ${path}`).toHaveLength(0);
  }
}

/* -------------------------------------------------------------------------- */
/* Fixtures (design › Test design hooks › Seed data)                          */
/* -------------------------------------------------------------------------- */

const AUTHORITY_ADMIN: UserGroupAuthority = {
  id: 'authority',
  href: `${BASE}/userGroupAuthority`,
  '@type': 'UserGroupAuthority',
  platformAdmin: true,
  groupAdmin: false,
};
const AUTHORITY_ADMIN_AND_GROUP: UserGroupAuthority = {
  ...AUTHORITY_ADMIN,
  platformAdmin: true,
  groupAdmin: true,
};
const AUTHORITY_GROUP: UserGroupAuthority = {
  ...AUTHORITY_ADMIN,
  platformAdmin: false,
  groupAdmin: true,
};
const AUTHORITY_NONE: UserGroupAuthority = {
  ...AUTHORITY_ADMIN,
  platformAdmin: false,
  groupAdmin: false,
};

const USER_GALAXY_PM: User = {
  id: 'galaxy-pm',
  href: `${BASE}/user/galaxy-pm`,
  '@type': 'User',
  email: 'galaxy-pm@example.internal',
  status: 'active',
};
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
    addedAt: '2026-12-02T10:00:00Z',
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

function groupG2(overrides: Partial<UserGroup> = {}): UserGroup {
  return {
    id: 'g-2',
    href: `${BASE}/userGroup/g-2`,
    '@type': 'UserGroup',
    name: 'Field Services',
    administrators: [{ id: 'pm-3' }],
    members: [],
    coveredCustomers: [{ id: 'customer-a' }],
    createdAt: '2026-12-01T11:00:00Z',
    updatedAt: '2026-12-01T11:00:00Z',
    ...overrides,
  };
}

const USER_ROLE_PM3_CPM: UserRole = {
  id: 'ur-1',
  href: `${BASE}/userRole/ur-1`,
  '@type': 'UserRole',
  user: { id: 'pm-3' },
  role: { id: 'role-cpm' },
  assignedAt: '2026-12-03T10:00:00Z',
};
const ASSIGNMENT_PM3_A: CustomerAssignment = {
  id: 'ca-1',
  href: `${BASE}/customerAssignment/ca-1`,
  '@type': 'CustomerAssignment',
  user: { id: 'pm-3' },
  customer: { id: 'customer-a' },
  assignedAt: '2026-12-03T10:00:00Z',
};

interface IdentityState {
  authority: UserGroupAuthority;
  groups: UserGroup[];
  users: User[];
  roles: Role[];
  userRoles: UserRole[];
  assignments: CustomerAssignment[];
  customers: DemoCustomer[];
}

function identityState(overrides: Partial<IdentityState> = {}): IdentityState {
  return {
    authority: AUTHORITY_ADMIN,
    groups: [groupG1(), groupG2()],
    users: [USER_GALAXY_PM, USER_PM1, USER_PM2, USER_PM3],
    roles: [ROLE_CPM, ROLE_PGM, ROLE_OPS, ROLE_RO],
    userRoles: [USER_ROLE_PM3_CPM],
    assignments: [ASSIGNMENT_PM3_A],
    customers: [CUSTOMER_A, CUSTOMER_B],
    ...overrides,
  };
}

function baseEndpoints(state: IdentityState): Record<string, Endpoint> {
  return {
    // Return fresh array copies so React Query sees changed content on refetch.
    'GET /userGroupAuthority': () => ({ data: state.authority }),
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

async function expectAxeClean(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

/* -------------------------------------------------------------------------- */
/* Authority probe gate                                                       */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_screen__probe_gate', () => {
  it('shows the probe loading skeleton and requests only the authority probe', async () => {
    const fake = createIdentityFake({
      'GET /userGroupAuthority': () => new Promise<EndpointResult>(() => undefined),
    });
    const rendered = await renderUsersAndGroups(fake);

    expect(await screen.findByTestId('users-and-groups-probe-loading')).toBeInTheDocument();
    expect(fake.calls).toHaveLength(1);
    expect(fake.calls[0]?.method).toBe('GET');
    expect(fake.calls[0]?.path).toBe('/userGroupAuthority');
    expectNoDataRequests(fake);
    expect(screen.queryByTestId('users-and-groups-groups')).not.toBeInTheDocument();
    expect(screen.queryByTestId('users-and-groups-users')).not.toBeInTheDocument();
    rendered.unmount();
  });

  it('renders a probe error with its correlation id and retries only the probe', async () => {
    const user = userEvent.setup();
    let attempts = 0;
    const fake = createIdentityFake({
      'GET /userGroupAuthority': () => {
        attempts += 1;
        if (attempts === 1) {
          return {
            error: apiError(503, 'PolicyServiceUnavailable', 'PolicyServiceUnavailable', 'corr-9'),
          };
        }
        return { data: AUTHORITY_NONE };
      },
    });
    const rendered = await renderUsersAndGroups(fake);

    expect(await screen.findByTestId('error-state')).toBeInTheDocument();
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('corr-9');
    expect(callsOf(fake, 'GET', '/userGroupAuthority')).toHaveLength(1);
    expectNoDataRequests(fake);

    await user.click(screen.getByTestId('error-retry'));
    expect(await screen.findByTestId('users-and-groups-access-refused')).toBeInTheDocument();
    expect(callsOf(fake, 'GET', '/userGroupAuthority')).toHaveLength(2);
    expect(fake.calls.every((call) => call.path === '/userGroupAuthority')).toBe(true);
    rendered.unmount();
  });

  it('renders AccessRefused with reason and correlation id when the probe is denied', async () => {
    const fake = createIdentityFake({
      'GET /userGroupAuthority': () => ({
        error: apiError(403, 'Forbidden', 'Forbidden', 'corr-probe'),
      }),
    });
    const rendered = await renderUsersAndGroups(fake);

    expect(await screen.findByTestId('users-and-groups-access-refused')).toBeInTheDocument();
    expect(screen.getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-probe');
    expect(fake.calls).toHaveLength(1);
    expectNoDataRequests(fake);
    rendered.unmount();
  });

  it('refuses a caller with neither authority without requesting group or user data', async () => {
    const fake = createIdentityFake({ 'GET /userGroupAuthority': () => ({ data: AUTHORITY_NONE }) });
    const rendered = await renderUsersAndGroups(fake);

    const refused = await screen.findByTestId('users-and-groups-access-refused');
    const message = within(refused).getByTestId('access-refused-message').textContent ?? '';
    expect(message).toMatch(/platform admin/i);
    expect(message).toMatch(/group administrator/i);
    expect(fake.calls).toHaveLength(1);
    expect(fake.calls[0]?.method).toBe('GET');
    expect(fake.calls[0]?.path).toBe('/userGroupAuthority');
    expectNoDataRequests(fake);
    expect(screen.queryByTestId('users-and-groups-groups')).not.toBeInTheDocument();
    expect(screen.queryByTestId('users-and-groups-users')).not.toBeInTheDocument();
    expect(screen.queryByTestId('user-group-row-g-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('user-row-pm-1')).not.toBeInTheDocument();
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Admin view                                                                 */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_screen__admin_view', () => {
  it('loads every list and shows every group and user with roles, direct customers and memberships', async () => {
    const fake = createIdentityFake(baseEndpoints(identityState()));
    const rendered = await renderUsersAndGroups(fake);

    expect(await screen.findByTestId('user-group-row-g-1')).toBeInTheDocument();
    expect(screen.getByTestId('user-group-row-g-2')).toBeInTheDocument();
    expect(screen.getByTestId('user-row-galaxy-pm')).toBeInTheDocument();
    expect(screen.getByTestId('user-row-pm-1')).toBeInTheDocument();
    expect(screen.getByTestId('user-row-pm-2')).toBeInTheDocument();
    expect(screen.getByTestId('user-row-pm-3')).toBeInTheDocument();

    // The admin view read each resource once at the screen limit (200).
    expect(fake.calls).toHaveLength(7);
    expect(callAt(fake, 'GET', '/userGroupAuthority').method).toBe('GET');
    for (const path of FORBIDDEN_DATA_PATHS) {
      const call = callAt(fake, 'GET', path);
      expect(call.query?.limit).toBe(200);
    }

    expect(screen.getByTestId('user-group-name-g-1')).toHaveTextContent('Connectivity PMs');
    expect(screen.getByTestId('user-group-administrators-g-1')).toHaveTextContent(/pm-1/);
    expect(screen.getByTestId('user-group-members-g-1')).toHaveTextContent(/pm-2/);
    expect(screen.getByTestId('user-group-covered-customers-g-1')).toHaveTextContent('Customer B');
    expect(screen.getByTestId('user-group-name-g-2')).toHaveTextContent('Field Services');

    expect(screen.getByTestId('user-email-galaxy-pm')).toHaveTextContent('galaxy-pm@example.internal');
    expect(screen.getByTestId('user-roles-pm-3')).toHaveTextContent('customerProjectManager');
    expect(screen.getByTestId('user-direct-customers-pm-3')).toHaveTextContent('Customer A');
    expect(screen.getByTestId('user-group-memberships-pm-2')).toHaveTextContent('Connectivity PMs');
    expect(screen.getByTestId('user-roles-pm-1')).toHaveTextContent('—');
    expect(screen.getByTestId('user-direct-customers-pm-1')).toHaveTextContent('—');
    expect(screen.getByTestId('user-group-memberships-pm-1')).toHaveTextContent('—');

    // Every admin control is present.
    expect(screen.getByTestId('users-and-groups-new-group')).toBeInTheDocument();
    expect(screen.getByTestId('user-group-edit-g-1')).toBeInTheDocument();
    expect(screen.getByTestId('user-group-delete-g-1')).toBeInTheDocument();
    expect(screen.getByTestId('user-edit-pm-3')).toBeInTheDocument();
    expect(screen.getByTestId('users-and-groups-users')).toBeInTheDocument();

    // No typed-identifier input on the screen itself (pickers live in dialogs).
    expect(screen.queryAllByRole('textbox')).toHaveLength(0);
    expect(screen.queryAllByRole('combobox')).toHaveLength(0);
    rendered.unmount();
  });

  it('gives a user who is both platform admin and group admin the admin view', async () => {
    const state = identityState({ authority: AUTHORITY_ADMIN_AND_GROUP });
    const fake = createIdentityFake(baseEndpoints(state));
    const rendered = await renderUsersAndGroups(fake);

    expect(await screen.findByTestId('user-group-row-g-1')).toBeInTheDocument();
    expect(screen.getByTestId('users-and-groups-users')).toBeInTheDocument();
    expect(screen.getByTestId('users-and-groups-new-group')).toBeInTheDocument();
    expect(screen.getByTestId('user-group-edit-g-1')).toBeInTheDocument();
    expect(screen.getByTestId('user-edit-pm-3')).toBeInTheDocument();
    expect(screen.getByTestId('user-roles-pm-3')).toHaveTextContent('customerProjectManager');
    expect(screen.getByTestId('user-direct-customers-pm-3')).toHaveTextContent('Customer A');
    expect(screen.getByTestId('user-email-galaxy-pm')).toHaveTextContent('galaxy-pm@example.internal');
    rendered.unmount();
  });

  it('shows the empty state offering New group when no group exists', async () => {
    const user = userEvent.setup();
    const state = identityState({ groups: [] });
    const fake = createIdentityFake(baseEndpoints(state));
    const rendered = await renderUsersAndGroups(fake);

    expect(await screen.findByTestId('users-and-groups-groups-empty')).toBeInTheDocument();
    const newGroupButtons = screen.getAllByRole('button', { name: 'New group' });
    expect(newGroupButtons).toHaveLength(1);
    expect(newGroupButtons[0]).toBe(screen.getByTestId('users-and-groups-new-group'));
    expect(screen.getByTestId('user-row-pm-1')).toBeInTheDocument();

    await user.click(newGroupButtons[0]!);
    expect(await screen.findByTestId('group-editor-dialog')).toBeInTheDocument();
    rendered.unmount();
  });

  it('creates a group from the screen selecting admin and covered customer from pickers and shows the saved group', async () => {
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
    const rendered = await renderUsersAndGroups(fake);

    await screen.findByTestId('users-and-groups-groups-empty');
    await user.click(screen.getByTestId('users-and-groups-new-group'));
    const dialog = await screen.findByTestId('group-editor-dialog');
    await within(dialog).findByTestId('group-editor-administrators-option-pm-1');
    await user.type(screen.getByTestId('group-editor-name'), 'Connectivity PMs');

    const admins = within(dialog).getByTestId('group-editor-administrators');
    await user.type(within(admins).getByTestId('group-editor-administrators-search'), 'pm-1@');
    await user.click(within(admins).getByTestId('group-editor-administrators-option-pm-1'));

    const customers = within(dialog).getByTestId('group-editor-customers');
    await within(customers).findByTestId('group-editor-customers-option-customer-b');
    await user.type(within(customers).getByTestId('group-editor-customers-search'), 'B');
    expect(within(customers).queryByTestId('group-editor-customers-option-customer-a')).not.toBeInTheDocument();
    await user.click(within(customers).getByTestId('group-editor-customers-option-customer-b'));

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
    expect(await screen.findByTestId('user-group-row-g-new')).toBeInTheDocument();
    expect(screen.getByTestId('user-group-name-g-new')).toHaveTextContent('Connectivity PMs');
    expect(screen.getByTestId('user-group-administrators-g-new')).toHaveTextContent(/pm-1/);
    expect(screen.getByTestId('user-group-covered-customers-g-new')).toHaveTextContent('Customer B');
    expect(callsOf(fake, 'GET', '/userGroup').length).toBeGreaterThanOrEqual(2);
    rendered.unmount();
  });

  it('renames a group from the edit dialog and reloads the list', async () => {
    const user = userEvent.setup();
    const state = identityState({ groups: [groupG1()] });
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
    const rendered = await renderUsersAndGroups(fake);

    await screen.findByTestId('user-group-row-g-1');
    await user.click(screen.getByTestId('user-group-edit-g-1'));
    await screen.findByTestId('group-editor-dialog');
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
    await waitFor(() =>
      expect(screen.getByTestId('user-group-name-g-1')).toHaveTextContent('Core Connectivity PMs'),
    );
    rendered.unmount();
  });

  it('deletes a group after confirming and the group leaves the list', async () => {
    const user = userEvent.setup();
    const state = identityState();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'DELETE /userGroup/{id}': (req) => {
        state.groups = state.groups.filter((group) => group.id !== req.pathParam);
        return { data: undefined };
      },
    });
    const rendered = await renderUsersAndGroups(fake);

    await screen.findByTestId('user-group-row-g-1');
    expect(screen.getByTestId('user-group-row-g-2')).toBeInTheDocument();
    await user.click(screen.getByTestId('user-group-delete-g-1'));
    const confirmDialog = await screen.findByTestId('user-group-delete-dialog-g-1');
    expect(confirmDialog).toHaveTextContent(/delete/i);
    await user.click(screen.getByTestId('user-group-delete-confirm-g-1'));

    await waitFor(() => expect(callsOf(fake, 'DELETE', '/userGroup/{id}')).toHaveLength(1));
    const del = callAt(fake, 'DELETE', '/userGroup/{id}');
    expect(del.pathParam).toBe('g-1');
    expect(del.headers['idempotency-key']).toMatch(UUID_RE);
    await waitFor(() => expect(screen.queryByTestId('user-group-row-g-1')).not.toBeInTheDocument());
    expect(screen.getByTestId('user-group-row-g-2')).toBeInTheDocument();
    rendered.unmount();
  });

  it('edits a user\'s roles and direct customers from pickers and shows the saved state', async () => {
    const user = userEvent.setup();
    const state = identityState({ userRoles: [], assignments: [] });
    let roleSeq = 0;
    let assignmentSeq = 0;
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userRole': (req) => {
        const body = req.body as { user: { id: string }; role: { id: string } };
        roleSeq += 1;
        const created: UserRole = {
          id: `ur-${roleSeq}`,
          href: `${BASE}/userRole/ur-${roleSeq}`,
          '@type': 'UserRole',
          user: { id: body.user.id },
          role: { id: body.role.id },
        };
        state.userRoles = [...state.userRoles, created];
        return { data: created };
      },
      'POST /customerAssignment': (req) => {
        const body = req.body as { user: { id: string }; customer: { id: string } };
        assignmentSeq += 1;
        const created: CustomerAssignment = {
          id: `ca-${assignmentSeq}`,
          href: `${BASE}/customerAssignment/ca-${assignmentSeq}`,
          '@type': 'CustomerAssignment',
          user: { id: body.user.id },
          customer: { id: body.customer.id },
        };
        state.assignments = [...state.assignments, created];
        return { data: created };
      },
    });
    const rendered = await renderUsersAndGroups(fake);

    await screen.findByTestId('user-row-pm-3');
    expect(screen.getByTestId('user-roles-pm-3')).toHaveTextContent('—');
    expect(screen.getByTestId('user-direct-customers-pm-3')).toHaveTextContent('—');

    await user.click(screen.getByTestId('user-edit-pm-3'));
    const dialog = await screen.findByTestId('user-editor-dialog');
    const roles = within(dialog).getByTestId('user-editor-roles');
    await within(roles).findByTestId('user-editor-roles-option-role-cpm');
    await user.click(within(roles).getByTestId('user-editor-roles-option-role-cpm'));
    const customers = within(dialog).getByTestId('user-editor-customers');
    await within(customers).findByTestId('user-editor-customers-option-customer-a');
    await user.click(within(customers).getByTestId('user-editor-customers-option-customer-a'));
    await user.click(screen.getByTestId('user-editor-save'));

    await waitFor(() => expect(callsOf(fake, 'POST', '/userRole')).toHaveLength(1));
    await waitFor(() => expect(callsOf(fake, 'POST', '/customerAssignment')).toHaveLength(1));
    expect(callAt(fake, 'POST', '/userRole').body).toEqual({
      user: { id: 'pm-3' },
      role: { id: 'role-cpm' },
    });
    expect(callAt(fake, 'POST', '/userRole').headers['idempotency-key']).toMatch(UUID_RE);
    expect(callAt(fake, 'POST', '/customerAssignment').body).toEqual({
      user: { id: 'pm-3' },
      customer: { id: 'customer-a' },
    });
    expect(callAt(fake, 'POST', '/customerAssignment').headers['idempotency-key']).toMatch(UUID_RE);

    await waitFor(() => expect(screen.queryByTestId('user-editor-dialog')).not.toBeInTheDocument());
    await waitFor(() =>
      expect(screen.getByTestId('user-roles-pm-3')).toHaveTextContent('customerProjectManager'),
    );
    await waitFor(() => expect(screen.getByTestId('user-direct-customers-pm-3')).toHaveTextContent('Customer A'));
    rendered.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Group-admin view                                                           */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_screen__group_admin_view', () => {
  it('lists only administered groups, issues only the /userGroup read and offers only Manage members', async () => {
    const state = identityState({ authority: AUTHORITY_GROUP, groups: [groupG1()] });
    const fake = createIdentityFake(baseEndpoints(state));
    const rendered = await renderUsersAndGroups(fake);

    expect(await screen.findByTestId('user-group-row-g-1')).toBeInTheDocument();
    expect(screen.getByTestId('user-group-name-g-1')).toHaveTextContent('Connectivity PMs');
    expect(screen.getByTestId('user-group-administrators-g-1')).toHaveTextContent('pm-1');
    expect(screen.getByTestId('user-group-members-g-1')).toHaveTextContent('pm-2');
    expect(screen.getByTestId('user-group-covered-customers-g-1')).toHaveTextContent('customer-b');

    // The server returns administered groups only and no other resource is read.
    expect(fake.calls.map((call) => `${call.method} ${call.path}`).sort()).toEqual(
      ['GET /userGroup', 'GET /userGroupAuthority'].sort(),
    );
    expect(callsOf(fake, 'GET', '/userGroup')[0]?.query?.limit).toBe(200);

    // No Users section, no admin controls, no role or direct-customer values.
    expect(screen.queryByTestId('users-and-groups-users')).not.toBeInTheDocument();
    expect(screen.queryByTestId('users-and-groups-new-group')).not.toBeInTheDocument();
    expect(screen.queryByTestId('user-group-edit-g-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('user-group-delete-g-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('user-edit-pm-1')).not.toBeInTheDocument();
    expect(screen.queryByRole('columnheader', { name: 'Roles' })).not.toBeInTheDocument();
    expect(screen.queryByRole('columnheader', { name: 'Direct customers' })).not.toBeInTheDocument();
    expect(screen.queryByText('customerProjectManager')).not.toBeInTheDocument();
    expect(screen.queryByText(/direct customer/i)).not.toBeInTheDocument();
    expect(screen.queryAllByRole('textbox')).toHaveLength(0);
    expect(screen.queryAllByRole('combobox')).toHaveLength(0);

    expect(screen.getByTestId('user-group-manage-members-g-1')).toHaveTextContent('Manage members');
    rendered.unmount();
  });

  it('adds and removes a member from the group-admin view using the server-mode picker', async () => {
    const user = userEvent.setup();
    const state = identityState({
      authority: AUTHORITY_GROUP,
      groups: [groupG1({ members: [] })],
    });
    let memberSeq = 0;
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'POST /userGroupMember': (req) => {
        const body = req.body as { group: { id: string }; user: { id: string } };
        memberSeq += 1;
        const membership = memberRef(`m-new-${memberSeq}`, body.user.id);
        const current = state.groups.find((group) => group.id === body.group.id);
        if (!current) return { error: apiError(404, 'NotFound', 'NotFound', 'corr-404') };
        state.groups = state.groups.map((group) =>
          group.id === current.id ? { ...group, members: [...group.members, membership] } : group,
        );
        return {
          data: {
            id: membership.id,
            href: membership.href,
            '@type': 'UserGroupMember',
            group: { id: body.group.id },
            user: { id: body.user.id },
            addedAt: membership.addedAt,
          },
        };
      },
      'DELETE /userGroupMember/{id}': (req) => {
        state.groups = state.groups.map((group) => ({
          ...group,
          members: group.members.filter((member) => member.id !== req.pathParam),
        }));
        return { data: undefined };
      },
    });
    const rendered = await renderUsersAndGroups(fake);

    await screen.findByTestId('user-group-row-g-1');
    await user.click(screen.getByTestId('user-group-manage-members-g-1'));
    const dialog = await screen.findByTestId('group-members-dialog');
    expect(within(dialog).getByTestId('group-members-empty')).toBeInTheDocument();

    await user.type(within(dialog).getByTestId('group-members-picker-search'), 'pm-2@');
    await waitFor(() =>
      expect(callsOf(fake, 'GET', '/user').some((call) => call.query?.search === 'pm-2@')).toBe(true),
    );
    const option = await within(dialog).findByTestId('group-members-picker-option-pm-2');
    expect(option).toHaveTextContent('pm-2@example.internal');
    await user.click(option);
    await user.click(screen.getByTestId('group-members-save'));

    await waitFor(() => expect(callsOf(fake, 'POST', '/userGroupMember')).toHaveLength(1));
    const post = callAt(fake, 'POST', '/userGroupMember');
    expect(post.body).toEqual({ group: { id: 'g-1' }, user: { id: 'pm-2' } });
    expect(post.headers['idempotency-key']).toMatch(UUID_RE);
    await waitFor(() => expect(within(dialog).getByTestId('group-members-row-m-new-1')).toBeInTheDocument());
    expect(within(dialog).getByTestId('group-members-row-m-new-1')).toHaveTextContent('pm-2@example.internal');

    await user.click(within(dialog).getByTestId('group-members-remove-m-new-1'));
    await waitFor(() => expect(callsOf(fake, 'DELETE', '/userGroupMember/{id}')).toHaveLength(1));
    const del = callAt(fake, 'DELETE', '/userGroupMember/{id}');
    expect(del.pathParam).toBe('m-new-1');
    expect(del.headers['idempotency-key']).toMatch(UUID_RE);
    await waitFor(() =>
      expect(within(dialog).queryByTestId('group-members-row-m-new-1')).not.toBeInTheDocument(),
    );
    expect(within(dialog).getByTestId('group-members-empty')).toBeInTheDocument();

    // Still no role, direct-customer or customer-registry requests.
    for (const path of ['/role', '/userRole', '/customerAssignment', '/demoCustomer']) {
      expect(callsOf(fake, 'GET', path), `unexpected GET ${path}`).toHaveLength(0);
    }
    rendered.unmount();
  });

  it('shows an addressed administered group and refuses the address of a non-administered group with no data', async () => {
    const state = identityState({ authority: AUTHORITY_GROUP, groups: [groupG1()] });
    const fake = createIdentityFake(baseEndpoints(state));

    const shown = await renderUsersAndGroups(fake, { path: '/admin/users-and-groups?group=g-1' });
    expect(await screen.findByTestId('user-group-row-g-1')).toBeInTheDocument();
    expect(screen.queryByTestId('users-and-groups-access-refused')).not.toBeInTheDocument();
    shown.unmount();

    const refused = await renderUsersAndGroups(fake, { path: '/admin/users-and-groups?group=g-2' });
    expect(await screen.findByTestId('users-and-groups-access-refused')).toBeInTheDocument();
    expect(screen.queryByTestId('user-group-row-g-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('user-group-row-g-2')).not.toBeInTheDocument();
    expect(screen.queryByTestId('users-and-groups-groups')).not.toBeInTheDocument();
    // Only the administered-groups list read (never a direct group read) is issued.
    expect(fake.calls.some((call) => call.path.startsWith('/userGroup/'))).toBe(false);
    for (const path of ['/user', '/role', '/userRole', '/customerAssignment', '/demoCustomer']) {
      expect(callsOf(fake, 'GET', path), `unexpected GET ${path}`).toHaveLength(0);
    }
    expect(callsOf(fake, 'GET', '/userGroup')).toHaveLength(2);
    refused.unmount();
  });
});

/* -------------------------------------------------------------------------- */
/* Refusal, reload and navigation                                             */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_screen__refusal_reload_and_routes', () => {
  it('renders a later read 403 as AccessRefused with reason and correlation id, clears data and refreshes the probe', async () => {
    const state = identityState();
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'GET /user': () => ({ error: apiError(403, 'Forbidden', 'Forbidden', 'corr-7') }),
    });
    const rendered = await renderUsersAndGroups(fake);

    const refused = await screen.findByTestId('users-and-groups-access-refused');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-7');
    expect(screen.queryByTestId('user-group-row-g-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('users-and-groups-users')).not.toBeInTheDocument();
    expect(callsOf(fake, 'GET', '/userGroup')).toHaveLength(1);

    // The probe is refreshed so the next state reflects the revocation, and the
    // cached group/user data is cleared.
    await waitFor(() => expect(callsOf(fake, 'GET', '/userGroupAuthority')).toHaveLength(2));
    await waitFor(() =>
      expect(rendered.queryClient.getQueryCache().find({ queryKey: ['identity', 'groups'] })).toBeUndefined(),
    );
    expect(
      rendered.queryClient.getQueryCache().find({ queryKey: ['identity', 'users'] }),
    ).toBeUndefined();
    rendered.unmount();
  });

  it('renders a 403 on a member save as AccessRefused with reason and correlation id, refreshes the probe and leaves the change unapplied', async () => {
    const user = userEvent.setup();
    const state = identityState({
      authority: AUTHORITY_GROUP,
      groups: [groupG1({ members: [] })],
    });
    let probeCalls = 0;
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'GET /userGroupAuthority': () => {
        probeCalls += 1;
        return { data: probeCalls === 1 ? AUTHORITY_GROUP : AUTHORITY_NONE };
      },
      'POST /userGroupMember': () => ({
        error: apiError(403, 'Forbidden', 'Forbidden', 'corr-5'),
      }),
    });
    const rendered = await renderUsersAndGroups(fake);

    await screen.findByTestId('user-group-row-g-1');
    await user.click(screen.getByTestId('user-group-manage-members-g-1'));
    const dialog = await screen.findByTestId('group-members-dialog');
    await user.type(within(dialog).getByTestId('group-members-picker-search'), 'pm-3@');
    const option = await within(dialog).findByTestId('group-members-picker-option-pm-3');
    await user.click(option);
    await user.click(screen.getByTestId('group-members-save'));

    await waitFor(() => expect(callsOf(fake, 'POST', '/userGroupMember')).toHaveLength(1));
    const refused = await screen.findByTestId('users-and-groups-access-refused');
    expect(within(refused).getByTestId('access-refused-reason')).toHaveTextContent('Forbidden');
    expect(within(refused).getByTestId('access-refused-correlation-id')).toHaveTextContent('corr-5');
    expect(screen.queryByTestId('user-group-row-g-1')).not.toBeInTheDocument();
    expect(screen.queryByTestId('group-members-dialog')).not.toBeInTheDocument();
    expect(screen.queryByText('pm-3@example.internal')).not.toBeInTheDocument();
    await waitFor(() => expect(callsOf(fake, 'GET', '/userGroupAuthority')).toHaveLength(2));
    expect(callsOf(fake, 'DELETE', '/userGroupMember/{id}')).toHaveLength(0);
    rendered.unmount();
  });

  it('re-probes on reload so a newly appointed group admin sees their group and a removed one sees access refused', async () => {
    const state = identityState({ groups: [groupG1()] });
    let probes = 0;
    let authority: UserGroupAuthority = AUTHORITY_NONE;
    const fake = createIdentityFake({
      ...baseEndpoints(state),
      'GET /userGroupAuthority': () => {
        probes += 1;
        return { data: authority };
      },
    });

    // First load: no authority — refused without any group or user read.
    const first = await renderUsersAndGroups(fake);
    expect(await screen.findByTestId('users-and-groups-access-refused')).toBeInTheDocument();
    expect(callsOf(fake, 'GET', '/userGroupAuthority')).toHaveLength(1);
    expect(callsOf(fake, 'GET', '/userGroup')).toHaveLength(0);
    first.unmount();

    // Reload after appointment: a new uncached probe reveals the administered group.
    authority = AUTHORITY_GROUP;
    const second = await renderUsersAndGroups(fake);
    expect(await screen.findByTestId('user-group-row-g-1')).toBeInTheDocument();
    expect(screen.getByTestId('user-group-name-g-1')).toHaveTextContent('Connectivity PMs');
    expect(callsOf(fake, 'GET', '/userGroupAuthority')).toHaveLength(2);
    expect(probes).toBe(2);
    second.unmount();

    // Reload after removal: the probe is refused again and no data renders.
    authority = AUTHORITY_NONE;
    const third = await renderUsersAndGroups(fake);
    expect(await screen.findByTestId('users-and-groups-access-refused')).toBeInTheDocument();
    expect(callsOf(fake, 'GET', '/userGroupAuthority')).toHaveLength(3);
    expect(callsOf(fake, 'GET', '/userGroup')).toHaveLength(1);
    expect(screen.queryByTestId('user-group-row-g-1')).not.toBeInTheDocument();
    third.unmount();
  });

  it('is not role-gated and exposes the Users and groups nav link to every signed-in user', async () => {
    const user = userEvent.setup();
    const fake = createIdentityFake({ 'GET /userGroupAuthority': () => ({ data: AUTHORITY_NONE }) });
    const clients: FakeClients = { clients: studioClients(fake), calls: [] as FakeCall[] };

    const first = await renderStudioRoute('/operations/reference-data', {
      user: { sub: 'u-cat', groups: ['catalogManager'], email: 'catalog@galaxy.test' },
      clients,
      endpoint: null,
    });
    expect(await screen.findByTestId('studio-shell')).toBeInTheDocument();
    const navLink = await screen.findByRole('link', { name: 'Users and groups' });
    expect(navLink).toHaveAttribute('href', '/admin/users-and-groups');
    await user.click(navLink);
    await waitFor(() => expect(first.router.state.location.pathname).toBe('/admin/users-and-groups'));
    expect(await screen.findByTestId('users-and-groups-screen')).toBeInTheDocument();
    expect(await screen.findByTestId('users-and-groups-access-refused')).toBeInTheDocument();
    first.unmount();

    const second = await renderStudioRoute('/admin/users-and-groups', {
      user: { sub: 'ops-1', groups: ['orderOperations'], email: 'ops@galaxy.test' },
      clients,
      endpoint: null,
    });
    expect(await screen.findByRole('link', { name: 'Users and groups' })).toHaveAttribute(
      'href',
      '/admin/users-and-groups',
    );
    expect(await screen.findByTestId('users-and-groups-screen')).toBeInTheDocument();
    second.unmount();
  });

  it('passes the axe WCAG 2.2 AA accessibility check for the admin and group-admin views', async () => {
    const adminFake = createIdentityFake(baseEndpoints(identityState()));
    const admin = await renderUsersAndGroups(adminFake);
    await screen.findByTestId('user-group-row-g-1');
    await expectAxeClean(admin.container);
    admin.unmount();

    const groupFake = createIdentityFake(
      baseEndpoints(identityState({ authority: AUTHORITY_GROUP, groups: [groupG1()] })),
    );
    const group = await renderUsersAndGroups(groupFake);
    await screen.findByTestId('user-group-row-g-1');
    await expectAxeClean(group.container);
    group.unmount();
  });
});
