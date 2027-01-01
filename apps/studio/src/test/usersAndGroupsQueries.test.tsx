/**
 * Task 6.3 — Studio Users and groups TanStack Query hooks over the generated
 * identity-access client (design › UI › Components/files, States; threat-model
 * I-3, I-9).
 *
 * Verifies:
 * - query keys are the design's `['identity', …]` keys for authority, groups,
 *   users, user-search, roles, user roles, customer assignments and customers;
 * - the authority probe issues exactly one `GET /userGroupAuthority` through
 *   the identity-access TMF base path, is uncached (`staleTime` 0,
 *   `refetchOnMount: 'always'`, `gcTime` 0) and re-fetches across mounts;
 * - every read hook calls its generated operation through the TMF base path and
 *   configures no polling interval;
 * - the group-admin member search uses `GET /user?search=` in server mode and
 *   issues no request for a blank term;
 * - every command carries a fresh `Idempotency-Key` per invocation, PATCH
 *   carries `application/merge-patch+json`, an explicit retry key is reused,
 *   refusals rethrow the TMF `ApiError` with its correlation id, and saves
 *   invalidate the affected `groups`, `users`, `userRoles` and
 *   `customerAssignments` keys.
 */
import type { ReactElement } from 'react';
import { render, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider, type UseQueryResult } from '@tanstack/react-query';
import { describe, expect, it, vi } from 'vitest';
import type { components as IdentityComponents } from '@galaxy/api-clients/generated/identity-access';
import { ClientsProvider, createGalaxyStudioClients, IDENTITY_ACCESS_TMF_BASE } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  identityQueryKeys,
  useCreateCustomerAssignment,
  useCreateUserGroup,
  useCreateUserGroupMember,
  useCreateUserRole,
  useCustomerAssignments,
  useCustomers,
  useDeleteCustomerAssignment,
  useDeleteUserGroup,
  useDeleteUserGroupMember,
  useDeleteUserRole,
  useRoles,
  useUpdateUserGroup,
  useUserGroupAuthority,
  useUserGroups,
  useUserRoles,
  useUserSearch,
  useUsers,
} from '@/features/users-and-groups/usersAndGroupsQueries';

type Authority = IdentityComponents['schemas']['UserGroupAuthority'];
type UserGroup = IdentityComponents['schemas']['UserGroup'];
type UserGroupMember = IdentityComponents['schemas']['UserGroupMember'];
type User = IdentityComponents['schemas']['User'];
type Role = IdentityComponents['schemas']['Role'];
type UserRole = IdentityComponents['schemas']['UserRole'];
type CustomerAssignment = IdentityComponents['schemas']['CustomerAssignment'];
type DemoCustomer = IdentityComponents['schemas']['DemoCustomer'];

/* -------------------------------------------------------------------------- */
/* Recording fetch over the real generated identity-access client              */
/* -------------------------------------------------------------------------- */

const IDENTITY_ORIGIN = 'https://identity.example.test';
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

interface RecordedRequest {
  method: string;
  url: string;
  path: string;
  query: Record<string, string>;
  headers: Record<string, string>;
  body: unknown;
}

type Responder = (request: RecordedRequest) => Response | Promise<Response>;

interface RecordingFetch {
  fetchImpl: typeof fetch;
  requests: RecordedRequest[];
}

/**
 * A fetch implementation that records the real `Request` built by the
 * generated client and the studio auth+correlation wrapper, then delegates to
 * the test responder. Asserting here proves the TMF base path, headers and
 * body actually sent on the wire.
 */
function recordingFetch(responder: Responder): RecordingFetch {
  const requests: RecordedRequest[] = [];
  const fetchImpl = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const request = new Request(input, init);
    const text = await request.clone().text();
    const url = new URL(request.url);
    const recorded: RecordedRequest = {
      method: request.method,
      url: request.url,
      path: url.pathname,
      query: Object.fromEntries(url.searchParams.entries()),
      headers: Object.fromEntries(request.headers.entries()),
      body: text.length > 0 ? JSON.parse(text) : undefined,
    };
    requests.push(recorded);
    return responder(recorded);
  };
  return { fetchImpl: fetchImpl as typeof fetch, requests };
}

function jsonResponse(status: number, data: unknown, extraHeaders: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json', ...extraHeaders },
  });
}

function noContentResponse(): Response {
  return new Response(null, { status: 204 });
}

function tmfErrorResponse(status: number, code: string, reason: string, correlationId: string): Response {
  return jsonResponse(
    status,
    { code, reason, message: `${reason} from identity-access` },
    { 'X-Correlation-Id': correlationId },
  );
}

function identityClients(fetchImpl: typeof fetch) {
  return createGalaxyStudioClients({
    productCatalogApiBaseUrl: '',
    serviceCatalogApiBaseUrl: '',
    identityAccessApiBaseUrl: IDENTITY_ORIGIN,
    getAccessToken: () => 'identity-token',
    fetchImpl,
  });
}

/* -------------------------------------------------------------------------- */
/* Probe harnesses                                                            */
/* -------------------------------------------------------------------------- */

interface ProbeHandle<T> {
  latest: () => T | undefined;
  queryClient: QueryClient;
  unmount: () => void;
}

function makeQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
}

function renderProbe<T>(
  probe: (capture: (value: T) => void) => ReactElement,
  fetch: RecordingFetch,
  queryClient: QueryClient = makeQueryClient(),
): ProbeHandle<T> {
  let latest: T | undefined;
  const rendered = render(
    <QueryClientProvider client={queryClient}>
      <ClientsProvider clients={identityClients(fetch.fetchImpl)}>
        {probe((value) => {
          latest = value;
        })}
      </ClientsProvider>
    </QueryClientProvider>,
  );
  return { latest: () => latest, queryClient, unmount: () => rendered.unmount() };
}

/** Calls a hook unconditionally inside a probe component and captures its result. */
function HookProbe<T>({ hook, capture }: { hook: () => T; capture: (value: T) => void }) {
  capture(hook());
  return null;
}

const identityPath = (operation: string): string => `${IDENTITY_ACCESS_TMF_BASE}${operation}`;

function SearchProbe({
  term,
  capture,
}: {
  term: string;
  capture: (value: UseQueryResult<User[]>) => void;
}) {
  capture(useUserSearch(term));
  return null;
}

/* -------------------------------------------------------------------------- */
/* Fixtures (design › Test design hooks › Seed data)                          */
/* -------------------------------------------------------------------------- */

const AUTHORITY_ADMIN: Authority = {
  id: 'authority',
  href: `${IDENTITY_ACCESS_TMF_BASE}/userGroupAuthority`,
  '@type': 'UserGroupAuthority',
  platformAdmin: true,
  groupAdmin: false,
};

const GROUP_G1: UserGroup = {
  id: 'g-1',
  href: `${IDENTITY_ACCESS_TMF_BASE}/userGroup/g-1`,
  '@type': 'UserGroup',
  name: 'Connectivity PMs',
  administrators: [{ id: 'pm-1' }],
  members: [],
  coveredCustomers: [{ id: 'customer-b' }],
  createdAt: '2026-12-01T10:00:00Z',
  updatedAt: '2026-12-01T10:00:00Z',
};

const MEMBER_M1: UserGroupMember = {
  id: 'm-1',
  href: `${IDENTITY_ACCESS_TMF_BASE}/userGroupMember/m-1`,
  '@type': 'UserGroupMember',
  group: { id: 'g-1' },
  user: { id: 'pm-2' },
  addedAt: '2026-12-02T10:00:00Z',
};

const USER_PM2: User = {
  id: 'pm-2',
  href: `${IDENTITY_ACCESS_TMF_BASE}/user/pm-2`,
  '@type': 'User',
  email: 'pm-2@example.internal',
  status: 'active',
};

const ROLE_CPM: Role = {
  id: 'r-cpm',
  href: `${IDENTITY_ACCESS_TMF_BASE}/role/r-cpm`,
  '@type': 'Role',
  name: 'customerProjectManager',
  isSystem: true,
};

const USER_ROLE_UR1: UserRole = {
  id: 'ur-1',
  href: `${IDENTITY_ACCESS_TMF_BASE}/userRole/ur-1`,
  '@type': 'UserRole',
  user: { id: 'pm-3' },
  role: { id: 'r-cpm' },
  assignedAt: '2026-12-03T10:00:00Z',
};

const ASSIGNMENT_CA1: CustomerAssignment = {
  id: 'ca-1',
  href: `${IDENTITY_ACCESS_TMF_BASE}/customerAssignment/ca-1`,
  '@type': 'CustomerAssignment',
  user: { id: 'pm-3' },
  customer: { id: 'customer-a' },
  assignedAt: '2026-12-03T10:00:00Z',
};

const CUSTOMER_A: DemoCustomer = {
  id: 'customer-a',
  href: `${IDENTITY_ACCESS_TMF_BASE}/demoCustomer/customer-a`,
  '@type': 'DemoCustomer',
  customerKey: 'customer-a',
  name: 'Customer A',
};

const CUSTOMER_B: DemoCustomer = {
  id: 'customer-b',
  href: `${IDENTITY_ACCESS_TMF_BASE}/demoCustomer/customer-b`,
  '@type': 'DemoCustomer',
  customerKey: 'customer-b',
  name: 'Customer B',
};

/* -------------------------------------------------------------------------- */
/* Authority probe                                                            */
/* -------------------------------------------------------------------------- */

function AuthorityProbe({ capture }: { capture: (value: UseQueryResult<Authority>) => void }) {
  capture(useUserGroupAuthority());
  return null;
}

describe('studio__users_and_groups_queries__authority_probe', () => {
  it('issues exactly one GET /userGroupAuthority with uncached options and refetches across mounts', async () => {
    const fetch = recordingFetch(() => jsonResponse(200, AUTHORITY_ADMIN));
    const queryClient = makeQueryClient();

    const first = renderProbe<UseQueryResult<Authority>>(
      (capture) => <AuthorityProbe capture={capture} />,
      fetch,
      queryClient,
    );
    await waitFor(() => expect(first.latest()?.isSuccess).toBe(true));
    expect(first.latest()?.data).toEqual(AUTHORITY_ADMIN);

    expect(fetch.requests).toHaveLength(1);
    const probe = fetch.requests[0];
    expect(probe?.method).toBe('GET');
    expect(probe?.path).toBe(identityPath('/userGroupAuthority'));
    expect(probe?.url).toBe(`${IDENTITY_ORIGIN}${IDENTITY_ACCESS_TMF_BASE}/userGroupAuthority`);
    expect(probe?.query).toEqual({});
    expect(probe?.headers['x-correlation-id']).toMatch(UUID_RE);
    expect(probe?.headers.authorization).toBe('Bearer identity-token');

    const query = queryClient.getQueryCache().find({ queryKey: ['identity', 'authority'], exact: true });
    expect(query).toBeDefined();
    const options = query?.observers[0]?.options;
    expect(options?.staleTime).toBe(0);
    expect(options?.refetchOnMount).toBe('always');
    expect(options?.gcTime).toBe(0);
    expect(options?.refetchInterval).toBeUndefined();

    first.unmount();
    const second = renderProbe<UseQueryResult<Authority>>(
      (capture) => <AuthorityProbe capture={capture} />,
      fetch,
      queryClient,
    );
    await waitFor(() => expect(second.latest()?.isSuccess).toBe(true));
    expect(fetch.requests).toHaveLength(2);
    expect(fetch.requests[1]?.path).toBe(identityPath('/userGroupAuthority'));
  });

  it('rethrows a 503 probe ApiError with its correlation id', async () => {
    const fetch = recordingFetch(() =>
      tmfErrorResponse(503, 'PolicyServiceUnavailable', 'PolicyServiceUnavailable', 'corr-9'),
    );
    const handle = renderProbe<UseQueryResult<Authority>>(
      (capture) => <AuthorityProbe capture={capture} />,
      fetch,
    );

    await waitFor(() => expect(handle.latest()?.isError).toBe(true));
    const error = handle.latest()?.error;
    expect(error).toBeInstanceOf(ApiError);
    if (error instanceof ApiError) {
      expect(error.status).toBe(503);
      expect(error.reason).toBe('PolicyServiceUnavailable');
      expect(error.parsed.correlationId).toBe('corr-9');
    }
    expect(fetch.requests).toHaveLength(1);
  });
});

/* -------------------------------------------------------------------------- */
/* Query keys and reads                                                       */
/* -------------------------------------------------------------------------- */

interface AllReads {
  groups: UseQueryResult<UserGroup[]>;
  users: UseQueryResult<User[]>;
  search: UseQueryResult<User[]>;
  roles: UseQueryResult<Role[]>;
  userRoles: UseQueryResult<UserRole[]>;
  assignments: UseQueryResult<CustomerAssignment[]>;
  customers: UseQueryResult<DemoCustomer[]>;
}

function AllReadsProbe({ capture }: { capture: (value: AllReads) => void }) {
  const groups = useUserGroups();
  const users = useUsers();
  const search = useUserSearch('pm-2@');
  const roles = useRoles();
  const userRoles = useUserRoles();
  const assignments = useCustomerAssignments();
  const customers = useCustomers();
  capture({ groups, users, search, roles, userRoles, assignments, customers });
  return null;
}

function findRequest(
  requests: readonly RecordedRequest[],
  path: string,
  query: Record<string, string>,
): RecordedRequest | undefined {
  return requests.find(
    (request) =>
      request.path === path &&
      Object.entries(query).every(([key, value]) => request.query[key] === value),
  );
}

describe('studio__users_and_groups_queries__query_keys_and_reads', () => {
  it('uses the design query keys', () => {
    expect(identityQueryKeys.authority).toEqual(['identity', 'authority']);
    expect(identityQueryKeys.groups).toEqual(['identity', 'groups']);
    expect(identityQueryKeys.users).toEqual(['identity', 'users']);
    expect(identityQueryKeys.userSearch('pm-2@')).toEqual(['identity', 'userSearch', 'pm-2@']);
    expect(identityQueryKeys.roles).toEqual(['identity', 'roles']);
    expect(identityQueryKeys.userRoles).toEqual(['identity', 'userRoles']);
    expect(identityQueryKeys.customerAssignments).toEqual(['identity', 'customerAssignments']);
    expect(identityQueryKeys.customers).toEqual(['identity', 'customers']);
  });

  it('calls each read operation on the identity-access TMF base path with no polling', async () => {
    const fetch = recordingFetch((request) => {
      switch (request.path) {
        case identityPath('/userGroup'):
          return jsonResponse(200, [GROUP_G1]);
        case identityPath('/user'):
          return jsonResponse(200, [USER_PM2]);
        case identityPath('/role'):
          return jsonResponse(200, [ROLE_CPM]);
        case identityPath('/userRole'):
          return jsonResponse(200, [USER_ROLE_UR1]);
        case identityPath('/customerAssignment'):
          return jsonResponse(200, [ASSIGNMENT_CA1]);
        case identityPath('/demoCustomer'):
          return jsonResponse(200, [CUSTOMER_A, CUSTOMER_B]);
        default:
          return tmfErrorResponse(404, 'NotFound', 'NotFound', 'corr-404');
      }
    });

    const handle = renderProbe<AllReads>((capture) => <AllReadsProbe capture={capture} />, fetch);
    await waitFor(() => {
      const reads = handle.latest();
      expect(reads?.groups.isSuccess).toBe(true);
      expect(reads?.users.isSuccess).toBe(true);
      expect(reads?.search.isSuccess).toBe(true);
      expect(reads?.roles.isSuccess).toBe(true);
      expect(reads?.userRoles.isSuccess).toBe(true);
      expect(reads?.assignments.isSuccess).toBe(true);
      expect(reads?.customers.isSuccess).toBe(true);
    });

    expect(fetch.requests).toHaveLength(7);
    for (const request of fetch.requests) {
      expect(request.method).toBe('GET');
      expect(request.url.startsWith(`${IDENTITY_ORIGIN}${IDENTITY_ACCESS_TMF_BASE}/`)).toBe(true);
    }

    const groupsRequest = findRequest(fetch.requests, identityPath('/userGroup'), { limit: '200' });
    expect(groupsRequest).toBeDefined();
    const usersRequest = findRequest(fetch.requests, identityPath('/user'), { limit: '200' });
    expect(usersRequest?.query).toEqual({ limit: '200' });
    const searchRequest = findRequest(fetch.requests, identityPath('/user'), {
      search: 'pm-2@',
      limit: '100',
    });
    expect(searchRequest?.query).toEqual({ search: 'pm-2@', limit: '100' });
    expect(findRequest(fetch.requests, identityPath('/role'), { limit: '200' })).toBeDefined();
    expect(findRequest(fetch.requests, identityPath('/userRole'), { limit: '200' })).toBeDefined();
    expect(
      findRequest(fetch.requests, identityPath('/customerAssignment'), { limit: '200' }),
    ).toBeDefined();
    expect(findRequest(fetch.requests, identityPath('/demoCustomer'), { limit: '200' })).toBeDefined();

    const reads = handle.latest();
    expect(reads?.groups.data).toEqual([GROUP_G1]);
    expect(reads?.users.data).toEqual([USER_PM2]);
    expect(reads?.search.data).toEqual([USER_PM2]);
    expect(reads?.roles.data).toEqual([ROLE_CPM]);
    expect(reads?.userRoles.data).toEqual([USER_ROLE_UR1]);
    expect(reads?.assignments.data).toEqual([ASSIGNMENT_CA1]);
    expect(reads?.customers.data?.map((customer) => customer.name)).toEqual(['Customer A', 'Customer B']);

    const expectedKeys = [
      ['identity', 'groups'],
      ['identity', 'users'],
      ['identity', 'userSearch', 'pm-2@'],
      ['identity', 'roles'],
      ['identity', 'userRoles'],
      ['identity', 'customerAssignments'],
      ['identity', 'customers'],
    ];
    for (const key of expectedKeys) {
      const query = handle.queryClient.getQueryCache().find({ queryKey: key, exact: true });
      expect(query).toBeDefined();
      expect(query?.observers[0]?.options.refetchInterval).toBeUndefined();
    }
    for (const query of handle.queryClient.getQueryCache().getAll()) {
      expect(query.observers[0]?.options.refetchInterval).toBeUndefined();
    }
  });

  it('disables the server user search for a blank term and trims the term otherwise', async () => {
    const blankFetch = recordingFetch(() => jsonResponse(200, [USER_PM2]));
    const blank = renderProbe<UseQueryResult<User[]>>(
      (capture) => <SearchProbe term="   " capture={capture} />,
      blankFetch,
    );
    await waitFor(() => expect(blank.latest()?.fetchStatus).toBe('idle'));
    expect(blankFetch.requests).toHaveLength(0);
    blank.unmount();

    const trimmedFetch = recordingFetch(() => jsonResponse(200, [USER_PM2]));
    const trimmed = renderProbe<UseQueryResult<User[]>>(
      (capture) => <SearchProbe term="  pm-2@  " capture={capture} />,
      trimmedFetch,
    );
    await waitFor(() => expect(trimmed.latest()?.isSuccess).toBe(true));
    expect(trimmedFetch.requests).toHaveLength(1);
    expect(trimmedFetch.requests[0]?.path).toBe(identityPath('/user'));
    expect(trimmedFetch.requests[0]?.query).toEqual({ search: 'pm-2@', limit: '100' });
    expect(
      trimmed.queryClient.getQueryCache().find({ queryKey: ['identity', 'userSearch', 'pm-2@'], exact: true }),
    ).toBeDefined();
  });
});

/* -------------------------------------------------------------------------- */
/* Invalidation helpers                                                       */
/* -------------------------------------------------------------------------- */

function invalidatedKeys(calls: readonly unknown[][]): unknown[] {
  return calls.map((call) => (call[0] as { queryKey?: unknown } | undefined)?.queryKey);
}

function expectInvalidatedKeys(
  calls: readonly unknown[][],
  expected: readonly (readonly unknown[])[],
): void {
  const normalize = (keys: readonly unknown[]) => keys.map((key) => JSON.stringify(key)).sort();
  expect(normalize(invalidatedKeys(calls))).toEqual(normalize(expected));
}

/* -------------------------------------------------------------------------- */
/* Group commands                                                             */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_queries__group_commands', () => {
  it('POSTs /userGroup with a fresh Idempotency-Key and invalidates groups and users', async () => {
    const fetch = recordingFetch(() =>
      jsonResponse(201, GROUP_G1, { Location: `${IDENTITY_ACCESS_TMF_BASE}/userGroup/g-1` }),
    );
    const handle = renderProbe<ReturnType<typeof useCreateUserGroup>>(
      (capture) => <HookProbe hook={useCreateUserGroup} capture={capture} />,
      fetch,
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');
    const mutation = handle.latest();
    expect(mutation).toBeDefined();

    const created = await mutation?.mutateAsync({
      body: {
        name: 'Connectivity PMs',
        administrators: [{ id: 'pm-1' }],
        coveredCustomers: [{ id: 'customer-b' }],
      },
    });

    expect(created).toEqual(GROUP_G1);
    expect(fetch.requests).toHaveLength(1);
    const post = fetch.requests[0];
    expect(post?.method).toBe('POST');
    expect(post?.path).toBe(identityPath('/userGroup'));
    expect(post?.body).toEqual({
      name: 'Connectivity PMs',
      administrators: [{ id: 'pm-1' }],
      coveredCustomers: [{ id: 'customer-b' }],
    });
    expect(post?.headers['idempotency-key']).toMatch(UUID_RE);
    expect(post?.headers['content-type']).toBe('application/json');

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(invalidateSpy.mock.calls, [
      ['identity', 'groups'],
      ['identity', 'users'],
    ]);
  });

  it('uses a distinct Idempotency-Key per invocation and reuses an explicit key on retry', async () => {
    const fetch = recordingFetch(() => jsonResponse(201, GROUP_G1));
    const handle = renderProbe<ReturnType<typeof useCreateUserGroup>>(
      (capture) => <HookProbe hook={useCreateUserGroup} capture={capture} />,
      fetch,
    );
    const mutation = handle.latest();
    const body = { name: 'Connectivity PMs', administrators: [{ id: 'pm-1' }] };

    await mutation?.mutateAsync({ body });
    await mutation?.mutateAsync({ body });
    await mutation?.mutateAsync({ body, idempotencyKey: 'retry-key-9' });

    expect(fetch.requests).toHaveLength(3);
    const keys = fetch.requests.map((request) => request.headers['idempotency-key']);
    expect(keys[0]).toMatch(UUID_RE);
    expect(keys[1]).toMatch(UUID_RE);
    expect(keys[0]).not.toBe(keys[1]);
    expect(keys[2]).toBe('retry-key-9');
  });

  it('PATCHes /userGroup/{id} with application/merge-patch+json and invalidates groups and users', async () => {
    const fetch = recordingFetch(() => jsonResponse(200, GROUP_G1));
    const handle = renderProbe<ReturnType<typeof useUpdateUserGroup>>(
      (capture) => <HookProbe hook={useUpdateUserGroup} capture={capture} />,
      fetch,
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    const updated = await handle.latest()?.mutateAsync({
      id: 'g-1',
      patch: { name: 'Connectivity PMs', administrators: [{ id: 'pm-1' }] },
    });

    expect(updated).toEqual(GROUP_G1);
    expect(fetch.requests).toHaveLength(1);
    const patch = fetch.requests[0];
    expect(patch?.method).toBe('PATCH');
    expect(patch?.path).toBe(identityPath('/userGroup/g-1'));
    expect(patch?.headers['content-type']).toBe('application/merge-patch+json');
    expect(patch?.headers['idempotency-key']).toMatch(UUID_RE);
    expect(patch?.body).toEqual({ name: 'Connectivity PMs', administrators: [{ id: 'pm-1' }] });

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(invalidateSpy.mock.calls, [
      ['identity', 'groups'],
      ['identity', 'users'],
    ]);
  });

  it('DELETEs /userGroup/{id} with an Idempotency-Key and invalidates groups and users', async () => {
    const fetch = recordingFetch(() => noContentResponse());
    const handle = renderProbe<ReturnType<typeof useDeleteUserGroup>>(
      (capture) => <HookProbe hook={useDeleteUserGroup} capture={capture} />,
      fetch,
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    await handle.latest()?.mutateAsync({ id: 'g-1' });

    expect(fetch.requests).toHaveLength(1);
    const del = fetch.requests[0];
    expect(del?.method).toBe('DELETE');
    expect(del?.path).toBe(identityPath('/userGroup/g-1'));
    expect(del?.headers['idempotency-key']).toMatch(UUID_RE);
    expect(del?.body).toBeUndefined();

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(invalidateSpy.mock.calls, [
      ['identity', 'groups'],
      ['identity', 'users'],
    ]);
  });

  it('rethrows a 409 ApiError with reason and correlation id and still invalidates on settle', async () => {
    const fetch = recordingFetch(() => tmfErrorResponse(409, 'Conflict', 'Conflict', 'corr-2'));
    const handle = renderProbe<ReturnType<typeof useCreateUserGroup>>(
      (capture) => <HookProbe hook={useCreateUserGroup} capture={capture} />,
      fetch,
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    let caught: unknown;
    try {
      await handle.latest()?.mutateAsync({
        body: { name: 'Field Services', administrators: [{ id: 'pm-1' }] },
      });
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(ApiError);
    if (caught instanceof ApiError) {
      expect(caught.status).toBe(409);
      expect(caught.reason).toBe('Conflict');
      expect(caught.parsed.correlationId).toBe('corr-2');
    }
    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(invalidateSpy.mock.calls, [
      ['identity', 'groups'],
      ['identity', 'users'],
    ]);
  });
});

/* -------------------------------------------------------------------------- */
/* Member commands                                                            */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_queries__member_commands', () => {
  it('POSTs /userGroupMember for an add with an Idempotency-Key and invalidates groups and users', async () => {
    const fetch = recordingFetch(() =>
      jsonResponse(201, MEMBER_M1, { Location: `${IDENTITY_ACCESS_TMF_BASE}/userGroupMember/m-1` }),
    );
    const handle = renderProbe<ReturnType<typeof useCreateUserGroupMember>>(
      (capture) => <HookProbe hook={useCreateUserGroupMember} capture={capture} />,
      fetch,
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    const member = await handle.latest()?.mutateAsync({ groupId: 'g-1', userId: 'pm-2' });

    expect(member).toEqual(MEMBER_M1);
    expect(fetch.requests).toHaveLength(1);
    const post = fetch.requests[0];
    expect(post?.method).toBe('POST');
    expect(post?.path).toBe(identityPath('/userGroupMember'));
    expect(post?.body).toEqual({ group: { id: 'g-1' }, user: { id: 'pm-2' } });
    expect(post?.headers['idempotency-key']).toMatch(UUID_RE);

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(invalidateSpy.mock.calls, [
      ['identity', 'groups'],
      ['identity', 'users'],
    ]);
  });

  it('DELETEs /userGroupMember/{id} with an Idempotency-Key and invalidates groups and users', async () => {
    const fetch = recordingFetch(() => noContentResponse());
    const handle = renderProbe<ReturnType<typeof useDeleteUserGroupMember>>(
      (capture) => <HookProbe hook={useDeleteUserGroupMember} capture={capture} />,
      fetch,
    );
    const invalidateSpy = vi.spyOn(handle.queryClient, 'invalidateQueries');

    await handle.latest()?.mutateAsync({ memberId: 'm-1' });

    expect(fetch.requests).toHaveLength(1);
    const del = fetch.requests[0];
    expect(del?.method).toBe('DELETE');
    expect(del?.path).toBe(identityPath('/userGroupMember/m-1'));
    expect(del?.headers['idempotency-key']).toMatch(UUID_RE);

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(invalidateSpy.mock.calls, [
      ['identity', 'groups'],
      ['identity', 'users'],
    ]);
  });
});

/* -------------------------------------------------------------------------- */
/* User access commands (roles and direct customers)                          */
/* -------------------------------------------------------------------------- */

describe('studio__users_and_groups_queries__user_access_commands', () => {
  it('POSTs /userRole and DELETE /userRole/{id}, invalidating userRoles and users', async () => {
    const createFetch = recordingFetch(() => jsonResponse(201, USER_ROLE_UR1));
    const createHandle = renderProbe<ReturnType<typeof useCreateUserRole>>(
      (capture) => <HookProbe hook={useCreateUserRole} capture={capture} />,
      createFetch,
    );
    const createInvalidate = vi.spyOn(createHandle.queryClient, 'invalidateQueries');

    const assignment = await createHandle.latest()?.mutateAsync({ userId: 'pm-3', roleId: 'r-cpm' });

    expect(assignment).toEqual(USER_ROLE_UR1);
    expect(createFetch.requests).toHaveLength(1);
    const createRequest = createFetch.requests[0];
    expect(createRequest?.method).toBe('POST');
    expect(createRequest?.path).toBe(identityPath('/userRole'));
    expect(createRequest?.body).toEqual({ user: { id: 'pm-3' }, role: { id: 'r-cpm' } });
    expect(createRequest?.headers['idempotency-key']).toMatch(UUID_RE);
    await waitFor(() => expect(createInvalidate).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(createInvalidate.mock.calls, [
      ['identity', 'userRoles'],
      ['identity', 'users'],
    ]);
    createHandle.unmount();

    const deleteFetch = recordingFetch(() => noContentResponse());
    const deleteHandle = renderProbe<ReturnType<typeof useDeleteUserRole>>(
      (capture) => <HookProbe hook={useDeleteUserRole} capture={capture} />,
      deleteFetch,
    );
    const deleteInvalidate = vi.spyOn(deleteHandle.queryClient, 'invalidateQueries');

    await deleteHandle.latest()?.mutateAsync({ id: 'ur-1' });

    expect(deleteFetch.requests).toHaveLength(1);
    const deleteRequest = deleteFetch.requests[0];
    expect(deleteRequest?.method).toBe('DELETE');
    expect(deleteRequest?.path).toBe(identityPath('/userRole/ur-1'));
    expect(deleteRequest?.headers['idempotency-key']).toMatch(UUID_RE);
    await waitFor(() => expect(deleteInvalidate).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(deleteInvalidate.mock.calls, [
      ['identity', 'userRoles'],
      ['identity', 'users'],
    ]);
  });

  it('POSTs /customerAssignment and DELETE /customerAssignment/{id}, invalidating customerAssignments and users', async () => {
    const createFetch = recordingFetch(() => jsonResponse(201, ASSIGNMENT_CA1));
    const createHandle = renderProbe<ReturnType<typeof useCreateCustomerAssignment>>(
      (capture) => <HookProbe hook={useCreateCustomerAssignment} capture={capture} />,
      createFetch,
    );
    const createInvalidate = vi.spyOn(createHandle.queryClient, 'invalidateQueries');

    const assignment = await createHandle.latest()?.mutateAsync({
      userId: 'pm-3',
      customerId: 'customer-a',
    });

    expect(assignment).toEqual(ASSIGNMENT_CA1);
    expect(createFetch.requests).toHaveLength(1);
    const createRequest = createFetch.requests[0];
    expect(createRequest?.method).toBe('POST');
    expect(createRequest?.path).toBe(identityPath('/customerAssignment'));
    expect(createRequest?.body).toEqual({ user: { id: 'pm-3' }, customer: { id: 'customer-a' } });
    expect(createRequest?.headers['idempotency-key']).toMatch(UUID_RE);
    await waitFor(() => expect(createInvalidate).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(createInvalidate.mock.calls, [
      ['identity', 'customerAssignments'],
      ['identity', 'users'],
    ]);
    createHandle.unmount();

    const deleteFetch = recordingFetch(() => noContentResponse());
    const deleteHandle = renderProbe<ReturnType<typeof useDeleteCustomerAssignment>>(
      (capture) => <HookProbe hook={useDeleteCustomerAssignment} capture={capture} />,
      deleteFetch,
    );
    const deleteInvalidate = vi.spyOn(deleteHandle.queryClient, 'invalidateQueries');

    await deleteHandle.latest()?.mutateAsync({ id: 'ca-1' });

    expect(deleteFetch.requests).toHaveLength(1);
    const deleteRequest = deleteFetch.requests[0];
    expect(deleteRequest?.method).toBe('DELETE');
    expect(deleteRequest?.path).toBe(identityPath('/customerAssignment/ca-1'));
    expect(deleteRequest?.headers['idempotency-key']).toMatch(UUID_RE);
    await waitFor(() => expect(deleteInvalidate).toHaveBeenCalledTimes(2));
    expectInvalidatedKeys(deleteInvalidate.mock.calls, [
      ['identity', 'customerAssignments'],
      ['identity', 'users'],
    ]);
  });
});
